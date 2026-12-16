// GET /v1/errors?since=&limit= : the error feed. Owner only (route table). Oldest first.
// POST /v1/errors {kind, message, context?} : the freeze watcher writes the feed.
// Scope service:freeze only (route table); the kind must start with `freeze_`. The hub sends no ntfy
// here: the watcher alerts on taskhub-ops.
import { nowMs } from "../clock";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";

const DEFAULT_LIMIT = 100;
const MAX_LIMIT = 500;
const FREEZE_KIND = /^freeze_[a-z0-9_]{1,48}$/;
const MESSAGE_MAX = 2000;
const CONTEXT_MAX_BYTES = 200_000; // a body or doc text (at most 64 KiB) with JSON escaping
const int = (raw: string) => (/^\d+$/.test(raw) ? Number(raw) : NaN);

export const errorsHandlers: Record<string, Handler> = {
  "GET /v1/errors": async ({ env, url }) => {
    const p = url.searchParams;
    const since = p.has("since") ? int(p.get("since")!) : 0;
    if (!Number.isSafeInteger(since)) return errorResponse("rejected", "since must be an integer of 0 or more.");
    const limit = p.has("limit") ? int(p.get("limit")!) : DEFAULT_LIMIT;
    if (!(limit >= 1 && limit <= MAX_LIMIT)) {
      return errorResponse("rejected", `limit must be an integer from 1 to ${MAX_LIMIT}.`);
    }
    const { results } = await env.DB.prepare(
      `SELECT seq, source, kind, message, context, at, acked_at FROM errors WHERE seq > ?1 ORDER BY seq LIMIT ?2`,
    )
      .bind(since, limit)
      .all<{ seq: number }>();
    const next_since = results.length ? results[results.length - 1].seq : since;
    return json({ errors: results, next_since });
  },

  // POST /v1/errors/ack {upto_seq}: set acked_at on rows with seq <= upto_seq that are not acked yet.
  "POST /v1/errors/ack": async ({ request, env }) => {
    let b: unknown;
    try {
      b = await request.json();
    } catch {
      return errorResponse("rejected", "Body must be JSON {upto_seq}.");
    }
    const upto = b !== null && typeof b === "object" ? (b as { upto_seq?: unknown }).upto_seq : undefined;
    if (typeof upto !== "number" || !Number.isSafeInteger(upto) || upto < 0) {
      return errorResponse("rejected", "upto_seq must be an integer of 0 or more.");
    }
    const r = await env.DB.prepare(`UPDATE errors SET acked_at = ?1 WHERE seq <= ?2 AND acked_at IS NULL`)
      .bind(nowMs(), upto)
      .run();
    return json({ acked: r.meta.changes ?? 0 });
  },

  "POST /v1/errors": async ({ request, env, principal }) => {
    let b: unknown;
    try {
      b = await request.json();
    } catch {
      return errorResponse("rejected", "Body must be JSON {kind, message, context?}.");
    }
    if (b === null || typeof b !== "object" || Array.isArray(b)) {
      return errorResponse("rejected", "Body must be a JSON object {kind, message, context?}.");
    }
    const { kind, message, context } = b as { kind?: unknown; message?: unknown; context?: unknown };
    if (typeof kind !== "string" || !FREEZE_KIND.test(kind)) {
      return errorResponse("rejected", "kind must start with freeze_ (letters, digits, underscore).");
    }
    if (typeof message !== "string" || message.length < 1 || message.length > MESSAGE_MAX) {
      return errorResponse("rejected", `message must be text of 1 to ${MESSAGE_MAX} characters.`);
    }
    const ctx = context === undefined || context === null ? null : JSON.stringify(context);
    if (ctx !== null && new TextEncoder().encode(ctx).length > CONTEXT_MAX_BYTES) {
      return errorResponse("too_large", `context is at most ${CONTEXT_MAX_BYTES} bytes.`);
    }
    const source = principal!.scope.startsWith("service:") ? principal!.scope.slice(8) : principal!.scope;
    // One conditional INSERT: the same kind with the same context text is stored once, so a resend
    // after a watcher crash adds no second row. Then read the seq of the stored row.
    const [ins, sel] = await env.DB.batch([
      env.DB.prepare(
        `INSERT INTO errors(source, kind, message, context, at)
         SELECT ?1, ?2, ?3, ?4, ?5
         WHERE NOT EXISTS (SELECT 1 FROM errors WHERE source = ?1 AND kind = ?2 AND context IS ?4)`,
      ).bind(source, kind, message, ctx, nowMs()),
      env.DB.prepare(`SELECT MIN(seq) AS seq FROM errors WHERE source = ?1 AND kind = ?2 AND context IS ?3`).bind(
        source,
        kind,
        ctx,
      ),
    ]);
    const seq = (sel.results[0] as { seq: number | null } | undefined)?.seq ?? null;
    const stored = ins.meta.changes === 1;
    return json({ seq, stored }, stored ? 201 : 200);
  },
};
