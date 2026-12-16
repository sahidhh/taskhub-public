// Human run recovery endpoints: POST /v1/runs/:id/merge, /resume, /split.
// Scopes: owner, device, web (ODW). Every mutation is a single guarded db.batch.
import { nowIso, nowMs } from "../clock";
import { errorResponse } from "../errors";
import { KEY_LIKE_REGEX, LIMITS } from "../generated/schema";
import {
  buildSplitCheckpoints,
  PlanRebuildError,
  rebuildLegacyPlan,
  rebuildTier2,
  rebuildTier3,
  type CheckpointInput,
  type SplitPart,
} from "../logic/plan-rebuild";
import { json, type Handler } from "../router";
import { sha256 } from "./plan-bundle";

type Row = Record<string, unknown>;
type PinnedPlan = { sql: string; kind: "bundle" | "legacy" | "none"; rev: number | null };

const KEY_LIKE_RX = new RegExp(KEY_LIKE_REGEX);
const ACTIVE_PEER_SQL = `NOT EXISTS (
  SELECT 1 FROM runs o
  WHERE o.task_id = runs.task_id AND o.id <> runs.id
    AND o.state IN ('queued', 'running', 'needs-input', 'review')
)`;
const LIVE_TASK_SQL = `EXISTS (SELECT 1 FROM tasks t WHERE t.id = runs.task_id AND t.deleted_at IS NULL)`;
const STRIP_SPLIT_SQL = `CASE WHEN snapshot IS NOT NULL AND json_extract(snapshot, '$.split') IS NOT NULL THEN json_remove(snapshot, '$.split') ELSE snapshot END`;

/** Test only: runs after pre-read and before the guarded batch. Null in production. */
export const recoveryHooks: { afterRead: null | (() => Promise<void>) } = { afterRead: null };

const utf8Bytes = (s: string): number => new TextEncoder().encode(s).length;

async function parseJsonObject(request: Request): Promise<Row | null> {
  try {
    const v = await request.json();
    if (v !== null && typeof v === "object" && !Array.isArray(v)) return v as Row;
  } catch {
    // fall through
  }
  return null;
}

function parseSnapshot(raw: unknown): Row | null {
  if (typeof raw !== "string") return null;
  try {
    const v = JSON.parse(raw);
    return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Row) : null;
  } catch {
    return null;
  }
}

function pinnedPlanOf(snap: Row | null, revParam = "?5"): PinnedPlan {
  const plan = snap?.plan as Row | undefined;
  if (!plan || plan.repo_plan === true) return { sql: "1 = 1", kind: "none", rev: null };
  const bundle = plan.bundle as Row | undefined;
  if (bundle && typeof bundle.rev === "number") {
    return {
      sql: `EXISTS (SELECT 1 FROM plan_bundles pb WHERE pb.task_id = runs.task_id AND pb.rev = ${revParam})`,
      kind: "bundle",
      rev: bundle.rev,
    };
  }
  if (typeof plan.rev === "number") {
    return {
      sql: `EXISTS (SELECT 1 FROM task_docs td WHERE td.task_id = runs.task_id AND td.kind = 'plan' AND td.name = '' AND td.rev = ${revParam})`,
      kind: "legacy",
      rev: plan.rev,
    };
  }
  return { sql: "1 = 1", kind: "none", rev: null };
}

function prep(db: D1Database, all: unknown[], sql: string): D1PreparedStatement {
  const nums = [...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1]));
  const max = nums.length ? Math.max(...nums) : 0;
  return db.prepare(sql).bind(...all.slice(0, max));
}

async function classifyFailure(db: D1Database, id: string, mode?: "close" | "continue"): Promise<Response> {
  const cur = await db
    .prepare(`SELECT id, state, phase, task_id, branch, snapshot FROM runs WHERE id = ?1`)
    .bind(id)
    .first<Row>();
  if (!cur) return errorResponse("not_found", "No such run.");

  const current = { state: cur.state, phase: cur.phase };
  if (cur.state !== "review" && cur.state !== "failed") {
    return errorResponse("conflict", `The run is ${cur.state}, not review or failed.`, current);
  }
  if (cur.phase !== "run") return errorResponse("conflict", `The run is in ${cur.phase} phase.`, current);

  const task = await db.prepare(`SELECT deleted_at FROM tasks WHERE id = ?1`).bind(cur.task_id).first<{ deleted_at: string | null }>();
  if (!task || task.deleted_at !== null) {
    return errorResponse("conflict", "Parent task is deleted.", current);
  }

  const peer = await db
    .prepare(`SELECT id FROM runs WHERE task_id = ?1 AND id <> ?2 AND state IN ('queued', 'running', 'needs-input', 'review') LIMIT 1`)
    .bind(cur.task_id, id)
    .first();
  if (peer) {
    return errorResponse("conflict", "Another active run exists for this task.", current);
  }

  const snap = parseSnapshot(cur.snapshot);
  const pinned = pinnedPlanOf(snap);
  if (pinned.kind === "bundle") {
    const pb = await db.prepare(`SELECT rev FROM plan_bundles WHERE task_id = ?1`).bind(cur.task_id).first<{ rev: number }>();
    if (!pb || pb.rev !== pinned.rev) {
      return errorResponse("conflict", "Pinned plan bundle revision is stale or purged.", current);
    }
  } else if (pinned.kind === "legacy") {
    const td = await db
      .prepare(`SELECT rev FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`)
      .bind(cur.task_id)
      .first<{ rev: number }>();
    if (!td || td.rev !== pinned.rev) {
      return errorResponse("conflict", "Pinned plan revision is stale or purged.", current);
    }
  }

  if (mode) {
    if (typeof cur.branch !== "string" || !cur.branch.startsWith("impl/")) {
      return errorResponse("rejected", "Run does not have a valid impl/* branch.");
    }
    const plan = snap?.plan as Row | undefined;
    if (mode === "continue" && plan?.repo_plan === true) {
      return errorResponse(
        "rejected",
        "Partial merge ('continue') is not supported for repo_plan runs; use mode 'close' or update the repository plan directly.",
      );
    }
    const done = await db
      .prepare(`SELECT 1 FROM checkpoints WHERE run_id = ?1 AND state = 'completed' AND "commit" IS NOT NULL LIMIT 1`)
      .bind(id)
      .first();
    if (!done) {
      return errorResponse("rejected", "Run has no completed checkpoints with a commit.");
    }
    if (mode === "continue") {
      const rem = await db
        .prepare(`SELECT 1 FROM checkpoints WHERE run_id = ?1 AND state <> 'completed' LIMIT 1`)
        .bind(id)
        .first();
      if (!rem) {
        return errorResponse("rejected", "Run has no incomplete checkpoints for mode 'continue'; use mode 'close'.");
      }
    }
  }

  return errorResponse("conflict", "Run state changed concurrently.", current);
}

/** POST /v1/runs/:id/merge { mode: "close" | "continue" } */
const merge: Handler = async ({ request, env, params, principal }) => {
  const b = await parseJsonObject(request);
  if (!b || (b.mode !== "close" && b.mode !== "continue")) {
    return errorResponse("rejected", "Body must be a JSON object with mode 'close' or 'continue'.");
  }
  const mode = b.mode;
  const db = env.DB;

  const pre = await db.prepare(`SELECT id, snapshot FROM runs WHERE id = ?1`).bind(params.id).first<Row>();
  if (!pre) return errorResponse("not_found", "No such run.");

  const snap = parseSnapshot(pre.snapshot);
  const plan = snap?.plan as Row | undefined;
  if (mode === "continue" && plan?.repo_plan === true) {
    return errorResponse(
      "rejected",
      "Partial merge ('continue') is not supported for repo_plan runs; use mode 'close' or update the repository plan directly.",
    );
  }

  if (recoveryHooks.afterRead) await recoveryHooks.afterRead();

  const pinned = pinnedPlanOf(snap, "?5");
  const targetPhase = mode === "close" ? "merge_close" : "merge_continue";
  const eventText = `${targetPhase} -> queued`;
  const now = nowMs();
  const iso = nowIso();
  // ?1 id, ?2 actor, ?3 now, ?4 iso, ?5 pinnedRev, ?6 mode, ?7 targetPhase, ?8 eventText
  const all = [params.id, principal!.id, now, iso, pinned.rev ?? 0, mode, targetPhase, eventText];
  const p = (sql: string) => prep(db, all, sql);

  const CAN_MERGE = `
    id = ?1
    AND state IN ('review', 'failed')
    AND phase = 'run'
    AND branch IS NOT NULL AND branch LIKE 'impl/%'
    AND (?6 = 'close' OR COALESCE(json_extract(snapshot, '$.plan.repo_plan'), 0) <> 1)
    AND ${LIVE_TASK_SQL}
    AND ${ACTIVE_PEER_SQL}
    AND ${pinned.sql}
    AND EXISTS (
      SELECT 1 FROM checkpoints c
      WHERE c.run_id = runs.id AND c.state = 'completed' AND c."commit" IS NOT NULL
    )
    AND (?6 = 'close' OR EXISTS (
      SELECT 1 FROM checkpoints c WHERE c.run_id = runs.id AND c.state <> 'completed'
    ))
  `;
  const taskGuard = `id = (SELECT task_id FROM runs WHERE ${CAN_MERGE}) AND deleted_at IS NULL AND "column" IN ('plan', 'ready', 'review')`;

  const res = await db.batch([
    p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'run', ?2, NULL, NULL, ?4 FROM tasks WHERE ${taskGuard}`),
    p(`UPDATE tasks SET "column" = 'run', rev = rev + 1, updated = ?4 WHERE ${taskGuard}`),
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at)
       SELECT id, epoch, 'state', ?8, ?3 FROM runs WHERE ${CAN_MERGE}`),
    p(`UPDATE runs
       SET state = 'queued', phase = ?7, result = NULL, ended_at = NULL, lease_until = NULL,
           run_token_hash = NULL, refused_by = '[]', lost = 0, run_at = NULL,
           queued_at = ?3, progress_at = ?3, reason = NULL, answer = NULL,
           snapshot = ${STRIP_SPLIT_SQL}
       WHERE ${CAN_MERGE}
       RETURNING state, phase`),
  ]);

  const row = (res[res.length - 1].results as Row[])[0];
  if (!row) return classifyFailure(db, params.id, mode);
  return json({ state: row.state, phase: row.phase });
};

/** POST /v1/runs/:id/resume { answer?: string | null } */
const resume: Handler = async ({ request, env, params, principal }) => {
  const b = await parseJsonObject(request);
  if (!b) return errorResponse("rejected", "Body must be a JSON object.");

  let cleanAnswer: string | null = null;
  if (b.answer !== undefined && b.answer !== null) {
    if (typeof b.answer !== "string" || b.answer.trim() === "") {
      return errorResponse("rejected", "answer must be a non-empty string when provided.");
    }
    if (utf8Bytes(b.answer) > LIMITS.textBytes) {
      return errorResponse("too_large", `answer exceeds ${LIMITS.textBytes} bytes.`);
    }
    if (KEY_LIKE_RX.test(b.answer)) {
      return errorResponse("rejected", "Key-like text found in answer.");
    }
    cleanAnswer = b.answer;
  }

  const db = env.DB;
  const pre = await db.prepare(`SELECT id, snapshot FROM runs WHERE id = ?1`).bind(params.id).first<Row>();
  if (!pre) return errorResponse("not_found", "No such run.");

  if (recoveryHooks.afterRead) await recoveryHooks.afterRead();

  const pinned = pinnedPlanOf(parseSnapshot(pre.snapshot), "?5");
  const now = nowMs();
  const iso = nowIso();
  // ?1 id, ?2 actor, ?3 now, ?4 iso, ?5 pinnedRev, ?6 cleanAnswer
  const all = [params.id, principal!.id, now, iso, pinned.rev ?? 0, cleanAnswer];
  const p = (sql: string) => prep(db, all, sql);

  const CAN_RESUME = `
    id = ?1
    AND state IN ('review', 'failed')
    AND phase = 'run'
    AND ${LIVE_TASK_SQL}
    AND ${ACTIVE_PEER_SQL}
    AND ${pinned.sql}
  `;
  const taskGuard = `id = (SELECT task_id FROM runs WHERE ${CAN_RESUME}) AND deleted_at IS NULL AND "column" IN ('plan', 'ready', 'review')`;

  const stmts: D1PreparedStatement[] = [
    p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'run', ?2, NULL, NULL, ?4 FROM tasks WHERE ${taskGuard}`),
    p(`UPDATE tasks SET "column" = 'run', rev = rev + 1, updated = ?4 WHERE ${taskGuard}`),
    p(`UPDATE checkpoints SET state = 'pending', "commit" = NULL, at = ?3
       WHERE run_id = ?1 AND state IN ('working', 'failed') AND EXISTS (SELECT 1 FROM runs WHERE ${CAN_RESUME})`),
  ];
  if (cleanAnswer !== null) {
    stmts.push(
      p(`INSERT INTO run_events(run_id, epoch, kind, text, at)
         SELECT id, epoch, 'answer', ?6, ?3 FROM runs WHERE ${CAN_RESUME}`),
    );
  }
  stmts.push(
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at)
       SELECT id, epoch, 'state', 'resumed -> queued', ?3 FROM runs WHERE ${CAN_RESUME}`),
    p(`UPDATE runs
       SET state = 'queued', phase = 'run', result = NULL, ended_at = NULL, lease_until = NULL,
           run_token_hash = NULL, refused_by = '[]', lost = 0, run_at = NULL,
           queued_at = ?3, progress_at = ?3, reason = NULL, answer = ?6,
           snapshot = ${STRIP_SPLIT_SQL}
       WHERE ${CAN_RESUME}
       RETURNING state, phase`),
  );

  const res = await db.batch(stmts);
  const row = (res[res.length - 1].results as Row[])[0];
  if (!row) return classifyFailure(db, params.id);
  return json({ state: row.state, phase: row.phase });
};

const NEWLINE_RX = /[\r\n\u2028\u2029]/;

type ParsedSplitBody =
  | { stepN: number; mode: "auto"; hint: string | null }
  | { stepN: number; mode: "manual"; parts: SplitPart[] };

function parseSplitBody(b: Row | null): ParsedSplitBody | Response {
  if (!b) return errorResponse("rejected", "Body must be a JSON object.");
  const stepN = b.step_n;
  if (!Number.isInteger(stepN) || (stepN as number) < 1 || (stepN as number) > LIMITS.planMaxSteps) {
    return errorResponse("rejected", `step_n must be an integer between 1 and ${LIMITS.planMaxSteps}.`);
  }
  if (b.mode !== "auto" && b.mode !== "manual") {
    return errorResponse("rejected", "mode must be 'auto' or 'manual'.");
  }
  if (b.mode === "auto") {
    if (b.parts !== undefined && b.parts !== null) {
      return errorResponse("rejected", "parts is not allowed when mode is 'auto'.");
    }
    let cleanHint: string | null = null;
    if (b.hint !== undefined && b.hint !== null) {
      if (typeof b.hint !== "string") return errorResponse("rejected", "hint must be a string or null.");
      if (utf8Bytes(b.hint) > LIMITS.textBytes) {
        return errorResponse("too_large", `hint exceeds ${LIMITS.textBytes} bytes.`);
      }
      if (KEY_LIKE_RX.test(b.hint)) return errorResponse("rejected", "Key-like text found in hint.");
      cleanHint = b.hint.trim() || null;
    }
    return { stepN: stepN as number, mode: "auto", hint: cleanHint };
  }

  if (!Array.isArray(b.parts) || b.parts.length < 2 || b.parts.length > LIMITS.planMaxSteps) {
    return errorResponse("rejected", `parts must be an array of 2..${LIMITS.planMaxSteps} objects.`);
  }
  const parts: SplitPart[] = [];
  for (const item of b.parts) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      return errorResponse("rejected", "Each part must be an object { title, body? }.");
    }
    const p = item as Row;
    if (typeof p.title !== "string" || NEWLINE_RX.test(p.title)) {
      return errorResponse("rejected", "part.title must be a single-line string.");
    }
    const trimmed = p.title.trim();
    if (trimmed.length < 1 || [...trimmed].length > 200) {
      return errorResponse("rejected", "part.title must be 1..200 Unicode code points.");
    }
    if (KEY_LIKE_RX.test(p.title)) {
      return errorResponse("rejected", "Key-like text found in part.title.");
    }
    let cleanBody: string | null = null;
    if (p.body !== undefined && p.body !== null) {
      if (typeof p.body !== "string") return errorResponse("rejected", "part.body must be a string or null.");
      if (utf8Bytes(p.body) > LIMITS.docBytes) {
        return errorResponse("too_large", `part.body exceeds ${LIMITS.docBytes} bytes.`);
      }
      if (KEY_LIKE_RX.test(p.body)) return errorResponse("rejected", "Key-like text found in part.body.");
      cleanBody = p.body;
    }
    parts.push({ title: trimmed, body: cleanBody });
  }
  return { stepN: stepN as number, mode: "manual", parts };
}

/** POST /v1/runs/:id/split { step_n, mode: "auto" | "manual", hint?, parts? } */
const split: Handler = async ({ request, env, params, principal }) => {
  const parsed = parseSplitBody(await parseJsonObject(request));
  if (parsed instanceof Response) return parsed;

  const db = env.DB;
  const pre = await db
    .prepare(`SELECT id, state, phase, task_id, epoch, snapshot FROM runs WHERE id = ?1`)
    .bind(params.id)
    .first<Row>();
  if (!pre) return errorResponse("not_found", "No such run.");

  const current = { state: pre.state, phase: pre.phase };
  if (pre.state !== "review" && pre.state !== "failed") {
    return errorResponse("conflict", `The run is ${pre.state}, not review or failed.`, current);
  }
  if (pre.phase !== "run") return errorResponse("conflict", `The run is in ${pre.phase} phase.`, current);

  const task = await db.prepare(`SELECT deleted_at FROM tasks WHERE id = ?1`).bind(pre.task_id).first<{ deleted_at: string | null }>();
  if (!task || task.deleted_at !== null) {
    return errorResponse("conflict", "Parent task is deleted.", current);
  }

  const peer = await db
    .prepare(`SELECT id FROM runs WHERE task_id = ?1 AND id <> ?2 AND state IN ('queued', 'running', 'needs-input', 'review') LIMIT 1`)
    .bind(pre.task_id, params.id)
    .first();
  if (peer) {
    return errorResponse("conflict", "Another active run exists for this task.", current);
  }

  const snap = parseSnapshot(pre.snapshot) ?? {};
  const planObj = snap.plan as Row | undefined;
  if (planObj?.repo_plan === true) {
    return errorResponse("rejected", "Splitting steps is not supported for repo_plan runs.");
  }

  const pinned = pinnedPlanOf(snap, "?5");
  let bundleHead: { rev: number; layout: "tier2" | "tier3"; spec_path: string | null } | null = null;
  let legacyDoc: { rev: number; text: string } | null = null;
  if (pinned.kind === "bundle") {
    bundleHead = await db
      .prepare(`SELECT rev, layout, spec_path FROM plan_bundles WHERE task_id = ?1`)
      .bind(pre.task_id)
      .first<{ rev: number; layout: "tier2" | "tier3"; spec_path: string | null }>();
    if (!bundleHead || bundleHead.rev !== pinned.rev) {
      return errorResponse("conflict", "Pinned plan bundle revision is stale or purged.", current);
    }
  } else if (pinned.kind === "legacy") {
    legacyDoc = await db
      .prepare(`SELECT rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`)
      .bind(pre.task_id)
      .first<{ rev: number; text: string }>();
    if (!legacyDoc || legacyDoc.rev !== pinned.rev) {
      return errorResponse("conflict", "Pinned plan revision is stale or purged.", current);
    }
  }

  const cps = (
    await db
      .prepare(`SELECT n, title, state, "commit", epoch, at FROM checkpoints WHERE run_id = ?1 ORDER BY n`)
      .bind(params.id)
      .all<CheckpointInput>()
  ).results;
  const targetCp = cps.find((c) => c.n === parsed.stepN);
  if (!targetCp) return errorResponse("rejected", `Step S${parsed.stepN} does not exist.`);
  if (targetCp.state === "completed") {
    return errorResponse("rejected", `Cannot split completed checkpoint S${parsed.stepN}.`);
  }

  const minNewCount = parsed.mode === "manual" ? parsed.parts.length : 2;
  if (cps.length - 1 + minNewCount > LIMITS.planMaxSteps) {
    return errorResponse(
      "rejected",
      `Splitting S${parsed.stepN} exceeds ${LIMITS.planMaxSteps} steps. Run POST /v1/runs/:id/merge with mode 'continue' first to merge completed steps, then split.`,
      { total_steps: cps.length, max_steps: LIMITS.planMaxSteps },
    );
  }

  const CAN_SPLIT = `
    id = ?1
    AND state IN ('review', 'failed')
    AND phase = 'run'
    AND COALESCE(json_extract(snapshot, '$.plan.repo_plan'), 0) <> 1
    AND ${LIVE_TASK_SQL}
    AND ${ACTIVE_PEER_SQL}
    AND ${pinned.sql}
  `;
  const taskGuard = `id = (SELECT task_id FROM runs WHERE ${CAN_SPLIT}) AND deleted_at IS NULL AND "column" IN ('plan', 'ready', 'review')`;

  if (parsed.mode === "auto") {
    if (recoveryHooks.afterRead) await recoveryHooks.afterRead();
    const now = nowMs();
    const iso = nowIso();
    const snapNext = JSON.stringify({ ...snap, split: { step_n: parsed.stepN, hint: parsed.hint } });
    const eventText = `split_queued: S${parsed.stepN}`;
    // ?1 id, ?2 actor, ?3 now, ?4 iso, ?5 pinnedRev, ?6 snapNext, ?7 eventText
    const all = [params.id, principal!.id, now, iso, pinned.rev ?? 0, snapNext, eventText];
    const p = (sql: string) => prep(db, all, sql);

    const res = await db.batch([
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'column', "column", 'run', ?2, NULL, NULL, ?4 FROM tasks WHERE ${taskGuard}`),
      p(`UPDATE tasks SET "column" = 'run', rev = rev + 1, updated = ?4 WHERE ${taskGuard}`),
      p(`INSERT INTO run_events(run_id, epoch, kind, text, at)
         SELECT id, epoch, 'state', ?7, ?3 FROM runs WHERE ${CAN_SPLIT}`),
      p(`UPDATE runs
         SET state = 'queued', phase = 'split', snapshot = ?6,
             result = NULL, ended_at = NULL, lease_until = NULL, run_token_hash = NULL,
             refused_by = '[]', lost = 0, run_at = NULL, queued_at = ?3, progress_at = ?3,
             reason = NULL, answer = NULL
         WHERE ${CAN_SPLIT}
         RETURNING state, phase`),
    ]);
    const row = (res[res.length - 1].results as Row[])[0];
    if (!row) return classifyFailure(db, params.id);
    return json({ state: row.state, phase: row.phase });
  }

  const now = nowMs();
  const iso = nowIso();
  const taskId = pre.task_id as string;
  let oldRev = 0;
  let newRev = 1;
  let rebuiltFiles: Array<{ name: string; text: string }> | null = null;
  let rebuiltSpecPath: string | null = null;
  let rebuiltManifestJson: string | null = null;
  let rebuiltTotalBytes = 0;
  let rebuiltSha = "";
  let rebuiltPlanText: string | null = null;
  let newStepTitles: string[] = [];
  const nextSnapObj: Row = { ...snap };
  delete nextSnapObj.split;

  try {
    if (bundleHead) {
      const docs = (
        await db
          .prepare(`SELECT name, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> ''`)
          .bind(taskId)
          .all<{ name: string; text: string }>()
      ).results;
      const snapBundle = (planObj?.bundle as Row | undefined) ?? {};
      const specPath = bundleHead.spec_path ?? (typeof snapBundle.spec_path === "string" ? snapBundle.spec_path : null);
      const rebuilt =
        bundleHead.layout === "tier2"
          ? rebuildTier2(docs, { kind: "split", stepN: parsed.stepN, parts: parsed.parts, mode: "manual" }, specPath)
          : rebuildTier3(docs, { kind: "split", stepN: parsed.stepN, parts: parsed.parts, mode: "manual" }, specPath);
      if (rebuilt.files.length > LIMITS.planBundleFiles) {
        return errorResponse("too_large", `A bundle has at most ${LIMITS.planBundleFiles} files.`);
      }
      rebuiltTotalBytes = rebuilt.files.reduce((s, f) => s + utf8Bytes(f.text), 0);
      if (rebuiltTotalBytes > LIMITS.planBundleBytes) {
        return errorResponse("too_large", `Plan bundle exceeds ${LIMITS.planBundleBytes} bytes.`);
      }
      oldRev = bundleHead.rev;
      newRev = oldRev + 1;
      rebuiltFiles = rebuilt.files;
      rebuiltSpecPath = rebuilt.manifest.spec_path;
      rebuiltManifestJson = JSON.stringify(rebuilt.manifest);
      rebuiltSha = await sha256(rebuilt.files);
      newStepTitles = rebuilt.manifest.steps
        .slice(parsed.stepN - 1, parsed.stepN - 1 + parsed.parts.length)
        .map((s) => s.title);
      nextSnapObj.plan = {
        ...(planObj ?? {}),
        bundle: {
          ...snapBundle,
          rev: newRev,
          layout: bundleHead.layout,
          spec_path: rebuiltSpecPath,
          sha256: rebuiltSha,
          steps: rebuilt.manifest.steps,
        },
      };
    } else {
      if (!legacyDoc) {
        legacyDoc = await db
          .prepare(`SELECT rev, text FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name = ''`)
          .bind(taskId)
          .first<{ rev: number; text: string }>();
      }
      if (!legacyDoc) return errorResponse("rejected", "No plan document found to split.");
      const rebuilt = rebuildLegacyPlan(legacyDoc.text, {
        kind: "split",
        stepN: parsed.stepN,
        parts: parsed.parts,
        mode: "manual",
      });
      if (utf8Bytes(rebuilt.planText) > LIMITS.docBytes) {
        return errorResponse("too_large", `Plan exceeds ${LIMITS.docBytes} bytes.`);
      }
      oldRev = legacyDoc.rev;
      newRev = oldRev + 1;
      rebuiltPlanText = rebuilt.planText;
      newStepTitles = rebuilt.steps
        .slice(parsed.stepN - 1, parsed.stepN - 1 + parsed.parts.length)
        .map((s) => s.title);
      nextSnapObj.plan = { ...(planObj ?? {}), rev: newRev, text: rebuiltPlanText };
    }
  } catch (err) {
    if (err instanceof PlanRebuildError) return errorResponse("rejected", err.message);
    throw err;
  }

  const newCps = buildSplitCheckpoints(cps, parsed.stepN, newStepTitles, pre.epoch as number, now);
  if (recoveryHooks.afterRead) await recoveryHooks.afterRead();

  const newSnapJson = JSON.stringify(nextSnapObj);
  const newCpsJson = JSON.stringify(newCps);
  const appliedText = `split_applied: S${parsed.stepN} -> ${parsed.parts.length} parts (manual:${crypto.randomUUID().slice(0, 8)})`;
  // ?1 id, ?2 actor, ?3 now, ?4 iso, ?5 pinnedRev, ?6 taskId, ?7 newRev, ?8 oldRevStr, ?9 newRevStr, ?10 appliedText
  const baseAll = [
    params.id,
    principal!.id,
    now,
    iso,
    pinned.rev ?? oldRev,
    taskId,
    newRev,
    String(oldRev),
    String(newRev),
    appliedText,
  ];
  const p = (sql: string) => prep(db, baseAll, sql);
  const postRunExists = `EXISTS (
    SELECT 1 FROM runs WHERE id = ?1 AND state = 'queued' AND phase = 'run' AND queued_at = ?3
  ) AND EXISTS (
    SELECT 1 FROM run_events WHERE run_id = ?1 AND kind = 'state' AND text = ?10 AND at = ?3
  )`;

  const stmts: D1PreparedStatement[] = [
    p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'run', ?2, NULL, NULL, ?4 FROM tasks WHERE ${taskGuard}`),
    p(`UPDATE tasks SET "column" = 'run', rev = rev + 1, updated = ?4 WHERE ${taskGuard}`),
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', ?10, ?3 FROM runs WHERE ${CAN_SPLIT}`),
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', 'split manual -> queued', ?3 FROM runs WHERE ${CAN_SPLIT}`),
    db
      .prepare(
        `UPDATE runs
         SET state = 'queued', phase = 'run', snapshot = ?11, answer = NULL,
             result = NULL, ended_at = NULL, lease_until = NULL, run_token_hash = NULL,
             refused_by = '[]', lost = 0, run_at = NULL, queued_at = ?3, progress_at = ?3, reason = NULL
         WHERE ${CAN_SPLIT}
         RETURNING state, phase`,
      )
      .bind(...baseAll, newSnapJson),
  ];
  const runUpdateIdx = stmts.length - 1;

  if (bundleHead && rebuiltFiles) {
    stmts.push(p(`DELETE FROM task_docs WHERE task_id = ?6 AND kind = 'plan' AND name <> '' AND ${postRunExists}`));
    for (const f of rebuiltFiles) {
      stmts.push(
        db
          .prepare(
            `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by)
             SELECT ?6, 'plan', ?11, ?7, ?12, ?13, ?4, ?2 WHERE ${postRunExists}`,
          )
          .bind(...baseAll, f.name, f.text, utf8Bytes(f.text)),
      );
    }
    stmts.push(
      db
        .prepare(
          `UPDATE plan_bundles
           SET rev = ?7, layout = ?11, spec_path = ?12, manifest = ?13, total_bytes = ?14, sha256 = ?15, pushed_at = ?4, pushed_by = ?2
           WHERE task_id = ?6 AND rev = ?5 AND ${postRunExists}`,
        )
        .bind(...baseAll, bundleHead.layout, rebuiltSpecPath, rebuiltManifestJson, rebuiltTotalBytes, rebuiltSha),
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'doc', ?6, 'plan-bundle', ?8, ?9, ?2, NULL, NULL, ?4 WHERE ${postRunExists}`),
    );
  } else if (rebuiltPlanText !== null) {
    stmts.push(
      db
        .prepare(
          `UPDATE task_docs SET rev = ?7, text = ?11, size = ?12, updated = ?4, updated_by = ?2
           WHERE task_id = ?6 AND kind = 'plan' AND name = '' AND rev = ?5 AND ${postRunExists}`,
        )
        .bind(...baseAll, rebuiltPlanText, utf8Bytes(rebuiltPlanText)),
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'doc', ?6, 'plan', ?8, ?9, ?2, NULL, NULL, ?4 WHERE ${postRunExists}`),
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
         FROM json_each(?11)
         WHERE ${postRunExists}`,
      )
      .bind(...baseAll, newCpsJson),
  );

  const res = await db.batch(stmts);
  const row = (res[runUpdateIdx].results as Row[])[0];
  if (!row) return classifyFailure(db, params.id);
  return json({ state: row.state, phase: row.phase, rev: newRev, checkpoints: newCps });
};

export const runRecoveryHandlers: Record<string, Handler> = {
  "POST /v1/runs/:id/merge": merge,
  "POST /v1/runs/:id/resume": resume,
  "POST /v1/runs/:id/split": split,
};
