// ntfy sender. Two topics: `tasks` (for the owner) and `taskhub-ops` (quiet).
// The URL and the two tokens are Worker secrets (NTFY_URL, NTFY_TOKEN_TASKS, NTFY_TOKEN_OPS).
// Nothing here logs or returns a token. A send failure writes an `errors` row and never throws.
import { nowMs } from "./clock";
import type { Env } from "./index";

export type Topic = "tasks" | "taskhub-ops";
export const SEND_TIMEOUT_MS = 5000;

/** UTC day, `YYYY-MM-DD`: the `counters.day` value. */
export function utcDay(ms: number = nowMs()): string {
  return new Date(ms).toISOString().slice(0, 10);
}

export function ntfyConfigured(env: Env): boolean {
  return typeof env.NTFY_URL === "string" && env.NTFY_URL.length > 0;
}

async function recordSendFailure(env: Env, topic: Topic, reason: unknown): Promise<void> {
  const msg = reason instanceof Error ? reason.message : String(reason);
  try {
    await env.DB.prepare(
      `INSERT INTO errors(source, kind, message, context, at) VALUES('hub', 'ntfy_failed', ?1, ?2, ?3)`,
    )
      .bind(msg.slice(0, 500), JSON.stringify({ topic }), nowMs())
      .run();
  } catch {
    // Nothing more to do: an alert helper must never break the request.
  }
}

/**
 * Raw send, no marker. Run alerts claim their own `run_events` row of kind
 * `notified` first, then call this. Returns true when ntfy accepted the message.
 */
export async function sendNtfy(env: Env, topic: Topic, title: string, body: string): Promise<boolean> {
  if (!ntfyConfigured(env)) return false;
  try {
    const headers: Record<string, string> = {
      Title: title.replace(/[^\x20-\x7e]/g, "?").slice(0, 120),
      Priority: topic === "tasks" ? "default" : "low",
    };
    const token = topic === "tasks" ? env.NTFY_TOKEN_TASKS : env.NTFY_TOKEN_OPS;
    if (token) headers.Authorization = `Bearer ${token}`;
    const res = await fetch(`${env.NTFY_URL!.replace(/\/+$/, "")}/${topic}`, {
      method: "POST",
      headers,
      body,
      redirect: "manual", // a redirect would send the bearer token to another host
      signal: AbortSignal.timeout(SEND_TIMEOUT_MS),
    });
    if (!res.ok) throw new Error(`ntfy answered HTTP ${res.status}`);
    return true;
  } catch (e) {
    await recordSendFailure(env, topic, e);
    return false;
  }
}

/** Claim a once-per-day marker. One conditional INSERT; true only when this call inserted the row. */
export async function claimMarker(env: Env, markerKey: string): Promise<boolean> {
  try {
    const r = await env.DB.prepare(
      `INSERT INTO counters(day, "key", n) VALUES(?1, 'ntfy:' || ?2, 1) ON CONFLICT DO NOTHING`,
    )
      .bind(utcDay(), markerKey)
      .run();
    return r.meta.changes === 1;
  } catch {
    return false;
  }
}

/** Send one ntfy per (UTC day, markerKey). The marker is claimed before the send: at most once. */
export async function notify(
  env: Env,
  topic: Topic,
  title: string,
  body: string,
  markerKey: string,
): Promise<boolean> {
  if (!ntfyConfigured(env)) return false;
  if (!(await claimMarker(env, markerKey))) return false;
  return sendNtfy(env, topic, title, body);
}
