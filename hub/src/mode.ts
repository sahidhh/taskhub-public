// Shadow/live mode. `meta.mode` is read once per write request.
// Shadow: every route with `write: true` returns 403 `read_only`, except POST /v1/import.
// Live: POST /v1/import returns 403 `read_only`.
import { errorResponse } from "./errors";
import type { RouteDef } from "./scopes";

export type Mode = "shadow" | "live";

export const IMPORT_PATH = "/v1/import";

/** A missing or unknown value counts as shadow, the safe side (no client writes). */
export async function readMode(db: D1Database): Promise<Mode> {
  const row = await db.prepare(`SELECT value FROM meta WHERE "key" = 'mode'`).first<{ value: string }>();
  return row?.value === "live" ? "live" : "shadow";
}

/** Null = the request may go on. Else the `read_only` response. Read routes never call this. */
export async function modeGate(route: RouteDef, db: D1Database): Promise<Response | null> {
  if (!route.write) return null;
  const mode = await readMode(db);
  if (route.path === IMPORT_PATH) {
    return mode === "live" ? errorResponse("read_only", "The hub is live. Import is closed.") : null;
  }
  return mode === "shadow" ? errorResponse("read_only", "The hub is in shadow mode. It takes no client writes.") : null;
}
