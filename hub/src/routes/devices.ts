// Device admin: list, pair, rotate, revoke. A token is shown once and stored only as a hash.
import { sha256Hex } from "../auth";
import { nowMs } from "../clock";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";

const PAIR_SCOPES = [
  "owner",
  "device",
  "worker",
  "web",
  "service:export",
  "service:calendar",
  "service:enrich",
  "service:import",
  "service:freeze",
] as const;
const NAME_MAX = 100;
const ROTATE_WINDOW_MS = 24 * 3_600_000;

function newToken(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function newId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(6));
  return "d_" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function readObject(request: Request): Promise<Record<string, unknown> | null> {
  try {
    const v = await request.json();
    return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

async function revoke(db: D1Database, id: string): Promise<Response> {
  const r = await db
    .prepare(`UPDATE devices SET revoked_at = ?1 WHERE id = ?2 AND revoked_at IS NULL`)
    .bind(nowMs(), id)
    .run();
  if ((r.meta.changes as number) === 0) {
    const row = await db.prepare(`SELECT revoked_at FROM devices WHERE id = ?1`).bind(id).first();
    if (!row) return errorResponse("not_found", "No such device.");
  }
  return json({ ok: true, id });
}

export const deviceHandlers: Record<string, Handler> = {
  "GET /v1/devices": async ({ env }) => {
    const { results } = await env.DB.prepare(
      `SELECT id, name, scope, created, last_seen, client_version, revoked_at, projects FROM devices ORDER BY created, id`,
    ).all();
    const devices = results.map((d) => {
      let projects: string[] | null = null;
      if (typeof d.projects === "string") {
        try { projects = JSON.parse(d.projects) as string[]; } catch { projects = null; }
      }
      return { ...d, projects };
    });
    return json({ devices });
  },

  "POST /v1/devices": async ({ request, env }) => {
    const body = await readObject(request);
    if (!body) return errorResponse("rejected", "Body must be a JSON object.");
    const name = typeof body.name === "string" ? body.name.trim() : "";
    if (name.length === 0 || name.length > NAME_MAX) {
      return errorResponse("rejected", `name must be 1 to ${NAME_MAX} characters.`);
    }
    if (typeof body.scope !== "string" || !(PAIR_SCOPES as readonly string[]).includes(body.scope)) {
      return errorResponse("rejected", `scope must be one of: ${PAIR_SCOPES.join(", ")}.`);
    }
    const token = newToken();
    const id = newId();
    await env.DB.prepare(
      `INSERT INTO devices(id, name, scope, token_hash, created) VALUES(?1, ?2, ?3, ?4, ?5)`,
    )
      .bind(id, name, body.scope, await sha256Hex(token), nowMs())
      .run();
    return json({ id, token }, 201);
  },

  "POST /v1/devices/:id/rotate": async ({ request, env, params }) => {
    // Optional body {immediate: true}: the old token stops working now, with no grace window.
    // An empty body keeps the default: the old token works for 24 h.
    // A body that is not a JSON object is refused, so a caller who meant "immediate" never
    // keeps a leaked token alive by mistake.
    let immediate = false;
    const raw = (await request.text()).trim();
    let body: Record<string, unknown> | null = null;
    if (raw !== "") {
      try {
        const v: unknown = JSON.parse(raw);
        if (v !== null && typeof v === "object" && !Array.isArray(v)) body = v as Record<string, unknown>;
      } catch {
        body = null;
      }
      if (body === null) return errorResponse("rejected", "The body must be a JSON object, or empty.");
    }
    if (body && "immediate" in body) {
      if (typeof body.immediate !== "boolean") return errorResponse("rejected", "immediate must be true or false.");
      immediate = body.immediate;
    }
    const token = newToken();
    const hash = await sha256Hex(token);
    const stmt = immediate
      ? env.DB.prepare(
          `UPDATE devices
              SET prev_token_hash = NULL, prev_valid_until = NULL, token_hash = ?1
            WHERE id = ?2 AND revoked_at IS NULL`,
        ).bind(hash, params.id)
      : env.DB.prepare(
          `UPDATE devices
              SET prev_token_hash = token_hash, prev_valid_until = ?1, token_hash = ?2
            WHERE id = ?3 AND revoked_at IS NULL`,
        ).bind(nowMs() + ROTATE_WINDOW_MS, hash, params.id);
    const r = await stmt.run();
    if ((r.meta.changes as number) === 0) return errorResponse("not_found", "No such active device.");
    return json({ id: params.id, token });
  },

  "DELETE /v1/devices/self": async ({ env, principal }) => revoke(env.DB, principal!.id),

  "DELETE /v1/devices/:id": async ({ env, params }) => revoke(env.DB, params.id),
};
