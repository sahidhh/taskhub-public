// One error shape and the HTTP error map: {error: "<code>", message, current?}.
// Per-op answers inside a 200 POST /ops reply (ok, conflict, rejected:<reason>) are not HTTP errors.
// Same table as schema/vectors/errors.json (a test keeps them equal).

export const ERROR_STATUS = {
  unauthorized: 401,
  forbidden: 403,
  read_only: 403,
  not_found: 404,
  conflict: 409,
  stale_epoch: 409,
  not_running: 409,
  too_large: 413,
  upgrade_required: 426,
  not_ready: 422,
  rejected: 422,
  cap_reached: 200, // only inside the claim reply (`reason`), never an error
} as const;

export type HubErrorCode = keyof typeof ERROR_STATUS;

/** Reasons after `rejected:` in a per-op answer. */
export const REJECT_REASONS = [
  "deleted",
  "parent_failed",
  "invalid",
  "invalid_field",
  "forbidden",
  "too_large",
  "delegated",
] as const;

export type ErrorBody = { error: HubErrorCode; message: string; current?: unknown };

export function errorBody(code: HubErrorCode, message: string, current?: unknown): ErrorBody {
  const body: ErrorBody = { error: code, message };
  if (current !== undefined) body.current = current;
  return body;
}

export function errorResponse(code: HubErrorCode, message: string, current?: unknown): Response {
  if (code === "cap_reached") {
    throw new Error("cap_reached is a claim reply reason, not an error response");
  }
  return new Response(JSON.stringify(errorBody(code, message, current)), {
    status: ERROR_STATUS[code],
    headers: { "content-type": "application/json" },
  });
}
