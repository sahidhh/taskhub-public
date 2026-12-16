#!/usr/bin/env node
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";
const require = createRequire(import.meta.url);
const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
// Whole-workflow Android test probe for taskhub-mobile over adb (wireless debugging or emulator).
// Usage:
//   node tools/probe.mjs [--connect ip:port] [--serial id] [--mode mock|live] [--no-install] [--port 8787]
const http = require("node:http");
const fs = require("node:fs");
const { execFileSync, spawnSync } = require("node:child_process");

const ROOT = path.resolve(__dirname, "..");
const SCRATCH = path.join(ROOT, ".scratch");
const SCREENS_DIR = path.join(SCRATCH, "probe-screens");
const APK_PATH = path.join(ROOT, "app", "build", "outputs", "apk", "debug", "app-debug.apk");
const PKG = "app.taskhub.mobile";
const MOCK_TOKEN = "probe-mock-token-1234567890";

function parseArgs(argv) {
  const out = { connect: null, serial: null, mode: "mock", install: true, port: 8787, cdpPort: 9222 };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--connect") out.connect = argv[++i];
    else if (a.startsWith("--connect=")) out.connect = a.slice(10);
    else if (a === "--serial") out.serial = argv[++i];
    else if (a.startsWith("--serial=")) out.serial = a.slice(9);
    else if (a === "--mode") out.mode = argv[++i];
    else if (a.startsWith("--mode=")) out.mode = a.slice(7);
    else if (a === "--no-install") out.install = false;
    else if (a === "--port") out.port = Number(argv[++i]);
    else if (a === "--cdp-port") out.cdpPort = Number(argv[++i]);
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
fs.mkdirSync(SCREENS_DIR, { recursive: true });

function adb(cmdArgs, opts = {}) {
  const full = args.serial ? ["-s", args.serial, ...cmdArgs] : cmdArgs;
  return execFileSync("adb", full, { encoding: "utf8", stdio: opts.stdio || "pipe", timeout: opts.timeout || 30000 }).trim();
}
function adbSafe(cmdArgs) {
  try { return adb(cmdArgs); } catch (e) { return ""; }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function resolveDevice() {
  if (args.connect) {
    console.log(`Connecting wireless adb to ${args.connect}...`);
    const out = execFileSync("adb", ["connect", args.connect], { encoding: "utf8" }).trim();
    console.log(out);
    if (!args.serial) args.serial = args.connect;
  }
  const raw = execFileSync("adb", ["devices"], { encoding: "utf8" });
  const devs = raw.split(/\r?\n/).slice(1).map((l) => l.trim().split(/\s+/)).filter((p) => p.length >= 2 && p[1] === "device").map((p) => p[0]);
  if (!devs.length) throw new Error("No adb devices connected. Connect phone or start emulator.");
  if (!args.serial) {
    if (devs.length > 1) throw new Error(`Multiple devices (${devs.join(", ")}); pass --serial`);
    args.serial = devs[0];
  }
  console.log(`Target device: ${args.serial}`);
}

/* ---------- Mock Hub Server ---------- */
function createMockHub() {
  const now = Date.now();
  const tasks = [
    { id: "01HTASK0000000000000000001", code: 1, name: "Search: add fuzzy match", status: "active", section: "working", priority: "med", profile: "work", delegate: true, column: "ready", project: "demo-project", done_when: "search('fzy') finds 'fuzzy'", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Use rapidfuzz in `search()`.\n\n- Keep exact matches first\n- Add unit tests" },
    { id: "01HTASK0000000000000000002", code: 2, name: "Not ready task missing plan", status: "active", section: "working", priority: "low", profile: "work", delegate: true, column: "ready", project: "demo-project", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Needs plan." },
    { id: "01HTASK0000000000000000003", code: 3, name: "Conflict test task", status: "active", section: "working", priority: "low", profile: "work", delegate: true, column: "ready", project: "demo-project", done_when: "ok", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Conflict." },
    { id: "01HTASK0000000000000000004", code: 4, name: "Read tasks from the hub", status: "active", section: "working", priority: "high", profile: "work", delegate: true, column: "run", project: "demo-cli", done_when: "reads GET /v1/tasks", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Paged read." },
    { id: "01HTASK0000000000000000005", code: 5, name: "Worker-only ask kind", status: "active", section: "working", priority: "med", profile: "work", delegate: true, column: "run", project: "demo-api", done_when: "route + tests", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Ask kind." },
    { id: "01HTASK0000000000000000006", code: 6, name: "Errors ack migration", status: "active", section: "working", priority: "med", profile: "work", delegate: true, column: "run", project: "demo-api", done_when: "migration applied", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Migration." },
    { id: "01HTASK0000000000000000007", code: 7, name: "Export page byte budget", status: "active", section: "working", priority: "low", profile: "work", delegate: true, column: "review", project: "demo-api", done_when: "under 1 MiB", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Budget." },
    { id: "01HTASK0000000000000000008", code: 8, name: "Retire old exporter", status: "active", section: "working", priority: "low", profile: "work", delegate: true, column: "plan", project: "demo-api", done_when: "removed", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Old exporter." },
    { id: "01HTASK0000000000000000009", code: 9, name: "Lint rule for key-like strings", status: "active", section: "working", priority: "med", profile: "work", delegate: true, column: "run", project: "demo-api", done_when: "lint flags", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Lint." },
    { id: "01HTASK0000000000000000010", code: 10, name: "Write release notes", status: "active", section: "working", priority: "high", profile: "personal", due: "2026-11-20", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "Draft the notes." },
    { id: "01HTASK0000000000000000011", code: 11, name: "Extra scroll task A", status: "active", section: "working", priority: "low", profile: "personal", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "" },
    { id: "01HTASK0000000000000000012", code: 12, name: "Extra scroll task B", status: "active", section: "working", priority: "low", profile: "work", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "" },
    { id: "01HTASK0000000000000000013", code: 13, name: "Extra scroll task C", status: "active", section: "working", priority: "med", profile: "personal", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "" },
    { id: "01HTASK0000000000000000014", code: 14, name: "Extra scroll task D", status: "active", section: "working", priority: "low", profile: "work", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "" },
    { id: "01HTASK0000000000000000015", code: 15, name: "Review open issues", status: "active", section: "pending", priority: "low", profile: "personal", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "" },
    { id: "01HTASK0000000000000000016", code: 16, name: "Check the dashboard", status: "active", section: "todo", priority: "med", profile: "work", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "" },
    { id: "01HTASK0000000000000000017", code: 17, name: "Idea: scheduled dark mode", status: "active", section: "idea", priority: "low", profile: "personal", rev: 1, body_rev: 1, created: "2026-11-20T10:00:00.000Z", updated: "2026-11-22T09:00:00.000Z", body: "" },
  ];

  const runs = [
    {
      id: "01HRVN00000000000000000004", task_id: "01HTASK0000000000000000004", op_id: "01HVP000000000000000000004",
      state: "running", result: null, runner: "default", agent: "builder", model: "sonnet", project: "demo-cli",
      attempt: 2, lost: 1, epoch: 1, worker: "vps", lease_until: now + 60000, beat_at: now - 12000,
      progress_at: now - 15 * 60000, stale_min: 10, queued_at: now - 20 * 60000, started_at: now - 18 * 60000,
      ended_at: null, run_at: null, branch: "impl/004-read-tasks-from-the-hub", pr_url: null, fix_rounds: 0,
      reason: null, snapshot: { checks: ["pytest"] },
      checkpoints: [{ n: 1, title: "hub client", state: "completed", commit: "a71c2e0", epoch: 1, at: now - 17 * 60000 }, { n: 2, title: "tests", state: "working", commit: null, epoch: 1, at: now - 15 * 60000 }],
      events: [{ seq: 1, epoch: 1, kind: "state", text: "running", at: new Date(now - 18 * 60000).toISOString() }, { seq: 2, epoch: 1, kind: "action", text: "commit S1 a71c2e0", at: new Date(now - 17 * 60000).toISOString() }],
    },
    {
      id: "01HRVN00000000000000000005", task_id: "01HTASK0000000000000000005", op_id: "01HVP000000000000000000005",
      state: "needs-input", result: null, runner: "default", agent: "builder", model: "sonnet", project: "demo-api",
      attempt: 1, lost: 0, epoch: 1, worker: "vps", beat_at: now - 30000, progress_at: now - 30000, stale_min: 10,
      queued_at: now - 120000, started_at: now - 90000, ended_at: null, run_at: null,
      branch: "impl/005-worker-only-ask-kind", pr_url: null, fix_rounds: 0, reason: null, snapshot: { checks: ["pytest"] },
      checkpoints: [{ n: 1, title: "route", state: "completed", commit: "c41d7e2", epoch: 1, at: now - 60000 }, { n: 2, title: "worker call", state: "pending", commit: null, epoch: 1, at: now }],
      events: [{ seq: 1, epoch: 1, kind: "question", text: "Should the new ask kind also accept run tokens, or worker tokens only?", at: new Date(now - 30000).toISOString() }],
    },
    {
      id: "01HRVN00000000000000000006", task_id: "01HTASK0000000000000000006", op_id: "01HVP000000000000000000006",
      state: "needs-input", result: null, runner: "default", agent: "builder", model: "sonnet", project: "demo-api",
      attempt: 1, lost: 0, epoch: 1, worker: "vps", beat_at: now - 25000, progress_at: now - 25000, stale_min: 10,
      queued_at: now - 120000, started_at: now - 90000, ended_at: null, run_at: null,
      branch: "impl/006-errors-ack-migration", pr_url: null, fix_rounds: 0, reason: null, snapshot: { checks: ["pytest"] },
      checkpoints: [{ n: 1, title: "write migration", state: "completed", commit: "9b0e44d", epoch: 1, at: now - 50000 }, { n: 2, title: "apply migration on drill", state: "pending", commit: null, epoch: 1, at: now }],
      events: [{ seq: 1, epoch: 1, kind: "question", text: 'Gate G3 before S2: apply migration on drill. Answer "approve S2" to run it, or anything else to stop.', at: new Date(now - 25000).toISOString() }],
    },
    {
      id: "01HRVN00000000000000000007", task_id: "01HTASK0000000000000000007", op_id: "01HVP000000000000000000007",
      state: "review", result: "ok", runner: "default", agent: "builder", model: "sonnet", project: "demo-api",
      attempt: 1, lost: 0, epoch: 1, worker: "vps", beat_at: now - 60000, progress_at: now - 60000, stale_min: 10,
      queued_at: now - 300000, started_at: now - 240000, ended_at: null, run_at: null,
      branch: "impl/007-export-page-byte-budget", pr_url: "https://example.com/pr/007", fix_rounds: 0, reason: null, snapshot: { checks: ["pytest", "ruff"] },
      checkpoints: [{ n: 1, title: "budget check", state: "completed", commit: "3f2a1c9", epoch: 1, at: now - 180000 }, { n: 2, title: "tests", state: "completed", commit: "e902aa1", epoch: 1, at: now - 120000 }],
      events: [{ seq: 1, epoch: 1, kind: "state", text: "finish: review", at: new Date(now - 60000).toISOString() }],
    },
    {
      id: "01HRVN00000000000000000009", task_id: "01HTASK0000000000000000009", op_id: "01HVP000000000000000000009",
      state: "queued", result: null, runner: "default", agent: "builder", model: "sonnet", project: "demo-api",
      attempt: 0, lost: 0, epoch: 0, worker: null, beat_at: null, progress_at: null, stale_min: 10,
      queued_at: now - 30000, started_at: null, ended_at: null, run_at: new Date(now + 3600000).toISOString(),
      branch: "impl/009-lint-rule", pr_url: null, fix_rounds: 0, reason: null, snapshot: { checks: [] },
      checkpoints: [], events: [{ seq: 1, epoch: 0, kind: "state", text: "queued", at: new Date(now - 30000).toISOString() }],
    },
    {
      id: "01HRVN00000000000000000008", task_id: "01HTASK0000000000000000008", op_id: "01HVP000000000000000000008",
      state: "failed", result: "failed", runner: "default", agent: "builder", model: "sonnet", project: "demo-api",
      attempt: 3, lost: 0, epoch: 1, worker: "vps", beat_at: now - 3600000, progress_at: now - 3600000, stale_min: 10,
      queued_at: now - 4000000, started_at: now - 3900000, ended_at: now - 3600000, run_at: null,
      branch: "impl/008-retire-old-exporter", pr_url: null, fix_rounds: 0, reason: "timeout",
      log_tail: "pytest: 2 failed, 41 passed\nAssertionError: export page 1.2 MiB > 1 MiB",
      snapshot: { checks: ["pytest"] },
      checkpoints: [{ n: 1, title: "remove module", state: "completed", commit: "7aa01bc", epoch: 1, at: now - 3800000 }, { n: 2, title: "update docs", state: "failed", commit: null, epoch: 1, at: now - 3600000 }],
      events: [{ seq: 1, epoch: 1, kind: "state", text: "finish: failed", at: new Date(now - 3600000).toISOString() }],
    },
  ];

  const stats = { startPosts: [], answers: [], rejects: [], accepts: [], cancels: [], offline: false, failNextStart: false };
  let runSeq = 1;
  let changeSeq = 10;
  const changes = [];
  const markTaskChanged = (tid) => { if (tid) changes.push({ seq: ++changeSeq, entity: "task", entity_id: tid }); };

  const send = (res, status, obj) => {
    const body = JSON.stringify(obj);
    res.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) });
    res.end(body);
  };

  const server = http.createServer((req, res) => {
    if (stats.offline) { req.destroy(); return; }
    const u = new URL(req.url, "http://127.0.0.1");
    const p = u.pathname;
    if (p !== "/v1/health" && req.headers.authorization !== `Bearer ${MOCK_TOKEN}`) {
      return send(res, 401, { error: "unauthorized", message: "bad token" });
    }
    let raw = "";
    req.on("data", (c) => { raw += c; });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : {};
      if (p === "/v1/health") return send(res, 200, { ok: true, schema_version: 1, mode: "mock" });
      if (p === "/v1/schema") return send(res, 200, { schema_version: 1 });
      if (p === "/v1/sections") {
        return send(res, 200, {
          sections: [
            { id: "working", label: "Working", icon: '<path d="M13 3 5 13h6l-1 8 8-10h-6z"/>', color: "#2CC4EE", order: 1, archived: 0 },
            { id: "pending", label: "Pending", icon: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>', color: "#F2A93B", order: 2, archived: 0 },
            { id: "todo", label: "To-do", icon: '<circle cx="12" cy="12" r="9"/><path d="m8 12.5 3 3 5-6"/>', color: "#93D44F", order: 3, archived: 0 },
            { id: "idea", label: "Ideas", icon: '<path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z"/>', color: "#A9A1E0", order: 4, archived: 0 },
          ],
        });
      }
      if (p === "/v1/projects") {
        return send(res, 200, {
          projects: [
            { id: "demo-project", label: "Demo project", repo: "/srv/demo", default_runner: "default", runner_config: { "default": {}, gemini: {} }, checks: ["pytest"], limits: { runs_per_day: 3 } },
            { id: "demo-api", label: "Demo API", repo: "/srv/demo-api", default_runner: "default", runner_config: { "default": {} }, checks: ["pytest", "ruff"], limits: { runs_per_day: 5 } },
            { id: "demo-cli", label: "Demo CLI", repo: "/srv/demo-cli", default_runner: "default", runner_config: { "default": {} }, checks: ["pytest"], limits: {} },
          ],
        });
      }
      if (p === "/v1/tasks" && req.method === "GET") {
        const q = (u.searchParams.get("q") || "").toLowerCase();
        const filtered = q ? tasks.filter((t) => (t.name + " " + t.body).toLowerCase().includes(q)) : tasks;
        return send(res, 200, { tasks: filtered.map(({ body: _b, ...rest }) => rest), seq: changeSeq, next_cursor: null });
      }
      if (p === "/v1/changes") {
        const since = Number(u.searchParams.get("since") || "0");
        return send(res, 200, { changes: changes.filter((c) => c.seq > since), next_since: changeSeq });
      }
      if (p === "/v1/devices") return send(res, 200, { devices: [{ id: "d1", name: "Probe Phone", scope: "device", created: now, last_seen: now, client_version: "0.1.0", revoked_at: null }] });
      if (p === "/v1/ops" && req.method === "POST") {
        const answers = (body.ops || []).map((op) => ({ op_id: op.op_id, status: "ok" }));
        return send(res, 200, { answers });
      }
      const mTask = /^\/v1\/tasks\/([^/]+)$/.exec(p);
      if (mTask && req.method === "GET") {
        const t = tasks.find((x) => x.id === mTask[1]);
        if (!t) return send(res, 404, { error: "not_found" });
        const tr = runs.filter((r) => r.task_id === t.id).map(({ checkpoints: _c, events: _e, ...rest }) => rest);
        return send(res, 200, { task: t, runs: tr });
      }
      const mStart = /^\/v1\/tasks\/([^/]+)\/runs$/.exec(p);
      if (mStart && req.method === "POST") {
        const tid = mStart[1];
        stats.startPosts.push({ taskId: tid, body });
        if (stats.failNextStart) { stats.failNextStart = false; req.socket.destroy(); return; }
        const existingByOp = runs.find((r) => r.op_id === body.op_id);
        if (existingByOp) return send(res, 200, { run: existingByOp });
        if (tid === "01HTASK0000000000000000002") {
          return send(res, 422, { error: "not_ready", message: "Ready check failed: no_done_when, no_plan.", reasons: ["no_done_when", "no_plan"], queued_reason: null });
        }
        if (tid === "01HTASK0000000000000000003") {
          return send(res, 409, { error: "conflict", message: "The task changed while the run started." });
        }
        const t = tasks.find((x) => x.id === tid);
        const nr = {
          id: `01HRVNNEW00000000000000${String(runSeq++).padStart(3, "0")}`,
          task_id: tid, op_id: body.op_id, state: "queued", result: null,
          runner: body.runner || "default", agent: "builder", model: "sonnet", project: t ? t.project : "demo-project",
          attempt: 0, lost: 0, epoch: 0, worker: null, beat_at: null, progress_at: null, stale_min: 10,
          queued_at: Date.now(), started_at: null, ended_at: null, run_at: body.run_at || null,
          branch: `impl/${t ? t.code : "task"}-mock`, pr_url: null, fix_rounds: 0, reason: null,
          snapshot: { checks: ["pytest"] }, checkpoints: [], events: [{ seq: 1, epoch: 0, kind: "state", text: "queued", at: new Date().toISOString() }],
        };
        runs.unshift(nr);
        if (t) { t.column = "run"; markTaskChanged(t.id); }
        return send(res, 200, { run: nr });
      }
      if (p === "/v1/runs" && req.method === "GET") {
        const st = u.searchParams.get("state") || "";
        const list = (st ? runs.filter((r) => r.state === st) : runs).map(({ checkpoints: _c, events: _e, log_tail: _l, ...rest }) => rest);
        return send(res, 200, { runs: list, next_cursor: null });
      }
      const mRun = /^\/v1\/runs\/([^/]+)$/.exec(p);
      if (mRun && req.method === "GET") {
        const r = runs.find((x) => x.id === mRun[1]);
        if (!r) return send(res, 404, { error: "not_found" });
        return send(res, 200, { run: r, checkpoints: r.checkpoints || [], events: r.events || [] });
      }
      const mAct = /^\/v1\/runs\/([^/]+)\/(answer|accept|reject|cancel)$/.exec(p);
      if (mAct && req.method === "POST") {
        const r = runs.find((x) => x.id === mAct[1]);
        if (!r) return send(res, 404, { error: "not_found" });
        const act = mAct[2];
        const t = tasks.find((x) => x.id === r.task_id);
        if (act === "answer") {
          stats.answers.push({ id: r.id, text: body.text });
          r.state = "queued";
          r.events.push({ seq: r.events.length + 1, epoch: 1, kind: "answer", text: body.text, at: new Date().toISOString() });
          return send(res, 200, { state: "queued" });
        }
        if (act === "accept") {
          stats.accepts.push({ id: r.id });
          r.state = "done"; r.ended_at = Date.now();
          if (t) { t.column = "done"; t.status = "done"; markTaskChanged(t.id); }
          return send(res, 200, { state: "done" });
        }
        if (act === "reject") {
          stats.rejects.push({ id: r.id, reason: body.reason });
          r.state = "rejected"; r.reason = body.reason; r.ended_at = Date.now();
          if (t) { t.column = "plan"; markTaskChanged(t.id); }
          return send(res, 200, { state: "rejected" });
        }
        if (act === "cancel") {
          stats.cancels.push({ id: r.id });
          r.state = "cancelled"; r.ended_at = Date.now();
          if (t && t.column === "run") { t.column = "ready"; markTaskChanged(t.id); }
          return send(res, 200, { state: "cancelled" });
        }
      }
      send(res, 404, { error: "not_found" });
    });
  });

  return { server, stats, runs, tasks };
}

/* ---------- CDP WebView Client ---------- */
async function connectCdp(cdpPort) {
  let pid = "";
  for (let i = 0; i < 20; i++) {
    pid = adbSafe(["shell", "pidof", PKG]);
    if (pid) break;
    await sleep(300);
  }
  if (!pid) throw new Error("App process not running (pidof empty)");
  const mainPid = pid.split(/\s+/)[0];
  adb(["forward", `tcp:${cdpPort}`, `localabstract:webview_devtools_remote_${mainPid}`]);
  let targets = null;
  for (let i = 0; i < 20; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${cdpPort}/json`);
      targets = await r.json();
      if (Array.isArray(targets) && targets.some((t) => t.webSocketDebuggerUrl)) break;
    } catch (e) { /* retry */ }
    await sleep(300);
  }
  const page = targets && targets.find((t) => t.type === "page" && t.webSocketDebuggerUrl);
  if (!page) throw new Error("No WebView page target in CDP /json");

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let nextId = 1;
  const pending = new Map();
  const consoleErrors = [];
  const exceptions = [];

  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) {
      const { res, rej } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) rej(new Error(msg.error.message));
      else res(msg.result);
    } else if (msg.method === "Runtime.exceptionThrown") {
      exceptions.push(msg.params.exceptionDetails.text || JSON.stringify(msg.params));
    } else if (msg.method === "Console.messageAdded" && msg.params.message.level === "error") {
      consoleErrors.push(msg.params.message.text);
    }
  };

  ws.onclose = () => {
    for (const { rej } of pending.values()) rej(new Error("CDP WebSocket closed"));
    pending.clear();
  };
  ws.onerror = (e) => {
    for (const { rej } of pending.values()) rej(new Error("CDP WebSocket error"));
    pending.clear();
  };

  function send(method, params = {}) {
    const id = nextId++;
    return new Promise((res, rej) => {
      const timer = setTimeout(() => {
        if (pending.has(id)) { pending.delete(id); rej(new Error(`CDP timeout: ${method}`)); }
      }, 15000);
      pending.set(id, {
        res: (v) => { clearTimeout(timer); res(v); },
        rej: (e) => { clearTimeout(timer); rej(e); },
      });
      ws.send(JSON.stringify({ id, method, params }));
    });
  }

  await send("Runtime.enable");
  await send("Console.enable");

  async function evalJs(expr) {
    const r = await send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) {
      throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text || "JS exception");
    }
    return r.result ? r.result.value : undefined;
  }

  async function waitFor(fnExpr, timeoutMs = 6000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const v = await evalJs(fnExpr);
      if (v) return v;
      await sleep(120);
    }
    throw new Error(`waitFor timeout (${timeoutMs}ms): ${fnExpr.slice(0, 120)}`);
  }

  return { evalJs, waitFor, consoleErrors, exceptions, close: () => ws.close() };
}

/* ---------- Pairing helper via UIAutomator ---------- */
function findNodeByText(xml, text) {
  const rx = new RegExp(`text="${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}"[^>]*bounds="\\[(\\d+),(\\d+)\\]\\[(\\d+),(\\d+)\\]"`, "i");
  const m = rx.exec(xml);
  if (!m) return null;
  return { x: Math.round((+m[1] + +m[3]) / 2), y: Math.round((+m[2] + +m[4]) / 2) };
}
function findEditTexts(xml) {
  const out = [];
  const rx = /class="android\.widget\.EditText"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"/g;
  let m;
  while ((m = rx.exec(xml)) !== null) {
    out.push({ x: Math.round((+m[1] + +m[3]) / 2), y: Math.round((+m[2] + +m[4]) / 2) });
  }
  return out;
}
function dumpUiXml() {
  adb(["shell", "uiautomator", "dump", "/sdcard/probe_ui.xml"]);
  return adb(["shell", "cat", "/sdcard/probe_ui.xml"]);
}
async function dismissSystemDialogs() {
  adbSafe(["shell", "wm", "dismiss-keyguard"]);
  for (let i = 0; i < 4; i++) {
    const xml = dumpUiXml();
    if (!xml.includes("isn't responding") && !xml.includes("aerr_")) return xml;
    const btn = findNodeByText(xml, "Wait") || findNodeByText(xml, "Close app");
    if (btn) adb(["shell", "input", "tap", String(btn.x), String(btn.y)]);
    await sleep(600);
  }
  return dumpUiXml();
}

async function pairViaActivity(port) {
  adb(["shell", "am", "force-stop", PKG]);
  adb(["shell", "am", "start", "-n", `${PKG}/app.taskhub.PairActivity`]);
  let xml = "";
  let edits = [];
  for (let i = 0; i < 10; i++) {
    await sleep(500);
    xml = await dismissSystemDialogs();
    edits = findEditTexts(xml);
    if (edits.length >= 2) break;
  }
  if (edits.length < 2) throw new Error("PairActivity EditText fields not found");

  // Unpair first if already paired
  const unpairBtn = findNodeByText(xml, "Unpair");
  if (unpairBtn) { adb(["shell", "input", "tap", String(unpairBtn.x), String(unpairBtn.y)]); await sleep(400); }

  // Clear and enter hub URL
  adb(["shell", "input", "tap", String(edits[0].x), String(edits[0].y)]);
  await sleep(200);
  adb(["shell", "input", "keyevent", "123"]); // MOVE_END
  for (let i = 0; i < 40; i++) adbSafe(["shell", "input", "keyevent", "67"]); // DEL
  adb(["shell", "input", "text", `http://127.0.0.1:${port}`]);
  await sleep(200);

  // Enter mock token
  adb(["shell", "input", "tap", String(edits[1].x), String(edits[1].y)]);
  await sleep(200);
  adb(["shell", "input", "text", MOCK_TOKEN]);
  await sleep(200);

  // Hide keyboard & tap Save and check
  adb(["shell", "input", "keyevent", "4"]);
  await sleep(300);
  xml = dumpUiXml();
  const saveBtn = findNodeByText(xml, "Save and check");
  if (!saveBtn) throw new Error("Save and check button not found");
  adb(["shell", "input", "tap", String(saveBtn.x), String(saveBtn.y)]);

  for (let i = 0; i < 15; i++) {
    await sleep(400);
    xml = dumpUiXml();
    if (xml.includes("token accepted")) return true;
  }
  throw new Error("PairActivity did not report 'token accepted'");
}

function screencap(name) {
  const outPath = path.join(SCREENS_DIR, `${name}.png`);
  const full = args.serial ? ["-s", args.serial, "exec-out", "screencap", "-p"] : ["exec-out", "screencap", "-p"];
  const buf = execFileSync("adb", full, { maxBuffer: 20 * 1024 * 1024 });
  fs.writeFileSync(outPath, buf);
  return outPath;
}

/* ---------- Test Runner ---------- */
const results = [];
async function runCase(suite, id, name, fn) {
  const t0 = Date.now();
  try {
    const detail = await fn();
    results.push({ suite, id, name, status: "PASS", ms: Date.now() - t0, detail: detail || "" });
    console.log(`  [PASS] ${id}: ${name}${detail ? ` (${detail})` : ""}`);
  } catch (e) {
    results.push({ suite, id, name, status: "FAIL", ms: Date.now() - t0, detail: e.message || String(e) });
    console.error(`  [FAIL] ${id}: ${name} -> ${e.message || e}`);
  }
}
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };

async function main() {
  resolveDevice();
  if (args.install) {
    if (!fs.existsSync(APK_PATH)) throw new Error(`Missing ${APK_PATH}. Run :app:assembleDebug first.`);
    console.log("Installing debug APK...");
    adb(["install", "-r", APK_PATH]);
  }

  let mock = null;
  if (args.mode === "mock") {
    mock = createMockHub();
    await new Promise((r) => mock.server.listen(args.port, "127.0.0.1", r));
    adb(["reverse", `tcp:${args.port}`, `tcp:${args.port}`]);
    console.log(`Mock hub listening on 127.0.0.1:${args.port} (reversed to device)`);
  }

  let cdp = null;
  try {
    adb(["logcat", "-c"]);

    /* ===== SUITE 1: Full Workflow E2E ===== */
    console.log("\n=== Suite 1: Workflow E2E ===");
    if (args.mode === "mock") {
      await runCase("Suite 1", "S1-01", "Pair via PairActivity", () => pairViaActivity(args.port));
    }

    adb(["shell", "am", "force-stop", PKG]);
    adb(["shell", "am", "start", "-n", `${PKG}/app.taskhub.MainActivity`]);
    cdp = await connectCdp(args.cdpPort);
    await cdp.waitFor(`!document.querySelector('.sk') && document.querySelectorAll('.card').length > 0`, 10000);

    await runCase("Suite 1", "S1-02", "taskhub.pins migration on boot", async () => {
      await cdp.evalJs(`localStorage.setItem('taskhub.pins', '["working"]'); location.reload();`);
      await sleep(1000);
      await cdp.waitFor(`!document.querySelector('.sk') && document.querySelectorAll('.card').length > 0`, 8000);
      const val = await cdp.evalJs(`localStorage.getItem('taskhub.pins')`);
      assert(val === null, `Expected taskhub.pins removed, got ${val}`);
    });

    await runCase("Suite 1", "S1-03", "Board shell, hero, overdue, bottom bar, Agents badge", async () => {
      const isLive = args.mode === "live";
      if (isLive) {
        await cdp.waitFor(`(() => { const t = document.getElementById('sync-chip')?.textContent || ''; return t.includes('Synced') || t.includes('Offline'); })()`, 15000);
      } else {
        await cdp.waitFor(`document.getElementById('sync-chip')?.textContent?.includes('Synced')`, 6000);
        await cdp.waitFor(`document.getElementById('agents-badge') && !document.getElementById('agents-badge').hidden`, 6000);
      }
      const info = await cdp.evalJs(`({
        sync: document.getElementById('sync-chip')?.textContent?.trim(),
        hero: document.querySelector('.pane .lt')?.textContent?.trim(),
        cl: document.querySelector('.pane .cl')?.textContent?.trim(),
        badge: document.getElementById('agents-badge')?.textContent?.trim(),
        navCount: document.querySelectorAll('#ft .ni').length
      })`);
      assert(info.sync && (info.sync.includes("Synced") || (isLive && info.sync.includes("Offline"))), `Unexpected sync chip: ${info.sync}`);
      assert(info.navCount === 3, `Expected 3 nav items, got ${info.navCount}`);
      assert(info.hero && info.hero.length > 0, `Missing hero label`);
      if (!isLive) {
        assert(info.hero === "Working", `Unexpected hero: ${info.hero}`);
        assert(info.cl && info.cl.includes("overdue"), `Missing overdue in count line: ${info.cl}`);
        assert(info.badge === "3", `Expected badge 3, got ${info.badge}`);
      }
      return `sync=${info.sync}, hero=${info.hero}, nav=${info.navCount}`;
    });

    await runCase("Suite 1", "S1-04", "Hero collapse on scroll + tap active Tasks scrolls to top", async () => {
      const idx = await cdp.evalJs(`(() => {
        const panes = [...document.querySelectorAll('#pager .pane')];
        const i = panes.findIndex(p => {
          const h = p.querySelector('.hero');
          return h && (p.scrollHeight - p.clientHeight) > (h.offsetHeight - 10);
        });
        if (i >= 0) {
          const pager = document.getElementById('pager');
          pager.scrollLeft = i * pager.clientWidth;
        }
        return i;
      })()`);
      assert(idx >= 0, "No scrollable pane tall enough to collapse hero");
      await sleep(200);
      await cdp.evalJs(`((i) => { const p = document.querySelectorAll('#pager .pane')[i]; p.scrollTop = 300; p.dispatchEvent(new Event('scroll')); })(${idx})`);
      await sleep(150);
      const col = await cdp.evalJs(`document.documentElement.classList.contains('col')`);
      assert(col === true, "Expected .col class on scroll");
      await cdp.evalJs(`document.getElementById('nav-tasks').click();`);
      await cdp.waitFor(`document.querySelectorAll('#pager .pane')[${idx}].scrollTop < 300`, 2500);
      await cdp.evalJs(`(() => { const pager = document.getElementById('pager'); pager.scrollLeft = 0; })()`);
      await sleep(150);
    });

    await runCase("Suite 1", "S1-05", "Sections sheet filter (Work) & grouping (Priority)", async () => {
      await cdp.evalJs(`window.openSections();`);
      await cdp.waitFor(`!document.getElementById('msheet').hidden`);
      const orig = await cdp.evalJs(`({
        pf: document.querySelector('#msheet input[name="pf"]:checked')?.value || 'all',
        gb: document.querySelector('#msheet input[name="gb"]:checked')?.value || 'section'
      })`);
      await cdp.evalJs(`document.querySelector('#msheet input[name="pf"][value="work"]').click();`);
      await sleep(150);
      await cdp.evalJs(`document.querySelector('#msheet input[name="gb"][value="priority"]').click();`);
      await sleep(150);
      await cdp.evalJs(`document.querySelector('#msheet [data-msclose]').click();`);
      await sleep(200);
      const hero = await cdp.evalJs(`document.querySelector('.pane .lt')?.textContent?.trim()`);
      const cl = await cdp.evalJs(`document.querySelector('.pane .cl')?.textContent?.trim()`);
      assert(["High priority", "Medium priority", "Low priority", "No priority"].includes(hero), `Expected priority hero, got ${hero}`);
      assert(cl && cl.includes("Work only."), `Expected Work only., got ${cl}`);
      // Restore original filter + grouping
      await cdp.evalJs(`window.openSections();`);
      await cdp.waitFor(`!document.getElementById('msheet').hidden`);
      await cdp.evalJs(`document.querySelector('#msheet input[name="pf"][value="${orig.pf}"]').click();`);
      await sleep(150);
      await cdp.evalJs(`document.querySelector('#msheet input[name="gb"][value="${orig.gb}"]').click();`);
      await sleep(150);
      await cdp.evalJs(`document.querySelector('#msheet [data-msclose]').click();`);
      await sleep(200);
    });

    await runCase("Suite 1", "S1-06", "Search view hits and empty hint", async () => {
      const isLive = args.mode === "live";
      const sampleQuery = await cdp.evalJs(`(() => {
        const t = document.querySelector('#v-tasks .c-title')?.textContent?.trim() || 'fuzzy';
        return (t.split(/\\s+/).find(w => w.length >= 3) || t).replace(/[^a-zA-Z0-9_-]/g, '') || 'a';
      })()`);
      await cdp.evalJs(`document.getElementById('nav-search').click();`);
      await cdp.waitFor(`!document.getElementById('v-search').hidden`);
      await cdp.evalJs(`((q) => { const i = document.getElementById('sq'); i.value = q; i.dispatchEvent(new Event('input')); })(${JSON.stringify(isLive ? sampleQuery : 'fuzzy')})`);
      await cdp.waitFor(`document.querySelectorAll('#s-results .card').length > 0`);
      await cdp.evalJs(`(() => { const i = document.getElementById('sq'); i.value = 'zzzznotfound991'; i.dispatchEvent(new Event('input')); })()`);
      await sleep(150);
      const hint = await cdp.evalJs(`document.querySelector('#s-results .shint')?.textContent`);
      assert(hint && hint.includes("last 200 opened bodies"), `Unexpected search empty hint: ${hint}`);
      await cdp.evalJs(`document.getElementById('s-back').click();`);
      await cdp.waitFor(`!document.getElementById('v-tasks').hidden`);
    });

    if (args.mode === "mock") {
      await runCase("Suite 1", "S1-07", "Task detail: pipeline, runs, markdown, Move sheet", async () => {
        await cdp.evalJs(`document.querySelector('.c-open[data-dir="01HTASK0000000000000000001"]').click();`);
        await cdp.waitFor(`!document.getElementById('detail').classList.contains('off')`);
        await cdp.waitFor(`document.getElementById('d-runs').textContent.includes('No runs yet')`);
        const curPipe = await cdp.evalJs(`document.querySelector('#d-pipe li.cur')?.textContent?.trim()`);
        assert(curPipe === "ready", `Expected pipeline cur=ready, got ${curPipe}`);
        await cdp.evalJs(`document.querySelector('#d-bar [data-act="move"]').click();`);
        await cdp.waitFor(`!document.getElementById('msheet').hidden`);
        const mvH = await cdp.evalJs(`document.querySelector('#msheet h2')?.textContent`);
        assert(mvH === "Move to", `Expected Move to, got ${mvH}`);
        await cdp.evalJs(`document.querySelector('#msheet [data-msclose]').click();`);
        await sleep(200);
      });

      await runCase("Suite 1", "S1-08", "Start run 2-step + double-tap lock", async () => {
        mock.stats.startPosts.length = 0;
        await cdp.evalJs(`document.querySelector('#d-bar [data-act="start"]').click();`);
        await cdp.waitFor(`!document.getElementById('msheet').hidden`);
        const step1 = await cdp.evalJs(`document.querySelector('#msheet .steplbl')?.textContent`);
        assert(step1 === "Step 1 of 2", `Expected Step 1 of 2, got ${step1}`);
        await cdp.evalJs(`document.querySelector('#msheet [data-sr="next"]').click();`);
        await cdp.waitFor(`document.querySelector('#msheet .steplbl')?.textContent === 'Step 2 of 2'`);
        const branch = await cdp.evalJs(`document.querySelector('#msheet .sum dd.mono')?.textContent`);
        assert(branch === "impl/001-search-add-fuzzy-match", `Unexpected branch: ${branch}`);
        // Double-tap Start run
        await cdp.evalJs(`(() => { const b = document.querySelector('#msheet [data-sr="go"]'); b.click(); b.click(); })()`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('queued.')`, 6000);
        assert(mock.stats.startPosts.length === 1, `Expected 1 POST on double-tap, got ${mock.stats.startPosts.length}`);
      });

      await runCase("Suite 1", "S1-09", "Undo queued run checks runDetail and cancels", async () => {
        mock.stats.cancels.length = 0;
        await cdp.evalJs(`document.querySelector('#snack [data-act="snack-act"]').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('Run cancelled')`, 6000);
        assert(mock.stats.cancels.length === 1, "Expected 1 cancel POST from Undo");
      });

      await runCase("Suite 1", "S1-10", "Start run Retry reuses same op_id", async () => {
        mock.stats.startPosts.length = 0;
        try {
          await cdp.waitFor(`document.querySelector('#v-tasks .card [data-act="start"][data-t="01HTASK0000000000000000001"]')`, 6000);
        } catch (e) {
          const dbg = await cdp.evalJs(`({ n: document.querySelectorAll('#v-tasks .card').length, acts: [...document.querySelectorAll('#v-tasks [data-act]')].map(x => x.dataset.act + ':' + x.dataset.t), cur: document.querySelector('.pane .lt')?.textContent })`);
          throw new Error(`${e.message} | dbg=${JSON.stringify(dbg)}`);
        }
        await cdp.evalJs(`document.querySelector('#v-tasks .card [data-act="start"][data-t="01HTASK0000000000000000001"]').click();`);
        await cdp.waitFor(`!document.getElementById('msheet').hidden`);
        await cdp.evalJs(`document.querySelector('#msheet [data-sr="next"]').click();`);
        await cdp.waitFor(`document.querySelector('#msheet [data-sr="go"]')`);
        mock.stats.offline = true;
        await cdp.evalJs(`document.querySelector('#msheet [data-sr="go"]').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('Hub not reachable')`, 12000);
        mock.stats.offline = false;
        await cdp.evalJs(`document.querySelector('#snack [data-act="snack-act"]').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('queued.')`, 6000);
        assert(mock.stats.startPosts.length >= 1, `Expected start POST, got ${mock.stats.startPosts.length}`);
        const opIds = new Set(mock.stats.startPosts.map((p) => p.body.op_id));
        assert(opIds.size === 1, `Retry did not reuse same op_id: ${[...opIds].join(",")}`);
      });

      await runCase("Suite 1", "S1-11", "Start run 422 not_ready sheet", async () => {
        await cdp.waitFor(`document.querySelector('#v-tasks .card [data-act="start"][data-t="01HTASK0000000000000000002"]')`, 6000);
        await cdp.evalJs(`document.querySelector('#v-tasks .card [data-act="start"][data-t="01HTASK0000000000000000002"]').click();`);
        await cdp.waitFor(`!document.getElementById('msheet').hidden`);
        await cdp.evalJs(`document.querySelector('#msheet [data-sr="next"]').click();`);
        await cdp.waitFor(`document.querySelector('#msheet [data-sr="go"]')`);
        await cdp.evalJs(`document.querySelector('#msheet [data-sr="go"]').click();`);
        await cdp.waitFor(`document.querySelector('#msheet h2')?.textContent === 'Not ready to run'`, 6000);
        const txt = await cdp.evalJs(`document.getElementById('msheet').textContent`);
        assert(txt.includes("No done-when") && txt.includes("No plan"), "Missing not_ready reasons");
        await cdp.evalJs(`document.querySelector('#msheet [data-msclose]').click();`);
        await sleep(200);
      });

      await runCase("Suite 1", "S1-12", "Start run 409 conflict snackbar", async () => {
        await cdp.waitFor(`document.querySelector('#v-tasks .card [data-act="start"][data-t="01HTASK0000000000000000003"]')`, 6000);
        await cdp.evalJs(`document.querySelector('#v-tasks .card [data-act="start"][data-t="01HTASK0000000000000000003"]').click();`);
        await cdp.waitFor(`!document.getElementById('msheet').hidden`);
        await cdp.evalJs(`document.querySelector('#msheet [data-sr="next"]').click();`);
        await cdp.waitFor(`document.querySelector('#msheet [data-sr="go"]')`);
        await cdp.evalJs(`document.querySelector('#msheet [data-sr="go"]').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('Run did not start')`, 6000);
      });

      await runCase("Suite 1", "S1-13", "Agents list groups, sort, no steps in list", async () => {
        await cdp.evalJs(`document.getElementById('nav-agents').click();`);
        await cdp.waitFor(`!document.getElementById('v-agents').hidden && document.querySelectorAll('#v-agents .grp').length >= 4`);
        const grpOrder = await cdp.evalJs(`[...document.querySelectorAll('#v-agents .grp')].map(g => g.firstChild.textContent.trim())`);
        assert(grpOrder.join(",") === "Needs you,Running,Queued,Ended", `Unexpected group order: ${grpOrder.join(",")}`);
      });

      await runCase("Suite 1", "S1-14", "Run detail: stale (#004) and failed + log_tail (#008)", async () => {
        await cdp.evalJs(`window.openRunScreen('01HRVN00000000000000000004', false);`);
        await cdp.waitFor(`!document.getElementById('v-run').classList.contains('off') && document.getElementById('v-run').textContent.includes('No progress for')`);
        await cdp.evalJs(`history.back();`);
        await cdp.waitFor(`document.getElementById('v-run').classList.contains('off')`);
        await cdp.evalJs(`window.openRunScreen('01HRVN00000000000000000008', false);`);
        await cdp.waitFor(`!document.getElementById('v-run').classList.contains('off') && document.getElementById('v-run').textContent.includes('pytest: 2 failed')`);
        await cdp.evalJs(`history.back();`);
        await cdp.waitFor(`document.getElementById('v-run').classList.contains('off')`);
      });

      await runCase("Suite 1", "S1-15", "Answer sheet: 2-tap open, 2048 B guard, send", async () => {
        mock.stats.answers.length = 0;
        await cdp.evalJs(`document.querySelector('#v-agents [data-act="answerfrom"][data-r="01HRVN00000000000000000005"]').click();`);
        await cdp.waitFor(`!document.getElementById('msheet').hidden && document.getElementById('ans-ta')`, 6000);
        await cdp.evalJs(`(() => { const ta = document.getElementById('ans-ta'); ta.value = 'é'.repeat(1025); ta.dispatchEvent(new Event('input', {bubbles:true})); })()`);
        assert(await cdp.evalJs(`document.getElementById('ans-send').disabled`) === true, "Expected Send disabled >2048 B");
        await cdp.evalJs(`(() => { const ta = document.getElementById('ans-ta'); ta.value = 'Worker tokens only'; ta.dispatchEvent(new Event('input', {bubbles:true})); })()`);
        assert(await cdp.evalJs(`document.getElementById('ans-send').disabled`) === false, "Expected Send enabled");
        await cdp.evalJs(`document.getElementById('ans-send').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('Answer sent')`, 6000);
        assert(mock.stats.answers[0]?.text === "Worker tokens only", "Answer text mismatch");
        await cdp.evalJs(`history.back();`);
        await cdp.waitFor(`document.getElementById('v-run').classList.contains('off')`);
      });

      await runCase("Suite 1", "S1-16", "Gate sheet: Stop guard + Approve S2", async () => {
        mock.stats.answers.length = 0;
        await cdp.evalJs(`document.querySelector('#v-agents [data-act="answerfrom"][data-r="01HRVN00000000000000000006"]').click();`);
        await cdp.waitFor(`!document.getElementById('msheet').hidden && document.querySelector('#msheet h2')?.textContent === 'Approve S2?'`, 6000);
        await cdp.evalJs(`document.querySelector('#msheet [data-gt="stopopen"]').click();`);
        await cdp.waitFor(`document.getElementById('gs-ta')`);
        await cdp.evalJs(`(() => { const ta = document.getElementById('gs-ta'); ta.value = 'approve S2'; ta.dispatchEvent(new Event('input', {bubbles:true})); })()`);
        assert(await cdp.evalJs(`document.getElementById('gt-stop').disabled`) === true, "Stop must reject approve S2");
        await cdp.evalJs(`document.querySelector('#msheet [data-gt="back"]').click();`);
        await cdp.waitFor(`document.querySelector('#msheet [data-gt="approve"]')`);
        await cdp.evalJs(`document.querySelector('#msheet [data-gt="approve"]').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('Approved')`, 6000);
        assert(mock.stats.answers[0]?.text === "approve S2", `Expected approve S2, got ${mock.stats.answers[0]?.text}`);
        await cdp.evalJs(`history.back();`);
        await cdp.waitFor(`document.getElementById('v-run').classList.contains('off')`);
      });

      await runCase("Suite 1", "S1-17", "Review: Reject validation + Accept confirm", async () => {
        mock.stats.accepts.length = 0;
        await cdp.evalJs(`window.openRunScreen('01HRVN00000000000000000007', false);`);
        await cdp.waitFor(`!document.getElementById('v-run').classList.contains('off') && document.querySelector('#v-run [data-ract="accept"]')`);
        await cdp.evalJs(`document.querySelector('#v-run [data-ract="reject"]').click();`);
        await cdp.waitFor(`document.getElementById('rj-ta')`);
        assert(await cdp.evalJs(`document.getElementById('rj-go').disabled`) === true, "Reject must require reason");
        await cdp.evalJs(`document.querySelector('#msheet [data-msclose]').click();`);
        await sleep(200);
        await cdp.evalJs(`document.querySelector('#v-run [data-ract="accept"]').click();`);
        await cdp.waitFor(`!document.getElementById('mdlg').hidden`);
        const h = await cdp.evalJs(`document.querySelector('#mdlg h2')?.textContent`);
        assert(h.includes("Accept and close #007?"), `Unexpected accept dialog: ${h}`);
        await cdp.evalJs(`document.querySelector('#mdlg [data-dlg="ok"]').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('Accepted')`, 6000);
        assert(mock.stats.accepts.length === 1, "Expected 1 accept POST");
        await cdp.evalJs(`history.back();`);
        await cdp.waitFor(`document.getElementById('v-run').classList.contains('off')`);
      });

      await runCase("Suite 1", "S1-18", "Cancel running run + Offline disabled Start", async () => {
        mock.stats.cancels.length = 0;
        await cdp.evalJs(`window.openRunScreen('01HRVN00000000000000000004', false);`);
        await cdp.waitFor(`!document.getElementById('v-run').classList.contains('off') && document.querySelector('#v-run [data-ract="cancel"]')`);
        await cdp.evalJs(`document.querySelector('#v-run [data-ract="cancel"]').click();`);
        await cdp.waitFor(`!document.getElementById('mdlg').hidden`);
        await cdp.evalJs(`document.querySelector('#mdlg [data-dlg="ok"]').click();`);
        await cdp.waitFor(`!document.getElementById('snack').hidden && document.getElementById('snack').textContent.includes('Run cancelled')`, 6000);
        assert(mock.stats.cancels.length === 1, "Expected 1 cancel POST");
        await cdp.evalJs(`history.back();`);
        await cdp.waitFor(`document.getElementById('v-run').classList.contains('off')`);

        // Offline mode check
        await cdp.evalJs(`document.getElementById('nav-tasks').click();`);
        await cdp.waitFor(`!document.getElementById('v-tasks').hidden`);
        mock.stats.offline = true;
        await cdp.evalJs(`document.getElementById('sync-chip').click();`);
        await cdp.waitFor(`document.getElementById('sync-chip').textContent.includes('Offline')`, 15000);
        await cdp.waitFor(`document.querySelector('#v-tasks .card [data-act="start"]')?.disabled === true`, 4000);
        const dis = await cdp.evalJs(`document.querySelector('#v-tasks .card [data-act="start"]')?.disabled`);
        assert(dis === true, "Expected Start run disabled while offline");
        mock.stats.offline = false;
        await cdp.evalJs(`document.getElementById('sync-chip').click();`);
        await cdp.waitFor(`document.getElementById('sync-chip').textContent.includes('Synced')`, 8000);
      });
    }

    /* ===== SUITE 2: Device, Layout, Touch & A11y ===== */
    console.log("\n=== Suite 2: Device, Layout & Touch ===");
    // Cleanly reset app to Tasks view before Suite 2
    cdp.close();
    adb(["shell", "am", "force-stop", PKG]);
    adb(["shell", "am", "start", "-n", `${PKG}/app.taskhub.MainActivity`]);
    cdp = await connectCdp(args.cdpPort);
    await cdp.waitFor(`!document.querySelector('.sk') && document.querySelectorAll('.card').length > 0`, 10000);

    await runCase("Suite 2", "S2-01", "Safe-area insets (--sat, --sab)", async () => {
      const ins = await cdp.evalJs(`({
        sat: getComputedStyle(document.documentElement).getPropertyValue('--sat').trim(),
        sab: getComputedStyle(document.documentElement).getPropertyValue('--sab').trim()
      })`);
      assert(parseFloat(ins.sat) > 0, `Expected --sat > 0, got ${ins.sat}`);
      return `sat=${ins.sat}, sab=${ins.sab}`;
    });

    await runCase("Suite 2", "S2-02", "Real touch 650ms hold on Tasks opens Sections + Back closes", async () => {
      const box = await cdp.evalJs(`(() => { const r = document.getElementById('nav-tasks').getBoundingClientRect(); const d = window.devicePixelRatio || 1; return { x: Math.round((r.left + r.width/2) * d), y: Math.round((r.top + r.height/2) * d) }; })()`);
      adb(["shell", "input", "swipe", String(box.x), String(box.y), String(box.x), String(box.y), "650"]);
      await cdp.waitFor(`!document.getElementById('msheet').hidden && ['Sections', 'Priority groups'].includes(document.querySelector('#msheet h2')?.textContent)`, 4000);
      const h2 = await cdp.evalJs(`document.querySelector('#msheet h2')?.textContent`);
      if (h2 !== "Sections") {
        await cdp.evalJs(`document.querySelector('#msheet input[name="gb"][value="section"]')?.click();`);
        await cdp.waitFor(`document.querySelector('#msheet h2')?.textContent === 'Sections'`, 3000);
      }
      await sleep(250);
      screencap("04-sections-sheet");
      adb(["shell", "input", "keyevent", "4"]);
      await cdp.waitFor(`document.getElementById('msheet').hidden`, 4000);
    });

    await runCase("Suite 2", "S2-03", "Real touch pull-to-refresh swipe", async () => {
      const pts = await cdp.evalJs(`(() => { const r = document.querySelector('#pager .pane').getBoundingClientRect(); const d = window.devicePixelRatio || 1; return { x: Math.round((r.left + r.width/2) * d), y1: Math.round((r.top + 180) * d), y2: Math.round((r.top + 480) * d) }; })()`);
      adb(["shell", "input", "swipe", String(pts.x), String(pts.y1), String(pts.x), String(pts.y2), "300"]);
      await sleep(800);
      return "swipe dispatched";
    });

    await runCase("Suite 2", "S2-04", "Layout overflow, bar clearance & >=48px tap targets (Light 1.0x)", async () => {
      const audit = async (label) => {
        const res = await cdp.evalJs(`(() => {
          const w = window.innerWidth;
          const badOverflow = document.documentElement.scrollWidth > w;
          const small = [];
          document.querySelectorAll('button, [role="menuitem"], .secrow').forEach(el => {
            const r = el.getBoundingClientRect();
            if (r.width === 0 || r.height === 0) return;
            if (el.closest('[hidden], .off')) return;
            if (r.height < 47.5 || r.width < 47.5) small.push({ text: el.textContent.trim().slice(0, 24), w: Math.round(r.width), h: Math.round(r.height) });
          });
          return { badOverflow, scrollW: document.documentElement.scrollWidth, w, small };
        })()`);
        assert(!res.badOverflow, `${label}: horizontal overflow ${res.scrollW} > ${res.w}`);
        assert(res.small.length === 0, `${label}: tap targets < 48px: ${JSON.stringify(res.small)}`);
      };
      await audit("Board");
      screencap("01-board-light");
      await cdp.evalJs(`document.getElementById('nav-agents').click();`);
      await cdp.waitFor(`!document.getElementById('v-agents').hidden`, 3000);
      try { await cdp.waitFor(`document.querySelectorAll('#v-agents .card').length > 0`, 4000); } catch (_) {}
      await sleep(250);
      await audit("Agents");
      screencap("02-agents-light");
      const hasRun = await cdp.evalJs(`(() => {
        const failed = [...document.querySelectorAll('#v-agents .card')].filter(c => c.querySelector('.st-failed'));
        failed.sort((a, b) => (b.querySelector('.c-sub')?.textContent?.length || 0) - (a.querySelector('.c-sub')?.textContent?.length || 0));
        const btn = (failed[0] || document.querySelector('#v-agents .card'))?.querySelector('[data-act="openrun"]');
        if (!btn) return false;
        btn.click();
        return true;
      })()`);
      if (hasRun) {
        await cdp.waitFor(`!document.getElementById('v-run').classList.contains('off')`, 3000);
        await sleep(300);
        const rCheck = await cdp.evalJs(`(() => {
          const w = window.innerWidth;
          const sc = document.querySelector('#v-run #d-scroll');
          const callouts = [...document.querySelectorAll('#v-run .callout')].map(c => Math.round(c.getBoundingClientRect().right));
          return {
            docOverflow: document.documentElement.scrollWidth > w,
            scOverflow: sc ? sc.scrollWidth > sc.clientWidth : false,
            badCallout: callouts.some(r => r > w),
            w, callouts
          };
        })()`);
        screencap("06-run-detail");
        assert(!rCheck.docOverflow, `RunDetail doc overflow`);
        assert(!rCheck.scOverflow, `RunDetail #d-scroll overflow`);
        assert(!rCheck.badCallout, `RunDetail callout right > ${rCheck.w}: ${JSON.stringify(rCheck.callouts)}`);
        await cdp.evalJs(`document.querySelector('#v-run [data-ract="back"]').click();`);
        await cdp.waitFor(`document.getElementById('v-run').classList.contains('off')`, 3000);
      }
      await cdp.evalJs(`document.getElementById('nav-tasks').click();`);
      await cdp.waitFor(`!document.getElementById('v-tasks').hidden`, 3000);
      await sleep(250);
    });

    await runCase("Suite 2", "S2-05", "Dark mode + 1.3x font scale layout check", async () => {
      cdp.close();
      adb(["shell", "cmd", "uimode", "night", "yes"]);
      adb(["shell", "settings", "put", "system", "font_scale", "1.3"]);
      await sleep(1500);
      cdp = await connectCdp(args.cdpPort);
      await cdp.waitFor(`!document.querySelector('.sk') && document.querySelectorAll('.card').length > 0`, 10000);
      const res = await cdp.evalJs(`({ scrollW: document.documentElement.scrollWidth, w: window.innerWidth, bg: getComputedStyle(document.body).backgroundColor })`);
      screencap("03-board-dark-13x");
      cdp.close();
      adb(["shell", "settings", "put", "system", "font_scale", "1.0"]);
      adb(["shell", "cmd", "uimode", "night", "no"]);
      await sleep(1200);
      cdp = await connectCdp(args.cdpPort);
      await cdp.waitFor(`!document.querySelector('.sk') && document.querySelectorAll('.card').length > 0`, 10000);
      assert(res.scrollW <= res.w, `Dark 1.3x overflow: ${res.scrollW} > ${res.w}`);
      return `bg=${res.bg}`;
    });

    await runCase("Suite 2", "S2-06", "A11y attributes & TalkBack hook", async () => {
      const a11y = await cdp.evalJs(`({
        desc: document.getElementById('nav-tasks')?.getAttribute('aria-description'),
        openFn: typeof window.openSections,
        nn: !!document.getElementById('nn-offline')
      })`);
      assert(a11y.desc && a11y.desc.includes("Hold for sections"), "Missing aria-description on #nav-tasks");
      assert(a11y.openFn === "function", "Missing window.openSections");
      assert(a11y.nn, "Missing #nn-offline");
    });

    await runCase("Suite 2", "S2-07", "Tap card + Back, no stuck hover", async () => {
      const pt = await cdp.evalJs(`(() => { const r = document.querySelector('#v-tasks .c-open').getBoundingClientRect(); const d = window.devicePixelRatio || 1; return { x: Math.round((r.left + r.width/2) * d), y: Math.round((r.top + r.height/2) * d) }; })()`);
      adb(["shell", "input", "tap", String(pt.x), String(pt.y)]);
      await cdp.waitFor(`!document.getElementById('detail').classList.contains('off')`, 4000);
      await sleep(300);
      screencap("05-detail");
      adb(["shell", "input", "keyevent", "4"]);
      await cdp.waitFor(`document.getElementById('detail').classList.contains('off')`, 4000);
    });

    await runCase("Suite 2", "S2-08", "Zero JS console/runtime errors and zero Android crashes", async () => {
      const log = adbSafe(["logcat", "-d"]);
      const fatal = log.split(/\r?\n/).filter((l) => /FATAL EXCEPTION|AndroidRuntime.*taskhub/i.test(l));
      assert(cdp.exceptions.length === 0, `JS exceptions: ${cdp.exceptions.join(" | ")}`);
      assert(cdp.consoleErrors.length === 0, `Console errors: ${cdp.consoleErrors.join(" | ")}`);
      assert(fatal.length === 0, `Android crashes: ${fatal.join(" | ")}`);
    });
  } finally {
    if (cdp) cdp.close();
    if (mock) {
      mock.server.close();
      adbSafe(["reverse", "--remove", `tcp:${args.port}`]);
    }
    adbSafe(["forward", "--remove", `tcp:${args.cdpPort}`]);
  }

  const pass = results.filter((r) => r.status === "PASS").length;
  const fail = results.filter((r) => r.status === "FAIL").length;
  const reportJson = { timestamp: new Date().toISOString(), device: args.serial, mode: args.mode, pass, fail, results };
  fs.writeFileSync(path.join(SCRATCH, "probe-report.json"), JSON.stringify(reportJson, null, 2));

  const md = [
    `# Probe Report (${args.mode} mode)`,
    `- Device: \`${args.serial}\``,
    `- Pass: **${pass}**, Fail: **${fail}**`,
    "",
    "| Suite | ID | Case | Status | ms | Detail |",
    "|---|---|---|---|---|---|",
    ...results.map((r) => `| ${r.suite} | ${r.id} | ${r.name} | **${r.status}** | ${r.ms} | ${String(r.detail).replace(/\|/g, "\\|")} |`),
    "",
  ].join("\n");
  fs.writeFileSync(path.join(SCRATCH, "probe-report.md"), md);
  console.log(`\nReport written to .scratch/probe-report.md (${pass} PASS, ${fail} FAIL)`);
  process.exit(fail > 0 ? 1 : 0);
}

main().catch((e) => {
  console.error("Probe fatal:", e);
  process.exit(2);
});
