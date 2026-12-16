// POST /v1/tasks/:id/plan-gen: ask the worker to generate a plan bundle from a pushed spec branch (spec-branch-plan).
// Every request guard runs here, before any write. A rejected guard is 422 `rejected` with `current.reason`.
import { errorResponse } from "../errors";
import { KEY_LIKE_REGEX, LIMITS, PLAN_LAYOUTS } from "../generated/schema";
import { type BundleFile, type BundleManifest } from "../logic/bundle";
import { readyCheck } from "../logic/ready";
import { resolveTriple, type Override } from "../logic/resolve";
import { canMove, type RunState } from "../logic/states";
import { alertOnce } from "../runs/outcome";
import { fenceFailure, fenceWhere, parseFenceBody } from "../runs/fence";
import { isValidSpecBranch, isValidSpecPath } from "../logic/validate";
import { nowIso, nowMs } from "../clock";
import { json, type Handler } from "../router";
import { ulid } from "../ulid";
import { isBundleFiles, MAX_BODY, readBounded, sha256, validateBundle } from "./plan-bundle";
import { checkWorkerProject } from "./runs-start";

type Row = Record<string, unknown>;
const ULID_RX = /^[0-9A-HJKMNP-TV-Z]{26}$/;
const KEY_RX = new RegExp(KEY_LIKE_REGEX);
const enc = new TextEncoder();
const ACTIVE = "'queued','running','needs-input','review'";

/** Test only: runs after the guards are read and before the guarded batch. Null in production. */
export const planGenHooks: { afterRead: null | (() => Promise<void>) } = { afterRead: null };

const reject = (reason: string, message: string) => errorResponse("rejected", message, { reason });
const blank = (v: unknown) => typeof v !== "string" || v.trim() === "";

const parse = <T>(v: unknown, fallback: T): T => {
  if (typeof v !== "string") return fallback;
  try {
    return JSON.parse(v) as T;
  } catch {
    return fallback;
  }
};

async function readRun(db: D1Database, opId: string): Promise<Row | null> {
  const r = await db.prepare(`SELECT * FROM runs WHERE op_id = ?1`).bind(opId).first<Row>();
  if (!r) return null;
  const cps = await db
    .prepare(`SELECT n, title, state, "commit", epoch, at FROM checkpoints WHERE run_id = ?1 ORDER BY n`)
    .bind(r.id)
    .all<Row>();
  return { ...r, snapshot: parse(r.snapshot, null), refused_by: parse(r.refused_by, []), checkpoints: cps.results };
}

const planGen: Handler = async ({ request, env, params, principal }) => {
  let b: Row | null = null;
  try {
    const v = await request.json();
    if (v !== null && typeof v === "object" && !Array.isArray(v)) b = v as Row;
  } catch {
    b = null;
  }
  if (!b) return errorResponse("rejected", "Body must be a JSON object {op_id, tier, runner?, agent?, model?, hint?}.");
  if (typeof b.op_id !== "string" || !ULID_RX.test(b.op_id)) return errorResponse("rejected", "op_id must be a ULID.");

  const hint = b.hint ?? null;
  if (hint !== null) {
    if (typeof hint !== "string" || hint.trim() === "") return reject("bad_hint", "hint must be a non-blank string or null.");
    if (enc.encode(hint).length > LIMITS.textBytes) return errorResponse("too_large", `A hint is at most ${LIMITS.textBytes} bytes.`);
  }
  const override: Override = {};
  for (const f of ["runner", "agent", "model"] as const) {
    const v = b[f];
    if (v === undefined || v === null) continue;
    if (typeof v !== "string") return reject(`bad_${f}`, `${f} must be a string or null.`);
    override[f] = v;
  }

  const db = env.DB;
  const first = await readRun(db, b.op_id);
  if (first) {
    if (first.task_id !== params.id) return errorResponse("conflict", "op_id belongs to a run of another task.");
    const live = await db.prepare(`SELECT 1 AS x FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(params.id).first();
    if (!live) return errorResponse("not_found", "No such task.");
    return json({ run: first });
  }
  const task = await db.prepare(`SELECT * FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(params.id).first<Row>();
  if (!task) return errorResponse("not_found", "No such task.");

  if (task.delegate !== 1) return reject("not_delegated", "The task is not delegated.");
  if (task.project === null || task.project === undefined) return reject("no_project", "The task has no project.");
  const project = await db.prepare(`SELECT * FROM projects WHERE id = ?1`).bind(task.project).first<Row>();
  if (!project) return reject("project_missing", `Project "${task.project}" does not exist.`);
  if (blank(project.repo)) return reject("no_repo", "The project has no repo.");
  const resolved = resolveTriple(
    {
      runner: (task.runner as string | null) ?? null,
      agent: (task.agent as string | null) ?? null,
      model: (task.model as string | null) ?? null,
    },
    {
      default_runner: (project.default_runner as string | null) ?? null,
      runner_config: parse(project.runner_config, null),
    },
    override,
    principal!.scope,
  );
  if (!resolved.ok && resolved.error === "forbidden") {
    return errorResponse("forbidden", `This token's scope may not override ${resolved.field}.`);
  }
  if (task.private === 1) return reject("private_task", "A private task cannot run.");
  if (task.code === null || task.code === undefined) return reject("no_code", "The task has no code yet. Wait for the hub to assign it.");
  if (task.column === "done") return reject("task_done", "The task is done.");
  const workerErr = await checkWorkerProject(db, task.project as string);
  if (workerErr) {
    const { message } = (await workerErr.json()) as { message: string };
    return reject("unonboarded_project", message);
  }

  if (typeof b.tier !== "string" || !(PLAN_LAYOUTS as readonly string[]).includes(b.tier)) {
    return reject("bad_tier", `tier must be one of ${PLAN_LAYOUTS.join(", ")}.`);
  }
  if (task.spec_branch === null || task.spec_branch === undefined) {
    return reject("missing_spec_branch", "The task has no spec_branch. Run: th spec link <task>");
  }
  if (!isValidSpecBranch(task.spec_branch)) return reject("bad_spec_branch", "spec_branch is not a valid spec branch name.");
  if (task.spec_path !== null && task.spec_path !== undefined && !isValidSpecPath(task.spec_path)) {
    return reject("bad_spec_path", "spec_path is not a valid path.");
  }

  const { results: docs } = await db
    .prepare(`SELECT kind, text FROM task_docs WHERE task_id = ?1 AND name = '' AND kind IN ('spec','plan')`)
    .bind(params.id)
    .all<{ kind: string; text: string | null }>();
  for (const kind of ["spec", "plan"]) {
    if (docs.some((d) => d.kind === kind && !blank(d.text))) {
      return reject(`${kind}_conflict`, `The task already has a ${kind} doc. Clear it first.`);
    }
  }

  if (hint !== null && KEY_RX.test(hint as string)) return reject("key_like", "hint looks like a secret.");
  if (!resolved.ok) return reject(`bad_${resolved.field}`, `${resolved.field} is not valid.`);

  const active = await db
    .prepare(`SELECT 1 AS x FROM runs WHERE task_id = ?1 AND state IN (${ACTIVE}) LIMIT 1`)
    .bind(params.id)
    .first();
  if (active) return errorResponse("conflict", "The task already has an active run. Cancel it, or accept or reject it, first.");

  const bundle = await db.prepare(`SELECT rev FROM plan_bundles WHERE task_id = ?1`).bind(params.id).first<{ rev: number }>();
  const baseRev = bundle?.rev ?? 0;
  if (planGenHooks.afterRead) await planGenHooks.afterRead();

  const limits = parse<Record<string, number> | null>(project.limits, null);
  const dayCap = typeof limits?.runs_per_day === "number" ? limits.runs_per_day : null;
  const snapshot = {
    plan_gen: { tier: b.tier, spec_branch: task.spec_branch, spec_path: task.spec_path ?? null, base_rev: baseRev, hint },
    checks: [],
  };
  const { triple } = resolved;
  const runId = ulid();
  const at = nowIso();
  const mine = `EXISTS (SELECT 1 FROM runs WHERE id = ?1)`;
  await db.batch([
    db
      .prepare(
        `INSERT INTO runs(id, task_id, op_id, state, phase, runner, agent, model, project, attempt, lost, epoch, snapshot,
                          started, queued_at, day_cap, refused_by, branch, fix_rounds)
         SELECT ?1, t.id, ?2, 'queued', 'plan', ?3, ?4, ?5, t.project, 0, 0, 0, ?6, 0, ?7, ?8, '[]', NULL, 0
           FROM tasks t
          WHERE t.id = ?9 AND t.rev = ?10 AND t.deleted_at IS NULL
            AND (SELECT rev FROM plan_bundles WHERE task_id = t.id) IS ?11
            AND NOT EXISTS (SELECT 1 FROM task_docs d WHERE d.task_id = t.id AND d.name = '' AND d.kind IN ('spec','plan')
                              AND trim(COALESCE(d.text, ''), ' ' || char(9) || char(10) || char(13)) <> '')
            AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.task_id = t.id AND r.state IN (${ACTIVE}))
         ON CONFLICT(op_id) DO NOTHING`,
      )
      .bind(runId, b.op_id, triple.runner, triple.agent, triple.model, JSON.stringify(snapshot), nowMs(), dayCap, params.id, task.rev, baseRev === 0 ? null : baseRev),
    db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'run', ?1, 'create', NULL, 'queued', ?2, ?3, NULL, ?4 WHERE ${mine}`,
      )
      .bind(runId, principal!.id, b.op_id, at),
    db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'column', "column", 'run', ?2, NULL, NULL, ?3
           FROM tasks WHERE id = ?4 AND rev = ?5 AND ${mine}`,
      )
      .bind(runId, principal!.id, at, params.id, task.rev),
    db
      .prepare(`UPDATE tasks SET "column" = 'run', rev = rev + 1, updated = ?2 WHERE id = ?3 AND rev = ?4 AND ${mine}`)
      .bind(runId, at, params.id, task.rev),
  ]);

  const run = await readRun(db, b.op_id);
  if (!run) return errorResponse("conflict", "The task changed while the plan run started, or it has an active run. Read it and retry.");
  if (run.task_id !== params.id) return errorResponse("conflict", "op_id belongs to a run of another task.");
  return json({ run });
};

/** The column a task takes after a plan run: `ready` when the ready check passes on the incoming bundle, else `plan`. */
async function computedColumn(db: D1Database, task: Row, project: Row | null, files: BundleFile[], manifest: BundleManifest): Promise<"ready" | "plan"> {
  const blockedBy = parse<string[]>(task.blocked_by, []);
  const { results } = await db
    .prepare(`SELECT id, status, code FROM tasks WHERE deleted_at IS NULL AND id IN (SELECT value FROM json_each(?1))`)
    .bind(JSON.stringify(blockedBy))
    .all<Row>();
  const blockers: Record<string, { status: string | null; code: number | null } | null> = {};
  for (const id of blockedBy) blockers[id] = null;
  for (const r of results) blockers[r.id as string] = { status: (r.status as string | null) ?? null, code: (r.code as number | null) ?? null };
  const projChecks = parse<Record<string, string> | null>(project?.checks, null);
  const explicit = task.checks === null || task.checks === undefined ? null : parse<string[] | null>(task.checks, null);
  const triple = resolveTriple(
    { runner: (task.runner as string | null) ?? null, agent: (task.agent as string | null) ?? null, model: (task.model as string | null) ?? null },
    project ? { default_runner: (project.default_runner as string | null) ?? null, runner_config: parse(project.runner_config, null) } : null,
    null,
    "owner",
  );
  const ready = readyCheck({
    task: {
      name: (task.name as string | null) ?? null,
      delegate: task.delegate === null || task.delegate === undefined ? null : true,
      project: (task.project as string | null) ?? null,
      private: task.private !== 0 && task.private !== null && task.private !== undefined,
      done_when: (task.done_when as string | null) ?? null,
      body: (task.body as string | null) ?? null,
      checks: explicit ?? (projChecks ? Object.keys(projChecks).sort() : []),
      blocked_by: blockedBy,
    },
    project: project ? { repo: (project.repo as string | null) ?? null, checks: projChecks ?? {}, repo_plan: false } : null,
    triple: triple.ok ? triple.triple : { runner: null, agent: null, model: null },
    spec: null,
    plan: null,
    blockers,
    bundle: {
      layout: manifest.layout,
      spec_path: manifest.spec_path,
      spec_text: files.find((f) => f.name === "spec.md")?.text ?? null,
      steps_error: null,
      step_count: manifest.steps.length,
      total_bytes: files.reduce((n, f) => n + enc.encode(f.text).length, 0),
      texts: files.map((f) => f.text),
    },
  });
  return ready.ok ? "ready" : "plan";
}

/** A retry of an applied plan run: the same reply on the same bundle hash, 409 on another. null = this run is not an applied plan run. */
async function appliedReply(db: D1Database, runId: string, epoch: number, worker: string | null, hash: string): Promise<Response | null> {
  const row = await db
    .prepare(
      `SELECT p.rev, p.layout, p.spec_path, p.manifest, p.sha256, t."column" AS col
         FROM runs r JOIN plan_bundles p ON p.task_id = r.task_id JOIN tasks t ON t.id = r.task_id
        WHERE r.id = ?1 AND r.epoch = ?2 AND (?3 IS NULL OR r.worker = ?3) AND r.state = 'done' AND r.phase = 'plan'
          AND EXISTS (SELECT 1 FROM run_events e WHERE e.run_id = r.id AND e.kind = 'state' AND e.text LIKE 'plan_applied:%')`,
    )
    .bind(runId, epoch, worker)
    .first<Row>();
  if (!row) return null;
  if (row.sha256 !== hash) return errorResponse("conflict", "The run already applied another bundle.");
  const steps = parse<{ steps: unknown[] }>(row.manifest, { steps: [] }).steps.length;
  return json({ state: "done", rev: row.rev, layout: row.layout, spec_path: row.spec_path, step_count: steps, task_column: row.col });
}

/** POST /v1/runs/:id/apply-plan {epoch, worker, layout, spec_path, files}: fence, validate, then one guarded batch that stores the bundle and finishes the run. */
const applyPlan: Handler = async ({ request, env, params, principal }) => {
  const raw = await readBounded(request);
  if (raw === null) return errorResponse("too_large", `The request body is over the read cap of ${MAX_BODY} bytes.`);
  const fence = await parseFenceBody(new Request(request.url, { method: "POST", body: raw }));
  if (fence instanceof Response) return fence;
  const db = env.DB;
  const run = await db
    .prepare(`SELECT task_id, state, phase, snapshot FROM runs WHERE ${fenceWhere(true)}`)
    .bind(params.id, fence.epoch, fence.worker)
    .first<{ task_id: string; state: string; phase: string; snapshot: string | null }>();
  if (!run) {
    if (isBundleFiles(fence.rest.files)) {
      const retry = await appliedReply(db, params.id, fence.epoch, fence.worker, await sha256(fence.rest.files));
      if (retry) return retry;
    }
    return fenceFailure(db, params.id, fence.epoch, fence.worker);
  }
  if (run.phase !== "plan") return errorResponse("conflict", `Not allowed during ${run.phase} phase.`);
  if (!canMove(run.state as RunState, "done", "apply_plan")) return errorResponse("conflict", `A ${run.state} run cannot apply a plan.`);

  const { layout, spec_path: specPath, files } = fence.rest;
  const pinned = parse<{ plan_gen?: { tier?: string; spec_path?: string | null; base_rev?: number } } | null>(run.snapshot, null)?.plan_gen;
  if (typeof layout !== "string" || !(PLAN_LAYOUTS as readonly string[]).includes(layout)) {
    return reject("bad_tier", `layout must be one of ${PLAN_LAYOUTS.join(", ")}.`);
  }
  if (layout !== pinned?.tier) return reject("layout_mismatch", "layout is not the tier of this plan run.");
  if (!isValidSpecPath(specPath)) return reject("bad_spec_path", "spec_path must be a valid relative path.");
  if (pinned.spec_path != null && specPath !== pinned.spec_path) return reject("spec_path_mismatch", "spec_path is not the pinned spec path of this plan run.");
  if (!isBundleFiles(files)) return errorResponse("rejected", "files must be a list of {name, text}.");
  const manifest = await validateBundle(db, layout as (typeof PLAN_LAYOUTS)[number], files, specPath as string);
  if (manifest instanceof Response) return manifest;

  const taskId = run.task_id;
  const task = await db.prepare(`SELECT * FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(taskId).first<Row>();
  if (!task) return errorResponse("not_found", "No such task.");
  const project = task.project === null || task.project === undefined ? null : await db.prepare(`SELECT * FROM projects WHERE id = ?1`).bind(task.project).first<Row>();
  const { results: legacy } = await db
    .prepare(`SELECT kind, text FROM task_docs WHERE task_id = ?1 AND name = '' AND kind IN ('spec','plan')`)
    .bind(taskId)
    .all<{ kind: string; text: string | null }>();
  for (const kind of ["spec", "plan"]) {
    if (legacy.some((d) => d.kind === kind && !blank(d.text))) return reject(`${kind}_conflict`, `The task already has a ${kind} doc. Clear it first.`);
  }
  const column = await computedColumn(db, task, project, files, manifest);
  const hash = await sha256(files);
  if (planGenHooks.afterRead) await planGenHooks.afterRead();

  const baseRev = pinned.base_rev ?? 0;
  const rev = baseRev + 1;
  const now = nowIso();
  const at = nowMs();
  const steps = manifest.steps.length;
  const total = files.reduce((n, f) => n + enc.encode(f.text).length, 0);
  // ?1 run, ?2 epoch, ?3 worker, ?4 task, ?5 pinned base rev (NULL for 0), ?6 now, ?7 now ms, ?8 actor, ?9 new rev, ?10 task rev read,
  // ?11 computed column, ?12 bundle sha, ?13 step count
  const base: unknown[] = [params.id, fence.epoch, fence.worker, taskId, baseRev === 0 ? null : baseRev, now, at, principal!.id, rev, task.rev, column, hash, steps];
  // D1 needs exactly as many bindings as the highest ?N in a statement.
  const p = (sql: string, ...extra: unknown[]) => {
    const top = Math.max(...[...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])));
    return db.prepare(sql).bind(...[...base, ...extra].slice(0, top));
  };
  const RUN = `EXISTS (SELECT 1 FROM runs WHERE ${fenceWhere(true)} AND phase = 'plan')`;
  const BEFORE = `${RUN}
    AND EXISTS (SELECT 1 FROM tasks WHERE id = ?4 AND deleted_at IS NULL)
    AND (SELECT rev FROM plan_bundles WHERE task_id = ?4) IS ?5
    AND NOT EXISTS (SELECT 1 FROM task_docs d WHERE d.task_id = ?4 AND d.name = '' AND d.kind IN ('spec','plan')
                      AND trim(COALESCE(d.text, ''), ' ' || char(9) || char(10) || char(13)) <> '')`;
  const STORED = `EXISTS (SELECT 1 FROM plan_bundles WHERE task_id = ?4 AND rev = ?9 AND sha256 = ?12 AND pushed_at = ?6 AND pushed_by = ?8)`;
  const APPLIED = `${RUN} AND ${STORED}`;
  const DONE = `${STORED} AND EXISTS (SELECT 1 FROM runs WHERE id = ?1 AND epoch = ?2 AND (?3 IS NULL OR worker = ?3) AND state = 'done' AND phase = 'plan' AND ended_at = ?7)`;
  const moved = `id = ?4 AND deleted_at IS NULL AND "column" = 'run' AND ${DONE}`;
  const target = `CASE WHEN rev = ?10 THEN ?11 ELSE 'plan' END`;
  const preStmts: D1PreparedStatement[] = [
    p(`DELETE FROM task_docs WHERE task_id = ?4 AND kind = 'plan' AND name <> '' AND ${BEFORE}`),
    ...files.map((f) =>
      p(
        `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by, agent_draft)
         SELECT ?4, 'plan', ?14, ?9, ?15, ?16, ?6, ?8, 0 WHERE ${BEFORE}`,
        f.name,
        f.text,
        enc.encode(f.text).length,
      ),
    ),
    p(
      `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by)
       SELECT ?4, ?9, ?14, ?15, ?16, ?17, ?12, ?6, ?8 WHERE ${BEFORE}
       ON CONFLICT(task_id) DO UPDATE SET rev = excluded.rev, layout = excluded.layout, spec_path = excluded.spec_path,
         manifest = excluded.manifest, total_bytes = excluded.total_bytes, sha256 = excluded.sha256,
         pushed_at = excluded.pushed_at, pushed_by = excluded.pushed_by`,
      manifest.layout,
      manifest.spec_path,
      JSON.stringify(manifest),
      total,
    ),
    p(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'doc', ?4, 'plan-bundle', NULL, CAST(CAST(?9 AS INTEGER) AS TEXT), ?8, NULL, NULL, ?6 WHERE ${APPLIED}`,
    ),
    p(
      `INSERT INTO run_events(run_id, epoch, kind, text, at)
       SELECT ?1, ?2, 'state', 'plan_applied: rev ' || CAST(?9 AS INTEGER) || ', ' || CAST(?13 AS INTEGER) || ' steps', ?7 WHERE ${APPLIED}`,
    ),
  ];
  const UPDATE_RUN_IDX = preStmts.length;
  const stmts: D1PreparedStatement[] = [
    ...preStmts,
    p(
      `UPDATE runs SET state = 'done', result = 'done', reason = 'plan applied (rev ' || CAST(?9 AS INTEGER) || ')',
              ended_at = ?7, lease_until = NULL, run_token_hash = NULL, progress_at = ?7
        WHERE ${fenceWhere(true)} AND phase = 'plan' AND ${STORED}
        RETURNING id`,
    ),
    p(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", ${target}, ?8, NULL, NULL, ?6 FROM tasks WHERE ${moved}`,
    ),
    p(`UPDATE tasks SET "column" = ${target}, rev = rev + 1, updated = ?6 WHERE ${moved}`),
  ];
  const res = await db.batch(stmts);
  if (!(res[UPDATE_RUN_IDX].results as Row[])[0]) {
    const retry = await appliedReply(db, params.id, fence.epoch, fence.worker, hash);
    if (retry) return retry;
    const cur = await db.prepare(`SELECT 1 AS x FROM runs WHERE ${fenceWhere(true)}`).bind(params.id, fence.epoch, fence.worker).first();
    if (!cur) return fenceFailure(db, params.id, fence.epoch, fence.worker);
    const live = await db.prepare(`SELECT 1 AS x FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(taskId).first();
    if (!live) return errorResponse("not_found", "No such task.");
    return errorResponse("conflict", "The bundle, a doc or the run changed while the plan applied. Read the task and run it again.");
  }
  const after = await db.prepare(`SELECT code, "column" FROM tasks WHERE id = ?1`).bind(taskId).first<{ code: number | null; column: string }>();
  await alertOnce(
    env,
    "tasks",
    params.id,
    "plan_applied",
    `#${after?.code ?? "?"} plan ${column === "ready" ? "ready" : "needs review"}`,
    `Plan rev ${rev}, ${steps} steps. Task is in ${after?.column ?? column}.`,
  );
  return json({ state: "done", rev, layout: manifest.layout, spec_path: manifest.spec_path, step_count: steps, task_column: after?.column ?? column });
};

export const planGenHandlers: Record<string, Handler> = {
  "POST /v1/tasks/:id/plan-gen": planGen,
  "POST /v1/runs/:id/apply-plan": applyPlan,
};
