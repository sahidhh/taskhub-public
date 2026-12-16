// POST /v1/claim. Worker scope.
// Order: requeue expired leases (own batch, alerts after), then ONE claim batch
// [UPDATE, counter upserts, state event, SELECT by the fresh token hash]. No row claimed -> one extra SELECT
// tells `cap_reached` from `none`.
import { sha256Hex } from "../auth";
import { nowMs } from "../clock";
import { errorResponse } from "../errors";
import { NAME_REGEX } from "../generated/schema";
import { goodModel } from "../logic/bundle";
import { gateApprovals } from "../logic/gate";
import { runRequeue } from "../runs/outcome";
import { json, type Handler } from "../router";
import { claimBinds, claimSql, MAX_BOUND_PARAMS, paramCount, type ClaimLists } from "../sql/claim";
import { utcDay } from "../ntfy";

type Row = Record<string, unknown>;
const NAME_RX = new RegExp(NAME_REGEX);
const isObj = (v: unknown): v is Row => v !== null && typeof v === "object" && !Array.isArray(v);
const strList = (v: unknown): string[] | null =>
  Array.isArray(v) && v.every((s) => typeof s === "string" && s.length > 0 && s.length <= 600) ? (v as string[]) : null;
const MAX_MODEL_PAIRS = 64;
// a chatty run must not slow the claim, so the gate rule reads a bounded window of the NEWEST question/answer
// events (a later approval is what the next attempt needs). A gate ask cut off at the window start leaves its answer
// orphaned, so it approves nothing: the window fails closed.
const GATE_EVENT_ROWS = 500;
const parse = <T>(v: unknown, fallback: T): T => {
  if (typeof v !== "string") return fallback;
  try {
    return JSON.parse(v) as T;
  } catch {
    return fallback;
  }
};

function newToken(): string {
  const b = crypto.getRandomValues(new Uint8Array(32));
  return btoa(String.fromCharCode(...b)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

const claim: Handler = async ({ request, env, principal }) => {
  let b: Row | null = null;
  try {
    const v = await request.json();
    if (isObj(v)) b = v;
  } catch {
    b = null;
  }
  const shape = "Body must be {worker, projects[], runners[], agent_pairs[], model_pairs[], resume_only, runner_cfg}.";
  if (!b) return errorResponse("rejected", shape);
  if (typeof b.worker !== "string" || !NAME_RX.test(b.worker)) return errorResponse("rejected", `worker must match ${NAME_REGEX}.`);
  const lists = {
    projects: strList(b.projects),
    runners: strList(b.runners),
    agent_pairs: strList(b.agent_pairs ?? []),
    model_pairs: strList(b.model_pairs ?? []),
  };
  if (!lists.projects || !lists.runners || !lists.agent_pairs || !lists.model_pairs) {
    return errorResponse("rejected", "projects, runners, agent_pairs and model_pairs must be lists of non-empty strings.");
  }
  // The pairs are stored and later read by push: bound count, length and shape (runner:model, NAME_REGEX parts).
  if (lists.model_pairs.length > MAX_MODEL_PAIRS || !lists.model_pairs.every((p) => p.length <= 129 && goodModel(p))) {
    return errorResponse("rejected", `model_pairs is at most ${MAX_MODEL_PAIRS} items of the form <runner>:<model>.`);
  }
  if (b.resume_only !== undefined && typeof b.resume_only !== "boolean") return errorResponse("rejected", "resume_only must be a boolean.");
  if (b.boot !== undefined && typeof b.boot !== "boolean") return errorResponse("rejected", "boot must be a boolean.");
  const cfgIn = b.runner_cfg ?? {};
  if (!isObj(cfgIn) || !Object.values(cfgIn).every(isObj)) return errorResponse("rejected", "runner_cfg must be an object of runner name -> entry.");
  const hasStepRunner = Object.values(cfgIn).some((e) => (e as Row).mode === "step");
  const cfg = JSON.stringify(cfgIn);
  if (cfg.length > 16384) return errorResponse("too_large", "runner_cfg is at most 16 KB.");
  const l = lists as ClaimLists;
  if (paramCount(l) > MAX_BOUND_PARAMS) {
    return errorResponse("rejected", `A claim binds at most ${MAX_BOUND_PARAMS} parameters; this one needs ${paramCount(l)}.`);
  }

  const db = env.DB;
  // Store the canonical (sorted, unique) lists only when they changed.
  const canon = JSON.stringify([...new Set(lists.model_pairs)].sort());
  // A body without the key keeps the stored list.
  if (b.model_pairs !== undefined && b.model_pairs !== null) {
    await db.prepare(`UPDATE devices SET model_pairs = ?1 WHERE id = ?2 AND model_pairs IS NOT ?1`).bind(canon, principal!.id).run();
  }
  const canonProjects = JSON.stringify([...new Set(lists.projects)].sort());
  await db.prepare(`UPDATE devices SET projects = ?1 WHERE id = ?2 AND projects IS NOT ?1`).bind(canonProjects, principal!.id).run();
  const now = nowMs();
  const bootWorker = b.boot === true ? b.worker : null;
  // 1. Requeue expired leases (timeout first). Task moves and alerts run after the batch.
  await runRequeue(env, now, bootWorker);

  // 2. Claim batch.
  const token = newToken();
  const hash = await sha256Hex(token);
  const binds = claimBinds(l, b.worker, now, cfg, hash, b.resume_only === true, utcDay(now), hasStepRunner);
  const sql = claimSql(l);
  // D1 wants exactly as many values as the highest ?N in the statement.
  const prep = (q: string) => db.prepare(q).bind(...binds.slice(0, Math.max(...[...q.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])))));
  // Batch order from claimSql: [update, counter('runs'), counter('runs:<project>'), state event, select claimed run].
  const CLAIM_SELECT_INDEX = 4;
  const res = await db.batch([sql.update, ...sql.rest].map(prep));
  const row = (res[CLAIM_SELECT_INDEX].results as Row[])[0];

  if (!row) {
    // One extra SELECT only when nothing was claimed.
    const held = await prep(sql.none).first();
    return json({ run: null, reason: held ? "cap_reached" : "none" });
  }

  const { run_token_hash: _hidden, ...rest } = row;
  const run = { ...rest, snapshot: parse(row.snapshot, null), refused_by: parse(row.refused_by, []) };
  const [cp, pr, ev] = await db.batch([
    db.prepare(`SELECT n, title, state, "commit", epoch, at FROM checkpoints WHERE run_id = ?1 ORDER BY n`).bind(row.id),
    db.prepare(`SELECT id, checks, limits FROM projects WHERE id = ?1`).bind(row.project ?? null),
    // Only this run, only the two kinds the gate rule reads: the newest rows after any split, re-ordered oldest first for pairing.
    db
      .prepare(
        `SELECT kind, text FROM (SELECT seq, kind, text FROM run_events WHERE run_id = ?1 AND kind IN ('gate', 'answer') AND seq > COALESCE((SELECT MAX(seq) FROM run_events WHERE run_id = ?1 AND kind = 'state' AND text LIKE 'split_applied:%'), 0) ORDER BY seq DESC LIMIT ?2) ORDER BY seq`,
      )
      .bind(row.id, GATE_EVENT_ROWS),
  ]);
  const p = (pr.results[0] as Row | undefined) ?? null;
  // Only steps this run's bundle marks G3/G4 can be approved; a forged ask for any other step yields nothing.
  const snap: unknown = run.snapshot;
  const plan = isObj(snap) && isObj(snap.plan) ? snap.plan : null;
  const bundleSteps = plan && isObj(plan.bundle) && Array.isArray(plan.bundle.steps) ? plan.bundle.steps : [];
  const gated = new Set<number>(
    bundleSteps.filter((st): st is Row => isObj(st) && (st.gate === "G3" || st.gate === "G4") && typeof st.n === "number").map((st) => st.n as number),
  );
  return json({
    run,
    token,
    epoch: row.epoch,
    snapshot: run.snapshot,
    checkpoints: cp.results,
    gate_approved: gateApprovals(ev.results as { kind: string; text: string }[]).filter((n) => gated.has(n)),
    project: { id: row.project ?? null, checks: parse(p?.checks, {}), limits: parse(p?.limits, {}) },
  });
};

export const claimHandlers: Record<string, Handler> = {
  "POST /v1/claim": claim,
};
