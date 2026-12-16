import { authenticate, type Principal } from "./auth";
import { applyPollHeader, countRequest } from "./budget";
import { nowMs } from "./clock";
import { runCron } from "./cron";
import { errorResponse } from "./errors";
import { modeGate } from "./mode";
import { matchRoute, type Handler } from "./router";
import { bodyHandlers } from "./routes/body";
import { changesHandlers } from "./routes/changes";
import { claimHandlers } from "./routes/claim";
import { columnHandlers } from "./routes/column";
import { deleteHandlers } from "./routes/delete";
import { docsHandlers } from "./routes/docs";
import { planBundleHandlers } from "./routes/plan-bundle";
import { planGenHandlers } from "./routes/plan-gen";
import { errorsHandlers } from "./routes/errors";
import { exportHandlers } from "./routes/export";
import { deviceHandlers } from "./routes/devices";
import { metaHandlers } from "./routes/meta";
import { opsHandlers } from "./routes/ops";
import { importHandlers } from "./routes/import";
import { handleProbe } from "./routes/probe";
import { recordHandlers } from "./routes/records";
import { runAgentHandlers } from "./routes/run-agent";
import { runHumanHandlers } from "./routes/run-human";
import { runReadHandlers } from "./routes/run-read";
import { runProgressHandlers } from "./routes/run-progress";
import { runRecoveryHandlers } from "./routes/run-recovery";
import { runRecoveryWorkerHandlers } from "./routes/run-recovery-worker";
import { runWorkerHandlers } from "./routes/run-worker";
import { runsStartHandlers } from "./routes/runs-start";
import { taskHandlers } from "./routes/tasks";
import { ROUTES, scopeAllowed } from "./scopes";

export interface Env {
  DB: D1Database;
  /** Tests only. "1" lets the test clock setter work. Never set in a deployed config. */
  DEV_CLOCK?: string;
  /** Dev only. "1" turns on POST /v1/_probe/batches. Never set in the production config. */
  ENABLE_PROBE?: string;
  /** ntfy base URL and publish tokens. Worker secrets; local values in .dev.vars. */
  NTFY_URL?: string;
  NTFY_TOKEN_TASKS?: string;
  NTFY_TOKEN_OPS?: string;
}

// Handlers by "METHOD /v1/path-pattern". Later tasks add their own maps here.
const HANDLERS: Record<string, Handler> = {
  ...metaHandlers,
  ...deviceHandlers,
  ...recordHandlers,
  ...opsHandlers,
  ...taskHandlers,
  ...bodyHandlers,
  ...columnHandlers,
  ...changesHandlers,
  ...deleteHandlers,
  ...docsHandlers,
  ...planBundleHandlers,
  ...errorsHandlers,
  ...importHandlers,
  ...exportHandlers,
  ...runsStartHandlers,
  ...planGenHandlers,
  ...claimHandlers,
  ...runWorkerHandlers,
  ...runProgressHandlers,
  ...runAgentHandlers,
  ...runHumanHandlers,
  ...runRecoveryHandlers,
  ...runRecoveryWorkerHandlers,
  ...runReadHandlers,
};

export async function handle(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
  countRequest(env, ctx);
  const seen: { principal: Principal | null } = { principal: null };
  const response = await dispatch(request, env, ctx, seen);
  return applyPollHeader(response, seen.principal, request);
}

async function dispatch(
  request: Request,
  env: Env,
  ctx: ExecutionContext,
  seen: { principal: Principal | null },
): Promise<Response> {
  const url = new URL(request.url);
  const probe = await handleProbe(request, env, url);
  if (probe) return probe;
  const m = matchRoute(ROUTES, request.method, url.pathname);
  if (!m) return errorResponse("not_found", "No such route.");

  let principal: Principal | null = null;
  if (m.route.scopes !== "public") {
    principal = await authenticate(request, env);
    if (!principal) return errorResponse("unauthorized", "Missing, unknown or revoked token.");
    if (!scopeAllowed(m.route.scopes, principal.scope)) {
      return errorResponse("forbidden", "This token's scope may not do this.");
    }
  }

  seen.principal = principal;
  // Shadow/live mode: read once per write request.
  const gate = await modeGate(m.route, env.DB);
  if (gate) return gate;
  const handler = HANDLERS[`${m.route.method} ${m.route.path}`];
  if (!handler) return errorResponse("not_found", "No such route.");
  return handler({ request, env, ctx, url, params: m.params, principal });
}

export default {
  fetch: handle,

  async scheduled(
    _controller: ScheduledController,
    env: Env,
    ctx: ExecutionContext,
  ): Promise<void> {
    ctx.waitUntil(runCron(env, nowMs()));
  },
} satisfies ExportedHandler<Env>;
