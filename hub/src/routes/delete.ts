// DELETE /v1/tasks/:id (owner) and POST /v1/tasks/:id/restore (owner, device, web).
// Soft delete sets `deleted_at`. Restore works within 30 days. Delete also cancels active runs.
// Each op is one batch: a change row, then the UPDATE, both under the same SQL guard.
import { nowIso, nowMs } from "../clock";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";

const RESTORE_WINDOW_MS = 30 * 24 * 60 * 60 * 1000;

type After = { rev: number; deleted_at: string | null };
const readAfter = (db: D1Database, id: string) =>
  db.prepare(`SELECT rev, deleted_at FROM tasks WHERE id = ?1`).bind(id).first<After>();

const deleteTask: Handler = async ({ env, params, principal }) => {
  const now = nowIso();
  // ?1 task, ?2 actor, ?3 now
  const where = `id = ?1 AND deleted_at IS NULL`;
  const binds = [params.id, principal!.id, now];
  // Active runs are cancelled first (event row, then UPDATE), while the task is still live.
  // Both guard on the task being undeleted. ?4 = now in epoch ms (run times are ms).
  const live = `task_id = ?1 AND state IN ('queued', 'running', 'needs-input') AND EXISTS (SELECT 1 FROM tasks WHERE ${where})`;
  const ms = nowMs();
  const res = await env.DB.batch([
    env.DB
      .prepare(
        `INSERT INTO run_events(run_id, epoch, kind, text, at)
         SELECT id, epoch, 'state', 'cancelled: task deleted', ?4 FROM runs WHERE ${live}`,
      )
      .bind(...binds, ms),
    env.DB
      .prepare(
        `UPDATE runs SET state = 'cancelled', result = 'cancelled', reason = 'task deleted', ended_at = ?4,
                lease_until = NULL, run_token_hash = NULL WHERE ${live}`,
      )
      .bind(...binds, ms),
    env.DB
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'deleted_at', NULL, ?3, ?2, NULL, NULL, ?3 FROM tasks WHERE ${where}`,
      )
      .bind(...binds),
    env.DB
      .prepare(`UPDATE tasks SET deleted_at = ?3, rev = rev + 1, updated = ?3 WHERE ${where}`)
      .bind(...binds),
  ]);
  // 0 rows: unknown id or already deleted. Both look the same to the caller.
  if ((res[3].meta.changes as number) !== 1) return errorResponse("not_found", "No such task.");
  const row = await readAfter(env.DB, params.id);
  return json({ rev: row!.rev, deleted_at: now });
};

const restoreTask: Handler = async ({ env, params, principal }) => {
  const now = nowIso();
  const cutoff = new Date(nowMs() - RESTORE_WINDOW_MS).toISOString();
  // ?1 task, ?2 actor, ?3 now, ?4 cutoff (oldest deleted_at that can still be restored)
  const where = `id = ?1 AND deleted_at IS NOT NULL AND deleted_at >= ?4`;
  const binds = [params.id, principal!.id, now, cutoff];
  const res = await env.DB.batch([
    env.DB
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'deleted_at', deleted_at, NULL, ?2, NULL, NULL, ?3 FROM tasks WHERE ${where}`,
      )
      .bind(...binds),
    env.DB
      .prepare(`UPDATE tasks SET deleted_at = NULL, rev = rev + 1, updated = ?3 WHERE ${where}`)
      .bind(...binds),
  ]);
  const row = await readAfter(env.DB, params.id);
  if ((res[1].meta.changes as number) === 1) return json({ rev: row!.rev });
  if (!row || row.deleted_at === null) return errorResponse("not_found", "No such deleted task.");
  return errorResponse("rejected", "The restore window of 30 days has passed.");
};

export const deleteHandlers: Record<string, Handler> = {
  "DELETE /v1/tasks/:id": deleteTask,
  "POST /v1/tasks/:id/restore": restoreTask,
};
