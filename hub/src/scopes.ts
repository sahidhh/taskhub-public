// Route table: method + path -> allowed scopes. Copied row by row from the route table.
// Scope strings: owner, device, web, worker, run, service:<name>.
// "public" = no token. "any" = any valid token. "any-but-run" = any valid token except a run token.
// "service" in a list = any service:<name>. "service:export" = that one service only.

export type ScopeSpec = "public" | "any" | "any-but-run" | readonly string[];
// `write` = the route changes task data. Shadow mode refuses every write route except /v1/import
// Device admin and the freeze error log are not task data: write is false.
export type RouteDef = { method: string; path: string; scopes: ScopeSpec; write: boolean };

const O = "owner";
const D = "device";
const W = "web";
const K = "worker";
const ODW = [O, D, W] as const;

const r = (method: string, path: string, scopes: ScopeSpec, write = false): RouteDef => ({
  method,
  path,
  scopes,
  write,
});

export const ROUTES: readonly RouteDef[] = [
  r("GET", "/v1/health", "public"),
  r("GET", "/v1/schema", "any"),
  r("GET", "/v1/tasks", [O, D, "service", W]),
  r("GET", "/v1/tasks/:id", ODW),
  // The route table says owner, device, web. The freeze service is also allowed (set ops only).
  r("POST", "/v1/ops", [...ODW, "service:freeze"], true),
  r("PUT", "/v1/tasks/:id/body", ODW, true),
  r("POST", "/v1/tasks/:id/notes", [...ODW, K], true),
  r("POST", "/v1/tasks/:id/column", ODW, true),
  r("DELETE", "/v1/tasks/:id", [O], true),
  r("POST", "/v1/tasks/:id/restore", ODW, true),
  r("GET", "/v1/changes", [O, D, "service", W]),
  r("GET", "/v1/tasks/:id/docs/:kind", ODW),
  r("PUT", "/v1/tasks/:id/docs/:kind", ODW, true),
  r("PUT", "/v1/tasks/:id/plan-bundle", [O], true),
  r("GET", "/v1/tasks/:id/plan-bundle", ODW),
  r("DELETE", "/v1/tasks/:id/plan-bundle", [O], true),
  r("GET", "/v1/inbox", ODW),
  r("POST", "/v1/suggestions/:id/accept", ODW, true),
  r("POST", "/v1/suggestions/:id/reject", ODW, true),
  r("POST", "/v1/suggestions", ["service:enrich"], true),
  r("GET", "/v1/sections", "any-but-run"),
  r("GET", "/v1/projects", "any-but-run"),
  r("GET", "/v1/columns", "any-but-run"),
  r("POST", "/v1/sections", [O], true),
  r("PATCH", "/v1/sections/:id", [O], true),
  r("POST", "/v1/projects", [O], true),
  r("PATCH", "/v1/projects/:id", [O], true),
  r("POST", "/v1/columns", [O], true),
  r("PATCH", "/v1/columns/:id", [O], true),
  r("POST", "/v1/tasks/:id/runs", ODW, true),
  r("POST", "/v1/tasks/:id/plan-gen", ODW, true),
  r("GET", "/v1/runs", ODW),
  r("GET", "/v1/runs/:id", ODW),
  r("POST", "/v1/runs/:id/cancel", ODW, true),
  r("POST", "/v1/runs/:id/accept", ODW, true),
  r("POST", "/v1/runs/:id/reject", ODW, true),
  r("POST", "/v1/runs/:id/answer", ODW, true),
  r("POST", "/v1/claim", [K], true),
  r("POST", "/v1/runs/:id/beat", [K], true),
  r("POST", "/v1/runs/:id/release", [K], true),
  r("POST", "/v1/runs/:id/retry", ODW, true),
  r("POST", "/v1/runs/:id/plan", [K], true),
  r("POST", "/v1/runs/:id/checkpoint", [K], true),
  r("POST", "/v1/runs/:id/events", [K, "run"], true),
  r("POST", "/v1/runs/:id/finish", [K], true),
  // Decision: the worker posts the branch base sha once.
  r("POST", "/v1/runs/:id/base", [K], true),
  r("GET", "/v1/runs/:id/bundle", [K]),
  r("POST", "/v1/runs/:id/merge", ODW, true),
  r("POST", "/v1/runs/:id/resume", ODW, true),
  r("POST", "/v1/runs/:id/split", ODW, true),
  r("POST", "/v1/runs/:id/merged", [K], true),
  r("POST", "/v1/runs/:id/apply-split", [K], true),
  r("POST", "/v1/runs/:id/apply-plan", [K], true),
  r("GET", "/v1/errors", [O]),
  // Decision: freeze_* kinds only.
  r("POST", "/v1/errors", ["service:freeze"]),
  // The owner signs off rows up to a seq.
  r("POST", "/v1/errors/ack", [O]),
  r("GET", "/v1/devices", [O, D]),
  r("POST", "/v1/devices", [O]),
  r("POST", "/v1/devices/:id/rotate", [O]),
  r("DELETE", "/v1/devices/:id", [O]),
  r("DELETE", "/v1/devices/self", [D]),
  r("GET", "/v1/export", ["service:export"]),
  r("POST", "/v1/import", ["service:import"], true),
];

const BASE_SCOPES = ["owner", "device", "web", "worker", "run"];
const SERVICE_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/** True when a stored `devices.scope` string is a scope the hub knows. */
export function isKnownScope(scope: string): boolean {
  if (BASE_SCOPES.includes(scope)) return true;
  return scope.startsWith("service:") && SERVICE_NAME.test(scope.slice(8));
}

/** U2: every service token except freeze, import and export never sees private tasks, task bodies, or doc text. those three keep full access. */
export function isRestrictedService(scope: string | undefined): boolean {
  return typeof scope === "string" && scope.startsWith("service:") && !["service:freeze", "service:import", "service:export"].includes(scope);
}

export function scopeAllowed(spec: ScopeSpec, scope: string): boolean {
  if (!isKnownScope(scope)) return false;
  if (spec === "public" || spec === "any") return true;
  if (spec === "any-but-run") return scope !== "run";
  if (spec.includes(scope)) return true;
  return scope.startsWith("service:") && spec.includes("service");
}
