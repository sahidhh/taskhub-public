import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { setClock } from "../src/clock";
import { DEV, call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
let owner: TestDevice;
let device: TestDevice;
let web: TestDevice;
let n = 0;
const DAY = 24 * 60 * 60 * 1000;

async function seed(fields: Obj = {}) {
  const t: Obj = { id: `dr-${++n}`, name: "seeded", rev: 1, ...fields };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  return t.id as string;
}
const row = async (id: string) => (await db.prepare(`SELECT * FROM tasks WHERE id = ?1`).bind(id).first<Obj>())!;
const changesOf = async (id: string) =>
  (await db.prepare(`SELECT field, old, new, actor FROM changes WHERE entity_id = ?1 ORDER BY seq`).bind(id).all<Obj>()).results;
const del = (id: string, token = owner.token) => call("DELETE", `/v1/tasks/${id}`, { token });
const restore = (id: string, token = device.token) => call("POST", `/v1/tasks/${id}/restore`, { token });
const listIds = async () => {
  const r = await call("GET", "/v1/tasks?limit=500", { token: owner.token });
  return ((await r.json()) as { tasks: { id: string }[] }).tasks.map((t) => t.id);
};

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  web = await makeDevice("web");
});
afterEach(() => setClock(DEV, null));

describe("delete hides, restore brings back", () => {
  it("owner delete: out of the list, 404 on detail, rev +1, change row", async () => {
    const id = await seed({ rev: 4 });
    expect(await listIds()).toContain(id);
    const res = await del(id);
    expect(res.status).toBe(200);
    const b = (await res.json()) as { rev: number; deleted_at: string };
    expect(b.rev).toBe(5);
    expect(await listIds()).not.toContain(id);
    for (const t of [owner, device, web]) {
      expect((await call("GET", `/v1/tasks/${id}`, { token: t.token })).status).toBe(404);
    }
    expect(await row(id)).toMatchObject({ rev: 5, deleted_at: b.deleted_at, updated: b.deleted_at });
    expect(await changesOf(id)).toEqual([{ field: "deleted_at", old: null, new: b.deleted_at, actor: owner.id }]);
  });

  it("restore (device, web, owner): back in list and detail, rev +1 again, change row", async () => {
    for (const who of [device, web, owner]) {
      const id = await seed({ rev: 1 });
      const d = (await (await del(id)).json()) as { deleted_at: string };
      const res = await restore(id, who.token);
      expect(res.status).toBe(200);
      expect(await res.json()).toEqual({ rev: 3 });
      expect(await listIds()).toContain(id);
      expect((await call("GET", `/v1/tasks/${id}`, { token: device.token })).status).toBe(200);
      expect((await row(id)).deleted_at).toBeNull();
      expect(await changesOf(id)).toEqual([
        { field: "deleted_at", old: null, new: d.deleted_at, actor: owner.id },
        { field: "deleted_at", old: d.deleted_at, new: null, actor: who.id },
      ]);
    }
  });

  it("restore just inside 30 days works", async () => {
    const id = await seed();
    const t0 = Date.now();
    setClock(DEV, t0);
    await del(id);
    setClock(DEV, t0 + 30 * DAY - 1000);
    expect((await restore(id)).status).toBe(200);
  });
});

describe("negatives", () => {
  it("device, web and no token cannot DELETE -> 403 / 401; task stays", async () => {
    const id = await seed();
    expect((await del(id, device.token)).status).toBe(403);
    expect((await del(id, web.token)).status).toBe(403);
    expect((await call("DELETE", `/v1/tasks/${id}`)).status).toBe(401);
    expect((await row(id)).deleted_at).toBeNull();
    expect(await changesOf(id)).toHaveLength(0);
  });

  it("restore after 30 days -> 422; task stays deleted, no change row", async () => {
    const id = await seed();
    const t0 = Date.now();
    setClock(DEV, t0);
    await del(id);
    const before = await row(id);
    setClock(DEV, t0 + 30 * DAY + 1000);
    const res = await restore(id);
    expect(res.status).toBe(422);
    expect(((await res.json()) as { error: string }).error).toBe("rejected");
    expect(await row(id)).toEqual(before);
    expect(await changesOf(id)).toHaveLength(1);
  });

  it("second delete -> 404 and no extra rev or change row", async () => {
    const id = await seed();
    expect((await del(id)).status).toBe(200);
    const before = await row(id);
    expect((await del(id)).status).toBe(404);
    expect(await row(id)).toEqual(before);
    expect(await changesOf(id)).toHaveLength(1);
  });

  it("unknown id -> 404 on delete and restore; restore of a live task -> 404", async () => {
    expect((await del("nope-1")).status).toBe(404);
    expect((await restore("nope-1")).status).toBe(404);
    const id = await seed();
    expect((await restore(id)).status).toBe(404);
    expect((await row(id)).rev).toBe(1);
    expect(await changesOf(id)).toHaveLength(0);
  });

  it("second restore -> 404", async () => {
    const id = await seed();
    await del(id);
    expect((await restore(id)).status).toBe(200);
    expect((await restore(id)).status).toBe(404);
    expect((await row(id)).rev).toBe(3);
  });

  it("a set op on a deleted task answers rejected:deleted", async () => {
    const id = await seed({ id: "01JCV0000000000000000000AB", section: "todo" });
    await del(id);
    const res = await call("POST", "/v1/ops", {
      token: device.token,
      body: {
        ops: [
          {
            op_id: "01JCV0000000000000000000AA",
            kind: "set",
            task: id,
            field: "section",
            old: "todo",
            new: "pending",
            client_at: "2026-11-11T09:02:11.120Z",
            schema: 1,
          },
        ],
      },
    });
    const body = (await res.json()) as { answers: { status: string }[] };
    expect(body.answers[0].status).toBe("rejected:deleted");
  });
});
