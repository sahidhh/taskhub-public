// The `create` batch. One db.batch() per op; every statement after the receipt is guarded by
// changes() = 1, so a replay or a lost race changes nothing and returns the first answer.
// The code comes from code_counter inside the same transaction (RULE).

export type CreateInput = {
  opId: string;
  device: string;
  taskId: string;
  /** Column name -> bound value. Already validated; names come from the SET_FIELDS list plus `body`. */
  columns: Record<string, unknown>;
  fieldsJson: string;
  clientAt: string;
  nonce: string;
  nowMs: number;
  nowIso: string;
};

export type Answer = { op_id: string; status: string; result: unknown };

const q = (c: string) => `"${c}"`;

export function createStatements(db: D1Database, i: CreateInput): D1PreparedStatement[] {
  const names = Object.keys(i.columns);
  // ?1 op, ?2 device, ?3 nonce, ?4 now_ms, ?5 task, ?6 now_iso, ?7 fields_json, ?8 client_at, ?9.. columns
  const vals: unknown[] = [i.opId, i.device, i.nonce, i.nowMs, i.taskId, i.nowIso, i.fieldsJson, i.clientAt];
  for (const n of names) vals.push(i.columns[n]);
  const colMarks = names.map((_, k) => `?${9 + k}`);

  // A null ref is fine. A non-null section or project must exist.
  const refGuard = (col: string, table: string) => {
    const k = names.indexOf(col);
    return k < 0 ? "" : `AND (?${9 + k} IS NULL OR EXISTS(SELECT 1 FROM ${table} WHERE id = ?${9 + k}))`;
  };
  const guards = [refGuard("section", "sections"), refGuard("project", "projects")].join(" ");

  return [
    // 1 receipt: first writer wins
    db
      .prepare(
        `INSERT INTO outbox_receipts(op_id, device, nonce, status, at) VALUES(?1, ?2, ?3, 'new', ?4)
         ON CONFLICT(op_id) DO NOTHING`,
      )
      .bind(i.opId, i.device, i.nonce, i.nowMs),
    // 2 the task, only if statement 1 inserted the receipt and the refs exist
    db
      .prepare(
        `INSERT INTO tasks(id, ${names.map(q).join(", ")}${names.length ? ", " : ""}code, created, updated, inbox, rev)
         SELECT ?5, ${colMarks.join(", ")}${names.length ? ", " : ""}NULL, ?6, ?6, 1, 1
          WHERE changes() = 1 ${guards}
         ON CONFLICT(id) DO NOTHING`,
      )
      .bind(...vals),
    // 3 take the next number
    db.prepare(`UPDATE code_counter SET "next" = "next" + 1 WHERE id = 1 AND changes() = 1`),
    // 4 write it on the task
    db
      .prepare(
        `UPDATE tasks SET code = (SELECT "next" - 1 FROM code_counter WHERE id = 1)
          WHERE id = ?1 AND code IS NULL AND changes() = 1`,
      )
      .bind(i.taskId),
    // 5 log
    db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', ?1, 'create', NULL, ?2, ?3, ?4, ?5, ?6 WHERE changes() = 1`,
      )
      .bind(i.taskId, i.fieldsJson, i.device, i.opId, i.clientAt, i.nowIso),
    // 6 seal this request's receipt: ok when the task exists (new or old), else a ref did not exist
    db
      .prepare(
        `UPDATE outbox_receipts SET
           status = CASE WHEN EXISTS(SELECT 1 FROM tasks WHERE id = ?1) THEN 'ok' ELSE 'rejected:invalid' END,
           result = CASE WHEN EXISTS(SELECT 1 FROM tasks WHERE id = ?1)
             THEN (SELECT json_object('id', t.id, 'code', t.code) FROM tasks t WHERE t.id = ?1)
             ELSE json_object('parent', ?1) END
         WHERE op_id = ?2 AND nonce = ?3`,
      )
      .bind(i.taskId, i.opId, i.nonce),
    // 7 answer: the stored first answer
    db.prepare(`SELECT status, result FROM outbox_receipts WHERE op_id = ?1`).bind(i.opId),
  ];
}

/**
 * A rejection found before any SQL still gets a receipt, so a replay returns the same answer.
 * `result` is only for the internal parent marker of a rejected create (see PARENT_KEY in ops.ts).
 */
export function rejectStatements(
  db: D1Database,
  opId: string,
  device: string,
  nonce: string,
  nowMs: number,
  status: string,
  result: string | null = null,
): D1PreparedStatement[] {
  return [
    db
      .prepare(
        `INSERT INTO outbox_receipts(op_id, device, nonce, status, result, at) VALUES(?1, ?2, ?3, ?4, ?6, ?5)
         ON CONFLICT(op_id) DO NOTHING`,
      )
      .bind(opId, device, nonce, status, nowMs, result),
    db.prepare(`SELECT status, result FROM outbox_receipts WHERE op_id = ?1`).bind(opId),
  ];
}
