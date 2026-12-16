// Fenced worker recovery completion endpoints:
// POST /v1/runs/:id/merged and POST /v1/runs/:id/apply-split. Scopes: worker.
import { nowIso, nowMs } from "../clock";
import { errorResponse } from "../errors";
import { KEY_LIKE_NAME_REGEX, KEY_LIKE_REGEX, LIMITS } from "../generated/schema";
import { isBundleName, parseBundle, type BundleFile } from "../logic/bundle";
import { parsePlan } from "../logic/plan";
import {
  buildSplitCheckpoints,
  PlanRebuildError,
  rebuildLegacyPlan,
  rebuildTier2,
  rebuildTier3,
  type CheckpointInput,
} from "../logic/plan-rebuild";
import { json, type Handler } from "../router";
import { fenceFailure, fenceWhere, parseFenceBody } from "../runs/fence";
import { alertOnce } from "../runs/outcome";
import { sha256 } from "./plan-bundle";

type Row = Record<string, unknown>;
type RunRow = {
  id: string;
  task_id: string;
  state: string;
  result: string | null;
  phase: string;
  epoch: number;
  worker: string | null;
  snapshot: string | null;
};

const SHA_RX = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/;
const KEY_RX = new RegExp(KEY_LIKE_REGEX);
const NAME_KEY_RX = new RegExp(KEY_LIKE_NAME_REGEX);
const utf8Bytes = (s: string): number => new TextEncoder().encode(s).length;

/** Test only: runs after pre-read/rebuild and before the guarded batch. Null in production. */
export const recoveryWorkerHooks: { afterRead: null | (() => Promise<void>) } = { afterRead: null };

function parseSnapshot(raw: unknown): Row | null {
  if (typeof raw !== "string") return null;
  try {
    const v = JSON.parse(raw);
    return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Row) : null;
  } catch {
    return null;
  }
}

function pinnedPlanOf(snap: Row | null, revParam = "?4"): { sql: string; kind: "bundle" | "legacy" | "none"; rev: number | null; specPath: string | null } {
  const plan = snap?.plan as Row | undefined;
  if (!plan || plan.repo_plan === true) return { sql: "1 = 1", kind: "none", rev: null, specPath: null };
  const bundle = plan.bundle as Row | undefined;
  if (bundle && typeof bundle.rev === "number") {
    return {
      sql: `EXISTS (SELECT 1 FROM plan_bundles pb WHERE pb.task_id = runs.task_id AND pb.rev = ${revParam})`,
      kind: "bundle",
      rev: bundle.rev,
      specPath: typeof bundle.spec_path === "string" ? bundle.spec_path : null,
    };
  }
  if (typeof plan.rev === "number") {
    return {
      sql: `EXISTS (SELECT 1 FROM task_docs td WHERE td.task_id = runs.task_id AND td.kind = 'plan' AND td.name = '' AND td.rev = ${revParam})`,
      kind: "legacy",
      rev: plan.rev,
      specPath: null,
    };
  }
  return { sql: "1 = 1", kind: "none", rev: null, specPath: null };
}

function prep(db: D1Database, all: unknown[], sql: string): D1PreparedStatement {
  const nums = [...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1]));
  const max = nums.length ? Math.max(...nums) : 0;
  return db.prepare(sql).bind(...all.slice(0, max));
}

async function checkIdempotent(
  db: D1Database,
  run: RunRow,
  epoch: number,
  worker: string,
  mergeSha: string,
): Promise<Response | null> {
  if (run.state !== "done" || run.result !== "done" || run.phase !== "run" || run.epoch !== epoch || run.worker !== worker) {
    return null;
  }
  const ev = await db
    .prepare(
      `SELECT text FROM run_events
       WHERE run_id = ?1 AND epoch = ?2 AND kind = 'state'
         AND text IN ('merged_close: ' || ?3, 'merged_continue: ' || ?3)
       LIMIT 1`,
    )
    .bind(run.id, epoch, mergeSha)
    .first<{ text: string }>();
  if (ev) {
    const task = await db.prepare(`SELECT "column" FROM tasks WHERE id = ?1`).bind(run.task_id).first<{ column: string }>();
    const fallback = ev.text.startsWith("merged_close") ? "done" : "plan";
    return json({ state: "done", phase: "run", task_column: task?.column ?? fallback });
  }
  const other = await db
    .prepare(
      `SELECT text FROM run_events
       WHERE run_id = ?1 AND epoch = ?2 AND kind = 'state'
         AND (text LIKE 'merged_close: %' OR text LIKE 'merged_continue: %')
       LIMIT 1`,
    )
    .bind(run.id, epoch)
    .first<{ text: string }>();
  if (other) {
    return errorResponse("conflict", "Run already merged with a different commit.", { state: run.state, phase: run.phase });
  }
  return null;
}

/** POST /v1/runs/:id/merged { epoch, worker, merge_sha } */
const merged: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  if (b.worker === null) return errorResponse("rejected", "worker is required.");
  const worker = b.worker;
  const mergeSha = b.rest.merge_sha;
  if (typeof mergeSha !== "string" || !SHA_RX.test(mergeSha)) {
    return errorResponse("rejected", "merge_sha must be a 40- or 64-char lowercase hex SHA.");
  }

  const db = env.DB;
  const run = await db
    .prepare(`SELECT id, task_id, state, result, phase, epoch, worker, snapshot FROM runs WHERE id = ?1`)
    .bind(params.id)
    .first<RunRow>();
  if (!run) return errorResponse("not_found", "No such run.");

  const idem = await checkIdempotent(db, run, b.epoch, worker, mergeSha);
  if (idem) return idem;

  if (run.epoch !== b.epoch || run.worker !== worker || run.state !== "running") {
    return fenceFailure(db, params.id, b.epoch, worker);
  }
  if (run.phase !== "merge_close" && run.phase !== "merge_continue") {
    return errorResponse("conflict", "Run is not in a merge phase.", { state: run.state, phase: run.phase });
  }

  const isClose = run.phase === "merge_close";
  const snap = parseSnapshot(run.snapshot);
  const pinned = pinnedPlanOf(snap, "?4");

  let doneCount = 0;
  let remCount = 0;
  let oldRev = 0;
  let bundleLayout: "tier2" | "tier3" | null = null;
  let rebuiltFiles: Array<{ name: string; text: string }> | null = null;
  let rebuiltSpecPath: string | null = null;
  let rebuiltManifestJson: string | null = null;
  let rebuiltTotalBytes = 0;
  let rebuiltSha = "";
  let rebuiltPlanText: string | null = null;

  if (!isClose) {
    const planObj = snap?.plan as Row | undefined;
    if (planObj?.repo_plan === true) {
      return errorResponse("rejected", "Partial merge ('continue') is not supported for repo_plan runs.");
    }
    const cps = (
      await db
        .prepare(`SELECT n, state FROM checkpoints WHERE run_id = ?1 ORDER BY n`)
        .bind(params.id)
        .all<{ n: number; state: string }>()
    ).results;
    doneCount = cps.filter((c) => c.state === "completed").length;
    remCount = cps.length - doneCount;
    if (remCount < 1) {
      return errorResponse("rejected", "Run has no incomplete checkpoints for mode 'continue'.");
    }

    try {
      if (pinned.kind === "bundle") {
        const head = await db
          .prepare(`SELECT rev, layout, spec_path FROM plan_bundles WHERE task_id = ?1`)
          .bind(run.task_id)
          .first<{ rev: number; layout: "tier2" | "tier3"; spec_path: string | null }>();
        if (!head || head.rev !== pinned.rev) {
          return errorResponse("conflict", "Pinned plan bundle revision is stale or purged.", { state: run.state, phase: run.phase });
        }
        const docs = (
          await db
            .prepare(`SELECT name, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> ''`)
            .bind(run.task_id)
            .all<{ name: string; text: string }>()
        ).results;
        const specPath = head.spec_path ?? pinned.specPath ?? null;
        const rebuilt =
          head.layout === "tier2"
            ? rebuildTier2(docs, { kind: "merge_continue", checkpoints: cps }, specPath)
            : rebuildTier3(docs, { kind: "merge_continue", checkpoints: cps }, specPath);
        oldRev = head.rev;
        bundleLayout = head.layout;
        rebuiltFiles = rebuilt.files;
        rebuiltSpecPath = rebuilt.manifest.spec_path;
        rebuiltManifestJson = JSON.stringify(rebuilt.manifest);
        rebuiltTotalBytes = rebuilt.files.reduce((s, f) => s + utf8Bytes(f.text), 0);
        rebuiltSha = await sha256(rebuilt.files);
      } else {
        const td = await db
          .prepare(`SELECT rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`)
          .bind(run.task_id)
          .first<{ rev: number; text: string }>();
        if (!td || (pinned.rev !== null && td.rev !== pinned.rev)) {
          return errorResponse("conflict", "Pinned plan revision is stale or purged.", { state: run.state, phase: run.phase });
        }
        const rebuilt = rebuildLegacyPlan(td.text, { kind: "merge_continue", checkpoints: cps });
        oldRev = td.rev;
        rebuiltPlanText = rebuilt.planText;
      }
    } catch (err) {
      if (err instanceof PlanRebuildError) return errorResponse("rejected", err.message);
      throw err;
    }
  }

  if (recoveryWorkerHooks.afterRead) await recoveryWorkerHooks.afterRead();

  const now = nowMs();
  const iso = nowIso();
  const today = iso.slice(0, 10);
  const shortSha = mergeSha.slice(0, 7);
  const stmts: D1PreparedStatement[] = [];

  if (isClose) {
    // ?1 runId, ?2 epoch, ?3 worker, ?4 pinnedRev(unused), ?5 mergeSha, ?6 now, ?7 iso, ?8 today
    const all = [params.id, b.epoch, worker, 0, mergeSha, now, iso, today];
    const p = (sql: string) => prep(db, all, sql);
    const FENCE_CLOSE = `${fenceWhere(true)} AND phase = 'merge_close'`;
    const taskGuard = `id = (SELECT task_id FROM runs WHERE ${FENCE_CLOSE}) AND deleted_at IS NULL AND "column" IN ('run', 'review')`;

    stmts.push(
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'column', "column", 'done', ?3, NULL, NULL, ?7 FROM tasks WHERE ${taskGuard}`),
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'status', status, 'done', ?3, NULL, NULL, ?7 FROM tasks WHERE ${taskGuard}`),
      p(`UPDATE tasks SET "column" = 'done', status = 'done', completed_on = ?8, rev = rev + 1, updated = ?7 WHERE ${taskGuard}`),
      p(`INSERT INTO run_events(run_id, epoch, kind, text, at)
         SELECT id, epoch, 'state', 'merged_close: ' || ?5, ?6 FROM runs WHERE ${FENCE_CLOSE}`),
      p(`UPDATE runs
         SET state = 'done', result = 'done', phase = 'run',
             reason = 'merged (' || substr(?5, 1, 7) || ')',
             ended_at = ?6, lease_until = NULL, run_token_hash = NULL, progress_at = ?6
         WHERE ${FENCE_CLOSE}
         RETURNING id, task_id, state`),
    );
  } else {
    const note = `Partial merge (${shortSha}): ${doneCount} step(s) merged; ${remCount} remaining step(s) in Plan.`;
    // ?1 runId, ?2 epoch, ?3 worker, ?4 pinnedRev, ?5 mergeSha, ?6 now, ?7 iso, ?8 taskId, ?9 note, ?10 remCount
    const all = [params.id, b.epoch, worker, pinned.rev ?? oldRev, mergeSha, now, iso, run.task_id, note, String(remCount)];
    const p = (sql: string) => prep(db, all, sql);
    const FENCE_MERGE = `${fenceWhere(true)} AND phase = 'merge_continue' AND (${pinned.sql})`;
    const taskGuard = `id = (SELECT task_id FROM runs WHERE ${FENCE_MERGE}) AND deleted_at IS NULL AND "column" IN ('run', 'review')`;
    const postRunExists = `EXISTS (
      SELECT 1 FROM runs WHERE id = ?1 AND epoch = ?2 AND worker = ?3 AND state = 'done' AND result = 'done' AND phase = 'run'
    ) AND EXISTS (
      SELECT 1 FROM run_events WHERE run_id = ?1 AND epoch = ?2 AND kind = 'state' AND text = 'merged_continue: ' || ?5
    )`;
    const newRev = oldRev + 1;

    const grown = `(CASE WHEN trim(body, ' ' || char(9, 10, 13)) = '' THEN ?9 || char(10)
      ELSE rtrim(body, char(10)) || char(10) || char(10) || ?9 || char(10) END)`;
    const fits = `length(CAST(${grown} AS BLOB)) <= ${LIMITS.bodyBytes}`;
    stmts.push(
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'column', "column", 'plan', ?3, NULL, NULL, ?7 FROM tasks WHERE ${taskGuard}`),
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'note', NULL, ?9, ?3, NULL, NULL, ?7 FROM tasks WHERE ${taskGuard} AND ${fits}`),
      p(`UPDATE tasks
         SET "column" = 'plan',
             body = CASE WHEN ${fits} THEN ${grown} ELSE body END,
             body_rev = CASE WHEN ${fits} THEN body_rev + 1 ELSE body_rev END,
             rev = rev + 1, updated = ?7
         WHERE ${taskGuard}`),
      p(`INSERT INTO run_events(run_id, epoch, kind, text, at)
         SELECT id, epoch, 'state', 'merged_continue: ' || ?5, ?6 FROM runs WHERE ${FENCE_MERGE}`),
      p(`UPDATE runs
         SET state = 'done', result = 'done', phase = 'run',
             reason = 'merged partial (' || substr(?5, 1, 7) || '); ' || ?10 || ' step(s) remaining',
             ended_at = ?6, lease_until = NULL, run_token_hash = NULL, progress_at = ?6
         WHERE ${FENCE_MERGE}
         RETURNING id, task_id, state`),
    );

    if (bundleLayout && rebuiltFiles) {
      const bundleReady = `${postRunExists} AND EXISTS (SELECT 1 FROM plan_bundles pb WHERE pb.task_id = ?8 AND pb.rev = ?4)`;
      stmts.push(
        p(`DELETE FROM task_docs WHERE task_id = ?8 AND kind = 'plan' AND name <> '' AND ${bundleReady}`),
      );
      for (const f of rebuiltFiles) {
        stmts.push(
          db
            .prepare(
              `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by)
               SELECT ?8, 'plan', ?9, ?10, ?11, ?12, ?7, ?3 WHERE ${bundleReady}`,
            )
            .bind(params.id, b.epoch, worker, pinned.rev ?? oldRev, mergeSha, now, iso, run.task_id, f.name, newRev, f.text, utf8Bytes(f.text)),
        );
      }
      stmts.push(
        db
          .prepare(
            `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
             SELECT 'doc', ?8, 'plan-bundle', ?9, ?10, ?3, NULL, NULL, ?7 WHERE ${bundleReady}`,
          )
          .bind(params.id, b.epoch, worker, pinned.rev ?? oldRev, mergeSha, now, iso, run.task_id, String(oldRev), String(newRev)),
        db
          .prepare(
            `UPDATE plan_bundles
             SET rev = ?9, layout = ?10, spec_path = ?11, manifest = ?12, total_bytes = ?13, sha256 = ?14, pushed_at = ?7, pushed_by = ?3
             WHERE task_id = ?8 AND rev = ?4 AND ${postRunExists}`,
          )
          .bind(
            params.id,
            b.epoch,
            worker,
            pinned.rev ?? oldRev,
            mergeSha,
            now,
            iso,
            run.task_id,
            newRev,
            bundleLayout,
            rebuiltSpecPath,
            rebuiltManifestJson,
            rebuiltTotalBytes,
            rebuiltSha,
          ),
      );
    } else if (rebuiltPlanText !== null) {
      const legacyReady = `${postRunExists} AND EXISTS (SELECT 1 FROM task_docs td WHERE td.task_id = ?8 AND td.kind = 'plan' AND td.name = '' AND td.rev = ?4)`;
      stmts.push(
        db
          .prepare(
            `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
             SELECT 'doc', ?8, 'plan', ?9, ?10, ?3, NULL, NULL, ?7 WHERE ${legacyReady}`,
          )
          .bind(params.id, b.epoch, worker, pinned.rev ?? oldRev, mergeSha, now, iso, run.task_id, String(oldRev), String(newRev)),
        db
          .prepare(
            `UPDATE task_docs SET rev = ?9, text = ?10, size = ?11, updated = ?7, updated_by = ?3
             WHERE task_id = ?8 AND kind = 'plan' AND name = '' AND rev = ?4 AND ${postRunExists}`,
          )
          .bind(params.id, b.epoch, worker, pinned.rev ?? oldRev, mergeSha, now, iso, run.task_id, newRev, rebuiltPlanText, utf8Bytes(rebuiltPlanText)),
      );
    }
  }

  const runUpdateIdx = isClose ? stmts.length - 1 : 4;
  const res = await db.batch(stmts);
  const updated = (res[runUpdateIdx].results as Row[])[0];
  if (!updated) {
    const cur = await db
      .prepare(`SELECT id, task_id, state, result, phase, epoch, worker, snapshot FROM runs WHERE id = ?1`)
      .bind(params.id)
      .first<RunRow>();
    if (!cur) return errorResponse("not_found", "No such run.");
    const retry = await checkIdempotent(db, cur, b.epoch, worker, mergeSha);
    if (retry) return retry;
    if (cur.epoch !== b.epoch || cur.worker !== worker || cur.state !== "running") {
      return fenceFailure(db, params.id, b.epoch, worker);
    }
    return errorResponse("conflict", "Run or pinned plan changed concurrently.", { state: cur.state, phase: cur.phase });
  }

  const task = await db
    .prepare(`SELECT code, "column" FROM tasks WHERE id = ?1`)
    .bind(run.task_id)
    .first<{ code: number | null; column: string }>();

  if (isClose) {
    await alertOnce(env, "tasks", params.id, "merged_close", `#${task?.code ?? "?"} merged & done`, `Merged (${shortSha}) and closed task.`);
  } else {
    await alertOnce(
      env,
      "tasks",
      params.id,
      "merged_continue",
      `#${task?.code ?? "?"} partial merge done`,
      `Merged S1..S${doneCount} (${shortSha}). ${remCount} remaining step(s) moved to Plan.`,
    );
  }

  return json({ state: "done", phase: "run", task_column: task?.column ?? (isClose ? "done" : "plan") });
};

function validateBundleFiles(rawFiles: unknown): BundleFile[] | Response {
  if (
    !Array.isArray(rawFiles) ||
    !rawFiles.every((f) => f && typeof f === "object" && typeof (f as Row).name === "string" && typeof (f as Row).text === "string")
  ) {
    return errorResponse("rejected", "files must be a list of {name, text}.");
  }
  const list = rawFiles as BundleFile[];
  if (list.length > LIMITS.planBundleFiles) {
    return errorResponse("too_large", `A bundle has at most ${LIMITS.planBundleFiles} files.`);
  }
  const nameKeys = list.flatMap((f, i) =>
    f.name.length <= LIMITS.planPathChars && NAME_KEY_RX.test(f.name) ? [{ file: `#${i}`, line: 0, code: "key_like" }] : [],
  );
  if (nameKeys.length) {
    return errorResponse("rejected", "Key-like text found. Remove it and push again.", { problems: nameKeys });
  }
  const seen = new Set<string>();
  const badNames: { file: string; line: number; code: string }[] = [];
  const keys = list.map((f) => f.name.toLowerCase());
  for (const [i, f] of list.entries()) {
    const k = keys[i];
    const dir = keys.some((o) => o.startsWith(`${k}/`));
    if (!isBundleName(f.name) || seen.has(k) || dir) badNames.push({ file: f.name, line: 0, code: "bad_name" });
    seen.add(k);
  }
  if (badNames.length) {
    return errorResponse("rejected", "File names must be unique and valid relative paths.", { problems: badNames });
  }
  let sum = 0;
  for (const f of list) {
    const size = utf8Bytes(f.text);
    if (size > LIMITS.docBytes) return errorResponse("too_large", `${f.name}: a file is at most ${LIMITS.docBytes} bytes.`);
    sum += size;
  }
  if (sum > LIMITS.planBundleBytes) {
    return errorResponse("too_large", `A bundle is at most ${LIMITS.planBundleBytes} bytes.`);
  }
  const keyProblems: { file: string; line: number; code: string }[] = [];
  for (const f of list) {
    f.text.split("\n").forEach((ln, i) => {
      if (KEY_RX.test(ln)) keyProblems.push({ file: f.name, line: i + 1, code: "key_like" });
    });
  }
  if (keyProblems.length) {
    return errorResponse("rejected", "Key-like text found. Remove it and push again.", { problems: keyProblems });
  }
  return list;
}

/** POST /v1/runs/:id/apply-split { epoch, worker, files?, plan_text? } */
const applySplit: Handler = async ({ request, env, params }) => {
  const b = await parseFenceBody(request);
  if (b instanceof Response) return b;
  if (b.worker === null) return errorResponse("rejected", "worker is required.");
  const worker = b.worker;

  const db = env.DB;
  const run = await db
    .prepare(`SELECT id, task_id, state, result, phase, epoch, worker, snapshot FROM runs WHERE id = ?1`)
    .bind(params.id)
    .first<RunRow>();
  if (!run || run.epoch !== b.epoch || run.worker !== worker || run.state !== "running") {
    return fenceFailure(db, params.id, b.epoch, worker);
  }
  if (run.phase !== "split") {
    return errorResponse("conflict", "Run is not in split phase.", { state: run.state, phase: run.phase });
  }

  const snap = parseSnapshot(run.snapshot) ?? {};
  const planObj = snap.plan as Row | undefined;
  if (planObj?.repo_plan === true) {
    return errorResponse("rejected", "Splitting steps is not supported for repo_plan runs.");
  }
  const splitObj = snap.split as Row | undefined;
  const splitStepN = splitObj?.step_n;
  if (typeof splitStepN !== "number" || !Number.isInteger(splitStepN) || splitStepN < 1 || splitStepN > LIMITS.planMaxSteps) {
    return errorResponse("rejected", "Run snapshot is missing a valid split.step_n.");
  }

  const cps = (
    await db
      .prepare(`SELECT n, title, state, "commit", epoch, at FROM checkpoints WHERE run_id = ?1 ORDER BY n`)
      .bind(params.id)
      .all<CheckpointInput>()
  ).results;

  const pinned = pinnedPlanOf(snap, "?4");
  const isBundle = pinned.kind === "bundle";
  let oldRev = 0;
  let newRev = 1;
  let bundleLayout: "tier2" | "tier3" | null = null;
  let validFiles: BundleFile[] | null = null;
  let rebuiltSpecPath: string | null = null;
  let rebuiltManifestJson: string | null = null;
  let rebuiltTotalBytes = 0;
  let rebuiltSha = "";
  let validPlanText: string | null = null;
  let newSteps: Array<{ n: number; title: string }> = [];
  const nextSnap: Row = { ...snap };
  delete nextSnap.split;

  if (isBundle) {
    if (b.rest.plan_text !== undefined && b.rest.plan_text !== null) {
      return errorResponse("rejected", "plan_text is not allowed for bundle runs.");
    }
    const checked = validateBundleFiles(b.rest.files);
    if (checked instanceof Response) return checked;
    validFiles = checked;

    const head = await db
      .prepare(`SELECT rev, layout, spec_path FROM plan_bundles WHERE task_id = ?1`)
      .bind(run.task_id)
      .first<{ rev: number; layout: "tier2" | "tier3"; spec_path: string | null }>();
    if (!head || head.rev !== pinned.rev) {
      return errorResponse("conflict", "Pinned plan bundle revision is stale or purged.", { state: run.state, phase: run.phase });
    }

    const specPath = head.spec_path ?? pinned.specPath ?? null;
    const { manifest, errors } = parseBundle(head.layout, validFiles, specPath, null);
    if (!manifest || errors.length > 0) {
      return errorResponse("rejected", "The split bundle is not valid.", { problems: errors });
    }
    if (manifest.spec_path !== specPath) {
      return errorResponse("rejected", "Worker cannot alter spec_path.");
    }
    if (specPath !== null) {
      const rawSpec = parseBundle(head.layout, validFiles, null, null).manifest?.spec_path ?? null;
      if (rawSpec !== null && rawSpec !== specPath) {
        return errorResponse("rejected", "Worker cannot alter spec_path.");
      }
    }
    if (manifest.steps.length < 1 || manifest.steps.length > LIMITS.planMaxSteps) {
      return errorResponse("rejected", `Bundle must have 1..${LIMITS.planMaxSteps} steps.`);
    }

    oldRev = head.rev;
    newRev = oldRev + 1;
    bundleLayout = head.layout;
    rebuiltSpecPath = manifest.spec_path;
    rebuiltManifestJson = JSON.stringify(manifest);
    rebuiltTotalBytes = validFiles.reduce((s, f) => s + utf8Bytes(f.text), 0);
    rebuiltSha = await sha256(validFiles);
    newSteps = manifest.steps.map((s) => ({ n: s.n, title: s.title }));
    nextSnap.plan = {
      ...(planObj ?? {}),
      bundle: {
        ...((planObj?.bundle as Row | undefined) ?? {}),
        rev: newRev,
        layout: head.layout,
        spec_path: rebuiltSpecPath,
        sha256: rebuiltSha,
        steps: manifest.steps,
      },
    };
  } else {
    if (b.rest.files !== undefined && b.rest.files !== null) {
      return errorResponse("rejected", "files is not allowed for legacy plan runs.");
    }
    if (typeof b.rest.plan_text !== "string") {
      return errorResponse("rejected", "plan_text is required for legacy plan runs.");
    }
    validPlanText = b.rest.plan_text;

    const td = await db
      .prepare(`SELECT rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`)
      .bind(run.task_id)
      .first<{ rev: number; text: string }>();
    if (!td || (pinned.rev !== null && td.rev !== pinned.rev)) {
      return errorResponse("conflict", "Pinned plan revision is stale or purged.", { state: run.state, phase: run.phase });
    }

    const keyLines: { file: string; line: number; code: string }[] = [];
    validPlanText.split("\n").forEach((ln, i) => {
      if (KEY_RX.test(ln)) keyLines.push({ file: "plan", line: i + 1, code: "key_like" });
    });
    if (keyLines.length) {
      return errorResponse("rejected", "Key-like text found in plan_text.", { problems: keyLines });
    }
    const specText = typeof (snap.spec as Row | undefined)?.text === "string" ? ((snap.spec as Row).text as string) : "";
    if (utf8Bytes(specText) + utf8Bytes(validPlanText) > LIMITS.specPlusPlanBytes) {
      return errorResponse("too_large", `Spec + plan exceeds ${LIMITS.specPlusPlanBytes} bytes.`);
    }
    const parsed = parsePlan(validPlanText);
    if (parsed.errors.length > 0 || parsed.steps.length < 1 || parsed.steps.length > LIMITS.planMaxSteps) {
      return errorResponse("rejected", "The split plan_text is not valid.", { problems: parsed.errors });
    }

    oldRev = td.rev;
    newRev = oldRev + 1;
    newSteps = parsed.steps;
    nextSnap.plan = {
      ...(planObj ?? {}),
      rev: newRev,
      text: validPlanText,
      updated_by: worker,
    };
  }

  const k = newSteps.length - (cps.length - 1);
  if (k < 2) {
    return errorResponse("rejected", "Split must replace the target step with at least 2 parts.");
  }

  if (recoveryWorkerHooks.afterRead) await recoveryWorkerHooks.afterRead();

  const now = nowMs();
  const iso = nowIso();
  const newStepTitles = newSteps.slice(splitStepN - 1, splitStepN - 1 + k).map((s) => s.title);
  const newCps = buildSplitCheckpoints(cps, splitStepN, newStepTitles, run.epoch, now);
  const newCpsJson = JSON.stringify(newCps);
  const newSnapJson = JSON.stringify(nextSnap);
  const appliedText = `split_applied: S${splitStepN} -> ${k} parts (auto)`;

  // ?1 runId, ?2 epoch, ?3 worker, ?4 pinnedRev, ?5 now, ?6 iso, ?7 taskId, ?8 newRev, ?9 oldRevStr, ?10 newRevStr, ?11 appliedText
  const all = [
    params.id,
    b.epoch,
    worker,
    pinned.rev ?? oldRev,
    now,
    iso,
    run.task_id,
    newRev,
    String(oldRev),
    String(newRev),
    appliedText,
  ];
  const p = (sql: string) => prep(db, all, sql);
  const FENCE_SPLIT = `${fenceWhere(true)} AND phase = 'split' AND (${pinned.sql})`;
  const postRunExists = `EXISTS (
    SELECT 1 FROM runs WHERE id = ?1 AND epoch = ?2 AND worker = ?3 AND state = 'queued' AND phase = 'run' AND queued_at = ?5
  ) AND EXISTS (
    SELECT 1 FROM run_events WHERE run_id = ?1 AND epoch = ?2 AND kind = 'state' AND text = ?11 AND at = ?5
  )`;

  const stmts: D1PreparedStatement[] = [
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', ?11, ?5 FROM runs WHERE ${FENCE_SPLIT}`),
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', 'apply_split -> queued', ?5 FROM runs WHERE ${FENCE_SPLIT}`),
    db
      .prepare(
        `UPDATE runs
         SET state = 'queued', phase = 'run', snapshot = ?12, answer = NULL, reason = NULL,
             ended_at = NULL, lease_until = NULL, run_token_hash = NULL, refused_by = '[]',
             lost = 0, queued_at = ?5, progress_at = ?5
         WHERE ${FENCE_SPLIT}
         RETURNING state, phase`,
      )
      .bind(...all, newSnapJson),
  ];
  const runUpdateIdx = stmts.length - 1;

  if (bundleLayout && validFiles) {
    stmts.push(p(`DELETE FROM task_docs WHERE task_id = ?7 AND kind = 'plan' AND name <> '' AND ${postRunExists}`));
    for (const f of validFiles) {
      stmts.push(
        db
          .prepare(
            `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by)
             SELECT ?7, 'plan', ?12, ?8, ?13, ?14, ?6, ?3 WHERE ${postRunExists}`,
          )
          .bind(...all, f.name, f.text, utf8Bytes(f.text)),
      );
    }
    stmts.push(
      db
        .prepare(
          `UPDATE plan_bundles
           SET rev = ?8, layout = ?12, spec_path = ?13, manifest = ?14, total_bytes = ?15, sha256 = ?16, pushed_at = ?6, pushed_by = ?3
           WHERE task_id = ?7 AND rev = ?4 AND ${postRunExists}`,
        )
        .bind(...all, bundleLayout, rebuiltSpecPath, rebuiltManifestJson, rebuiltTotalBytes, rebuiltSha),
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'doc', ?7, 'plan-bundle', ?9, ?10, ?3, NULL, NULL, ?6 WHERE ${postRunExists}`),
    );
  } else if (validPlanText !== null) {
    stmts.push(
      db
        .prepare(
          `UPDATE task_docs SET rev = ?8, text = ?12, size = ?13, updated = ?6, updated_by = ?3
           WHERE task_id = ?7 AND kind = 'plan' AND name = '' AND rev = ?4 AND ${postRunExists}`,
        )
        .bind(...all, validPlanText, utf8Bytes(validPlanText)),
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'doc', ?7, 'plan', ?9, ?10, ?3, NULL, NULL, ?6 WHERE ${postRunExists}`),
    );
  }

  stmts.push(
    p(`DELETE FROM checkpoints WHERE run_id = ?1 AND ${postRunExists}`),
    db
      .prepare(
        `INSERT INTO checkpoints(run_id, n, title, state, "commit", epoch, at)
         SELECT ?1,
                json_extract(value, '$.n'),
                json_extract(value, '$.title'),
                json_extract(value, '$.state'),
                json_extract(value, '$.commit'),
                json_extract(value, '$.epoch'),
                json_extract(value, '$.at')
         FROM json_each(?12)
         WHERE ${postRunExists}`,
      )
      .bind(...all, newCpsJson),
  );

  const res = await db.batch(stmts);
  const updated = (res[runUpdateIdx].results as Row[])[0];
  if (!updated) {
    const cur = await db.prepare(`SELECT state, phase, epoch, worker FROM runs WHERE id = ?1`).bind(params.id).first<RunRow>();
    if (!cur) return errorResponse("not_found", "No such run.");
    if (cur.epoch !== b.epoch || cur.worker !== worker || cur.state !== "running") {
      return fenceFailure(db, params.id, b.epoch, worker);
    }
    return errorResponse("conflict", "Run or pinned plan changed concurrently.", { state: cur.state, phase: cur.phase });
  }

  return json({ state: updated.state, phase: updated.phase, rev: newRev, checkpoints: newCps });
};

export const runRecoveryWorkerHandlers: Record<string, Handler> = {
  "POST /v1/runs/:id/merged": merged,
  "POST /v1/runs/:id/apply-split": applySplit,
};
