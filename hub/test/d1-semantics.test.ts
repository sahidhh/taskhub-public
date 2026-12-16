import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";

// Scratch tables only. Nothing here touches hub/migrations.
const db = (env as unknown as { DB: D1Database }).DB;

const DDL = [
  `DROP TABLE IF EXISTS s_kv`,
  `DROP TABLE IF EXISTS s_log`,
  `DROP TABLE IF EXISTS outbox_receipts`,
  `DROP TABLE IF EXISTS tasks`,
  `DROP TABLE IF EXISTS changes`,
  `CREATE TABLE s_kv(id TEXT PRIMARY KEY, v INTEGER NOT NULL)`,
  `CREATE TABLE s_log(n INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT NOT NULL)`,
  `CREATE TABLE outbox_receipts(op_id TEXT PRIMARY KEY, device TEXT NOT NULL, nonce TEXT NOT NULL,
     status TEXT NOT NULL, result TEXT, at INTEGER NOT NULL)`,
  `CREATE TABLE tasks(id TEXT PRIMARY KEY, section TEXT, rev INTEGER NOT NULL DEFAULT 1,
     updated TEXT, deleted_at TEXT)`,
  `CREATE TABLE changes(n INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT, entity_id TEXT, field TEXT,
     old TEXT, new TEXT, actor TEXT, op_id TEXT, client_at TEXT, at TEXT)`,
];

beforeEach(async () => {
  for (const sql of DDL) await db.prepare(sql).run();
});

const changedRows = (r: D1Result) => r.meta.changes as number;

describe("D1 batch semantics", () => {
  it("a: insert then guarded update with changes() = 1 updates 1 row", async () => {
    await db.prepare(`INSERT INTO s_kv(id, v) VALUES('k', 0)`).run();
    const [ins, upd] = await db.batch([
      db.prepare(`INSERT INTO s_log(tag) VALUES('x')`),
      db.prepare(`UPDATE s_kv SET v = v + 1 WHERE id = 'k' AND changes() = 1`),
    ]);
    expect(changedRows(ins)).toBe(1);
    expect(changedRows(upd)).toBe(1);
    const row = await db.prepare(`SELECT v FROM s_kv WHERE id='k'`).first<{ v: number }>();
    expect(row?.v).toBe(1);
  });

  it("b: conflicting insert (DO NOTHING) makes the guarded update change 0 rows", async () => {
    await db.prepare(`INSERT INTO s_kv(id, v) VALUES('k', 0)`).run();
    await db.prepare(`INSERT INTO s_kv(id, v) VALUES('dup', 5)`).run();
    const [ins, upd] = await db.batch([
      db.prepare(`INSERT INTO s_kv(id, v) VALUES('dup', 9) ON CONFLICT(id) DO NOTHING`),
      db.prepare(`UPDATE s_kv SET v = v + 1 WHERE id = 'k' AND changes() = 1`),
    ]);
    expect(changedRows(ins)).toBe(0);
    expect(changedRows(upd)).toBe(0);
    const row = await db.prepare(`SELECT v FROM s_kv WHERE id='k'`).first<{ v: number }>();
    expect(row?.v).toBe(0);
  });

  it("c: INSERT ... SELECT WHERE changes() = 1 sees the previous statement only", async () => {
    await db.prepare(`INSERT INTO s_kv(id, v) VALUES('k', 0)`).run();
    const res = await db.batch([
      db.prepare(`INSERT INTO s_log(tag) VALUES('s1')`), // changes 1
      db.prepare(`UPDATE s_kv SET v = 1 WHERE id = 'nope'`), // changes 0
      // The previous statement changed 0 rows, so this must insert nothing,
      // even though two statements back changed 1 row.
      db.prepare(`INSERT INTO s_log(tag) SELECT 's3' WHERE changes() = 1`),
      // The previous statement changed 0 rows again: still nothing.
      db.prepare(`INSERT INTO s_log(tag) SELECT 's4' WHERE changes() = 1`),
    ]);
    expect(res.map(changedRows)).toEqual([1, 0, 0, 0]);
    const tags = await db.prepare(`SELECT tag FROM s_log ORDER BY n`).all<{ tag: string }>();
    expect(tags.results.map((r) => r.tag)).toEqual(["s1"]);

    // Positive control: a changed previous statement lets the next one run.
    const res2 = await db.batch([
      db.prepare(`UPDATE s_kv SET v = 2 WHERE id = 'k'`), // changes 1
      db.prepare(`INSERT INTO s_log(tag) SELECT 'ok' WHERE changes() = 1`),
    ]);
    expect(res2.map(changedRows)).toEqual([1, 1]);
  });

  it("d: a failing statement rolls back earlier statements of the batch", async () => {
    await expect(
      db.batch([
        db.prepare(`INSERT INTO s_log(tag) VALUES('before')`),
        db.prepare(`INSERT INTO s_kv(id, v) VALUES('a', 1)`),
        db.prepare(`INSERT INTO s_kv(id, v) VALUES('a', 2)`), // PRIMARY KEY violation
      ]),
    ).rejects.toThrow();
    const log = await db.prepare(`SELECT COUNT(*) AS c FROM s_log`).first<{ c: number }>();
    const kv = await db.prepare(`SELECT COUNT(*) AS c FROM s_kv`).first<{ c: number }>();
    expect(log?.c).toBe(0);
    expect(kv?.c).toBe(0);
  });

  it("e: UPDATE ... RETURNING is readable from the batch result array", async () => {
    await db.prepare(`INSERT INTO tasks(id, section, rev) VALUES('t1', 'a', 4)`).run();
    const res = await db.batch([
      db.prepare(`UPDATE tasks SET section='b', rev = rev + 1 WHERE id='t1' AND section IS 'a' RETURNING rev`),
      db.prepare(`UPDATE tasks SET section='c', rev = rev + 1 WHERE id='t1' AND section IS 'a' RETURNING rev`),
    ]);
    expect(res[0].results).toEqual([{ rev: 5 }]);
    expect(res[1].results).toEqual([]); // guard failed: no row returned
  });

  describe("f: full set batch", () => {
    const setOp = (op: string, nonce: string, oldV: string | null, newV: string) => [
      db
        .prepare(
          `INSERT INTO outbox_receipts(op_id, device, nonce, status, at) VALUES(?1, 'dev1', ?2, 'new', 1000)
           ON CONFLICT(op_id) DO NOTHING`,
        )
        .bind(op, nonce),
      db
        .prepare(
          `UPDATE tasks SET section = ?2, rev = rev + 1, updated = '2026-11-13T00:00:00Z'
           WHERE id = 't1' AND deleted_at IS NULL AND section IS ?1 AND changes() = 1 RETURNING rev`,
        )
        .bind(oldV, newV),
      db
        .prepare(
          `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
           SELECT 'task', 't1', 'section', ?1, ?2, 'dev1', ?3, 'c', '2026-11-13T00:00:00Z' WHERE changes() = 1`,
        )
        .bind(oldV, newV, op),
      db
        .prepare(
          `UPDATE outbox_receipts SET
             status = CASE
               WHEN EXISTS(SELECT 1 FROM changes WHERE op_id = ?1) THEN 'ok'
               WHEN EXISTS(SELECT 1 FROM tasks WHERE id = 't1' AND deleted_at IS NULL) THEN 'conflict'
               ELSE 'rejected:deleted' END,
             result = (SELECT json_object('current', t.section, 'rev', t.rev) FROM tasks t WHERE t.id = 't1')
           WHERE op_id = ?1 AND nonce = ?2`,
        )
        .bind(op, nonce),
      db.prepare(`SELECT status, result FROM outbox_receipts WHERE op_id = ?1`).bind(op),
    ];

    const countChanges = async () =>
      (await db.prepare(`SELECT COUNT(*) AS c FROM changes`).first<{ c: number }>())!.c;

    it("first call ok, replay with a new nonce returns the stored answer and adds no change row", async () => {
      await db.prepare(`INSERT INTO tasks(id, section, rev) VALUES('t1', 'a', 1)`).run();

      const first = await db.batch(setOp("op1", "n1", "a", "b"));
      expect(first[4].results).toEqual([
        { status: "ok", result: JSON.stringify({ current: "b", rev: 2 }) },
      ]);
      expect(await countChanges()).toBe(1);

      // Replay: new nonce, same op id. Another writer moved the task on in between.
      await db.prepare(`UPDATE tasks SET section='z', rev = rev + 1 WHERE id='t1'`).run();
      const replay = await db.batch(setOp("op1", "n2", "a", "b"));
      expect(replay[4].results).toEqual(first[4].results);
      expect(await countChanges()).toBe(1);
      const t = await db.prepare(`SELECT section, rev FROM tasks WHERE id='t1'`).first();
      expect(t).toEqual({ section: "z", rev: 3 });
    });

    it("stale old value gives conflict with the current value and no change row", async () => {
      await db.prepare(`INSERT INTO tasks(id, section, rev) VALUES('t1', 'a', 1)`).run();
      const res = await db.batch(setOp("op2", "n1", "stale", "b"));
      expect(res[4].results).toEqual([
        { status: "conflict", result: JSON.stringify({ current: "a", rev: 1 }) },
      ]);
      expect(await countChanges()).toBe(0);
    });
  });
});
