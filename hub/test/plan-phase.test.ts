// phase 'plan' runs. Rows are inserted directly (no plan-gen route yet); the clock is fixed; fetch (ntfy) is mocked.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { setClock } from "../src/clock";
import { runCron } from "../src/cron";
import { call, DEV, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const env = testEnv as unknown as Record<string, string | undefined>;
const NOW = Date.UTC(2033, 1, 3, 10, 0, 0);
const MIN = 60_000;
const SHA = "a".repeat(40);
let owner: TestDevice;
let worker: TestDevice;
let n = 0;

const one = async <T = Obj>(sql: string, ...b: unknown[]) => (await db.prepare(sql).bind(...b).first<T>()) as T;
const post = (path: string, body: unknown, who = worker) => call("POST", path, { token: who.token, body });
const column = (taskId: string) => one<{ c: string }>(`SELECT "column" c FROM tasks WHERE id = ?1`, taskId).then((r) => r.c);
const runRow = (id: string) => one(`SELECT state, phase, result, reason FROM runs WHERE id = ?1`, id);
const bundleRow = (taskId: string) => one(`SELECT task_id, rev, sha256 FROM plan_bundles WHERE task_id = ?1`, taskId);

async function seed(state: string, phase: string, f: Obj = {}) {
  const k = ++n;
  const taskId = `pp-t-${k}`;
  const t: Obj = { id: taskId, code: 9100 + k, name: "Plan task", project: "pp", delegate: 1, column: "run", body: "", rev: 1 };
  const r: Obj = {
    id: `01PPH${String(k).padStart(21, "0")}`, task_id: taskId, op_id: `pp-op-${k}`, state, phase, runner: "runner-a", project: "pp",
    attempt: 1, lost: 0, epoch: 2, started: 1, queued_at: NOW - 40 * MIN, day_cap: 50, refused_by: "[]", branch: `impl/${9100 + k}-plan-task`,
    snapshot: JSON.stringify({ spec: { rev: 1, text: "s" }, plan: { rev: 1, text: "# Plan\n- S1 - a\n" }, checks: [] }),
    ended_at: state === "failed" ? NOW - 1000 : null, result: state === "failed" ? "failed" : null,
    ...(state === "running" ? { worker: "box", lease_until: NOW + 5 * MIN, attempt_started: NOW - MIN, timeout_min: 30 } : {}),
    ...f,
  };
  const ins = (table: string, o: Obj) =>
    db.prepare(`INSERT INTO ${table}(${Object.keys(o).map((c) => `"${c}"`).join(",")}) VALUES(${Object.keys(o).map((_, i) => `?${i + 1}`).join(",")})`).bind(...Object.values(o)).run();
  await ins("tasks", t);
  await ins("runs", r);
  return { id: r.id as string, taskId };
}

const seedBundle = (taskId: string) =>
  db
    .prepare(`INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by) VALUES(?1, 1, 'tier2', NULL, '{"steps":[]}', 10, 'abc', '2033-02-03T10:00:00.000Z', 'owner')`)
    .bind(taskId)
    .run();

beforeAll(async () => {
  owner = await makeDevice("owner");
  worker = await makeDevice("worker");
});

beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "plan_bundles", "task_docs", "counters", "changes", "tasks", "projects"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db.prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits) VALUES('pp', 'pp', 'git@example.com:x/y.git', 'runner-a', '{}', NULL)`).run();
  await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
  setClock(DEV, NOW);
  env.NTFY_URL = "http://ntfy.test";
  vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
});
afterEach(() => {
  setClock(DEV, null);
  vi.restoreAllMocks();
});

describe("plan run timeout and lease loss", () => {
  it("timeout fails the run and moves the task to plan; a recovery run still goes to review", async () => {
    const p = await seed("running", "plan", { lease_until: NOW - MIN, attempt_started: NOW - 31 * MIN });
    const rec = await seed("running", "merge_close", { lease_until: NOW - MIN, attempt_started: NOW - 31 * MIN });
    await runCron(testEnv, NOW);
    expect(await runRow(p.id)).toMatchObject({ state: "failed", phase: "plan", reason: "timeout" });
    expect(await column(p.taskId)).toBe("plan");
    expect(await runRow(rec.id)).toMatchObject({ state: "review", phase: "run" });
    expect(await column(rec.taskId)).toBe("review");
  });

  it("lease expired x3 fails the plan run; a loss below the max requeues it", async () => {
    const x3 = await seed("running", "plan", { lease_until: NOW - MIN, lost: 2 });
    const once = await seed("running", "plan", { lease_until: NOW - MIN, lost: 0 });
    await runCron(testEnv, NOW);
    expect(await runRow(x3.id)).toMatchObject({ state: "failed", phase: "plan", reason: "lease expired x3" });
    expect(await column(x3.taskId)).toBe("plan");
    expect(await runRow(once.id)).toMatchObject({ state: "queued", phase: "plan" });
  });
});

describe("finish on a plan run", () => {
  it("review is refused with 409 and the run is unchanged", async () => {
    const p = await seed("running", "plan");
    const res = await post(`/v1/runs/${p.id}/finish`, { epoch: 2, result: "review" });
    expect(res.status).toBe(409);
    expect(await runRow(p.id)).toMatchObject({ state: "running", phase: "plan" });
    expect(await column(p.taskId)).toBe("run");
  });

  it("failed ends the run, moves the task to plan and leaves the bundle row alone", async () => {
    const p = await seed("running", "plan");
    await seedBundle(p.taskId);
    const before = await bundleRow(p.taskId);
    const res = await post(`/v1/runs/${p.id}/finish`, { epoch: 2, result: "failed", reason: "spec invalid" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "failed" });
    expect(await runRow(p.id)).toMatchObject({ state: "failed", phase: "plan", reason: "spec invalid" });
    expect(await column(p.taskId)).toBe("plan");
    expect(await bundleRow(p.taskId)).toEqual(before);
  });

  it("a recovery run still returns to review on finish", async () => {
    const rec = await seed("running", "merge_close");
    expect((await post(`/v1/runs/${rec.id}/finish`, { epoch: 2, result: "failed", reason: "x" })).status).toBe(200);
    expect(await runRow(rec.id)).toMatchObject({ state: "review", phase: "run" });
    expect(await column(rec.taskId)).toBe("review");
  });
});

describe("cancel", () => {
  it("plan -> cancelled and the task to plan; run -> task ready; recovery -> review", async () => {
    const p = await seed("running", "plan");
    const r = await seed("running", "run");
    const rec = await seed("running", "merge_close");
    for (const x of [p, r, rec]) expect((await post(`/v1/runs/${x.id}/cancel`, undefined, owner)).status).toBe(200);
    expect(await runRow(p.id)).toMatchObject({ state: "cancelled", result: "cancelled", phase: "plan" });
    expect(await column(p.taskId)).toBe("plan");
    expect(await runRow(r.id)).toMatchObject({ state: "cancelled" });
    expect(await column(r.taskId)).toBe("ready");
    expect(await runRow(rec.id)).toMatchObject({ state: "review", phase: "run" });
    expect(await column(rec.taskId)).toBe("review");
  });

  it("the response of a plan cancel names the phase", async () => {
    const p = await seed("queued", "plan");
    const res = await post(`/v1/runs/${p.id}/cancel`, undefined, owner);
    expect(await res.json()).toEqual({ state: "cancelled", phase: "plan" });
  });
});

describe("guards", () => {
  it("resume, merge and split on a failed plan run are refused", async () => {
    const p = await seed("failed", "plan", { reason: "spec invalid" });
    await db.prepare(`UPDATE tasks SET "column" = 'plan' WHERE id = ?1`).bind(p.taskId).run();
    for (const [path, body] of [
      ["resume", {}],
      ["merge", { mode: "close" }],
      ["split", { step_n: 1, mode: "auto" }],
    ] as const) {
      const res = await post(`/v1/runs/${p.id}/${path}`, body, owner);
      expect(res.status, path).toBe(409);
      expect(await runRow(p.id), path).toMatchObject({ state: "failed", phase: "plan" });
    }
    expect(await column(p.taskId)).toBe("plan");
  });

  it("a gate on a plan run answers 409 with the run-phase message", async () => {
    const p = await seed("running", "plan");
    const res = await post(`/v1/runs/${p.id}/events`, { epoch: 2, kind: "gate", text: "Gate G4: x" });
    expect(res.status).toBe(409);
    expect(JSON.stringify(await res.json())).toContain("Questions and gates are only allowed during run phase.");
    expect(await runRow(p.id)).toMatchObject({ state: "running" });
  });

  it("plan, checkpoint and base are refused on a plan run", async () => {
    const p = await seed("running", "plan", { snapshot: JSON.stringify({ plan: { repo_plan: true } }) });
    expect((await post(`/v1/runs/${p.id}/plan`, { epoch: 2, checkpoints: [{ n: 1, title: "a" }] })).status).toBe(409);
    expect((await post(`/v1/runs/${p.id}/checkpoint`, { epoch: 2, n: 1, state: "working" })).status).toBe(409);
    expect((await post(`/v1/runs/${p.id}/base`, { epoch: 2, sha: SHA })).status).toBe(409);
    expect(await one(`SELECT base_sha FROM runs WHERE id = ?1`, p.id)).toEqual({ base_sha: null });
    expect(await one<{ c: number }>(`SELECT count(*) c FROM checkpoints WHERE run_id = ?1`, p.id)).toEqual({ c: 0 });
  });
});

describe("sweepFailedRuns", () => {
  it("settles a failed plan run once", async () => {
    const p = await seed("failed", "plan", { reason: "timeout" });
    await runCron(testEnv, NOW);
    expect(await column(p.taskId)).toBe("plan");
    const notes = () => one<{ c: number }>(`SELECT count(*) c FROM run_events WHERE run_id = ?1 AND kind = 'notified' AND text = 'failed'`, p.id);
    expect(await notes()).toEqual({ c: 1 });
    const rev = await one(`SELECT rev FROM tasks WHERE id = ?1`, p.taskId);
    await runCron(testEnv, NOW);
    expect(await notes()).toEqual({ c: 1 });
    expect(await one(`SELECT rev FROM tasks WHERE id = ?1`, p.taskId)).toEqual(rev);
  });
});
