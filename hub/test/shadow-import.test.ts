import { beforeAll, beforeEach, describe, expect, it } from "vitest";
import { ROUTES } from "../src/scopes";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
let owner: TestDevice;
let importer: TestDevice;

const setMode = (mode: "shadow" | "live") =>
  db.prepare(`UPDATE meta SET value = ?1 WHERE "key" = 'mode'`).bind(mode).run();
const ulid = (n: number) => `01JD7QX3B5M8T0Q7K2M9${String(n).padStart(6, "0")}`;
const T1 = "2026-11-01T08:00:00.000Z";
const T2 = "2026-11-02T09:30:00.000Z";

function entry(n: number, extra: Obj = {}, rest: Obj = {}) {
  return {
    record: {
      id: ulid(n),
      code: n,
      name: `Task ${n}`,
      status: "active",
      section: "todo",
      priority: "high",
      on_deck: false,
      created: T1,
      updated: T2,
      ...extra,
    },
    body: `body ${n}`,
    docs: [{ kind: "spec", name: "", text: `spec ${n}` }],
    at: { name: T1, priority: T2 },
    ...rest,
  };
}
const imp = (tasks: unknown[], more: Obj = {}, who = importer) =>
  call("POST", "/v1/import", { token: who.token, body: { tasks, ...more } });
const one = <T>(sql: string, ...b: unknown[]) => db.prepare(sql).bind(...b).first<T>();
const count = async (sql: string, ...b: unknown[]) => (await one<{ n: number }>(sql, ...b))!.n;

beforeAll(async () => {
  owner = await makeDevice("owner");
  importer = await makeDevice("service:import");
});
beforeEach(async () => {
  await setMode("shadow");
  await db.prepare(`DELETE FROM changes`).run();
  await db.prepare(`DELETE FROM task_docs`).run();
  await db.prepare(`DELETE FROM tasks`).run();
});

describe("shadow mode", () => {
  it("owner writes get 403 read_only and write nothing; import works", async () => {
    await imp([entry(1)]);
    const id = ulid(1);
    const writes: [string, string, unknown][] = [
      ["POST", "/v1/ops", { ops: [] }],
      ["PUT", `/v1/tasks/${id}/body`, { text: "x", base_rev: 0 }],
      ["POST", `/v1/tasks/${id}/notes`, { text: "x" }],
      ["PUT", `/v1/tasks/${id}/docs/plan`, { text: "x", base_rev: 0 }],
      ["POST", `/v1/tasks/${id}/column`, { to: "spec" }],
      ["DELETE", `/v1/tasks/${id}`, undefined],
    ];
    for (const [method, path, body] of writes) {
      const res = await call(method, path, { token: owner.token, body });
      expect(res.status, `${method} ${path}`).toBe(403);
      expect(((await res.json()) as Obj).error).toBe("read_only");
    }
    const row = await one<Obj>(`SELECT deleted_at, body, rev FROM tasks WHERE id = ?1`, id);
    expect(row).toEqual({ deleted_at: null, body: "body 1", rev: 0 });
    expect((await imp([entry(2)])).status).toBe(200);
  });

  it("reads still work in shadow mode", async () => {
    expect((await call("GET", "/v1/tasks", { token: owner.token })).status).toBe(200);
  });

  it("the import scope may not write anywhere else (forbidden, not read_only)", async () => {
    const res = await call("POST", "/v1/ops", { token: importer.token, body: { ops: [] } });
    expect(res.status).toBe(403);
    expect(((await res.json()) as Obj).error).toBe("forbidden");
  });

  it("owner token on /import is forbidden", async () => {
    const res = await imp([entry(1)], {}, owner);
    expect(res.status).toBe(403);
    expect(((await res.json()) as Obj).error).toBe("forbidden");
  });
});

describe("live mode", () => {
  it("import returns 403 read_only and writes nothing", async () => {
    await setMode("live");
    const res = await imp([entry(1)]);
    expect(res.status).toBe(403);
    expect(((await res.json()) as Obj).error).toBe("read_only");
    expect(await count(`SELECT COUNT(*) AS n FROM tasks`)).toBe(0);
  });

  it("owner writes work in live mode", async () => {
    await setMode("live");
    const res = await call("POST", "/v1/ops", { token: owner.token, body: { ops: [] } });
    expect(res.status).not.toBe(403);
  });
});

describe("import rules", () => {
  it("keeps id, code, fields, created, updated, body and docs", async () => {
    const res = await imp([entry(7, { due: "2026-12-01", checks: ["unit", "lint"] })]);
    expect(res.status).toBe(200);
    const t = await one<Obj>(`SELECT * FROM tasks WHERE id = ?1`, ulid(7));
    expect(t).toMatchObject({
      id: ulid(7), code: 7, name: "Task 7", status: "active", due: "2026-12-01",
      created: T1, updated: T2, on_deck: 0, body: "body 7", rev: 0, checks: '["lint","unit"]',
    });
    const d = await one<Obj>(`SELECT kind, name, text, updated_by FROM task_docs WHERE task_id = ?1`, ulid(7));
    expect(d).toEqual({ kind: "spec", name: "", text: "spec 7", updated_by: "import" });
  });

  it("the same payload twice: 0 new change rows, no rev change", async () => {
    const payload = [entry(1, {}, { docs: [{ kind: "attach", name: "notes.txt", text: "a" }] }), entry(2)];
    const first = (await (await imp(payload)).json()) as Obj;
    expect(first.changed).toBe(2);
    const snap = async () => ({
      tasks: (await db.prepare(`SELECT id, rev, body_rev FROM tasks ORDER BY id`).all()).results,
      docs: (await db.prepare(`SELECT task_id, kind, name, rev FROM task_docs ORDER BY 1,2,3`).all()).results,
      changes: await count(`SELECT COUNT(*) AS n FROM changes`),
    });
    const before = await snap();
    const second = (await (await imp(payload)).json()) as Obj;
    expect(second.changed).toBe(0);
    expect(await snap()).toEqual(before);
  });

  it("a changed value updates the row, bumps rev and body_rev, and adds only new seed rows", async () => {
    await imp([entry(1)]);
    const e = entry(1, { name: "Renamed" }, { body: "new body", at: { name: T1, priority: T2, status: T2 } });
    const res = (await (await imp([e])).json()) as Obj;
    expect(res.changed).toBe(1);
    const t = await one<Obj>(`SELECT name, rev, body, body_rev FROM tasks WHERE id = ?1`, ulid(1));
    expect(t).toEqual({ name: "Renamed", rev: 1, body: "new body", body_rev: 1 });
    expect(await count(`SELECT COUNT(*) AS n FROM changes WHERE entity_id = ?1`, ulid(1))).toBe(3);
  });

  it("seed rows: one per at entry, actor import, at = the stamp", async () => {
    await imp([entry(1, {}, { at: { name: T1, priority: T2, section: T1 } })]);
    const rows = (
      await db.prepare(`SELECT entity, field, new, actor, at, op_id FROM changes WHERE entity_id = ?1 ORDER BY field`)
        .bind(ulid(1)).all<Obj>()
    ).results;
    expect(rows).toEqual([
      { entity: "task", field: "name", new: "Task 1", actor: "import", at: T1, op_id: null },
      { entity: "task", field: "priority", new: "high", actor: "import", at: T2, op_id: null },
      { entity: "task", field: "section", new: "todo", actor: "import", at: T1, op_id: null },
    ]);
  });

  it("rejects a bad record and writes nothing from the request", async () => {
    const bad = entry(2, { priority: "urgent" });
    const res = await imp([entry(1), bad]);
    expect(res.status).toBe(422);
    expect(((await res.json()) as Obj).error).toBe("rejected");
    expect(await count(`SELECT COUNT(*) AS n FROM tasks`)).toBe(0);
  });

  it("rejects hub-owned fields in a record", async () => {
    expect((await imp([entry(1, { rev: 5 })])).status).toBe(422);
  });

  it("more than 20 tasks is 413", async () => {
    const res = await imp(Array.from({ length: 21 }, (_, i) => entry(i + 1)));
    expect(res.status).toBe(413);
  });

  it("a duplicate code on another id is refused", async () => {
    await imp([entry(1)]);
    const res = await imp([entry(2, { code: 1 })]);
    expect(res.status).toBe(422);
    expect(await count(`SELECT COUNT(*) AS n FROM tasks`)).toBe(1);
  });

  it("set_counter sets code_counter.next", async () => {
    const res = await call("POST", "/v1/import", { token: importer.token, body: { set_counter: 179 } });
    expect(res.status).toBe(200);
    expect(await count(`SELECT "next" AS n FROM code_counter WHERE id = 1`)).toBe(179);
    const bad = await call("POST", "/v1/import", { token: importer.token, body: { set_counter: 0 } });
    expect(bad.status).toBe(422);
  });
});

describe("prune (hub side)", () => {
  it("shadow: removes tasks, docs and seed rows that are not in the keep list", async () => {
    await imp([entry(1), entry(2)]);
    const res = await call("POST", "/v1/import", { token: importer.token, body: { prune_keep: [ulid(1)] } });
    expect(res.status).toBe(200);
    expect(((await res.json()) as Obj).pruned).toBe(1);
    expect(await count(`SELECT COUNT(*) AS n FROM tasks WHERE id = ?1`, ulid(2))).toBe(0);
    expect(await count(`SELECT COUNT(*) AS n FROM task_docs WHERE task_id = ?1`, ulid(2))).toBe(0);
    expect(await count(`SELECT COUNT(*) AS n FROM changes WHERE entity_id = ?1`, ulid(2))).toBe(0);
    expect(await count(`SELECT COUNT(*) AS n FROM tasks WHERE id = ?1`, ulid(1))).toBe(1);
  });

  it("an empty keep list is refused", async () => {
    await imp([entry(1)]);
    const res = await call("POST", "/v1/import", { token: importer.token, body: { prune_keep: [] } });
    expect(res.status).toBe(422);
    expect(await count(`SELECT COUNT(*) AS n FROM tasks`)).toBe(1);
  });

  it("live: refused with read_only and deletes nothing (negative)", async () => {
    await imp([entry(1), entry(2)]);
    await setMode("live");
    const res = await call("POST", "/v1/import", { token: importer.token, body: { prune_keep: [ulid(1)] } });
    expect(res.status).toBe(403);
    expect(((await res.json()) as Obj).error).toBe("read_only");
    expect(await count(`SELECT COUNT(*) AS n FROM tasks`)).toBe(2);
  });
});

describe("every write route in the table", () => {
  const writeRoutes = ROUTES.filter((r) => r.write && r.path !== "/v1/import");

  it("the table marks the task-data routes", () => {
    const keys = writeRoutes.map((r) => `${r.method} ${r.path}`);
    for (const k of ["POST /v1/ops", "PUT /v1/tasks/:id/body", "POST /v1/tasks/:id/notes", "PUT /v1/tasks/:id/docs/:kind",
      "POST /v1/tasks/:id/column", "DELETE /v1/tasks/:id", "POST /v1/tasks/:id/restore", "POST /v1/tasks/:id/runs",
      "POST /v1/claim", "POST /v1/runs/:id/finish"]) {
      expect(keys).toContain(k);
    }
    expect(ROUTES.find((r) => r.path === "/v1/import")?.write).toBe(true);
    expect(ROUTES.filter((r) => r.method === "GET").every((r) => !r.write)).toBe(true);
  });

  it.each(writeRoutes.map((r) => [`${r.method} ${r.path}`, r] as const))("%s -> 403 read_only in shadow", async (_k, r) => {
    const scopes = Array.isArray(r.scopes) ? (r.scopes as readonly string[]) : [];
    const concrete = scopes.find((s) => s !== "run" && s !== "service") ?? "owner";
    const who = concrete === "owner" ? owner : await makeDevice(concrete);
    const path = r.path.replace(/:\w+/g, "x");
    const res = await call(r.method, path, { token: who.token, body: {} });
    expect(res.status).toBe(403);
    expect(((await res.json()) as Obj).error).toBe("read_only");
  });
});
