// Requeue of expired leases. Used by the claim batch and by the cron.
// One batch, three steps in this order: (a) timeout fail, (b) lease x3 fail, (c) requeue with lost + 1.
// Each step logs its `state` event first, then updates, both under the same WHERE.
// Every UPDATE has RETURNING, so the caller knows which runs it changed.

import { NON_RECOVERY_PHASES_SQL } from "../logic/states";

export type EndedRow = { id: string; task_id: string | null; worker: string | null; reason: string | null; lost: number; project: string | null };

/** Default `max_attempts`; a project `limits.max_attempts` overrides it. */
export const DEFAULT_MAX_ATTEMPTS = 3;

const EXPIRED = `state = 'running' AND lease_until IS NOT NULL AND lease_until < ?1`;
const TIMED_OUT = `timeout_min IS NOT NULL AND attempt_started IS NOT NULL AND attempt_started + timeout_min * 60000 < ?1`;
const MAX = `COALESCE((SELECT json_extract(p.limits, '$.max_attempts') FROM projects p WHERE p.id = runs.project), ${DEFAULT_MAX_ATTEMPTS})`;

const step = (cond: string, text: string, set: string) => [
  `INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', '${text}', ?1 FROM runs WHERE ${cond}`,
  `UPDATE runs SET ${set} WHERE ${cond} RETURNING id, task_id, worker, reason, lost, project`,
];

const ENDED = `state = 'failed', result = 'failed', ended_at = ?1, lease_until = NULL, run_token_hash = NULL`;
const STRIP_SPLIT = `CASE WHEN snapshot IS NOT NULL AND json_extract(snapshot, '$.split') IS NOT NULL THEN json_remove(snapshot, '$.split') ELSE snapshot END`;

/** Statements for one requeue pass at `nowMs`. The UPDATE results sit at the indexes in `at`. */
export function requeueStatements(
  db: D1Database,
  nowMs: number,
  nowIso: string = new Date(nowMs).toISOString(),
  bootWorker: string | null = null,
) {
  const reclaim = bootWorker ? `(${EXPIRED} OR (state = 'running' AND worker = ?3))` : EXPIRED;
  const timeoutCond = `${reclaim} AND ${TIMED_OUT} AND phase IN (${NON_RECOVERY_PHASES_SQL})`;
  const lost3Cond = `${reclaim} AND lost + 1 >= ${MAX} AND phase IN (${NON_RECOVERY_PHASES_SQL})`;
  const requeueCond = `${reclaim} AND lost + 1 < ${MAX} AND NOT (${TIMED_OUT})`;
  const recAbortCond = `${reclaim} AND phase NOT IN (${NON_RECOVERY_PHASES_SQL}) AND (${TIMED_OUT} OR lost + 1 >= ${MAX})`;
  const recReason = `CASE WHEN ${TIMED_OUT} THEN 'recovery timeout' ELSE 'recovery lease expired x3' END`;
  const sql = [
    ...step(timeoutCond, "timeout", `${ENDED}, reason = 'timeout'`),
    ...step(lost3Cond, "lease expired x3", `${ENDED}, reason = 'lease expired x3', lost = lost + 1`),
    ...step(requeueCond, "lease expired", `state = 'queued', lost = lost + 1, lease_until = NULL, run_token_hash = NULL`),
    `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
     SELECT 'task', t.id, 'column', t."column", 'review', 'hub', NULL, NULL, ?2
       FROM tasks t WHERE t.id IN (SELECT task_id FROM runs WHERE ${recAbortCond}) AND t.deleted_at IS NULL AND t."column" = 'run'`,
    `UPDATE tasks SET "column" = 'review', rev = rev + 1, updated = ?2
      WHERE id IN (SELECT task_id FROM runs WHERE ${recAbortCond}) AND deleted_at IS NULL AND "column" = 'run'`,
    `INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', ${recReason}, ?1 FROM runs WHERE ${recAbortCond}`,
    `UPDATE runs SET state = 'review', result = 'review', phase = 'run', ended_at = NULL, lease_until = NULL, run_token_hash = NULL,
                 reason = ${recReason}, lost = CASE WHEN ${TIMED_OUT} THEN lost ELSE lost + 1 END, snapshot = ${STRIP_SPLIT}
      WHERE ${recAbortCond} RETURNING id, task_id, worker, reason, lost, project`,
  ];
  const binds = [nowMs, nowIso, bootWorker];
  const prep = (s: string) => {
    const max = Math.max(...[...s.matchAll(/\?(\d+)/g)].map((m) => Number(m[1])));
    return db.prepare(s).bind(...binds.slice(0, max));
  };
  return {
    statements: sql.map(prep),
    at: { timeout: 1, lost3: 3, requeued: 5, recAborted: 9 },
  };
}
