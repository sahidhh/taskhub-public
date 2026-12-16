// GET /runs, GET /runs/:id, runs in the export, shadow mode refuses run writes. Runs are inserted directly.
// Run ids rise with a counter.
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, any>;
let owner: TestDevice;
let device: TestDevice;
let web: TestDevice;
let worker: TestDevice;
let exporter: TestDevice;
let n = 0;

const setMode = (m: "shadow" | "live") => db.prepare(`UPDATE meta SET value = ?1 WHERE "key" = 'mode'`).bind(m).run();
const get = (path: string, who = owner) => call("GET", path, { token: who.token });
const ins = (table: string, o: Obj) =>
  db
    .prepare(`INSERT INTO ${table}(${Object.keys(o).map((c) => `"${c}"`).join(",")}) VALUES(${Object.keys(o).map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...Object.values(o))
    .run();

async function seedTask(f: Obj = {}) {
  const k = ++n;
  const id = `rr-${k}`;
  await ins("tasks", { id, code: 8000 + k, name: `Task ${k}`, project: "rrp", delegate: 1, column: "run", status: "todo", body: "", rev: 1, ...f });
  return id;
}
async function seedRun(taskId: string, state: string, f: Obj = {}) {
  const k = ++n;
  const id = `01RRM${String(k).padStart(21, "0")}`; // rises with k
  await ins("runs", {
    id, task_id: taskId, op_id: `rr-op-${k}`, state, runner: "runner-a", agent: "agent-a", model: "sonnet", project: "rrp",
    attempt: 1, epoch: 2, started: 1, queued_at: 1000 + k, refused_by: "[]", run_token_hash: "secret-hash", snapshot: '{"plan_rev":2}', ...f,
  });
  return id;
}

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  web = await makeDevice("web");
  worker = await makeDevice("worker");
  exporter = await makeDevice("service:export");
});
beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "counters", "changes", "outbox_receipts", "task_docs", "tasks"]) {
    await db.prepare(`DELETE FROM ${t}`).run();
  }
  await db.prepare(`DELETE FROM projects WHERE id = 'rrp'`).run();
  await db
    .prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits, auto_accept) VALUES('rrp', 'rrp', 'git@example.com:x/y.git', 'runner-a', '{}', '{}', 0)`)
    .run();
  await setMode("live");
});
afterEach(() => setMode("live"));

describe("GET /runs", () => {
  it("lists newest first, filters by state, for owner, device and web", async () => {
    const t = await seedTask();
    const a = await seedRun(t, "done");
    const b = await seedRun(t, "queued");
    const c = await seedRun(t, "done");
    for (const who of [owner, device, web]) {
      const body = (await (await get("/v1/runs", who)).json()) as Obj;
      expect(body.runs.map((r: Obj) => r.id)).toEqual([c, b, a]);
      expect(body.next_cursor).toBeNull();
      expect(body.runs[0].run_token_hash).toBeUndefined();
      expect(body.runs[0].phase).toBe("run");
    }
    const done = (await (await get("/v1/runs?state=done")).json()) as Obj;
    expect(done.runs.map((r: Obj) => r.id)).toEqual([c, a]);
    expect(((await (await get("/v1/runs?state=review")).json()) as Obj).runs).toEqual([]);
  });

  it("limit 101, 0, junk and a bad state or cursor are 422 (negative)", async () => {
    for (const q of ["limit=101", "limit=0", "limit=abc", "limit=-1", "state=nope", "cursor=!!!"]) {
      const res = await get(`/v1/runs?${q}`);
      expect(res.status, q).toBe(422);
      expect(((await res.json()) as Obj).error).toBe("rejected");
    }
    expect((await get("/v1/runs?limit=100")).status).toBe(200);
  });

  it("keyset paging on id: limit 2 over 5 runs gives 3 pages with no overlap", async () => {
    const t = await seedTask();
    const ids: string[] = [];
    for (let i = 0; i < 5; i++) ids.push(await seedRun(t, "queued"));
    const seen: string[] = [];
    let cursor = "";
    for (let i = 0; i < 5; i++) {
      const body = (await (await get(`/v1/runs?limit=2${cursor}`)).json()) as Obj;
      seen.push(...body.runs.map((r: Obj) => r.id));
      if (!body.next_cursor) break;
      cursor = `&cursor=${encodeURIComponent(body.next_cursor)}`;
    }
    expect(seen).toEqual([...ids].reverse());
  });

  it("the default limit is 50", async () => {
    const t = await seedTask();
    for (let i = 0; i < 52; i++) await seedRun(t, "failed");
    const body = (await (await get("/v1/runs")).json()) as Obj;
    expect(body.runs).toHaveLength(50);
    expect(body.next_cursor).not.toBeNull();
  });

  it("worker and service tokens get 403, no token 401; shadow mode still reads", async () => {
    expect((await get("/v1/runs", worker)).status).toBe(403);
    expect((await get("/v1/runs", exporter)).status).toBe(403);
    expect((await call("GET", "/v1/runs")).status).toBe(401);
    await setMode("shadow");
    expect((await get("/v1/runs")).status).toBe(200);
  });
});

describe("GET /runs/:id", () => {
  it("returns the run, checkpoints by n and events by seq", async () => {
    const t = await seedTask();
    const id = await seedRun(t, "running", { branch: "impl/x", epoch: 3 });
    await seedRun(t, "queued");
    for (const cp of [
      { n: 2, title: "second", state: "pending", commit: null, at: 20 },
      { n: 1, title: "first", state: "completed", commit: "abc123", at: 10 },
    ]) {
      await ins("checkpoints", { run_id: id, epoch: 3, ...cp });
    }
    for (const [kind, text, at] of [["state", "running", 5], ["say", "hello", 6], ["error", "boom", 7]] as const) {
      await ins("run_events", { run_id: id, epoch: 3, kind, text, at });
    }
    const res = await get(`/v1/runs/${id}`, device);
    expect(res.status).toBe(200);
    const body = (await res.json()) as Obj;
    expect(body.run).toMatchObject({ id, task_id: t, state: "running", phase: "run", branch: "impl/x", epoch: 3, snapshot: { plan_rev: 2 }, refused_by: [] });
    expect(body.run.run_token_hash).toBeUndefined();
    expect(body.checkpoints.map((c: Obj) => [c.n, c.state, c.commit])).toEqual([[1, "completed", "abc123"], [2, "pending", null]]);
    expect(body.events.map((e: Obj) => e.kind)).toEqual(["state", "say", "error"]);
    expect(body.events[0].seq).toBeLessThan(body.events[2].seq);
  });

  it("an unknown run is 404; a worker token is 403", async () => {
    expect((await get("/v1/runs/nope")).status).toBe(404);
    expect((await get("/v1/runs/nope", worker)).status).toBe(403);
  });

  it("returns persisted recovery phase in GET /v1/runs and GET /v1/runs/:id", async () => {
    const t = await seedTask();
    const id = await seedRun(t, "queued", { phase: "merge_close" });
    const listBody = (await (await get("/v1/runs")).json()) as Obj;
    expect(listBody.runs[0]).toMatchObject({ id, phase: "merge_close" });
    const oneBody = (await (await get(`/v1/runs/${id}`)).json()) as Obj;
    expect(oneBody.run).toMatchObject({ id, phase: "merge_close" });
  });
});

describe("export carries runs (A-08)", () => {
  it("each entry has runs with state, result, branch and checkpoint counts", async () => {
    const t1 = await seedTask();
    const t2 = await seedTask();
    const r = await seedRun(t1, "done", { result: "done", branch: "impl/a" });
    await ins("checkpoints", { run_id: r, n: 1, title: "a", state: "completed", epoch: 1 });
    await ins("checkpoints", { run_id: r, n: 2, title: "b", state: "failed", epoch: 1 });
    const body = (await (await get("/v1/export", exporter)).json()) as Obj;
    const by = Object.fromEntries(body.tasks.map((e: Obj) => [e.record.id, e]));
    expect(by[t1].runs).toEqual([{ id: r, state: "done", result: "done", branch: "impl/a", cp_done: 1, cp_total: 2 }]);
    expect(by[t2].runs).toEqual([]);
  });
});

describe("shadow mode refuses run writes", () => {
  it("start, cancel and claim give 403 read_only", async () => {
    const t = await seedTask();
    const id = await seedRun(t, "queued");
    await setMode("shadow");
    const cases: [string, string, TestDevice, Obj][] = [
      ["POST", `/v1/tasks/${t}/runs`, owner, { op_id: "01JD7QX3B5M8T0Q7K2M9AAAAAA" }],
      ["POST", `/v1/runs/${id}/cancel`, owner, {}],
      ["POST", "/v1/claim", worker, {}],
    ];
    for (const [m, path, who, body] of cases) {
      const res = await call(m, path, { token: who.token, body });
      expect(res.status, path).toBe(403);
      expect(((await res.json()) as Obj).error).toBe("read_only");
    }
    const row = await db.prepare(`SELECT state FROM runs WHERE id = ?1`).bind(id).first<Obj>();
    expect(row!.state).toBe("queued");
  });
});
