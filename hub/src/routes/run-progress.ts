// Worker progress writes: plan, checkpoint, events, finish, base.
// Every write is ONE conditional statement (or one batch) guarded by epoch + state 'running'.
// A write that changes no row reads the run once, only to pick the error code (fenceFailure).
// Auth: the worker DEVICE token (scope worker).
import { nowIso, nowMs } from "../clock";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";
import { NON_RECOVERY_PHASES_SQL } from "../logic/states";
import { fenceFailure, fenceWhere, parseFenceBody } from "../runs/fence";
import { alertOnce, settleFailedRun } from "../runs/outcome";
import { parkNeedsInput, runTokenEvent } from "./run-agent";

type Row = Record<string, unknown>;
const enc = new TextEncoder();
const bytes = (s: string) => enc.encode(s).length;
const MAX_STEPS = 12;
const TITLE_MAX = 200;
const EVENT_BYTES = 2048;
const LOG_TAIL_BYTES = 16 * 1024;
const REASON_MAX = 2000;
const SHA = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/;
const CP_STATES = ["pending", "working", "completed", "failed"];
const isObj = (v: unknown): v is Row => v !== null && typeof v === "object" && !Array.isArray(v);

// D1 wants exactly as many values as the highest ?N in the statement.
const prepWith = (db: D1Database, binds: unknown[]) => (sql: string) => {
  const max = Math.max(...[...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])));
  return db.prepare(sql).bind(...binds.slice(0, max));
};
const RUN_FENCE = `${fenceWhere(true)} AND phase = 'run'`;
const FENCE = `EXISTS (SELECT 1 FROM runs WHERE ${RUN_FENCE})`;
/** The phase of the fenced, running run; null when the fence does not match. */
const fencedPhase = async (db: D1Database, id: string, epoch: number, worker: string | null) =>
  (await db.prepare(`SELECT phase FROM runs WHERE ${fenceWhere(true)}`).bind(id, epoch, worker).first<{ phase: string }>())?.phase ?? null;
const runPhaseOnly = (phase: string) => errorResponse("conflict", `Not allowed during ${phase} phase.`);
const fencedFailure = async (db: D1Database, id: string, epoch: number, worker: string | null) => {
  const phase = await fencedPhase(db, id, epoch, worker);
  return phase !== null && phase !== "run" ? runPhaseOnly(phase) : fenceFailure(db, id, epoch, worker);
};
const codeOf = async (db: D1Database, taskId: unknown) =>
  taskId ? ((await db.prepare(`SELECT code FROM tasks WHERE id = ?1`).bind(taskId).first<{ code: number | null }>())?.code ?? null) : null;

/** Optional string field: absent or null -> null; wrong type or too long -> Response. */
function optText(b: Row, key: string, maxBytes: number): string | null | Response {
  const v = b[key];
  if (v === undefined || v === null) return null;
  if (typeof v !== "string") return errorResponse("rejected", `${key} must be a string.`);
  if (bytes(v) > maxBytes) return errorResponse("too_large", `${key} is at most ${maxBytes} bytes.`);
  return v;
}

/** POST /runs/:id/plan {epoch, checkpoints:[{n, title}]}: the repo-plan list, once, max 12. */
const plan: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  const list = b.rest.checkpoints;
  if (!Array.isArray(list) || list.length < 1 || list.length > MAX_STEPS) {
    return errorResponse("rejected", `checkpoints must be a list of 1 to ${MAX_STEPS} items.`);
  }
  const seen = new Set<number>();
  const steps: { n: number; title: string }[] = [];
  for (const it of list) {
    if (!isObj(it) || typeof it.n !== "number" || !Number.isInteger(it.n) || it.n < 1 || it.n > MAX_STEPS || seen.has(it.n)) {
      return errorResponse("rejected", `Each checkpoint needs a unique integer n from 1 to ${MAX_STEPS}.`);
    }
    if (typeof it.title !== "string" || it.title.trim() === "" || it.title.length > TITLE_MAX) {
      return errorResponse("rejected", `Each title must be 1 to ${TITLE_MAX} characters.`);
    }
    seen.add(it.n);
    steps.push({ n: it.n, title: it.title });
  }
  const now = nowMs();
  const prep = prepWith(env.DB, [params.id, b.epoch, b.worker, now, JSON.stringify(steps)]);
  const repo = `json_extract((SELECT snapshot FROM runs WHERE id = ?1), '$.plan.repo_plan') = 1`;
  const [ins] = await env.DB.batch([
    prep(
      `INSERT INTO checkpoints(run_id, n, title, state, "commit", epoch, at)
       SELECT ?1, json_extract(value, '$.n'), json_extract(value, '$.title'), 'pending', NULL, ?2, ?4
         FROM json_each(?5)
        WHERE ${FENCE} AND ${repo} AND NOT EXISTS (SELECT 1 FROM checkpoints WHERE run_id = ?1)`,
    ),
    prep(`UPDATE runs SET progress_at = ?4 WHERE ${RUN_FENCE} AND changes() > 0`),
  ]);
  if (ins.meta.changes === steps.length) return json({ checkpoints: steps.map((s) => ({ ...s, state: "pending", commit: null })) });
  const phase = await fencedPhase(env.DB, params.id, b.epoch, b.worker);
  if (phase === null) return fenceFailure(env.DB, params.id, b.epoch, b.worker);
  if (phase !== "run") return runPhaseOnly(phase);
  return errorResponse("conflict", "The plan is posted already, or this run does not use a repo plan.");
};

/** POST /runs/:id/checkpoint {epoch, n, state, commit}. */
const checkpoint: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  const { n, state, commit } = b.rest;
  if (typeof n !== "number" || !Number.isInteger(n) || n < 1 || n > MAX_STEPS) return errorResponse("rejected", `n must be an integer from 1 to ${MAX_STEPS}.`);
  if (typeof state !== "string" || !CP_STATES.includes(state)) return errorResponse("rejected", `state must be one of ${CP_STATES.join(", ")}.`);
  if (commit !== undefined && commit !== null && (typeof commit !== "string" || !SHA.test(commit))) {
    return errorResponse("rejected", "commit must be a lowercase hex sha or null.");
  }
  const now = nowMs();
  const prep = prepWith(env.DB, [params.id, b.epoch, b.worker, n, state, (commit as string | null | undefined) ?? null, now]);
  // A completed step stays completed: only a `completed` call (fix round) may change its commit.
  const [cp] = await env.DB.batch([
    prep(
      `UPDATE checkpoints SET state = CASE WHEN state = 'completed' THEN 'completed' ELSE ?5 END,
              "commit" = COALESCE(?6, "commit"), epoch = ?2, at = ?7
        WHERE run_id = ?1 AND n = ?4 AND ${FENCE} AND (state IS NOT 'completed' OR ?5 = 'completed')
        RETURNING n, title, state, "commit", epoch, at`,
    ),
    prep(`UPDATE runs SET progress_at = ?7 WHERE ${RUN_FENCE} AND EXISTS (SELECT 1 FROM checkpoints WHERE run_id = ?1 AND n = ?4)`),
  ]);
  const row = (cp.results as Row[])[0];
  if (row) return json({ checkpoint: row });
  const cur = await env.DB.prepare(
    `SELECT (SELECT COUNT(*) FROM runs WHERE ${RUN_FENCE}) AS ok,
            (SELECT state FROM checkpoints WHERE run_id = ?1 AND n = ?4) AS cs`,
  )
    .bind(params.id, b.epoch, b.worker, n)
    .first<{ ok: number; cs: string | null }>();
  if (!cur || cur.ok === 0) return fencedFailure(env.DB, params.id, b.epoch, b.worker);
  if (cur.cs === null) return errorResponse("rejected", "n is not in the plan of this run.");
  return json({ checkpoint: { n, state: cur.cs }, ignored: true }); // a completed step ignores a non-completed call
};

/** POST /runs/:id/events {epoch, kind: say|error|gate, text<=2KB}. Run token uses thought|action|question. */
const events: Handler = async (c) => {
  const { request, env, params, principal } = c;
  if (principal!.scope === "run") return runTokenEvent(c); // thought, action, question
  if (principal!.scope !== "worker") return errorResponse("forbidden", "Only a worker token may post events here.");
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  const { kind, text } = b.rest;
  if (kind !== "say" && kind !== "error" && kind !== "gate") return errorResponse("rejected", "kind must be say, error or gate.");
  if (typeof text !== "string" || text.trim() === "") return errorResponse("rejected", "text must be a non-empty string.");
  if (bytes(text) > EVENT_BYTES) return errorResponse("too_large", `text is at most ${EVENT_BYTES} bytes.`);
  if (kind === "gate") return parkNeedsInput(env, params.id, b.epoch, b.worker, "gate", text);
  const now = nowMs();
  const prep = prepWith(env.DB, [params.id, b.epoch, b.worker, now, kind, text]);
  const [ins] = await env.DB.batch([
    prep(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, ?5, ?6, ?4 FROM runs WHERE ${fenceWhere(true)}`),
    prep(`UPDATE runs SET progress_at = ?4 WHERE ${fenceWhere(true)} AND changes() = 1`),
  ]);
  if (ins.meta.changes !== 1) return fenceFailure(env.DB, params.id, b.epoch, b.worker);
  return json({ ok: true });
};

/** POST /runs/:id/base {epoch, sha}: set `base_sha` once. */
const base: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  const sha = b.rest.sha;
  if (typeof sha !== "string" || !SHA.test(sha)) return errorResponse("rejected", "sha must be a lowercase hex sha.");
  const row = await env.DB.prepare(
    `UPDATE runs SET base_sha = ?4, progress_at = ?5 WHERE ${RUN_FENCE} AND base_sha IS NULL RETURNING base_sha`,
  )
    .bind(params.id, b.epoch, b.worker, sha, nowMs())
    .first<{ base_sha: string }>();
  if (row) return json({ base_sha: row.base_sha });
  const cur = await env.DB.prepare(`SELECT base_sha FROM runs WHERE ${RUN_FENCE}`).bind(params.id, b.epoch, b.worker).first<{ base_sha: string | null }>();
  if (!cur) return fencedFailure(env.DB, params.id, b.epoch, b.worker);
  if (cur.base_sha === sha) return json({ base_sha: sha }); // a retry of the same call
  return errorResponse("conflict", "base_sha is set already.", { base_sha: cur.base_sha });
};

// Project auto_accept, read in SQL at statement time.
const AUTO_RUN = `COALESCE((SELECT auto_accept FROM projects WHERE id = runs.project), 0) = 1 AND runs.phase = 'run'`;
const AUTO_TASK = `COALESCE((SELECT p.auto_accept FROM projects p JOIN runs r ON r.project = p.id WHERE r.id = ?1), 0) = 1 AND EXISTS (SELECT 1 FROM runs r2 WHERE r2.id = ?1 AND r2.phase = 'run')`;

/** POST /runs/:id/finish {epoch, result: review|failed, branch, pr_url, log_tail, fix_rounds?, reason?}. */
const finish: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  const r = b.rest;
  if (r.result !== "review" && r.result !== "failed") return errorResponse("rejected", "result must be review or failed.");
  const branch = optText(r, "branch", 200);
  if (branch instanceof Response) return branch;
  const prUrl = optText(r, "pr_url", 2048);
  if (prUrl instanceof Response) return prUrl;
  if (prUrl !== null && !/^https?:\/\/\S+$/.test(prUrl)) return errorResponse("rejected", "pr_url must be an http(s) URL.");
  const logTail = optText(r, "log_tail", LOG_TAIL_BYTES);
  if (logTail instanceof Response) return logTail;
  const reasonIn = optText(r, "reason", REASON_MAX);
  if (reasonIn instanceof Response) return reasonIn;
  const fr = r.fix_rounds;
  if (fr !== undefined && fr !== null && (typeof fr !== "number" || !Number.isInteger(fr) || fr < 0 || fr > 100)) {
    return errorResponse("rejected", "fix_rounds must be an integer from 0 to 100.");
  }
  const failed = r.result === "failed";
  // A failed run carries the last 2 KB of output as the reason; review runs keep any explicit reason.
  const reason = failed
    ? (reasonIn?.trim() ? reasonIn : logTail?.trim() ? logTail.slice(-REASON_MAX) : "worker reported failure")
    : (reasonIn?.trim() ? reasonIn : null);
  const now = nowMs();
  const iso = nowIso();
  const prep = prepWith(env.DB, [params.id, b.epoch, b.worker, now, iso, iso.slice(0, 10), branch, prUrl, logTail, (fr as number | null | undefined) ?? null, reason, reasonIn]);
  const keep = `lease_until = NULL, run_token_hash = NULL, progress_at = ?4, branch = COALESCE(branch, ?7), pr_url = COALESCE(?8, pr_url),
                log_tail = COALESCE(?9, log_tail), fix_rounds = COALESCE(?10, fix_rounds), reason = ?11`;
  const out = `id, task_id, worker, reason, lost, project, state`;
  const autoRun = !failed && reason === null ? AUTO_RUN : "0";
  const autoTask = !failed && reason === null ? AUTO_TASK : "0";
  const stdFence = failed ? `${fenceWhere(true)} AND phase IN (${NON_RECOVERY_PHASES_SQL})` : RUN_FENCE;
  const recFence = `${fenceWhere(true)} AND phase NOT IN (${NON_RECOVERY_PHASES_SQL})`;
  const event = prep(
    `INSERT INTO run_events(run_id, epoch, kind, text, at)
     SELECT id, epoch, 'state', ${failed ? "'finish: failed'" : `CASE WHEN ${autoRun} THEN 'finish: done' ELSE 'finish: review' END`}, ?4
       FROM runs WHERE ${stdFence}`,
  );
  let stdStmts: D1PreparedStatement[];
  if (failed) {
    stdStmts = [event, prep(`UPDATE runs SET state = 'failed', result = 'failed', ended_at = ?4, ${keep} WHERE ${stdFence} RETURNING ${out}`)];
  } else {
    // The task moves first, while the run row is still `running`; a manual move made meanwhile wins.
    const live = `id = (SELECT task_id FROM runs WHERE ${stdFence}) AND deleted_at IS NULL AND "column" IN ('run', 'review')`;
    const to = `CASE WHEN ${autoTask} THEN 'done' ELSE 'review' END`;
    stdStmts = [
      event,
      prep(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
            SELECT 'task', id, 'column', "column", ${to}, 'hub', NULL, NULL, ?5 FROM tasks WHERE ${live}`),
      prep(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
            SELECT 'task', id, 'status', status, 'done', 'hub', NULL, NULL, ?5 FROM tasks WHERE ${live} AND ${autoTask}`),
      prep(`UPDATE tasks SET "column" = ${to}, status = CASE WHEN ${autoTask} THEN 'done' ELSE status END,
                   completed_on = CASE WHEN ${autoTask} THEN ?6 ELSE completed_on END, rev = rev + 1, updated = ?5
             WHERE ${live}`),
      prep(`UPDATE runs SET state = CASE WHEN ${autoRun} THEN 'done' ELSE 'review' END,
                   result = CASE WHEN ${autoRun} THEN 'done' ELSE 'review' END,
                   ended_at = CASE WHEN ${autoRun} THEN ?4 ELSE ended_at END, ${keep}
             WHERE ${stdFence} RETURNING ${out}`),
    ];
  }
  const recLive = `id = (SELECT task_id FROM runs WHERE ${recFence}) AND deleted_at IS NULL AND "column" = 'run'`;
  const stripSplit = `CASE WHEN snapshot IS NOT NULL AND json_extract(snapshot, '$.split') IS NOT NULL THEN json_remove(snapshot, '$.split') ELSE snapshot END`;
  const recStmts: D1PreparedStatement[] = [
    prep(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
          SELECT 'task', id, 'column', "column", 'review', 'hub', NULL, NULL, ?5 FROM tasks WHERE ${recLive}`),
    prep(`UPDATE tasks SET "column" = 'review', rev = rev + 1, updated = ?5 WHERE ${recLive}`),
    prep(`INSERT INTO run_events(run_id, epoch, kind, text, at)
          SELECT id, epoch, 'state', 'recovery_abort: ' || substr(COALESCE(?12, ''), 1, 200), ?4 FROM runs WHERE ${recFence}`),
    prep(`UPDATE runs SET state = 'review', result = 'review', phase = 'run', ended_at = NULL, lease_until = NULL, run_token_hash = NULL,
                 progress_at = ?4, branch = COALESCE(branch, ?7), pr_url = COALESCE(?8, pr_url), log_tail = COALESCE(?9, log_tail),
                 fix_rounds = COALESCE(?10, fix_rounds), reason = COALESCE(NULLIF(trim(COALESCE(?12, '')), ''), 'recovery did not complete'),
                 snapshot = ${stripSplit}
           WHERE ${recFence} RETURNING ${out}`),
  ];
  const res = await env.DB.batch([...stdStmts, ...recStmts]);
  const run = (res[stdStmts.length - 1].results as Row[])[0] ?? (res[res.length - 1].results as Row[])[0];
  if (!run) {
    const phase = await fencedPhase(env.DB, params.id, b.epoch, b.worker);
    return phase === "plan" ? errorResponse("conflict", "A plan run finishes with result failed only.") : fenceFailure(env.DB, params.id, b.epoch, b.worker);
  }
  if (run.state === "failed") {
    await settleFailedRun(env, run as never);
  } else {
    const code = await codeOf(env.DB, run.task_id);
    const done = run.state === "done";
    await alertOnce(
      env,
      "tasks",
      params.id,
      done ? "done" : "review",
      done ? `#${code ?? "?"} done` : `#${code ?? "?"} ready for review`,
      done ? "Accepted by project auto_accept." : ((run.reason as string | null) || "Run finished. Review the result."),
    );
  }
  return json({ state: run.state });
};

export const runProgressHandlers: Record<string, Handler> = {
  "POST /v1/runs/:id/plan": plan,
  "POST /v1/runs/:id/checkpoint": checkpoint,
  "POST /v1/runs/:id/events": events,
  "POST /v1/runs/:id/base": base,
  "POST /v1/runs/:id/finish": finish,
};
