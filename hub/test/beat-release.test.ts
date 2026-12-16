// beat, release, retry and the 409 fences. Runs are inserted directly; the clock is fixed; fetch (ntfy) is mocked.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { setClock } from "../src/clock";
import { ulid } from "../src/ulid";
import { call, DEV, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const env = testEnv as unknown as Record<string, string | undefined>;
const NOW = Date.UTC(2031, 2, 1, 10, 0, 0);
let worker: TestDevice;
let owner: TestDevice;
let device: TestDevice;
let fetchMock: ReturnType<typeof vi.spyOn>;
let n = 0;

const CFG = { "runner-a": { mode: "step", timeout_min: 30, stale_min: 10 } };
const claimBody = (w: string) => ({ worker: w, projects: ["cp"], runners: ["runner-a"], agent_pairs: ["runner-a:agent-a"], model_pairs: ["runner-a:sonnet"], runner_cfg: CFG });
const claim = (w: string) => call("POST", "/v1/claim", { token: worker.token, body: claimBody(w) });
const post = (path: string, body: unknown, who = worker) => call("POST", path, { token: who.token, body });
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const all = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).all<T>()).results;
const ntfy = () => fetchMock.mock.calls.map((c: unknown[]) => ({ url: String(c[0]), body: String((c[1] as RequestInit).body) }));

async function seedRun(f: Obj = {}) {
  const k = ++n;
  const taskId = `bt-${k}`;
  await db
    .prepare(`INSERT INTO tasks(id, code, name, project, delegate, "column", body, rev) VALUES(?1, ?2, 'A task', 'cp', 1, 'run', '', 1)`)
    .bind(taskId, 6000 + k)
    .run();
  const r: Obj = {
    id: ulid(),
    task_id: taskId,
    op_id: ulid(),
    state: "running",
    runner: "runner-a",
    agent: "agent-a",
    model: "sonnet",
    project: "cp",
    attempt: 2,
    lost: 1,
    epoch: 4,
    worker: "box",
    run_token_hash: "h".repeat(64),
    lease_until: NOW + 1000,
    beat_at: NOW - 60_000,
    started: 1,
    queued_at: NOW,
    day_cap: 50,
    refused_by: "[]",
    ...f,
  };
  const cols = Object.keys(r);
  await db
    .prepare(`INSERT INTO runs(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => r[c]))
    .run();
  return r.id as string;
}
const row = (id: string) => one(`SELECT * FROM runs WHERE id = ?1`, id);

beforeAll(async () => {
  worker = await makeDevice("worker");
  owner = await makeDevice("owner");
  device = await makeDevice("device");
});
beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "counters", "changes"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db.prepare(`DELETE FROM tasks`).run();
  await db.prepare(`DELETE FROM projects WHERE id = 'cp'`).run();
  await db
    .prepare(
      `INSERT INTO projects(id, label, repo, default_runner, checks, limits) VALUES('cp', 'cp', 'git@example.com:x/y.git', 'runner-a', '{}', '{"runs_per_day":50}')`,
    )
    .run();
  setClock(DEV, NOW);
  env.NTFY_URL = "http://ntfy.test";
  fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
});
afterEach(() => {
  setClock(DEV, null);
  vi.restoreAllMocks();
});

describe("beat", () => {
  it("current epoch extends lease_until to now + 300000 and replies running", async () => {
    const id = await seedRun();
    const res = await post(`/v1/runs/${id}/beat`, { epoch: 4 });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "running" });
    expect(await row(id)).toMatchObject({ lease_until: NOW + 300_000, beat_at: NOW, state: "running" });
  });

  it("cancelled run: replies cancelled and does not extend the lease", async () => {
    const id = await seedRun({ state: "cancelled", lease_until: null });
    const res = await post(`/v1/runs/${id}/beat`, { epoch: 4 });
    expect(await res.json()).toEqual({ state: "cancelled" });
    expect((await row(id)).lease_until).toBeNull();
  });

  it("worker field, when sent, must match the run worker", async () => {
    const id = await seedRun();
    expect((await post(`/v1/runs/${id}/beat`, { epoch: 4, worker: "box" })).status).toBe(200);
    const bad = await post(`/v1/runs/${id}/beat`, { epoch: 4, worker: "other" });
    expect(bad.status).toBe(409);
    expect(((await bad.json()) as Obj).error).toBe("stale_epoch");
  });

  it("bad body 422, unknown run 404, wrong scope 403", async () => {
    const id = await seedRun();
    expect((await post(`/v1/runs/${id}/beat`, { epoch: "x" })).status).toBe(422);
    expect((await post(`/v1/runs/${ulid()}/beat`, { epoch: 1 })).status).toBe(404);
    expect((await post(`/v1/runs/${id}/beat`, { epoch: 4 }, owner)).status).toBe(403);
  });
});

describe("stale epoch", () => {
  it("old epoch -> 409 stale_epoch and the lease does not move", async () => {
    const id = await seedRun();
    const res = await post(`/v1/runs/${id}/beat`, { epoch: 3 });
    expect(res.status).toBe(409);
    expect(await res.json()).toMatchObject({ error: "stale_epoch" });
    expect(await row(id)).toMatchObject({ lease_until: NOW + 1000, beat_at: NOW - 60_000 });
  });
});

describe("release", () => {
  it("queued, refused_by has the worker, epoch/attempt/lost kept, one event, one ntfy, token revoked", async () => {
    const id = await seedRun();
    const res = await post(`/v1/runs/${id}/release`, { epoch: 4, reason: "no gpu" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "queued" });
    const r = await row(id);
    expect(r).toMatchObject({ state: "queued", lease_until: null, run_token_hash: null, epoch: 4, attempt: 2, lost: 1, worker: "box" });
    expect(JSON.parse(r.refused_by as string)).toEqual(["box"]);
    expect(await all(`SELECT epoch, kind, text FROM run_events WHERE run_id = ?1 AND kind = 'state'`, id)).toEqual([
      { epoch: 4, kind: "state", text: "released: no gpu" },
    ]);
    const sent = ntfy();
    expect(sent).toHaveLength(1);
    expect(sent[0].url).toContain("/taskhub-ops");
    expect(sent[0].body).toMatch(/^#6\d+ refused by worker box: no gpu$/);
    expect(await all(`SELECT text FROM run_events WHERE run_id = ?1 AND kind = 'notified'`, id)).toEqual([{ text: `release:${id}:box:4` }]);
  });

  it("second release -> 409 not_running, no second event or ntfy", async () => {
    const id = await seedRun();
    await post(`/v1/runs/${id}/release`, { epoch: 4, reason: "r" });
    const again = await post(`/v1/runs/${id}/release`, { epoch: 4, reason: "r" });
    expect(again.status).toBe(409);
    expect(await again.json()).toMatchObject({ error: "not_running" });
    expect(ntfy()).toHaveLength(1);
    expect(await all(`SELECT 1 FROM run_events WHERE run_id = ?1 AND kind = 'state'`, id)).toHaveLength(1);
  });

  it("old epoch -> 409 stale_epoch and nothing changes; non-running with current epoch -> not_running", async () => {
    const id = await seedRun();
    const stale = await post(`/v1/runs/${id}/release`, { epoch: 3, reason: "r" });
    expect(((await stale.json()) as Obj).error).toBe("stale_epoch");
    expect((await row(id)).state).toBe("running");
    expect(await all(`SELECT 1 FROM run_events WHERE run_id = ?1`, id)).toHaveLength(0);
    const c = await seedRun({ state: "cancelled" });
    const res = await post(`/v1/runs/${c}/release`, { epoch: 4, reason: "r" });
    expect(((await res.json()) as Obj).error).toBe("not_running");
  });

  it("reason is required", async () => {
    const id = await seedRun();
    expect((await post(`/v1/runs/${id}/release`, { epoch: 4 })).status).toBe(422);
    expect((await post(`/v1/runs/${id}/release`, { epoch: 4, reason: "  " })).status).toBe(422);
    expect((await row(id)).state).toBe("running");
  });

  it("refused_by never holds the same worker twice; each refusing worker alerts once", async () => {
    const id = await seedRun({ refused_by: '["box"]' });
    await post(`/v1/runs/${id}/release`, { epoch: 4, reason: "again" });
    expect(JSON.parse((await row(id)).refused_by as string)).toEqual(["box"]);
    expect(ntfy()).toHaveLength(1);
    await db.prepare(`UPDATE runs SET state = 'running', worker = 'box2', epoch = 5 WHERE id = ?1`).bind(id).run();
    await post(`/v1/runs/${id}/release`, { epoch: 5, reason: "nope" });
    expect(JSON.parse((await row(id)).refused_by as string)).toEqual(["box", "box2"]);
    expect(ntfy()).toHaveLength(2);
  });

  it("2 concurrent releases: exactly one wins", async () => {
    const id = await seedRun();
    const rs = await Promise.all([
      post(`/v1/runs/${id}/release`, { epoch: 4, reason: "a" }),
      post(`/v1/runs/${id}/release`, { epoch: 4, reason: "b" }),
    ]);
    expect(rs.map((r) => r.status).sort()).toEqual([200, 409]);
    expect(await all(`SELECT 1 FROM run_events WHERE run_id = ?1 AND kind = 'state'`, id)).toHaveLength(1);
    expect(ntfy()).toHaveLength(1);
  });
});

describe("claim after release, retry", () => {
  it("same worker cannot claim; another can; after retry the first can again", async () => {
    const id = await seedRun({ state: "queued", worker: null, epoch: 0, attempt: 0, lost: 0, started: 0, run_token_hash: null, lease_until: null });
    const first = (await (await claim("box")).json()) as Obj;
    expect((first.run as Obj).id).toBe(id);
    expect(first.epoch).toBe(1);
    expect((await post(`/v1/runs/${id}/release`, { epoch: 1, reason: "busy" })).status).toBe(200);

    expect(await (await claim("box")).json()).toEqual({ run: null, reason: "none" });
    const other = (await (await claim("box2")).json()) as Obj;
    expect((other.run as Obj).id).toBe(id);
    expect(other.epoch).toBe(2);
    await post(`/v1/runs/${id}/release`, { epoch: 2, reason: "busy too" });
    expect(JSON.parse((await row(id)).refused_by as string)).toEqual(["box", "box2"]);

    const rt = await post(`/v1/runs/${id}/retry`, {}, device);
    expect(rt.status).toBe(200);
    expect(await rt.json()).toEqual({ state: "queued", refused_by: [] });
    const again = (await (await claim("box")).json()) as Obj;
    expect((again.run as Obj).id).toBe(id);
    expect(again.epoch).toBe(3);
  });

  it("retry: owner and device ok, worker 403, running run -> 409 conflict, unknown 404", async () => {
    const q = await seedRun({ state: "queued", refused_by: '["box"]' });
    expect((await post(`/v1/runs/${q}/retry`, {}, worker)).status).toBe(403);
    expect((await row(q)).refused_by).toBe('["box"]');
    expect((await post(`/v1/runs/${q}/retry`, {}, owner)).status).toBe(200);
    expect((await row(q)).refused_by).toBe("[]");
    const run = await seedRun({ refused_by: '["x"]' });
    const res = await post(`/v1/runs/${run}/retry`, {}, owner);
    expect(res.status).toBe(409);
    expect(await res.json()).toMatchObject({ error: "conflict", current: { state: "running" } });
    expect((await row(run)).refused_by).toBe('["x"]');
    expect((await post(`/v1/runs/${ulid()}/retry`, {}, owner)).status).toBe(404);
  });
});

describe("shadow mode", () => {
  it("beat, release and retry are write routes: shadow refuses them with read_only", async () => {
    const id = await seedRun();
    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE key = 'mode'`).run();
    try {
      expect((await post(`/v1/runs/${id}/beat`, { epoch: 4 })).status).toBe(403);
      expect((await post(`/v1/runs/${id}/release`, { epoch: 4, reason: "r" })).status).toBe(403);
      expect((await post(`/v1/runs/${id}/retry`, {}, owner)).status).toBe(403);
    } finally {
      await db.prepare(`UPDATE meta SET value = 'live' WHERE key = 'mode'`).run();
    }
  });
});
