// GET /v1/tasks (list, filters, search, paging) and GET /v1/tasks/:id.
// Read only. Deleted tasks are hidden. Values come out in the op shape: booleans as true/false,
// `delegate` as true or null, `checks` and `blocked_by` as arrays.
import { FIELDS, PAGE } from "../generated/schema";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";
import { isRestrictedService } from "../scopes";
import { TASK_PLAIN } from "./changes";

type Row = Record<string, unknown>;

const BOOL = new Set(["on_deck", "private", "inbox"]);
const LISTS = new Set(["checks", "blocked_by"]);
const FIELD_SET = new Set<string>(FIELDS);
/** Default list columns: everything except the body (body off unless `fields` asks). */
const DEFAULT_FIELDS = (FIELDS as readonly string[]).filter((f) => f !== "body");
const FILTERS = ["status", "section", "column", "project"] as const;

/** One DB row as the API shows it. Only the asked fields; `id` is always there. */
export function taskView(row: Row, fields: readonly string[]): Row {
  const out: Row = { id: row.id };
  for (const f of fields) {
    const v = row[f];
    if (BOOL.has(f)) out[f] = v === null || v === undefined ? false : v !== 0;
    else if (f === "delegate") out[f] = v === null || v === undefined ? null : true;
    else if (LISTS.has(f)) out[f] = typeof v === "string" ? JSON.parse(v) : [];
    else out[f] = v ?? null;
  }
  return out;
}

const b64 = (o: unknown) => btoa(JSON.stringify(o)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
function unb64(s: string): { after_id: string; seq: number } | null {
  try {
    const o = JSON.parse(atob(s.replace(/-/g, "+").replace(/_/g, "/")));
    return typeof o?.after_id === "string" && Number.isInteger(o?.seq) && o.seq >= 0 ? o : null;
  } catch {
    return null;
  }
}

const likeEscape = (s: string) => s.replace(/[\\%_]/g, (c) => `\\${c}`);
const quote = (c: string) => `"${c}"`;

export const taskHandlers: Record<string, Handler> = {
  "GET /v1/tasks": async ({ env, url, principal }) => {
    const restricted = isRestrictedService(principal?.scope);
    const p = url.searchParams;

    let limit: number = PAGE.tasks.default;
    if (p.has("limit")) {
      const raw = p.get("limit")!;
      limit = /^\d+$/.test(raw) ? Number(raw) : NaN;
      if (!(limit >= 1 && limit <= PAGE.tasks.max)) {
        return errorResponse("rejected", `limit must be an integer from 1 to ${PAGE.tasks.max}.`);
      }
    }

    // A restricted token sees the same plain fields in the list as in the change feed (U2).
    const META = new Set(["id", "created", "updated"]);
    const plainOnly = (f: string) => META.has(f) || TASK_PLAIN.has(f);
    let fields: readonly string[] = restricted ? DEFAULT_FIELDS.filter(plainOnly) : DEFAULT_FIELDS;
    if (p.has("fields")) {
      fields = p.get("fields")!.split(",").map((s) => s.trim()).filter(Boolean);
      const bad = fields.find((f) => !FIELD_SET.has(f));
      if (bad !== undefined || fields.length === 0) {
        return errorResponse("rejected", `fields: unknown field "${bad ?? ""}".`);
      }
      if (restricted && fields.includes("body")) {
        return errorResponse("rejected", "fields: body is not available to this token.");
      }
      const hidden = restricted ? fields.find((f) => !plainOnly(f)) : undefined;
      if (hidden !== undefined) {
        return errorResponse("rejected", `fields: ${hidden} is not available to this token.`);
      }
    }

    let afterId = "";
    let seq: number | null = null;
    if (p.has("cursor")) {
      const c = unb64(p.get("cursor")!);
      if (!c) return errorResponse("rejected", "cursor is not valid.");
      afterId = c.after_id;
      seq = c.seq;
    }

    const where = ["deleted_at IS NULL", "id > ?"];
    if (restricted) where.push("COALESCE(private, 0) = 0");
    const binds: unknown[] = [afterId];
    for (const f of FILTERS) {
      if (p.has(f)) {
        where.push(`${quote(f)} = ?`);
        binds.push(p.get(f));
      }
    }
    const q = p.get("q");
    if (q) {
      const pat = `%${likeEscape(q)}%`;
      // A restricted token never matches on body text: a hit would leak it.
      // It does not match next_action either: the feed and the list hide the same fields.
      if (restricted) {
        where.push(`(name LIKE ? ESCAPE '\\' OR done_when LIKE ? ESCAPE '\\')`);
        binds.push(pat, pat);
      } else {
        where.push(`(name LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' OR done_when LIKE ? ESCAPE '\\' OR next_action LIKE ? ESCAPE '\\')`);
        binds.push(pat, pat, pat, pat);
      }
    }

    // Select what the view needs. `body` only when asked.
    const cols = ["id", ...new Set(fields.filter((f) => f !== "id"))].map(quote).join(", ");
    const page = env.DB.prepare(`SELECT ${cols} FROM tasks WHERE ${where.join(" AND ")} ORDER BY id LIMIT ?`).bind(
      ...binds,
      limit + 1,
    );
    const stmts = [page];
    if (seq === null) stmts.push(env.DB.prepare(`SELECT COALESCE(MAX(seq), 0) AS seq FROM changes`));
    const res = await env.DB.batch(stmts);
    if (seq === null) seq = (res[1].results[0] as { seq: number }).seq;

    const rows = res[0].results as Row[];
    const more = rows.length > limit;
    const pageRows = more ? rows.slice(0, limit) : rows;
    const next_cursor = more ? b64({ after_id: pageRows[pageRows.length - 1].id, seq }) : null;
    return json({ tasks: pageRows.map((r) => taskView(r, fields)), next_cursor, seq });
  },

  "GET /v1/tasks/:id": async ({ env, params, principal }) => {
    const [t, d, r] = await env.DB.batch([
      env.DB.prepare(`SELECT * FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(params.id),
      env.DB.prepare(
        `SELECT kind, name, rev, size, updated, updated_by FROM task_docs WHERE task_id = ?1 ORDER BY kind, name`,
      ).bind(params.id),
      // Runs summary: newest first (ULIDs sort by time), at most 20.
      env.DB.prepare(
        `SELECT id, state, phase, result, runner, agent, model, branch, attempt, run_at, queued_at, started_at, ended_at, reason
           FROM runs WHERE task_id = ?1 ORDER BY id DESC LIMIT 20`,
      ).bind(params.id),
    ]);
    const row = t.results[0] as Row | undefined;
    if (!row || (isRestrictedService(principal?.scope) && row.private)) {
      return errorResponse("not_found", "No such task.");
    }
    return json({ task: taskView(row, FIELDS), docs: d.results, runs: r.results });
  },
};
