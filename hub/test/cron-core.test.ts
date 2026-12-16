import { describe, expect, it } from "vitest";
import { runCron } from "../src/cron";
import type { Env } from "../src/index";
import { testEnv } from "./helpers";

const db = testEnv.DB;
const DAY = 24 * 60 * 60 * 1000;
const NOW = Date.parse("2026-06-01T00:00:00.000Z");
const iso = (daysAgo: number) => new Date(NOW - daysAgo * DAY).toISOString();
let n = 0;
type Obj = Record<string, unknown>;

async function receipt(daysAgo: number) {
  const id = `cr-op-${++n}`;
  await db
    .prepare(`INSERT INTO outbox_receipts(op_id, device, nonce, status, at) VALUES(?1,'d','n','ok',?2)`)
    .bind(id, NOW - daysAgo * DAY)
    .run();
  return id;
}
async function errRow(daysAgo: number) {
  const kind = `cr-kind-${++n}`;
  await db
    .prepare(`INSERT INTO errors(source, kind, message, at) VALUES('t', ?1, 'm', ?2)`)
    .bind(kind, NOW - daysAgo * DAY)
    .run();
  return kind;
}
async function task(deletedDaysAgo: number | null) {
  const id = `01CRON${String(++n).padStart(20, "0")}`;
  await db
    .prepare(`INSERT INTO tasks(id, name, rev, deleted_at) VALUES(?1,'t',1,?2)`)
    .bind(id, deletedDaysAgo === null ? null : iso(deletedDaysAgo))
    .run();
  await db.prepare(`INSERT INTO task_docs(task_id, kind, name, text) VALUES(?1,'doc','a','secret')`).bind(id).run();
  const ins = `INSERT INTO changes(entity, entity_id, field, old, new, at) VALUES(?1,?2,?3,?4,?5,?6)`;
  await db.prepare(ins).bind("task", id, "create", null, '{"name":"secret"}', iso(40)).run();
  await db.prepare(ins).bind("task", id, "name", "a", "b", iso(35)).run();
  await db.prepare(ins).bind("doc", id, "a", null, "secret", iso(35)).run();
  return id;
}
const count = async (sql: string, ...b: unknown[]) => (await db.prepare(sql).bind(...b).first<{ c: number }>())!.c;
const snapshot = async () => ({
  r: (await db.prepare(`SELECT op_id FROM outbox_receipts ORDER BY op_id`).all()).results,
  e: (await db.prepare(`SELECT kind FROM errors ORDER BY seq`).all()).results,
  t: (await db.prepare(`SELECT id, deleted_at FROM tasks ORDER BY id`).all()).results,
  d: (await db.prepare(`SELECT task_id FROM task_docs ORDER BY task_id`).all()).results,
  c: (await db.prepare(`SELECT entity_id, old, new, at FROM changes ORDER BY seq`).all()).results,
});

describe("receipts and errors", () => {
  it("receipt 91 d purged, 89 d kept; error 31 d purged, 29 d kept", async () => {
    const old = await receipt(91);
    const fresh = await receipt(89);
    const oldErr = await errRow(31);
    const freshErr = await errRow(29);
    await runCron(testEnv, NOW);
    expect(await count(`SELECT count(*) c FROM outbox_receipts WHERE op_id = ?1`, old)).toBe(0);
    expect(await count(`SELECT count(*) c FROM outbox_receipts WHERE op_id = ?1`, fresh)).toBe(1);
    expect(await count(`SELECT count(*) c FROM errors WHERE kind = ?1`, oldErr)).toBe(0);
    expect(await count(`SELECT count(*) c FROM errors WHERE kind = ?1`, freshErr)).toBe(1);
  });
});

describe("soft-deleted tasks", () => {
  it("31 d: row and docs gone, changes redacted; 29 d and live tasks untouched", async () => {
    const gone = await task(31);
    const keep = await task(29);
    const live = await task(null);
    await runCron(testEnv, NOW);
    expect(await count(`SELECT count(*) c FROM tasks WHERE id = ?1`, gone)).toBe(0);
    expect(await count(`SELECT count(*) c FROM task_docs WHERE task_id = ?1`, gone)).toBe(0);
    const rows = (
      await db.prepare(`SELECT entity_id, old, new, at FROM changes WHERE entity_id = ?1`).bind(gone).all<Obj>()
    ).results;
    expect(rows).toHaveLength(3);
    for (const r of rows) {
      expect(r.old).toBeNull();
      expect(r.new).toBeNull();
      expect(r.entity_id).toBe(gone);
      expect(r.at).toBeTruthy();
    }
    for (const id of [keep, live]) {
      expect(await count(`SELECT count(*) c FROM tasks WHERE id = ?1`, id)).toBe(1);
      expect(await count(`SELECT count(*) c FROM task_docs WHERE task_id = ?1`, id)).toBe(1);
      expect(await count(`SELECT count(*) c FROM changes WHERE entity_id = ?1 AND new IS NOT NULL`, id)).toBe(3);
    }
  });

  it("boundary: exactly 30 d is kept (restore still allowed), 30 d + 1 ms is purged", async () => {
    const edge = await task(30);
    const over = await task(30);
    await db
      .prepare(`UPDATE tasks SET deleted_at = ?2 WHERE id = ?1`)
      .bind(over, new Date(NOW - 30 * DAY - 1).toISOString())
      .run();
    await runCron(testEnv, NOW);
    expect(await count(`SELECT count(*) c FROM tasks WHERE id = ?1`, edge)).toBe(1);
    expect(await count(`SELECT count(*) c FROM tasks WHERE id = ?1`, over)).toBe(0);
  });
});

describe("idempotent", () => {
  it("a second run changes nothing", async () => {
    await receipt(91);
    await receipt(10);
    await errRow(40);
    await errRow(1);
    await task(31);
    await task(5);
    await runCron(testEnv, NOW);
    const first = await snapshot();
    await runCron(testEnv, NOW);
    expect(await snapshot()).toEqual(first);
  });
});

describe("one failing job", () => {
  it("logs an error and the other jobs still run", async () => {
    const old = await receipt(91);
    const oldErr = await errRow(31);
    const gone = await task(31);
    const failing = {
      prepare: (sql: string) => {
        if (sql.includes("outbox_receipts")) throw new Error("forced failure");
        return db.prepare(sql);
      },
      batch: (s: D1PreparedStatement[]) => db.batch(s),
    } as unknown as D1Database;
    const env = { ...testEnv, DB: failing } as Env;
    await expect(runCron(env, NOW)).resolves.toBeUndefined();
    expect(await count(`SELECT count(*) c FROM outbox_receipts WHERE op_id = ?1`, old)).toBe(1);
    expect(await count(`SELECT count(*) c FROM errors WHERE kind = ?1`, oldErr)).toBe(0);
    expect(await count(`SELECT count(*) c FROM tasks WHERE id = ?1`, gone)).toBe(0);
    const logged = await db
      .prepare(`SELECT source, message FROM errors WHERE kind = 'cron_purge_receipts'`)
      .all<Obj>();
    expect(logged.results).toEqual([{ source: "cron", message: "forced failure" }]);
  });
});

//  purge_plan_bundles: bundles of tasks done more than 14 days ago (completed_on is a UTC date).
describe("purge_plan_bundles", () => {
  const day = (daysAgo: number) => iso(daysAgo).slice(0, 10);
  async function bundled(status: string | null, completedOn: string | null, updated: string | null = null) {
    const id = `01PLAN${String(++n).padStart(20, "0")}`;
    await db.prepare(`INSERT INTO tasks(id, name, rev, status, completed_on, updated) VALUES(?1,'t',1,?2,?3,?4)`).bind(id, status, completedOn, updated).run();
    await db
      .prepare(
        `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by)
         VALUES(?1,1,'tier2',NULL,'{}',1,'h',?2,'d')`,
      )
      .bind(id, iso(20))
      .run();
    const ins = `INSERT INTO task_docs(task_id, kind, name, text) VALUES(?1,'plan',?2,?3)`;
    await db.prepare(ins).bind(id, "", "legacy").run();
    await db.prepare(ins).bind(id, "issues/01-a.md", "a").run();
    await db.prepare(ins).bind(id, "spec.md", "s").run();
    return id;
  }
  const bundleRows = (id: string) => count(`SELECT count(*) c FROM plan_bundles WHERE task_id = ?1`, id);
  const fileRows = (id: string) => count(`SELECT count(*) c FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> ''`, id);
  const legacyRows = (id: string) => count(`SELECT count(*) c FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`, id);

  it("done 15 d ago is purged; 14 d and 13 d stay; not done stays", async () => {
    const old = await bundled("done", day(15));
    const edge = await bundled("done", day(14));
    const fresh = await bundled("done", day(13));
    const open = await bundled("active", day(30));
    const none = await bundled(null, null);
    await runCron(testEnv, NOW);
    expect([await bundleRows(old), await fileRows(old)]).toEqual([0, 0]);
    for (const id of [edge, fresh, open, none]) expect([await bundleRows(id), await fileRows(id)]).toEqual([1, 2]);
    await runCron(testEnv, NOW); // idempotent
    expect([await bundleRows(old), await bundleRows(edge)]).toEqual([0, 1]);
  });

  it("the legacy plan doc (name = '') of a purged task stays", async () => {
    const old = await bundled("done", day(40));
    await runCron(testEnv, NOW);
    expect(await bundleRows(old)).toBe(0);
    expect(await legacyRows(old)).toBe(1);
  });
  it("done with completed_on NULL falls back to the updated date (strict, 14 d)", async () => {
    const old = await bundled("done", null, iso(15));
    const edge = await bundled("done", null, iso(14));
    const fresh = await bundled("done", null, iso(13));
    const reopened = await bundled("active", null, iso(30));
    const noDate = await bundled("done", null, null);
    await runCron(testEnv, NOW);
    expect([await bundleRows(old), await fileRows(old), await legacyRows(old)]).toEqual([0, 0, 1]);
    for (const id of [edge, fresh, reopened, noDate]) expect([await bundleRows(id), await fileRows(id)]).toEqual([1, 2]);
  });
});


describe("transient D1 retry", () => {
  function flaky(message: string, failures: number) {
    const calls = { n: 0 };
    const fake = {
      prepare: (sql: string) => {
        if (sql.includes("outbox_receipts") && calls.n++ < failures) throw new Error(message);
        return db.prepare(sql);
      },
      batch: (s: D1PreparedStatement[]) => db.batch(s),
    } as unknown as D1Database;
    return { env: { ...testEnv, DB: fake } as Env, calls };
  }
  const logged = () => count(`SELECT count(*) c FROM errors WHERE kind = 'cron_purge_receipts'`);

  it("retries once and logs nothing when the retry succeeds", async () => {
    const old = await receipt(91);
    const { env, calls } = flaky("D1_ERROR: Network connection lost", 1);
    const before = await logged();
    await runCron(env, NOW);
    expect(calls.n).toBe(2);
    expect(await count(`SELECT count(*) c FROM outbox_receipts WHERE op_id = ?1`, old)).toBe(0);
    expect(await logged()).toBe(before);
  });

  it("logs when the retry fails too", async () => {
    const { env, calls } = flaky("Network connection lost", 2);
    const before = await logged();
    await runCron(env, NOW);
    expect(calls.n).toBe(2);
    expect(await logged()).toBe(before + 1);
  });

  it("does not retry a non-matching error", async () => {
    const { env, calls } = flaky("syntax error", 5);
    const before = await logged();
    await runCron(env, NOW);
    expect(calls.n).toBe(1);
    expect(await logged()).toBe(before + 1);
  });
});
