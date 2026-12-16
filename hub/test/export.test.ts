import { beforeAll, beforeEach, describe, expect, it } from "vitest";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, any>;
let exporter: TestDevice;
let importer: TestDevice;
let owner: TestDevice;

const setMode = (mode: "shadow" | "live") =>
  db.prepare(`UPDATE meta SET value = ?1 WHERE "key" = 'mode'`).bind(mode).run();
const ulid = (n: number) => `01JD7QX3B5M8T0Q7K2M9${String(n).padStart(6, "0")}`;
const T1 = "2026-11-01T08:00:00.000Z";
const T2 = "2026-11-02T09:30:00.000Z";
const T3 = "2026-11-03T10:00:00.000Z";

function entry(n: number, extra: Obj = {}, rest: Obj = {}) {
  return {
    record: {
      id: ulid(n), code: n, name: `Task ${n}`, status: "active", section: "todo", priority: "high",
      on_deck: false, created: T1, updated: T2, ...extra,
    },
    body: `body ${n}`,
    docs: [
      { kind: "spec", name: "", text: `spec ${n}` },
      { kind: "attach", name: "notes.txt", text: "attached" },
    ],
    at: { name: T1, priority: T2 },
    ...rest,
  };
}
const imp = (tasks: unknown[]) => call("POST", "/v1/import", { token: importer.token, body: { tasks } });
const exp = (cursor?: string, who = exporter) =>
  call("GET", `/v1/export${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`, { token: who.token });

async function exportAll(): Promise<Obj[]> {
  const all: Obj[] = [];
  let cursor: string | undefined;
  for (let i = 0; i < 10; i++) {
    const body = (await (await exp(cursor)).json()) as Obj;
    all.push(...body.tasks);
    if (!body.next_cursor) return all;
    cursor = body.next_cursor;
  }
  throw new Error("too many pages");
}

beforeAll(async () => {
  exporter = await makeDevice("service:export");
  importer = await makeDevice("service:import");
  owner = await makeDevice("owner");
});
beforeEach(async () => {
  await setMode("shadow");
  await db.prepare(`DELETE FROM changes`).run();
  await db.prepare(`DELETE FROM task_docs`).run();
  await db.prepare(`DELETE FROM plan_bundles`).run();
  await db.prepare(`DELETE FROM tasks`).run();
});

describe("GET /v1/export", () => {
  it("only service:export may read it", async () => {
    expect((await exp(undefined, owner)).status).toBe(403);
    expect((await exp(undefined, importer)).status).toBe(403);
    expect((await call("GET", "/v1/export")).status).toBe(401);
    expect((await exp()).status).toBe(200);
  });

  it("returns record, body, docs and the at map of an imported task", async () => {
    expect((await imp([entry(1, { checks: ["lint", "unit"], inbox: true })])).status).toBe(200);
    const [t] = await exportAll();
    expect(t.body).toBe("body 1");
    expect(t.at).toEqual({ name: T1, priority: T2 });
    expect(t.docs).toEqual([
      { kind: "attach", name: "notes.txt", text: "attached" },
      { kind: "spec", name: "", text: "spec 1" },
    ]);
    expect(t.record).toMatchObject({
      id: ulid(1), code: 1, name: "Task 1", section: "todo", priority: "high", on_deck: false,
      inbox: true, private: false, delegate: null, checks: ["lint", "unit"], blocked_by: [],
      deleted_at: null, body_rev: 0, rev: 0, created: T1, updated: T2,
    });
    expect("body" in t.record).toBe(false);
    expect(t.private).toBe(false);
    expect(t.deleted_at).toBeNull();
  });

  it("at holds the latest stamp per field", async () => {
    await imp([entry(1)]);
    await db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, at) VALUES
         ('task', ?1, 'priority', 'high', 'low', 'dev', ?2), ('doc', ?1, 'spec', NULL, 'x', 'dev', ?2)`,
      )
      .bind(ulid(1), T3)
      .run();
    const [t] = await exportAll();
    expect(t.at).toEqual({ name: T1, priority: T3 });
  });

  it("includes private and deleted tasks with their flags (the writer decides)", async () => {
    await imp([entry(1, { private: true }), entry(2), entry(3)]);
    await db.prepare(`UPDATE tasks SET deleted_at = ?2 WHERE id = ?1`).bind(ulid(3), T3).run();
    const all = await exportAll();
    expect(all.map((t) => [t.record.id, t.private, t.deleted_at])).toEqual([
      [ulid(1), true, null],
      [ulid(2), false, null],
      [ulid(3), false, T3],
    ]);
  });

  it("pages 50 tasks at a time in id order, with no gap and no repeat", async () => {
    for (let i = 0; i < 3; i++) {
      const chunk = Array.from({ length: i < 2 ? 20 : 12 }, (_, j) => entry(i * 20 + j + 1, {}, { docs: [], at: {} }));
      expect((await imp(chunk)).status).toBe(200);
    }
    const first = (await (await exp()).json()) as Obj;
    expect(first.tasks).toHaveLength(50);
    expect(first.next_cursor).toBeTruthy();
    const second = (await (await exp(first.next_cursor)).json()) as Obj;
    expect(second.tasks).toHaveLength(2);
    expect(second.next_cursor).toBeNull();
    const ids = [...first.tasks, ...second.tasks].map((t: Obj) => t.record.id);
    expect(ids).toEqual(Array.from({ length: 52 }, (_, i) => ulid(i + 1)));
  });

  it("an exact page of 50 has no next cursor", async () => {
    for (let i = 0; i < 3; i++) {
      const n = i < 2 ? 20 : 10;
      await imp(Array.from({ length: n }, (_, j) => entry(i * 20 + j + 1, {}, { docs: [], at: {} })));
    }
    const body = (await (await exp()).json()) as Obj;
    expect(body.tasks).toHaveLength(50);
    expect(body.next_cursor).toBeNull();
  });

  it("rejects a bad cursor and works in live mode", async () => {
    const bad = await exp("not-a-cursor");
    expect(bad.status).toBeGreaterThanOrEqual(400);
    expect(((await bad.json()) as Obj).error).toBe("rejected");
    await imp([entry(1)]);
    await setMode("live");
    try {
      expect((await exp()).status).toBe(200);
    } finally {
      await setMode("shadow");
    }
  });
});

//  plan bundles in the export: a `plan_bundle` object per non-private task; never in `docs`.
describe("export plan bundles", () => {
  async function bundle(id: string) {
    await db
      .prepare(
        `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by)
         VALUES(?1,3,'tier2',NULL,'{"layout":"tier2","steps":[]}',9,'abc','2026-11-05T00:00:00.000Z','dev')`,
      )
      .bind(id)
      .run();
    const ins = `INSERT INTO task_docs(task_id, kind, name, text) VALUES(?1,'plan',?2,?3)`;
    await db.prepare(ins).bind(id, "", "legacy").run();
    await db.prepare(ins).bind(id, "spec.md", "S").run();
    await db.prepare(ins).bind(id, "issues/01-a.md", "A").run();
  }

  it("a non-private task carries its bundle; docs keep only the legacy plan", async () => {
    await imp([entry(1)]);
    await bundle(ulid(1));
    const [t] = await exportAll();
    expect(t.docs.filter((d: Obj) => d.kind === "plan")).toEqual([{ kind: "plan", name: "", text: "legacy" }]);
    expect(t.plan_bundle).toEqual({
      rev: 3, layout: "tier2", spec_path: null, sha256: "abc", manifest: { layout: "tier2", steps: [] },
      files: [{ name: "issues/01-a.md", text: "A" }, { name: "spec.md", text: "S" }],
    });
  });

  it("a task without a bundle has plan_bundle null", async () => {
    await imp([entry(1)]);
    expect((await exportAll())[0].plan_bundle).toBeNull();
  });

  it("a private task has no bundle in any field of the reply", async () => {
    await imp([entry(1, { private: true })]);
    await bundle(ulid(1));
    const [t] = await exportAll();
    expect(t.plan_bundle).toBeNull();
    expect(t.docs.some((d: Obj) => d.kind === "plan" && d.name !== "")).toBe(false);
    expect(JSON.stringify(t)).not.toContain("issues/01-a.md");
  });

  it("a page stops once the bundle text passes 4 MB, keeps one task at least, and the cursor follows the last task", async () => {
    await imp(Array.from({ length: 5 }, (_, j) => entry(j + 1, {}, { docs: [], at: {} })));
    const big = "x".repeat(1_500_000);
    for (let n = 1; n <= 5; n++) {
      await bundle(ulid(n));
      await db.prepare(`UPDATE task_docs SET text = ?1 WHERE task_id = ?2 AND name = 'spec.md'`).bind(big, ulid(n)).run();
    }
    const first = (await (await exp()).json()) as Obj;
    expect(first.tasks.map((t: Obj) => t.record.id)).toEqual([ulid(1), ulid(2), ulid(3)]);
    expect(first.next_cursor).toBeTruthy();
    const second = (await (await exp(first.next_cursor)).json()) as Obj;
    expect(second.tasks.map((t: Obj) => t.record.id)).toEqual([ulid(4), ulid(5)]);
    expect(second.next_cursor).toBeNull();
    expect((await exportAll()).map((t: Obj) => t.record.id)).toEqual([1, 2, 3, 4, 5].map(ulid));
  });

  it("a first task above the budget is still returned alone", async () => {
    await imp([entry(1), entry(2)]);
    await bundle(ulid(1));
    await db.prepare(`UPDATE task_docs SET text = ?1 WHERE task_id = ?2 AND name = 'spec.md'`).bind("y".repeat(1_900_000), ulid(1)).run();
    await db.prepare(`INSERT INTO task_docs(task_id, kind, name, text) VALUES(?1,'plan','big2.md',?2)`).bind(ulid(1), "z".repeat(1_900_000)).run();
    await db.prepare(`INSERT INTO task_docs(task_id, kind, name, text) VALUES(?1,'plan','big3.md',?2)`).bind(ulid(1), "z".repeat(1_900_000)).run();
    const first = (await (await exp()).json()) as Obj;
    expect(first.tasks.map((t: Obj) => t.record.id)).toEqual([ulid(1)]);
    expect(first.next_cursor).toBeTruthy();
  });
});
