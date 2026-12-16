import { beforeAll, describe, expect, it } from "vitest";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
let owner: TestDevice;
let device: TestDevice;
let n = 0;

async function seed(fields: Obj = {}) {
  const t: Obj = { id: `dc-${++n}`, name: "seeded", rev: 1, ...fields };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  return t.id as string;
}
const put = (id: string, kind: string, body: unknown, who = owner) =>
  call("PUT", `/v1/tasks/${id}/docs/${kind}`, { token: who.token, body });
const get = (id: string, kind: string, who = owner) => call("GET", `/v1/tasks/${id}/docs/${kind}`, { token: who.token });
const docChanges = async (id: string) =>
  (await db.prepare(`SELECT field, new, actor FROM changes WHERE entity = 'doc' AND entity_id = ?1 ORDER BY seq`).bind(id).all<Obj>()).results;

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
});

describe("create and update", () => {
  it("base_rev 0 creates rev 1, base_rev 1 gives rev 2, updated_by is the caller", async () => {
    const id = await seed();
    const a = await put(id, "spec", { base_rev: 0, text: "first" }, owner);
    expect(a.status).toBe(200);
    expect(await a.json()).toMatchObject({ rev: 1, size: 5, updated_by: owner.id });
    const b = await put(id, "spec", { base_rev: 1, text: "second ü" }, device);
    expect(b.status).toBe(200);
    expect(await b.json()).toMatchObject({ rev: 2, size: 9, updated_by: device.id });
    const r = await get(id, "spec", owner);
    expect(await r.json()).toMatchObject({ kind: "spec", rev: 2, text: "second ü", size: 9, updated_by: device.id });
    expect(await docChanges(id)).toEqual([
      { field: "spec", new: "first", actor: owner.id },
      { field: "spec", new: "second ü", actor: device.id },
    ]);
  });

  it("plan and attach kinds are separate docs with their own rev", async () => {
    const id = await seed();
    expect((await put(id, "plan", { base_rev: 0, text: "p" })).status).toBe(200);
    expect((await put(id, "attach:notes.md", { base_rev: 0, text: "a" })).status).toBe(200);
    expect((await put(id, "attach:other", { base_rev: 0, text: "b" })).status).toBe(200);
    expect(await (await get(id, "attach:notes.md")).json()).toMatchObject({ kind: "attach:notes.md", rev: 1, text: "a" });
    const rows = await db.prepare(`SELECT kind, name FROM task_docs WHERE task_id = ?1 ORDER BY kind, name`).bind(id).all<Obj>();
    expect(rows.results).toEqual([
      { kind: "attach", name: "notes.md" },
      { kind: "attach", name: "other" },
      { kind: "plan", name: "" },
    ]);
  });

  it("GET of a doc that does not exist is 404", async () => {
    const id = await seed();
    expect((await get(id, "spec")).status).toBe(404);
  });
});

describe("conflicts", () => {
  it("stale base_rev: 409 with current text and rev, no change row, no write", async () => {
    const id = await seed();
    await put(id, "spec", { base_rev: 0, text: "v1" });
    await put(id, "spec", { base_rev: 1, text: "v2" });
    const res = await put(id, "spec", { base_rev: 1, text: "lost" });
    expect(res.status).toBe(409);
    const b = (await res.json()) as { error: string; current: Obj };
    expect(b.error).toBe("conflict");
    expect(b.current).toEqual({ text: "v2", rev: 2 });
    expect((await docChanges(id)).length).toBe(2);
  });

  it("create (base_rev 0) when the doc exists: 409 with current", async () => {
    const id = await seed();
    await put(id, "plan", { base_rev: 0, text: "keep" });
    const res = await put(id, "plan", { base_rev: 0, text: "again" });
    expect(res.status).toBe(409);
    expect(((await res.json()) as { current: Obj }).current).toEqual({ text: "keep", rev: 1 });
    expect((await docChanges(id)).length).toBe(1);
  });

  it("update (base_rev 3) of a doc that does not exist: 409 and nothing is created", async () => {
    const id = await seed();
    const res = await put(id, "spec", { base_rev: 3, text: "x" });
    expect(res.status).toBe(409);
    expect(((await res.json()) as { current: Obj }).current).toEqual({ text: "", rev: 0 });
    expect((await get(id, "spec")).status).toBe(404);
  });

  it("two parallel writes at the same base_rev: one wins, one conflicts", async () => {
    const id = await seed();
    await put(id, "spec", { base_rev: 0, text: "v1" });
    const rs = await Promise.all([put(id, "spec", { base_rev: 1, text: "A" }), put(id, "spec", { base_rev: 1, text: "B" })]);
    expect(rs.map((r) => r.status).sort()).toEqual([200, 409]);
    expect(((await (await get(id, "spec")).json()) as { rev: number }).rev).toBe(2);
    expect((await docChanges(id)).length).toBe(2);
  });
});

describe("limits, names, deleted tasks", () => {
  it("64 KB is accepted, 64 KB + 1 byte is 413 (bytes, not characters)", async () => {
    const id = await seed();
    expect((await put(id, "spec", { base_rev: 0, text: "a".repeat(65536) })).status).toBe(200);
    const big = await put(id, "plan", { base_rev: 0, text: "a".repeat(65537) });
    expect(big.status).toBe(413);
    expect(((await big.json()) as { error: string }).error).toBe("too_large");
    // 32769 two-byte chars = 65538 bytes
    expect((await put(id, "attach:x", { base_rev: 0, text: "é".repeat(32769) })).status).toBe(413);
    expect((await get(id, "plan")).status).toBe(404);
  });

  it("bad attach name or kind: 422", async () => {
    const id = await seed();
    for (const kind of ["attach:", "attach:a%20b", "attach:a%2Fb", `attach:${"a".repeat(65)}`, "attach:%C3%BC", "notes", "attach", "attach:.", "attach:..", "attach:%2E%2E", "attach:..."]) {
      const res = await put(id, kind, { base_rev: 0, text: "x" });
      expect(res.status, kind).toBe(422);
      expect((await get(id, kind)).status, kind).toBe(422);
    }
    expect((await put(id, `attach:${"a".repeat(64)}`, { base_rev: 0, text: "x" })).status).toBe(200);
    for (const bad of [".hidden", ".git", ".gitignore", "..", "."]) expect((await put(id, `attach:${bad}`, { base_rev: 0, text: "x" })).status).toBe(422);
    expect((await put(id, "attach:A.b_c-1", { base_rev: 0, text: "x" })).status).toBe(200);
  });

  it("bad request body: 422", async () => {
    const id = await seed();
    for (const body of [{}, { base_rev: -1, text: "x" }, { base_rev: 1.5, text: "x" }, { base_rev: 0, text: 5 }, [1]]) {
      expect((await put(id, "spec", body)).status).toBe(422);
    }
  });

  it("deleted or unknown task: 404 on GET and PUT, nothing written", async () => {
    const id = await seed();
    await put(id, "spec", { base_rev: 0, text: "x" });
    await db.prepare(`UPDATE tasks SET deleted_at = '2026-01-01T00:00:00.000Z' WHERE id = ?1`).bind(id).run();
    expect((await get(id, "spec")).status).toBe(404);
    expect((await put(id, "spec", { base_rev: 1, text: "y" })).status).toBe(404);
    const gone = await seed({ deleted_at: "2026-01-01T00:00:00.000Z" });
    expect((await put(gone, "spec", { base_rev: 0, text: "y" })).status).toBe(404);
    expect((await get("no-such-task", "spec")).status).toBe(404);
    expect((await put("no-such-task", "spec", { base_rev: 0, text: "y" })).status).toBe(404);
    expect(await docChanges(gone)).toEqual([]);
    expect(await db.prepare(`SELECT 1 FROM task_docs WHERE task_id = ?1`).bind(gone).first()).toBeNull();
  });

  it("scope: worker token is refused, no token is 401", async () => {
    const id = await seed();
    const worker = await makeDevice("worker");
    expect((await put(id, "spec", { base_rev: 0, text: "x" }, worker)).status).toBe(403);
    expect((await call("GET", `/v1/tasks/${id}/docs/spec`)).status).toBe(401);
  });
});
