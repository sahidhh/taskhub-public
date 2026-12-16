// Run reads: GET /runs?state=&limit=&cursor= and GET /runs/:id. Scopes owner, device, web.
// Read routes: shadow mode does not refuse them. The run token hash is never returned.
// List order: newest first (run ids are ULIDs). Keyset paging on `id`: `cursor` = base64url {before_id}.
import { errorResponse } from "../errors";
import { PAGE } from "../generated/schema";
import { json, type Handler } from "../router";

type Row = Record<string, unknown>;

export const RUN_STATES = ["queued", "running", "needs-input", "review", "done", "failed", "rejected", "cancelled"] as const;

const LIST_COLS =
  "id, task_id, state, phase, result, runner, agent, model, project, attempt, lost, epoch, worker, lease_until, beat_at, progress_at, run_at, queued_at, started_at, ended_at, branch, pr_url, reason";
const ONE_COLS =
  "id, task_id, op_id, state, phase, result, runner, agent, model, project, attempt, lost, epoch, worker, lease_until, beat_at, progress_at, attempt_started, started_at, ended_at, run_at, snapshot, started, queued_at, mode, timeout_min, stale_min, day_cap, refused_by, branch, pr_url, fix_rounds, answer, reason, log_tail, base_sha";

const parse = (s: unknown, fallback: unknown) => {
  try {
    return typeof s === "string" ? JSON.parse(s) : fallback;
  } catch {
    return fallback;
  }
};
const b64 = (id: string) => btoa(JSON.stringify({ before_id: id })).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
function unb64(s: string): string | null {
  try {
    const o = JSON.parse(atob(s.replace(/-/g, "+").replace(/_/g, "/")));
    return typeof o?.before_id === "string" && o.before_id !== "" ? o.before_id : null;
  } catch {
    return null;
  }
}

const listRuns: Handler = async ({ env, url }) => {
  const p = url.searchParams;
  let limit: number = PAGE.runs.default;
  if (p.has("limit")) {
    const raw = p.get("limit")!;
    limit = /^\d+$/.test(raw) ? Number(raw) : NaN;
    if (!(limit >= 1 && limit <= PAGE.runs.max)) {
      return errorResponse("rejected", `limit must be an integer from 1 to ${PAGE.runs.max}.`);
    }
  }
  const where: string[] = [];
  const binds: unknown[] = [];
  if (p.has("state")) {
    const s = p.get("state")!;
    if (!(RUN_STATES as readonly string[]).includes(s)) {
      return errorResponse("rejected", `state must be one of: ${RUN_STATES.join(", ")}.`);
    }
    where.push(`state = ?${binds.push(s)}`);
  }
  if (p.has("cursor")) {
    const c = unb64(p.get("cursor")!);
    if (c === null) return errorResponse("rejected", "cursor is not valid.");
    where.push(`id < ?${binds.push(c)}`);
  }
  const rows = (
    await env.DB.prepare(
      `SELECT ${LIST_COLS} FROM runs ${where.length ? "WHERE " + where.join(" AND ") : ""} ORDER BY id DESC LIMIT ${limit + 1}`,
    )
      .bind(...binds)
      .all<Row>()
  ).results;
  const more = rows.length > limit;
  const page = more ? rows.slice(0, limit) : rows;
  return json({ runs: page, next_cursor: more ? b64(page[page.length - 1].id as string) : null });
};

const getRun: Handler = async ({ env, params }) => {
  const id = params.id;
  const [r, c, e] = await env.DB.batch([
    env.DB.prepare(`SELECT ${ONE_COLS} FROM runs WHERE id = ?1`).bind(id),
    env.DB.prepare(`SELECT n, title, state, "commit", epoch, at FROM checkpoints WHERE run_id = ?1 ORDER BY n`).bind(id),
    env.DB.prepare(`SELECT seq, epoch, kind, text, at FROM run_events WHERE run_id = ?1 ORDER BY seq`).bind(id),
  ]);
  const run = (r.results as Row[])[0];
  if (!run) return errorResponse("not_found", "No such run.");
  return json({
    run: { ...run, snapshot: parse(run.snapshot, null), refused_by: parse(run.refused_by, []) },
    checkpoints: c.results,
    events: e.results,
  });
};

export const runReadHandlers: Record<string, Handler> = {
  "GET /v1/runs": listRuns,
  "GET /v1/runs/:id": getRun,
};
