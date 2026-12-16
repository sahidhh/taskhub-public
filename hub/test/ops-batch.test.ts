import { beforeAll, describe, expect, it } from "vitest";
import { handle } from "../src/index";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
const CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
const ulid = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(26)), (x, i) => CROCKFORD[i === 0 ? x % 8 : x % 32]).join("");
const CLIENT_AT = "2026-11-11T09:02:11.120Z";

type Answer = { op_id: string; status: string; result: unknown };
const create = (task: string, fields: Record<string, unknown>) => ({
  op_id: ulid(), kind: "create", task, fields, client_at: CLIENT_AT, schema: 1,
});
const set = (task: string, field: string, old: unknown, value: unknown) => ({
  op_id: ulid(), kind: "set", task, field, old, new: value, client_at: CLIENT_AT, schema: 1,
});
const send = async (token: string, ops: unknown[]) => {
  const res = await call("POST", "/v1/ops", { token, body: { ops } });
  return { res, answers: ((await res.clone().json()) as { answers: Answer[] }).answers };
};
const row = async (id: string) => db.prepare(`SELECT * FROM tasks WHERE id = ?1`).bind(id).first<Record<string, unknown>>();

let owner: TestDevice;
let device: TestDevice;
beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run(); // shadow blocking is tested elsewhere
});

describe("10 mixed ops, answers in input order", () => {
  it("create, sets, a conflict and rejects give 10 answers in order; a failed op never stops the rest", async () => {
    const a = ulid();
    const b = ulid();
    const c = ulid();
    const ops = [
      create(a, { name: "A" }), // 1 ok
      set(a, "priority", null, "high"), // 2 ok (follows the create)
      set(a, "priority", null, "low"), // 3 conflict (current is high)
      create(b, { name: "B", priority: "urgent" }), // 4 rejected:invalid
      set(b, "section", null, "idea"), // 5 parent_failed
      set(a, "code", null, 9), // 6 invalid_field
      create(c, { name: "C" }), // 7 ok
      set(c, "section", null, "idea"), // 8 ok
      set(c, "section", "idea", "nowhere"), // 9 invalid (unknown section)
      set(a, "status", "active", "done"), // 10 ok
    ];
    const { res, answers } = await send(device.token, ops);
    expect(res.status).toBe(200);
    expect(answers.map((x) => x.op_id)).toEqual(ops.map((o) => o.op_id));
    expect(answers.map((x) => x.status)).toEqual([
      "ok", "ok", "conflict", "rejected:invalid", "rejected:parent_failed",
      "rejected:invalid_field", "ok", "ok", "rejected:invalid", "ok",
    ]);
    expect(answers[2].result).toMatchObject({ current: "high", rev: 2 });
    expect(await row(a)).toMatchObject({ priority: "high", status: "done", rev: 3 });
    expect(await row(b)).toBeNull();
    expect(await row(c)).toMatchObject({ section: "idea", rev: 2 });
    // creates of one request get consecutive codes in op order
    const codes = [a, c].map((id) => (answers[id === a ? 0 : 6].result as { code: number }).code);
    expect(codes[1]).toBe(codes[0] + 1);
  });
});

describe("parent_failed", () => {
  it("same request and next request, also on replay", async () => {
    const task = ulid();
    const bad = create(task, { name: "bad", priority: "urgent" });
    const s1 = set(task, "section", null, "idea");
    const first = await send(device.token, [bad, s1]);
    expect(first.answers.map((x) => x.status)).toEqual(["rejected:invalid", "rejected:parent_failed"]);
    expect(first.answers[0].result).toBeNull(); // the internal marker never shows

    const s2 = set(task, "due", null, "2026-12-01");
    const next = await send(device.token, [s2]);
    expect(next.answers).toEqual([{ op_id: s2.op_id, status: "rejected:parent_failed", result: null }]);
    expect((await send(device.token, [bad])).answers).toEqual([first.answers[0]]);
    expect((await send(device.token, [s2])).answers).toEqual(next.answers);
    expect(await row(task)).toBeNull();
  });

  it("a rejected create for an unknown section also fails its children", async () => {
    const task = ulid();
    const first = await send(device.token, [create(task, { name: "x", section: "nowhere" })]);
    expect(first.answers[0]).toMatchObject({ status: "rejected:invalid", result: null });
    const s = set(task, "priority", null, "low");
    expect((await send(device.token, [s])).answers[0].status).toBe("rejected:parent_failed");
  });

  it("once a create for that task succeeds, sets work", async () => {
    const task = ulid();
    await send(device.token, [create(task, { name: "bad", priority: "urgent" })]);
    const ok = await send(device.token, [create(task, { name: "fixed" })]);
    expect(ok.answers[0].status).toBe("ok");
    const s = set(task, "priority", null, "low");
    expect((await send(device.token, [s])).answers[0].status).toBe("ok");
  });

  it("a set on a task nobody tried to create is rejected:invalid", async () => {
    const s = set(ulid(), "priority", null, "low");
    expect((await send(device.token, [s])).answers[0].status).toBe("rejected:invalid");
  });
});

describe("size rejects leave the other ops alone", () => {
  it("2049 bytes -> rejected:too_large; 2048 bytes is ok; the rest still apply", async () => {
    const t = ulid();
    const ops = [
      create(t, { name: "sized" }),
      set(t, "done_when", null, "x".repeat(2049)),
      set(t, "next_action", null, "y".repeat(2048)),
      set(t, "priority", null, "low"),
    ];
    const { answers } = await send(device.token, ops);
    expect(answers.map((a) => a.status)).toEqual(["ok", "rejected:too_large", "ok", "ok"]);
    expect(await row(t)).toMatchObject({ done_when: null, priority: "low", rev: 3 });
    expect(((await row(t))!.next_action as string).length).toBe(2048);
  });

  it("the limit counts bytes, not characters", async () => {
    const t = ulid();
    await send(device.token, [create(t, { name: "bytes" })]);
    const over = set(t, "done_when", null, "€".repeat(683)); // 2049 bytes
    const fits = set(t, "next_action", null, "€".repeat(682)); // 2046 bytes
    const { answers } = await send(device.token, [over, fits]);
    expect(answers.map((a) => a.status)).toEqual(["rejected:too_large", "ok"]);
  });
});

describe("probe route", () => {
  it("is 404 when ENABLE_PROBE is unset, for any token or none", async () => {
    for (const token of [undefined, owner.token, device.token]) {
      const res = await call("POST", "/v1/_probe/batches", { token, body: { n: 5 } });
      expect(res.status).toBe(404);
      expect(((await res.json()) as { error: string }).error).toBe("not_found");
    }
    const bad = await call("POST", "/v1/_probe/batches", { token: owner.token, headers: {}, body: { n: 5 } });
    expect(bad.status).toBe(404);
  });

  const probe = (token: string | undefined, body: unknown, flag = "1") =>
    handle(
      new Request("http://hub.test/v1/_probe/batches", {
        method: "POST",
        headers: { ...(token ? { authorization: `Bearer ${token}` } : {}), "content-type": "application/json" },
        body: JSON.stringify(body),
      }),
      { DB: db, ENABLE_PROBE: flag },
      { waitUntil() {}, passThroughOnException() {} } as unknown as ExecutionContext,
    );

  it("with the flag: owner only, n from 1 to 100, runs n batches and drops the scratch table", async () => {
    expect((await probe(undefined, { n: 5 })).status).toBe(401);
    expect((await probe(device.token, { n: 5 })).status).toBe(403);
    for (const n of [0, 101, 1.5, "5"]) expect((await probe(owner.token, { n })).status, String(n)).toBe(422);
    const res = await probe(owner.token, { n: 50 });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, requested: 50, completed: 50, statements_per_batch: 5, error: null });
    const t = await db.prepare(`SELECT name FROM sqlite_master WHERE name = '_probe_scratch'`).first();
    expect(t).toBeNull();
  });

  it("a flag other than 1 keeps the route off", async () => {
    expect((await probe(owner.token, { n: 5 }, "0")).status).toBe(404);
  });
});

describe("envelope", () => {
  it("exactly 40 ops run; 41 are refused", async () => {
    const t = ulid();
    const max = [create(t, { name: "forty" }), ...Array.from({ length: 39 }, (_, i) => set(t, "priority", i === 0 ? null : (i % 2 ? "low" : "med"), i % 2 ? "med" : "low"))];
    expect(max).toHaveLength(40);
    const r40 = await send(owner.token, max);
    expect(r40.answers).toHaveLength(40);
    expect(r40.answers.every((a: { status: string }) => a.status === "ok")).toBe(true);
    const r41 = await send(owner.token, [...max, set(t, "section", null, "idea")]);
    expect(r41.res.status).toBe(413);
  });
});
