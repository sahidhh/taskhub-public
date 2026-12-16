// Run token calls and the human answer (needs-input, 5.3, 6).
// The run token (scope `run`) is one run and one epoch. Its only route is POST /runs/:own_id/events
// with kind thought, action or question. Every write is guarded in SQL by id + epoch + state 'running'.
// `question` (alias `ask`) parks the run in `needs-input`: lease and token cleared, the `working` step back to
// `pending`, one `tasks` ntfy. POST /runs/:id/answer (owner, device, web) moves needs-input -> queued.
import { nowMs } from "../clock";
import { errorResponse } from "../errors";
import { json, type Ctx, type Handler } from "../router";
import { fenceFailure, fenceWhere } from "../runs/fence";
import { alertOnce } from "../runs/outcome";

type Row = Record<string, unknown>;
const TEXT_BYTES = 2048;
const NTFY_BODY_MAX = 200;
const bytes = (s: string) => new TextEncoder().encode(s).length;
// Body kind -> stored run_events.kind. `say` and `ask` are the CLI verb names.
const KINDS: Record<string, string> = { thought: "thought", action: "action", question: "question", say: "thought", ask: "question" };

async function readObject(request: Request): Promise<Row | Response> {
  let v: unknown = null;
  try {
    v = await request.json();
  } catch {
    v = null;
  }
  if (v === null || typeof v !== "object" || Array.isArray(v)) return errorResponse("rejected", "Body must be a JSON object.");
  return v as Row;
}

function textOf(b: Row, key: string): string | Response {
  const t = b[key];
  if (typeof t !== "string" || t.trim() === "") return errorResponse("rejected", `${key} must be a non-empty string.`);
  if (bytes(t) > TEXT_BYTES) return errorResponse("too_large", `${key} is at most ${TEXT_BYTES} bytes.`);
  return t;
}

/** Park a running run in `needs-input` with a `question` (run token) or `gate` (worker token) event. */
export async function parkNeedsInput(
  env: Ctx["env"],
  id: string,
  epoch: number,
  worker: string | null,
  kind: "question" | "gate",
  text: string,
): Promise<Response> {
  const now = nowMs();
  const prep = (sql: string, ...v: unknown[]) => env.DB.prepare(sql).bind(id, epoch, worker, ...v);
  const fence = `${fenceWhere(true)} AND phase = 'run'`;
  // Statement order matters: the UPDATE of the run goes last, so every guard above still sees `running`.
  const res = await env.DB.batch([
    prep(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, ?5, ?6, ?4 FROM runs WHERE ${fence}`, now, kind, text),
    prep(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, 'state', 'needs-input', ?4 FROM runs WHERE ${fence}`, now),
    prep(`UPDATE checkpoints SET state = 'pending', at = ?4 WHERE run_id = ?1 AND state = 'working' AND EXISTS (SELECT 1 FROM runs WHERE ${fence})`, now),
    prep(
      `UPDATE runs SET state = 'needs-input', lease_until = NULL, run_token_hash = NULL, answer = NULL, progress_at = ?4
        WHERE ${fence} RETURNING task_id, attempt`,
      now,
    ),
  ]);
  const run = (res[res.length - 1].results as Row[])[0];
  if (!run) {
    const cur = await env.DB.prepare(`SELECT state, epoch, worker, phase FROM runs WHERE id = ?1`)
      .bind(id)
      .first<{ state: string; epoch: number; worker: string | null; phase: string }>();
    if (cur && cur.state === "running" && cur.epoch === epoch && (worker === null || cur.worker === worker) && cur.phase !== "run") {
      return errorResponse("conflict", "Questions and gates are only allowed during run phase.");
    }
    return fenceFailure(env.DB, id, epoch, worker);
  }
  const code = run.task_id
    ? (await env.DB.prepare(`SELECT code FROM tasks WHERE id = ?1`).bind(run.task_id).first<{ code: number | null }>())?.code ?? null
    : null;
  await alertOnce(env, "tasks", id, `ask:${run.attempt}`, `#${code ?? "?"} needs input`, text.slice(0, NTFY_BODY_MAX));
  return json({ state: "needs-input" });
}

/** POST /runs/:id/events with a run token: {kind: thought|action|question, text, epoch?}. */
export async function runTokenEvent({ request, env, params, principal }: Ctx): Promise<Response> {
  const p = principal!;
  // One run, one epoch: another run id, or a principal that is not bound to a run (no run_id), gets 403.
  if (!p.run_id || p.epoch === undefined || p.run_id !== params.id) {
    return errorResponse("forbidden", "A run token may post events for its own run only.");
  }
  const b = await readObject(request);
  if (b instanceof Response) return b;
  if (b.epoch !== undefined && b.epoch !== p.epoch) return errorResponse("stale_epoch", "This call carries another epoch than the run token.");
  const kind = typeof b.kind === "string" ? KINDS[b.kind] : undefined;
  if (!kind) return errorResponse("rejected", "kind must be thought, action or question.");
  const text = textOf(b, "text");
  if (text instanceof Response) return text;
  const id = params.id;
  const epoch = p.epoch;

  if (kind !== "question") {
    const now = nowMs();
    const prep = (sql: string, ...v: unknown[]) => env.DB.prepare(sql).bind(id, epoch, null, ...v);
    const fence = fenceWhere(true);
    const [ins] = await env.DB.batch([
      prep(`INSERT INTO run_events(run_id, epoch, kind, text, at) SELECT id, epoch, ?5, ?6, ?4 FROM runs WHERE ${fence}`, now, kind, text),
      prep(`UPDATE runs SET progress_at = ?4 WHERE ${fence} AND changes() = 1`, now),
    ]);
    if (ins.meta.changes !== 1) return fenceFailure(env.DB, id, epoch, null);
    return json({ ok: true });
  }

  return parkNeedsInput(env, id, epoch, null, "question", text);
}

/** POST /runs/:id/answer {text}: needs-input -> queued with the answer attached. */
const answer: Handler = async ({ request, env, params }) => {
  const b = await readObject(request);
  if (b instanceof Response) return b;
  const text = textOf(b, "text");
  if (text instanceof Response) return text;
  const now = nowMs();
  const [, upd] = await env.DB.batch([
    env.DB.prepare(
      `INSERT INTO run_events(run_id, epoch, kind, text, at)
       SELECT id, epoch, 'answer', ?2, ?3 FROM runs WHERE id = ?1 AND state = 'needs-input'`,
    ).bind(params.id, text, now),
    env.DB.prepare(
      `UPDATE runs SET state = 'queued', answer = ?2, lease_until = NULL, run_token_hash = NULL
        WHERE id = ?1 AND state = 'needs-input' AND changes() = 1 RETURNING state`,
    ).bind(params.id, text),
  ]);
  if ((upd.results as Row[])[0]) return json({ state: "queued" });
  const cur = await env.DB.prepare(`SELECT state FROM runs WHERE id = ?1`).bind(params.id).first<{ state: string }>();
  if (!cur) return errorResponse("not_found", "No such run.");
  return errorResponse("conflict", `The run is ${cur.state}, not needs-input.`, { state: cur.state });
};

export const runAgentHandlers: Record<string, Handler> = {
  "POST /v1/runs/:id/answer": answer,
};
