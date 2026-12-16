// plan, checkpoint, events, finish, base, worker notes. Runs are inserted directly (no claim), the clock is fixed,
// fetch (ntfy) is mocked. Run ids rise with a counter so no test depends on ULID random tails.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { setClock } from "../src/clock";
import { call, DEV, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const env = testEnv as unknown as Record<string, string | undefined>;
const NOW = Date.UTC(2031, 3, 1, 10, 0, 0);
const SHA_A = "a".repeat(40);
const SHA_B = "b".repeat(40);
const SHA_C = "c".repeat(40);
let worker: TestDevice;
let owner: TestDevice;
let fetchMock: ReturnType<typeof vi.spyOn>;
let n = 0;

const post = (path: string, body: unknown, who = worker) => call("POST", path, { token: who.token, body });
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const all = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).all<T>()).results;
const ntfy = () =>
  fetchMock.mock.calls.map((c: unknown[]) => ({
    url: String(c[0]),
    body: String((c[1] as RequestInit).body),
    title: String(((c[1] as RequestInit).headers as Record<string, string>).Title),
  }));
const err = async (res: Response) => ((await res.json()) as Obj).error;

async function seedRun(f: Obj = {}, task: Obj = {}) {
  const k = ++n;
  const taskId = `cf-${k}`;
  const t: Obj = { id: taskId, code: 7000 + k, name: "A task", project: "cp", delegate: 1, column: "run", body: "", rev: 1, ...task };
  await db
    .prepare(`INSERT INTO tasks(id, code, name, project, delegate, "column", body, rev, status) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)`)
    .bind(t.id, t.code, t.name, t.project, t.delegate, t.column, t.body, t.rev, t.status ?? null)
    .run();
  const r: Obj = {
    id: `01RUN${String(k).padStart(21, "0")}`, // rises with k
    task_id: taskId,
    op_id: `op-${k}`,
    state: "running",
    runner: "runner-a",
    agent: "agent-a",
    model: "sonnet",
    project: "cp",
    attempt: 1,
    epoch: 4,
    worker: "box",
    run_token_hash: "h".repeat(64),
    lease_until: NOW + 1000,
    beat_at: NOW - 60_000,
    progress_at: NOW - 120_000,
    started: 1,
    queued_at: NOW,
    refused_by: "[]",
    branch: "impl/7000-a-task",
    ...f,
  };
  const cols = Object.keys(r);
  await db
    .prepare(`INSERT INTO runs(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => r[c]))
    .run();
  return { id: r.id as string, taskId };
}
async function seedCp(runId: string, rows: [number, string, string, string | null][]) {
  for (const [i, title, state, commit] of rows) {
    await db.prepare(`INSERT INTO checkpoints(run_id, n, title, state, "commit", epoch, at) VALUES(?1, ?2, ?3, ?4, ?5, 4, NULL)`).bind(runId, i, title, state, commit).run();
  }
}
const row = (id: string) => one(`SELECT * FROM runs WHERE id = ?1`, id);
const task = (id: string) => one(`SELECT * FROM tasks WHERE id = ?1`, id);
const cp = (id: string, i: number) => one(`SELECT * FROM checkpoints WHERE run_id = ?1 AND n = ?2`, id, i);

beforeAll(async () => {
  worker = await makeDevice("worker");
  owner = await makeDevice("owner");
});
beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "counters", "changes", "outbox_receipts"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db.prepare(`DELETE FROM tasks`).run();
  await db.prepare(`DELETE FROM projects WHERE id IN ('cp', 'auto')`).run();
  for (const [id, auto] of [["cp", 0], ["auto", 1]] as const) {
    await db
      .prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits, auto_accept) VALUES(?1, ?1, 'git@example.com:x/y.git', 'runner-a', '{}', '{}', ?2)`)
      .bind(id, auto)
      .run();
  }
  setClock(DEV, NOW);
  env.NTFY_URL = "http://ntfy.test";
  fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
});
afterEach(() => {
  setClock(DEV, null);
  vi.restoreAllMocks();
});

describe("checkpoint", () => {
  it("completed with a commit updates the row and progress_at", async () => {
    const { id } = await seedRun();
    await seedCp(id, [[1, "one", "pending", null], [2, "two", "pending", null]]);
    const res = await post(`/v1/runs/${id}/checkpoint`, { epoch: 4, n: 1, state: "completed", commit: SHA_A });
    expect(res.status).toBe(200);
    expect(await cp(id, 1)).toMatchObject({ state: "completed", commit: SHA_A, epoch: 4, at: NOW });
    expect(await cp(id, 2)).toMatchObject({ state: "pending", commit: null });
    expect((await row(id)).progress_at).toBe(NOW);
  });

  it("n outside the plan -> 422 and progress_at stays", async () => {
    const { id } = await seedRun();
    await seedCp(id, [[1, "one", "pending", null]]);
    const res = await post(`/v1/runs/${id}/checkpoint`, { epoch: 4, n: 5, state: "working", commit: null });
    expect(res.status).toBe(422);
    expect((await row(id)).progress_at).toBe(NOW - 120_000);
  });

  it("bad body -> 422", async () => {
    const { id } = await seedRun();
    await seedCp(id, [[1, "one", "pending", null]]);
    for (const body of [
      { epoch: 4, n: 0, state: "working" },
      { epoch: 4, n: 13, state: "working" },
      { epoch: 4, n: 1, state: "bogus" },
      { epoch: 4, n: 1, state: "completed", commit: "xyz" },
      { n: 1, state: "working" },
    ]) {
      expect((await post(`/v1/runs/${id}/checkpoint`, body)).status).toBe(422);
    }
    expect(await cp(id, 1)).toMatchObject({ state: "pending" });
  });
});

describe("round", () => {
  it("completed n with a new commit and the current epoch updates commit and at, state stays completed", async () => {
    const { id } = await seedRun();
    await seedCp(id, [[1, "one", "completed", SHA_A]]);
    await db.prepare(`UPDATE checkpoints SET at = 5 WHERE run_id = ?1`).bind(id).run();
    const res = await post(`/v1/runs/${id}/checkpoint`, { epoch: 4, n: 1, state: "completed", commit: SHA_B });
    expect(res.status).toBe(200);
    expect(await cp(id, 1)).toMatchObject({ state: "completed", commit: SHA_B, at: NOW });
  });

  it("a non-completed call does not reopen a completed step", async () => {
    const { id } = await seedRun();
    await seedCp(id, [[1, "one", "completed", SHA_A]]);
    const res = await post(`/v1/runs/${id}/checkpoint`, { epoch: 4, n: 1, state: "working", commit: SHA_B });
    expect(res.status).toBe(200);
    expect(await cp(id, 1)).toMatchObject({ state: "completed", commit: SHA_A });
  });

  it("an old epoch cannot change the commit", async () => {
    const { id } = await seedRun();
    await seedCp(id, [[1, "one", "completed", SHA_A]]);
    const res = await post(`/v1/runs/${id}/checkpoint`, { epoch: 3, n: 1, state: "completed", commit: SHA_B });
    expect(res.status).toBe(409);
    expect((await cp(id, 1)).commit).toBe(SHA_A);
  });
});

describe("fences", () => {
  it("old epoch -> 409 stale_epoch on every worker write", async () => {
    const { id } = await seedRun();
    await seedCp(id, [[1, "one", "pending", null]]);
    const calls: [string, Obj][] = [
      ["checkpoint", { epoch: 3, n: 1, state: "working" }],
      ["events", { epoch: 3, kind: "say", text: "hi" }],
      ["finish", { epoch: 3, result: "review" }],
      ["base", { epoch: 3, sha: SHA_A }],
      ["plan", { epoch: 3, checkpoints: [{ n: 1, title: "x" }] }],
    ];
    for (const [path, body] of calls) {
      const res = await post(`/v1/runs/${id}/${path}`, body);
      expect(res.status, path).toBe(409);
      expect(await err(res), path).toBe("stale_epoch");
    }
    expect(await row(id)).toMatchObject({ state: "running", progress_at: NOW - 120_000, base_sha: null });
    expect(await all(`SELECT 1 FROM run_events WHERE run_id = ?1`, id)).toHaveLength(0);
  });

  it("released (queued) run -> 409 not_running on every worker write", async () => {
    const { id } = await seedRun({ state: "queued", lease_until: null, run_token_hash: null });
    await seedCp(id, [[1, "one", "pending", null]]);
    const calls: [string, Obj][] = [
      ["checkpoint", { epoch: 4, n: 1, state: "working" }],
      ["events", { epoch: 4, kind: "say", text: "hi" }],
      ["finish", { epoch: 4, result: "review" }],
      ["base", { epoch: 4, sha: SHA_A }],
    ];
    for (const [path, body] of calls) {
      const res = await post(`/v1/runs/${id}/${path}`, body);
      expect(res.status, path).toBe(409);
      expect(await err(res), path).toBe("not_running");
    }
    expect(await cp(id, 1)).toMatchObject({ state: "pending" });
  });

  it("unknown run 404; owner token 403", async () => {
    const { id } = await seedRun();
    expect((await post(`/v1/runs/01NOSUCHRUN/checkpoint`, { epoch: 1, n: 1, state: "working" })).status).toBe(404);
    expect((await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" }, owner)).status).toBe(403);
  });

  it("worker field mismatch -> 409 stale_epoch", async () => {
    const { id } = await seedRun();
    const res = await post(`/v1/runs/${id}/finish`, { epoch: 4, worker: "other", result: "review" });
    expect(await err(res)).toBe("stale_epoch");
    expect((await row(id)).state).toBe("running");
  });
});

describe("plan", () => {
  const repoRun = () => seedRun({ snapshot: JSON.stringify({ plan: { repo_plan: true } }) });

  it("a repo-plan run takes the list once; the second post is 409", async () => {
    const { id } = await repoRun();
    const body = { epoch: 4, checkpoints: [{ n: 1, title: "first" }, { n: 2, title: "second" }] };
    const res = await post(`/v1/runs/${id}/plan`, body);
    expect(res.status).toBe(200);
    expect(await all(`SELECT n, title, state, "commit" FROM checkpoints WHERE run_id = ?1 ORDER BY n`, id)).toEqual([
      { n: 1, title: "first", state: "pending", commit: null },
      { n: 2, title: "second", state: "pending", commit: null },
    ]);
    expect((await row(id)).progress_at).toBe(NOW);
    const again = await post(`/v1/runs/${id}/plan`, { epoch: 4, checkpoints: [{ n: 1, title: "other" }] });
    expect(again.status).toBe(409);
    expect(await err(again)).toBe("conflict");
    expect(await all(`SELECT 1 FROM checkpoints WHERE run_id = ?1`, id)).toHaveLength(2);
  });

  it("more than 12, bad n, duplicate n, empty title -> 422", async () => {
    const { id } = await repoRun();
    const many = Array.from({ length: 13 }, (_, i) => ({ n: i + 1, title: "t" }));
    for (const checkpoints of [many, [], [{ n: 13, title: "t" }], [{ n: 1, title: "a" }, { n: 1, title: "b" }], [{ n: 1, title: " " }]]) {
      expect((await post(`/v1/runs/${id}/plan`, { epoch: 4, checkpoints })).status).toBe(422);
    }
    expect(await all(`SELECT 1 FROM checkpoints WHERE run_id = ?1`, id)).toHaveLength(0);
  });

  it("12 steps pass; a run without a repo plan -> 409", async () => {
    const { id } = await repoRun();
    const twelve = Array.from({ length: 12 }, (_, i) => ({ n: i + 1, title: `t${i + 1}` }));
    expect((await post(`/v1/runs/${id}/plan`, { epoch: 4, checkpoints: twelve })).status).toBe(200);
    const plain = await seedRun();
    const res = await post(`/v1/runs/${plain.id}/plan`, { epoch: 4, checkpoints: [{ n: 1, title: "x" }] });
    expect(res.status).toBe(409);
    expect(await all(`SELECT 1 FROM checkpoints WHERE run_id = ?1`, plain.id)).toHaveLength(0);
  });
});

describe("events", () => {
  it("say writes a run_events row and sets progress_at", async () => {
    const { id } = await seedRun();
    const res = await post(`/v1/runs/${id}/events`, { epoch: 4, kind: "say", text: "step done" });
    expect(res.status).toBe(200);
    expect(await all(`SELECT epoch, kind, text, at FROM run_events WHERE run_id = ?1`, id)).toEqual([{ epoch: 4, kind: "say", text: "step done", at: NOW }]);
    expect((await row(id)).progress_at).toBe(NOW);
  });

  it("text over 2 KB -> 413, bad kind and empty text -> 422, no row", async () => {
    const { id } = await seedRun();
    expect((await post(`/v1/runs/${id}/events`, { epoch: 4, kind: "say", text: "x".repeat(2049) })).status).toBe(413);
    expect((await post(`/v1/runs/${id}/events`, { epoch: 4, kind: "say", text: "x".repeat(2048) })).status).toBe(200);
    expect((await post(`/v1/runs/${id}/events`, { epoch: 4, kind: "ask", text: "q" })).status).toBe(422);
    expect((await post(`/v1/runs/${id}/events`, { epoch: 4, kind: "say", text: "" })).status).toBe(422);
    expect(await all(`SELECT 1 FROM run_events WHERE run_id = ?1`, id)).toHaveLength(1);
  });

  it("worker kind gate parks the run in needs-input and records a gate event", async () => {
    const { id } = await seedRun();
    const res = await post(`/v1/runs/${id}/events`, { epoch: 4, worker: "box", kind: "gate", text: "Gate G4 before S2: t" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "needs-input" });
    expect((await row(id)).state).toBe("needs-input");
    expect((await all<{ kind: string; text: string }>(`SELECT kind, text FROM run_events WHERE run_id = ?1 ORDER BY seq`, id)).slice(0, 2)).toEqual([
      { kind: "gate", text: "Gate G4 before S2: t" },
      { kind: "state", text: "needs-input" },
    ]);
  });
});

describe("finish review", () => {
  it("run review, task Review, fields stored, token revoked, one tasks ntfy, retry sends no second", async () => {
    const { id, taskId } = await seedRun();
    const body = { epoch: 4, result: "review", branch: "impl/7000-a-task", pr_url: "https://git.example.com/x/y/pull/9", log_tail: "all green", fix_rounds: 1 };
    const res = await post(`/v1/runs/${id}/finish`, body);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "review" });
    expect(await row(id)).toMatchObject({
      state: "review",
      result: "review",
      run_token_hash: null,
      lease_until: null,
      progress_at: NOW,
      pr_url: "https://git.example.com/x/y/pull/9",
      log_tail: "all green",
      fix_rounds: 1,
      ended_at: null,
    });
    expect(await task(taskId)).toMatchObject({ column: "review", rev: 2 });
    expect(await all(`SELECT field, old, new FROM changes WHERE entity_id = ?1`, taskId)).toEqual([{ field: "column", old: "run", new: "review" }]);
    expect(ntfy()).toHaveLength(1);
    expect(ntfy()[0].url).toContain("/tasks");
    expect(ntfy()[0].title).toMatch(/^#7\d+ ready for review$/);
    const again = await post(`/v1/runs/${id}/finish`, body);
    expect(again.status).toBe(409);
    expect(await err(again)).toBe("not_running");
    expect(ntfy()).toHaveLength(1);
    expect(await all(`SELECT text FROM run_events WHERE run_id = ?1 AND kind = 'notified'`, id)).toEqual([{ text: "review" }]);
  });

  it("a marker that exists already suppresses the ntfy (lost response, retried alert path)", async () => {
    const { id } = await seedRun();
    await db.prepare(`INSERT INTO run_events(run_id, epoch, kind, text, at) VALUES(?1, 4, 'notified', 'review', 1)`).bind(id).run();
    expect((await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" })).status).toBe(200);
    expect(ntfy()).toHaveLength(0);
  });

  it("2 concurrent finishes: one wins, one ntfy", async () => {
    const { id } = await seedRun();
    const rs = await Promise.all([post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" }), post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" })]);
    expect(rs.map((r) => r.status).sort()).toEqual([200, 409]);
    expect(ntfy()).toHaveLength(1);
  });

  it("bad bodies -> 422 or 413 and the run stays running", async () => {
    const { id } = await seedRun();
    for (const [body, status] of [
      [{ epoch: 4, result: "done" }, 422],
      [{ epoch: 4 }, 422],
      [{ epoch: 4, result: "review", pr_url: "javascript:alert(1)" }, 422],
      [{ epoch: 4, result: "review", fix_rounds: -1 }, 422],
      [{ epoch: 4, result: "review", fix_rounds: "2" }, 422],
      [{ epoch: 4, result: "review", log_tail: "x".repeat(16 * 1024 + 1) }, 413],
    ] as [Obj, number][]) {
      expect((await post(`/v1/runs/${id}/finish`, body)).status).toBe(status);
    }
    expect((await row(id)).state).toBe("running");
    expect(ntfy()).toHaveLength(0);
    expect((await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review", log_tail: "x".repeat(16 * 1024) })).status).toBe(200);
  });

  it("review with reason stores reason, logs finish: review, and skips auto_accept", async () => {
    const { id, taskId } = await seedRun();
    await db.prepare(`UPDATE projects SET auto_accept = 1 WHERE id = (SELECT project FROM tasks WHERE id = ?1)`).bind(taskId).run();
    const res = await post(`/v1/runs/${id}/finish`, {
      epoch: 4,
      result: "review",
      reason: "too big, split: 875 changed lines is over 800",
      log_tail: "src/foo.ts | 875 +++",
    });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "review" });
    expect(await row(id)).toMatchObject({
      state: "review",
      result: "review",
      reason: "too big, split: 875 changed lines is over 800",
      log_tail: "src/foo.ts | 875 +++",
    });
    expect(await all(`SELECT text FROM run_events WHERE run_id = ?1 AND kind = 'state'`, id)).toEqual([{ text: "finish: review" }]);
    expect(ntfy()[0].body).toContain("875 changed lines is over 800");
  });
});

describe("finish failed", () => {
  it("run failed with a reason, task Plan with a note, one tasks ntfy", async () => {
    const { id, taskId } = await seedRun();
    const res = await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "failed", reason: "unit tests failed", log_tail: "tail" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "failed" });
    expect(await row(id)).toMatchObject({ state: "failed", result: "failed", reason: "unit tests failed", run_token_hash: null, ended_at: NOW, log_tail: "tail" });
    const t = await task(taskId);
    expect(t.column).toBe("plan");
    expect(t.body).toContain("Run failed: unit tests failed.");
    expect(ntfy()).toHaveLength(1);
    expect(ntfy()[0].url).toContain("/tasks");
    expect(ntfy()[0].body).toContain("unit tests failed");
  });

  it("no reason: the last 2000 chars of log_tail become the reason", async () => {
    const { id } = await seedRun();
    await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "failed", log_tail: `${"a".repeat(3000)}END` });
    const reason = (await row(id)).reason as string;
    expect(reason).toHaveLength(2000);
    expect(reason.endsWith("END")).toBe(true);
    const bare = await seedRun();
    await post(`/v1/runs/${bare.id}/finish`, { epoch: 4, result: "failed" });
    expect((await row(bare.id)).reason).toBe("worker reported failure");
  });
});

describe("auto_accept", () => {
  it("run done, task done with completed_on, change rows, ntfy", async () => {
    const { id, taskId } = await seedRun({ project: "auto" }, { project: "auto" });
    const res = await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review", pr_url: "https://git.example.com/x/y/pull/1" });
    expect(await res.json()).toEqual({ state: "done" });
    expect(await row(id)).toMatchObject({ state: "done", result: "done", ended_at: NOW, run_token_hash: null });
    expect(await task(taskId)).toMatchObject({ column: "done", status: "done", completed_on: "2031-04-01" });
    expect(await all(`SELECT field, new FROM changes WHERE entity_id = ?1 ORDER BY field`, taskId)).toEqual([
      { field: "column", new: "done" },
      { field: "status", new: "done" },
    ]);
    expect(ntfy()).toHaveLength(1);
  });

  it("a project without auto_accept ends in review", async () => {
    const { id, taskId } = await seedRun();
    await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" });
    expect((await row(id)).state).toBe("review");
    expect(await task(taskId)).toMatchObject({ column: "review", status: null, completed_on: null });
  });
});

describe("manual move meanwhile", () => {
  it("task in Plan: finish review ends the run but does not move the task", async () => {
    const { id, taskId } = await seedRun({}, { column: "plan" });
    const res = await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" });
    expect(res.status).toBe(200);
    expect((await row(id)).state).toBe("review");
    expect(await task(taskId)).toMatchObject({ column: "plan", rev: 1 });
    expect(await all(`SELECT 1 FROM changes WHERE entity_id = ?1`, taskId)).toHaveLength(0);
  });

  it("task in Plan: auto_accept does not set the task done", async () => {
    const { id, taskId } = await seedRun({ project: "auto" }, { project: "auto", column: "plan" });
    await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" });
    expect(await task(taskId)).toMatchObject({ column: "plan", status: null });
  });

  it("task in Idea: finish failed does not move the task", async () => {
    const { id, taskId } = await seedRun({}, { column: "idea" });
    await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "failed", reason: "boom" });
    expect((await row(id)).state).toBe("failed");
    expect(await task(taskId)).toMatchObject({ column: "idea", rev: 1 });
  });
});

describe("base", () => {
  it("sets base_sha once; the same sha again is 200; another sha is 409 and leaves it", async () => {
    const { id } = await seedRun();
    const first = await post(`/v1/runs/${id}/base`, { epoch: 4, sha: SHA_A });
    expect(first.status).toBe(200);
    expect(await first.json()).toEqual({ base_sha: SHA_A });
    expect(await post(`/v1/runs/${id}/base`, { epoch: 4, sha: SHA_A })).toHaveProperty("status", 200);
    const second = await post(`/v1/runs/${id}/base`, { epoch: 4, sha: SHA_B });
    expect(second.status).toBe(409);
    expect(await second.json()).toMatchObject({ error: "conflict", current: { base_sha: SHA_A } });
    expect((await row(id)).base_sha).toBe(SHA_A);
  });

  it("bad sha -> 422; wrong scope -> 403", async () => {
    const { id } = await seedRun();
    expect((await post(`/v1/runs/${id}/base`, { epoch: 4, sha: "main" })).status).toBe(422);
    expect((await post(`/v1/runs/${id}/base`, { epoch: 4, sha: SHA_C }, owner)).status).toBe(403);
    expect((await row(id)).base_sha).toBeNull();
  });
});

describe("worker notes", () => {
  const note = (taskId: string, body: Obj, who = worker) => post(`/v1/tasks/${taskId}/notes`, body, who);

  it("a worker note for the task of a running run it holds appends to the body", async () => {
    const { id, taskId } = await seedRun();
    const res = await note(taskId, { text: "from the agent", op_id: `${id}:1:1`, run_id: id, epoch: 4 });
    expect(res.status).toBe(200);
    expect((await task(taskId)).body).toBe("from the agent\n");
    expect(await all(`SELECT field, actor FROM changes WHERE entity_id = ?1`, taskId)).toEqual([{ field: "note", actor: worker.id }]);
  });

  it("a replay of the same op_id returns the stored answer and appends once", async () => {
    const { id, taskId } = await seedRun();
    const body = { text: "once", op_id: `${id}:1:2`, run_id: id, epoch: 4 };
    await note(taskId, body);
    expect((await note(taskId, body)).status).toBe(200);
    expect((await task(taskId)).body).toBe("once\n");
  });

  it("a run it does not hold -> 403, body unchanged, no receipt", async () => {
    const mine = await seedRun();
    const other = await seedRun();
    const cases: [string, Obj][] = [
      [other.taskId, { text: "x", op_id: "wn-1", run_id: mine.id, epoch: 4 }], // run of another task
      [mine.taskId, { text: "x", op_id: "wn-2", run_id: mine.id, epoch: 3 }], // old epoch
      [mine.taskId, { text: "x", op_id: "wn-3", run_id: "01NOSUCHRUN", epoch: 4 }], // no such run
    ];
    for (const [taskId, body] of cases) expect((await note(taskId, body)).status, String(body.op_id)).toBe(403);
    const released = await seedRun({ state: "queued" });
    expect((await note(released.taskId, { text: "x", op_id: "wn-4", run_id: released.id, epoch: 4 })).status).toBe(403);
    const ended = await seedRun({ state: "review" });
    expect((await note(ended.taskId, { text: "x", op_id: "wn-5", run_id: ended.id, epoch: 4 })).status).toBe(403);
    for (const t of [mine.taskId, other.taskId, released.taskId, ended.taskId]) expect((await task(t)).body).toBe("");
    expect(await all(`SELECT 1 FROM outbox_receipts WHERE op_id LIKE 'wn-%'`)).toHaveLength(0);
  });

  it("a worker note without run_id or epoch -> 403; a human note still works without them", async () => {
    const { taskId } = await seedRun();
    expect((await note(taskId, { text: "x", op_id: "wn-6" })).status).toBe(403);
    expect((await note(taskId, { text: "x", op_id: "wn-7", run_id: "r" })).status).toBe(403);
    expect((await note(taskId, { text: "human", op_id: "wn-8" }, owner)).status).toBe(200);
    expect((await task(taskId)).body).toBe("human\n");
  });

  it("a worker note after finish (run in review) is refused", async () => {
    const { id, taskId } = await seedRun();
    await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" });
    expect((await note(taskId, { text: "late", op_id: "wn-9", run_id: id, epoch: 4 })).status).toBe(403);
  });
});

describe("write flags", () => {
  it("shadow mode refuses the new routes", async () => {
    const { id } = await seedRun();
    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE key = 'mode'`).run();
    try {
      for (const [path, body] of [
        ["checkpoint", { epoch: 4, n: 1, state: "working" }],
        ["events", { epoch: 4, kind: "say", text: "x" }],
        ["finish", { epoch: 4, result: "review" }],
        ["base", { epoch: 4, sha: SHA_A }],
        ["plan", { epoch: 4, checkpoints: [{ n: 1, title: "x" }] }],
      ] as [string, Obj][]) {
        const res = await post(`/v1/runs/${id}/${path}`, body);
        expect(res.status, path).toBe(403);
        expect(await err(res), path).toBe("read_only");
      }
    } finally {
      await db.prepare(`UPDATE meta SET value = 'live' WHERE key = 'mode'`).run();
    }
  });
});

describe("recovery finish guards", () => {
  it("finish failed during phase <> 'run' returns to review, strips $.split, moves task to review, ignores settleFailedRun", async () => {
    const { id, taskId } = await seedRun({
      project: "auto",
      phase: "merge_close",
      snapshot: JSON.stringify({ split: { step: 2 }, keep: 1 }),
    }, { project: "auto" });
    const res = await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "failed", reason: "merge conflict" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "review" });
    const r = await row(id);
    expect(r).toMatchObject({ state: "review", result: "review", phase: "run", ended_at: null, reason: "merge conflict" });
    expect(JSON.parse(r.snapshot as string)).toEqual({ keep: 1 });
    expect(await task(taskId)).toMatchObject({ column: "review", status: null, body: "" });
    expect(await all(`SELECT text FROM run_events WHERE run_id = ?1 AND kind = 'state'`, id)).toEqual([
      { text: "recovery_abort: merge conflict" },
    ]);
    expect(ntfy()).toHaveLength(1);
    expect(ntfy()[0].title).toContain("ready for review");
  });

  it("finish review during phase <> 'run' ignores auto_accept and strips $.split", async () => {
    const { id, taskId } = await seedRun({
      project: "auto",
      phase: "split",
      snapshot: JSON.stringify({ split: { step: 1 } }),
    }, { project: "auto" });
    const res = await post(`/v1/runs/${id}/finish`, { epoch: 4, result: "review" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "review" });
    const r = await row(id);
    expect(r).toMatchObject({ state: "review", result: "review", phase: "run", ended_at: null, reason: "recovery did not complete" });
    expect(JSON.parse(r.snapshot as string)).toEqual({});
    expect(await task(taskId)).toMatchObject({ column: "review", status: null, completed_on: null });
    expect(ntfy()).toHaveLength(1);
    expect(ntfy()[0].title).toContain("ready for review");
  });
});
