// POST /v1/tasks/:id/column {to}: manual move among Idea, Spec, Plan for a delegated task.
// The hub moves a task into Run, Review and Done itself. `ready` runs the ready check first.
import { nowIso } from "../clock";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";
import { checkWorkerProject, loadReady, notReady } from "./runs-start";

const MANUAL = ["idea", "spec", "plan"];
const HUB_ONLY = ["run", "review", "done"];

const moveColumn: Handler = async ({ request, env, params, principal }) => {
  let b: unknown;
  try {
    b = await request.json();
  } catch {
    b = null;
  }
  const to = (b as { to?: unknown } | null)?.to;
  if (typeof to !== "string") return errorResponse("rejected", "Body must be {to: <column id>}.");
  if (to === "ready") {
    // the same ready check as run start, as a dry run. Pass -> move below. Fail -> 422 with reasons.
    const load = await loadReady(env.DB, params.id, principal!.scope, null);
    if (load.kind === "not_found") return errorResponse("not_found", "No such task.");
    if (load.kind === "forbidden") return errorResponse("forbidden", "This token's scope may not do this.");
    if (!load.ready.ok) return notReady(load.ready);
    const workerErr = await checkWorkerProject(env.DB, (load.task.project as string | null) ?? null);
    if (workerErr) return workerErr;
  } else if (HUB_ONLY.includes(to)) return errorResponse("rejected", `The hub moves a task into ${to}; a client may not.`);
  if (to !== "ready" && !MANUAL.includes(to)) return errorResponse("rejected", `to must be one of: ${MANUAL.join(", ")}.`);

  const db = env.DB;
  const where = `id = ?1 AND deleted_at IS NULL AND delegate IS NOT NULL AND "column" IS NOT ?2`;
  // ?1 task, ?2 to, ?3 actor, ?4 now
  const binds = [params.id, to, principal!.id, nowIso()];
  const res = await db.batch([
    // log first (it reads the old column), under the same guard as the update
    db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'column', "column", ?2, ?3, NULL, NULL, ?4 FROM tasks WHERE ${where}`,
      )
      .bind(...binds),
    db
      .prepare(`UPDATE tasks SET "column" = ?2, rev = rev + 1, updated = ?4 WHERE ${where}`)
      .bind(...binds),
  ]);
  const row = await db
    .prepare(`SELECT "column" AS col, rev, delegate, deleted_at FROM tasks WHERE id = ?1`)
    .bind(params.id)
    .first<{ col: string | null; rev: number; delegate: number | null; deleted_at: string | null }>();
  if (!row || row.deleted_at) return errorResponse("not_found", "No such task.");
  if ((res[1].meta.changes as number) === 1 || row.col === to) return json({ column: row.col, rev: row.rev });
  return errorResponse("rejected", "A plain task has no column. Set delegate first.");
};

export const columnHandlers: Record<string, Handler> = {
  "POST /v1/tasks/:id/column": moveColumn,
};
