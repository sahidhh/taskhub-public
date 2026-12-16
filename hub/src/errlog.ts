// Hub error log: one `errors` row, plus one ops ntfy per error kind per hour.
// Never throws: a logging failure must not fail the request.
import { nowMs } from "./clock";
import type { Env } from "./index";
import { notify } from "./ntfy";

export async function logError(
  env: Env,
  source: string,
  kind: string,
  message: string,
  context?: unknown,
): Promise<void> {
  const now = nowMs();
  try {
    const ctx = context === undefined ? null : JSON.stringify(context).slice(0, 2000);
    await env.DB.prepare(`INSERT INTO errors(source, kind, message, context, at) VALUES(?1, ?2, ?3, ?4, ?5)`)
      .bind(source, kind, message.slice(0, 2000), ctx, now)
      .run();
  } catch {
    return;
  }
  const hour = new Date(now).toISOString().slice(0, 13);
  await notify(env, "taskhub-ops", `Hub error: ${kind}`, `${source}: ${message.slice(0, 200)}`, `err:${kind}:${hour}`);
}
