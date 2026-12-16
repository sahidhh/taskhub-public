// cancel, accept, reject, and delete cancelling active runs. Runs are inserted directly.
// Run ids rise with a counter.
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { setClock } from "../src/clock";
import { call, DEV, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const NOW = Date.UTC(2031, 6, 2, 10, 0, 0);
let owner: TestDevice;
let device: TestDevice;
let web: TestDevice;
let worker: TestDevice;
let n = 0;

const post = (path: string, token: string, body?: unknown) => call("POST", path, { token, body });
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const all = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).all<T>()).results;
const run = (id: string) => one(`SELECT * FROM runs WHERE id = ?1`, id);
const task = (id: string) => one(`SELECT * FROM tasks WHERE id = ?1`, id);
const changes = (id: string) => all(`SELECT field, old, new, actor FROM changes WHERE entity_id = ?1 ORDER BY seq`, id);
const events = (id: string) => all(`SELECT kind, text, at FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);

/** A task in `column` and a run in `state`. */
async function seed(state: string, column: string | null, f: { task?: Obj; run?: Obj } = {}) {
  const k = ++n;
  const taskId = `rh-${k}`;
  const t: Obj = { id: taskId, code: 9000 + k, name: "A task", project: "rhp", delegate: 1, column, status: "todo", body: "", rev: 1, ...f.task };
  const r: Obj = {
    id: `01RHM${String(k).padStart(21, "0")}`, // rises with k
    task_id: taskId,
    op_id: `rh-op-${k}`,
    state,
    runner: "runner-a",
    agent: "agent-a",
    model: "sonnet",
    project: "rhp",
    attempt: 1,
    epoch: 2,
    worker: state === "running" ? "box" : null,
    lease_until: state === "running" ? NOW + 1000 : null,
    started: 1,
    queued_at: NOW,
    run_at: NOW - 5000,
    refused_by: "[]",
    ...f.run,
  };
  const ins = (table: string, o: Obj) =>
    db
      .prepare(`INSERT INTO ${table}(${Object.keys(o).map((c) => `"${c}"`).join(",")}) VALUES(${Object.keys(o).map((_, i) => `?${i + 1}`).join(",")})`)
      .bind(...Object.values(o))
      .run();
  await ins("tasks", t);
  await ins("runs", r);
  return { id: r.id as string, taskId };
}

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  web = await makeDevice("web");
  worker = await makeDevice("worker");
});
beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "counters", "changes", "outbox_receipts"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db.prepare(`DELETE FROM tasks`).run();
  await db.prepare(`DELETE FROM projects WHERE id = 'rhp'`).run();
  await db
    .prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits, auto_accept) VALUES('rhp', 'rhp', 'git@example.com:x/y.git', 'runner-a', '{}', '{}', 0)`)
    .run();
  setClock(DEV, NOW);
});
afterEach(() => setClock(DEV, null));

describe("accept closes the task", () => {
  it("review -> done; task done with completed_on and column Done", async () => {
    const { id, taskId } = await seed("review", "review");
    const res = await post(`/v1/runs/${id}/accept`, owner.token);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "done" });
    expect(await run(id)).toMatchObject({ state: "done", result: "done", ended_at: NOW, lease_until: null });
    expect(await task(taskId)).toMatchObject({ column: "done", status: "done", completed_on: "2031-07-02", rev: 2 });
    expect(await changes(taskId)).toEqual([
      { field: "column", old: "review", new: "done", actor: owner.id },
      { field: "status", old: "todo", new: "done", actor: owner.id },
    ]);
    expect((await events(id)).map((e) => e.text)).toEqual(["done"]);
  });

  it("a run that is not in review gets 409 with its state; unknown run 404; nothing changes", async () => {
    const { id, taskId } = await seed("running", "run");
    const res = await post(`/v1/runs/${id}/accept`, owner.token);
    expect(res.status).toBe(409);
    expect(((await res.json()) as Obj).current).toEqual({ state: "running" });
    expect((await run(id)).state).toBe("running");
    expect(await task(taskId)).toMatchObject({ column: "run", status: "todo", rev: 1 });
    expect((await post(`/v1/runs/01RHMNONE/accept`, owner.token)).status).toBe(404);
  });

  it("a second accept is 409 and does not touch the task again", async () => {
    const { id, taskId } = await seed("review", "review");
    expect((await post(`/v1/runs/${id}/accept`, device.token)).status).toBe(200);
    expect((await post(`/v1/runs/${id}/accept`, device.token)).status).toBe(409);
    expect((await task(taskId)).rev).toBe(2);
  });

  it("manual move wins: a task moved to Plan stays; the run still ends done", async () => {
    const { id, taskId } = await seed("review", "plan");
    expect((await post(`/v1/runs/${id}/accept`, web.token)).status).toBe(200);
    expect((await run(id)).state).toBe("done");
    expect(await task(taskId)).toMatchObject({ column: "plan", status: "todo", completed_on: null, rev: 1 });
    expect(await changes(taskId)).toEqual([]);
  });
});

describe("reject", () => {
  it("no reason, blank reason, wrong type, no body -> 422 and nothing changes", async () => {
    const { id, taskId } = await seed("review", "review");
    for (const body of [undefined, {}, { reason: "" }, { reason: "   " }, { reason: 5 }, { reason: "x".repeat(2001) }]) {
      const res = await post(`/v1/runs/${id}/reject`, owner.token, body);
      expect(res.status).toBe(422);
    }
    expect((await run(id)).state).toBe("review");
    expect(await task(taskId)).toMatchObject({ column: "review", body: "", rev: 1 });
  });

  it("with a reason: run rejected, reason stored, note added, column Plan", async () => {
    const { id, taskId } = await seed("review", "review", { task: { body: "Spec text.\n" } });
    const res = await post(`/v1/runs/${id}/reject`, device.token, { reason: "Wrong approach." });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "rejected" });
    expect(await run(id)).toMatchObject({ state: "rejected", result: "rejected", reason: "Wrong approach.", ended_at: NOW });
    expect(await task(taskId)).toMatchObject({ column: "plan", status: "todo", body: "Spec text.\n\nRun rejected: Wrong approach.\n", body_rev: 1, rev: 2 });
    expect(await changes(taskId)).toEqual([
      { field: "column", old: "review", new: "plan", actor: device.id },
      { field: "note", old: null, new: "Run rejected: Wrong approach.", actor: device.id },
    ]);
  });

  it("empty body gets the note as its first line", async () => {
    const { id, taskId } = await seed("review", "review");
    await post(`/v1/runs/${id}/reject`, owner.token, { reason: "No." });
    expect((await task(taskId)).body).toBe("Run rejected: No.\n");
  });

  it("a run not in review gets 409 and the task stays; reason is checked first (422)", async () => {
    const { id, taskId } = await seed("queued", "run");
    expect((await post(`/v1/runs/${id}/reject`, owner.token, { reason: "x" })).status).toBe(409);
    expect((await post(`/v1/runs/${id}/reject`, owner.token, {})).status).toBe(422);
    expect(await task(taskId)).toMatchObject({ column: "run", body: "", rev: 1 });
  });

  it("manual move wins: a task in Ready stays, the run is still rejected, no note", async () => {
    const { id, taskId } = await seed("review", "ready");
    expect((await post(`/v1/runs/${id}/reject`, owner.token, { reason: "No." })).status).toBe(200);
    expect((await run(id)).state).toBe("rejected");
    expect(await task(taskId)).toMatchObject({ column: "ready", body: "", rev: 1 });
  });
});

describe("cancel", () => {
  it("running run in Run: task goes to Ready; a beat afterwards replies cancelled", async () => {
    const { id, taskId } = await seed("running", "run");
    const res = await post(`/v1/runs/${id}/cancel`, owner.token);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "cancelled", phase: "run" });
    expect(await run(id)).toMatchObject({ state: "cancelled", result: "cancelled", ended_at: NOW, lease_until: null });
    expect(await task(taskId)).toMatchObject({ column: "ready", rev: 2 });
    expect(await changes(taskId)).toEqual([{ field: "column", old: "run", new: "ready", actor: owner.id }]);
    const beat = await post(`/v1/runs/${id}/beat`, worker.token, { epoch: 2, worker: "box" });
    expect(beat.status).toBe(200);
    expect(await beat.json()).toEqual({ state: "cancelled" });
    expect((await run(id)).lease_until).toBeNull();
  });

  it.each(["queued", "needs-input"])("%s run is cancelled too", async (state) => {
    const { id, taskId } = await seed(state, "run");
    expect((await post(`/v1/runs/${id}/cancel`, web.token)).status).toBe(200);
    expect((await run(id)).state).toBe("cancelled");
    expect((await task(taskId)).column).toBe("ready");
  });

  it("task not in Run keeps its column (a manual move wins)", async () => {
    const { id, taskId } = await seed("queued", "plan");
    expect((await post(`/v1/runs/${id}/cancel`, owner.token)).status).toBe(200);
    expect(await task(taskId)).toMatchObject({ column: "plan", rev: 1 });
  });

  it("ended runs and review runs get 409; the second cancel is 409", async () => {
    for (const state of ["review", "done", "failed", "rejected"]) {
      const { id } = await seed(state, "review");
      expect((await post(`/v1/runs/${id}/cancel`, owner.token)).status).toBe(409);
      expect((await run(id)).state).toBe(state);
    }
    const { id } = await seed("running", "run");
    expect((await post(`/v1/runs/${id}/cancel`, owner.token)).status).toBe(200);
    expect((await post(`/v1/runs/${id}/cancel`, owner.token)).status).toBe(409);
  });

  it.each(["queued", "running", "needs-input"])("cancel %s during phase <> 'run' returns to review and strips $.split", async (state) => {
    const { id, taskId } = await seed(state, "run", {
      run: { phase: "merge_close", snapshot: JSON.stringify({ split: { step: 1 }, keep: 1 }) },
    });
    const res = await post(`/v1/runs/${id}/cancel`, owner.token);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "review", phase: "run" });
    const r = await run(id);
    expect(r).toMatchObject({ state: "review", result: "review", phase: "run", ended_at: null, reason: "recovery cancelled" });
    expect(JSON.parse(r.snapshot as string)).toEqual({ keep: 1 });
    expect(await task(taskId)).toMatchObject({ column: "review", rev: 2 });
    expect((await events(id)).map((e) => e.text)).toEqual(["recovery_abort: cancelled"]);
  });
});

describe("scopes", () => {
  it("worker and no token cannot use the human routes", async () => {
    const { id } = await seed("review", "review");
    for (const a of ["cancel", "accept", "reject"]) {
      expect((await post(`/v1/runs/${id}/${a}`, worker.token, { reason: "x" })).status).toBe(403);
      expect((await call("POST", `/v1/runs/${id}/${a}`, { body: { reason: "x" } })).status).toBe(401);
    }
    expect((await run(id)).state).toBe("review");
  });
});

describe("delete cancels active runs", () => {
  it("a running run is cancelled with reason 'task deleted'", async () => {
    const { id, taskId } = await seed("running", "run");
    const res = await call("DELETE", `/v1/tasks/${taskId}`, { token: owner.token });
    expect(res.status).toBe(200);
    expect(await run(id)).toMatchObject({ state: "cancelled", result: "cancelled", reason: "task deleted", ended_at: NOW, lease_until: null });
    expect((await task(taskId)).deleted_at).not.toBeNull();
    expect((await events(id)).map((e) => e.text)).toEqual(["cancelled: task deleted"]);
    const beat = await post(`/v1/runs/${id}/beat`, worker.token, { epoch: 2, worker: "box" });
    expect(await beat.json()).toEqual({ state: "cancelled" });
  });

  it("queued and needs-input runs are cancelled; review and ended runs and other tasks are not", async () => {
    const a = await seed("queued", "run");
    const q = await seed("needs-input", "run", { run: { task_id: a.taskId, op_id: "rh-op-extra" } });
    const done = await seed("done", "run", { run: { task_id: a.taskId, op_id: "rh-op-extra2" } });
    const rev = await seed("review", "run", { run: { task_id: a.taskId, op_id: "rh-op-extra3" } });
    const other = await seed("running", "run");
    expect((await call("DELETE", `/v1/tasks/${a.taskId}`, { token: owner.token })).status).toBe(200);
    expect((await run(a.id)).state).toBe("cancelled");
    expect((await run(q.id)).state).toBe("cancelled");
    expect((await run(done.id)).state).toBe("done");
    expect((await run(rev.id)).state).toBe("review");
    expect((await run(other.id)).state).toBe("running");
  });

  it("deleting an unknown or already deleted task cancels nothing and returns 404", async () => {
    const { id, taskId } = await seed("running", "run");
    await db.prepare(`UPDATE tasks SET deleted_at = '2031-01-01T00:00:00.000Z' WHERE id = ?1`).bind(taskId).run();
    expect((await call("DELETE", `/v1/tasks/${taskId}`, { token: owner.token })).status).toBe(404);
    expect((await run(id)).state).toBe("running");
  });

  it("a non-owner delete is refused and the run stays", async () => {
    const { id, taskId } = await seed("running", "run");
    expect((await call("DELETE", `/v1/tasks/${taskId}`, { token: device.token })).status).toBe(403);
    expect((await run(id)).state).toBe("running");
  });
});
