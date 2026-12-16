// 5-minute cron. Core jobs: purge receipts, errors and soft-deleted tasks.
// Each job is one statement or one batch, safe to run twice. A failing job is logged and the next job still runs.
import { logError } from "./errlog";
import type { Env } from "./index";
import { NON_RECOVERY_PHASES_SQL } from "./logic/states";
import { alertOnce, alertRecAborted, runRequeue, settleFailedRun } from "./runs/outcome";
import { GLOBAL_DAILY_CAP } from "./sql/claim";
import type { EndedRow } from "./sql/requeue";
import { utcDay } from "./ntfy";

const DAY_MS = 24 * 60 * 60 * 1000;
export const RECEIPT_DAYS = 90;
export const ERROR_DAYS = 30;
export const DELETED_TASK_DAYS = 30;
export const RUN_RETENTION_DAYS = 90;
export const UNCLAIMED_MIN = 30;
export const SWEEP_HOURS = 24;
export const PLAN_BUNDLE_DAYS = 14;

type Job = { name: string; run: (env: Env, now: number) => Promise<void> };

const purgeReceipts: Job["run"] = async (env, now) => {
  await env.DB.prepare(`DELETE FROM outbox_receipts WHERE at < ?1`).bind(now - RECEIPT_DAYS * DAY_MS).run();
};

const purgeErrors: Job["run"] = async (env, now) => {
  await env.DB.prepare(`DELETE FROM errors WHERE at < ?1`).bind(now - ERROR_DAYS * DAY_MS).run();
};

// Restore keeps deleted_at >= cutoff, so purge takes the strict opposite: deleted_at < cutoff.
// One batch: redact changes (task and its docs), delete docs, delete tasks. Each statement selects
// the expired tasks itself, and the tasks row goes last, so a half-run state is still safe to repeat.
const purgeDeletedTasks: Job["run"] = async (env, now) => {
  const cutoff = new Date(now - DELETED_TASK_DAYS * DAY_MS).toISOString();
  const expired = `SELECT id FROM tasks WHERE deleted_at IS NOT NULL AND deleted_at < ?1`;
  await env.DB.batch([
    env.DB
      .prepare(
        `UPDATE changes SET old = NULL, new = NULL
          WHERE entity_id IN (${expired}) AND entity IN ('task', 'doc') AND (old IS NOT NULL OR new IS NOT NULL)`,
      )
      .bind(cutoff),
    env.DB.prepare(`DELETE FROM task_docs WHERE task_id IN (${expired})`).bind(cutoff),
    env.DB.prepare(`DELETE FROM plan_bundles WHERE task_id IN (${expired})`).bind(cutoff),
    env.DB.prepare(`DELETE FROM tasks WHERE deleted_at IS NOT NULL AND deleted_at < ?1`).bind(cutoff),
  ]);
};

// a bundle goes 14 days after its task is done. completed_on is a UTC date, so the cutoff is a date
// and the test is strict: done exactly 14 days ago stays, 15 days ago goes. File rows are kind 'plan' with a
// name; the legacy plan doc (name = '') stays. One batch keyed by task_id; the header row goes last, so a
// half-run state still selects the same tasks on the next run.
const purgePlanBundles: Job["run"] = async (env, now) => {
  const cutoff = new Date(now - PLAN_BUNDLE_DAYS * DAY_MS).toISOString().slice(0, 10);
  const expired = `SELECT id FROM tasks WHERE status = 'done' AND COALESCE(completed_on, substr(updated, 1, 10)) < ?1`;
  await env.DB.batch([
    env.DB.prepare(`DELETE FROM task_docs WHERE kind = 'plan' AND name <> '' AND task_id IN (${expired})`).bind(cutoff),
    env.DB.prepare(`DELETE FROM plan_bundles WHERE task_id IN (${expired})`).bind(cutoff),
  ]);
};

export const CORE_JOBS: Job[] = [
  { name: "purge_receipts", run: purgeReceipts },
  { name: "purge_errors", run: purgeErrors },
  { name: "purge_deleted_tasks", run: purgeDeletedTasks },
  { name: "purge_plan_bundles", run: purgePlanBundles },
];

// Requeue expired leases: the same statements and follow-ups as the claim path.
const requeueRuns: Job["run"] = async (env, now) => {
  await runRequeue(env, now);
};

//  risk: a crash between the requeue UPDATE, the task move and the alert leaves a failed run whose task
// is still in Run or Review, or without its `failed` alert. settleFailedRun repeats both under the same SQL guards
// (task moves only while the run is `failed` and the task is in Run or Review; the alert marker keeps it once).
// Only system failures of the last day, and only when the task has no newer live run (a manual re-run wins).
const sweepFailedRuns: Job["run"] = async (env, now) => {
  const cutoff = now - SWEEP_HOURS * 60 * 60 * 1000;
  const rows = (
    await env.DB.prepare(
      `SELECT r.id, r.task_id, r.worker, r.reason, r.lost, r.project FROM runs r
        WHERE r.state = 'failed' AND r.phase IN (${NON_RECOVERY_PHASES_SQL}) AND r.reason IN ('timeout', 'lease expired x3')
          AND r.ended_at IS NOT NULL AND r.ended_at >= ?1
          AND (NOT EXISTS (SELECT 1 FROM run_events e WHERE e.run_id = r.id AND e.kind = 'notified' AND e.text = 'failed')
               OR EXISTS (SELECT 1 FROM tasks t WHERE t.id = r.task_id AND t.deleted_at IS NULL AND t."column" IN ('run', 'review')))
          AND NOT EXISTS (SELECT 1 FROM runs o WHERE o.task_id = r.task_id AND o.id != r.id
                           AND o.state IN ('queued', 'running', 'needs-input', 'review'))
        ORDER BY r.id LIMIT 50`,
    )
      .bind(cutoff)
      .all<EndedRow>()
  ).results;
  for (const r of rows) await settleFailedRun(env, r);

  const recRows = (
    await env.DB.prepare(
      `SELECT r.id, r.task_id, r.worker, r.reason, r.lost, r.project FROM runs r
        WHERE r.state = 'review' AND r.reason IN ('recovery timeout', 'recovery lease expired x3')
          AND r.progress_at IS NOT NULL AND r.progress_at >= ?1
          AND (NOT EXISTS (SELECT 1 FROM run_events e WHERE e.run_id = r.id AND e.kind = 'notified' AND e.text = 'review')
               OR EXISTS (SELECT 1 FROM tasks t WHERE t.id = r.task_id AND t.deleted_at IS NULL AND t."column" = 'run'))
          AND NOT EXISTS (SELECT 1 FROM runs o WHERE o.task_id = r.task_id AND o.id != r.id
                           AND o.state IN ('queued', 'running', 'needs-input', 'review'))
        ORDER BY r.id LIMIT 50`,
    )
      .bind(cutoff)
      .all<EndedRow>()
  ).results;
  const iso = new Date(now).toISOString();
  for (const r of recRows) {
    if (r.task_id) {
      const live = `id = ?2 AND deleted_at IS NULL AND "column" = 'run' AND EXISTS (SELECT 1 FROM runs WHERE id = ?1 AND state = 'review')`;
      await env.DB.batch([
        env.DB.prepare(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at) SELECT 'task', id, 'column', "column", 'review', 'hub', NULL, NULL, ?3 FROM tasks WHERE ${live}`).bind(r.id, r.task_id, iso),
        env.DB.prepare(`UPDATE tasks SET "column" = 'review', rev = rev + 1, updated = ?3 WHERE ${live}`).bind(r.id, r.task_id, iso),
      ]);
    }
    await alertRecAborted(env, r);
  }
};

// 90 days after the run ended. One batch; a rerun is safe.
const purgeRunData: Job["run"] = async (env, now) => {
  const ended = `SELECT id FROM runs WHERE ended_at IS NOT NULL AND ended_at < ?1
                   AND state IN ('failed', 'rejected', 'cancelled', 'done')`;
  const cutoff = now - RUN_RETENTION_DAYS * DAY_MS;
  await env.DB.batch([
    env.DB.prepare(`DELETE FROM run_events WHERE run_id IN (${ended})`).bind(cutoff),
    env.DB.prepare(`DELETE FROM checkpoints WHERE run_id IN (${ended})`).bind(cutoff),
  ]);
};

// Unclaimed: queued 30 min after max(run_at, queued_at), no undone blocker, no reached cap.
// A resume (started = 1) ignores caps, as in the claim. One SELECT, then one marker-guarded ntfy per run.
const alertUnclaimed: Job["run"] = async (env, now) => {
  const day = utcDay(now);
  const cap = (key: string, limit: string) => `COALESCE((SELECT n FROM counters WHERE day = ?2 AND "key" = ${key}), 0) >= ${limit}`;
  const rows = (
    await env.DB.prepare(
      `SELECT r.id, r.runner, t.code FROM runs r LEFT JOIN tasks t ON t.id = r.task_id
        WHERE r.state = 'queued'
          AND MAX(COALESCE(r.run_at, r.queued_at), COALESCE(r.queued_at, r.run_at)) <= ?1
          AND NOT EXISTS (SELECT 1 FROM tasks x, json_each(x.blocked_by) j JOIN tasks b ON b.id = j.value
                           WHERE x.id = r.task_id AND b.status IS NOT 'done')
          AND NOT (r.started = 0 AND (${cap(`'runs'`, "?3")} OR ${cap(`'runs:' || r.project`, "COALESCE(r.day_cap, 1000000)")}))
        ORDER BY r.id LIMIT 50`,
    )
      .bind(now - UNCLAIMED_MIN * 60 * 1000, day, GLOBAL_DAILY_CAP)
      .all<{ id: string; runner: string | null; code: number | null }>()
  ).results;
  for (const r of rows) {
    await alertOnce(env, "taskhub-ops", r.id, "unclaimed", "No worker", `#${r.code ?? "?"} has no worker for runner ${r.runner ?? "?"}`);
  }
};

export const RUN_JOBS: Job[] = [
  { name: "requeue_runs", run: requeueRuns },
  { name: "sweep_failed_runs", run: sweepFailedRuns },
  { name: "purge_run_data", run: purgeRunData },
  { name: "alert_unclaimed", run: alertUnclaimed },
];

const TRANSIENT_D1 = /Network connection lost|D1_ERROR.*(reset|timeout)/;
const RETRY_DELAY_MS = 250;
const errMessage = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** Run every core job. `now` is epoch ms. Never throws. */
export async function runCron(env: Env, now: number): Promise<void> {
  for (const job of [...CORE_JOBS, ...RUN_JOBS]) {
    try {
      try {
        await job.run(env, now);
      } catch (e) {
        if (!TRANSIENT_D1.test(errMessage(e))) throw e;
        await new Promise((r) => setTimeout(r, RETRY_DELAY_MS));
        await job.run(env, now); // jobs are idempotent; only a failing retry is logged
      }
    } catch (e) {
      await logError(env, "cron", `cron_${job.name}`, errMessage(e));
    }
  }
}
