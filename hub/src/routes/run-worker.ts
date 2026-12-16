// Worker lease calls and the human retry (steps 2 and 6). One conditional
// statement per write. Beat and release authenticate with the worker device token (scope `worker`);
// the run token (scope `run`) is for say/ask only.
import { nowMs } from "../clock";
import { errorResponse } from "../errors";
import { alertOnce } from "../runs/outcome";
import { fenceFailure, fenceWhere, parseFenceBody } from "../runs/fence";
import { json, type Handler } from "../router";

type Row = Record<string, unknown>;
const LEASE_MS = 300_000;
const REASON_MAX = 2000;

/** POST /runs/:id/beat {epoch, worker?}: renew the lease. Reply {state}. */
const beat: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  const now = nowMs();
  const row = await env.DB.prepare(
    `UPDATE runs SET lease_until = CASE WHEN state = 'running' THEN ?4 + ${LEASE_MS} ELSE lease_until END, beat_at = ?4
      WHERE ${fenceWhere(false)} RETURNING state`,
  )
    .bind(params.id, b.epoch, b.worker, now)
    .first<{ state: string }>();
  if (!row) return fenceFailure(env.DB, params.id, b.epoch, b.worker);
  return json({ state: row.state });
};

/** POST /runs/:id/release {epoch, reason, worker?}: give the run back. */
const release: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  const reason = b.rest.reason;
  if (typeof reason !== "string" || reason.trim() === "" || reason.length > REASON_MAX) {
    return errorResponse("rejected", `reason must be a non-empty string of at most ${REASON_MAX} characters.`);
  }
  const now = nowMs();
  // One batch: the state event first (guarded by the same running+epoch check), then the UPDATE.
  const [, upd] = await env.DB.batch([
    env.DB.prepare(
      `INSERT INTO run_events(run_id, epoch, kind, text, at)
       SELECT id, epoch, 'state', 'released: ' || ?4, ?5 FROM runs WHERE ${fenceWhere(true)}`,
    ).bind(params.id, b.epoch, b.worker, reason, now),
    env.DB.prepare(
      `UPDATE runs SET state = 'queued', lease_until = NULL, run_token_hash = NULL,
              refused_by = CASE WHEN instr(refused_by, '"' || worker || '"') = 0
                                THEN json_insert(refused_by, '$[#]', worker) ELSE refused_by END
        WHERE ${fenceWhere(true)} RETURNING id, task_id, worker, epoch`,
    ).bind(params.id, b.epoch, b.worker),
  ]);
  const r = (upd.results as Row[])[0];
  if (!r) return fenceFailure(env.DB, params.id, b.epoch, b.worker);
  const code = r.task_id
    ? (await env.DB.prepare(`SELECT code FROM tasks WHERE id = ?1`).bind(r.task_id).first<{ code: number | null }>())?.code ?? null
    : null;
  await alertOnce(
    env,
    "taskhub-ops",
    params.id,
    `release:${params.id}:${r.worker}:${r.epoch}`,
    "Run refused",
    `#${code ?? "?"} refused by worker ${r.worker}: ${reason}`,
  );
  return json({ state: "queued" });
};

/** GET /runs/:id/bundle?epoch=N[&worker=W]: the plan bundle files of the rev the run pinned. Fenced like beat. */
const runBundle: Handler = async ({ env, params, url }) => {
  const e = url.searchParams.get("epoch");
  const epoch = e !== null && /^\d+$/.test(e) ? Number(e) : NaN;
  if (!Number.isInteger(epoch)) return errorResponse("rejected", "epoch must be a non-negative integer.");
  const worker = url.searchParams.get("worker");
  if (worker === null || worker === "") return errorResponse("rejected", "worker is required.");
  const run = await env.DB.prepare(`SELECT task_id, snapshot FROM runs WHERE ${fenceWhere(true)}`)
    .bind(params.id, epoch, worker)
    .first<{ task_id: string; snapshot: string | null }>();
  if (!run) return fenceFailure(env.DB, params.id, epoch, worker);
  let pinned: number | null = null;
  try {
    const rev = (JSON.parse(run.snapshot ?? "null") as { plan?: { bundle?: { rev?: unknown } } } | null)?.plan?.bundle?.rev;
    pinned = typeof rev === "number" ? rev : null;
  } catch {
    pinned = null;
  }
  if (pinned === null) return errorResponse("not_found", "The run has no plan bundle.");
  const [headRes, files] = await env.DB.batch([
    env.DB.prepare(`SELECT rev, layout, spec_path, manifest, sha256, pushed_at, pushed_by FROM plan_bundles WHERE task_id = ?1`).bind(run.task_id),
    env.DB.prepare(
      `SELECT name, text, size FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> '' AND rev = ?2 ORDER BY name`,
    ).bind(run.task_id, pinned),
  ]);
  const head = (headRes.results as { rev: number; layout: string; spec_path: string | null; manifest: string; sha256: string; pushed_at: string; pushed_by: string }[])[0];
  if (!head) return errorResponse("not_found", "The plan bundle of this run was purged.");
  if (head.rev !== pinned) return errorResponse("conflict", "The current plan bundle rev differs from the rev the run pinned.");
  return json({
    rev: head.rev,
    layout: head.layout,
    spec_path: head.spec_path,
    sha256: head.sha256,
    steps: (JSON.parse(head.manifest) as { steps: unknown[] }).steps,
    files: files.results,
    pushed_at: head.pushed_at,
    pushed_by: head.pushed_by,
  });
};

/** POST /runs/:id/retry: clear `refused_by` of a queued run. */
const retry: Handler = async ({ env, params }) => {
  const row = await env.DB.prepare(`UPDATE runs SET refused_by = '[]' WHERE id = ?1 AND state = 'queued' RETURNING state`)
    .bind(params.id)
    .first<{ state: string }>();
  if (row) return json({ state: row.state, refused_by: [] });
  const cur = await env.DB.prepare(`SELECT state FROM runs WHERE id = ?1`).bind(params.id).first<{ state: string }>();
  if (!cur) return errorResponse("not_found", "No such run.");
  return errorResponse("conflict", `The run is ${cur.state}, not queued.`, { state: cur.state });
};

export const runWorkerHandlers: Record<string, Handler> = {
  "POST /v1/runs/:id/beat": beat,
  "POST /v1/runs/:id/release": release,
  "POST /v1/runs/:id/retry": retry,
  "GET /v1/runs/:id/bundle": runBundle,
};
