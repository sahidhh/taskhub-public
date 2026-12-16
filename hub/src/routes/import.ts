// POST /v1/import (service:import, shadow mode only).
// Body: {tasks?: [{record, body?, docs?: [{kind, name, text}], at?: {field: iso}}], set_counter?: int,
//        prune_keep?: [task id]}. At most 20 tasks per request (query budget).
// Per task: one db.batch(): upsert the task only when a value differs, upsert docs only when the text
// differs, insert a seed `changes` row for each (entity_id, field, at) not yet present (actor `import`).
// Codes are given by the importer tool, not here. Running the same payload twice changes nothing.
import { nowIso } from "../clock";
import { errorResponse } from "../errors";
import { LIMITS } from "../generated/schema";
import { validateTask } from "../logic/validate";
import { json, type Handler } from "../router";
import { parseDocKind } from "./docs";

type Obj = Record<string, unknown>;
const isObj = (v: unknown): v is Obj => v !== null && typeof v === "object" && !Array.isArray(v);
const enc = new TextEncoder();
const ISO_MS_Z = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/;
const FIELD_NAME = /^[a-z_]{1,40}$/;
const MAX_TASKS = 20;
/** Hub-owned columns. A record may not carry them. */
const FORBIDDEN = new Set(["body", "body_rev", "rev", "deleted_at"]);
const q = (c: string) => `"${c}"`;

type Doc = { kind: string; name: string; text: string; size: number };
type Plan = { id: string; record: Obj; body: string; docs: Doc[]; at: [string, string][] };

const rejected = (msg: string) => errorResponse("rejected", msg);

/** Check one task entry. Returns a Plan or an error Response. */
function planTask(raw: unknown, index: number): Plan | Response {
  const where = `tasks[${index}]`;
  if (!isObj(raw) || !isObj(raw.record)) return rejected(`${where}: record is required.`);
  const record = raw.record;
  if (Object.keys(record).some((k) => FORBIDDEN.has(k))) return rejected(`${where}: record has a hub-owned field.`);
  // validateTask wants a hub `rev`. The import never carries one, so check a copy with a dummy.
  const errs = validateTask({ ...record, rev: 1 });
  if (errs.includes("too_large")) return errorResponse("too_large", `${where}: a field is too large.`);
  if (errs.length > 0) return rejected(`${where}: record is not valid (${errs.join(",")}).`);
  const body = raw.body === undefined ? "" : raw.body;
  if (typeof body !== "string") return rejected(`${where}: body must be text.`);
  if (enc.encode(body).length > LIMITS.bodyBytes) return errorResponse("too_large", `${where}: body is too large.`);

  const docs: Doc[] = [];
  if (raw.docs !== undefined) {
    if (!Array.isArray(raw.docs)) return rejected(`${where}: docs must be a list.`);
    for (const d of raw.docs) {
      if (!isObj(d) || typeof d.kind !== "string" || typeof d.text !== "string") return rejected(`${where}: bad doc.`);
      const name = d.name === undefined || d.name === null ? "" : d.name;
      if (typeof name !== "string") return rejected(`${where}: bad doc name.`);
      const parsed = parseDocKind(d.kind === "attach" ? `attach:${name}` : d.kind);
      if (!parsed || (d.kind !== "attach" && name !== "")) return rejected(`${where}: bad doc kind or name.`);
      const size = enc.encode(d.text).length;
      if (size > LIMITS.docBytes) return errorResponse("too_large", `${where}: a doc is too large.`);
      docs.push({ kind: parsed.kind, name: parsed.name, text: d.text, size });
    }
  }

  const at: [string, string][] = [];
  if (raw.at !== undefined) {
    if (!isObj(raw.at)) return rejected(`${where}: at must be an object.`);
    for (const [f, v] of Object.entries(raw.at)) {
      if (!FIELD_NAME.test(f) || typeof v !== "string" || !ISO_MS_Z.test(v)) return rejected(`${where}: bad at entry.`);
      at.push([f, v]);
    }
  }
  return { id: record.id as string, record, body, docs, at };
}

/** Column value for a record field: booleans become 0/1, lists become canonical JSON. */
function columnValue(v: unknown): unknown {
  if (typeof v === "boolean") return v ? 1 : 0;
  if (Array.isArray(v)) return JSON.stringify([...new Set(v as string[])].sort());
  return v;
}

/** Text for the `new` column of a seed row. */
function seedText(v: unknown): string | null {
  if (v === undefined || v === null) return null;
  return typeof v === "string" ? v : JSON.stringify(v);
}

function taskStatements(db: D1Database, p: Plan, now: string): D1PreparedStatement[] {
  const fieldCols = Object.keys(p.record).filter((k) => k !== "id");
  const cols = [...fieldCols, "body"];
  const vals = [...fieldCols.map((c) => columnValue(p.record[c])), p.body];
  // ?1 id, ?2.. columns
  const marks = cols.map((_, i) => `?${i + 2}`);
  const sets = cols.map((c) => `${q(c)} = excluded.${q(c)}`);
  const differs = cols.map((c) => `tasks.${q(c)} IS NOT excluded.${q(c)}`);
  const out: D1PreparedStatement[] = [
    db
      .prepare(
        `INSERT INTO tasks("id", ${cols.map(q).join(", ")}) VALUES(?1, ${marks.join(", ")})
         ON CONFLICT(id) DO UPDATE SET ${sets.join(", ")},
           body_rev = CASE WHEN tasks.body IS NOT excluded.body THEN tasks.body_rev + 1 ELSE tasks.body_rev END,
           rev = tasks.rev + 1
         WHERE ${differs.join(" OR ")}`,
      )
      .bind(p.id, ...vals),
  ];
  const stamp = typeof p.record.updated === "string" ? p.record.updated : now;
  for (const d of p.docs) {
    out.push(
      db
        .prepare(
          `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by, agent_draft)
           VALUES(?1, ?2, ?3, 1, ?4, ?5, ?6, 'import', 0)
           ON CONFLICT(task_id, kind, name) DO UPDATE SET
             rev = task_docs.rev + 1, text = excluded.text, size = excluded.size,
             updated = excluded.updated, updated_by = excluded.updated_by
           WHERE task_docs.text IS NOT excluded.text`,
        )
        .bind(p.id, d.kind, d.name, d.text, d.size, stamp),
    );
  }
  for (const [field, at] of p.at) {
    out.push(
      db
        .prepare(
          `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
           SELECT 'task', ?1, ?2, NULL, ?3, 'import', NULL, NULL, ?4
           WHERE NOT EXISTS(SELECT 1 FROM changes WHERE entity = 'task' AND entity_id = ?1 AND field = ?2 AND at = ?4)`,
        )
        .bind(p.id, field, seedText(p.record[field]), at),
    );
  }
  return out;
}

const importHandler: Handler = async ({ request, env }) => {
  let body: unknown;
  try {
    body = await request.json();
  } catch {
    return rejected("Body must be JSON.");
  }
  if (!isObj(body)) return rejected("Body must be an object.");
  const { tasks, set_counter: setCounter, prune_keep: pruneKeep } = body;
  if (tasks === undefined && setCounter === undefined && pruneKeep === undefined) return rejected("Nothing to import.");

  if (tasks !== undefined) {
    if (!Array.isArray(tasks)) return rejected("tasks must be a list.");
    if (tasks.length > MAX_TASKS) return errorResponse("too_large", `At most ${MAX_TASKS} tasks per request.`);
  }
  if (setCounter !== undefined && (!Number.isInteger(setCounter) || (setCounter as number) < 1)) {
    return rejected("set_counter must be an integer of 1 or more.");
  }
  if (
    pruneKeep !== undefined &&
    (!Array.isArray(pruneKeep) || pruneKeep.length === 0 || pruneKeep.some((i) => typeof i !== "string"))
  ) {
    return rejected("prune_keep must be a non-empty list of task ids.");
  }

  // Validate everything first, so a bad payload writes nothing.
  const plans: Plan[] = [];
  for (const [i, t] of ((tasks as unknown[] | undefined) ?? []).entries()) {
    const p = planTask(t, i);
    if (p instanceof Response) return p;
    plans.push(p);
  }

  const now = nowIso();
  let changed = 0;
  for (const p of plans) {
    try {
      const res = await env.DB.batch(taskStatements(env.DB, p, now));
      if ((res[0].meta.changes as number) === 1) changed++;
    } catch {
      return rejected(`Task ${p.id} was not written (a duplicate code is the usual cause).`);
    }
  }

  const reply: Obj = { tasks: plans.length, changed };
  if (setCounter !== undefined) {
    await env.DB.prepare(`UPDATE code_counter SET "next" = ?1 WHERE id = 1`).bind(setCounter).run();
    reply.set_counter = setCounter;
  }
  if (pruneKeep !== undefined) {
    // One bind for the whole id list: D1 allows few bound parameters per statement.
    const keep = JSON.stringify(pruneKeep);
    const notKept = `NOT IN (SELECT value FROM json_each(?1))`;
    const res = await env.DB.batch([
      env.DB.prepare(`DELETE FROM changes WHERE entity IN ('task', 'doc') AND entity_id ${notKept}`).bind(keep),
      env.DB.prepare(`DELETE FROM task_docs WHERE task_id ${notKept}`).bind(keep),
      env.DB.prepare(`DELETE FROM plan_bundles WHERE task_id ${notKept}`).bind(keep),
      env.DB.prepare(`DELETE FROM tasks WHERE id ${notKept}`).bind(keep),
    ]);
    reply.pruned = res[3].meta.changes as number;
  }
  return json(reply);
};

export const importHandlers: Record<string, Handler> = {
  "POST /v1/import": importHandler,
};
