import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { setClock } from "../src/clock";
import { LIMITS } from "../src/generated/schema";
import { recoveryWorkerHooks } from "../src/routes/run-recovery-worker";
import { call, DEV, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
const NOW = Date.UTC(2031, 7, 2, 12, 0, 0);
const SHA1 = "a".repeat(40);
const SHA2 = "b".repeat(40);
const SHA64 = "c".repeat(64);

let owner: TestDevice;
let worker: TestDevice;
let otherWorker: TestDevice;
let n = 0;

const post = (path: string, token: string, body?: unknown) => call("POST", path, { token, body });
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const all = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).all<T>()).results;

async function seed(opts: {
  state?: string;
  phase?: string;
  column?: string;
  worker?: string | null;
  epoch?: number;
  result?: string | null;
  body?: string;
  planKind?: "legacy" | "tier2" | "tier3" | "repo";
  bundleRev?: number;
  legacyPlanRev?: number;
  specPath?: string | null;
  checkpoints?: Array<{ n: number; title?: string; state: string; commit?: string | null; epoch?: number; at?: number | null }>;
} = {}) {
  const k = ++n;
  const taskId = `rw-${k}`;
  const runId = `01RWW${String(k).padStart(21, "0")}`;
  const epoch = opts.epoch ?? 4;
  const wName = opts.worker === undefined ? "box" : opts.worker;
  const planKind = opts.planKind ?? "legacy";

  await db
    .prepare(
      `INSERT INTO tasks(id, code, name, project, delegate, "column", status, body, rev)
       VALUES(?1, ?2, 'Worker merge task', 'rrp', 1, ?3, 'active', ?4, 1)`,
    )
    .bind(taskId, 9000 + k, opts.column ?? "run", opts.body ?? "")
    .run();

  let snapshot: Obj;
  if (planKind === "repo") {
    snapshot = { spec: { rev: 1, text: "spec" }, plan: { repo_plan: true }, checks: [] };
  } else if (planKind === "tier2" || planKind === "tier3") {
    const rev = opts.bundleRev ?? 1;
    const specPath = opts.specPath ?? "docs/SPEC.md";
    const files =
      planKind === "tier2"
        ? [
            { name: "issues/01-first.md", text: "---\ndependencies: []\n---\n# 01: First step\n\nDo one.\n" },
            { name: "issues/02-second.md", text: "---\ndependencies: [01]\n---\n# 02: Second step\n\nDo two.\n" },
            { name: "issues/03-third.md", text: "---\ndependencies: [02]\n---\n# 03: Third step\n\nDo three.\n" },
          ]
        : [
            { name: "PLAN.md", text: "# Plan\n\n- S1 - First step (T001)\n- S2 - Second step (T002)\n- S3 - Third step (T003)\n" },
            { name: "tasks/T001-first.md", text: "---\nid: T001\n---\n# T001: First step\n\nDo one.\n" },
            { name: "tasks/T002-second.md", text: "---\nid: T002\n---\n# T002: Second step\n\nDo two.\n" },
            { name: "tasks/T003-third.md", text: "---\nid: T003\n---\n# T003: Third step\n\nDo three.\n" },
          ];
    await db
      .prepare(
        `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by)
         VALUES(?1, ?2, ?3, ?4, '{"steps":[]}', 100, 'abc', '2031-08-02T12:00:00.000Z', 'owner')`,
      )
      .bind(taskId, rev, planKind, specPath)
      .run();
    for (const f of files) {
      await db
        .prepare(
          `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by)
           VALUES(?1, 'plan', ?2, ?3, ?4, ?5, '2031-08-02T12:00:00.000Z', 'owner')`,
        )
        .bind(taskId, f.name, rev, f.text, f.text.length)
        .run();
    }
    snapshot = {
      spec: { rev: 1, text: "spec" },
      plan: { bundle: { rev, layout: planKind, spec_path: specPath, sha256: "abc" } },
      checks: [],
    };
  } else {
    const rev = opts.legacyPlanRev ?? 1;
    const planText = "# Plan\n\n- S1 - First step\n- S2 - Second step\n- S3 - Third step\n";
    await db
      .prepare(
        `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by)
         VALUES(?1, 'plan', '', ?2, ?3, ?4, '2031-08-02T12:00:00.000Z', 'owner')`,
      )
      .bind(taskId, rev, planText, planText.length)
      .run();
    snapshot = { spec: { rev: 1, text: "spec" }, plan: { rev, text: planText }, checks: [] };
  }

  await db
    .prepare(
      `INSERT INTO runs(id, task_id, op_id, state, phase, runner, agent, model, project, branch, attempt, lost, epoch, worker, lease_until, started, queued_at, run_at, ended_at, result, reason, snapshot)
       VALUES(?1, ?2, ?3, ?4, ?5, 'runner-a', 'agent-a', 'sonnet', 'rrp', ?6, 2, 0, ?7, ?8, ?9, 1, ?10, ?10, NULL, ?11, NULL, ?12)`,
    )
    .bind(
      runId,
      taskId,
      `rw-op-${k}`,
      opts.state ?? "running",
      opts.phase ?? "merge_close",
      `impl/${9000 + k}-worker-merge`,
      epoch,
      wName,
      NOW + 60_000,
      NOW - 10_000,
      opts.result ?? null,
      JSON.stringify(snapshot),
    )
    .run();

  const cps = opts.checkpoints ?? [
    { n: 1, title: "First step", state: "completed", commit: "11111111", epoch: 1, at: NOW - 5000 },
    { n: 2, title: "Second step", state: "failed", commit: null, epoch: 2, at: NOW - 4000 },
    { n: 3, title: "Third step", state: "pending", commit: null, epoch: 0, at: null },
  ];
  for (const cp of cps) {
    await db
      .prepare(`INSERT INTO checkpoints(run_id, n, title, state, "commit", epoch, at) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7)`)
      .bind(runId, cp.n, cp.title ?? `step ${cp.n}`, cp.state, cp.commit ?? null, cp.epoch ?? 0, cp.at ?? null)
      .run();
  }
  return { id: runId, taskId, epoch, code: 9000 + k };
}

beforeAll(async () => {
  owner = await makeDevice("owner");
  worker = await makeDevice("worker");
  otherWorker = await makeDevice("worker");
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
  recoveryWorkerHooks.afterRead = null;
  setClock(DEV, null);
});

describe("POST /v1/runs/:id/merged", () => {
  it("merge_close moves task run|review -> done, logs merged_close, sets run done, alerts once", async () => {
    const { id, taskId } = await seed({ phase: "merge_close", column: "run", epoch: 4, worker: "box" });
    const res = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "done", phase: "run", task_column: "done" });

    const r = await one(`SELECT state, result, phase, reason, ended_at, lease_until, run_token_hash FROM runs WHERE id = ?1`, id);
    expect(r).toMatchObject({
      state: "done",
      result: "done",
      phase: "run",
      reason: `merged (${SHA1.slice(0, 7)})`,
      ended_at: NOW,
      lease_until: null,
      run_token_hash: null,
    });

    const t = await one(`SELECT "column", status, completed_on, rev FROM tasks WHERE id = ?1`, taskId);
    expect(t).toEqual({ column: "done", status: "done", completed_on: "2031-08-02", rev: 2 });

    const ch = await all(`SELECT field, old, new FROM changes WHERE entity_id = ?1 ORDER BY seq`, taskId);
    expect(ch).toEqual([
      { field: "column", old: "run", new: "done" },
      { field: "status", old: "active", new: "done" },
    ]);

    const evs = await all(`SELECT kind, text FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);
    expect(evs).toEqual([
      { kind: "state", text: `merged_close: ${SHA1}` },
      { kind: "notified", text: "merged_close" },
    ]);
  });

  it("merge_close respects manual task move (task in plan stays in plan)", async () => {
    const { id, taskId } = await seed({ phase: "merge_close", column: "plan", epoch: 2, worker: "box" });
    const res = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 2, worker: "box", merge_sha: SHA64 });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "done", phase: "run", task_column: "plan" });
    expect(await one(`SELECT "column", status, completed_on FROM tasks WHERE id = ?1`, taskId)).toEqual({
      column: "plan",
      status: "active",
      completed_on: null,
    });
  });

  it("merge_continue rewrites legacy plan, moves task -> plan with note, sets run done, alerts once", async () => {
    const { id, taskId } = await seed({
      phase: "merge_continue",
      column: "review",
      epoch: 5,
      worker: "box",
      planKind: "legacy",
      body: "Existing body.",
    });
    const res = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 5, worker: "box", merge_sha: SHA1 });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "done", phase: "run", task_column: "plan" });

    const td = await one(`SELECT rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`, taskId);
    expect(td.rev).toBe(2);
    expect(td.text).toBe("# Plan\n\n- S1 - Second step\n- S2 - Third step\n");

    const t = await one(`SELECT "column", body, rev, body_rev FROM tasks WHERE id = ?1`, taskId);
    expect(t.column).toBe("plan");
    expect(t.rev).toBe(2);
    expect(t.body_rev).toBe(1);
    expect(t.body).toBe(`Existing body.\n\nPartial merge (${SHA1.slice(0, 7)}): 1 step(s) merged; 2 remaining step(s) in Plan.\n`);

    const ch = await all(`SELECT entity, field, old, new FROM changes WHERE entity_id = ?1 ORDER BY seq`, taskId);
    expect(ch).toEqual([
      { entity: "task", field: "column", old: "review", new: "plan" },
      { entity: "task", field: "note", old: null, new: `Partial merge (${SHA1.slice(0, 7)}): 1 step(s) merged; 2 remaining step(s) in Plan.` },
      { entity: "doc", field: "plan", old: "1", new: "2" },
    ]);

    const r = await one(`SELECT state, result, phase, reason FROM runs WHERE id = ?1`, id);
    expect(r).toEqual({
      state: "done",
      result: "done",
      phase: "run",
      reason: `merged partial (${SHA1.slice(0, 7)}); 2 step(s) remaining`,
    });

    const evs = await all(`SELECT kind, text FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);
    expect(evs).toEqual([
      { kind: "state", text: `merged_continue: ${SHA1}` },
      { kind: "notified", text: "merged_continue" },
    ]);
  });

  it("merge_continue rewrites tier3 bundle preserving spec_path and bumps rev", async () => {
    const { id, taskId } = await seed({
      phase: "merge_continue",
      column: "run",
      epoch: 3,
      worker: "box",
      planKind: "tier3",
      bundleRev: 4,
      specPath: "docs/features/x/spec.md",
    });
    const res = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 3, worker: "box", merge_sha: SHA1 });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ state: "done", phase: "run", task_column: "plan" });

    const pb = await one(`SELECT rev, layout, spec_path FROM plan_bundles WHERE task_id = ?1`, taskId);
    expect(pb).toEqual({ rev: 5, layout: "tier3", spec_path: "docs/features/x/spec.md" });

    const docs = await all(`SELECT name, rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' ORDER BY name`, taskId);
    expect(docs.map((d) => d.name)).toEqual(["PLAN.md", "tasks/T002-second.md", "tasks/T003-third.md"]);
    expect(docs.every((d) => d.rev === 5)).toBe(true);
    expect(docs[0].text).toContain("- S1 - Second step (T002)");
    expect(docs[0].text).toContain("- S2 - Third step (T003)");
  });

  it("merge_continue skips body note when exceeding LIMITS.bodyBytes", async () => {
    const bigBody = "x".repeat(LIMITS.bodyBytes - 10);
    const { id, taskId } = await seed({
      phase: "merge_continue",
      column: "run",
      epoch: 3,
      worker: "box",
      body: bigBody,
    });
    const res = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 3, worker: "box", merge_sha: SHA1 });
    expect(res.status).toBe(200);
    const t = await one(`SELECT "column", body, body_rev FROM tasks WHERE id = ?1`, taskId);
    expect(t).toEqual({ column: "plan", body: bigBody, body_rev: 0 });
  });

  it("same-epoch idempotency returns 200 on matching SHA and 409 on mismatched SHA", async () => {
    const { id } = await seed({ phase: "merge_close", column: "run", epoch: 4, worker: "box" });
    const first = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(first.status).toBe(200);

    const retrySame = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(retrySame.status).toBe(200);
    expect(await retrySame.json()).toEqual({ state: "done", phase: "run", task_column: "done" });

    const evs = await all(`SELECT kind, text FROM run_events WHERE run_id = ?1`, id);
    expect(evs).toHaveLength(2);

    const retryDiff = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA2 });
    expect(retryDiff.status).toBe(409);
    expect(((await retryDiff.json()) as Obj).error).toBe("conflict");
  });

  it("rejects invalid body/worker/merge_sha (422), missing run (404), stale epoch/worker (409), wrong phase (409)", async () => {
    const { id } = await seed({ phase: "merge_close", column: "run", epoch: 4, worker: "box" });

    expect((await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, merge_sha: SHA1 })).status).toBe(422);
    expect((await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: "bad" })).status).toBe(422);
    expect((await post(`/v1/runs/01NONE00000000000000000000/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 })).status).toBe(404);

    const stale = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 3, worker: "box", merge_sha: SHA1 });
    expect(stale.status).toBe(409);
    expect(((await stale.json()) as Obj).error).toBe("stale_epoch");

    const wrongWorker = await post(`/v1/runs/${id}/merged`, otherWorker.token, { epoch: 4, worker: "box-2", merge_sha: SHA1 });
    expect(wrongWorker.status).toBe(409);
    expect(((await wrongWorker.json()) as Obj).error).toBe("stale_epoch");

    const runPhase = await seed({ phase: "run", column: "run", epoch: 4, worker: "box" });
    const badPhase = await post(`/v1/runs/${runPhase.id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(badPhase.status).toBe(409);
    expect(((await badPhase.json()) as Obj).error).toBe("conflict");
  });

  it("merge_continue rejects repo_plan (422) and 0 remaining steps (422)", async () => {
    const repo = await seed({ phase: "merge_continue", planKind: "repo", epoch: 4, worker: "box" });
    const r1 = await post(`/v1/runs/${repo.id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(r1.status).toBe(422);

    const allDone = await seed({
      phase: "merge_continue",
      epoch: 4,
      worker: "box",
      checkpoints: [{ n: 1, state: "completed", commit: "11111111", epoch: 1, at: NOW - 1000 }],
    });
    const r2 = await post(`/v1/runs/${allDone.id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(r2.status).toBe(422);
  });

  it("concurrent plan_bundles.rev bump returns 409 without mutating run or task", async () => {
    const { id, taskId } = await seed({
      phase: "merge_continue",
      column: "run",
      epoch: 4,
      worker: "box",
      planKind: "tier2",
      bundleRev: 2,
    });
    recoveryWorkerHooks.afterRead = async () => {
      await db.prepare(`UPDATE plan_bundles SET rev = rev + 1 WHERE task_id = ?1`).bind(taskId).run();
    };
    const res = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(res.status).toBe(409);
    expect(((await res.json()) as Obj).error).toBe("conflict");

    expect(await one(`SELECT state, phase FROM runs WHERE id = ?1`, id)).toEqual({ state: "running", phase: "merge_continue" });
    expect(await one(`SELECT "column" FROM tasks WHERE id = ?1`, taskId)).toEqual({ column: "run" });
    expect(await one(`SELECT rev FROM plan_bundles WHERE task_id = ?1`, taskId)).toEqual({ rev: 3 });
  });

  it("enforces worker scope (403 forbidden) and shadow mode (403 read_only)", async () => {
    const { id } = await seed({ phase: "merge_close", epoch: 4, worker: "box" });
    const rOwner = await post(`/v1/runs/${id}/merged`, owner.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(rOwner.status).toBe(403);
    expect(((await rOwner.json()) as Obj).error).toBe("forbidden");

    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();
    const rShadow = await post(`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 });
    expect(rShadow.status).toBe(403);
    expect(((await rShadow.json()) as Obj).error).toBe("read_only");
  });
});

describe("POST /v1/runs/:id/apply-split", () => {
  it("applies tier3 split, preserves completed checkpoints & spec_path, clears split/answer, re-anchors gate_approved on claim", async () => {
    const { id, taskId } = await seed({
      state: "running",
      phase: "split",
      column: "run",
      epoch: 4,
      worker: "box",
      planKind: "tier3",
      bundleRev: 1,
      specPath: "docs/SPEC.md",
      checkpoints: [
        { n: 1, title: "First step", state: "completed", commit: "11111111", epoch: 1, at: NOW - 5000 },
        { n: 2, title: "Second step", state: "failed", commit: null, epoch: 2, at: NOW - 4000 },
        { n: 3, title: "Third step", state: "completed", commit: "33333333", epoch: 3, at: NOW - 3000 },
      ],
    });
    const curRun = await one<{ snapshot: string }>(`SELECT snapshot FROM runs WHERE id = ?1`, id);
    const snap = JSON.parse(curRun.snapshot) as Obj;
    snap.split = { step_n: 2, hint: "split S2" };
    await db.prepare(`UPDATE runs SET snapshot = ?1, answer = 'old answer', reason = 'failed S2' WHERE id = ?2`).bind(JSON.stringify(snap), id).run();
    // Pre-split gate + answer should NOT satisfy post-split claim gate_approved.
    await db.prepare(`INSERT INTO run_events(run_id, epoch, kind, text, at) VALUES(?1, 3, 'gate', 'S3', ?2)`).bind(id, NOW - 3500).run();
    await db.prepare(`INSERT INTO run_events(run_id, epoch, kind, text, at) VALUES(?1, 3, 'answer', 'approve S3', ?2)`).bind(id, NOW - 3400).run();

    const files = [
      {
        name: "PLAN.md",
        text: "# Plan\n\nSpec: docs/SPEC.md\n\n- S1 - First step (T001)\n- S2 - Part A (T004)\n- S3 - Part B (T005)\n- S4 - Third step (T003) gate: G3\n",
      },
      { name: "tasks/T001-first.md", text: "---\nid: T001\n---\n# T001: First step\n\nDo one.\n" },
      { name: "tasks/T004-part-a.md", text: "---\nid: T004\n---\n# T004: Part A\n\nDo 2a.\n" },
      { name: "tasks/T005-part-b.md", text: "---\nid: T005\n---\n# T005: Part B\n\nDo 2b.\n" },
      { name: "tasks/T003-third.md", text: "---\nid: T003\ngate: G3\n---\n# T003: Third step\n\nDo three.\n" },
    ];
    const res = await post(`/v1/runs/${id}/apply-split`, worker.token, { epoch: 4, worker: "box", files });
    expect(res.status).toBe(200);
    const body = (await res.json()) as { state: string; phase: string; rev: number; checkpoints: Obj[] };
    expect(body.state).toBe("queued");
    expect(body.phase).toBe("run");
    expect(body.rev).toBe(2);
    expect(body.checkpoints).toEqual([
      { n: 1, title: "First step", state: "completed", commit: "11111111", epoch: 1, at: NOW - 5000 },
      { n: 2, title: "Part A", state: "pending", commit: null, epoch: 4, at: NOW },
      { n: 3, title: "Part B", state: "pending", commit: null, epoch: 4, at: NOW },
      { n: 4, title: "Third step", state: "completed", commit: "33333333", epoch: 3, at: NOW - 3000 },
    ]);

    const pb = await one<{ rev: number; spec_path: string | null; sha256: string }>(
      `SELECT rev, spec_path, sha256 FROM plan_bundles WHERE task_id = ?1`,
      taskId,
    );
    expect(pb.rev).toBe(2);
    expect(pb.spec_path).toBe("docs/SPEC.md");

    const r = await one<{ state: string; phase: string; answer: string | null; reason: string | null; snapshot: string }>(
      `SELECT state, phase, answer, reason, snapshot FROM runs WHERE id = ?1`,
      id,
    );
    expect(r.state).toBe("queued");
    expect(r.phase).toBe("run");
    expect(r.answer).toBeNull();
    expect(r.reason).toBeNull();
    const nextSnap = JSON.parse(r.snapshot) as Obj;
    expect(nextSnap.split).toBeUndefined();
    expect((nextSnap.plan as Obj).bundle).toMatchObject({ rev: 2, spec_path: "docs/SPEC.md", sha256: pb.sha256 });

    const evs = await all<{ kind: string; text: string }>(`SELECT kind, text FROM run_events WHERE run_id = ?1 ORDER BY seq`, id);
    expect(evs.slice(-2)).toEqual([
      { kind: "state", text: "split_applied: S2 -> 2 parts (auto)" },
      { kind: "state", text: "apply_split -> queued" },
    ]);

    // Subsequent claim + GET /bundle matches updated rev/sha256 and clears pre-split gate_approved.
    const claimRes = await post("/v1/claim", worker.token, {
      worker: "box",
      projects: ["rrp"],
      runners: ["runner-a"],
      agent_pairs: ["runner-a:agent-a"],
      model_pairs: ["runner-a:sonnet"],
      resume_only: true,
      runner_cfg: { "runner-a": { mode: "step" } },
    });
    expect(claimRes.status).toBe(200);
    const claimed = (await claimRes.json()) as { run: Obj; gate_approved: unknown[] };
    expect(claimed.run.id).toBe(id);
    expect(claimed.gate_approved).toEqual([]);

    const bundleRes = await call("GET", `/v1/runs/${id}/bundle?epoch=${claimed.run.epoch}&worker=box`, { token: worker.token });
    expect(bundleRes.status).toBe(200);
    const bundleBody = (await bundleRes.json()) as { rev: number; sha256: string };
    expect(bundleBody.rev).toBe(2);
    expect(bundleBody.sha256).toBe(pb.sha256);
  });

  it("applies legacy plan_text split and bumps task_docs rev", async () => {
    const { id, taskId } = await seed({
      state: "running",
      phase: "split",
      column: "run",
      epoch: 4,
      worker: "box",
      planKind: "legacy",
      legacyPlanRev: 1,
    });
    const curRun = await one<{ snapshot: string }>(`SELECT snapshot FROM runs WHERE id = ?1`, id);
    const snap = JSON.parse(curRun.snapshot) as Obj;
    snap.split = { step_n: 2, hint: null };
    await db.prepare(`UPDATE runs SET snapshot = ?1 WHERE id = ?2`).bind(JSON.stringify(snap), id).run();

    const planText = "# Plan\n\n- S1 - First step\n- S2 - Part A\n- S3 - Part B\n- S4 - Third step\n";
    const res = await post(`/v1/runs/${id}/apply-split`, worker.token, { epoch: 4, worker: "box", plan_text: planText });
    expect(res.status).toBe(200);
    const body = (await res.json()) as { state: string; phase: string; rev: number };
    expect(body).toMatchObject({ state: "queued", phase: "run", rev: 2 });

    const td = await one<{ rev: number; text: string }>(`SELECT rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`, taskId);
    expect(td).toEqual({ rev: 2, text: planText });
  });

  it("concurrent bundle edit (409), wrong phase (409), stale epoch (409)", async () => {
    const { id, taskId } = await seed({
      state: "running",
      phase: "split",
      epoch: 4,
      worker: "box",
      planKind: "tier2",
      bundleRev: 2,
      specPath: "docs/SPEC.md",
    });
    const curRun = await one<{ snapshot: string }>(`SELECT snapshot FROM runs WHERE id = ?1`, id);
    const snap = JSON.parse(curRun.snapshot) as Obj;
    snap.split = { step_n: 2, hint: null };
    await db.prepare(`UPDATE runs SET snapshot = ?1 WHERE id = ?2`).bind(JSON.stringify(snap), id).run();

    const files = [
      { name: "issues/01-first.md", text: "---\ndependencies: []\n---\n# 01: First step\n\nDo one.\n" },
      { name: "issues/02-part-a.md", text: "---\ndependencies: [01]\n---\n# 02: Part A\n\nDo 2a.\n" },
      { name: "issues/03-part-b.md", text: "---\ndependencies: [02]\n---\n# 03: Part B\n\nDo 2b.\n" },
      { name: "issues/04-third.md", text: "---\ndependencies: [03]\n---\n# 04: Third step\n\nDo three.\n" },
    ];
    recoveryWorkerHooks.afterRead = async () => {
      await db.prepare(`UPDATE plan_bundles SET rev = rev + 1 WHERE task_id = ?1`).bind(taskId).run();
    };
    const raceRes = await post(`/v1/runs/${id}/apply-split`, worker.token, { epoch: 4, worker: "box", files });
    expect(raceRes.status).toBe(409);
    expect(((await raceRes.json()) as Obj).error).toBe("conflict");
    expect(await one(`SELECT state, phase FROM runs WHERE id = ?1`, id)).toEqual({ state: "running", phase: "split" });

    recoveryWorkerHooks.afterRead = null;
    const stale = await post(`/v1/runs/${id}/apply-split`, worker.token, { epoch: 3, worker: "box", files });
    expect(stale.status).toBe(409);
    expect(((await stale.json()) as Obj).error).toBe("stale_epoch");

    const wrongPhase = await seed({ state: "running", phase: "run", epoch: 4, worker: "box" });
    const badPhase = await post(`/v1/runs/${wrongPhase.id}/apply-split`, worker.token, {
      epoch: 4,
      worker: "box",
      plan_text: "# Plan\n\n- S1 - A\n- S2 - B\n- S3 - C\n- S4 - D\n",
    });
    expect(badPhase.status).toBe(409);
    expect(((await badPhase.json()) as Obj).error).toBe("conflict");
  });

  it("rejects spec_path tampering (422), key-like text (422), K < 2 (422), oversize (413)", async () => {
    const { id } = await seed({
      state: "running",
      phase: "split",
      epoch: 4,
      worker: "box",
      planKind: "tier3",
      bundleRev: 1,
      specPath: "docs/SPEC.md",
    });
    const curRun = await one<{ snapshot: string }>(`SELECT snapshot FROM runs WHERE id = ?1`, id);
    const snap = JSON.parse(curRun.snapshot) as Obj;
    snap.split = { step_n: 2, hint: null };
    await db.prepare(`UPDATE runs SET snapshot = ?1 WHERE id = ?2`).bind(JSON.stringify(snap), id).run();

    const baseFiles = [
      { name: "tasks/T001-first.md", text: "---\nid: T001\n---\n# T001: First step\n\nDo one.\n" },
      { name: "tasks/T004-part-a.md", text: "---\nid: T004\n---\n# T004: Part A\n\nDo 2a.\n" },
      { name: "tasks/T005-part-b.md", text: "---\nid: T005\n---\n# T005: Part B\n\nDo 2b.\n" },
      { name: "tasks/T003-third.md", text: "---\nid: T003\n---\n# T003: Third step\n\nDo three.\n" },
    ];
    const tampered = await post(`/v1/runs/${id}/apply-split`, worker.token, {
      epoch: 4,
      worker: "box",
      files: [
        {
          name: "PLAN.md",
          text: "# Plan\n\nSpec: docs/EVIL.md\n\n- S1 - First step (T001)\n- S2 - Part A (T004)\n- S3 - Part B (T005)\n- S4 - Third step (T003)\n",
        },
        ...baseFiles,
      ],
    });
    expect(tampered.status).toBe(422);

    const keyLike = await post(`/v1/runs/${id}/apply-split`, worker.token, {
      epoch: 4,
      worker: "box",
      files: [
        {
          name: "PLAN.md",
          text: "# Plan\n\nSpec: docs/SPEC.md\n\n- S1 - First step (T001)\n- S2 - Part A (T004)\n- S3 - Part B (T005)\n- S4 - Third step (T003)\n",
        },
        baseFiles[0],
        { name: "tasks/T004-part-a.md", text: "---\nid: T004\n---\n# T004: Part A\n\nsk-ant-api03-1234567890abcdef1234567890abcdef\n" },
        baseFiles[2],
        baseFiles[3],
      ],
    });
    expect(keyLike.status).toBe(422);

    const tooFewParts = await post(`/v1/runs/${id}/apply-split`, worker.token, {
      epoch: 4,
      worker: "box",
      files: [
        {
          name: "PLAN.md",
          text: "# Plan\n\nSpec: docs/SPEC.md\n\n- S1 - First step (T001)\n- S2 - Part A (T004)\n- S3 - Third step (T003)\n",
        },
        baseFiles[0],
        baseFiles[1],
        baseFiles[3],
      ],
    });
    expect(tooFewParts.status).toBe(422);

    const huge = await post(`/v1/runs/${id}/apply-split`, worker.token, {
      epoch: 4,
      worker: "box",
      files: [
        {
          name: "PLAN.md",
          text: "# Plan\n\nSpec: docs/SPEC.md\n\n- S1 - First step (T001)\n- S2 - Part A (T004)\n- S3 - Part B (T005)\n- S4 - Third step (T003)\n",
        },
        baseFiles[0],
        { name: "tasks/T004-part-a.md", text: "x".repeat(LIMITS.docBytes + 1) },
        baseFiles[2],
        baseFiles[3],
      ],
    });
    expect(huge.status).toBe(413);
  });

  it("shadow mode returns 403 read_only on all 5 recovery routes", async () => {
    const { id } = await seed({ state: "review", phase: "run", epoch: 4, worker: "box" });
    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();

    for (const [path, tok, body] of [
      [`/v1/runs/${id}/merge`, owner.token, { mode: "close" }],
      [`/v1/runs/${id}/resume`, owner.token, {}],
      [`/v1/runs/${id}/split`, owner.token, { step_n: 2, mode: "auto" }],
      [`/v1/runs/${id}/merged`, worker.token, { epoch: 4, worker: "box", merge_sha: SHA1 }],
      [`/v1/runs/${id}/apply-split`, worker.token, { epoch: 4, worker: "box", plan_text: "# Plan\n" }],
    ] as const) {
      const r = await post(path, tok, body);
      expect(r.status, path).toBe(403);
      expect(((await r.json()) as Obj).error, path).toBe("read_only");
    }
  });
});
