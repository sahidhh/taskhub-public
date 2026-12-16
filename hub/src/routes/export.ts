// GET /v1/export?cursor= (service:export). Read only.
// A page is 50 tasks in id order, deleted and private tasks included (export.py decides what to write).
// Reply: {tasks: [{record, body, docs: [{kind, name, text}], at: {field: iso}, private, deleted_at}], next_cursor}.
// `record` has every task field except `body`, in the op shape of GET /tasks/:id. `at` = latest changes.at per field.
// `runs`: [{id, state, result, branch, cp_done, cp_total}] by run id, for run.md. Plain columns only.
// `plan_bundle`: null, or {rev, layout, spec_path, sha256, manifest, files: [{name, text}]} (files by name). Never for a
// private task (fail closed: only `private = 0`), and bundle file rows (kind 'plan', name <> '') are never in `docs`.
// A page also stops once the summed bundle text passes 4 MB (at least one task); the cursor is the last task returned.
// One db.batch() of six reads: the page, its docs, its stamps, its runs and its bundles come from the same page of ids.
import { errorResponse } from "../errors";
import { FIELDS } from "../generated/schema";
import { json, type Handler } from "../router";
import { taskView } from "./tasks";

type Row = Record<string, unknown>;
const PAGE_SIZE = 50;
const BUNDLE_BYTE_BUDGET = 4_000_000; // a page stops once its bundle text passes this; it always holds one task
const enc = new TextEncoder();
const RECORD_FIELDS = (FIELDS as readonly string[]).filter((f) => f !== "body");

const b64 = (id: string) => btoa(JSON.stringify({ after_id: id })).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
function unb64(s: string): string | null {
  try {
    const o = JSON.parse(atob(s.replace(/-/g, "+").replace(/_/g, "/")));
    return typeof o?.after_id === "string" ? o.after_id : null;
  } catch {
    return null;
  }
}

const exportHandler: Handler = async ({ env, url }) => {
  let afterId = "";
  const raw = url.searchParams.get("cursor");
  if (raw) {
    const c = unb64(raw);
    if (c === null) return errorResponse("rejected", "cursor is not valid.");
    afterId = c;
  }
  const ids = `SELECT id FROM tasks WHERE id > ?1 ORDER BY id LIMIT ${PAGE_SIZE}`;
  const [t, d, a, u, pb, pf] = await env.DB.batch([
    env.DB.prepare(`SELECT * FROM tasks WHERE id > ?1 ORDER BY id LIMIT ${PAGE_SIZE + 1}`).bind(afterId),
    env.DB.prepare(
      `SELECT task_id, kind, name, text FROM task_docs WHERE task_id IN (${ids}) AND NOT (kind = 'plan' AND name <> '') ORDER BY task_id, kind, name`,
    ).bind(afterId),
    env.DB.prepare(
      `SELECT entity_id, field, MAX(at) AS at FROM changes
        WHERE entity = 'task' AND field IS NOT NULL AND entity_id IN (${ids})
        GROUP BY entity_id, field ORDER BY entity_id, field`,
    ).bind(afterId),
    env.DB.prepare(
      `SELECT r.task_id, r.id, r.state, r.result, r.branch,
              (SELECT COUNT(*) FROM checkpoints c WHERE c.run_id = r.id AND c.state = 'completed') AS cp_done,
              (SELECT COUNT(*) FROM checkpoints c WHERE c.run_id = r.id) AS cp_total
         FROM runs r WHERE r.task_id IN (${ids}) ORDER BY r.task_id, r.id`,
    ).bind(afterId),
    env.DB.prepare(
      `SELECT b.task_id, b.rev, b.layout, b.spec_path, b.manifest, b.sha256 FROM plan_bundles b
         JOIN tasks t ON t.id = b.task_id WHERE t.private = 0 AND b.task_id IN (${ids}) ORDER BY b.task_id`,
    ).bind(afterId),
    env.DB.prepare(
      `SELECT d.task_id, d.name, d.text FROM task_docs d JOIN tasks t ON t.id = d.task_id
        WHERE t.private = 0 AND d.kind = 'plan' AND d.name <> '' AND d.task_id IN (${ids}) ORDER BY d.task_id, d.name`,
    ).bind(afterId),
  ]);
  const rows = t.results as Row[];
  const more = rows.length > PAGE_SIZE;
  const page = more ? rows.slice(0, PAGE_SIZE) : rows;

  const docs = new Map<string, Row[]>();
  for (const r of d.results as Row[]) {
    const list = docs.get(r.task_id as string) ?? [];
    list.push({ kind: r.kind, name: r.name, text: r.text });
    docs.set(r.task_id as string, list);
  }
  const at = new Map<string, Record<string, string>>();
  for (const r of a.results as Row[]) {
    const m = at.get(r.entity_id as string) ?? {};
    m[r.field as string] = r.at as string;
    at.set(r.entity_id as string, m);
  }

  const runs = new Map<string, Row[]>();
  for (const r of u.results as Row[]) {
    const { task_id, ...rest } = r;
    const list = runs.get(task_id as string) ?? [];
    list.push(rest);
    runs.set(task_id as string, list);
  }

  const files = new Map<string, Row[]>();
  for (const r of pf.results as Row[]) {
    const list = files.get(r.task_id as string) ?? [];
    list.push({ name: r.name, text: r.text });
    files.set(r.task_id as string, list);
  }
  const bundles = new Map<string, Row>();
  for (const r of pb.results as Row[]) {
    let manifest: unknown = null;
    try {
      manifest = JSON.parse(r.manifest as string);
    } catch {
      /* a bad manifest is exported as null; the files still go */
    }
    bundles.set(r.task_id as string, {
      rev: r.rev, layout: r.layout, spec_path: r.spec_path, sha256: r.sha256, manifest, files: files.get(r.task_id as string) ?? [],
    });
  }

  let used = 0;
  let keep = 0;
  for (const row of page) {
    keep++;
    if (row.private !== 0) continue;
    for (const f of files.get(row.id as string) ?? []) used += enc.encode(f.text as string).length;
    if (used > BUNDLE_BYTE_BUDGET) break;
  }
  const cut = keep < page.length;
  const tasks = page.slice(0, keep).map((row) => {
    const record = taskView(row, RECORD_FIELDS);
    return {
      record,
      body: (row.body as string) ?? "",
      docs: docs.get(row.id as string) ?? [],
      at: at.get(row.id as string) ?? {},
      runs: runs.get(row.id as string) ?? [],
      plan_bundle: row.private === 0 ? (bundles.get(row.id as string) ?? null) : null,
      private: record.private,
      deleted_at: record.deleted_at,
    };
  });
  return json({ tasks, next_cursor: more || cut ? b64(page[keep - 1].id as string) : null });
};

export const exportHandlers: Record<string, Handler> = {
  "GET /v1/export": exportHandler,
};
