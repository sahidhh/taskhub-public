// run token scope (say, ask), needs-input, answer. Runs are inserted directly; the run token is a throwaway.
// Run ids rise with a counter. fetch (ntfy) is mocked.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { sha256Hex } from "../src/auth";
import { setClock } from "../src/clock";
import { call, DEV, makeDevice, randomToken, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const env = testEnv as unknown as Record<string, string | undefined>;
const NOW = Date.UTC(2031, 5, 1, 10, 0, 0);
let owner: TestDevice;
let device: TestDevice;
let worker: TestDevice;
let fetchMock: ReturnType<typeof vi.spyOn>;
let n = 0;

const post = (path: string, body: unknown, token: string) => call("POST", path, { token, body });
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const all = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).all<T>()).results;
const ntfy = () =>
  fetchMock.mock.calls.map((c: unknown[]) => ({
    url: String(c[0]),
    body: String((c[1] as RequestInit).body),
    title: String(((c[1] as RequestInit).headers as Record<string, string>).Title),
  }));
const row = (id: string) => one(`SELECT * FROM runs WHERE id = ?1`, id);
const events = (id: string) => all(`SELECT epoch, kind, text, at FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);
const err = async (res: Response) => ((await res.json()) as Obj).error;

/** Seeds a task and a running run that holds a fresh run token. */
async function seedRun(f: Obj = {}) {
  const k = ++n;
  const token = randomToken();
  const taskId = `rt-${k}`;
  await db
    .prepare(`INSERT INTO tasks(id, code, name, project, delegate, "column", body, rev) VALUES(?1, ?2, 'A task', 'rtp', 1, 'run', '', 1)`)
    .bind(taskId, 8000 + k)
    .run();
  const r: Obj = {
    id: `01TOK${String(k).padStart(21, "0")}`, // rises with k
    task_id: taskId,
    op_id: `rt-op-${k}`,
    state: "running",
    runner: "runner-a",
    agent: "agent-a",
    model: "sonnet",
    project: "rtp",
    attempt: 1,
    epoch: 3,
    worker: "box",
    run_token_hash: await sha256Hex(token),
    lease_until: NOW + 1000,
    beat_at: NOW - 60_000,
    progress_at: NOW - 120_000,
    started: 1,
    queued_at: NOW,
    run_at: NOW - 5000,
    refused_by: "[]",
    snapshot: JSON.stringify({ plan: { repo_plan: 1 } }),
    ...f,
  };
  const cols = Object.keys(r);
  await db
    .prepare(`INSERT INTO runs(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => r[c]))
    .run();
  return { id: r.id as string, taskId, token };
}

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  worker = await makeDevice("worker");
});
beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "counters", "changes", "outbox_receipts"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db.prepare(`DELETE FROM tasks`).run();
  await db.prepare(`DELETE FROM projects WHERE id = 'rtp'`).run();
  await db
    .prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits, auto_accept) VALUES('rtp', 'rtp', 'git@example.com:x/y.git', 'runner-a', '{}', '{}', 0)`)
    .run();
  setClock(DEV, NOW);
  env.NTFY_URL = "http://ntfy.test";
  fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
});
afterEach(() => {
  setClock(DEV, null);
  vi.restoreAllMocks();
});

describe("say with a run token", () => {
  it("thought and action write an event row and set progress_at", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { kind: "thought", text: "thinking" }, token)).status).toBe(200);
    expect((await post(`/v1/runs/${id}/events`, { kind: "action", text: "editing", epoch: 3 }, token)).status).toBe(200);
    expect(await events(id)).toEqual([
      { epoch: 3, kind: "thought", text: "thinking", at: NOW },
      { epoch: 3, kind: "action", text: "editing", at: NOW },
    ]);
    expect((await row(id)).progress_at).toBe(NOW);
    expect((await row(id)).state).toBe("running");
  });

  it("the CLI verb say is stored as thought", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { kind: "say", text: "hi" }, token)).status).toBe(200);
    expect((await events(id)).map((e) => e.kind)).toEqual(["thought"]);
  });

  it("bad kind, error kind, empty text -> 422; text over 2 KB -> 413; wrong body epoch -> 409; no rows", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { kind: "error", text: "x" }, token)).status).toBe(422);
    expect((await post(`/v1/runs/${id}/events`, { kind: "nope", text: "x" }, token)).status).toBe(422);
    expect((await post(`/v1/runs/${id}/events`, { kind: "thought", text: "  " }, token)).status).toBe(422);
    expect((await post(`/v1/runs/${id}/events`, { kind: "thought", text: "x".repeat(2049) }, token)).status).toBe(413);
    const old = await post(`/v1/runs/${id}/events`, { kind: "thought", text: "x", epoch: 2 }, token);
    expect(old.status).toBe(409);
    expect(await err(old)).toBe("stale_epoch");
    expect(await events(id)).toEqual([]);
    expect((await row(id)).progress_at).toBe(NOW - 120_000);
  });
});

describe("ask", () => {
  it("question parks the run: needs-input, lease NULL, token revoked, working -> pending, one tasks ntfy", async () => {
    const { id, token } = await seedRun();
    for (const [i, state] of [[1, "completed"], [2, "working"], [3, "pending"]] as const) {
      await db.prepare(`INSERT INTO checkpoints(run_id, n, title, state, "commit", epoch, at) VALUES(?1, ?2, 't', ?3, NULL, 3, NULL)`).bind(id, i, state).run();
    }
    const res = await post(`/v1/runs/${id}/events`, { kind: "question", text: "Which database?" }, token);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "needs-input" });
    expect(await row(id)).toMatchObject({ state: "needs-input", lease_until: null, run_token_hash: null, answer: null, progress_at: NOW });
    expect((await all(`SELECT n, state FROM checkpoints WHERE run_id = ?1 ORDER BY n`, id)).map((c) => c.state)).toEqual(["completed", "pending", "pending"]);
    expect(await events(id)).toEqual([
      { epoch: 3, kind: "question", text: "Which database?", at: NOW },
      { epoch: 3, kind: "state", text: "needs-input", at: NOW },
      { epoch: 3, kind: "notified", text: "ask:1", at: NOW },
    ]);
    // The old token is dead: the next call is 401.
    expect((await post(`/v1/runs/${id}/events`, { kind: "thought", text: "x" }, token)).status).toBe(401);
    expect(ntfy()).toHaveLength(1);
    expect(ntfy()[0].url).toContain("/tasks");
    expect(ntfy()[0].title).toMatch(/^#\d+ needs input$/);
    expect(ntfy()[0].body).toBe("Which database?");
  });

  it("ask is an alias of question", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { kind: "ask", text: "q?" }, token)).status).toBe(200);
    expect((await row(id)).state).toBe("needs-input");
  });

  it("a second ask with the same token is refused (401), no second event, no second ntfy", async () => {
    const { id, token } = await seedRun();
    await post(`/v1/runs/${id}/events`, { kind: "question", text: "one" }, token);
    expect((await post(`/v1/runs/${id}/events`, { kind: "question", text: "two" }, token)).status).toBe(401);
    expect((await events(id)).filter((e) => e.kind === "question")).toHaveLength(1);
    expect(ntfy()).toHaveLength(1);
  });

  it("the worker device token still cannot ask (422), and the run token cannot post worker-only gate (422)", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { epoch: 3, kind: "ask", text: "q" }, worker.token)).status).toBe(422);
    expect((await post(`/v1/runs/${id}/events`, { kind: "gate", text: "Gate G4 before S2: x" }, token)).status).toBe(422);
    expect((await row(id)).state).toBe("running");
  });
});

describe("answer", () => {
  it("needs-input -> queued with the answer, an answer event, and the next claim returns it", async () => {
    const { id, token } = await seedRun();
    await post(`/v1/runs/${id}/events`, { kind: "question", text: "Which?" }, token);
    for (const who of [device, owner]) {
      // The first answer wins; the second sees a queued run.
      const res = await post(`/v1/runs/${id}/answer`, { text: "Postgres" }, who.token);
      expect(res.status).toBe(who === device ? 200 : 409);
      if (who === device) expect(await res.json()).toEqual({ state: "queued" });
      else expect(await err(res)).toBe("conflict");
    }
    expect(await row(id)).toMatchObject({ state: "queued", answer: "Postgres", lease_until: null, run_token_hash: null });
    expect((await events(id)).map((e) => [e.kind, e.text])).toEqual([
      ["question", "Which?"],
      ["state", "needs-input"],
      ["notified", "ask:1"],
      ["answer", "Postgres"],
    ]);
    const claim = await post("/v1/claim", { worker: "box", projects: ["rtp"], runners: ["runner-a"], agent_pairs: ["runner-a:agent-a"], model_pairs: ["runner-a:sonnet"] }, worker.token);
    expect(claim.status).toBe(200);
    const body = (await claim.json()) as { run: Obj; epoch: number };
    expect(body.run).toMatchObject({ id, state: "running", answer: "Postgres" });
    expect(body.epoch).toBe(4);
  });

  it("validation: text required (422), 2 KB max (413), unknown run 404, running run 409, web/owner/device allowed, worker 403", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/answer`, { text: "x" }, owner.token)).status).toBe(409); // running
    await post(`/v1/runs/${id}/events`, { kind: "question", text: "q" }, token);
    expect((await post(`/v1/runs/${id}/answer`, {}, owner.token)).status).toBe(422);
    expect((await post(`/v1/runs/${id}/answer`, { text: "x".repeat(2049) }, owner.token)).status).toBe(413);
    expect((await post(`/v1/runs/nope/answer`, { text: "x" }, owner.token)).status).toBe(404);
    expect((await post(`/v1/runs/${id}/answer`, { text: "x" }, worker.token)).status).toBe(403);
    expect((await row(id)).state).toBe("needs-input");
    expect((await post(`/v1/runs/${id}/answer`, { text: "ok" }, (await makeDevice("web")).token)).status).toBe(200);
  });

  it("a run token cannot answer (403)", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/answer`, { text: "x" }, token)).status).toBe(403);
  });

  it("the answer of an earlier round is cleared by the next ask", async () => {
    const { id } = await seedRun({ state: "queued", answer: "old", run_token_hash: null });
    await db.prepare(`UPDATE runs SET state = 'running', run_token_hash = ?2 WHERE id = ?1`).bind(id, await sha256Hex("tok-clear")).run();
    expect((await post(`/v1/runs/${id}/events`, { kind: "question", text: "again" }, "tok-clear")).status).toBe(200);
    expect((await row(id)).answer).toBeNull();
  });
});

describe("negative", () => {
  it("run token on another run -> 403, and no write on either run", async () => {
    const a = await seedRun();
    const b = await seedRun();
    const res = await post(`/v1/runs/${b.id}/events`, { kind: "thought", text: "x" }, a.token);
    expect(res.status).toBe(403);
    expect(await err(res)).toBe("forbidden");
    expect((await post(`/v1/runs/${b.id}/events`, { kind: "question", text: "x" }, a.token)).status).toBe(403);
    expect(await events(a.id)).toEqual([]);
    expect(await events(b.id)).toEqual([]);
    expect((await row(b.id)).state).toBe("running");
  });

  it("run token on GET /tasks, other run routes and the runs list -> 403", async () => {
    const { id, token } = await seedRun();
    expect((await call("GET", "/v1/tasks", { token })).status).toBe(403);
    expect((await call("GET", `/v1/runs/${id}`, { token })).status).toBe(403);
    expect((await call("GET", "/v1/projects", { token })).status).toBe(403);
    expect((await post(`/v1/runs/${id}/finish`, { epoch: 3, result: "review" }, token)).status).toBe(403);
    expect((await post(`/v1/runs/${id}/checkpoint`, { epoch: 3, n: 1, state: "working" }, token)).status).toBe(403);
    expect((await post("/v1/claim", { worker: "box" }, token)).status).toBe(403);
    expect((await post(`/v1/tasks/rt-x/notes`, { text: "x" }, token)).status).toBe(403);
  });

  it("after finish the token gets 401", async () => {
    const { id, token } = await seedRun();
    expect((await post(`/v1/runs/${id}/finish`, { epoch: 3, result: "review" }, worker.token)).status).toBe(200);
    expect((await post(`/v1/runs/${id}/events`, { kind: "thought", text: "late" }, token)).status).toBe(401);
    expect(await events(id)).not.toContainEqual(expect.objectContaining({ kind: "thought" }));
  });

  it("401 after release, after a requeue, and for an unknown token", async () => {
    const a = await seedRun();
    expect((await post(`/v1/runs/${a.id}/release`, { epoch: 3, reason: "x" }, worker.token)).status).toBe(200);
    expect((await post(`/v1/runs/${a.id}/events`, { kind: "thought", text: "x" }, a.token)).status).toBe(401);
    const b = await seedRun();
    await db.prepare(`UPDATE runs SET state = 'queued' WHERE id = ?1`).bind(b.id).run(); // state check alone revokes
    expect((await post(`/v1/runs/${b.id}/events`, { kind: "thought", text: "x" }, b.token)).status).toBe(401);
    expect((await post(`/v1/runs/${b.id}/events`, { kind: "thought", text: "x" }, randomToken())).status).toBe(401);
  });

  it("a device token cannot post events or questions (403); a device-table token with scope run and no run is 403", async () => {
    const { id } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { kind: "question", text: "q" }, device.token)).status).toBe(403);
    expect((await post(`/v1/runs/${id}/events`, { kind: "question", text: "q" }, owner.token)).status).toBe(403);
    const unbound = await makeDevice("run");
    expect((await post(`/v1/runs/${id}/events`, { kind: "question", text: "q" }, unbound.token)).status).toBe(403);
    expect((await row(id)).state).toBe("running");
    expect(await events(id)).toEqual([]);
  });

  it("a worker token still posts say and error", async () => {
    const { id } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { epoch: 3, kind: "say", text: "w" }, worker.token)).status).toBe(200);
  });

  it("a stale epoch row (new claim) rejects the old token: the token hash is replaced", async () => {
    const { id, token } = await seedRun();
    await db.prepare(`UPDATE runs SET epoch = 4, run_token_hash = ?2 WHERE id = ?1`).bind(id, await sha256Hex("new-token")).run();
    expect((await post(`/v1/runs/${id}/events`, { kind: "thought", text: "x" }, token)).status).toBe(401);
    expect((await post(`/v1/runs/${id}/events`, { kind: "thought", text: "x" }, "new-token")).status).toBe(200);
    expect((await events(id))[0].epoch).toBe(4);
  });
});

describe("shadow mode", () => {
  it("refuses the answer route while meta.mode = shadow", async () => {
    const { id, token } = await seedRun();
    await post(`/v1/runs/${id}/events`, { kind: "question", text: "q" }, token);
    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();
    try {
      const res = await post(`/v1/runs/${id}/answer`, { text: "x" }, owner.token);
      expect(res.status).toBe(403);
      expect(await err(res)).toBe("read_only");
      expect((await row(id)).state).toBe("needs-input");
    } finally {
      await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
    }
  });
});

describe("recovery ask and gate guards", () => {
  it("question/ask and gate return 409 conflict when phase <> 'run'", async () => {
    const a = await seedRun({ phase: "merge_continue" });
    const qRes = await post(`/v1/runs/${a.id}/events`, { kind: "ask", text: "Which?" }, a.token);
    expect(qRes.status).toBe(409);
    expect(await err(qRes)).toBe("conflict");
    expect((await row(a.id)).state).toBe("running");

    const b = await seedRun({ phase: "split" });
    const gRes = await post(`/v1/runs/${b.id}/events`, { epoch: 3, kind: "gate", text: "Gate G4" }, worker.token);
    expect(gRes.status).toBe(409);
    expect(await err(gRes)).toBe("conflict");
    expect((await row(b.id)).state).toBe("running");
    expect(ntfy()).toHaveLength(0);
  });
});
