// Human run actions: POST /runs/:id/cancel, /accept, /reject. Scopes owner, device, web.
// Each action is one db.batch. The task statements come first, guarded by the run row still being in the
// expected state; the run UPDATE comes last. A task moves only while it is in Run or Review (manual move wins).
import { nowIso, nowMs } from "../clock";
import { LIMITS } from "../generated/schema";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";

const REASON_MAX = 2000;
type Row = Record<string, unknown>;

async function reasonOf(request: Request): Promise<string | Response> {
  let v: unknown = null;
  try {
    v = await request.json();
  } catch {
    v = null;
  }
  const r = v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Row).reason : undefined;
  if (typeof r !== "string" || r.trim() === "" || r.length > REASON_MAX) {
    return errorResponse("rejected", `reason is required: a non-empty string of at most ${REASON_MAX} characters.`);
  }
  return r;
}

/** Error for an action that changed no run row: 404 unknown run, 409 wrong state. One read, no write. */
async function stateFailure(db: D1Database, id: string, want: string): Promise<Response> {
  const cur = await db.prepare(`SELECT state FROM runs WHERE id = ?1`).bind(id).first<{ state: string }>();
  if (!cur) return errorResponse("not_found", "No such run.");
  return errorResponse("conflict", `The run is ${cur.state}, not ${want}.`, { state: cur.state });
}

type Plan = {
  from: string[]; // run states the action accepts
  to: string; // new run state (also stored as result)
  task: { cols: string[]; to: string; set: string } | null; // task columns that may move, target, extra SET
  note: boolean; // append `Run rejected: <reason>` to the task body
  want: string;
};

/** Batch order: change rows, task UPDATE (both while the run is still in `from`), event row, run UPDATE. */
async function act(db: D1Database, id: string, actor: string, reason: string | null, o: Plan): Promise<Response> {
  const now = nowMs();
  const iso = nowIso();
  // ?1 run id, ?2 actor, ?3 now ms, ?4 now ISO, ?5 today, ?6 reason or NULL
  // D1 wants exactly as many binds as the highest ?N in the statement.
  const all = [id, actor, now, iso, iso.slice(0, 10), reason];
  const p = (sql: string) => db.prepare(sql).bind(...all.slice(0, Math.max(...[...sql.matchAll(/\?(\d)/g)].map((m) => Number(m[1])))));
  const inList = (l: string[]) => l.map((s) => `'${s}'`).join(", ");
  const runIn = `id = ?1 AND state IN (${inList(o.from)})`;
  const stmts: D1PreparedStatement[] = [];
  const grown = `(CASE WHEN trim(body, ' ' || char(9, 10, 13)) = '' THEN 'Run rejected: ' || ?6 || char(10)
    ELSE rtrim(body, char(10)) || char(10) || char(10) || 'Run rejected: ' || ?6 || char(10) END)`;
  const fits = `length(CAST(${grown} AS BLOB)) <= ${LIMITS.bodyBytes}`;
  if (o.task) {
    const t = o.task;
    const live = `id = (SELECT task_id FROM runs WHERE ${runIn}) AND deleted_at IS NULL AND "column" IN (${inList(t.cols)})`;
    stmts.push(
      p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'task', id, 'column', "column", '${t.to}', ?2, NULL, NULL, ?4 FROM tasks WHERE ${live} AND "column" <> '${t.to}'`),
    );
    if (o.to === "done") {
      stmts.push(
        p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
           SELECT 'task', id, 'status', status, 'done', ?2, NULL, NULL, ?4 FROM tasks WHERE ${live}`),
      );
    }
    if (o.note) {
      stmts.push(
        p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
           SELECT 'task', id, 'note', NULL, 'Run rejected: ' || ?6, ?2, NULL, NULL, ?4 FROM tasks WHERE ${live} AND ${fits}`),
      );
    }
    const bodySet = o.note
      ? `, body = CASE WHEN ${fits} THEN ${grown} ELSE body END, body_rev = CASE WHEN ${fits} THEN body_rev + 1 ELSE body_rev END`
      : "";
    stmts.push(p(`UPDATE tasks SET "column" = '${t.to}'${t.set}${bodySet}, rev = rev + 1, updated = ?4 WHERE ${live}`));
  }
  stmts.push(
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', '${o.to}', ?3 FROM runs WHERE ${runIn}`),
    p(`UPDATE runs SET state = '${o.to}', result = '${o.to}', reason = COALESCE(?6, reason), ended_at = ?3,
              lease_until = NULL, run_token_hash = NULL
        WHERE ${runIn} RETURNING state`),
  );
  const res = await db.batch(stmts);
  if (!(res[res.length - 1].results as Row[])[0]) return stateFailure(db, id, o.want);
  return json({ state: o.to });
}

/** Cancel: queued, running or needs-input -> cancelled; a recovery phase returns to review. */
const cancel: Handler = async ({ env, params, principal }) => {
  const now = nowMs();
  const iso = nowIso();
  const all = [params.id, principal!.id, now, iso];
  const p = (sql: string) => env.DB.prepare(sql).bind(...all.slice(0, Math.max(...[...sql.matchAll(/\?(\d)/g)].map((m) => Number(m[1])))));
  const standard = `id = ?1 AND state IN ('queued', 'running', 'needs-input') AND phase = 'run'`;
  const recovery = `id = ?1 AND state IN ('queued', 'running', 'needs-input') AND phase NOT IN ('run', 'plan')`;
  const planPh = `id = ?1 AND state IN ('queued', 'running', 'needs-input') AND phase = 'plan'`;
  const planLive = `id = (SELECT task_id FROM runs WHERE ${planPh}) AND deleted_at IS NULL AND "column" = 'run'`;
  const stdLive = `id = (SELECT task_id FROM runs WHERE ${standard}) AND deleted_at IS NULL AND "column" = 'run'`;
  const recLive = `id = (SELECT task_id FROM runs WHERE ${recovery}) AND deleted_at IS NULL AND "column" = 'run'`;
  const stripSplit = `CASE WHEN snapshot IS NOT NULL AND json_extract(snapshot, '$.split') IS NOT NULL THEN json_remove(snapshot, '$.split') ELSE snapshot END`;
  const res = await env.DB.batch([
    p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'ready', ?2, NULL, NULL, ?4 FROM tasks WHERE ${stdLive} AND "column" <> 'ready'`),
    p(`UPDATE tasks SET "column" = 'ready', rev = rev + 1, updated = ?4 WHERE ${stdLive}`),
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', 'cancelled', ?3 FROM runs WHERE ${standard}`),
    p(`UPDATE runs SET state = 'cancelled', result = 'cancelled', ended_at = ?3, lease_until = NULL, run_token_hash = NULL WHERE ${standard} RETURNING state, phase`),
    p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'review', ?2, NULL, NULL, ?4 FROM tasks WHERE ${recLive} AND "column" <> 'review'`),
    p(`UPDATE tasks SET "column" = 'review', rev = rev + 1, updated = ?4 WHERE ${recLive}`),
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', 'recovery_abort: cancelled', ?3 FROM runs WHERE ${recovery}`),
    p(`UPDATE runs SET state = 'review', result = 'review', phase = 'run', ended_at = NULL, lease_until = NULL, run_token_hash = NULL,
              reason = 'recovery cancelled', snapshot = ${stripSplit} WHERE ${recovery} RETURNING state, phase`),
    p(`INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT 'task', id, 'column', "column", 'plan', ?2, NULL, NULL, ?4 FROM tasks WHERE ${planLive}`),
    p(`UPDATE tasks SET "column" = 'plan', rev = rev + 1, updated = ?4 WHERE ${planLive}`),
    p(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', 'cancelled', ?3 FROM runs WHERE ${planPh}`),
    p(`UPDATE runs SET state = 'cancelled', result = 'cancelled', ended_at = ?3, lease_until = NULL, run_token_hash = NULL WHERE ${planPh} RETURNING state, phase`),
  ]);
  const row = (res[3].results as Row[])[0] ?? (res[7].results as Row[])[0] ?? (res[11].results as Row[])[0];
  if (!row) return stateFailure(env.DB, params.id, "queued, running or needs-input");
  return json({ state: row.state, phase: row.phase ?? "run" });
};

/** Accept: review -> done. The task closes: column Done, status done, completed_on today. */
const accept: Handler = ({ env, params, principal }) =>
  act(env.DB, params.id, principal!.id, null, {
    from: ["review"],
    to: "done",
    task: { cols: ["run", "review"], to: "done", set: `, status = 'done', completed_on = ?5` },
    note: false,
    want: "review",
  });

/** Reject {reason}: review -> rejected. The reason becomes a note on the task and the task goes to Plan. */
const reject: Handler = async ({ request, env, params, principal }) => {
  const reason = await reasonOf(request);
  if (reason instanceof Response) return reason;
  return act(env.DB, params.id, principal!.id, reason, {
    from: ["review"],
    to: "rejected",
    task: { cols: ["run", "review"], to: "plan", set: "" },
    note: true,
    want: "review",
  });
};

export const runHumanHandlers: Record<string, Handler> = {
  "POST /v1/runs/:id/cancel": cancel,
  "POST /v1/runs/:id/accept": accept,
  "POST /v1/runs/:id/reject": reject,
};
