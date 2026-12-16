// POST /v1/claim. Runs are inserted directly; the clock is fixed per test; fetch (ntfy) is mocked.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { sha256Hex } from "../src/auth";
import { setClock } from "../src/clock";
import { ulid } from "../src/ulid";
import { call, DEV, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const env = testEnv as unknown as Record<string, string | undefined>;
const NOW = Date.UTC(2031, 2, 1, 10, 0, 0);
const DAY = "2031-03-01";
const MIN = 60_000;
let worker: TestDevice;
let owner: TestDevice;
let fetchMock: ReturnType<typeof vi.spyOn>;
let n = 0;

const CFG = { "runner-a": { mode: "step", timeout_min: 30, stale_min: 10 } };
const body = (o: Obj = {}) => ({
  worker: "box",
  projects: ["cp"],
  runners: ["runner-a"],
  agent_pairs: ["runner-a:agent-a"],
  model_pairs: ["runner-a:sonnet"],
  resume_only: false,
  runner_cfg: CFG,
  ...o,
});
const claim = (o: Obj = {}, who = worker) => call("POST", "/v1/claim", { token: who.token, body: body(o) });
type Claimed = { run: Obj & { id: string }; token: string; epoch: number; snapshot: Obj; checkpoints: Obj[]; project: Obj };
const won = async (res: Response) => (await res.json()) as Claimed;
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const all = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).all<T>()).results;

async function seedProject(id: string, limits: Obj | null = { runs_per_day: 50 }) {
  await db.prepare(`DELETE FROM projects WHERE id = ?1`).bind(id).run();
  await db
    .prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits) VALUES(?1, ?1, 'git@example.com:x/y.git', 'runner-a', ?2, ?3)`)
    .bind(id, JSON.stringify({ unit: "pytest -q" }), limits ? JSON.stringify(limits) : null)
    .run();
}

async function seedTask(f: Obj = {}) {
  const k = ++n;
  const t: Obj = { id: `ct-${k}`, code: 5000 + k, name: "A task", project: "cp", delegate: 1, column: "run", body: "", rev: 1, ...f };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  return t.id as string;
}

// Run ids rise with each seed: the claim orders by run_at, then id, so random ULID tails would make "oldest" a coin flip.
let runSeq = 0;
const seqId = () => ulid().slice(0, 10) + String(++runSeq).padStart(16, "0");

async function seedRun(f: Obj = {}, taskFields: Obj = {}) {
  const taskId = (f.task_id as string | undefined) ?? (await seedTask(taskFields));
  const r: Obj = {
    id: seqId(),
    task_id: taskId,
    op_id: ulid(),
    state: "queued",
    runner: "runner-a",
    agent: "agent-a",
    model: "sonnet",
    project: "cp",
    attempt: 0,
    lost: 0,
    epoch: 0,
    started: 0,
    queued_at: NOW,
    day_cap: 50,
    refused_by: "[]",
    snapshot: JSON.stringify({ spec: { rev: 1, updated_by: null, text: "s" }, plan: { rev: 1, updated_by: null, text: "p" }, checks: ["unit"] }),
    ...f,
  };
  const cols = Object.keys(r);
  await db
    .prepare(`INSERT INTO runs(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => r[c]))
    .run();
  return { id: r.id as string, taskId };
}
const setCounter = (key: string, v: number) =>
  db.prepare(`INSERT INTO counters(day, "key", n) VALUES(?1, ?2, ?3) ON CONFLICT(day, "key") DO UPDATE SET n = ?3`).bind(DAY, key, v).run();
const counter = async (key: string) => (await db.prepare(`SELECT n FROM counters WHERE day = ?1 AND "key" = ?2`).bind(DAY, key).first<{ n: number }>())?.n ?? 0;
const ntfy = () => fetchMock.mock.calls.map((c: unknown[]) => ({ url: String(c[0]), body: String((c[1] as RequestInit).body) }));

beforeAll(async () => {
  worker = await makeDevice("worker");
  owner = await makeDevice("owner");
});
beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "counters", "changes"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db.prepare(`DELETE FROM tasks`).run();
  await seedProject("cp");
  setClock(DEV, NOW);
  env.NTFY_URL = "http://ntfy.test";
  fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
});
afterEach(() => {
  setClock(DEV, null);
  vi.restoreAllMocks();
});

describe("claim basics", () => {
  it("claims the oldest eligible run, mints a token, counts the first claim", async () => {
    const a = await seedRun();
    await db.prepare(`INSERT INTO checkpoints(run_id, n, title, state, epoch) VALUES(?1, 1, 'first', 'pending', 0)`).bind(a.id).run();
    await seedRun();
    const res = await claim();
    expect(res.status).toBe(200);
    const c = await won(res);
    expect(c.run).toMatchObject({ id: a.id, state: "running", worker: "box", epoch: 1, attempt: 1, started: 1, lease_until: NOW + 300_000, beat_at: NOW, attempt_started: NOW });
    expect(c.run).not.toHaveProperty("run_token_hash");
    expect(c.epoch).toBe(1);
    expect(c.snapshot).toMatchObject({ checks: ["unit"] });
    expect(c.checkpoints).toEqual([{ n: 1, title: "first", state: "pending", commit: null, epoch: 0, at: null }]);
    expect(c.project).toEqual({ id: "cp", checks: { unit: "pytest -q" }, limits: { runs_per_day: 50 } });
    expect((await one<{ h: string }>(`SELECT run_token_hash AS h FROM runs WHERE id = ?1`, a.id)).h).toBe(await sha256Hex(c.token));
    expect(await counter("runs")).toBe(1);
    expect(await counter("runs:cp")).toBe(1);
    expect(await call("POST", "/v1/claim", { token: owner.token, body: body() }).then((r) => r.status)).toBe(403);
  });

  it("nothing queued -> {run: null, reason: none}", async () => {
    expect(await (await claim()).json()).toEqual({ run: null, reason: "none" });
  });
});

describe("interleaving", () => {
  it("2 concurrent claims for 1 run: exactly one winner, epoch 1, attempt 1", async () => {
    await seedRun();
    const [a, b] = await Promise.all([claim({ worker: "box" }), claim({ worker: "box2" })]);
    const ra = (await a.json()) as Obj;
    const rb = (await b.json()) as Obj;
    const winners = [ra, rb].filter((r) => r.run !== null);
    expect(winners).toHaveLength(1);
    expect(winners[0]).toMatchObject({ epoch: 1, run: { attempt: 1, epoch: 1 } });
    expect([ra, rb].filter((r) => r.run === null)).toEqual([{ run: null, reason: "none" }]);
    expect(await counter("runs")).toBe(1);
  });
});

describe("lease loss", () => {
  it("an expired lease is requeued with lost + 1 and an ops ntfy", async () => {
    const r = await seedRun({ state: "running", worker: "gone", attempt: 1, epoch: 1, started: 1, lease_until: NOW - 1000, attempt_started: NOW - 6 * MIN, timeout_min: 30, run_token_hash: "x" }, { code: 12 });
    const res = await claim({ projects: ["other"] });
    expect(await res.json()).toEqual({ run: null, reason: "none" });
    expect(await one(`SELECT state, lost, lease_until, run_token_hash, epoch FROM runs WHERE id = ?1`, r.id)).toEqual({ state: "queued", lost: 1, lease_until: null, run_token_hash: null, epoch: 1 });
    expect((await all<{ text: string }>(`SELECT text FROM run_events WHERE run_id = ?1 AND kind = 'state'`, r.id)).map((e) => e.text)).toEqual(["lease expired"]);
    expect(ntfy()).toEqual([{ url: "http://ntfy.test/taskhub-ops", body: "worker gone lost, #12 requeued" }]);
    // a second claim does not alert again for the same loss
    await claim({ projects: ["other"] });
    expect(ntfy()).toHaveLength(1);
  });

  it("the requeued run is claimable in the same claim and resumes (epoch + 1, not counted)", async () => {
    const r = await seedRun({ state: "running", worker: "gone", attempt: 1, epoch: 1, started: 1, lease_until: NOW - 1, attempt_started: NOW - MIN });
    const c = await won(await claim());
    expect(c.run).toMatchObject({ id: r.id, epoch: 2, attempt: 2, lost: 1 });
    expect(await counter("runs")).toBe(0);
  });

  it("the third loss fails the run 'lease expired x3', moves the task to Plan with a note, pings tasks", async () => {
    const r = await seedRun({ state: "running", worker: "gone", attempt: 3, epoch: 3, started: 1, lost: 2, lease_until: NOW - 1, attempt_started: NOW - MIN, timeout_min: 30 }, { code: 182, body: "old body\n" });
    await claim({ projects: ["other"] });
    expect(await one(`SELECT state, result, reason, lost, ended_at FROM runs WHERE id = ?1`, r.id)).toEqual({ state: "failed", result: "failed", reason: "lease expired x3", lost: 3, ended_at: NOW });
    const t = await one<{ column: string; body: string; rev: number; body_rev: number }>(`SELECT "column", body, rev, body_rev FROM tasks WHERE id = ?1`, r.taskId);
    expect(t).toEqual({ column: "plan", body: "old body\n\nRun failed: lease expired x3.\n", rev: 2, body_rev: 1 });
    expect(await all(`SELECT field, new FROM changes WHERE entity_id = ?1 ORDER BY seq`, r.taskId)).toEqual([
      { field: "column", new: "plan" },
      { field: "note", new: "Run failed: lease expired x3." },
    ]);
    expect(ntfy()).toEqual([{ url: "http://ntfy.test/tasks", body: "Run failed: lease expired x3." }]);
  });

  it("project limits.max_attempts 2 fails at the second loss", async () => {
    await seedProject("cp", { max_attempts: 2 });
    const r = await seedRun({ state: "running", worker: "gone", attempt: 2, started: 1, lost: 1, lease_until: NOW - 1, attempt_started: NOW - MIN });
    await claim({ projects: ["other"] });
    expect((await one<{ state: string }>(`SELECT state FROM runs WHERE id = ?1`, r.id)).state).toBe("failed");
  });

  it("a manual move wins: a task no longer in Run or Review stays where it is", async () => {
    const r = await seedRun({ state: "running", worker: "gone", attempt: 3, started: 1, lost: 2, lease_until: NOW - 1, attempt_started: NOW - MIN }, { column: "ready" });
    await claim({ projects: ["other"] });
    expect((await one<{ column: string }>(`SELECT "column" FROM tasks WHERE id = ?1`, r.taskId)).column).toBe("ready");
  });
});

describe("timeout", () => {
  it("past timeout_min with an expired lease -> failed timeout, not requeued", async () => {
    const r = await seedRun({ state: "running", worker: "gone", attempt: 1, epoch: 1, started: 1, lease_until: NOW - 1, attempt_started: NOW - 31 * MIN, timeout_min: 30 }, { code: 190 });
    await claim({ projects: ["other"] });
    expect(await one(`SELECT state, reason, lost FROM runs WHERE id = ?1`, r.id)).toEqual({ state: "failed", reason: "timeout", lost: 0 });
    expect((await one<{ column: string }>(`SELECT "column" FROM tasks WHERE id = ?1`, r.taskId)).column).toBe("plan");
    expect(ntfy()).toEqual([{ url: "http://ntfy.test/tasks", body: "Run failed: timeout." }]);
  });

  it("a live lease past timeout is left alone (the worker kills it)", async () => {
    const r = await seedRun({ state: "running", worker: "box", attempt: 1, started: 1, lease_until: NOW + MIN, attempt_started: NOW - 40 * MIN, timeout_min: 30 });
    await claim({ projects: ["other"] });
    expect((await one<{ state: string }>(`SELECT state FROM runs WHERE id = ?1`, r.id)).state).toBe("running");
  });
});

describe("daily caps", () => {
  it("the 11th first claim of the day -> cap_reached", async () => {
    await setCounter("runs", 9);
    await seedRun();
    await seedRun();
    expect((await won(await claim())).run).toBeTruthy(); // 10th
    expect(await counter("runs")).toBe(10);
    expect(await (await claim()).json()).toEqual({ run: null, reason: "cap_reached" });
    expect(await counter("runs")).toBe(10);
  });

  it("the per-project cap works and another project still claims", async () => {
    await seedProject("cp2");
    await seedRun({ day_cap: 1 });
    await seedRun({ day_cap: 1 });
    expect((await won(await claim({ projects: ["cp", "cp2"] }))).run).toBeTruthy();
    expect(await counter("runs:cp")).toBe(1);
    expect(await (await claim({ projects: ["cp"] })).json()).toEqual({ run: null, reason: "cap_reached" });
    await seedRun({ project: "cp2" });
    expect((await won(await claim({ projects: ["cp", "cp2"] }))).run).toMatchObject({ project: "cp2" });
  });

  it("day_cap 0 blocks first claims of that project", async () => {
    await seedRun({ day_cap: 0 });
    expect(await (await claim()).json()).toEqual({ run: null, reason: "cap_reached" });
  });

  it("a resume (started = 1) is claimed past the cap and is not counted", async () => {
    await setCounter("runs", 10);
    await setCounter("runs:cp", 50);
    const r = await seedRun({ started: 1, attempt: 1, epoch: 1 });
    const c = await won(await claim());
    expect(c.run).toMatchObject({ id: r.id, attempt: 2, epoch: 2 });
    expect(await counter("runs")).toBe(10);
    expect(await counter("runs:cp")).toBe(50);
  });
});

describe("filters (one negative each)", () => {
  const none = { run: null, reason: "none" };
  it("future run_at", async () => {
    await seedRun({ run_at: NOW + MIN });
    expect(await (await claim()).json()).toEqual(none);
  });
  it("project not listed", async () => {
    await seedRun();
    expect(await (await claim({ projects: ["zzz"] })).json()).toEqual(none);
  });
  it("runner not listed", async () => {
    await seedRun();
    expect(await (await claim({ runners: ["pi"] })).json()).toEqual(none);
  });
  it("agent pair not listed", async () => {
    await seedRun();
    expect(await (await claim({ agent_pairs: ["runner-a:other"] })).json()).toEqual(none);
  });
  it("model pair not listed", async () => {
    await seedRun();
    expect(await (await claim({ model_pairs: ["runner-a:opus"] })).json()).toEqual(none);
  });
  it("worker in refused_by", async () => {
    await seedRun({ refused_by: JSON.stringify(["box"]) });
    expect(await (await claim()).json()).toEqual(none);
    expect((await won(await claim({ worker: "box2" }))).run).toBeTruthy();
  });
  it("undone blocker", async () => {
    const blocker = await seedTask({ status: "todo" });
    await seedRun({}, { blocked_by: JSON.stringify([blocker]) });
    expect(await (await claim()).json()).toEqual(none);
    await db.prepare(`UPDATE tasks SET status = 'done' WHERE id = ?1`).bind(blocker).run();
    expect((await won(await claim())).run).toBeTruthy();
  });
  it("resume_only with a fresh run", async () => {
    await seedRun();
    expect(await (await claim({ resume_only: true })).json()).toEqual(none);
  });
  it("a null agent and model need no pair", async () => {
    await seedRun({ agent: null, model: null });
    expect((await won(await claim({ agent_pairs: [], model_pairs: [] }))).run).toBeTruthy();
  });
});

describe("bound parameters", () => {
  const list = (k: number) => Array.from({ length: k }, (_, i) => `p${i}`);
  it("101 bound params -> 422; 100 is allowed", async () => {
    const over = await claim({ projects: list(93 - 3), runners: list(3), agent_pairs: [], model_pairs: [] });
    expect(over.status).toBe(422);
    expect(((await over.json()) as Obj).error).toBe("rejected");
    const ok = await claim({ projects: list(92 - 3), runners: list(3), agent_pairs: [], model_pairs: [] });
    expect(ok.status).toBe(200);
  });
});

describe("cap per row", () => {
  it("global cap reached, a fresh run queued before a resume -> the resume is claimed", async () => {
    await setCounter("runs", 10);
    await seedRun(); // fresh, sorts first (run_at NULL, lower id)
    const resume = await seedRun({ started: 1, attempt: 1, epoch: 1, run_at: NOW - MIN });
    const c = await won(await claim());
    expect(c.run.id).toBe(resume.id);
  });
  it("a capped project does not block a run of another project", async () => {
    await seedProject("cp2");
    await setCounter("runs:cp", 50);
    await seedRun();
    const other = await seedRun({ project: "cp2" });
    expect((await won(await claim({ projects: ["cp", "cp2"] }))).run.id).toBe(other.id);
  });
});

describe("dotted runner name", () => {
  it("mode, timeout_min and stale_min are stored for pi.v2", async () => {
    await seedRun({ runner: "pi.v2", agent: null, model: null });
    const cfg = { "pi.v2": { mode: "commit-watch", timeout_min: 180, stale_min: 45 } };
    const c = await won(await claim({ runners: ["pi.v2"], runner_cfg: cfg }));
    expect(c.run).toMatchObject({ mode: "commit-watch", timeout_min: 180, stale_min: 45 });
    expect(await one(`SELECT mode, timeout_min, stale_min FROM runs WHERE id = ?1`, c.run.id)).toEqual({ mode: "commit-watch", timeout_min: 180, stale_min: 45 });
  });
});

describe("project limits", () => {
  it("limits.timeout_min 20 and runner_cfg 30 -> stored 20", async () => {
    await seedProject("cp", { timeout_min: 20 });
    await seedRun();
    const c = await won(await claim());
    expect(c.run).toMatchObject({ timeout_min: 20, stale_min: 10, mode: "step" });
  });
  it("the runner value wins when it is smaller; a missing limit keeps the runner value", async () => {
    await seedProject("cp", { timeout_min: 60, stale_min: 5 });
    await seedRun();
    expect((await won(await claim())).run).toMatchObject({ timeout_min: 30, stale_min: 5 });
  });
  it("a limit with no runner value is stored; mode comes from runner_cfg only", async () => {
    await seedProject("cp", { timeout_min: 15 });
    await seedRun();
    const c = await won(await claim({ runner_cfg: { "runner-a": { mode: "step" } } }));
    expect(c.run).toMatchObject({ timeout_min: 15, stale_min: null, mode: "step" });
  });
});

describe("validation", () => {
  it("rejects a bad body with 422", async () => {
    for (const bad of [{ worker: 5 }, { projects: "cp" }, { runners: [1] }, { resume_only: "no" }, { runner_cfg: [] }]) {
      expect((await claim(bad)).status).toBe(422);
    }
  });
});

describe("model_pairs storage and bounds", () => {
  const col = async () => (await one<{ p: string }>(`SELECT model_pairs AS p FROM devices WHERE id = ?1`, worker.id)).p;
  const raw = (o: Obj) => call("POST", "/v1/claim", { token: worker.token, body: o });
  const base = { worker: "box", projects: ["cp"], runners: ["runner-a"], runner_cfg: CFG };

  it("an explicit model_pairs null leaves the stored list alone; [] still stores []", async () => {
    expect((await claim({ model_pairs: ["runner-a:sonnet", "a:b"] })).status).toBe(200);
    expect((await raw({ ...base, model_pairs: null })).status).toBe(200);
    expect(await col()).toBe('["a:b","runner-a:sonnet"]');
    expect((await raw({ ...base, model_pairs: [] })).status).toBe(200);
    expect(await col()).toBe("[]");
  });

  it("a claim without the model_pairs key leaves the stored list alone", async () => {
    expect((await claim({ model_pairs: ["runner-a:sonnet", "a:b"] })).status).toBe(200);
    expect(await col()).toBe('["a:b","runner-a:sonnet"]');
    expect((await raw(base)).status).toBe(200);
    expect(await col()).toBe('["a:b","runner-a:sonnet"]');
    expect((await claim({ model_pairs: [] })).status).toBe(200);
    expect(await col()).toBe("[]");
  });

  it("item length 129 (64 + colon + 64) is accepted, 130 is rejected", async () => {
    const legal = `${"a".repeat(64)}:${"b".repeat(64)}`;
    expect(legal.length).toBe(129);
    expect((await claim({ model_pairs: [legal] })).status).toBe(200);
    expect(await col()).toBe(JSON.stringify([legal]));
    expect((await claim({ model_pairs: [`${"a".repeat(64)}:${"b".repeat(65)}`] })).status).toBe(422);
    expect(await col()).toBe(JSON.stringify([legal]));
  });

  it("exactly 64 items are accepted, 65 are rejected", async () => {
    const mk = (k: number) => Array.from({ length: k }, (_, i) => `r:m${i}`);
    expect((await claim({ projects: [], runners: [], agent_pairs: [], model_pairs: mk(64) })).status).toBe(200);
    expect(JSON.parse(await col())).toHaveLength(64);
    expect((await claim({ projects: [], runners: [], agent_pairs: [], model_pairs: mk(65) })).status).toBe(422);
  });
});

describe("recovery claim routing and caps", () => {
  it("claims started=1 recovery runs (merge_continue, resume, split) past daily caps and under resume_only without incrementing counters", async () => {
    await setCounter("runs", 10);
    await setCounter("runs:cp", 50);
    for (const phase of ["merge_continue", "resume", "split"]) {
      const r = await seedRun({ started: 1, attempt: 1, epoch: 1, phase });
      const c = await won(await claim({ resume_only: true }));
      expect(c.run).toMatchObject({ id: r.id, phase, attempt: 2, epoch: 2, started: 1 });
      expect(await counter("runs")).toBe(10);
      expect(await counter("runs:cp")).toBe(50);
    }
  });

  it("split is skipped by commit-watch-only workers (reason: none) while merge_* still claims; step runner claims split", async () => {
    const watchCfg = { "runner-a": { mode: "commit-watch", timeout_min: 30, stale_min: 10 } };
    const splitRun = await seedRun({ started: 1, attempt: 1, epoch: 1, phase: "split" });
    expect(await (await claim({ runner_cfg: watchCfg })).json()).toEqual({ run: null, reason: "none" });

    const mergeRun = await seedRun({ started: 1, attempt: 1, epoch: 1, phase: "merge_continue" });
    const cMerge = await won(await claim({ runner_cfg: watchCfg }));
    expect(cMerge.run.id).toBe(mergeRun.id);

    const stepCfg = { "runner-a": { mode: "commit-watch" }, other: { mode: "step" } };
    const cSplit = await won(await claim({ runner_cfg: stepCfg }));
    expect(cSplit.run.id).toBe(splitRun.id);
  });

  it("plan runs go only to step-mode workers, fresh or released back to queued; a plan claim counts against the daily caps", async () => {
    const watchCfg = { "runner-a": { mode: "commit-watch", timeout_min: 30, stale_min: 10 } };
    const fresh = await seedRun({ phase: "plan" });
    expect(await (await claim({ runner_cfg: watchCfg })).json()).toEqual({ run: null, reason: "none" });

    const released = await seedRun({ phase: "plan", started: 1, attempt: 1, epoch: 1 });
    expect(await (await claim({ runner_cfg: watchCfg })).json()).toEqual({ run: null, reason: "none" });
    expect(await (await claim({ runner_cfg: watchCfg, resume_only: true })).json()).toEqual({ run: null, reason: "none" });

    const c = await won(await claim());
    expect(c.run).toMatchObject({ id: fresh.id, phase: "plan", started: 1 });
    expect(await counter("runs")).toBe(1);
    expect(await counter("runs:cp")).toBe(1);

    const r = await won(await claim());
    expect(r.run).toMatchObject({ id: released.id, phase: "plan" });
    expect(await counter("runs")).toBe(1);
  });
});

describe("boot: true instant requeue", () => {
  it("rejects non-boolean boot with 422", async () => {
    for (const bad of [{ boot: "yes" }, { boot: 1 }, { boot: null }]) {
      const res = await claim(bad);
      expect(res.status).toBe(422);
      expect(((await res.json()) as Obj).error).toBe("rejected");
    }
  });

  it("boot: true immediately requeues and re-claims a non-expired running run leased to the same worker and increments lost", async () => {
    const r = await seedRun(
      { state: "running", worker: "box", attempt: 1, epoch: 1, started: 1, lost: 0, lease_until: NOW + 4 * MIN, attempt_started: NOW - MIN, timeout_min: 30, run_token_hash: "old" },
      { code: 2201 },
    );
    const c = await won(await claim({ boot: true }));
    expect(c.run).toMatchObject({ id: r.id, state: "running", worker: "box", epoch: 2, attempt: 2, lost: 1 });
    expect((await all<{ text: string }>(`SELECT text FROM run_events WHERE run_id = ?1 AND kind = 'state' ORDER BY seq`, r.id)).map((e) => e.text)).toEqual([
      "lease expired",
      "claimed by box",
    ]);
    expect(ntfy()).toEqual([{ url: "http://ntfy.test/taskhub-ops", body: "worker box lost, #2201 requeued" }]);
  });

  it("boot: true fails a non-expired running run when lost == 2 (lost + 1 >= 3)", async () => {
    const r = await seedRun(
      { state: "running", worker: "box", attempt: 3, epoch: 3, started: 1, lost: 2, lease_until: NOW + 4 * MIN, attempt_started: NOW - MIN, timeout_min: 30 },
      { code: 2202 },
    );
    expect(await (await claim({ boot: true })).json()).toEqual({ run: null, reason: "none" });
    expect(await one(`SELECT state, result, reason, lost, ended_at FROM runs WHERE id = ?1`, r.id)).toEqual({
      state: "failed",
      result: "failed",
      reason: "lease expired x3",
      lost: 3,
      ended_at: NOW,
    });
    expect((await one<{ column: string }>(`SELECT "column" FROM tasks WHERE id = ?1`, r.taskId)).column).toBe("plan");
    expect(ntfy()).toEqual([{ url: "http://ntfy.test/tasks", body: "Run failed: lease expired x3." }]);
  });

  it("boot: true fails a non-expired running run that already exceeded timeout_min", async () => {
    const r = await seedRun(
      { state: "running", worker: "box", attempt: 1, epoch: 1, started: 1, lost: 0, lease_until: NOW + 4 * MIN, attempt_started: NOW - 31 * MIN, timeout_min: 30 },
      { code: 2203 },
    );
    expect(await (await claim({ boot: true })).json()).toEqual({ run: null, reason: "none" });
    expect(await one(`SELECT state, reason, lost FROM runs WHERE id = ?1`, r.id)).toEqual({ state: "failed", reason: "timeout", lost: 0 });
  });

  it("boot: true ignores non-expired running runs leased to a different worker", async () => {
    const r = await seedRun({ state: "running", worker: "other", attempt: 1, epoch: 1, started: 1, lost: 0, lease_until: NOW + 4 * MIN, attempt_started: NOW - MIN, timeout_min: 30 });
    expect(await (await claim({ worker: "box", boot: true })).json()).toEqual({ run: null, reason: "none" });
    expect(await one(`SELECT state, worker, lost FROM runs WHERE id = ?1`, r.id)).toEqual({ state: "running", worker: "other", lost: 0 });
  });

  it("boot: false or omitted leaves non-expired running runs untouched", async () => {
    const r = await seedRun({ state: "running", worker: "box", attempt: 1, epoch: 1, started: 1, lost: 0, lease_until: NOW + 4 * MIN, attempt_started: NOW - MIN, timeout_min: 30 });
    expect(await (await claim({ boot: false })).json()).toEqual({ run: null, reason: "none" });
    expect(await (await claim()).json()).toEqual({ run: null, reason: "none" });
    expect(await one(`SELECT state, worker, lost FROM runs WHERE id = ?1`, r.id)).toEqual({ state: "running", worker: "box", lost: 0 });
  });
});
