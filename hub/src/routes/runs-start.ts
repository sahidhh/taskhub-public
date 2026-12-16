// POST /v1/tasks/:id/runs: start a run.
// Order: replay by op_id, then the ready check (reads in JS), then the active-run check, then ONE batch.
// The run INSERT is guarded in SQL by the task `rev`, the spec and plan doc revs that were read, and
// "no active run" (no unguarded read-then-write). 0 rows -> 409 conflict, the client retries.
// `loadReady` and `notReady` are shared with the manual move to Ready (column.ts).
import { nowIso, nowMs } from "../clock";
import { errorResponse } from "../errors";
import { NAME_REGEX } from "../generated/schema";
import { parseBundle, planErrorCodes } from "../logic/bundle";
import { parsePlan } from "../logic/plan";
import { readyCheck, type ReadyResult } from "../logic/ready";
import { resolveTriple, type Override } from "../logic/resolve";
import { isValidSpecBranch, isValidSpecPath } from "../logic/validate";
import { json, type Handler } from "../router";
import { ulid } from "../ulid";

type Row = Record<string, unknown>;
const ULID_RX = /^[0-9A-HJKMNP-TV-Z]{26}$/;
const ISO_RX = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/;
const NAME_RX = new RegExp(NAME_REGEX);
const ACTIVE = "'queued','running','needs-input','review'";
// The project record has no repo-plan field, so no project is a repo-plan project.
const REPO_PLAN = false;

/** Test only: runs after the ready data is read and before the guarded batch. Null in production. */
export const startHooks: { afterRead: null | (() => Promise<void>) } = { afterRead: null };

// Same algorithm as the legacy file store slug function.
export function slug(name: string): string {
  const s = name
    .normalize("NFKD")
    .replace(/[^\x00-\x7f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40)
    .replace(/^-+|-+$/g, "");
  return s || "untitled";
}

const parse = <T>(v: unknown, fallback: T): T => {
  if (typeof v !== "string") return fallback;
  try {
    return JSON.parse(v) as T;
  } catch {
    return fallback;
  }
};

/** 422 not_ready: the message lists the reasons; `reasons` and `queued_reason` are extra fields. */
export function notReady(r: ReadyResult): Response {
  return new Response(
    JSON.stringify({
      error: "not_ready",
      message: `Ready check failed: ${r.reasons.join(", ")}.`,
      reasons: r.reasons,
      queued_reason: r.queued_reason,
    }),
    { status: 422, headers: { "content-type": "application/json" } },
  );
}

export type BundlePin = { rev: number; layout: string; spec_path: string | null; sha256: string; steps: ({ n: number; title: string } & Record<string, unknown>)[] };
type DocSnap = { rev: number; updated_by: string | null; text: string };
export type ReadyLoad =
  | { kind: "not_found" }
  | { kind: "forbidden"; field: string }
  | {
      kind: "ok";
      task: Row;
      ready: ReadyResult;
      triple: { runner: string | null; agent: string | null; model: string | null };
      spec: DocSnap | null;
      plan: DocSnap | null;
      bundle: BundlePin | null;
      project: Row | null;
      checkNames: string[];
    };

/** Read the task, project, docs and blockers, resolve the triple, run the pure ready check. */
export async function loadReady(
  db: D1Database,
  taskId: string,
  scope: string,
  override: Override | null,
): Promise<ReadyLoad> {
  const task = await db.prepare(`SELECT * FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(taskId).first<Row>();
  if (!task) return { kind: "not_found" };
  const blockedBy = parse<string[]>(task.blocked_by, []);
  const explicitChecks = task.checks === null || task.checks === undefined ? null : parse<string[] | null>(task.checks, null);
  const [p, d, b, ph, pf] = await db.batch([
    db.prepare(`SELECT * FROM projects WHERE id = ?1`).bind(task.project ?? null),
    db
      .prepare(`SELECT kind, rev, text, updated_by FROM task_docs WHERE task_id = ?1 AND name = '' AND kind IN ('spec','plan')`)
      .bind(taskId),
    db
      .prepare(`SELECT id, status, code FROM tasks WHERE deleted_at IS NULL AND id IN (SELECT value FROM json_each(?1))`)
      .bind(JSON.stringify(blockedBy)),
    db.prepare(`SELECT rev, layout, spec_path, manifest, sha256, total_bytes FROM plan_bundles WHERE task_id = ?1`).bind(taskId),
    db
      .prepare(
        `SELECT d.name, d.text FROM task_docs d JOIN plan_bundles p ON p.task_id = d.task_id AND p.rev = d.rev
          WHERE d.task_id = ?1 AND d.kind = 'plan' AND d.name <> ''`,
      )
      .bind(taskId),
  ]);
  const head = (ph.results[0] as Row | undefined) ?? null;
  const pinSteps = head ? parse<{ steps: BundlePin["steps"] }>(head.manifest, { steps: [] }).steps : [];
  const bundle: BundlePin | null = head
    ? {
        rev: head.rev as number,
        layout: head.layout as string,
        spec_path: (head.spec_path as string | null) ?? null,
        sha256: head.sha256 as string,
        steps: pinSteps,
      }
    : null;
  const project = (p.results[0] as Row | undefined) ?? null;
  const projChecks = parse<Record<string, unknown> | null>(project?.checks, null);
  const checkNames = explicitChecks ?? (projChecks ? Object.keys(projChecks).sort() : []);
  const docs: Record<string, DocSnap> = {};
  for (const r of d.results as Row[]) {
    docs[r.kind as string] = {
      rev: r.rev as number,
      updated_by: (r.updated_by as string | null) ?? null,
      text: (r.text as string) ?? "",
    };
  }
  const blockers: Record<string, { status: string | null; code: number | null } | null> = {};
  for (const id of blockedBy) blockers[id] = null;
  for (const r of b.results as Row[]) {
    blockers[r.id as string] = { status: (r.status as string | null) ?? null, code: (r.code as number | null) ?? null };
  }

  const runnerConfig = project
    ? parse<Record<string, { agent?: string | null; model?: string | null }> | null>(project.runner_config, null)
    : null;
  const resolved = resolveTriple(
    {
      runner: (task.runner as string | null) ?? null,
      agent: (task.agent as string | null) ?? null,
      model: (task.model as string | null) ?? null,
    },
    project ? { default_runner: (project.default_runner as string | null) ?? null, runner_config: runnerConfig } : null,
    override,
    scope,
  );
  if (!resolved.ok && resolved.error === "forbidden") return { kind: "forbidden", field: resolved.field };
  // An invalid triple still gets a ready check, so the caller sees the reason codes.
  const triple = resolved.ok
    ? resolved.triple
    : {
        runner: override?.runner ?? (task.runner as string | null) ?? (project?.default_runner as string | null) ?? null,
        agent: override?.agent ?? (task.agent as string | null) ?? null,
        model: override?.model ?? (task.model as string | null) ?? null,
      };

  // The hub parses the stored files itself (rule 4): spec.md text and the plan parse errors.
  const bundleFiles = (pf.results as Row[]).map((r) => ({ name: r.name as string, text: (r.text as string) ?? "" }));
  const parsedBundle = head ? parseBundle(head.layout as "tier2" | "tier3", bundleFiles, (head.spec_path as string | null) ?? null) : null;
  const ready = readyCheck({
    task: {
      name: (task.name as string | null) ?? null,
      delegate: task.delegate === null || task.delegate === undefined ? null : true,
      project: (task.project as string | null) ?? null,
      private: task.private !== 0 && task.private !== null && task.private !== undefined,
      done_when: (task.done_when as string | null) ?? null,
      body: (task.body as string | null) ?? null,
      checks: checkNames,
      blocked_by: blockedBy,
    },
    project: project
      ? {
          repo: (project.repo as string | null) ?? null,
          checks: parse<Record<string, string>>(project.checks, {}),
          repo_plan: REPO_PLAN,
        }
      : null,
    triple,
    spec: docs.spec?.text ?? null,
    plan: docs.plan?.text ?? null,
    blockers,
    bundle: head
      ? {
          layout: head.layout as string,
          spec_path: (head.spec_path as string | null) ?? null,
          spec_text: bundleFiles.find((f) => f.name === "spec.md")?.text ?? null,
          steps_error: parsedBundle && parsedBundle.manifest === null ? planErrorCodes(parsedBundle.errors) : null,
          step_count: pinSteps.length,
          total_bytes: head.total_bytes as number,
          texts: bundleFiles.map((f) => f.text),
        }
      : null,
  });
  return { kind: "ok", task, ready, triple, spec: docs.spec ?? null, plan: docs.plan ?? null, bundle, project, checkNames };
}

const RUN_COLS =
  "id, task_id, op_id, state, phase, result, runner, agent, model, project, attempt, lost, epoch, worker, lease_until, beat_at, progress_at, attempt_started, started_at, ended_at, run_at, snapshot, started, queued_at, mode, timeout_min, stale_min, day_cap, refused_by, branch, pr_url, fix_rounds, answer, reason";

async function readRun(db: D1Database, opId: string): Promise<Row | null> {
  const r = await db.prepare(`SELECT ${RUN_COLS} FROM runs WHERE op_id = ?1`).bind(opId).first<Row>();
  if (!r) return null;
  const c = await db
    .prepare(`SELECT n, title, state, "commit", epoch, at FROM checkpoints WHERE run_id = ?1 ORDER BY n`)
    .bind(r.id)
    .all<Row>();
  return { ...r, snapshot: parse(r.snapshot, null), refused_by: parse(r.refused_by, []), checkpoints: c.results };
}

/** Preflight: if at least one worker has reported its projects, verify `project` is onboarded on at least one. */
export async function checkWorkerProject(db: D1Database, project: string | null): Promise<Response | null> {
  if (!project) return null;
  const { results } = await db
    .prepare(`SELECT projects FROM devices WHERE scope = 'worker' AND revoked_at IS NULL AND projects IS NOT NULL`)
    .all<{ projects: string }>();
  if (results.length === 0) return null;
  const supported = results.some((r) => parse<string[]>(r.projects, []).includes(project));
  if (supported) return null;
  return errorResponse(
    "rejected",
    `Project "${project}" is not onboarded on any worker. Run: th project onboard ${project}`,
  );
}

const startRun: Handler = async ({ request, env, params, principal }) => {
  let b: Row | null = null;
  try {
    const v = await request.json();
    if (v !== null && typeof v === "object" && !Array.isArray(v)) b = v as Row;
  } catch {
    b = null;
  }
  if (!b) return errorResponse("rejected", "Body must be a JSON object {op_id, run_at?, runner?, agent?, model?}.");
  if (typeof b.op_id !== "string" || !ULID_RX.test(b.op_id)) return errorResponse("rejected", "op_id must be a ULID.");
  let runAt: number | null = null;
  if (b.run_at !== undefined && b.run_at !== null) {
    const ms = typeof b.run_at === "string" && ISO_RX.test(b.run_at) ? Date.parse(b.run_at) : NaN;
    if (!Number.isFinite(ms)) return errorResponse("rejected", "run_at must be an ISO 8601 time with a zone.");
    runAt = ms;
  }
  const override: Override = {};
  for (const f of ["runner", "agent", "model"] as const) {
    const v = b[f];
    if (v === undefined || v === null) continue;
    if (typeof v !== "string" || !NAME_RX.test(v)) return errorResponse("rejected", `${f} must match ${NAME_REGEX}.`);
    override[f] = v;
  }

  const db = env.DB;
  const opId = b.op_id;
  // 1. Replay: an op_id that already made a run returns that run, before any check.
  const first = await readRun(db, opId);
  if (first) {
    if (first.task_id !== params.id) return errorResponse("conflict", "op_id belongs to a run of another task.");
    return json({ run: first });
  }

  // 2. Ready check (reads in JS).
  const load = await loadReady(db, params.id, principal!.scope, override);
  if (load.kind === "not_found") return errorResponse("not_found", "No such task.");
  if (load.kind === "forbidden") return errorResponse("forbidden", `This token's scope may not override ${load.field}.`);
  if (!load.ready.ok) return notReady(load.ready);
  const { task, triple, spec, plan, project, checkNames } = load;
  if (task.code === null || task.code === undefined) {
    return errorResponse("rejected", "The task has no code yet. Wait for the hub to assign it.");
  }
  const specBranch = (task.spec_branch as string | null) ?? null;
  if (specBranch !== null && !isValidSpecBranch(specBranch)) return errorResponse("rejected", "The task spec_branch is not a valid spec branch name.");
  const taskSpecPath = (task.spec_path as string | null) ?? null;
  if (taskSpecPath !== null && !isValidSpecPath(taskSpecPath)) return errorResponse("rejected", "The task spec_path is not a valid spec path.");
  const bundleSpecPath = load.bundle?.spec_path ?? null;
  if (taskSpecPath !== null && bundleSpecPath !== null && taskSpecPath !== bundleSpecPath) {
    return errorResponse("rejected", "The task spec_path and the plan bundle spec_path differ.");
  }
  const workerErr = await checkWorkerProject(db, (task.project as string | null) ?? null);
  if (workerErr) return workerErr;

  // 3. Active run. The batch guard repeats this check in SQL.
  const active = await db
    .prepare(`SELECT 1 AS x FROM runs WHERE task_id = ?1 AND state IN (${ACTIVE}) LIMIT 1`)
    .bind(params.id)
    .first();
  if (active) return errorResponse("conflict", "The task already has an active run. Cancel it, or accept or reject it, first.");

  if (startHooks.afterRead) await startHooks.afterRead();

  // 4. Snapshot, checkpoints, branch.
  const hasPlan = plan !== null && plan.text.trim() !== "";
  const steps = load.bundle ? load.bundle.steps : hasPlan ? parsePlan(plan.text).steps : [];
  const snapshot = {
    // A bundle with spec.md or spec_path may have no spec doc.
    spec: spec ? { rev: spec.rev, updated_by: spec.updated_by, text: spec.text } : null,
    plan: load.bundle
      ? { bundle: load.bundle }
      : hasPlan
        ? { rev: plan.rev, updated_by: plan.updated_by, text: plan.text }
        : { repo_plan: true },
    checks: checkNames,
    spec_branch: specBranch,
    base_branch: specBranch,
    spec_path: taskSpecPath ?? bundleSpecPath,
  };
  const limits = parse<Record<string, number> | null>(project?.limits, null);
  const dayCap = typeof limits?.runs_per_day === "number" ? limits.runs_per_day : null;
  const runId = ulid();
  const branch = `impl/${task.code}-${slug((task.name as string | null) ?? "")}`;

  const binds: unknown[] = [
    runId, //                    ?1
    opId, //                     ?2
    triple.runner, //            ?3
    triple.agent, //             ?4
    triple.model, //             ?5
    runAt, //                    ?6
    JSON.stringify(snapshot), // ?7
    nowMs(), //                  ?8
    dayCap, //                   ?9
    branch, //                   ?10
    load.ready.queued_reason, // ?11
    params.id, //                ?12
    task.rev, //                 ?13
    spec?.rev ?? null, //        ?14
    plan?.rev ?? null, //        ?15
    principal!.id, //            ?16
    nowIso(), //                 ?17
    JSON.stringify(steps), //    ?18
    load.bundle?.rev ?? null, // ?19
  ];
  // D1 wants exactly as many values as the highest ?N in the statement.
  const prep = (sql: string) => {
    const max = Math.max(...[...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])));
    return db.prepare(sql).bind(...binds.slice(0, max));
  };
  // The run row exists with this batch's fresh id only when the guarded INSERT took a row.
  const mine = `EXISTS (SELECT 1 FROM runs WHERE id = ?1)`;
  await db.batch([
    prep(
      `INSERT INTO runs(id, task_id, op_id, state, runner, agent, model, project, attempt, lost, epoch, run_at, snapshot,
                        started, queued_at, day_cap, refused_by, branch, reason, fix_rounds)
       SELECT ?1, t.id, ?2, 'queued', ?3, ?4, ?5, t.project, 0, 0, 0, ?6, ?7, 0, ?8, ?9, '[]', ?10, ?11, 0
         FROM tasks t
        WHERE t.id = ?12 AND t.rev = ?13 AND t.deleted_at IS NULL
          AND (SELECT rev FROM task_docs WHERE task_id = t.id AND kind = 'spec' AND name = '') IS ?14
          AND (SELECT rev FROM task_docs WHERE task_id = t.id AND kind = 'plan' AND name = '') IS ?15
          AND (SELECT rev FROM plan_bundles WHERE task_id = t.id) IS ?19
          AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.task_id = t.id AND r.state IN (${ACTIVE}))
       ON CONFLICT(op_id) DO NOTHING`,
    ),
    prep(
      `INSERT INTO checkpoints(run_id, n, title, state, "commit", epoch, at)
       SELECT ?1, json_extract(value, '$.n'), json_extract(value, '$.title'), 'pending', NULL, 0, NULL
         FROM json_each(?18) WHERE ${mine}`,
    ),
    prep(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'run', ?1, 'create', NULL, 'queued', ?16, ?2, NULL, ?17 WHERE ${mine}`,
    ),
    prep(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'run', ?16, NULL, NULL, ?17
         FROM tasks WHERE id = ?12 AND rev = ?13 AND ${mine}`,
    ),
    prep(`UPDATE tasks SET "column" = 'run', rev = rev + 1, updated = ?17 WHERE id = ?12 AND rev = ?13 AND ${mine}`),
  ]);

  // 5. Final SELECT by op_id. A hit made by a parallel replay is the same run. No row = a guard failed.
  const run = await readRun(db, opId);
  if (!run) return errorResponse("conflict", "The task changed while the run started, or it has an active run. Read it and retry.");
  if (run.task_id !== params.id) return errorResponse("conflict", "op_id belongs to a run of another task.");
  return json({ run });
};

export const runsStartHandlers: Record<string, Handler> = {
  "POST /v1/tasks/:id/runs": startRun,
};
