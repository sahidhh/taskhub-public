// A run that ends moves its task and alerts. Shared by claim, cron, finish.
// The task move is guarded in SQL: it applies only while the run row is `failed` and the task
// is still in Run or Review ("a manual move made meanwhile wins"). Alerts claim a `run_events`
// `notified` row first (idempotent side effects), then send.
import { nowIso, nowMs } from "../clock";
import { LIMITS } from "../generated/schema";
import type { Env } from "../index";
import { sendNtfy, type Topic } from "../ntfy";
import { requeueStatements, type EndedRow } from "../sql/requeue";

/** Claim the `notified` marker for (run, event). True only when this call wrote the row. */
export async function claimNotified(db: D1Database, runId: string, event: string): Promise<boolean> {
  const r = await db
    .prepare(
      `INSERT INTO run_events(run_id, epoch, kind, text, at)
       SELECT ?1, COALESCE((SELECT epoch FROM runs WHERE id = ?1), 0), 'notified', ?2, ?3
        WHERE NOT EXISTS (SELECT 1 FROM run_events WHERE run_id = ?1 AND kind = 'notified' AND text = ?2)`,
    )
    .bind(runId, event, nowMs())
    .run();
  return r.meta.changes === 1;
}

/** One alert, once per (run, event). Never throws. */
export async function alertOnce(env: Env, topic: Topic, runId: string, event: string, title: string, body: string): Promise<void> {
  try {
    if (await claimNotified(env.DB, runId, event)) await sendNtfy(env, topic, title, body);
  } catch {
    // An alert must never break the request.
  }
}

const codeOf = async (db: D1Database, taskId: string | null) =>
  taskId ? ((await db.prepare(`SELECT code FROM tasks WHERE id = ?1`).bind(taskId).first<{ code: number | null }>())?.code ?? null) : null;

/** A run in state `failed` moves its task to Plan with a note, only if the task is in Run or Review. */
export async function moveTaskAfterFailure(db: D1Database, run: EndedRow): Promise<void> {
  if (!run.task_id) return;
  const note = `Run failed: ${run.reason ?? "unknown"}.`;
  const now = nowIso();
  const mine = `EXISTS (SELECT 1 FROM runs WHERE id = ?1 AND state = 'failed')`;
  const live = `id = ?2 AND deleted_at IS NULL AND "column" IN ('run', 'review') AND ${mine}`;
  const grown = `(CASE WHEN trim(body, ' ' || char(9, 10, 13)) = '' THEN ?3 || char(10)
    ELSE rtrim(body, char(10)) || char(10) || char(10) || ?3 || char(10) END)`;
  const fits = `length(CAST(${grown} AS BLOB)) <= ${LIMITS.bodyBytes}`;
  const b = (sql: string) => db.prepare(sql).bind(run.id, run.task_id, note, now);
  await db.batch([
    b(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'plan', 'hub', NULL, NULL, ?4 FROM tasks WHERE ${live}`),
    b(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'note', NULL, ?3, 'hub', NULL, NULL, ?4 FROM tasks WHERE ${live} AND ${fits}`),
    b(`UPDATE tasks SET "column" = 'plan', body = CASE WHEN ${fits} THEN ${grown} ELSE body END,
              body_rev = CASE WHEN ${fits} THEN body_rev + 1 ELSE body_rev END, rev = rev + 1, updated = ?4
        WHERE ${live}`),
  ]);
}

/** Task move plus the `tasks` ntfy for a run that the system failed. */
export async function settleFailedRun(env: Env, run: EndedRow): Promise<void> {
  await moveTaskAfterFailure(env.DB, run);
  const code = await codeOf(env.DB, run.task_id);
  await alertOnce(env, "tasks", run.id, "failed", `#${code ?? "?"} failed`, `Run failed: ${run.reason ?? "unknown"}.`);
}

/** The `taskhub-ops` ntfy for a requeue after a lost lease. */
export async function alertRequeued(env: Env, run: EndedRow): Promise<void> {
  const code = await codeOf(env.DB, run.task_id);
  await alertOnce(env, "taskhub-ops", run.id, `requeued:${run.lost}`, "Worker lost", `worker ${run.worker ?? "?"} lost, #${code ?? "?"} requeued`);
}

/** The `tasks` ntfy for a recovery run aborted by timeout or x3 lease loss (task already moved atomically). */
export async function alertRecAborted(env: Env, run: EndedRow): Promise<void> {
  const code = await codeOf(env.DB, run.task_id);
  await alertOnce(env, "tasks", run.id, "review", `#${code ?? "?"} ready for review`, `Recovery stopped: ${run.reason ?? "unknown"}.`);
}

/** One requeue pass: DB batch, then task moves and alerts. The cron calls this too. */
export async function runRequeue(
  env: Env,
  now: number = nowMs(),
  bootWorker: string | null = null,
): Promise<{ timeout: EndedRow[]; lost3: EndedRow[]; requeued: EndedRow[]; recAborted: EndedRow[] }> {
  const { statements, at } = requeueStatements(env.DB, now, new Date(now).toISOString(), bootWorker);
  const res = await env.DB.batch(statements);
  const rows = (i: number) => res[i].results as EndedRow[];
  const out = { timeout: rows(at.timeout), lost3: rows(at.lost3), requeued: rows(at.requeued), recAborted: rows(at.recAborted) };
  for (const r of [...out.timeout, ...out.lost3]) await settleFailedRun(env, r);
  for (const r of out.requeued) await alertRequeued(env, r);
  for (const r of out.recAborted) await alertRecAborted(env, r);
  return out;
}
