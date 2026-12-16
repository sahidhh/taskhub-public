// PUT/GET /v1/tasks/:id/plan-bundle. Spec plan-bundles, Interfaces: Routes, Push batch.
// File rows live in task_docs (kind 'plan', name = path); the header lives in plan_bundles.
//  is the thin push: one guarded batch. The full guards, limits and name checks follow.
import { nowIso } from "../clock";
import { errorResponse } from "../errors";
import { KEY_LIKE_NAME_REGEX, KEY_LIKE_REGEX, LIMITS } from "../generated/schema";
import { CHAIN_ADVICE, isBundleName, parseBundle, type BundleFile, type BundleManifest } from "../logic/bundle";
import { json, type Handler } from "../router";

const ACTIVE = "'queued','running','needs-input','review'";
const enc = new TextEncoder();
const KEY_RX = new RegExp(KEY_LIKE_REGEX);
const NAME_KEY_RX = new RegExp(KEY_LIKE_NAME_REGEX);
/** Race hook for tests: runs after the pre-batch read, before the batch (same idea as startHooks). */
export const bundleHooks: { afterRead: null | (() => Promise<void>) } = { afterRead: null };
// One JSON-escaped control character takes 6 bytes, so the body cap is 6x the text cap plus slack.
export const MAX_BODY = LIMITS.planBundleBytes * 6 + 65536;

/** Read the body in chunks and stop at MAX_BODY. null = too large. */
export async function readBounded(request: Request): Promise<string | null> {
  const len = Number(request.headers.get("content-length"));
  if (Number.isFinite(len) && len > MAX_BODY) return null;
  if (!request.body) return "";
  const reader = request.body.getReader();
  const parts: Uint8Array[] = [];
  let got = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    got += value.length;
    if (got > MAX_BODY) {
      await reader.cancel();
      return null;
    }
    parts.push(value);
  }
  const all = new Uint8Array(got);
  let at = 0;
  for (const c of parts) {
    all.set(c, at);
    at += c.length;
  }
  return new TextDecoder().decode(all);
}

export const sha256 = async (files: BundleFile[]) => {
  const chunks = [...files]
    .sort((x, y) => (x.name < y.name ? -1 : 1))
    .map((f) => {
      const text = enc.encode(f.text);
      return enc.encode(`${f.name}\u0000${text.length}\u0000`).length + text.length + 1;
    });
  const out = new Uint8Array(chunks.reduce((s, n) => s + n, 0));
  let at = 0;
  for (const f of [...files].sort((x, y) => (x.name < y.name ? -1 : 1))) {
    const text = enc.encode(f.text);
    const head = enc.encode(`${f.name}\u0000${text.length}\u0000`);
    out.set(head, at);
    out.set(text, at + head.length);
    at += head.length + text.length + 1; // the last byte stays 0
  }
  const d = await crypto.subtle.digest("SHA-256", out);
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
};

/** Shared by PUT plan-bundle and POST apply-plan: caps, names, key scan, model pairs, parser. Returns the manifest or the error Response. */
export async function validateBundle(
  db: D1Database,
  layout: "tier2" | "tier3",
  list: BundleFile[],
  givenSpec: string | null,
): Promise<BundleManifest | Response> {
  if (list.length > LIMITS.planBundleFiles) return errorResponse("too_large", `A bundle has at most ${LIMITS.planBundleFiles} files.`);
  // Check the length first: the scan must never run on a huge name. A key-like name is reported by index only. Never echo the raw name.
  const nameKeys = list.flatMap((f, i) => (f.name.length <= LIMITS.planPathChars && NAME_KEY_RX.test(f.name) ? [{ file: `#${i}`, line: 0, code: "key_like" }] : []));
  if (nameKeys.length) return errorResponse("rejected", "Key-like text found. Remove it and push again.", { problems: nameKeys });
  // The empty name is the legacy plan doc. A duplicate name would break the task_docs key.
  const seen = new Set<string>();
  const badNames: { file: string; line: number; code: string }[] = [];
  // Names clash when equal ignoring case, or when one is a directory prefix of another.
  const keys = list.map((f) => f.name.toLowerCase());
  for (const [i, f] of list.entries()) {
    const k = keys[i];
    const dir = keys.some((o) => o.startsWith(`${k}/`));
    if (!isBundleName(f.name) || seen.has(k) || dir) badNames.push({ file: f.name, line: 0, code: "bad_name" });
    seen.add(k);
  }
  if (badNames.length) return errorResponse("rejected", "File names must be unique and valid relative paths.", { problems: badNames });
  let sum = 0;
  for (const f of list) {
    const size = enc.encode(f.text).length;
    if (size > LIMITS.docBytes) return errorResponse("too_large", `${f.name}: a file is at most ${LIMITS.docBytes} bytes.`);
    sum += size;
  }
  if (sum > LIMITS.planBundleBytes) return errorResponse("too_large", `A bundle is at most ${LIMITS.planBundleBytes} bytes.`);
  // Report file and line only, never the matched text.
  const keyProblems: { file: string; line: number; code: string }[] = [];
  for (const f of list) {
    f.text.split("\n").forEach((ln, i) => {
      if (KEY_RX.test(ln)) keyProblems.push({ file: f.name, line: i + 1, code: "key_like" });
    });
  }
  if (keyProblems.length) return errorResponse("rejected", "Key-like text found. Remove it and push again.", { problems: keyProblems });
  // a step pair must be offered by a device that claimed (union of devices.model_pairs). No claim yet = none known.
  let known: Set<string> | null = null;
  if (list.some((f) => /^model:/m.test(f.text))) {
    const rows = await db.prepare(`SELECT model_pairs FROM devices WHERE revoked_at IS NULL AND model_pairs IS NOT NULL`).all<{ model_pairs: string }>();
    known = new Set(rows.results.flatMap((r) => { try { const v = JSON.parse(r.model_pairs); return Array.isArray(v) ? v.filter((x) => typeof x === "string") : []; } catch { return []; } }));
  }
  const { manifest, errors } = parseBundle(layout, list, givenSpec, known);
  if (!manifest) {
    const advice = errors.some((x) => x.code === "too_many_steps") ? CHAIN_ADVICE : "The bundle is not valid.";
    return errorResponse("rejected", advice, { problems: errors });
  }
  return manifest;
}

export const isBundleFiles = (v: unknown): v is BundleFile[] =>
  Array.isArray(v) && v.every((f) => f && typeof f.name === "string" && typeof f.text === "string");

const putBundle: Handler = async ({ request, env, params, principal }) => {
  let b: Record<string, unknown> | null = null;
  try {
    const raw = await readBounded(request);
    if (raw === null) return errorResponse("too_large", `The request body is over the read cap of ${MAX_BODY} bytes.`);
    const v = JSON.parse(raw);
    if (v !== null && typeof v === "object" && !Array.isArray(v)) b = v as Record<string, unknown>;
  } catch {
    b = null;
  }
  if (!b) return errorResponse("rejected", "Body must be a JSON object {base_rev, layout, files}.");
  if (!Number.isInteger(b.base_rev) || (b.base_rev as number) < 0) {
    return errorResponse("rejected", "base_rev must be an integer of 0 or more.");
  }
  if (b.layout !== "tier2" && b.layout !== "tier3") return errorResponse("rejected", "layout must be tier2 or tier3.");
  const list = b.files;
  if (!isBundleFiles(list)) return errorResponse("rejected", "files must be a list of {name, text}.");
  // spec_path is a string, or absent or null. The parser checks the name rule (bad_name on file spec_path).
  if (b.spec_path !== undefined && b.spec_path !== null && typeof b.spec_path !== "string") {
    return errorResponse("rejected", "spec_path must be a string or null.");
  }
  const givenSpec = (b.spec_path as string | null | undefined) ?? null;
  const manifest = await validateBundle(env.DB, b.layout, list, givenSpec);
  if (manifest instanceof Response) return manifest;

  const db = env.DB;
  const id = params.id;
  const base = b.base_rev as number;
  const rev = base + 1;
  const now = nowIso();
  const actor = principal!.id;
  const total = list.reduce((s, f) => s + enc.encode(f.text).length, 0);
  const hash = await sha256(list);
  // ?1 task, ?2 base (NULL for 0), ?3 now, ?4 actor
  const GUARD = `EXISTS(SELECT 1 FROM tasks WHERE id = ?1 AND deleted_at IS NULL)
    AND (SELECT rev FROM plan_bundles WHERE task_id = ?1) IS ?2
    AND NOT EXISTS(SELECT 1 FROM runs WHERE task_id = ?1 AND state IN (${ACTIVE}))`;
  const baseBind = base === 0 ? null : base;
  const cur = await db.prepare(`SELECT rev FROM plan_bundles WHERE task_id = ?1`).bind(id).first<{ rev: number }>();
  if ((cur?.rev ?? 0) !== base) {
    const live = await db.prepare(`SELECT 1 AS x FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(id).first();
    return live ? errorResponse("conflict", "base_rev is not current.") : errorResponse("not_found", "No such task.");
  }
  if (bundleHooks.afterRead) await bundleHooks.afterRead();
  const stmts = [
    db.prepare(`DELETE FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> '' AND ${GUARD}`).bind(id, baseBind),
    ...list.map((f) =>
      db
        .prepare(
          `INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by, agent_draft)
           SELECT ?1, 'plan', ?5, ?6, ?7, ?8, ?3, ?4, 0 WHERE ${GUARD}`,
        )
        .bind(id, baseBind, now, actor, f.name, rev, f.text, enc.encode(f.text).length),
    ),
    db
      .prepare(
        `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by)
         SELECT ?1, ?5, ?6, ?7, ?8, ?9, ?10, ?3, ?4 WHERE ${GUARD}
         ON CONFLICT(task_id) DO UPDATE SET rev = excluded.rev, layout = excluded.layout, spec_path = excluded.spec_path,
           manifest = excluded.manifest, total_bytes = excluded.total_bytes, sha256 = excluded.sha256,
           pushed_at = excluded.pushed_at, pushed_by = excluded.pushed_by`,
      )
      .bind(id, baseBind, now, actor, rev, manifest.layout, manifest.spec_path, JSON.stringify(manifest), total, hash),
    db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'doc', ?1, 'plan-bundle', NULL, ?2, ?3, NULL, NULL, ?4 WHERE changes() = 1`,
      )
      .bind(id, String(rev), actor, now),
  ];
  const results = await db.batch(stmts);
  // The upsert is guarded: it changes one row only when our batch won.
  if (results[list.length + 1].meta.changes !== 1) {
    const live = await db.prepare(`SELECT 1 AS x FROM tasks WHERE id = ?1 AND deleted_at IS NULL`).bind(id).first();
    if (!live) return errorResponse("not_found", "No such task.");
    return errorResponse("conflict", "base_rev is not current, or the task has an active run.");
  }
  return json({ rev, layout: manifest.layout, spec_path: manifest.spec_path, total_bytes: total, sha256: hash, steps: manifest.steps });
};

const getBundle: Handler = async ({ env, params, url }) => {
  const db = env.DB;
  const head = await db
    .prepare(
      `SELECT p.rev, p.layout, p.spec_path, p.manifest, p.sha256, p.pushed_at, p.pushed_by
         FROM plan_bundles p JOIN tasks t ON t.id = p.task_id WHERE p.task_id = ?1 AND t.deleted_at IS NULL`,
    )
    .bind(params.id)
    .first<{ rev: number; layout: string; spec_path: string | null; manifest: string; sha256: string; pushed_at: string; pushed_by: string }>();
  const want = url.searchParams.get("rev");
  if (!head || (want !== null && Number(want) !== head.rev)) return errorResponse("not_found", "No such plan bundle.");
  const rows = await db
    .prepare(`SELECT name, text, size FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> '' AND rev = ?2 ORDER BY name`)
    .bind(params.id, head.rev)
    .all<{ name: string; text: string; size: number }>();
  const manifest = JSON.parse(head.manifest) as { steps: unknown[] };
  return json({
    rev: head.rev,
    layout: head.layout,
    spec_path: head.spec_path,
    sha256: head.sha256,
    steps: manifest.steps,
    files: rows.results,
    pushed_at: head.pushed_at,
    pushed_by: head.pushed_by,
  });
};

const deleteBundle: Handler = async ({ env, params, principal }) => {
  const db = env.DB;
  const id = params.id;
  const has = await db
    .prepare(`SELECT 1 AS x FROM plan_bundles p JOIN tasks t ON t.id = p.task_id WHERE p.task_id = ?1 AND t.deleted_at IS NULL`)
    .bind(id)
    .first();
  if (!has) return errorResponse("not_found", "No such plan bundle.");
  // ?1 task. The same active-run guard as the push; one batch, so a run that starts in between wins.
  const GUARD = `EXISTS(SELECT 1 FROM plan_bundles WHERE task_id = ?1)
    AND NOT EXISTS(SELECT 1 FROM runs WHERE task_id = ?1 AND state IN (${ACTIVE}))`;
  const results = await db.batch([
    db.prepare(`DELETE FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> '' AND ${GUARD}`).bind(id),
    db.prepare(`DELETE FROM plan_bundles WHERE task_id = ?1 AND ${GUARD}`).bind(id),
    db
      .prepare(
        `INSERT INTO changes(entity, entity_id, field, old, new, actor, op_id, client_at, at)
         SELECT 'doc', ?1, 'plan-bundle', NULL, NULL, ?2, NULL, NULL, ?3 WHERE changes() = 1`,
      )
      .bind(id, principal!.id, nowIso()),
  ]);
  if (results[1].meta.changes !== 1) {
    const still = await db.prepare(`SELECT 1 AS x FROM plan_bundles WHERE task_id = ?1`).bind(id).first();
    return still ? errorResponse("conflict", "The task has an active run.") : errorResponse("not_found", "No such plan bundle.");
  }
  return json({ deleted: true });
};

export const planBundleHandlers: Record<string, Handler> = {
  "PUT /v1/tasks/:id/plan-bundle": putBundle,
  "GET /v1/tasks/:id/plan-bundle": getBundle,
  "DELETE /v1/tasks/:id/plan-bundle": deleteBundle,
};
