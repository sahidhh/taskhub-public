// POST /v1/runs/:id/apply-plan fence, validation, scope and the guarded write batch.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { LIMITS } from "../src/generated/schema";
import { planGenHooks } from "../src/routes/plan-gen";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
let owner: TestDevice;
let device: TestDevice;
let worker: TestDevice;
let n = 0;
const FAKE_KEY = `sk-${"a1B2".repeat(6)}`;

const PLAN = "# Plan\n\n- S1 - hello (T001)\n";
const TASK = "---\nid: T001\nrequirements: [REQ-F001]\n---\n# Task\nbody\n";
const T3 = [
  { name: "PLAN.md", text: PLAN },
  { name: "tasks/T001-x.md", text: TASK },
];
const T2 = [{ name: "issues/01-a.md", text: "# 01: First\n\nbody\n" }];

async function seed(over: { run?: Obj; plan_gen?: Obj; state?: string; phase?: string; task?: Obj } = {}) {
  const k = ++n;
  const taskId = `ap-t-${k}`;
  const runId = `01APL${String(k).padStart(21, "0")}`;
  const t: Obj = { id: taskId, code: 9500 + k, name: "Plan", project: "app", delegate: 1, column: "run", rev: 1, done_when: "Works.", spec_path: "docs/orig.md", ...over.task };
  const tcols = Object.keys(t);
  await db.prepare(`INSERT INTO tasks(${tcols.map((c) => `"${c}"`).join(",")}) VALUES(${tcols.map((_, i) => `?${i + 1}`).join(",")})`).bind(...Object.values(t)).run();
  const plan_gen = { tier: "tier3", spec_branch: "spec/x", spec_path: null, base_rev: 0, hint: null, ...over.plan_gen };
  const r: Obj = {
    id: runId, task_id: taskId, op_id: `ap-op-${k}`, state: over.state ?? "running", phase: over.phase ?? "plan", runner: "runner-a", project: "app",
    attempt: 1, lost: 0, epoch: 2, worker: "box", started: 1, queued_at: 1, refused_by: "[]", snapshot: JSON.stringify({ plan_gen, checks: [] }), ...over.run,
  };
  await db.prepare(`INSERT INTO runs(${Object.keys(r).join(",")}) VALUES(${Object.keys(r).map((_, i) => `?${i + 1}`).join(",")})`).bind(...Object.values(r)).run();
  return runId;
}

const body = (extra: Obj = {}) => ({ epoch: 2, worker: "box", layout: "tier3", spec_path: "docs/spec.md", files: T3, ...extra });
const apply = (id: string, b: unknown, who = worker) => call("POST", `/v1/runs/${id}/apply-plan`, { token: who.token, body: b });
type Err = { error: string; message: string; current?: { reason?: string; problems?: { file: string; code: string }[] } };
const err = async (res: Response) => (await res.json()) as Err;
const rowCount = async (t: string) => (await db.prepare(`SELECT COUNT(*) c FROM ${t}`).first<{ c: number }>())!.c;

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  worker = await makeDevice("worker");
  await db
    .prepare(`INSERT OR IGNORE INTO projects(id, label, repo, default_runner, runner_config) VALUES('app', 'app', 'git@example.com:x/y.git', 'runner-a', ?1)`)
    .bind(JSON.stringify({ "runner-a": { agent: "agent-a", model: "sonnet" } }))
    .run();
});
beforeEach(async () => {
  await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
});

describe("fence", () => {
  it("stale epoch, wrong worker, not running, wrong phase are 409; no run is 404", async () => {
    const id = await seed();
    const stale = await apply(id, body({ epoch: 1 }));
    expect([stale.status, (await err(stale)).error]).toEqual([409, "stale_epoch"]);
    const other = await apply(id, body({ worker: "other" }));
    expect([other.status, (await err(other)).error]).toEqual([409, "stale_epoch"]);
    const done = await seed({ state: "done" });
    const nr = await apply(done, body());
    expect([nr.status, (await err(nr)).error]).toEqual([409, "not_running"]);
    const impl = await seed({ phase: "run" });
    expect((await apply(impl, body())).status).toBe(409);
    expect((await apply("01APLnone", body())).status).toBe(404);
  });
});

describe("validation", () => {
  const reject = async (res: Response) => {
    expect(res.status).toBe(422);
    const e = await err(res);
    expect(e.error).toBe("rejected");
    return e;
  };

  it("layout mismatch, layout outside PLAN_LAYOUTS, bad body", async () => {
    const id = await seed();
    expect((await reject(await apply(id, body({ layout: "tier2", files: T2 })))).current?.reason).toBe("layout_mismatch");
    await reject(await apply(id, body({ layout: "tier4" })));
    await reject(await apply(id, body({ files: "x" })));
    await reject(await apply(id, body({ files: [{ name: "a" }] })));
    await reject(await apply(id, body({ epoch: "2" })));
  });

  it("spec_path: pinned mismatch, bad value, not a string", async () => {
    const pinned = await seed({ plan_gen: { spec_path: "docs/spec.md" } });
    expect((await reject(await apply(pinned, body({ spec_path: "docs/other.md" })))).current?.reason).toBe("spec_path_mismatch");
    expect((await apply(pinned, body())).status).toBe(200);
    const id = await seed();
    for (const bad of ["../x.md", "/abs.md", null, 5]) await reject(await apply(id, body({ spec_path: bad })));
  });

  it("bad file name, duplicate name, key_like text and name, parseBundle error", async () => {
    const id = await seed();
    const badName = await reject(await apply(id, body({ files: [...T3, { name: "../x.md", text: "x" }] })));
    expect(badName.current?.problems?.[0]?.code).toBe("bad_name");
    await reject(await apply(id, body({ files: [...T3, { name: "PLAN.md", text: "x" }] })));
    const text = await reject(await apply(id, body({ files: [T3[0], { name: "tasks/T001-x.md", text: `${TASK}\n${FAKE_KEY}\n` }] })));
    expect(text.current?.problems?.[0]?.code).toBe("key_like");
    expect(JSON.stringify(text)).not.toContain(FAKE_KEY);
    const name = await reject(await apply(id, body({ files: [...T3, { name: `${FAKE_KEY}.md`, text: "x" }] })));
    expect(name.current?.problems?.[0]?.code).toBe("key_like");
    const parse = await reject(await apply(id, body({ files: [{ name: "PLAN.md", text: "no steps here\n" }] })));
    expect(parse.current?.problems?.length).toBeGreaterThan(0);
  });

  it("unknown model_pairs is 422; a known pair passes to the stub", async () => {
    const id = await seed();
    const files = [T3[0], { name: "tasks/T001-x.md", text: TASK.replace("id: T001", "id: T001\nmodel: runner-a:opus") }];
    await db.prepare(`UPDATE devices SET model_pairs = '["runner-a:sonnet"]' WHERE id = ?1`).bind(worker.id).run();
    const unknown = await reject(await apply(id, body({ files })));
    expect(unknown.current?.problems?.[0]?.code).toBe("unknown_model_pair");
    await db.prepare(`UPDATE devices SET model_pairs = '["runner-a:opus"]' WHERE id = ?1`).bind(worker.id).run();
    expect((await apply(id, body({ files }))).status).toBe(200);
    await db.prepare(`UPDATE devices SET model_pairs = NULL WHERE id = ?1`).bind(worker.id).run();
  });

  it("413 over the file count, the file bytes, the bundle bytes", async () => {
    const id = await seed();
    const many = Array.from({ length: LIMITS.planBundleFiles + 1 }, (_, i) => ({ name: `f${i}.md`, text: "x" }));
    expect((await apply(id, body({ files: many }))).status).toBe(413);
    const big = [T3[0], { name: "tasks/T001-x.md", text: "a".repeat(LIMITS.docBytes + 1) }];
    expect((await apply(id, body({ files: big }))).status).toBe(413);
    const per = LIMITS.docBytes;
    const count = Math.floor(LIMITS.planBundleBytes / per) + 1;
    const sum = Array.from({ length: count }, (_, i) => ({ name: `f${i}.md`, text: "a".repeat(per) }));
    expect(count).toBeLessThanOrEqual(LIMITS.planBundleFiles);
    expect((await apply(id, body({ files: sum }))).status).toBe(413);
  });
});

describe("scope", () => {
  it("owner and device tokens are 403; shadow mode is 403 read_only", async () => {
    const id = await seed();
    expect((await apply(id, body(), owner)).status).toBe(403);
    expect((await apply(id, body(), device)).status).toBe(403);
    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();
    const res = await apply(id, body());
    expect([res.status, (await err(res)).error]).toEqual([403, "read_only"]);
  });
});

type Ok = { state: string; rev: number; layout: string; spec_path: string; step_count: number; task_column: string };
const taskRow = (taskId: string) => db.prepare(`SELECT * FROM tasks WHERE id = ?1`).bind(taskId).first<Obj>();
const runRow = (id: string) => db.prepare(`SELECT * FROM runs WHERE id = ?1`).bind(id).first<Obj>();
const taskOf = async (id: string) => (await runRow(id))!.task_id as string;
const pushBundle = async (taskId: string, rev: number, extra: BundleRow[] = []) => {
  await db
    .prepare(`INSERT OR REPLACE INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by) VALUES(?1, ?2, 'tier3', NULL, '{"steps":[]}', 1, 'x', 'x', 'owner')`)
    .bind(taskId, rev)
    .run();
  await db.prepare(`DELETE FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> ''`).bind(taskId).run();
  for (const f of [...T3, ...extra]) {
    await db.prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by, agent_draft) VALUES(?1, 'plan', ?2, ?3, ?4, 1, 'x', 'owner', 0)`).bind(taskId, f.name, rev, f.text).run();
  }
};
const bundleCount = async (taskId: string) => (await db.prepare(`SELECT COUNT(*) c FROM plan_bundles WHERE task_id = ?1`).bind(taskId).first<{ c: number }>())!.c;
type BundleRow = { name: string; text: string };
const bigTier3 = () => [
  { name: "PLAN.md", text: PLAN },
  { name: "tasks/T001-x.md", text: TASK },
  ...Array.from({ length: 62 }, (_, i) => ({ name: `notes/n${i}.md`, text: `note ${i}\n` })),
];

describe("apply", () => {
  let fetchMock: ReturnType<typeof vi.spyOn>;
  const env = testEnv as unknown as Record<string, string | undefined>;
  beforeEach(() => {
    env.NTFY_URL = "http://ntfy.test";
    env.NTFY_TOKEN_TASKS = "tasks-token";
    fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
  });
  afterEach(() => {
    planGenHooks.afterRead = null;
    fetchMock.mockRestore();
  });

  it("a 64-file bundle is stored, the run is done, the task is ready, one ntfy, spec_path untouched", async () => {
    const id = await seed();
    const taskId = await taskOf(id);
    const files = bigTier3();
    expect(files).toHaveLength(64);
    const res = await apply(id, body({ files }));
    expect(res.status).toBe(200);
    expect((await res.json()) as Ok).toEqual({ state: "done", rev: 1, layout: "tier3", spec_path: "docs/spec.md", step_count: 1, task_column: "ready" });
    const docs = await db.prepare(`SELECT name, rev FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> ''`).bind(taskId).all<Obj>();
    expect(docs.results).toHaveLength(64);
    expect(docs.results.every((d) => d.rev === 1)).toBe(true);
    const bundle = await db.prepare(`SELECT rev, layout, spec_path FROM plan_bundles WHERE task_id = ?1`).bind(taskId).first<Obj>();
    expect(bundle).toEqual({ rev: 1, layout: "tier3", spec_path: "docs/spec.md" });
    const run = await runRow(id);
    expect([run!.state, run!.phase]).toEqual(["done", "plan"]);
    const ev = await db.prepare(`SELECT text FROM run_events WHERE run_id = ?1 AND text LIKE 'plan_applied:%'`).bind(id).all<{ text: string }>();
    expect(ev.results.map((e) => e.text)).toEqual(["plan_applied: rev 1, 1 steps"]);
    const ch = await db.prepare(`SELECT new FROM changes WHERE entity = 'doc' AND entity_id = ?1 AND field = 'plan-bundle'`).bind(taskId).all<Obj>();
    expect(ch.results).toEqual([{ new: "1" }]);
    const col = await db.prepare(`SELECT old, new FROM changes WHERE entity = 'task' AND entity_id = ?1 AND field = 'column'`).bind(taskId).all<Obj>();
    expect(col.results).toEqual([{ old: "run", new: "ready" }]);
    const task = await taskRow(taskId);
    expect([task!.column, task!.spec_path, task!.rev]).toEqual(["ready", "docs/orig.md", 2]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("a same-epoch retry is 200 on the same sha, 409 on another sha, with no second ntfy", async () => {
    const id = await seed();
    const first = await apply(id, body());
    expect(first.status).toBe(200);
    const again = await apply(id, body());
    expect(again.status).toBe(200);
    expect(await again.json()).toEqual(await first.json());
    const other = await apply(id, body({ files: [{ name: "PLAN.md", text: PLAN }, { name: "tasks/T001-x.md", text: `${TASK}more\n` }] }));
    expect([other.status, (await err(other)).error]).toEqual([409, "conflict"]);
    const stale = await apply(id, body({ epoch: 1 }));
    expect([stale.status, (await err(stale)).error]).toEqual([409, "stale_epoch"]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const taskId = await taskOf(id);
    expect((await db.prepare(`SELECT rev FROM plan_bundles WHERE task_id = ?1`).bind(taskId).first<Obj>())!.rev).toBe(1);
  });

  it("a bundle pushed between read and batch is 409 and nothing is written", async () => {
    const id = await seed();
    const taskId = await taskOf(id);
    planGenHooks.afterRead = async () => pushBundle(taskId, 1);
    const res = await apply(id, body({ files: [...T3, { name: "extra.md", text: "x" }] }));
    expect([res.status, (await err(res)).error]).toEqual([409, "conflict"]);
    const names = await db.prepare(`SELECT name FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> '' ORDER BY name`).bind(taskId).all<{ name: string }>();
    expect(names.results.map((n) => n.name)).toEqual(["PLAN.md", "tasks/T001-x.md"]);
    expect((await db.prepare(`SELECT rev FROM plan_bundles WHERE task_id = ?1`).bind(taskId).first<Obj>())!.rev).toBe(1);
    expect((await runRow(id))!.state).toBe("running");
    expect((await taskRow(taskId))!.column).toBe("run");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("a base_rev above 0 that moves is 409", async () => {
    const id = await seed({ plan_gen: { base_rev: 1 } });
    const taskId = await taskOf(id);
    await pushBundle(taskId, 1);
    await pushBundle(taskId, 2, [{ name: "more.md", text: "m" }]);
    const res = await apply(id, body());
    expect([res.status, (await err(res)).error]).toEqual([409, "conflict"]);
    expect((await runRow(id))!.state).toBe("running");
  });

  it("a legacy doc added between read and batch is 409; one present at read is 422", async () => {
    const id = await seed();
    const taskId = await taskOf(id);
    planGenHooks.afterRead = async () => {
      await db.prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, 'spec', '', 1, 'human spec', 10, 'x', 'owner')`).bind(taskId).run();
    };
    const res = await apply(id, body());
    expect([res.status, (await err(res)).error]).toEqual([409, "conflict"]);
    expect(await db.prepare(`SELECT 1 AS x FROM plan_bundles WHERE task_id = ?1`).bind(taskId).first()).toBeNull();
    planGenHooks.afterRead = null;
    const again = await apply(id, body());
    expect(again.status).toBe(422);
    expect((await err(again)).current?.reason).toBe("spec_conflict");
  });

  it("a phase change between read and batch writes nothing", async () => {
    const id = await seed();
    planGenHooks.afterRead = async () => {
      await db.prepare(`UPDATE runs SET phase = 'run' WHERE id = ?1`).bind(id).run();
    };
    const res = await apply(id, body());
    expect(res.status).toBe(409);
    expect(await bundleCount(await taskOf(id))).toBe(0);
    expect((await runRow(id))!.state).toBe("running");
  });

  it("a failing ready check puts the task in plan", async () => {
    const id = await seed({ task: { done_when: null } });
    const res = await apply(id, body());
    expect(((await res.json()) as Ok).task_column).toBe("plan");
    expect((await taskRow(await taskOf(id)))!.column).toBe("plan");
    expect((await runRow(id))!.state).toBe("done");
  });

  it("a task rev change between read and batch while still in run goes to plan", async () => {
    const id = await seed();
    const taskId = await taskOf(id);
    planGenHooks.afterRead = async () => {
      await db.prepare(`UPDATE tasks SET rev = rev + 1 WHERE id = ?1`).bind(taskId).run();
    };
    const res = await apply(id, body());
    expect(res.status).toBe(200);
    expect(((await res.json()) as Ok).task_column).toBe("plan");
    expect((await taskRow(taskId))!.column).toBe("plan");
  });

  it("a task moved by hand keeps its column", async () => {
    const id = await seed();
    const taskId = await taskOf(id);
    planGenHooks.afterRead = async () => {
      await db.prepare(`UPDATE tasks SET "column" = 'backlog', rev = rev + 1 WHERE id = ?1`).bind(taskId).run();
    };
    const res = await apply(id, body());
    expect(res.status).toBe(200);
    const task = await taskRow(taskId);
    expect([task!.column, task!.rev]).toEqual(["backlog", 2]);
    expect(await db.prepare(`SELECT 1 AS x FROM changes WHERE entity = 'task' AND entity_id = ?1 AND field = 'column'`).bind(taskId).first()).toBeNull();
    expect((await runRow(id))!.state).toBe("done");
  });

  it("a rev 1 bundle is replaced by rev 2", async () => {
    const id = await seed({ plan_gen: { base_rev: 1 } });
    const taskId = await taskOf(id);
    await pushBundle(taskId, 1, [{ name: "old.md", text: "o" }]);
    const res = await apply(id, body());
    expect(((await res.json()) as Ok).rev).toBe(2);
    const names = await db.prepare(`SELECT name FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> '' ORDER BY name`).bind(taskId).all<{ name: string }>();
    expect(names.results.map((n) => n.name)).toEqual(["PLAN.md", "tasks/T001-x.md"]);
  });
});
