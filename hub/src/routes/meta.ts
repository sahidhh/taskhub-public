// GET /v1/health and GET /v1/schema, plus the schema-major check used by POST /ops.
import { ENUMS, LIMITS, OFFLINE_FIELDS, PAGE, SCHEMA_VERSION, SET_FIELDS } from "../generated/schema";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";

/** An op with a schema major above the hub's gets 426 `upgrade_required`. Null = fine. */
export function checkSchema(n: unknown): Response | null {
  if (typeof n !== "number" || !Number.isInteger(n)) return null;
  if (n > SCHEMA_VERSION) {
    return errorResponse(
      "upgrade_required",
      `Schema ${n} is newer than this hub (${SCHEMA_VERSION}). Update the app.`,
    );
  }
  return null;
}

export const metaHandlers: Record<string, Handler> = {
  "GET /v1/health": async ({ env }) => {
    const { results } = await env.DB.prepare(
      `SELECT "key", value FROM meta WHERE "key" IN ('schema_version', 'mode')`,
    ).all<{ key: string; value: string }>();
    const meta = Object.fromEntries(results.map((r) => [r.key, r.value]));
    return json({
      ok: true,
      schema_version: Number(meta.schema_version ?? SCHEMA_VERSION),
      mode: meta.mode ?? "shadow",
    });
  },

  "GET /v1/schema": async () =>
    json({
      schema_version: SCHEMA_VERSION,
      enums: ENUMS,
      limits: LIMITS,
      page: PAGE,
      set_fields: SET_FIELDS,
      offline_fields: OFFLINE_FIELDS,
    }),
};
