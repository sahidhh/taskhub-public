// Claim SQL (normative) with the known fixes.
// Positional binds: ?1 worker, ?2 now_ms, ?3 runner_cfg JSON, ?4 token hash, ?5 resume_only (0/1),
// ?6 UTC day, ?7 global cap, ?8 has_step_runner (0/1), then the four lists from ?9 (projects, runners, agent_pairs, model_pairs).

export const GLOBAL_DAILY_CAP = 10;
export const MAX_BOUND_PARAMS = 100;
export const FIXED_PARAMS = 8;

export type ClaimLists = { projects: string[]; runners: string[]; agent_pairs: string[]; model_pairs: string[] };

/** Number of bound values the claim statements use. */
export const paramCount = (l: ClaimLists) =>
  FIXED_PARAMS + l.projects.length + l.runners.length + l.agent_pairs.length + l.model_pairs.length;

export function claimBinds(l: ClaimLists, w: string, now: number, cfg: string, hash: string, resumeOnly: boolean, day: string, hasStepRunner: boolean): unknown[] {
  return [w, now, cfg, hash, resumeOnly ? 1 : 0, day, GLOBAL_DAILY_CAP, hasStepRunner ? 1 : 0, ...l.projects, ...l.runners, ...l.agent_pairs, ...l.model_pairs];
}

const marks = (from: number, n: number) => Array.from({ length: n }, (_, i) => `?${from + i}`).join(",");

// Cap check for one row: resumes pass; a first claim needs both caps open.
const capOk = (project: string, dayCap: string) =>
  `(COALESCE((SELECT n FROM counters WHERE day = ?6 AND "key" = 'runs'), 0) < ?7
    AND COALESCE((SELECT n FROM counters WHERE day = ?6 AND "key" = 'runs:' || ${project}), 0) < COALESCE(${dayCap}, 1000000))`;

// The runner name is quoted in the JSON path (the name regex allows a dot).
const cfgPath = (k: string) => `json_extract(?3, '$."' || runner || '".${k}')`;
// the smaller of the runner entry and the project limit. Scalar MIN gives NULL on any NULL, so COALESCE both ways.
const limit = (k: string) => `(SELECT json_extract(p.limits, '$.${k}') FROM projects p WHERE p.id = runs.project)`;
const minOf = (k: string) => `MIN(COALESCE(${cfgPath(k)}, ${limit(k)}), COALESCE(${limit(k)}, ${cfgPath(k)}))`;

function filters(l: ClaimLists): string {
  let i = 9;
  const take = (n: number) => {
    const s = marks(i, n);
    i += n;
    return s;
  };
  return `r.state = 'queued' AND (r.run_at IS NULL OR r.run_at <= ?2)
               AND r.project IN (${take(l.projects.length)})
               AND r.runner IN (${take(l.runners.length)})
               AND (r.agent IS NULL OR r.runner || ':' || r.agent IN (${take(l.agent_pairs.length)}))
               AND (r.model IS NULL OR r.runner || ':' || r.model IN (${take(l.model_pairs.length)}))
               AND instr(r.refused_by, '"' || ?1 || '"') = 0
               AND (?5 = 0 OR r.started = 1)
               AND (r.phase NOT IN ('split','plan') OR ?8 = 1)
               AND NOT EXISTS (SELECT 1 FROM tasks t, json_each(t.blocked_by) j JOIN tasks b ON b.id = j.value
                                WHERE t.id = r.task_id AND b.status IS NOT 'done')`;
}

/** The claim UPDATE (RETURNING *), the two counter upserts (first claims only), the state event, the SELECT. */
export function claimSql(l: ClaimLists): { update: string; rest: string[]; none: string } {
  const f = filters(l);
  const byHash = `FROM runs WHERE run_token_hash = ?4 AND attempt = 1`;
  return {
    update: `UPDATE runs SET state = 'running', worker = ?1, epoch = epoch + 1, attempt = attempt + 1, started = 1,
       mode = ${cfgPath("mode")},
       timeout_min = ${minOf("timeout_min")},
       stale_min = ${minOf("stale_min")},
       lease_until = ?2 + 300000, beat_at = ?2, progress_at = ?2, attempt_started = ?2,
       started_at = COALESCE(started_at, ?2), run_token_hash = ?4
 WHERE id = (SELECT r.id FROM runs r WHERE ${f}
               AND (r.started = 1 OR ${capOk("r.project", "r.day_cap")})
             ORDER BY r.run_at, r.id LIMIT 1)
   AND state = 'queued'
   AND (started = 1 OR ${capOk("project", "day_cap")})`,
    rest: [
      `INSERT INTO counters(day, "key", n) SELECT ?6, 'runs', 1 ${byHash} ON CONFLICT(day, "key") DO UPDATE SET n = n + 1`,
      `INSERT INTO counters(day, "key", n) SELECT ?6, 'runs:' || project, 1 ${byHash} ON CONFLICT(day, "key") DO UPDATE SET n = n + 1`,
      `INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', 'claimed by ' || worker, ?2 FROM runs WHERE run_token_hash = ?4`,
      `SELECT * FROM runs WHERE run_token_hash = ?4`,
    ],
    // No row claimed: a fresh run that passes every filter must have been held back by a cap.
    none: `SELECT 1 AS x FROM runs r WHERE ${f} AND r.started = 0 LIMIT 1`,
  };
}
