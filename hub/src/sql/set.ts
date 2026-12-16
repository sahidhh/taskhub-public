// The `set` batch: receipt, guarded CAS UPDATE, change row, seal, answer.
// Column names come from the generated SET_FIELDS list, never from input.
// Rejections that need the database (unknown section or project, delegated, deleted, conflict) are
// decided inside SQL in the seal statement, not by a read in JS.
import { SET_FIELDS } from "../generated/schema";

export type SetInput = {
  opId: string;
  device: string;
  taskId: string;
  field: string;
  old: unknown;
  new: unknown;
  clientAt: string;
  nonce: string;
  nowMs: number;
  nowIso: string;
};

const BOOL_FIELDS = new Set(["on_deck", "private"]);
const LIST_FIELDS = new Set(["checks", "blocked_by"]);
const q = (c: string) => `"${c}"`;

/** JSON value -> SQL value. Booleans are stored 0/1, `delegate: true` as 1. */
export function toSql(v: unknown): unknown {
  return typeof v === "boolean" ? (v ? 1 : 0) : v;
}

/** The task's current value as JSON, in the shape of the op value (true/false/null, canonical text). */
function currentExpr(field: string): string {
  const c = `t.${q(field)}`;
  if (BOOL_FIELDS.has(field)) {
    return `json(CASE WHEN ${c} IS NULL THEN 'null' WHEN ${c} != 0 THEN 'true' ELSE 'false' END)`;
  }
  if (field === "delegate") return `json(CASE WHEN ${c} IS NULL THEN 'null' ELSE 'true' END)`;
  if (LIST_FIELDS.has(field)) return `COALESCE(${c}, '[]')`;
  return c;
}

export function setStatements(db: D1Database, i: SetInput): D1PreparedStatement[] {
  if (!(SET_FIELDS as readonly string[]).includes(i.field)) throw new Error("not a set field");
  const col = q(i.field);
  // ?1 op, ?2 device, ?3 nonce, ?4 now_ms, ?5 task, ?6 now_iso, ?7 new, ?8 old, ?9 client_at, ?10 old_text, ?11 new_text, ?12 date
  const newV = toSql(i.new);
  const oldV = toSql(i.old);
  const text = (v: unknown) => (v === null || v === undefined ? null : typeof v === "string" ? v : JSON.stringify(v));
  const binds = [i.opId, i.device, i.nonce, i.nowMs, i.taskId, i.nowIso, newV, oldV, i.clientAt, text(i.old), text(i.new), i.nowIso.slice(0, 10)];

  // D1 wants exactly as many values as the highest ?N in the statement.
  const prep = (sql: string) => {
    const max = Math.max(...[...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])));
    return db.prepare(sql).bind(...binds.slice(0, max));
  };

  const refTable = i.field === "section" ? "sections" : i.field === "project" ? "projects" : null;
  const refOk = refTable ? `AND (?7 IS NULL OR EXISTS(SELECT 1 FROM ${refTable} WHERE id = ?7))` : "";
  const ACTIVE_RUNS = `'queued','running','needs-input','review'`;
  const delegatedOk =
    i.field === "private"
      ? `AND (?7 = 0 OR (delegate IS NULL AND NOT EXISTS(SELECT 1 FROM runs WHERE task_id = ?5 AND state IN (${ACTIVE_RUNS}))))`
      : i.field === "delegate"
        ? `AND (?7 IS NULL OR COALESCE(private, 0) = 0)`
        : "";
  const done = i.field === "status" ? `, completed_on = CASE WHEN ?7 = 'done' THEN ?12 ELSE completed_on END` : "";
  const colCompare = LIST_FIELDS.has(i.field) ? `COALESCE(${col}, '[]') IS COALESCE(?8, '[]')` : `${col} IS ?8`;

  const status = [
    `WHEN EXISTS(SELECT 1 FROM changes WHERE op_id = ?1) THEN 'ok'`,
    // The task does not exist and a create for it was rejected (this request or an earlier one).
    `WHEN NOT EXISTS(SELECT 1 FROM tasks WHERE id = ?5)
       AND EXISTS(SELECT 1 FROM outbox_receipts r WHERE r.status LIKE 'rejected:%' AND json_extract(r.result, '$.parent') = ?5)
       THEN 'rejected:parent_failed'`,
    `WHEN NOT EXISTS(SELECT 1 FROM tasks WHERE id = ?5) THEN 'rejected:invalid'`,
    refTable ? `WHEN ?7 IS NOT NULL AND NOT EXISTS(SELECT 1 FROM ${refTable} WHERE id = ?7) THEN 'rejected:invalid'` : "",
    i.field === "private"
      ? `WHEN ?7 != 0 AND ((SELECT delegate FROM tasks WHERE id = ?5) IS NOT NULL OR EXISTS(SELECT 1 FROM runs WHERE task_id = ?5 AND state IN (${ACTIVE_RUNS}))) THEN 'rejected:delegated'`
      : i.field === "delegate"
        ? `WHEN ?7 IS NOT NULL AND COALESCE((SELECT private FROM tasks WHERE id = ?5), 0) != 0 THEN 'rejected:delegated'`
        : "",
    `WHEN EXISTS(SELECT 1 FROM tasks WHERE id = ?5 AND deleted_at IS NOT NULL) THEN 'rejected:deleted'`,
  ]
    .filter(Boolean)
    .join(" ");

  return [
    // 1 receipt: first writer wins
    prep(
      `INSERT INTO outbox_receipts(op_id, device, nonce, status, at) VALUES(?1, ?2, ?3, 'new', ?4)
         ON CONFLICT(op_id) DO NOTHING`,
    ),
    // 2 the CAS: only if statement 1 inserted the receipt
    prep(
      `UPDATE tasks SET ${col} = ?7, rev = rev + 1, updated = ?6${done}
          WHERE id = ?5 AND deleted_at IS NULL AND ${colCompare} AND changes() = 1 ${refOk} ${delegatedOk}`,
    ),
    // 3 log: only if statement 2 changed a row
    prep(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', ?5, '${i.field}', ?10, ?11, ?2, ?1, ?9, ?6 WHERE changes() = 1`,
    ),
    // 4a seal the status (only this request's receipt)
    prep(
      `UPDATE outbox_receipts SET status = CASE ${status} ELSE 'conflict' END WHERE op_id = ?1 AND nonce = ?3`,
    ),
    // 4b result: the current value and rev, for ok, conflict and deleted. Null for the rest.
    prep(
      `UPDATE outbox_receipts SET result = CASE WHEN status IN ('ok', 'conflict', 'rejected:deleted')
           THEN (SELECT json_object('current', ${currentExpr(i.field)}, 'rev', t.rev) FROM tasks t WHERE t.id = ?5) END
         WHERE op_id = ?1 AND nonce = ?3`,
    ),
    // 5 answer: the stored first answer
    db.prepare(`SELECT status, result FROM outbox_receipts WHERE op_id = ?1`).bind(i.opId),
  ];
}
