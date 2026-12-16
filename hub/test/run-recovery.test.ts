import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { setClock } from "../src/clock";
import { recoveryHooks } from "../src/routes/run-recovery";
import { call, DEV, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const NOW = Date.UTC(2031, 7, 1, 12, 0, 0);
let owner: TestDevice;
let device: TestDevice;
let web: TestDevice;
let worker: TestDevice;
let runScope: TestDevice;
let n = 0;

const post = (path: string, token: string, body?: unknown) => call("POST", path, { token, body });
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const all = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).all<T>()).results;

async function seed(
  state: string,
  column: string | null,
  opts: {
    task?: Obj;
    run?: Obj;
    checkpoints?: Array<{ n: number; title?: string; state: string; commit?: string | null; epoch?: number; at?: number | null }>;
    bundleRev?: number;
    legacyPlanRev?: number;
  } = {},
) {
  const k = ++n;
  const taskId = `rr-${k}`;
  const runId = `01RRV${String(k).padStart(21, "0")}`;
  const t: Obj = {
    id: taskId,
    code: 8000 + k,
    name: "Recovery task",
    project: "rrp",
    delegate: 1,
    column,
    status: "active",
    body: "",
    rev: 1,
    ...opts.task,
  };
  let snapshot: Obj = { spec: { rev: 1, text: "spec" }, plan: { rev: 1, text: "plan" }, checks: [] };
  if (opts.bundleRev !== undefined) {
    snapshot = { spec: { rev: 1, text: "spec" }, plan: { bundle: { rev: opts.bundleRev, layout: "tier2", sha256: "abc" } }, checks: [] };
  } else if (opts.legacyPlanRev !== undefined) {
    snapshot = { spec: { rev: 1, text: "spec" }, plan: { rev: opts.legacyPlanRev, text: "# Plan\n- S1 - a\n" }, checks: [] };
  }
  const r: Obj = {
    id: runId,
    task_id: taskId,
    op_id: `rr-op-${k}`,
    state,
    phase: "run",
    runner: "runner-a",
    agent: "agent-a",
    model: "sonnet",
    project: "rrp",
    branch: `impl/${8000 + k}-recovery-task`,
    attempt: 2,
    lost: 1,
    epoch: 3,
    worker: null,
    lease_until: null,
    started: 1,
    queued_at: NOW - 10_000,
    run_at: null,
    ended_at: state === "failed" ? NOW - 1_000 : null,
    result: state === "failed" ? "failed" : state === "review" ? "review" : null,
    reason: "step failed",
    refused_by: JSON.stringify(["box-2"]),
    snapshot: JSON.stringify(snapshot),
    ...opts.run,
  };
  const ins = (table: string, o: Obj) =>
    db
      .prepare(`INSERT INTO ${table}(${Object.keys(o).map((c) => `"${c}"`).join(",")}) VALUES(${Object.keys(o).map((_, i) => `?${i + 1}`).join(",")})`)
      .bind(...Object.values(o))
      .run();
  await ins("tasks", t);
  if (opts.bundleRev !== undefined) {
    await db
      .prepare(
        `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by) VALUES(?1, ?2, 'tier2', NULL, '{"steps":[]}', 10, 'abc', ?3, 'owner')`,
      )
      .bind(taskId, opts.bundleRev, "2031-08-01T12:00:00.000Z")
      .run();
  } else {
    const pRev = opts.legacyPlanRev ?? 1;
    await db
      .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, 'plan', '', ?2, '# Plan\n- S1 - a\n', 16, '2031-08-01T12:00:00.000Z', 'owner')`)
      .bind(taskId, pRev)
      .run();
  }
  await ins("runs", r);
  const cps = opts.checkpoints ?? [
    { n: 1, title: "step 1", state: "completed", commit: "aaaa1111", epoch: 1, at: NOW - 5000 },
    { n: 2, title: "step 2", state: "failed", commit: null, epoch: 3, at: NOW - 2000 },
  ];
  for (const cp of cps) {
    await db
      .prepare(`INSERT INTO checkpoints(run_id, n, title, state, "commit", epoch, at) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7)`)
      .bind(runId, cp.n, cp.title ?? `step ${cp.n}`, cp.state, cp.commit ?? null, cp.epoch ?? 0, cp.at ?? null)
      .run();
  }
  return { id: runId, taskId };
}

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  web = await makeDevice("web");
  worker = await makeDevice("worker");
  runScope = await makeDevice("run");
});

beforeEach(async () => {
  for (const t of ["run_events", "checkpoints", "runs", "plan_bundles", "task_docs", "counters", "changes", "outbox_receipts"]) {
    await db.prepare(`DELETE FROM ${t}`).run();
  }
  await db.prepare(`DELETE FROM tasks`).run();
  await db.prepare(`DELETE FROM projects WHERE id = 'rrp'`).run();
  await db
    .prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits, auto_accept) VALUES('rrp', 'rrp', 'git@example.com:x/y.git', 'runner-a', '{}', '{}', 0)`)
    .run();
  await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
  setClock(DEV, NOW);
});

afterEach(() => {
  recoveryHooks.afterRead = null;
  setClock(DEV, null);
});

describe("POST /v1/runs/:id/merge", () => {
  it("queues merge_close from review, preserves started=1, moves task to run, clears $.split", async () => {
    const { id, taskId } = await seed("review", "review", {
      run: { snapshot: JSON.stringify({ plan: { rev: 1 }, split: { step_n: 2, hint: "old" } }) },
    });
    const res = await post(`/v1/runs/${id}/merge`, owner.token, { mode: "close" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "queued", phase: "merge_close" });
    const r = await one(`SELECT state, phase, started, lost, refused_by, reason, answer, ended_at, result, snapshot FROM runs WHERE id = ?1`, id);
    expect(r).toMatchObject({
      state: "queued",
      phase: "merge_close",
      started: 1,
      lost: 0,
      refused_by: "[]",
      reason: null,
      answer: null,
      ended_at: null,
      result: null,
    });
    expect(JSON.parse(r.snapshot as string).split).toBeUndefined();
    expect(await one(`SELECT "column", rev FROM tasks WHERE id = ?1`, taskId)).toEqual({ column: "run", rev: 2 });
    const ch = await all(`SELECT field, old, new FROM changes WHERE entity_id = ?1`, taskId);
    expect(ch).toEqual([{ field: "column", old: "review", new: "run" }]);
  });

  it("queues merge_continue from failed, moves task from plan/ready -> run", async () => {
    const { id, taskId } = await seed("failed", "plan");
    const res = await post(`/v1/runs/${id}/merge`, device.token, { mode: "continue" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "queued", phase: "merge_continue" });
    expect(await one(`SELECT "column" FROM tasks WHERE id = ?1`, taskId)).toEqual({ column: "run" });
  });

  it("rejects invalid body, missing impl/* branch, 0 completed checkpoints, repo_plan + continue, 0 incomplete + continue (422)", async () => {
    const s1 = await seed("review", "review");
    expect((await post(`/v1/runs/${s1.id}/merge`, web.token, { mode: "bad" })).status).toBe(422);

    const noBranch = await seed("review", "review", { run: { branch: null } });
    expect((await post(`/v1/runs/${noBranch.id}/merge`, owner.token, { mode: "close" })).status).toBe(422);

    const zeroDone = await seed("review", "review", {
      checkpoints: [{ n: 1, state: "failed", commit: null }],
    });
    expect((await post(`/v1/runs/${zeroDone.id}/merge`, owner.token, { mode: "close" })).status).toBe(422);

    const repoPlan = await seed("review", "review", {
      run: { snapshot: JSON.stringify({ plan: { repo_plan: true } }) },
    });
    expect((await post(`/v1/runs/${repoPlan.id}/merge`, owner.token, { mode: "continue" })).status).toBe(422);
    expect((await post(`/v1/runs/${repoPlan.id}/merge`, owner.token, { mode: "close" })).status).toBe(200);

    const allDone = await seed("review", "review", {
      checkpoints: [{ n: 1, state: "completed", commit: "aaaa1111" }],
    });
    expect((await post(`/v1/runs/${allDone.id}/merge`, owner.token, { mode: "continue" })).status).toBe(422);
  });
});

describe("POST /v1/runs/:id/resume", () => {
  it("queues phase=run, preserves completed commits, resets working/failed to pending, clears fields, logs answer", async () => {
    const { id, taskId } = await seed("failed", "review", {
      checkpoints: [
        { n: 1, state: "completed", commit: "aaaa1111", epoch: 1, at: NOW - 5000 },
        { n: 2, state: "working", commit: "bbbb2222", epoch: 3, at: NOW - 3000 },
        { n: 3, state: "failed", commit: null, epoch: 3, at: NOW - 2000 },
      ],
    });
    const res = await post(`/v1/runs/${id}/resume`, owner.token, { answer: "Use retry helper" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "queued", phase: "run" });
    expect(await one(`SELECT state, phase, started, lost, refused_by, ended_at, result, reason, answer FROM runs WHERE id = ?1`, id)).toEqual({
      state: "queued",
      phase: "run",
      started: 1,
      lost: 0,
      refused_by: "[]",
      ended_at: null,
      result: null,
      reason: null,
      answer: "Use retry helper",
    });
    const cps = await all(`SELECT n, state, "commit" FROM checkpoints WHERE run_id = ?1 ORDER BY n`, id);
    expect(cps).toEqual([
      { n: 1, state: "completed", commit: "aaaa1111" },
      { n: 2, state: "pending", commit: null },
      { n: 3, state: "pending", commit: null },
    ]);
    const evs = await all(`SELECT kind, text FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);
    expect(evs).toEqual([
      { kind: "answer", text: "Use retry helper" },
      { kind: "state", text: "resumed -> queued" },
    ]);
    expect(await one(`SELECT "column" FROM tasks WHERE id = ?1`, taskId)).toEqual({ column: "run" });
  });

  it("validates answer: empty/null allowed, whitespace/KEY_LIKE rejected (422), >2048B rejected (413)", async () => {
    const s1 = await seed("review", "review");
    expect((await post(`/v1/runs/${s1.id}/resume`, owner.token, { answer: "   " })).status).toBe(422);
    expect((await post(`/v1/runs/${s1.id}/resume`, owner.token, { answer: "sk-1234567890abcdef1234567890" })).status).toBe(422);
    expect((await post(`/v1/runs/${s1.id}/resume`, owner.token, { answer: "a".repeat(2049) })).status).toBe(413);
    expect((await post(`/v1/runs/${s1.id}/resume`, owner.token, {})).status).toBe(200);
    const evs = await all(`SELECT kind FROM run_events WHERE run_id = ?1`, s1.id);
    expect(evs).toEqual([{ kind: "state" }]);
  });
});

describe("Negative guards, auth, shadow mode, and concurrency", () => {
  it("404 on unknown run; 409 on wrong state, deleted parent task, active peer run, stale/purged rev", async () => {
    expect((await post(`/v1/runs/01RRVNONE/merge`, owner.token, { mode: "close" })).status).toBe(404);
    expect((await post(`/v1/runs/01RRVNONE/resume`, owner.token, {})).status).toBe(404);

    const running = await seed("running", "run");
    expect((await post(`/v1/runs/${running.id}/merge`, owner.token, { mode: "close" })).status).toBe(409);
    expect((await post(`/v1/runs/${running.id}/resume`, owner.token, {})).status).toBe(409);

    const deleted = await seed("review", "review", { task: { deleted_at: "2031-08-01T00:00:00Z" } });
    expect((await post(`/v1/runs/${deleted.id}/merge`, owner.token, { mode: "close" })).status).toBe(409);
    expect((await post(`/v1/runs/${deleted.id}/resume`, owner.token, {})).status).toBe(409);

    const peer = await seed("failed", "review");
    await db
      .prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES('01RRVPEER00000000000000000', ?1, 'peer-op', 'queued')`)
      .bind(peer.taskId)
      .run();
    expect((await post(`/v1/runs/${peer.id}/merge`, owner.token, { mode: "close" })).status).toBe(409);
    expect((await post(`/v1/runs/${peer.id}/resume`, owner.token, {})).status).toBe(409);

    const staleBundle = await seed("failed", "review", { bundleRev: 1 });
    await db.prepare(`UPDATE plan_bundles SET rev = 2 WHERE task_id = ?1`).bind(staleBundle.taskId).run();
    expect((await post(`/v1/runs/${staleBundle.id}/merge`, owner.token, { mode: "close" })).status).toBe(409);
    expect((await post(`/v1/runs/${staleBundle.id}/resume`, owner.token, {})).status).toBe(409);

    const purgedLegacy = await seed("failed", "review", { legacyPlanRev: 2 });
    await db.prepare(`DELETE FROM task_docs WHERE task_id = ?1`).bind(purgedLegacy.taskId).run();
    expect((await post(`/v1/runs/${purgedLegacy.id}/merge`, owner.token, { mode: "close" })).status).toBe(409);
    expect((await post(`/v1/runs/${purgedLegacy.id}/resume`, owner.token, {})).status).toBe(409);
  });

  it("afterRead race returns 409 conflict on /merge and /resume", async () => {
    const s1 = await seed("failed", "review");
    recoveryHooks.afterRead = async () => {
      await db.prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES('01RRVRACE10000000000000000', ?1, 'race-1', 'queued')`).bind(s1.taskId).run();
    };
    expect((await post(`/v1/runs/${s1.id}/merge`, owner.token, { mode: "close" })).status).toBe(409);

    const s2 = await seed("failed", "review");
    recoveryHooks.afterRead = async () => {
      await db.prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES('01RRVRACE20000000000000000', ?1, 'race-2', 'queued')`).bind(s2.taskId).run();
    };
    expect((await post(`/v1/runs/${s2.id}/resume`, owner.token, {})).status).toBe(409);
  });

  it("shadow mode returns 403 read_only; worker/run scopes return 403 forbidden", async () => {
    const s = await seed("review", "review");
    expect((await post(`/v1/runs/${s.id}/merge`, worker.token, { mode: "close" })).status).toBe(403);
    expect((await post(`/v1/runs/${s.id}/resume`, runScope.token, {})).status).toBe(403);

    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();
    const mRes = await post(`/v1/runs/${s.id}/merge`, owner.token, { mode: "close" });
    expect(mRes.status).toBe(403);
    expect(((await mRes.json()) as Obj).error).toBe("read_only");

    const rRes = await post(`/v1/runs/${s.id}/resume`, owner.token, {});
    expect(rRes.status).toBe(403);
    expect(((await rRes.json()) as Obj).error).toBe("read_only");
  });
});

describe("POST /v1/runs/:id/split", () => {
  it("mode=auto writes snapshot.split, moves task to run, logs split_queued, and queues phase=split", async () => {
    const { id, taskId } = await seed("review", "review", {
      checkpoints: [
        { n: 1, title: "step 1", state: "completed", commit: "aaaa1111", epoch: 1, at: NOW - 5000 },
        { n: 2, title: "step 2", state: "failed", commit: null, epoch: 3, at: NOW - 2000 },
      ],
    });
    const res = await post(`/v1/runs/${id}/split`, owner.token, {
      step_n: 2,
      mode: "auto",
      hint: "split into parser and tests",
    });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "queued", phase: "split" });

    const r = await one(`SELECT state, phase, snapshot, started, lost, refused_by, reason, answer, ended_at, result FROM runs WHERE id = ?1`, id);
    expect(r).toMatchObject({
      state: "queued",
      phase: "split",
      started: 1,
      lost: 0,
      refused_by: "[]",
      reason: null,
      answer: null,
      ended_at: null,
      result: null,
    });
    expect(JSON.parse(r.snapshot as string).split).toEqual({ step_n: 2, hint: "split into parser and tests" });
    expect(await one(`SELECT "column", rev FROM tasks WHERE id = ?1`, taskId)).toEqual({ column: "run", rev: 2 });
    const evs = await all(`SELECT kind, text FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);
    expect(evs).toEqual([{ kind: "state", text: "split_queued: S2" }]);
  });

  it("mode=manual rebuilds tier3 bundle preserving spec_path, shifts/preserves completed checkpoints, logs split_applied, and queues phase=run", async () => {
    const { id, taskId } = await seed("failed", "review", {
      bundleRev: 3,
      checkpoints: [
        { n: 1, title: "Setup", state: "completed", commit: "aaaa1111", epoch: 1, at: NOW - 9000 },
        { n: 2, title: "Big step", state: "failed", commit: null, epoch: 3, at: NOW - 2000 },
        { n: 3, title: "Verify", state: "completed", commit: "cccc3333", epoch: 2, at: NOW - 4000 },
      ],
    });
    await db
      .prepare(`UPDATE plan_bundles SET layout = 'tier3', spec_path = 'docs/SPEC.md' WHERE task_id = ?1`)
      .bind(taskId)
      .run();
    await db
      .prepare(`UPDATE runs SET snapshot = ?1 WHERE id = ?2`)
      .bind(
        JSON.stringify({
          spec: { rev: 1, text: "spec" },
          plan: { bundle: { rev: 3, layout: "tier3", spec_path: "docs/SPEC.md", sha256: "abc" } },
          checks: [],
        }),
        id,
      )
      .run();
    const docs = [
      { name: "PLAN.md", text: "# Plan\n- S1 - Setup (T001)\n- S2 - Big step (T002) gate: G3\n- S3 - Verify (T003)\n" },
      { name: "tasks/T001-setup.md", text: "---\nid: T001\n---\n# T001: Setup\n\nDo setup.\n" },
      { name: "tasks/T002-big-step.md", text: "---\nid: T002\nmodel: claude:sonnet\nrequirements: [REQ-1]\ngate: G3\n---\n# T002: Big step\n\nBig.\n" },
      { name: "tasks/T003-verify.md", text: "---\nid: T003\n---\n# T003: Verify\n\nVerify.\n" },
    ];
    for (const d of docs) {
      await db
        .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, 'plan', ?2, 3, ?3, ?4, '2031-08-01T12:00:00.000Z', 'owner')`)
        .bind(taskId, d.name, d.text, d.text.length)
        .run();
    }

    const res = await post(`/v1/runs/${id}/split`, device.token, {
      step_n: 2,
      mode: "manual",
      parts: [
        { title: "Part A", body: "First half" },
        { title: "Part B", body: "Second half" },
      ],
    });
    expect(res.status).toBe(200);
    const body = (await res.json()) as Obj;
    expect(body).toMatchObject({ state: "queued", phase: "run", rev: 4 });
    expect((body.checkpoints as Obj[]).length).toBe(4);

    const pb = await one(`SELECT rev, layout, spec_path FROM plan_bundles WHERE task_id = ?1`, taskId);
    expect(pb).toEqual({ rev: 4, layout: "tier3", spec_path: "docs/SPEC.md" });

    const cps = await all(`SELECT n, title, state, "commit", epoch, at FROM checkpoints WHERE run_id = ?1 ORDER BY n`, id);
    expect(cps).toEqual([
      { n: 1, title: "Setup", state: "completed", commit: "aaaa1111", epoch: 1, at: NOW - 9000 },
      { n: 2, title: "Part A", state: "pending", commit: null, epoch: 3, at: NOW },
      { n: 3, title: "Part B", state: "pending", commit: null, epoch: 3, at: NOW },
      { n: 4, title: "Verify", state: "completed", commit: "cccc3333", epoch: 2, at: NOW - 4000 },
    ]);

    const snapRow = await one<{ snapshot: string }>(`SELECT snapshot FROM runs WHERE id = ?1`, id);
    const snapObj = JSON.parse(snapRow.snapshot);
    expect(snapObj.plan.bundle.steps.map((s: { n: number; title: string }) => [s.n, s.title])).toEqual([
      [1, "Setup"],
      [2, "Part A"],
      [3, "Part B"],
      [4, "Verify"],
    ]);

    const evs = await all(`SELECT kind, text FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);
    expect(evs).toEqual([
      { kind: "state", text: expect.stringMatching(/^split_applied: S2 -> 2 parts \(manual:[0-9a-f]{8}\)$/) },
      { kind: "state", text: "split manual -> queued" },
    ]);
  });

  it("mode=manual rebuilds legacy plan and preserves multi-line body indentation", async () => {
    const { id, taskId } = await seed("review", "review", {
      legacyPlanRev: 2,
      checkpoints: [{ n: 1, title: "a", state: "failed", commit: null, epoch: 3, at: NOW - 1000 }],
    });
    const res = await post(`/v1/runs/${id}/split`, web.token, {
      step_n: 1,
      mode: "manual",
      parts: [
        { title: "Part one", body: "line 1\n- S99 - not a step" },
        { title: "Part two" },
      ],
    });
    expect(res.status).toBe(200);
    expect(await res.json()).toMatchObject({ state: "queued", phase: "run", rev: 3 });
    const td = await one(`SELECT rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`, taskId);
    expect(td.rev).toBe(3);
    expect(td.text).toContain("- S1 - Part one\n  line 1\n  - S99 - not a step\n- S2 - Part two");
  });

  it("rejects repo_plan: true (422), completed step_n (422), >12 steps (422), tier3 suffix (422), KEY_LIKE (422), stale rev & afterRead race (409)", async () => {
    const repoPlan = await seed("review", "review", {
      run: { snapshot: JSON.stringify({ plan: { repo_plan: true } }) },
    });
    expect((await post(`/v1/runs/${repoPlan.id}/split`, owner.token, { step_n: 2, mode: "auto" })).status).toBe(422);

    const completedTarget = await seed("review", "review");
    expect((await post(`/v1/runs/${completedTarget.id}/split`, owner.token, { step_n: 1, mode: "auto" })).status).toBe(422);

    const twelveSteps = await seed("review", "review", {
      checkpoints: Array.from({ length: 12 }, (_, i) => ({
        n: i + 1,
        state: i === 11 ? "failed" : "completed",
        commit: i === 11 ? null : "aaaa1111",
      })),
    });
    const over12 = await post(`/v1/runs/${twelveSteps.id}/split`, owner.token, { step_n: 12, mode: "auto" });
    expect(over12.status).toBe(422);
    expect(((await over12.json()) as Obj).message).toContain("merge");

    const keyAuto = await seed("review", "review");
    expect(
      (await post(`/v1/runs/${keyAuto.id}/split`, owner.token, { step_n: 2, mode: "auto", hint: "sk-1234567890abcdef1234567890" })).status,
    ).toBe(422);

    const keyManual = await seed("review", "review");
    expect(
      (
        await post(`/v1/runs/${keyManual.id}/split`, owner.token, {
          step_n: 2,
          mode: "manual",
          parts: [{ title: "sk-1234567890abcdef1234567890" }, { title: "ok" }],
        })
      ).status,
    ).toBe(422);

    // tier3 suffix reject on manual split
    const t3 = await seed("review", "review", {
      bundleRev: 1,
      checkpoints: [{ n: 1, title: "S1", state: "failed", commit: null }],
    });
    await db.prepare(`UPDATE plan_bundles SET layout = 'tier3' WHERE task_id = ?1`).bind(t3.taskId).run();
    await db
      .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, 'plan', 'PLAN.md', 1, '# Plan\n- S1 - S1 (T001)\n', 28, '2031-08-01T12:00:00.000Z', 'owner')`)
      .bind(t3.taskId)
      .run();
    await db
      .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, 'plan', 'tasks/T001-s1.md', 1, '---\nid: T001\n---\n# T001: S1\n', 30, '2031-08-01T12:00:00.000Z', 'owner')`)
      .bind(t3.taskId)
      .run();
    expect(
      (
        await post(`/v1/runs/${t3.id}/split`, owner.token, {
          step_n: 1,
          mode: "manual",
          parts: [{ title: "Bad (T099)" }, { title: "Good" }],
        })
      ).status,
    ).toBe(422);

    // stale rev -> 409
    const stale = await seed("failed", "review", { bundleRev: 1 });
    await db.prepare(`UPDATE plan_bundles SET rev = 2 WHERE task_id = ?1`).bind(stale.taskId).run();
    expect((await post(`/v1/runs/${stale.id}/split`, owner.token, { step_n: 2, mode: "auto" })).status).toBe(409);

    // afterRead race -> 409
    const race = await seed("failed", "review", {
      legacyPlanRev: 1,
      checkpoints: [{ n: 1, title: "a", state: "failed", commit: null }],
    });
    recoveryHooks.afterRead = async () => {
      await db.prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES('01RRVRACE30000000000000000', ?1, 'race-3', 'queued')`).bind(race.taskId).run();
    };
    expect(
      (
        await post(`/v1/runs/${race.id}/split`, owner.token, {
          step_n: 1,
          mode: "manual",
          parts: [{ title: "P1" }, { title: "P2" }],
        })
      ).status,
    ).toBe(409);
  });
});
