// GET/PUT /v1/tasks/:id/docs/:kind (table task_docs).
// Kinds: `spec`, `plan`, `attach:<name>`. Each doc has its own `rev`, `updated_by` and a 64 KB cap.
// PUT is CAS on `rev`: one upsert statement, then a change row guarded by changes() = 1.
import { nowIso } from "../clock";
import { errorResponse } from "../errors";
import { LIMITS } from "../generated/schema";
import { json, type Handler } from "../router";

const ATTACH_NAME = /^[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}$/;
const enc = new TextEncoder();
const BAD_KIND = "kind must be spec, plan or attach:<name> (name matches [A-Za-z0-9._-]{1,64} and does not start with a dot).";

/** The export writes the name as a file name. No `:`-separated segment may be empty or only dots (`.`, `..`, `...`) (U1). */
const dotSegment = (name: string) => name.split(":").some((seg) => seg === "" || /^\.+$/.test(seg));

type Key = { kind: "spec" | "plan" | "attach"; name: string; label: string };

/** Parse the `:kind` path segment. Returns null for a bad kind or a bad attachment name. */
export function parseDocKind(raw: string): Key | null {
  if (raw === "spec" || raw === "plan") return { kind: raw, name: "", label: raw };
  if (raw.startsWith("attach:")) {
    const name = raw.slice("attach:".length);
    if (ATTACH_NAME.test(name)) return { kind: "attach", name, label: raw };
  }
  return null;
}

type DocRow = { rev: number; text: string; size: number; updated: string | null; updated_by: string | null };

const readDoc = (db: D1Database, id: string, k: Key) =>
  db
    .prepare(`SELECT rev, text, size, updated, updated_by FROM task_docs WHERE task_id = ?1 AND kind = ?2 AND name = ?3`)
    .bind(id, k.kind, k.name)
    .first<DocRow>();

const taskLive = async (db: D1Database, id: string) =>
  (await db.prepare(`SELECT 1 AS x FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(id).first()) !== null;

const getDoc: Handler = async ({ env, params }) => {
  const k = parseDocKind(params.kind);
  if (!k) return errorResponse("rejected", BAD_KIND);
  if (!(await taskLive(env.DB, params.id))) return errorResponse("not_found", "No such task.");
  const row = await readDoc(env.DB, params.id, k);
  if (!row) return errorResponse("not_found", "No such doc.");
  return json({ kind: k.label, ...row });
};

const putDoc: Handler = async ({ request, env, params, principal }) => {
  const k = parseDocKind(params.kind);
  if (!k) return errorResponse("rejected", BAD_KIND);
  let b: Record<string, unknown> | null = null;
  try {
    const v = await request.json();
    if (v !== null && typeof v === "object" && !Array.isArray(v)) b = v as Record<string, unknown>;
  } catch {
    b = null;
  }
  if (!b) return errorResponse("rejected", "Body must be a JSON object {base_rev, text}.");
  if (!Number.isInteger(b.base_rev) || (b.base_rev as number) < 0) {
    return errorResponse("rejected", "base_rev must be an integer of 0 or more.");
  }
  if (typeof b.text !== "string") return errorResponse("rejected", "text must be a string.");
  const size = enc.encode(b.text).length;
  if (size > LIMITS.docBytes) return errorResponse("too_large", `A doc is at most ${LIMITS.docBytes} bytes.`);

  const db = env.DB;
  // ?1 task, ?2 kind, ?3 name, ?4 text, ?5 size, ?6 now, ?7 actor, ?8 base_rev, ?9 label
  const binds = [params.id, k.kind, k.name, b.text, size, nowIso(), principal!.id, b.base_rev, k.label];
  // D1 wants exactly as many values as the highest ?N in the statement.
  const prep = (sql: string) => {
    const max = Math.max(...[...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])));
    return db.prepare(sql).bind(...binds.slice(0, max));
  };
  const res = await db.batch([
    // base_rev 0 inserts (an existing row fails the DO UPDATE guard rev = 0).
    // base_rev N inserts only if a row at rev N exists, so the DO UPDATE then fires.
    prep(
      `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by, agent_draft)
       SELECT id, ?2, ?3, 1, ?4, ?5, ?6, ?7, 0 FROM tasks
        WHERE id = ?1 AND deleted_at IS NULL
          AND (?8 = 0 OR EXISTS(SELECT 1 FROM task_docs d WHERE d.task_id = ?1 AND d.kind = ?2 AND d.name = ?3 AND d.rev = ?8))
       ON CONFLICT(task_id, kind, name) DO UPDATE SET
         rev = task_docs.rev + 1, text = excluded.text, size = excluded.size,
         updated = excluded.updated, updated_by = excluded.updated_by
         WHERE task_docs.rev = ?8`,
    ),
    prep(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'doc', ?1, ?9, NULL, ?4, ?7, NULL, NULL, ?6 WHERE changes() = 1`,
    ),
  ]);
  const wrote = (res[0].meta.changes as number) === 1;
  if (!(await taskLive(db, params.id))) return errorResponse("not_found", "No such task.");
  const row = await readDoc(db, params.id, k);
  if (wrote && row) return json({ rev: row.rev, size: row.size, updated: row.updated, updated_by: row.updated_by });
  return errorResponse("conflict", "base_rev is not current. Read the doc and retry.", {
    text: row?.text ?? "",
    rev: row?.rev ?? 0,
  });
};

export const docsHandlers: Record<string, Handler> = {
  "GET /v1/tasks/:id/docs/:kind": getDoc,
  "PUT /v1/tasks/:id/docs/:kind": putDoc,
};
