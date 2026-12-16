import { beforeAll, describe, expect, it } from "vitest";
import opsVectors from "../../schema/vectors/ops.json";
import { setClock } from "../src/clock";
import { DEV, call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
const CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
const ulid = () => {
  const b = crypto.getRandomValues(new Uint8Array(26));
  return Array.from(b, (x, i) => CROCKFORD[i === 0 ? x % 8 : x % 32]).join("");
};
const CLIENT_AT = "2026-11-11T09:02:11.120Z";

type Answer = { op_id: string; status: string; result: unknown };
const create = (fields: Record<string, unknown>, extra: Record<string, unknown> = {}) => ({
  op_id: ulid(), kind: "create", task: ulid(), fields, client_at: CLIENT_AT, schema: 1, ...extra,
});
const send = async (token: string, ops: unknown[]) => {
  const res = await call("POST", "/v1/ops", { token, body: { ops } });
  return { res, body: (await res.clone().json()) as { answers: Answer[] } & { error?: string } };
};
const one = async (n: string) => (await db.prepare(n).first<Record<string, unknown>>())!;
const nextCode = async () => (await one(`SELECT "next" AS n FROM code_counter WHERE id = 1`)).n as number;
const count = async (table: string) => (await one(`SELECT COUNT(*) AS n FROM ${table}`)).n as number;

let owner: TestDevice;
let device: TestDevice;
beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run(); // shadow blocking is tested elsewhere
});

describe("interleaving: concurrent creates", () => {
  it("2 parallel creates get 2 different consecutive codes", async () => {
    const start = await nextCode();
    const a = create({ name: "parallel a" });
    const b = create({ name: "parallel b" });
    const [ra, rb] = await Promise.all([send(device.token, [a]), send(device.token, [b])]);
    const codes = [ra, rb].map((r) => (r.body.answers[0].result as { code: number }).code).sort((x, y) => x - y);
    expect(codes).toEqual([start, start + 1]);
    expect(await nextCode()).toBe(start + 2);
    const rows = await db.prepare(`SELECT id, code FROM tasks WHERE id IN (?1, ?2)`).bind(a.task, b.task).all();
    expect(rows.results).toHaveLength(2);
  });

  it("8 parallel creates get 8 distinct consecutive codes", async () => {
    const start = await nextCode();
    const ops = Array.from({ length: 8 }, (_, i) => create({ name: `burst ${i}` }));
    const rs = await Promise.all(ops.map((o) => send(owner.token, [o])));
    const codes = rs.map((r) => (r.body.answers[0].result as { code: number }).code).sort((x, y) => x - y);
    expect(codes).toEqual(Array.from({ length: 8 }, (_, i) => start + i));
  });

  it("one request with 3 creates gives consecutive codes in op order", async () => {
    const start = await nextCode();
    const { body } = await send(device.token, [create({ name: "o1" }), create({ name: "o2" }), create({ name: "o3" })]);
    expect(body.answers.map((a) => (a.result as { code: number }).code)).toEqual([start, start + 1, start + 2]);
  });
});

describe("replay", () => {
  it("same op_id again: same answer, one task, one change row, counter moves once", async () => {
    const op = create({ name: "replayed", priority: "high" });
    const start = await nextCode();
    const first = await send(device.token, [op]);
    const again = await send(device.token, [op]);
    const changed = await send(device.token, [{ ...op, fields: { name: "different name" } }]); // same op_id
    expect(first.body.answers[0]).toEqual({ op_id: op.op_id, status: "ok", result: { id: op.task, code: start } });
    expect(again.body.answers).toEqual(first.body.answers);
    expect(changed.body.answers).toEqual(first.body.answers);
    expect(await nextCode()).toBe(start + 1);
    expect((await one(`SELECT COUNT(*) AS n FROM tasks WHERE id = '${op.task}'`)).n).toBe(1);
    expect((await one(`SELECT name FROM tasks WHERE id = '${op.task}'`)).name).toBe("replayed");
    expect((await one(`SELECT COUNT(*) AS n FROM changes WHERE op_id = '${op.op_id}'`)).n).toBe(1);
    expect((await one(`SELECT COUNT(*) AS n FROM outbox_receipts WHERE op_id = '${op.op_id}'`)).n).toBe(1);
  });

  it("a replay from another device (a re-paired phone) still gets the first answer", async () => {
    const op = create({ name: "re-paired" });
    const first = await send(device.token, [op]);
    const other = await makeDevice("device");
    const again = await send(other.token, [op]);
    expect(again.body.answers).toEqual(first.body.answers);
  });
});

describe("create with an existing task id", () => {
  it("new op_id, same task id: ok with the current task, no new row", async () => {
    const first = create({ name: "original" });
    const r1 = await send(device.token, [first]);
    const code = (r1.body.answers[0].result as { code: number }).code;
    const tasksBefore = await count("tasks");
    const counter = await nextCode();
    const changesBefore = await count("changes");

    const resend = create({ name: "a resend" }, { task: first.task });
    const r2 = await send(device.token, [resend]);
    expect(r2.body.answers[0]).toEqual({ op_id: resend.op_id, status: "ok", result: { id: first.task, code } });
    expect(await count("tasks")).toBe(tasksBefore);
    expect(await nextCode()).toBe(counter);
    expect(await count("changes")).toBe(changesBefore);
    expect((await one(`SELECT name FROM tasks WHERE id = '${first.task}'`)).name).toBe("original");
    expect((await one(`SELECT COUNT(*) AS n FROM outbox_receipts WHERE op_id = '${resend.op_id}'`)).n).toBe(1);
  });
});

describe("bare create defaults", () => {
  it("a create with only a name gets status active, section stays null, inbox 1", async () => {
    const op = create({ name: "bare" });
    const { body } = await send(device.token, [op]);
    expect(body.answers[0].status).toBe("ok");
    expect(await one(`SELECT status, section, priority, inbox FROM tasks WHERE id = '${op.task}'`)).toEqual({
      status: "active", section: null, priority: null, inbox: 1,
    });
  });

  it("an explicit status is kept", async () => {
    const op = create({ name: "kept", status: "done" });
    await send(device.token, [op]);
    expect((await one(`SELECT status FROM tasks WHERE id = '${op.task}'`)).status).toBe("done");
  });

  it("an unknown section is rejected and makes no task", async () => {
    const op = create({ name: "bad section", section: "nope" });
    const { body } = await send(device.token, [op]);
    expect(body.answers[0].status).toBe("rejected:invalid");
    expect((await db.prepare(`SELECT id FROM tasks WHERE id = ?1`).bind(op.task).first())).toBeNull();
  });

  it("an out-of-enum priority is rejected", async () => {
    const { body } = await send(device.token, [create({ name: "bad prio", priority: "urgent" })]);
    expect(body.answers[0].status).toBe("rejected:invalid");
  });
});

describe("what a new task looks like", () => {
  it("inbox 1, rev 1, hub created and updated, a create change row with client_at", async () => {
    const t = Date.parse("2026-12-24T10:20:30.456Z");
    setClock(DEV, t);
    try {
      const op = create({
        name: "full", priority: "med", section: "idea", due: "2026-12-30", on_deck: true, private: true,
        checks: '["lint","unit"]', body: "# hello", status: "active",
      });
      const { body } = await send(device.token, [op]);
      expect(body.answers[0].status).toBe("ok");
      const row = await one(`SELECT * FROM tasks WHERE id = '${op.task}'`);
      expect(row).toMatchObject({
        id: op.task, name: "full", priority: "med", section: "idea", due: "2026-12-30", status: "active",
        on_deck: 1, private: 1, checks: '["lint","unit"]', body: "# hello", body_rev: 0, inbox: 1, rev: 1,
        created: "2026-12-24T10:20:30.456Z", updated: "2026-12-24T10:20:30.456Z",
        delegate: null, deleted_at: null, blocked_by: null, project: null,
      });
      const ch = await one(`SELECT * FROM changes WHERE op_id = '${op.op_id}'`);
      expect(ch).toMatchObject({
        entity: "task", entity_id: op.task, field: "create", old: null, actor: device.id,
        client_at: CLIENT_AT, at: "2026-12-24T10:20:30.456Z",
      });
      expect(JSON.parse(ch.new as string)).toMatchObject({ name: "full", priority: "med", on_deck: true });
      const receipt = await one(`SELECT device, status, at FROM outbox_receipts WHERE op_id = '${op.op_id}'`);
      expect(receipt).toEqual({ device: device.id, status: "ok", at: t });
    } finally {
      setClock(DEV, null);
    }
  });

  it("a plain create has on_deck 0, status active and an empty body", async () => {
    const op = create({ name: "plain" });
    await send(device.token, [op]);
    expect(await one(`SELECT on_deck, status, body, private, inbox FROM tasks WHERE id = '${op.task}'`)).toEqual({
      on_deck: 0, status: "active", body: "", private: 0, inbox: 1,
    });
  });

  it("a known section and project are accepted", async () => {
    await call("POST", "/v1/projects", { token: owner.token, body: { id: "proj-a", label: "Project A" } });
    const op = create({ name: "linked", section: "todo", project: "proj-a" });
    const { body } = await send(device.token, [op]);
    expect(body.answers[0].status).toBe("ok");
    expect(await one(`SELECT section, project FROM tasks WHERE id = '${op.task}'`)).toEqual({ section: "todo", project: "proj-a" });
  });
});

describe("negatives", () => {
  const rejected = async (token: string, op: ReturnType<typeof create>, status: string) => {
    const tasks = await count("tasks");
    const counter = await nextCode();
    const { body } = await send(token, [op]);
    expect(body.answers).toEqual([{ op_id: op.op_id, status, result: null }]);
    expect(await count("tasks")).toBe(tasks);
    expect(await nextCode()).toBe(counter);
    const replay = await send(token, [op]);
    expect(replay.body.answers).toEqual(body.answers); // the receipt keeps the first answer
    expect(await one(`SELECT status FROM outbox_receipts WHERE op_id = '${op.op_id}'`)).toEqual({ status });
    expect((await one(`SELECT COUNT(*) AS n FROM changes WHERE op_id = '${op.op_id}'`)).n).toBe(0);
  };

  it("bad enum -> rejected:invalid", async () => rejected(device.token, create({ name: "x", priority: "urgent" }), "rejected:invalid"));
  it("missing name -> rejected:invalid", async () => rejected(device.token, create({ priority: "low" }), "rejected:invalid"));
  it("empty name -> rejected:invalid", async () => rejected(device.token, create({ name: "" }), "rejected:invalid"));
  it("bad task id -> rejected:invalid", async () => rejected(device.token, create({ name: "x" }, { task: "not-a-ulid" }), "rejected:invalid"));
  it("bad client_at -> rejected:invalid", async () => rejected(device.token, create({ name: "x" }, { client_at: "yesterday" }), "rejected:invalid"));
  it("fields is not an object -> rejected:invalid", async () => rejected(device.token, create({ name: "x" }, { fields: [] }), "rejected:invalid"));
  it("schema 0 -> rejected:invalid", async () => rejected(device.token, create({ name: "x" }, { schema: 0 }), "rejected:invalid"));
  it("name over 256 chars -> rejected:too_large", async () => rejected(device.token, create({ name: "n".repeat(257) }), "rejected:too_large"));
  it("body over 64 KB -> rejected:too_large", async () => rejected(device.token, create({ name: "x", body: "b".repeat(65537) }), "rejected:too_large"));
  it("a hub-owned field -> rejected:invalid_field", async () => {
    for (const f of ["code", "rev", "created", "updated", "inbox", "id", "nope"]) {
      await rejected(device.token, create({ name: "x", [f]: 1 }), "rejected:invalid_field");
    }
  });
  it("device sets model -> rejected:forbidden; owner may", async () => {
    await rejected(device.token, create({ name: "x", model: "opus" }), "rejected:forbidden");
    const op = create({ name: "owner model", model: "opus" });
    expect((await send(owner.token, [op])).body.answers[0].status).toBe("ok");
    expect((await one(`SELECT model FROM tasks WHERE id = '${op.task}'`)).model).toBe("opus");
  });
  it("device creates private:false -> rejected:forbidden", async () => rejected(device.token, create({ name: "x", private: false }), "rejected:forbidden"));
  it("the freeze service may not create -> rejected:forbidden", async () => {
    const freeze = await makeDevice("service:freeze");
    await rejected(freeze.token, create({ name: "x" }), "rejected:forbidden");
  });
  it("private and delegate together -> rejected:delegated", async () => rejected(device.token, create({ name: "x", private: true, delegate: true }), "rejected:delegated"));
  it("unknown section or project -> rejected:invalid and the code is not used", async () => {
    await rejected(device.token, create({ name: "x", section: "nowhere" }), "rejected:invalid");
    await rejected(device.token, create({ name: "x", project: "ghost" }), "rejected:invalid");
  });

  it("41 ops -> 413 too_large and nothing is applied", async () => {
    const ops = Array.from({ length: 41 }, (_, i) => create({ name: `fortyone ${i}` }));
    const tasks = await count("tasks");
    const { res, body } = await send(device.token, ops);
    expect(res.status).toBe(413);
    expect(body.error).toBe("too_large");
    expect(await count("tasks")).toBe(tasks);
    const forty = await send(device.token, ops.slice(0, 40));
    expect(forty.res.status).toBe(200);
    expect(forty.body.answers).toHaveLength(40);
  });

  it("schema 2 -> 426 upgrade_required and nothing is applied, even for earlier ops", async () => {
    const good = create({ name: "before the bad one" });
    const tasks = await count("tasks");
    const { res, body } = await send(device.token, [good, create({ name: "new app" }, { schema: 2 })]);
    expect(res.status).toBe(426);
    expect(body.error).toBe("upgrade_required");
    expect(await count("tasks")).toBe(tasks);
    expect((await one(`SELECT COUNT(*) AS n FROM outbox_receipts WHERE op_id = '${good.op_id}'`)).n).toBe(0);
  });

  it("envelope errors are 422 rejected and apply nothing", async () => {
    const tasks = await count("tasks");
    for (const body of [{}, { ops: "x" }, { ops: [null] }, { ops: [{ kind: "create" }] }, { ops: [{ op_id: "short", kind: "create" }] }, []]) {
      const res = await call("POST", "/v1/ops", { token: device.token, body });
      expect(res.status, JSON.stringify(body)).toBe(422);
    }
    const noBody = await call("POST", "/v1/ops", { token: device.token });
    expect(noBody.status).toBe(422);
    expect(await count("tasks")).toBe(tasks);
  });

  it("an empty ops list answers with an empty list", async () => {
    const { res, body } = await send(device.token, []);
    expect(res.status).toBe(200);
    expect(body.answers).toEqual([]);
  });

  it("device, owner and web may call /ops; worker may not", async () => {
    for (const s of ["owner", "device", "web"]) {
      const d = await makeDevice(s);
      expect((await send(d.token, [create({ name: s })])).res.status, s).toBe(200);
    }
    const w = await makeDevice("worker");
    expect((await send(w.token, [create({ name: "w" })])).res.status).toBe(403);
  });
});

describe("create vectors from schema/vectors/ops.json", () => {
  type Case = {
    name: string;
    scope: string;
    start_state: { tasks: Record<string, unknown>[]; next_code: number; projects: string[] };
    ops: { kind: string }[];
    expected_answers: Answer[];
  };
  const cases = (opsVectors as unknown as { cases: Case[] }).cases.filter(
    (c) => c.ops.every((o) => o.kind === "create") && ["owner", "device", "web"].includes(c.scope),
  );

  it("there are create-only cases to replay", () => expect(cases.length).toBeGreaterThanOrEqual(5));

  for (const c of cases) {
    it(c.name, async () => {
      for (const t of ["changes", "outbox_receipts", "tasks"]) await db.prepare(`DELETE FROM ${t}`).run();
      await db.prepare(`UPDATE code_counter SET "next" = ?1 WHERE id = 1`).bind(c.start_state.next_code).run();
      for (const t of c.start_state.tasks) {
        const cols = Object.keys(t);
        const vals = cols.map((k) => {
          const v = t[k];
          if (typeof v === "boolean") return v ? 1 : 0;
          return Array.isArray(v) ? (v.length ? JSON.stringify(v) : null) : v;
        });
        await db
          .prepare(`INSERT INTO tasks(${cols.map((k) => `"${k}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
          .bind(...vals)
          .run();
      }
      const who = await makeDevice(c.scope);
      const { body } = await send(who.token, c.ops);
      expect(body.answers).toEqual(c.expected_answers);
    });
  }
});
