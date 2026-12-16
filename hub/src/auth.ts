// Device token auth. Tokens are 256 bits; the hub stores only the SHA-256 hex hash.
// Nothing in this file logs a token or a hash.
import { nowMs } from "./clock";
import type { Env } from "./index";

/** A run token principal also carries `run_id` and `epoch` (one run, one epoch). */
export type Principal = { id: string; name: string; scope: string; run_id?: string; epoch?: number };

/** Per-isolate count of failed auth attempts. The alert job flushes it into `counters`. */
export const authStats = { unauthorized: 0 };

const LAST_SEEN_STEP_MS = 3_600_000; // write last_seen at most once an hour

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

export function bearerToken(request: Request): string | null {
  const h = request.headers.get("authorization");
  if (!h) return null;
  const m = /^Bearer[ \t]+(\S+)$/i.exec(h.trim());
  return m ? m[1] : null;
}

/**
 * Run token: valid only while the run is `running` and holds this hash.
 * Ask, finish, release and a lease requeue clear the hash or change the state, so the next call gets 401.
 */
async function runPrincipal(hash: string, env: Env): Promise<Principal | null> {
  const run = await env.DB.prepare(`SELECT id, epoch FROM runs WHERE run_token_hash = ?1 AND state = 'running'`)
    .bind(hash)
    .first<{ id: string; epoch: number }>();
  return run ? { id: run.id, name: `run:${run.id}`, scope: "run", run_id: run.id, epoch: run.epoch } : null;
}

type DeviceRow = { id: string; name: string; scope: string; last_seen: number | null };

/** Returns the caller, or null for a missing, unknown or revoked token (the caller answers 401). */
export async function authenticate(request: Request, env: Env): Promise<Principal | null> {
  const token = bearerToken(request);
  if (token === null) {
    authStats.unauthorized++;
    return null;
  }
  const hash = await sha256Hex(token);
  const now = nowMs();
  const row = await env.DB.prepare(
    `SELECT id, name, scope, last_seen FROM devices
      WHERE revoked_at IS NULL
        AND (token_hash = ?1 OR (prev_token_hash = ?1 AND prev_valid_until > ?2))`,
  )
    .bind(hash, now)
    .first<DeviceRow>();
  if (!row) {
    const run = await runPrincipal(hash, env);
    if (run) return run;
    authStats.unauthorized++;
    return null;
  }
  const client = request.headers.get("x-client");
  if (client) {
    await env.DB.prepare(
      `UPDATE devices SET last_seen = ?1, client_version = ?2
        WHERE id = ?3 AND (last_seen IS NULL OR last_seen < ?1 - ?4 OR client_version IS NOT ?2)`,
    )
      .bind(now, client.slice(0, 64), row.id, LAST_SEEN_STEP_MS)
      .run();
  } else {
    await env.DB.prepare(
      `UPDATE devices SET last_seen = ?1 WHERE id = ?2 AND (last_seen IS NULL OR last_seen < ?1 - ?3)`,
    )
      .bind(now, row.id, LAST_SEEN_STEP_MS)
      .run();
  }
  return { id: row.id, name: row.name, scope: row.scope };
}
