// cron run jobs (requeue, sweep, retention, unclaimed alert). Runs are inserted directly; the clock is fixed; fetch (ntfy) is mocked.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { runCron } from "../src/cron";
import { setClock } from "../src/clock";
import { ulid } from "../src/ulid";
import { DEV, testEnv } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const env = testEnv as unknown as Record<string, string | undefined>;
const NOW = Date.UTC(2032, 4, 10, 10, 0, 0);
const DAY_STR = "2032-05-10";
const MIN = 60_000;
const DAY = 24 * 60 * MIN;
let fetchMock: ReturnType<typeof vi.spyOn>;
let n = 0;

const one = async <T = Obj>(sql: string, ...b: unknown[]) => (await db.prepare(sql).bind(...b).first<T>()) as T;
const count = async (sql: string, ...b: unknown[]) => (await one<{ c: number }>(sql, ...b)).c;

async function seedTask(f: Obj = {}) {
  const k = ++n;
  const t: Obj = { id: `cr-t-${k}`, code: 7000 + k, name: "A task", project: "cp", delegate: 1, column: "run", body: "", rev: 1, ...f };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  return t as { id: string; code: number };
}

// Run ids rise with each seed.
let runSeq = 0;
const seqId = () => ulid().slice(0, 10) + String(++runSeq).padStart(16, "0");

async function seedRun(f: Obj = {}, taskFields: Obj = {}) {
  const task = f.task_id ? null : await seedTask(taskFields);
  const r: Obj = {
    id: seqId(),
    task_id: task?.id,
    op_id: ulid(),
    state: "queued",
    runner: "runner-a",
    project: "cp",
    attempt: 0,
    lost: 0,
    epoch: 1,
    started: 0,
    queued_at: NOW - 31 * MIN,
    day_cap: 50,
    refused_by: "[]",
    ...f,
  };
  const cols = Object.keys(r);
  await db
    .prepare(`INSERT INTO runs(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => r[c]))
    .run();
  return { id: r.id as string, task };
}
type Msg = { url: string; body: string };
const ntfy = (): Msg[] => fetchMock.mock.calls.map((c: unknown[]) => ({ url: String(c[0]), body: String((c[1] as RequestInit).body) }));
const ops = () => ntfy().filter((m) => m.url.endsWith("/taskhub-ops"));
const tasksTopic = () => ntfy().filter((m) => m.url.endsWith("/tasks"));
const setCounter = (key: string, v: number) =>
  db.prepare(`INSERT INTO counters(day, "key", n) VALUES(?1, ?2, ?3) ON CONFLICT(day, "key") DO UPDATE SET n = ?3`).bind(DAY_STR, key, v).run();
const ev = (id: string, at: number) =>
  db.prepare(`INSERT INTO run_events(run_id, epoch, kind, text, at) VALUES(?1, 1, 'state', 'x', ?2)`).bind(id, at).run();
const col = (id: string) => one<{ c: string; rev: number }>(`SELECT "column" c, rev FROM tasks WHERE id = ?1`, id);

beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "counters", "changes", "tasks", "projects"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db
    .prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits) VALUES('cp', 'cp', 'git@example.com:x/y.git', 'runner-a', '{}', NULL)`)
    .run();
  setClock(DEV, NOW);
  env.NTFY_URL = "http://ntfy.test";
  fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
});
afterEach(() => {
  setClock(DEV, null);
  vi.restoreAllMocks();
});

describe("requeue by cron", () => {
  it("expired lease with no claim traffic goes back to queued with lost + 1, one state event, one ops ntfy", async () => {
    const a = await seedRun({ state: "running", worker: "box", lease_until: NOW - MIN, attempt_started: NOW - 10 * MIN, timeout_min: 30, run_token_hash: "h", queued_at: NOW });
    await runCron(testEnv, NOW);
    expect(await one(`SELECT state, lost, lease_until, run_token_hash FROM runs WHERE id = ?1`, a.id)).toEqual({ state: "queued", lost: 1, lease_until: null, run_token_hash: null });
    expect(await count(`SELECT count(*) c FROM run_events WHERE run_id = ?1 AND kind = 'state' AND text = 'lease expired'`, a.id)).toBe(1);
    expect(ops()).toHaveLength(1);
    await runCron(testEnv, NOW);
    expect(await one(`SELECT lost FROM runs WHERE id = ?1`, a.id)).toEqual({ lost: 1 });
  });

  it("past the wall clock: failed timeout, task to plan, tasks ntfy; at max lost: failed x3", async () => {
    const t = await seedRun({ state: "running", lease_until: NOW - MIN, attempt_started: NOW - 31 * MIN, timeout_min: 30 });
    const x = await seedRun({ state: "running", lease_until: NOW - MIN, attempt_started: NOW - MIN, timeout_min: 30, lost: 2 });
    await runCron(testEnv, NOW);
    expect(await one(`SELECT state, reason FROM runs WHERE id = ?1`, t.id)).toEqual({ state: "failed", reason: "timeout" });
    expect(await one(`SELECT state, reason, lost FROM runs WHERE id = ?1`, x.id)).toEqual({ state: "failed", reason: "lease expired x3", lost: 3 });
    expect((await col(t.task!.id)).c).toBe("plan");
    expect(tasksTopic()).toHaveLength(2);
  });

  it("a live lease is left alone", async () => {
    const a = await seedRun({ state: "running", lease_until: NOW + MIN, attempt_started: NOW - MIN, timeout_min: 30 });
    await runCron(testEnv, NOW);
    expect(await one(`SELECT state, lost FROM runs WHERE id = ?1`, a.id)).toEqual({ state: "running", lost: 0 });
  });

  it("recovery phase: transient drop preserves phase; timeout/x3 returns to review, strips $.split, moves task to review", async () => {
    const drop = await seedRun({ state: "running", phase: "merge_close", worker: "box", lease_until: NOW - MIN, attempt_started: NOW - 5 * MIN, timeout_min: 30 });
    const to = await seedRun({ state: "running", phase: "split", lease_until: NOW - MIN, attempt_started: NOW - 31 * MIN, timeout_min: 30, snapshot: JSON.stringify({ split: { n: 1 } }) });
    const x3 = await seedRun({ state: "running", phase: "merge_continue", lease_until: NOW - MIN, attempt_started: NOW - MIN, timeout_min: 30, lost: 2 });
    await runCron(testEnv, NOW);
    expect(await one(`SELECT state, lost, phase FROM runs WHERE id = ?1`, drop.id)).toEqual({ state: "queued", lost: 1, phase: "merge_close" });
    expect(await one(`SELECT state, result, phase, ended_at, reason, snapshot FROM runs WHERE id = ?1`, to.id)).toEqual({
      state: "review", result: "review", phase: "run", ended_at: null, reason: "recovery timeout", snapshot: "{}",
    });
    expect(await one(`SELECT state, result, phase, ended_at, reason, lost FROM runs WHERE id = ?1`, x3.id)).toEqual({
      state: "review", result: "review", phase: "run", ended_at: null, reason: "recovery lease expired x3", lost: 3,
    });
    expect((await col(to.task!.id)).c).toBe("review");
    expect((await col(x3.task!.id)).c).toBe("review");
    expect(tasksTopic()).toHaveLength(2);
  });
});

describe("sweep of failed runs", () => {
  const failed = (f: Obj = {}, t: Obj = {}) => seedRun({ state: "failed", result: "failed", reason: "timeout", ended_at: NOW - 10 * MIN, ...f }, t);

  it("failed run whose task is still in run: task to plan, one tasks ntfy, repeat changes nothing", async () => {
    const a = await failed();
    await runCron(testEnv, NOW);
    expect(await col(a.task!.id)).toEqual({ c: "plan", rev: 2 });
    expect(tasksTopic()).toHaveLength(1);
    await runCron(testEnv, NOW);
    expect(await col(a.task!.id)).toEqual({ c: "plan", rev: 2 });
    expect(tasksTopic()).toHaveLength(1);
  });

  it("a task the owner moved to done stays; a task with a newer live run stays; an old failure is skipped", async () => {
    const moved = await failed({}, { column: "done" });
    const t2 = await seedTask();
    const old = await failed({ task_id: t2.id });
    await seedRun({ task_id: t2.id, state: "queued", queued_at: NOW });
    const t3 = await seedTask();
    const stale = await failed({ task_id: t3.id, ended_at: NOW - 2 * DAY });
    await runCron(testEnv, NOW);
    expect((await col(moved.task!.id)).c).toBe("done");
    expect((await col(t2.id)).c).toBe("run");
    expect((await col(t3.id)).c).toBe("run");
    expect(old.id).not.toBe(stale.id);
  });

  it("sweep skips failed recovery phase runs and repairs orphaned recovery review runs once", async () => {
    const badFailed = await failed({ phase: "merge_close" });
    const recOrphan = await seedRun({ state: "review", result: "review", phase: "run", reason: "recovery timeout", progress_at: NOW - 10 * MIN });
    await runCron(testEnv, NOW);
    expect((await col(badFailed.task!.id)).c).toBe("run");
    expect(await col(recOrphan.task!.id)).toEqual({ c: "review", rev: 2 });
    expect(tasksTopic()).toHaveLength(1);
    await runCron(testEnv, NOW);
    expect(tasksTopic()).toHaveLength(1);
  });
});

describe("retention", () => {
  it("ended 91 d: events and checkpoints purged; ended 89 d, running and queued runs: kept", async () => {
    const old = await seedRun({ state: "done", result: "done", ended_at: NOW - 91 * DAY });
    const fresh = await seedRun({ state: "failed", reason: "x", ended_at: NOW - 89 * DAY });
    const live = await seedRun({ state: "running", lease_until: NOW + MIN, started: 1, queued_at: NOW });
    for (const r of [old, fresh, live]) {
      await ev(r.id, NOW - 100 * DAY);
      await db.prepare(`INSERT INTO checkpoints(run_id, n, title, state, epoch) VALUES(?1, 1, 't', 'done', 1)`).bind(r.id).run();
    }
    await runCron(testEnv, NOW);
    const evs = (id: string) => count(`SELECT count(*) c FROM run_events WHERE run_id = ?1 AND kind = 'state' AND text = 'x'`, id);
    const cps = (id: string) => count(`SELECT count(*) c FROM checkpoints WHERE run_id = ?1`, id);
    expect([await evs(old.id), await cps(old.id)]).toEqual([0, 0]);
    expect([await evs(fresh.id), await cps(fresh.id)]).toEqual([1, 1]);
    expect([await evs(live.id), await cps(live.id)]).toEqual([1, 1]);
    expect(await count(`SELECT count(*) c FROM runs WHERE id = ?1`, old.id)).toBe(1);
  });
});

describe("unclaimed alert", () => {
  it("queued 31 min: one ntfy naming the task and runner; the next cron sends none", async () => {
    const a = await seedRun({ queued_at: NOW - 31 * MIN, runner: "ghost" });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(1);
    expect(ops()[0].body).toBe(`#${a.task!.code} has no worker for runner ghost`);
    await runCron(testEnv, NOW + MIN);
    expect(ops()).toHaveLength(1);
    expect(await count(`SELECT count(*) c FROM run_events WHERE run_id = ?1 AND kind = 'notified' AND text = 'unclaimed'`, a.id)).toBe(1);
  });

  it("negative: 29 min, run_at in the future, run_at inside the 30 min", async () => {
    await seedRun({ queued_at: NOW - 29 * MIN });
    await seedRun({ queued_at: NOW - 60 * MIN, run_at: NOW + 5 * MIN });
    await seedRun({ queued_at: NOW - 60 * MIN, run_at: NOW - 10 * MIN });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(0);
  });

  it("the later of run_at and queued_at counts", async () => {
    await seedRun({ queued_at: NOW - 5 * MIN, run_at: NOW - 60 * MIN });
    const b = await seedRun({ queued_at: NOW - 60 * MIN, run_at: NOW - 31 * MIN });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(1);
    expect(ops()[0].body).toContain(`#${b.task!.code} `);
  });

  it("negative: undone blocker -> none; blocker done -> one", async () => {
    const blocker = await seedTask({ status: "open" });
    const done = await seedTask({ status: "done" });
    await seedRun({}, { blocked_by: JSON.stringify([blocker.id]) });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(0);
    const ok = await seedRun({}, { blocked_by: JSON.stringify([done.id]) });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(1);
    expect(ops()[0].body).toContain(`#${ok.task!.code} `);
  });

  it("negative: project cap reached -> none; global cap reached -> none; a resume ignores caps", async () => {
    await setCounter("runs:cp", 50);
    await seedRun({ day_cap: 50 });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(0);
    await setCounter("runs:cp", 0);
    await setCounter("runs", 10);
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(0);
    const resume = await seedRun({ started: 1, attempt: 1 });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(1);
    expect(await count(`SELECT count(*) c FROM run_events WHERE run_id = ?1 AND text = 'unclaimed'`, resume.id)).toBe(1);
  });

  it("a counter below the cap does not block the alert; running and ended runs never alert", async () => {
    await setCounter("runs:cp", 49);
    await setCounter("runs", 9);
    await seedRun({ day_cap: 50 });
    await seedRun({ state: "running", lease_until: NOW + MIN, queued_at: NOW - 60 * MIN });
    await seedRun({ state: "done", ended_at: NOW - MIN, queued_at: NOW - 60 * MIN });
    await runCron(testEnv, NOW);
    expect(ops()).toHaveLength(1);
  });
});
