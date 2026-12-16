// Dev-only probe for the D1 batch-count limit.
// POST /v1/_probe/batches {n}: run n batches of 5 statements on a scratch table, in one invocation,
// and report how many finished. It exists only when env.ENABLE_PROBE === "1"; otherwise this module
// answers null and the router returns 404. Owner token only. Never set the flag in production.
import { authenticate } from "../auth";
import { errorResponse } from "../errors";
import { json } from "../router";
import type { Env } from "../index";

const PATH = "/v1/_probe/batches";
const MAX_N = 100;
const STATEMENTS_PER_BATCH = 5;
const TABLE = "_probe_scratch";

export async function handleProbe(request: Request, env: Env, url: URL): Promise<Response | null> {
  if (env.ENABLE_PROBE !== "1" || request.method !== "POST" || url.pathname !== PATH) return null;

  const who = await authenticate(request, env);
  if (!who) return errorResponse("unauthorized", "Missing, unknown or revoked token.");
  if (who.scope !== "owner") return errorResponse("forbidden", "This token's scope may not do this.");

  let n = 10;
  try {
    const body = (await request.json()) as { n?: unknown };
    if (body && body.n !== undefined) n = body.n as number;
  } catch {
    /* no body: default n */
  }
  if (!Number.isInteger(n) || n < 1 || n > MAX_N) {
    return errorResponse("rejected", `n must be an integer from 1 to ${MAX_N}.`);
  }

  const db = env.DB;
  let completed = 0;
  let error: string | null = null;
  await db.prepare(`DROP TABLE IF EXISTS ${TABLE}`).run();
  await db.prepare(`CREATE TABLE ${TABLE}(id INTEGER PRIMARY KEY AUTOINCREMENT, v INTEGER NOT NULL)`).run();
  try {
    for (let i = 0; i < n; i++) {
      await db.batch([
        db.prepare(`INSERT INTO ${TABLE}(v) VALUES(?1)`).bind(i),
        db.prepare(`UPDATE ${TABLE} SET v = v + 1 WHERE id = last_insert_rowid() AND changes() = 1`),
        db.prepare(`INSERT INTO ${TABLE}(v) SELECT v FROM ${TABLE} WHERE id = last_insert_rowid() - 1 AND changes() = 1`),
        db.prepare(`UPDATE ${TABLE} SET v = v + 1 WHERE id = last_insert_rowid() AND changes() = 1`),
        db.prepare(`SELECT COUNT(*) AS n FROM ${TABLE}`),
      ]);
      completed++;
    }
  } catch (e) {
    error = String((e as Error).message ?? e).slice(0, 300);
  } finally {
    await db.prepare(`DROP TABLE IF EXISTS ${TABLE}`).run();
  }
  return json({ ok: error === null, requested: n, completed, statements_per_batch: STATEMENTS_PER_BATCH, error });
}
