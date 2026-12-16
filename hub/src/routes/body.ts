// PUT /v1/tasks/:id/body (whole body, CAS on body_rev) and POST /v1/tasks/:id/notes (append).
// Both bump rev. A note also bumps body_rev, so an editor that holds an older body
// gets a conflict instead of silently dropping the note.
import { nowIso, nowMs } from "../clock";
import { errorResponse } from "../errors";
import { LIMITS } from "../generated/schema";
import { json, type Handler } from "../router";

type Obj = Record<string, unknown>;
const enc = new TextEncoder();
const bytes = (s: string) => enc.encode(s).length;
const isObj = (v: unknown): v is Obj => v !== null && typeof v === "object" && !Array.isArray(v);
const NOTE_KEY = /^[A-Za-z0-9._:-]{1,128}$/;

async function readObject(request: Request): Promise<Obj | null> {
  try {
    const v = await request.json();
    return isObj(v) ? v : null;
  } catch {
    return null;
  }
}

// The note text appended as the legacy CLI does: blank line before it, one newline after it.
// The new body is built in SQL from the body at statement time, so parallel notes both land.
const NEW_BODY = `(CASE WHEN trim(body, ' ' || char(9, 10, 13)) = '' THEN ?7 || char(10)
  ELSE rtrim(body, char(10)) || char(10) || char(10) || ?7 || char(10) END)`;

const putBody: Handler = async ({ request, env, params, principal }) => {
  const b = await readObject(request);
  if (!b) return errorResponse("rejected", "Body must be a JSON object {base_rev, text}.");
  if (!Number.isInteger(b.base_rev) || (b.base_rev as number) < 0) {
    return errorResponse("rejected", "base_rev must be an integer of 0 or more.");
  }
  if (typeof b.text !== "string") return errorResponse("rejected", "text must be a string.");
  if (bytes(b.text) > LIMITS.bodyBytes) return errorResponse("too_large", `A body is at most ${LIMITS.bodyBytes} bytes.`);

  const db = env.DB;
  const now = nowIso();
  const guard = `FROM tasks WHERE id = ?4 AND body_rev = ?5 AND deleted_at IS NULL`;
  // ?1 text, ?2 actor, ?3 now, ?4 task, ?5 base_rev
  const binds = [b.text, principal!.id, now, params.id, b.base_rev];
  const res = await db.batch([
    // log first (it reads the old body), under the same guard as the update
    db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'body', body, ?1, ?2, NULL, NULL, ?3 ${guard}`,
      )
      .bind(...binds),
    db
      .prepare(
        `UPDATE tasks SET body = ?1, body_rev = body_rev + 1, rev = rev + 1, updated = ?3 WHERE id = ?4 AND body_rev = ?5 AND deleted_at IS NULL`,
      )
      .bind(...binds),
  ]);
  const row = await db
    .prepare(`SELECT body, body_rev, rev, deleted_at FROM tasks WHERE id = ?1`)
    .bind(params.id)
    .first<{ body: string; body_rev: number; rev: number; deleted_at: string | null }>();
  if (!row || row.deleted_at) return errorResponse("not_found", "No such task.");
  if ((res[1].meta.changes as number) === 1) return json({ body_rev: row.body_rev, rev: row.rev });
  return errorResponse("conflict", "body_rev is not current. Read the body and retry.", {
    text: row.body,
    body_rev: row.body_rev,
  });
};

const postNote: Handler = async ({ request, env, params, principal }) => {
  const b = await readObject(request);
  if (!b) return errorResponse("rejected", "Body must be a JSON object {text, op_id}.");
  // A worker note names a run: it needs {run_id, epoch}. The SQL guard below checks that the
  // run is running, holds this task and has this epoch.
  const isWorker = principal!.scope === "worker";
  if (isWorker && (typeof b.run_id !== "string" || !Number.isInteger(b.epoch) || (b.epoch as number) < 0)) {
    return errorResponse("forbidden", "A worker note needs the run_id and epoch of a run it holds.");
  }
  if (typeof b.text !== "string" || b.text.trim() === "") return errorResponse("rejected", "text must be a non-empty string.");
  if (typeof b.op_id !== "string" || !NOTE_KEY.test(b.op_id)) {
    return errorResponse("rejected", `op_id must match ${NOTE_KEY.source}.`);
  }
  if (bytes(b.text) > LIMITS.noteBytes) return errorResponse("too_large", `A note is at most ${LIMITS.noteBytes} bytes.`);

  const db = env.DB;
  const nonce = crypto.randomUUID();
  // ?1 op, ?2 device, ?3 nonce, ?4 now_ms, ?5 task, ?6 now_iso, ?7 text, ?8 run_id|null, ?9 epoch|null
  const binds = [b.op_id, principal!.id, nonce, nowMs(), params.id, nowIso(), b.text, isWorker ? b.run_id : null, isWorker ? b.epoch : null];
  const held = `(?8 IS NULL OR EXISTS(SELECT 1 FROM runs WHERE id = ?8 AND task_id = ?5 AND epoch = ?9 AND state = 'running'))`;
  // D1 wants exactly as many values as the highest ?N in the statement.
  const prep = (sql: string) => {
    const max = Math.max(...[...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])));
    return db.prepare(sql).bind(...binds.slice(0, max));
  };
  const res = await db.batch([
    // A worker that does not hold the run leaves no receipt (answered 403 below).
    prep(`INSERT INTO outbox_receipts(op_id, device, nonce, status, at) SELECT ?1, ?2, ?3, 'new', ?4 WHERE ${held} ON CONFLICT(op_id) DO NOTHING`),
    prep(
      `UPDATE tasks SET body = ${NEW_BODY}, body_rev = body_rev + 1, rev = rev + 1, updated = ?6
        WHERE id = ?5 AND deleted_at IS NULL AND changes() = 1
          AND length(CAST(${NEW_BODY} AS BLOB)) <= ${LIMITS.bodyBytes}`,
    ),
    prep(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', ?5, 'note', NULL, ?7, ?2, ?1, NULL, ?6 WHERE changes() = 1`,
    ),
    prep(
      `UPDATE outbox_receipts SET status = CASE
         WHEN EXISTS(SELECT 1 FROM changes WHERE op_id = ?1) THEN 'ok'
         WHEN NOT EXISTS(SELECT 1 FROM tasks WHERE id = ?5 AND deleted_at IS NULL) THEN 'rejected:deleted'
         ELSE 'rejected:too_large' END
       WHERE op_id = ?1 AND nonce = ?3`,
    ),
    prep(
      `UPDATE outbox_receipts SET result = CASE WHEN status = 'ok'
         THEN (SELECT json_object('body_rev', t.body_rev, 'rev', t.rev) FROM tasks t WHERE t.id = ?5) END
       WHERE op_id = ?1 AND nonce = ?3`,
    ),
    prep(`SELECT status, result FROM outbox_receipts WHERE op_id = ?1`),
  ]);
  const r = (res[5].results as { status: string; result: string | null }[])[0];
  if (!r) return errorResponse("forbidden", "A worker may add a note only to the task of a run it holds.");
  if (r.status === "ok") return json(JSON.parse(r.result!));
  if (r.status === "rejected:deleted") return errorResponse("not_found", "No such task.");
  return errorResponse("too_large", `The body would pass ${LIMITS.bodyBytes} bytes.`);
};

export const bodyHandlers: Record<string, Handler> = {
  "PUT /v1/tasks/:id/body": putBody,
  "POST /v1/tasks/:id/notes": postNote,
};
