// GET /v1/changes?since=&limit= : the change feed. Rows after a seq, in order.
import { PAGE } from "../generated/schema";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";
import { isRestrictedService } from "../scopes";
import { SECRET_COLS } from "./records";

const enc = new TextEncoder();
const CHUNK = 50;

/** U2: task fields whose old/new a restricted token may see (no body, note, next_action, checks, or the create JSON). */
export const TASK_PLAIN = new Set([
  "code", "name", "status", "section", "priority", "size", "due", "remind", "done_when", "private", "inbox",
  "on_deck", "last_worked", "project", "delegate", "profile", "runner", "agent", "model", "run_at",
]);
const SECRET_BY_ENTITY: Record<string, string[]> = { project: SECRET_COLS.projects, column: SECRET_COLS.columns };

/** True when a restricted token must not see the old/new text of this row. */
function hideText(r: Row): boolean {
  if (r.entity === "doc") return true;
  if (r.entity === "task") return r.field === null || !TASK_PLAIN.has(r.field);
  const secret = SECRET_BY_ENTITY[r.entity];
  if (secret) return r.field === null || r.field === "create" || secret.includes(r.field);
  return false;
}

const int = (raw: string) => (/^\d+$/.test(raw) ? Number(raw) : NaN);

/** U3: the reply body stays near this many bytes of JSON text. At least one row always goes out. */
export const CHANGES_MAX_BYTES = 1024 * 1024;

/** U2: rows of private tasks (task, doc, and their runs) are left out for calendar and enrich tokens. */
const NOT_PRIVATE = `
  AND NOT (entity IN ('task', 'doc') AND EXISTS (SELECT 1 FROM tasks t WHERE t.id = changes.entity_id AND t.private = 1))
  AND NOT (entity = 'run' AND EXISTS (SELECT 1 FROM runs r JOIN tasks t ON t.id = r.task_id WHERE r.id = changes.entity_id AND t.private = 1))`;

type Row = { seq: number; entity: string; field: string | null; old: string | null; new: string | null };

export const changesHandlers: Record<string, Handler> = {
  "GET /v1/changes": async ({ env, url, principal }) => {
    const p = url.searchParams;
    const since = p.has("since") ? int(p.get("since")!) : 0;
    if (!Number.isSafeInteger(since)) return errorResponse("rejected", "since must be an integer of 0 or more.");
    const limit = p.has("limit") ? int(p.get("limit")!) : PAGE.changes.default;
    if (!(limit >= 1 && limit <= PAGE.changes.max)) {
      return errorResponse("rejected", `limit must be an integer from 1 to ${PAGE.changes.max}.`);
    }
    const restricted = isRestrictedService(principal?.scope);
    // Rows are scanned up to this seq, so a row written during the poll is never skipped.
    const top = await env.DB.prepare(`SELECT MAX(seq) AS m FROM changes WHERE seq > ?1`).bind(since).first<{ m: number | null }>();
    const upper = top?.m ?? since;
    const out: Row[] = [];
    let bytes = 0;
    let cursor = since;
    let full = false;
    let exhausted = false;
    while (!full && !exhausted && out.length < limit) {
      const n = Math.min(CHUNK, limit - out.length);
      const { results } = await env.DB.prepare(
        `SELECT seq, entity, entity_id, field, old, new, actor, op_id, client_at, at
           FROM changes WHERE seq > ?1 AND seq <= ?2${restricted ? NOT_PRIVATE : ""} ORDER BY seq LIMIT ?3`,
      )
        .bind(cursor, upper, n)
        .all<Row>();
      for (const r of results) {
        // U2: no text for restricted tokens.
        if (restricted && hideText(r)) {
          r.old = null;
          r.new = null;
        }
        bytes += enc.encode(JSON.stringify(r)).length + 1;
        if (out.length > 0 && bytes > CHANGES_MAX_BYTES) {
          full = true;
          break;
        }
        out.push(r);
        cursor = r.seq;
      }
      if (results.length < n) exhausted = true;
    }
    // Feed read to the end of the scan range: skip the hidden rows too. Otherwise stop at the last row sent.
    const next_since = exhausted && !full ? upper : out.length ? out[out.length - 1].seq : since;
    return json({ changes: out, next_since });
  },
};
