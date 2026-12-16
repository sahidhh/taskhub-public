// Shared epoch/state guard for worker calls. Beat, release and the other worker writes reuse it.
// The write itself is ONE conditional UPDATE. When it changes no row, `fenceFailure` reads the run
// once to pick the error: no run -> 404, other epoch or other worker -> 409 stale_epoch, not running -> 409 not_running.
import { NAME_REGEX } from "../generated/schema";
import { errorResponse } from "../errors";

const NAME_RX = new RegExp(NAME_REGEX);
type Row = Record<string, unknown>;

export type FenceBody = { epoch: number; worker: string | null; rest: Row };

/** Parse `{epoch, worker?, ...}`. Returns a 422 Response when the body is not valid. */
export async function parseFenceBody(request: Request): Promise<FenceBody | Response> {
  let v: unknown = null;
  try {
    v = await request.json();
  } catch {
    v = null;
  }
  if (v === null || typeof v !== "object" || Array.isArray(v)) return errorResponse("rejected", "Body must be a JSON object with an integer epoch.");
  const b = v as Row;
  if (typeof b.epoch !== "number" || !Number.isInteger(b.epoch) || b.epoch < 0) return errorResponse("rejected", "epoch must be a non-negative integer.");
  if (b.worker !== undefined && (typeof b.worker !== "string" || !NAME_RX.test(b.worker))) {
    return errorResponse("rejected", `worker must match ${NAME_REGEX}.`);
  }
  return { epoch: b.epoch, worker: (b.worker as string | undefined) ?? null, rest: b };
}

/** SQL fragment for the guard. Binds: ?1 run id, ?2 epoch, ?3 worker or NULL. `running` adds `state = 'running'`. */
export const fenceWhere = (running: boolean): string =>
  `id = ?1 AND epoch = ?2 AND (?3 IS NULL OR worker = ?3)${running ? ` AND state = 'running'` : ""}`;

/** The error for a fenced write that changed no row. One read, no write. */
export async function fenceFailure(db: D1Database, runId: string, epoch: number, worker: string | null): Promise<Response> {
  const row = await db
    .prepare(`SELECT state, epoch, worker FROM runs WHERE id = ?1`)
    .bind(runId)
    .first<{ state: string; epoch: number; worker: string | null }>();
  if (!row) return errorResponse("not_found", "No such run.");
  if (row.epoch !== epoch || (worker !== null && row.worker !== worker)) {
    return errorResponse("stale_epoch", "This call carries an old epoch or another worker.");
  }
  return errorResponse("not_running", `The run is ${row.state}, not running.`);
}
