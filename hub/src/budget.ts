// Request budget guard. Each isolate counts requests in memory and, once a minute,
// adds the count to `counters` with one upsert. At 60,000 a day: one ops ntfy, and workers and
// ntkanban get `X-Poll-Seconds: 120`. More than 50 unauthorized calls a day: one ops ntfy.
import { authStats, type Principal } from "./auth";
import { nowMs } from "./clock";
import { logError } from "./errlog";
import type { Env } from "./index";
import { notify, utcDay } from "./ntfy";

export const DAILY_LIMIT = 60_000;
export const UNAUTHORIZED_LIMIT = 50;
export const FLUSH_MS = 60_000;
export const SLOW_POLL_SECONDS = 120;

const state = {
  count: 0,
  flushedUnauthorized: authStats.unauthorized,
  lastFlush: 0,
  overDay: null as string | null,
  budgetSentDay: null as string | null,
  unauthorizedSentDay: null as string | null,
};

/** Test only: forget all per-isolate state. */
export function resetBudgetForTests(): void {
  state.count = 0;
  state.flushedUnauthorized = authStats.unauthorized;
  state.lastFlush = 0;
  state.overDay = null;
  state.budgetSentDay = null;
  state.unauthorizedSentDay = null;
}

/** Count one request. After 60 s or more since the last flush, start one flush in the background. */
export function countRequest(env: Env, ctx: ExecutionContext): void {
  state.count++;
  const now = nowMs();
  if (now - state.lastFlush >= FLUSH_MS) {
    state.lastFlush = now;
    ctx.waitUntil(flush(env));
  }
}

async function flush(env: Env): Promise<void> {
  const day = utcDay();
  const requests = state.count;
  const unauthorized = authStats.unauthorized - state.flushedUnauthorized;
  state.count = 0;
  state.flushedUnauthorized += unauthorized;
  try {
    const { results } = await env.DB.prepare(
      `INSERT INTO counters(day, "key", n) VALUES(?1, 'requests', ?2), (?1, 'unauthorized', ?3)
       ON CONFLICT(day, "key") DO UPDATE SET n = n + excluded.n
       RETURNING "key", n`,
    )
      .bind(day, requests, unauthorized)
      .all<{ key: string; n: number }>();
    const total = (k: string) => results.find((r) => r.key === k)?.n ?? 0;
    if (total("requests") >= DAILY_LIMIT) {
      state.overDay = day;
      if (state.budgetSentDay !== day) {
        state.budgetSentDay = day;
        await notify(
          env,
          "taskhub-ops",
          "Request budget reached",
          `The hub counted ${total("requests")} requests today. Workers and ntkanban now poll every ${SLOW_POLL_SECONDS} s.`,
          "budget",
        );
      }
    }
    if (total("unauthorized") > UNAUTHORIZED_LIMIT && state.unauthorizedSentDay !== day) {
      state.unauthorizedSentDay = day;
      await notify(
        env,
        "taskhub-ops",
        "Many unauthorized requests",
        `${total("unauthorized")} unauthorized requests today (limit ${UNAUTHORIZED_LIMIT}).`,
        "unauthorized",
      );
    }
  } catch (e) {
    state.count += requests;
    state.flushedUnauthorized -= unauthorized;
    await logError(env, "hub", "budget_flush_failed", e instanceof Error ? e.message : String(e));
  }
}

/** Add `X-Poll-Seconds: 120` for worker scope and `ntkanban/*` clients once today's total is over the limit. */
export function applyPollHeader(response: Response, principal: Principal | null, request: Request): Response {
  if (state.overDay !== utcDay()) return response;
  const kanban = (request.headers.get("x-client") ?? "").startsWith("ntkanban/");
  if (principal?.scope !== "worker" && !kanban) return response;
  const out = new Response(response.body, response);
  out.headers.set("X-Poll-Seconds", String(SLOW_POLL_SECONDS));
  return out;
}
