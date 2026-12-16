import { beforeAll, describe, expect, it } from "vitest";
import { setClock } from "../src/clock";
import { DEV, call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
const CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
const ulid = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(26)), (x, i) => CROCKFORD[i === 0 ? x % 8 : x % 32]).join("");
const CLIENT_AT = "2026-11-11T09:02:11.120Z";

type Answer = { op_id: string; status: string; result: unknown };
const set = (task: string, field: string, old: unknown, value: unknown, extra: Record<string, unknown> = {}) => ({
  op_id: ulid(), kind: "set", task, field, old, new: value, client_at: CLIENT_AT, schema: 1, ...extra,
});
const send = async (token: string, ops: unknown[]) => {
  const res = await call("POST", "/v1/ops", { token, body: { ops } });
  return { res, answers: ((await res.clone().json()) as { answers: Answer[] }).answers };
};
const row = async (id: string) => (await db.prepare(`SELECT * FROM tasks WHERE id = ?1`).bind(id).first<Record<string, unknown>>())!;
const changesOf = async (task: string) =>
  (await db.prepare(`SELECT field, old, new, actor, op_id, client_at, at FROM changes WHERE entity_id = ?1 ORDER BY seq`).bind(task).all<Record<string, unknown>>()).results;

async function seed(fields: Record<string, unknown> = {}) {
  const t: Record<string, unknown> = { id: ulid(), name: "seeded", rev: 1, section: "working", priority: "high", ...fields };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  return t.id as string;
}

let owner: TestDevice;
let device: TestDevice;
beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run(); // shadow blocking is tested elsewhere
});

describe("interleaving: concurrent sets of one field", () => {
  it("same old, different new: exactly 1 ok, 1 conflict with the winner's value, 1 change row", async () => {
    const id = await seed({ section: "working" });
    const a = set(id, "section", "working", "pending");
    const b = set(id, "section", "working", "idea");
    const [ra, rb] = await Promise.all([send(device.token, [a]), send(device.token, [b])]);
    const got = [ra.answers[0], rb.answers[0]];
    expect(got.map((x) => x.status).sort()).toEqual(["conflict", "ok"]);
    const ok = got.find((x) => x.status === "ok")!;
    const lost = got.find((x) => x.status === "conflict")!;
    const winner = ok.op_id === a.op_id ? "pending" : "idea";
    expect(ok.result).toEqual({ current: winner, rev: 2 });
    expect(lost.result).toEqual({ current: winner, rev: 2 });
    expect((await row(id)).section).toBe(winner);
    expect((await row(id)).rev).toBe(2);
    expect(await changesOf(id)).toHaveLength(1);
  });

  it("6 parallel sets with the same old: 1 ok, 5 conflict, rev +1", async () => {
    const id = await seed({ priority: "low" });
    const ops = ["high", "med", "low", "high", "med", "high"].map((v, i) => set(id, "priority", "low", i === 2 ? "med" : v));
    const rs = await Promise.all(ops.map((o) => send(owner.token, [o])));
    const statuses = rs.map((r) => r.answers[0].status);
    expect(statuses.filter((s) => s === "ok")).toHaveLength(1);
    expect(statuses.filter((s) => s === "conflict")).toHaveLength(5);
    expect((await row(id)).rev).toBe(2);
    expect(await changesOf(id)).toHaveLength(1);
  });

  it("different fields on one task do not collide", async () => {
    const id = await seed({ section: "working", priority: "high" });
    const [r1, r2] = await Promise.all([
      send(device.token, [set(id, "priority", "high", "med")]),
      send(device.token, [set(id, "section", "working", "todo")]),
    ]);
    expect([r1.answers[0].status, r2.answers[0].status]).toEqual(["ok", "ok"]);
    expect(await row(id)).toMatchObject({ priority: "med", section: "todo", rev: 3 });
  });
});

describe("replay returns the first stored answer", () => {
  it("after the value changed", async () => {
    const id = await seed({ section: "working" });
    const op = set(id, "section", "working", "pending");
    const first = await send(device.token, [op]);
    expect(first.answers[0]).toEqual({ op_id: op.op_id, status: "ok", result: { current: "pending", rev: 2 } });
    await send(owner.token, [set(id, "section", "pending", "idea")]);
    const again = await send(device.token, [op]);
    expect(again.answers).toEqual(first.answers); // not {current: "idea", rev: 3}
    expect((await row(id)).section).toBe("idea");
    expect(await changesOf(id)).toHaveLength(2);
  });

  it("a stored conflict stays a conflict even when a retry would now succeed", async () => {
    const id = await seed({ section: "todo" });
    const op = set(id, "section", "working", "pending");
    const first = await send(device.token, [op]);
    expect(first.answers[0].status).toBe("conflict");
    await send(owner.token, [set(id, "section", "todo", "working")]); // now old matches
    const again = await send(device.token, [op]);
    expect(again.answers).toEqual(first.answers);
    expect((await row(id)).section).toBe("working");
  });

  it("the same op_id twice in one request changes once", async () => {
    const id = await seed({ section: "working" });
    const op = set(id, "section", "working", "pending");
    const { answers } = await send(device.token, [op, op]);
    expect(answers[0]).toEqual(answers[1]);
    expect((await row(id)).rev).toBe(2);
  });
});

describe("negatives", () => {
  const untouched = async (id: string, before: Record<string, unknown>) => {
    expect(await row(id)).toEqual(before);
    expect(await changesOf(id)).toHaveLength(0);
  };
  const rejects = async (token: string, id: string, op: ReturnType<typeof set>, status: string, result: unknown = null) => {
    const before = await row(id);
    const { answers } = await send(token, [op]);
    expect(answers).toEqual([{ op_id: op.op_id, status, result }]);
    await untouched(id, before);
    const again = await send(token, [op]);
    expect(again.answers).toEqual(answers);
  };

  it("hub-only and endpoint fields -> rejected:invalid_field (before scope checks)", async () => {
    const id = await seed();
    for (const f of ["code", "rev", "updated", "body", "column", "inbox", "deleted_at", "notion_id", "completed_on", "nope"]) {
      await rejects(device.token, id, set(id, f, null, "x"), "rejected:invalid_field");
    }
    await rejects(owner.token, id, set(id, "code", null, 5), "rejected:invalid_field");
  });

  it("device sets model -> rejected:forbidden; owner may", async () => {
    const id = await seed();
    await rejects(device.token, id, set(id, "model", null, "opus"), "rejected:forbidden");
    const ok = await send(owner.token, [set(id, "model", null, "opus")]);
    expect(ok.answers[0].status).toBe("ok");
  });

  it("device and web set private=false -> rejected:forbidden; owner may", async () => {
    const id = await seed({ private: 1 });
    await rejects(device.token, id, set(id, "private", true, false), "rejected:forbidden");
    const web = await makeDevice("web");
    await rejects(web.token, id, set(id, "private", true, false), "rejected:forbidden");
    const ok = await send(owner.token, [set(id, "private", true, false)]);
    expect(ok.answers[0]).toMatchObject({ status: "ok", result: { current: false, rev: 2 } });
    expect((await row(id)).private).toBe(0);
  });

  it("private=true on a delegated task -> rejected:delegated; after clearing delegate it is ok", async () => {
    const id = await seed({ delegate: 1, runner: "runner-a" });
    await rejects(owner.token, id, set(id, "private", false, true), "rejected:delegated");
    const clear = await send(owner.token, [set(id, "delegate", true, null)]);
    expect(clear.answers[0]).toMatchObject({ status: "ok", result: { current: null } });
    const ok = await send(owner.token, [set(id, "private", false, true)]);
    expect(ok.answers[0].status).toBe("ok");
  });

  it("set delegate on a private task -> rejected:delegated; non-private accepts; clearing delegate on private works", async () => {
    const privId = await seed({ private: 1 });
    await rejects(owner.token, privId, set(privId, "delegate", null, true), "rejected:delegated");
    expect((await row(privId)).delegate).toBeNull();

    const pubId = await seed({ private: 0 });
    const ok = await send(owner.token, [set(pubId, "delegate", null, true)]);
    expect(ok.answers[0].status).toBe("ok");
    expect((await row(pubId)).delegate).toBe(1);

    const privDelId = await seed({ private: 1, delegate: 1 });
    const clear = await send(owner.token, [set(privDelId, "delegate", true, null)]);
    expect(clear.answers[0].status).toBe("ok");
    expect((await row(privDelId)).delegate).toBeNull();
  });

  it("freeze scope: model and private=false -> rejected:forbidden; private=true and section are ok", async () => {
    const freeze = await makeDevice("service:freeze");
    const id = await seed({ private: 1, section: "working" });
    await rejects(freeze.token, id, set(id, "model", null, "opus"), "rejected:forbidden");
    await rejects(freeze.token, id, set(id, "private", true, false), "rejected:forbidden");
    expect((await send(freeze.token, [set(id, "section", "working", "todo")])).answers[0].status).toBe("ok");
    expect((await send(freeze.token, [set(id, "private", true, true)])).answers[0].status).toBe("ok");
  });

  it("unknown section or project id -> rejected:invalid", async () => {
    const id = await seed({ section: "working" });
    await rejects(device.token, id, set(id, "section", "working", "nowhere"), "rejected:invalid");
    await rejects(device.token, id, set(id, "project", null, "ghost"), "rejected:invalid");
  });

  it("soft-deleted task -> rejected:deleted with the current value and rev", async () => {
    const id = await seed({ section: "todo", deleted_at: "2026-11-01T00:00:00.000Z", rev: 4 });
    await rejects(device.token, id, set(id, "section", "todo", "pending"), "rejected:deleted", { current: "todo", rev: 4 });
  });

  it("unknown task id -> rejected:invalid (not rejected:deleted)", async () => {
    const op = set(ulid(), "section", null, "todo");
    const { answers } = await send(device.token, [op]);
    expect(answers).toEqual([{ op_id: op.op_id, status: "rejected:invalid", result: null }]);
  });

  it("bad values: enum, name too long, text over 2 KB, non-canonical list, bad old, bad task id", async () => {
    const id = await seed();
    await rejects(device.token, id, set(id, "priority", "high", "urgent"), "rejected:invalid");
    await rejects(device.token, id, set(id, "name", "seeded", "n".repeat(257)), "rejected:too_large");
    await rejects(device.token, id, set(id, "done_when", null, "x".repeat(2049)), "rejected:too_large");
    await rejects(owner.token, id, set(id, "checks", null, '["unit", "lint"]'), "rejected:invalid");
    await rejects(device.token, id, set(id, "priority", { a: 1 }, "low"), "rejected:invalid");
    const op = set("short", "priority", "high", "low");
    expect((await send(device.token, [op])).answers[0].status).toBe("rejected:invalid");
  });

  it("a set after a rejected create in the same request -> rejected:parent_failed", async () => {
    const task = ulid();
    const bad = { op_id: ulid(), kind: "create", task, fields: { name: "x", priority: "urgent" }, client_at: CLIENT_AT, schema: 1 };
    const { answers } = await send(device.token, [bad, set(task, "section", null, "idea")]);
    expect(answers.map((a) => a.status)).toEqual(["rejected:invalid", "rejected:parent_failed"]);
  });

  it("worker scope cannot reach /ops", async () => {
    const worker = await makeDevice("worker");
    const id = await seed();
    const { res } = await send(worker.token, [set(id, "section", "working", "todo")]);
    expect(res.status).toBe(403);
  });
});

describe("status=done sets completed_on", () => {
  it("done: completed_on = UTC date, rev +1, one change row", async () => {
    const id = await seed({ status: "active" });
    const t = Date.parse("2026-12-24T23:59:30.000Z");
    setClock(DEV, t);
    try {
      const op = set(id, "status", "active", "done");
      const { answers } = await send(device.token, [op]);
      expect(answers[0]).toEqual({ op_id: op.op_id, status: "ok", result: { current: "done", rev: 2 } });
    } finally {
      setClock(DEV, null);
    }
    expect(await row(id)).toMatchObject({ status: "done", completed_on: "2026-12-24", rev: 2, updated: "2026-12-24T23:59:30.000Z" });
    const ch = await changesOf(id);
    expect(ch).toEqual([{ field: "status", old: "active", new: "done", actor: device.id, op_id: expect.any(String), client_at: CLIENT_AT, at: "2026-12-24T23:59:30.000Z" }]);
  });

  it("leaving done keeps completed_on; other statuses do not set it", async () => {
    const id = await seed({ status: "done", completed_on: "2026-01-02" });
    await send(device.token, [set(id, "status", "done", "active")]);
    expect(await row(id)).toMatchObject({ status: "active", completed_on: "2026-01-02" });
    const other = await seed({ status: "active" });
    await send(device.token, [set(other, "status", "active", "closed")]);
    expect((await row(other)).completed_on).toBeNull();
  });

  it("a conflicting done does not set completed_on", async () => {
    const id = await seed({ status: "closed" });
    const { answers } = await send(device.token, [set(id, "status", "active", "done")]);
    expect(answers[0].status).toBe("conflict");
    expect((await row(id)).completed_on).toBeNull();
  });
});

describe("null values", () => {
  it("set section to null on a task -> ok", async () => {
    const id = await seed({ section: "working" });
    const { answers } = await send(device.token, [set(id, "section", "working", null)]);
    expect(answers[0]).toMatchObject({ status: "ok", result: { current: null, rev: 2 } });
    expect((await row(id)).section).toBeNull();
  });

  it("a task with a null section can be set from null; a null project is ok", async () => {
    const id = await seed({ section: null });
    expect((await send(device.token, [set(id, "section", null, "idea")])).answers[0].status).toBe("ok");
    expect((await send(device.token, [set(id, "project", null, null)])).answers[0].status).toBe("ok");
  });
});

describe("other set behavior", () => {
  it("the change row has old, new, actor, op_id, client_at and hub time", async () => {
    const id = await seed({ priority: "high" });
    const t = Date.parse("2026-12-01T01:02:03.004Z");
    setClock(DEV, t);
    try {
      const op = set(id, "priority", "high", "low");
      await send(device.token, [op]);
      const [ch] = await changesOf(id);
      expect(ch).toEqual({ field: "priority", old: "high", new: "low", actor: device.id, op_id: op.op_id, client_at: CLIENT_AT, at: "2026-12-01T01:02:03.004Z" });
      expect((await row(id)).updated).toBe("2026-12-01T01:02:03.004Z");
    } finally {
      setClock(DEV, null);
    }
  });

  it("bool, delegate and list fields round-trip with JSON values in the answer", async () => {
    const id = await seed({ on_deck: 0 });
    const a = await send(device.token, [set(id, "on_deck", false, true)]);
    expect(a.answers[0].result).toEqual({ current: true, rev: 2 });
    expect((await row(id)).on_deck).toBe(1);
    const d = await send(device.token, [set(id, "delegate", null, true)]);
    expect(d.answers[0].result).toEqual({ current: true, rev: 3 });
    expect((await row(id)).delegate).toBe(1);
    const l = await send(device.token, [set(id, "checks", null, '["lint","unit"]')]);
    expect(l.answers[0].result).toEqual({ current: '["lint","unit"]', rev: 4 });
    const nonCanon = await send(device.token, [set(id, "checks", '["unit","lint"]', '["a"]')]);
    expect(nonCanon.answers[0].status).toBe("conflict");
  });

  it("a known project and an archived section are accepted (A-02)", async () => {
    await call("POST", "/v1/projects", { token: owner.token, body: { id: "proj-b", label: "Project B" } });
    await call("PATCH", "/v1/sections/backlog", { token: owner.token, body: { archived: true } });
    const id = await seed({ section: "working" });
    expect((await send(device.token, [set(id, "project", null, "proj-b")])).answers[0].status).toBe("ok");
    expect((await send(device.token, [set(id, "section", "working", "backlog")])).answers[0].status).toBe("ok");
  });

  it("web and owner scopes may set fields", async () => {
    const web = await makeDevice("web");
    const id = await seed({ priority: "high" });
    expect((await send(web.token, [set(id, "priority", "high", "med")])).answers[0].status).toBe("ok");
    expect((await send(owner.token, [set(id, "priority", "med", "low")])).answers[0].status).toBe("ok");
  });

  it("10 ops in one request run in order", async () => {
    const id = await seed({ priority: "low" });
    const seq = ["low", "med", "high", "low", "med", "high", "low", "med", "high", "low"];
    const ops = seq.slice(1).map((v, i) => set(id, "priority", seq[i], v));
    ops.push(set(id, "priority", "low", "med"));
    const { answers } = await send(device.token, ops);
    expect(answers.every((a) => a.status === "ok")).toBe(true);
    expect((await row(id)).rev).toBe(11);
  });
});

describe("checks and blocked_by NULL vs []", () => {
  it("create a task, set checks with old '[]' returns ok", async () => {
    const id = ulid();
    const create = { op_id: ulid(), kind: "create", task: id, fields: { name: "new-task" }, client_at: CLIENT_AT, schema: 1 };
    await send(device.token, [create]);
    const { answers } = await send(device.token, [set(id, "checks", "[]", '["unit"]')]);
    expect(answers[0].status).toBe("ok");
    expect(answers[0].result).toEqual({ current: '["unit"]', rev: 2 });
  });

  it("second new task with old null returns ok", async () => {
    const id = ulid();
    const create = { op_id: ulid(), kind: "create", task: id, fields: { name: "new-task-2" }, client_at: CLIENT_AT, schema: 1 };
    await send(device.token, [create]);
    const { answers } = await send(device.token, [set(id, "checks", null, '["unit"]')]);
    expect(answers[0].status).toBe("ok");
    expect(answers[0].result).toEqual({ current: '["unit"]', rev: 2 });
  });

  it("wrong old returns conflict with current COALESCE []", async () => {
    const id = ulid();
    const create = { op_id: ulid(), kind: "create", task: id, fields: { name: "new-task-3" }, client_at: CLIENT_AT, schema: 1 };
    await send(device.token, [create]);
    const { answers } = await send(device.token, [set(id, "checks", '["x"]', '["unit"]')]);
    expect(answers[0].status).toBe("conflict");
    expect(answers[0].result).toEqual({ current: "[]", rev: 1 });
  });

  it("non-list field keeps old behavior", async () => {
    const id = ulid();
    const create = { op_id: ulid(), kind: "create", task: id, fields: { name: "new-task-4", done_when: null }, client_at: CLIENT_AT, schema: 1 };
    await send(device.token, [create]);
    const { answers } = await send(device.token, [set(id, "done_when", "", "new-done")]);
    expect(answers[0].status).toBe("conflict");
  });

  it("set private=true is rejected while an active run exists", async () => {
    const id = await seed({ private: 0, delegate: null });
    await db.prepare(`INSERT INTO runs(id, task_id, state) VALUES(?1, ?2, 'running')`).bind(ulid(), id).run();
    const { answers } = await send(owner.token, [set(id, "private", false, true)]);
    expect(answers[0].status).toBe("rejected:delegated");
    expect((await row(id)).private).toBe(0);
  });
});
