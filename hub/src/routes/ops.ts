// POST /v1/ops: the one write path for `set`-path fields.
// Envelope: shape, at most LIMITS.opsPerRequest ops (413), schema major (426). Then each op runs as
// its own D1 batch, in order, and gets its own answer {op_id, status, result}.
import { errorResponse } from "../errors";
import { nowIso, nowMs } from "../clock";
import { LIMITS, SET_FIELDS, WRITE_TABLE } from "../generated/schema";
import { validateField } from "../logic/validate";
import { json, type Handler } from "../router";
import { createStatements, rejectStatements, type Answer } from "../sql/create";
import { setStatements } from "../sql/set";
import { checkSchema } from "./meta";

type Obj = Record<string, unknown>;
type Principal = { id: string; scope: string };
type Rule = {
  scopes: readonly string[];
  valueScopes?: { false?: readonly string[] } | null;
  freeze: boolean;
  freezeDeniedValues: readonly unknown[] | null;
};

const ULID = /^[0-9A-HJKMNP-TV-Z]{26}$/;
const ISO_MS_Z = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/;
const isObj = (v: unknown): v is Obj => v !== null && typeof v === "object" && !Array.isArray(v);
const enc = new TextEncoder();

/** Fields a create op may carry: `body` plus every field whose path is `set`. */
const CREATE_FIELDS = new Set<string>([...SET_FIELDS, "body"]);
const RULES = new Map<string, Rule>(
  (WRITE_TABLE as unknown as (Rule & { field: string })[]).map((r) => [
    r.field,
    { scopes: r.scopes, valueScopes: r.valueScopes, freeze: r.freeze, freezeDeniedValues: r.freezeDeniedValues },
  ]),
);

/** The write-table scope name for a token scope. The freeze service is the table's `freeze`. */
const tableScope = (scope: string) => (scope === "service:freeze" ? "freeze" : scope);

const sortedJson = (o: Obj) => JSON.stringify(Object.fromEntries(Object.entries(o).sort(([a], [b]) => (a < b ? -1 : 1))));

/** Input-only checks for a create op. Returns the reject reason or null. Order as in vectors/ops.json. */
function checkCreate(op: Obj, scope: string): string | null {
  if (typeof op.task !== "string" || !ULID.test(op.task)) return "invalid";
  if (typeof op.client_at !== "string" || !ISO_MS_Z.test(op.client_at)) return "invalid";
  if (!Number.isInteger(op.schema) || (op.schema as number) < 1) return "invalid";
  if (!isObj(op.fields)) return "invalid";
  const fields = op.fields;
  const keys = Object.keys(fields);
  if (keys.some((k) => !CREATE_FIELDS.has(k))) return "invalid_field";
  if (tableScope(scope) === "freeze") return "forbidden"; // the freeze watcher writes `set` ops only
  const ts = tableScope(scope);
  for (const k of keys) {
    const rule = RULES.get(k)!;
    if (!rule.scopes.includes(ts)) return "forbidden";
    if (k === "private" && fields[k] === false && !rule.valueScopes?.false?.includes(ts)) return "forbidden";
  }
  if (!("name" in fields)) return "invalid";
  let tooLarge = false;
  for (const k of keys) {
    const v = fields[k];
    if (k === "body") {
      if (typeof v !== "string") return "invalid";
      if (enc.encode(v).length > LIMITS.bodyBytes) tooLarge = true;
      continue;
    }
    const errs = validateField(k, v);
    if (errs.includes("invalid")) return "invalid";
    if (errs.includes("too_large")) tooLarge = true;
  }
  if (tooLarge) return "too_large";
  if (fields.private === true && fields.delegate === true) return "delegated";
  return null;
}

/** Bind values for the tasks columns: booleans become 0/1, `delegate: true` becomes 1. */
function toColumns(fields: Obj): Obj {
  const out: Obj = {};
  for (const [k, v] of Object.entries(fields)) {
    out[k] = typeof v === "boolean" ? (v ? 1 : 0) : v;
  }
  return out;
}

const SET_FIELD_SET = new Set<string>(SET_FIELDS);

/** Input-only checks for a set op. Returns the reject reason or null. Order as in vectors/ops.json. */
function checkSet(op: Obj, scope: string): string | null {
  if (typeof op.task !== "string" || !ULID.test(op.task)) return "invalid";
  if (typeof op.client_at !== "string" || !ISO_MS_Z.test(op.client_at)) return "invalid";
  if (!Number.isInteger(op.schema) || (op.schema as number) < 1) return "invalid";
  if (typeof op.field !== "string" || !SET_FIELD_SET.has(op.field)) return "invalid_field";
  const field = op.field;
  const rule = RULES.get(field)!;
  const ts = tableScope(scope);
  if (ts === "freeze") {
    if (!rule.freeze || rule.freezeDeniedValues?.some((d) => d === op.new)) return "forbidden";
  } else if (!rule.scopes.includes(ts)) {
    return "forbidden";
  }
  if (field === "private" && op.new === false && !rule.valueScopes?.false?.includes(ts)) return "forbidden";
  const errs = validateField(field, op.new);
  if (errs.includes("invalid")) return "invalid";
  if (errs.includes("too_large")) return "too_large";
  const old = op.old;
  if (old !== null && !["string", "number", "boolean"].includes(typeof old)) return "invalid";
  return null;
}

async function runSet(db: D1Database, who: Principal, op: Obj): Promise<Answer> {
  const opId = op.op_id as string;
  const nonce = crypto.randomUUID();
  const now = nowMs();
  const reason = checkSet(op, who.scope);
  const stmts = reason
    ? rejectStatements(db, opId, who.id, nonce, now, `rejected:${reason}`)
    : setStatements(db, {
        opId,
        device: who.id,
        taskId: op.task as string,
        field: op.field as string,
        old: op.old,
        new: op.new,
        clientAt: op.client_at as string,
        nonce,
        nowMs: now,
        nowIso: nowIso(),
      });
  const results = await db.batch(stmts);
  const rows = results[results.length - 1].results as { status: string; result: string | null }[];
  return answerFrom(opId, rows[0]);
}

/**
 * A rejected create stores {parent: <task id>} as its receipt result, so a later `set` on that task
 * can answer rejected:parent_failed from SQL. The marker is internal: the answer shows null.
 */
const PARENT_KEY = "parent";

function answerFrom(op_id: string, row: { status: string; result: string | null } | undefined): Answer {
  let result: unknown = row?.result ? JSON.parse(row.result) : null;
  if (isObj(result) && Object.keys(result).length === 1 && PARENT_KEY in result) result = null;
  return { op_id, status: row?.status ?? "rejected:invalid", result };
}

async function runCreate(db: D1Database, who: Principal, op: Obj): Promise<Answer> {
  const opId = op.op_id as string;
  const nonce = crypto.randomUUID();
  const now = nowMs();
  const reason = checkCreate(op, who.scope);
  let stmts: D1PreparedStatement[];
  if (reason) {
    const marker = typeof op.task === "string" && ULID.test(op.task) ? JSON.stringify({ [PARENT_KEY]: op.task }) : null;
    stmts = rejectStatements(db, opId, who.id, nonce, now, `rejected:${reason}`, marker);
  } else {
    const fields = op.fields as Obj;
    const columns = toColumns(fields);
    // A task without status is invisible to every active list; a bare create starts active.
    if (columns.status === undefined) columns.status = "active";
    stmts = createStatements(db, {
      opId,
      device: who.id,
      taskId: op.task as string,
      columns,
      fieldsJson: sortedJson(fields),
      clientAt: op.client_at as string,
      nonce,
      nowMs: now,
      nowIso: nowIso(),
    });
  }
  const results = await db.batch(stmts);
  const rows = results[results.length - 1].results as { status: string; result: string | null }[];
  return answerFrom(opId, rows[0]);
}

export const opsHandlers: Record<string, Handler> = {
  "POST /v1/ops": async ({ request, env, principal }) => {
    let body: unknown;
    try {
      body = await request.json();
    } catch {
      return errorResponse("rejected", "Body must be JSON.");
    }
    if (!isObj(body) || !Array.isArray(body.ops)) return errorResponse("rejected", "Body must be {ops: [...]}.");
    const ops = body.ops as unknown[];
    if (ops.length > LIMITS.opsPerRequest) {
      return errorResponse("too_large", `At most ${LIMITS.opsPerRequest} ops per request.`);
    }
    for (const [n, op] of ops.entries()) {
      if (!isObj(op) || typeof op.op_id !== "string" || !ULID.test(op.op_id)) {
        return errorResponse("rejected", `ops[${n}].op_id must be a ULID.`);
      }
    }
    for (const op of ops as Obj[]) {
      const bad = checkSchema(op.schema);
      if (bad) return bad;
    }

    const answers: Answer[] = [];
    for (const op of ops as Obj[]) {
      if (op.kind === "create") {
        answers.push(await runCreate(env.DB, principal!, op));
      } else if (op.kind === "set") {
        answers.push(await runSet(env.DB, principal!, op));
      } else {
        // An unknown kind is rejected:invalid. No receipt: nothing was decided about a task.
        answers.push({ op_id: op.op_id as string, status: "rejected:invalid", result: null });
      }
    }
    return json({ answers });
  },
};
