// Records: sections, projects, columns. Any scope but run reads; owner writes.
// Records are never deleted, only archived. Every write adds `changes` rows.
// PATCH = read the row, then one batch: UPDATE guarded by what was read, then one `changes` INSERT per
// changed field gated on changes() = 1. A guard miss answers 409 conflict.
import { LIMITS, NAME_REGEX } from "../generated/schema";
import { nowIso } from "../clock";
import { errorResponse } from "../errors";
import { json, type Handler } from "../router";
import { isRestrictedService } from "../scopes";

type Check = (v: unknown) => string | null;
type FieldDef = { check: Check; ser?: (v: unknown) => unknown };
type Row = Record<string, unknown>;

const NAME_RE = new RegExp(NAME_REGEX);
const SECTION_ID_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;
const HEX_RE = /^#[0-9A-Fa-f]{6}$/;
const STAGES = ["idea", "spec", "plan", "ready", "run", "review", "done"];
const TRIGGERS = ["manual", "auto"];
const LIMIT_KEYS: Record<string, number> = {
  timeout_min: 1,
  stale_min: 1,
  runs_per_day: 0,
  max_diff_lines: 1,
  max_fix_rounds: 0,
  max_attempts: 1,
};

const enc = new TextEncoder();
const isObj = (v: unknown): v is Row => v !== null && typeof v === "object" && !Array.isArray(v);

const text = (max: number): Check => (v) =>
  typeof v === "string" && enc.encode(v).length <= max ? null : `must be text of at most ${max} bytes`;
const label: Check = (v) =>
  typeof v === "string" && v.length >= 1 && v.length <= LIMITS.nameChars
    ? null
    : `must be 1 to ${LIMITS.nameChars} characters`;
const text2k = text(LIMITS.textBytes);
const planDir: Check = (v) => {
  if (typeof v !== "string" || v.length < 1 || v.length > LIMITS.planPathChars) return `must be 1 to ${LIMITS.planPathChars} characters`;
  if (v.startsWith("/") || v.includes("\\") || v.includes("\u0000") || v.split("/").includes("..")) {
    return "must be a relative path without .., a leading slash or a backslash";
  }
  return null;
};
const nullable = (c: Check): Check => (v) => (v === null ? null : c(v));
const bool: Check = (v) => (typeof v === "boolean" ? null : "must be true or false");
const int: Check = (v) => (Number.isSafeInteger(v) ? null : "must be an integer");
const hex: Check = (v) => (typeof v === "string" && HEX_RE.test(v) ? null : "must be a color like #6750A4");
const nameRef: Check = (v) => (typeof v === "string" && NAME_RE.test(v) ? null : `must match ${NAME_REGEX}`);
const oneOf = (list: string[]): Check => (v) =>
  typeof v === "string" && list.includes(v) ? null : `must be one of: ${list.join(", ")}`;

const runnerConfig: Check = (v) => {
  if (!isObj(v)) return "must be an object of runner name -> {agent, model}";
  for (const [k, cfg] of Object.entries(v)) {
    if (!NAME_RE.test(k)) return `runner name "${k}" must match ${NAME_REGEX}`;
    if (!isObj(cfg)) return `"${k}" must be an object`;
    for (const [ck, cv] of Object.entries(cfg)) {
      if (ck !== "agent" && ck !== "model") return `"${k}" has unknown key "${ck}"`;
      const e = nullable(text2k)(cv);
      if (e) return `"${k}.${ck}" ${e}`;
    }
  }
  return null;
};
const checksMap: Check = (v) => {
  if (!isObj(v)) return "must be an object of check name -> command";
  for (const [k, cmd] of Object.entries(v)) {
    if (!NAME_RE.test(k)) return `check name "${k}" must match ${NAME_REGEX}`;
    const e = text2k(cmd);
    if (e) return `"${k}" ${e}`;
  }
  return null;
};
const limitsMap: Check = (v) => {
  if (!isObj(v)) return "must be an object";
  for (const [k, n] of Object.entries(v)) {
    if (!(k in LIMIT_KEYS)) return `unknown limit "${k}" (allowed: ${Object.keys(LIMIT_KEYS).join(", ")})`;
    if (!Number.isSafeInteger(n) || (n as number) < LIMIT_KEYS[k]) {
      return `"${k}" must be an integer of at least ${LIMIT_KEYS[k]}`;
    }
  }
  return null;
};

/** JSON with sorted keys, so equal objects give equal text. */
function stable(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(stable).join(",")}]`;
  if (isObj(v)) {
    return `{${Object.keys(v)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${stable(v[k])}`)
      .join(",")}}`;
  }
  return JSON.stringify(v);
}

const asBool = (v: unknown) => (v ? 1 : 0);
const asJson = (v: unknown) => stable(v);

type Entity = {
  entity: "section" | "project" | "column";
  table: string;
  hasRev: boolean;
  idCheck: Check;
  fields: Record<string, FieldDef>;
  required: string[];
  jsonCols: string[];
};

const ENTITIES: Record<string, Entity> = {
  sections: {
    entity: "section",
    table: "sections",
    hasRev: true,
    idCheck: (v) => (typeof v === "string" && SECTION_ID_RE.test(v) ? null : `must match ${SECTION_ID_RE.source}`),
    fields: {
      label: { check: label },
      icon: { check: text2k },
      color: { check: hex },
      order: { check: int },
      description: { check: nullable(text2k) },
      archived: { check: bool, ser: asBool },
    },
    required: ["label", "icon", "color"],
    jsonCols: [],
  },
  projects: {
    entity: "project",
    table: "projects",
    hasRev: true,
    idCheck: nameRef,
    fields: {
      label: { check: label },
      repo: { check: nullable(text2k) },
      plan_dir: { check: nullable(planDir) },
      default_runner: { check: nullable(nameRef) },
      runner_config: { check: runnerConfig, ser: asJson },
      checks: { check: checksMap, ser: asJson },
      limits: { check: limitsMap, ser: asJson },
      auto_accept: { check: bool, ser: asBool },
      icon: { check: nullable(text2k) },
      color: { check: nullable(hex) },
      order: { check: int },
      archived: { check: bool, ser: asBool },
    },
    required: ["label"],
    jsonCols: ["runner_config", "checks", "limits"],
  },
  columns: {
    entity: "column",
    table: "columns",
    hasRev: false,
    idCheck: nameRef,
    fields: {
      label: { check: label },
      stage: { check: oneOf(STAGES) },
      order: { check: int },
      trigger: { check: oneOf(TRIGGERS) },
      system_prompt: { check: nullable(text2k) },
      on_success: { check: nullable(nameRef) },
      on_failure: { check: nullable(nameRef) },
      gate: { check: nullable(text(200)) },
      archived: { check: bool, ser: asBool },
    },
    required: ["label", "stage", "trigger"],
    jsonCols: [],
  },
};

const q = (col: string) => `"${col}"`;
export const SECRET_COLS: Record<string, string[]> = { projects: ["checks", "runner_config"], columns: ["system_prompt"] };

function present(e: Entity, row: Row): Row {
  const out: Row = { ...row };
  for (const c of e.jsonCols) {
    if (typeof out[c] === "string") out[c] = JSON.parse(out[c] as string);
  }
  return out;
}

async function readBody(request: Request): Promise<Row | null> {
  try {
    const v = await request.json();
    return isObj(v) ? v : null;
  } catch {
    return null;
  }
}

const reject = (msg: string) => errorResponse("rejected", msg);

/** Returns an error message naming the first bad field, or null. */
function validate(e: Entity, body: Row, allowed: string[]): string | null {
  for (const key of Object.keys(body)) {
    if (!allowed.includes(key)) return `${key}: unknown or read-only field`;
  }
  for (const [key, v] of Object.entries(body)) {
    if (key === "id") continue;
    const err = e.fields[key].check(v);
    if (err) return `${key}: ${err}`;
  }
  return null;
}

/** U28: on_success and on_failure must name another existing column. Returns a message or null. */
async function checkColumnTargets(db: D1Database, e: Entity, selfId: string, body: Row): Promise<string | null> {
  if (e.table !== "columns") return null;
  for (const f of ["on_success", "on_failure"]) {
    const t = body[f];
    if (typeof t !== "string") continue;
    if (t === selfId) return `${f}: a column cannot point to itself`;
    const hit = await db.prepare(`SELECT 1 AS x FROM columns WHERE id = ?1`).bind(t).first();
    if (!hit) return `${f}: no such column "${t}"`;
  }
  return null;
}

const changeRow =(db: D1Database, e: Entity, id: string, field: string | null, oldV: unknown, newV: unknown, actor: string) =>
  db
    .prepare(
      `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
       SELECT ?1, ?2, ?3, ?4, ?5, ?6, NULL, NULL, ?7 WHERE changes() = 1`,
    )
    .bind(e.entity, id, field, oldV === null || oldV === undefined ? null : String(oldV), newV === null || newV === undefined ? null : String(newV), actor, nowIso());

function listHandler(path: string): Handler {
  const e = ENTITIES[path];
  return async ({ env, principal }) => {
    const { results } = await env.DB.prepare(`SELECT * FROM ${e.table} ORDER BY "order", id`).all<Row>();
    // U2: restricted service tokens must not see check commands, runner config or system prompts.
    const hide = isRestrictedService(principal?.scope) ? SECRET_COLS[path] ?? [] : [];
    return json({
      [path]: results.map((r) => {
        const v = present(e, r);
        for (const c of hide) delete v[c];
        return v;
      }),
    });
  };
}

function createHandler(path: string): Handler {
  const e = ENTITIES[path];
  return async ({ request, env, principal }) => {
    const body = await readBody(request);
    if (!body) return reject("Body must be a JSON object.");
    const idErr = e.idCheck(body.id);
    if (idErr) return reject(`id: ${idErr}`);
    for (const f of e.required) if (!(f in body)) return reject(`${f}: required`);
    const bad = validate(e, body, ["id", ...Object.keys(e.fields)]);
    if (bad) return reject(bad);
    const badTarget = await checkColumnTargets(env.DB, e, body.id as string, body);
    if (badTarget) return reject(badTarget);

    const id = body.id as string;
    const cols: string[] = ["id"];
    const marks: string[] = ["?"];
    const vals: unknown[] = [id];
    for (const [f, def] of Object.entries(e.fields)) {
      if (!(f in body)) continue;
      cols.push(q(f));
      marks.push("?");
      vals.push((def.ser ?? ((x) => x))(body[f]));
    }
    if (!("order" in body)) {
      cols.push(q("order"));
      marks.push(`(SELECT COALESCE(MAX("order"), 0) + 1 FROM ${e.table})`);
    }
    if (e.hasRev) {
      cols.push("rev");
      marks.push("1");
    }
    const [ins] = await env.DB.batch([
      env.DB.prepare(
        `INSERT INTO ${e.table} (${cols.join(", ")}) VALUES (${marks.join(", ")}) ON CONFLICT(id) DO NOTHING`,
      ).bind(...vals),
      changeRow(env.DB, e, id, null, null, stable(body), principal!.id),
    ]);
    const row = await env.DB.prepare(`SELECT * FROM ${e.table} WHERE id = ?1`).bind(id).first<Row>();
    if ((ins.meta.changes as number) === 0) {
      return errorResponse("conflict", `${e.entity} "${id}" already exists.`, present(e, row!));
    }
    return json(present(e, row!), 201);
  };
}

function patchHandler(path: string): Handler {
  const e = ENTITIES[path];
  return async ({ request, env, params, principal }) => {
    const id = params.id;
    const old = await env.DB.prepare(`SELECT * FROM ${e.table} WHERE id = ?1`).bind(id).first<Row>();
    if (!old) return errorResponse("not_found", `No such ${e.entity}.`);
    const body = await readBody(request);
    if (!body) return reject("Body must be a JSON object.");
    if ("id" in body && body.id !== id) return reject("id: immutable");
    const patch = { ...body };
    delete patch.id;
    if (Object.keys(patch).length === 0) return reject("No fields to change.");
    const bad = validate(e, patch, Object.keys(e.fields));
    if (bad) return reject(bad);
    const badTarget = await checkColumnTargets(env.DB, e, id, patch);
    if (badTarget) return reject(badTarget);

    const changed: { col: string; oldV: unknown; newV: unknown }[] = [];
    for (const [f, v] of Object.entries(patch)) {
      const newV = (e.fields[f].ser ?? ((x) => x))(v);
      if (newV !== old[f]) changed.push({ col: f, oldV: old[f], newV });
    }
    if (changed.length === 0) return json(present(e, old));

    const sets = changed.map((c) => `${q(c.col)} = ?`);
    const vals: unknown[] = changed.map((c) => c.newV);
    if (e.hasRev) sets.push("rev = rev + 1");
    vals.push(id);
    let guard: string;
    if (e.hasRev) {
      guard = "rev = ?";
      vals.push(old.rev);
    } else {
      guard = changed.map((c) => `${q(c.col)} IS ?`).join(" AND ");
      for (const c of changed) vals.push(c.oldV);
    }
    const [upd] = await env.DB.batch([
      env.DB.prepare(`UPDATE ${e.table} SET ${sets.join(", ")} WHERE id = ? AND ${guard}`).bind(...vals),
      ...changed.map((c) => changeRow(env.DB, e, id, c.col, c.oldV, c.newV, principal!.id)),
    ]);
    const row = await env.DB.prepare(`SELECT * FROM ${e.table} WHERE id = ?1`).bind(id).first<Row>();
    if ((upd.meta.changes as number) === 0) {
      return errorResponse("conflict", `${e.entity} "${id}" changed meanwhile. Read it and retry.`, present(e, row!));
    }
    return json(present(e, row!));
  };
}

export const recordHandlers: Record<string, Handler> = {};
for (const path of Object.keys(ENTITIES)) {
  recordHandlers[`GET /v1/${path}`] = listHandler(path);
  recordHandlers[`POST /v1/${path}`] = createHandler(path);
  recordHandlers[`PATCH /v1/${path}/:id`] = patchHandler(path);
}
