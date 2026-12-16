import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { PLAN_LAYOUTS } from "../src/generated/schema";
import { ulid } from "../src/ulid";
import { planGenHooks } from "../src/routes/plan-gen";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
let owner: TestDevice;
let device: TestDevice;
let n = 0;

async function seedProject(id: string, fields: Obj = {}) {
  const p: Obj = {
    id,
    label: id,
    repo: "git@example.com:x/y.git",
    default_runner: "runner-a",
    runner_config: JSON.stringify({ "runner-a": { agent: "agent-a", model: "sonnet" } }),
    ...fields,
  };
  const cols = Object.keys(p);
  await db
    .prepare(`INSERT INTO projects(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => p[c]))
    .run();
}

async function seedTask(fields: Obj = {}) {
  const k = ++n;
  const t: Obj = {
    id: `pg-${k}`,
    code: 2000 + k,
    name: "Plan me",
    delegate: 1,
    project: "pgp",
    private: 0,
    column: "plan",
    spec_branch: "spec/plan-me",
    spec_path: null,
    rev: 3,
    ...fields,
  };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  return t.id as string;
}

const putDoc = (id: string, kind: string, text: string) =>
  db
    .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, ?2, '', 1, ?3, ?4, '2026-11-02T00:00:00.000Z', 'laptop')`)
    .bind(id, kind, text, text.length)
    .run();

const gen = (id: string, body: Obj = {}, who = owner) =>
  call("POST", `/v1/tasks/${id}/plan-gen`, { token: who.token, body: { op_id: ulid(), tier: "tier2", ...body } });
type Err = { error: string; message: string; current?: { reason?: string } };
const err = async (res: Response) => (await res.json()) as Err;

async function expectReason(res: Response, reason: string) {
  const e = await err(res);
  expect({ status: res.status, error: e.error, reason: e.current?.reason }).toEqual({ status: 422, error: "rejected", reason });
}

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  await seedProject("pgp");
});

describe("guards", () => {
  it("404 for a missing or deleted task", async () => {
    expect((await gen("pg-none")).status).toBe(404);
    const id = await seedTask({ deleted_at: "2026-11-02T00:00:00.000Z" });
    const res = await gen(id);
    expect(res.status).toBe(404);
    expect((await err(res)).error).toBe("not_found");
  });

  it("a task that passes every guard queues a plan run", async () => {
    const res = await gen(await seedTask(), { hint: "focus on the api", spec_path: undefined });
    expect(res.status).toBe(200);
  });

  it.each([
    ["not_delegated", { delegate: null }],
    ["no_project", { project: null }],
    ["project_missing", { project: "pg-ghost" }],
    ["private_task", { private: 1 }],
    ["no_code", { code: null }],
    ["task_done", { column: "done" }],
    ["missing_spec_branch", { spec_branch: null }],
    ["bad_spec_branch", { spec_branch: "main" }],
    ["bad_spec_branch", { spec_branch: "impl/x" }],
    ["bad_spec_path", { spec_path: "../x.md" }],
  ])("%s", async (reason, fields) => {
    await expectReason(await gen(await seedTask(fields)), reason);
  });

  it("no_repo: the project repo is blank", async () => {
    await seedProject("pg-norepo", { repo: "  " });
    await expectReason(await gen(await seedTask({ project: "pg-norepo" })), "no_repo");
  });

  it("spec_conflict and plan_conflict: a non-blank legacy doc; a blank doc passes", async () => {
    const a = await seedTask();
    await putDoc(a, "spec", "human spec");
    await expectReason(await gen(a), "spec_conflict");
    const b = await seedTask();
    await putDoc(b, "plan", "- S1 - step");
    await expectReason(await gen(b), "plan_conflict");
    const c = await seedTask();
    await putDoc(c, "spec", "  \n");
    await putDoc(c, "plan", "");
    expect((await gen(c)).status).toBe(200);
  });

  it("bad_tier: a tier outside PLAN_LAYOUTS, or missing", async () => {
    const id = await seedTask();
    expect(PLAN_LAYOUTS as readonly string[]).not.toContain("tier9");
    await expectReason(await gen(id, { tier: "tier9" }), "bad_tier");
    await expectReason(await gen(id, { tier: undefined }), "bad_tier");
    for (const tier of PLAN_LAYOUTS) expect((await gen(await seedTask(), { tier })).status).toBe(200);
  });

  it("bad_runner, bad_agent, bad_model", async () => {
    const id = await seedTask();
    await expectReason(await gen(id, { runner: "bad runner!" }), "bad_runner");
    await expectReason(await gen(id, { agent: "bad agent!" }), "bad_agent");
    await expectReason(await gen(id, { model: "bad model!" }), "bad_model");
  });

  it("key_like: a hint that looks like a key", async () => {
    await expectReason(await gen(await seedTask(), { hint: "use sk-abcdefghijklmnopqrstuvwx" }), "key_like");
  });

  it("a body that is not an object, or has a bad op_id, is 422 rejected", async () => {
    const id = await seedTask();
    const bad = await gen(id, { op_id: "nope" });
    expect(bad.status).toBe(422);
    expect((await err(bad)).error).toBe("rejected");
  });
});

describe("model override scope", () => {
  it("a device token gets 403 forbidden; an owner token passes the guard", async () => {
    const id = await seedTask();
    const res = await gen(id, { model: "opus" }, device);
    expect(res.status).toBe(403);
    expect((await err(res)).error).toBe("forbidden");
    expect((await gen(id, { model: "opus" })).status).toBe(200);
  });
});

describe("hint size", () => {
  it("a hint over 2048 bytes is 413; exactly 2048 passes; whitespace-only is 422", async () => {
    const id = await seedTask();
    const big = await gen(id, { hint: "é".repeat(1025) });
    expect(big.status).toBe(413);
    expect((await err(big)).error).toBe("too_large");
    expect((await gen(id, { hint: "ab ".repeat(682) + "ab" })).status).toBe(200);
    await expectReason(await gen(id, { hint: " \n\t " }), "bad_hint");
  });
});

describe("unonboarded_project", () => {
  it("rejects when a worker reports projects without the task's project", async () => {
    const worker = await makeDevice("worker");
    await call("POST", "/v1/claim", {
      token: worker.token,
      body: { worker: "box", projects: ["other-proj"], runners: ["runner-a"], agent_pairs: [], model_pairs: [], runner_cfg: {} },
    });
    const res = await gen(await seedTask());
    await expectReason(res, "unonboarded_project");
    expect((await err(await gen(await seedTask()))).message).toContain("th project onboard pgp");
    await db.prepare(`UPDATE devices SET projects = NULL`).run();
  });
});

type RunReply = { run: { id: string; task_id: string; state: string; phase: string; started: number; branch: string | null; day_cap: number | null; snapshot: Obj } };
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const runCount = async (taskId: string) => (await one<{ n: number }>(`SELECT COUNT(*) AS n FROM runs WHERE task_id = ?1`, taskId)).n;
const column = async (taskId: string) => (await one<{ column: string }>(`SELECT "column" FROM tasks WHERE id = ?1`, taskId)).column;
const putBundle = (id: string, rev: number) =>
  db
    .prepare(`INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by) VALUES(?1, ?2, 'tier2', NULL, '{}', 0, 'x', '2026-11-02T00:00:00.000Z', 'laptop')`)
    .bind(id, rev)
    .run();

describe("guarded batch", () => {
  it("queues a plan run with the snapshot and moves the task to run", async () => {
    await db.prepare(`UPDATE projects SET limits = ?1 WHERE id = 'pgp'`).bind(JSON.stringify({ runs_per_day: 7 })).run();
    const id = await seedTask({ spec_path: "docs/features/x/spec.md" });
    await putBundle(id, 4);
    const res = await gen(id, { tier: "tier3", hint: "mind the api" });
    expect(res.status).toBe(200);
    const { run } = (await res.json()) as RunReply;
    expect(run).toMatchObject({ task_id: id, state: "queued", phase: "plan", started: 0, branch: null, day_cap: 7 });
    expect(run.snapshot).toEqual({
      plan_gen: { tier: "tier3", spec_branch: "spec/plan-me", spec_path: "docs/features/x/spec.md", base_rev: 4, hint: "mind the api" },
      checks: [],
    });
    expect(await column(id)).toBe("run");
    const ch = await db.prepare(`SELECT entity, field, new FROM changes WHERE entity_id IN (?1, ?2)`).bind(run.id, id).all<Obj>();
    expect(ch.results).toEqual(
      expect.arrayContaining([
        { entity: "run", field: "create", new: "queued" },
        { entity: "task", field: "column", new: "run" },
      ]),
    );
    await db.prepare(`UPDATE projects SET limits = NULL WHERE id = 'pgp'`).run();
  });

  it("no bundle gives base_rev 0, a null hint and a null spec_path", async () => {
    const id = await seedTask();
    const { run } = (await (await gen(id)).json()) as RunReply;
    expect(run.snapshot).toEqual({ plan_gen: { tier: "tier2", spec_branch: "spec/plan-me", spec_path: null, base_rev: 0, hint: null }, checks: [] });
  });
});

describe("op_id replay and active run", () => {
  it("the same op_id returns the same run; another task's op_id is 409; an active run is 409", async () => {
    const id = await seedTask();
    const op_id = ulid();
    const a = (await (await gen(id, { op_id })).json()) as RunReply;
    const b = (await (await gen(id, { op_id })).json()) as RunReply;
    expect(b.run.id).toBe(a.run.id);
    expect(await runCount(id)).toBe(1);

    const other = await seedTask();
    const cross = await gen(other, { op_id });
    expect(cross.status).toBe(409);
    expect((await err(cross)).error).toBe("conflict");
    expect(await runCount(other)).toBe(0);

    const again = await gen(id);
    expect(again.status).toBe(409);
    expect((await err(again)).error).toBe("conflict");
    expect(await runCount(id)).toBe(1);
  });

  it("an op_id replay for a soft-deleted task is 404 not_found with no run", async () => {
    const id = await seedTask();
    const op_id = ulid();
    expect((await gen(id, { op_id })).status).toBe(200);
    await db.prepare(`UPDATE tasks SET deleted_at = ?1 WHERE id = ?2`).bind(new Date().toISOString(), id).run();
    const res = await gen(id, { op_id });
    expect(res.status).toBe(404);
    const body = (await res.json()) as Obj;
    expect(body.error).toBe("not_found");
    expect(body).not.toHaveProperty("run");
  });
});

describe("concurrent change between read and batch", () => {
  afterEach(() => {
    planGenHooks.afterRead = null;
  });

  const race = async (edit: (id: string) => Promise<unknown>, setup?: (id: string) => Promise<unknown>) => {
    const id = await seedTask();
    await setup?.(id);
    planGenHooks.afterRead = async () => void (await edit(id));
    const res = await gen(id);
    expect(res.status).toBe(409);
    expect((await err(res)).error).toBe("conflict");
    expect(await runCount(id)).toBe(0);
    expect(await column(id)).toBe("plan");
  };

  it("a task rev change", () => race((id) => db.prepare(`UPDATE tasks SET rev = rev + 1 WHERE id = ?1`).bind(id).run()));
  it("a bundle created when there was none (base_rev 0)", () => race((id) => putBundle(id, 1)));
  it("a bundle rev bump", () => race((id) => db.prepare(`UPDATE plan_bundles SET rev = rev + 1 WHERE task_id = ?1`).bind(id).run(), (id) => putBundle(id, 2)));
  it("a legacy spec doc added", () => race((id) => putDoc(id, "spec", "late spec")));
  it("a legacy plan doc added", () => race((id) => putDoc(id, "plan", "- S1 - late")));
});
