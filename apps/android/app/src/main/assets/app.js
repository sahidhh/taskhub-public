"use strict";
// taskhub-mobile UI. Talks to the Kotlin shell through window.Android (TaskBridge):
//   listTasks() -> JSON array of cached hub tasks (fields + dir (= id) + code "#NNN" + body when cached) or {"error": "not_paired"}
//   syncNow() -> starts a sync on the hub; the page gets window.onSync(status) when it ends
//   fetchBody(id) -> window.onBody({id, body, fresh}); search(q) -> window.onHubSearch({q, ids, source})
//   status() -> {stale, clock, error, paired, ...}; openPair() -> opens the pairing screen
//   saveField(dir, key, jsonValue) -> {ok, task} | {ok:false, error}: queues a set op in the outbox (section, priority, due offline)
//   createTask(name, text, section, priority) -> {ok, task} | {ok:false, error}: queues a create op; the card shows at once with "pending code"
//   terms() -> the review words {conflict, syncFailed, yours, hub, keepHub, keepMine, retry, restore, discard, discardAll, ...}
//   reviewItems() -> sheet entries [{id, task, code, name, kind, chip, title, buttons:[{act,label,primary}], yours, hub, ...}]
//   resolve(opId, act) -> window.onResolve({id, action, ok, error}) then onSync; act = keep_hub|keep_mine|retry|restore|discard
//   sections() -> cached hub sections [{id, label, icon, color, order, archived}] ([] until the first sync: then KNOWN is used)
//   devices() -> window.onDevices({ok, devices:[{id, name, scope, created, last_seen, client_version, revoked_at}]} | {ok:false, error})
//   revokeSelf() -> window.onRevoked({ok, error}); on ok the token is cleared and the page opens pairing
//   resolveOld("send"|"discard") -> what to do with ops older than 60 days; status().outbox = {queued, parked, dropped, error, old}
// Task text is user data: everything is escaped before it reaches innerHTML.

const KNOWN = [
  { id: "working", pivot: "Working", chip: "Working", icon: '<path d="M13 3 5 13h6l-1 8 8-10h-6z"/>' },
  { id: "pending", pivot: "Pending", chip: "Pending", icon: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>' },
  { id: "todo", pivot: "To-do", chip: "To-do", icon: '<circle cx="12" cy="12" r="9"/><path d="m8 12.5 3 3 5-6"/>' },
  { id: "enhancement", pivot: "Enhance", chip: "Enhance", icon: '<path d="M12 3c.6 4.5 2.5 6.4 7 7-4.5.6-6.4 2.5-7 7-.6-4.5-2.5-6.4-7-7 4.5-.6 6.4-2.5 7-7z"/>' },
  { id: "idea", pivot: "Ideas", chip: "Ideas", icon: '<path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z"/>' },
  { id: "backlog", pivot: "Backlog", chip: "Backlog", icon: '<path d="M4 7h16M5 7v12h14V7M9 12h6"/><path d="M4 4h16v3H4z"/>' },
];
/* pure:start */
// Pure helpers (no DOM, no globals); unit-tested in test/pins.test.js.
// live = has at least 1 active task, counted over ALL tasks (not the profile filter or search).
function liveIds(tasks, key) {
  const s = new Set();
  tasks.forEach((t) => { if (t.status === "active" && t.section) s.add(key(t)); });
  return s;
}
// Rule L: a board only gets panes for live defs (defs order); none live -> the first def, so there is always one pane.
function liveCols(defs, ids) {
  const c = defs.filter((d) => ids.has(d.id));
  return c.length ? c : defs.slice(0, 1);
}
// Panes are tracked by id; if it vanished (its last task moved out) land on the neighbour.
function paneAfter(oldId, oldIdx, cols) {
  const i = cols.findIndex((c) => c.id === oldId);
  return i >= 0 ? i : Math.max(0, Math.min(oldIdx || 0, cols.length - 1));
}
// HTML escape. The only way hub text (labels, names, ids) reaches innerHTML.
function escHtml(s) { return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
// Hub icon markup is inner SVG for the 24x24 stroke wrapper. Only a closed list of self-closing shape tags with
// numeric/path attributes is kept and rebuilt with escaped values. Anything else (script, event handlers, <svg>, styles) gives "".
const ICON_ATTRS = { path: ["d"], circle: ["cx", "cy", "r"], ellipse: ["cx", "cy", "rx", "ry"], rect: ["x", "y", "width", "height", "rx", "ry"], line: ["x1", "y1", "x2", "y2"], polyline: ["points"], polygon: ["points"] };
const ICON_PATH_RE = /^[MmLlHhVvCcSsQqTtAaZz0-9eE\s,.+-]+$/;
const ICON_NUM_RE = /^[0-9eE\s,.+-]+$/;
function safeIcon(markup) {
  const src = String(markup == null ? "" : markup).trim();
  if (!src) return "";
  if (ICON_PATH_RE.test(src)) return `<path d="${escHtml(src)}"/>`; // a bare SVG path string
  const tag = /\s*<([a-z]+)((?:\s+[a-z0-9]+\s*=\s*"[^"<>&]*")*)\s*\/?>/y;
  let out = "", at = 0;
  while (at < src.length) {
    tag.lastIndex = at;
    const m = tag.exec(src);
    if (!m || !ICON_ATTRS[m[1]]) return "";
    let attrs = "";
    const seen = new Set();
    for (const a of m[2].matchAll(/([a-z0-9]+)\s*=\s*"([^"]*)"/g)) {
      const ok = ICON_ATTRS[m[1]].includes(a[1]) && !seen.has(a[1]) && (a[1] === "d" ? ICON_PATH_RE : ICON_NUM_RE).test(a[2]);
      if (!ok) return "";
      seen.add(a[1]);
      attrs += ` ${a[1]}="${escHtml(a[2])}"`;
    }
    out += `<${m[1]}${attrs}/>`;
    at = tag.lastIndex;
  }
  return out;
}
const GENERIC_ICON = '<circle cx="12" cy="12" r="9"/>';
function safeColor(c) { return typeof c === "string" && /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(c) ? c : null; }
// The 24x24 stroke wrapper. `--sc` carries the hub color (CSS: stroke: var(--sc, currentColor)); markup is already safe.
function iconSvg(def) {
  const c = safeColor(def.color);
  return `<svg viewBox="0 0 24 24"${c ? ` style="--sc:${c}"` : ""}>${def.icon}</svg>`;
}
const humanId = (id) => id.charAt(0).toUpperCase() + id.slice(1).replace(/[-_]+/g, " ");
const isTrue = (v) => v === true || v === 1 || v === "1";
// Section defs. Hub list wins (hub order); KNOWN only when the hub list is empty. An archived hub section is kept only while an
// active task uses it (it carries archived:true for the tag). Sections on tasks but missing from the list get a generic tab.
// Never returns an empty list (panes need a first def).
function buildSections(hub, tasks, known) {
  const used = new Set(tasks.filter((t) => t.status === "active" && t.section).map((t) => t.section));
  const rows = (Array.isArray(hub) ? hub : []).filter((r) => r && typeof r.id === "string" && r.id);
  let base;
  if (rows.length) {
    const sorted = rows.slice().sort((a, b) => ((+a.order || 0) - (+b.order || 0)) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
    const mk = (r) => { const l = typeof r.label === "string" && r.label ? r.label : humanId(r.id); return { id: r.id, pivot: l, chip: l, icon: safeIcon(r.icon) || GENERIC_ICON, color: safeColor(r.color), archived: isTrue(r.archived), hub: true }; };
    base = sorted.filter((r) => !isTrue(r.archived) || used.has(r.id)).map(mk);
    if (!base.length) base = sorted.slice(0, 1).map(mk);
  } else {
    base = known.map((k) => Object.assign({ color: null, archived: false, hub: false }, k));
  }
  const have = new Set(base.map((d) => d.id));
  const extra = [...used].filter((id) => !have.has(id) && !rows.some((r) => r.id === id)).sort();
  return base.concat(extra.map((id) => ({ id, pivot: humanId(id), chip: humanId(id), icon: GENERIC_ICON, color: null, archived: false, hub: false })));
}
const HUE = {
  working: { la: "#197088", ls: "#CDE1F0", lh: "#E5F1FD", da: "#2CC4EE", ds: "#2B4B5A", dh: "#182E3A" },
  pending: { la: "#885F21", ls: "#EDDCD3", lh: "#FDEEE7", da: "#F2A93B", ds: "#574532", dh: "#382A1E" },
  todo: { la: "#4E702A", ls: "#DEE3D6", lh: "#F1F3EA", da: "#93D44F", ds: "#424F37", dh: "#283121" },
  enhancement: { la: "#9B488A", ls: "#EAD2EA", lh: "#FAE6F8", da: "#E068C8", ds: "#533751", dh: "#352034" },
  ideas: { la: "#676289", ls: "#E1DBED", lh: "#F4EDFB", da: "#A9A1E0", ds: "#474357", dh: "#2C2938" },
  waiting: { la: "#3B6F64", ls: "#D5DEE3", lh: "#EBEFF4", da: "#5FB3A1", ds: "#364749", dh: "#202C2E" },
  agents: { la: "#6750A4", ls: "#D7CEE4", lh: "#ECE3F4", da: "#D0BCFF", ds: "#38324A", dh: "#211C2E" },
  high: { la: "#B0403A", ls: "#EBCED6", lh: "#FBE3E9", da: "#E96B64", ds: "#543236", dh: "#351C20" },
  med: { la: "#9B488A", ls: "#EAD2EA", lh: "#FAE6F8", da: "#E068C8", ds: "#533751", dh: "#352034" },
  low: { la: "#676091", ls: "#DDD7EA", lh: "#F1E9F9", da: "#938BCB", ds: "#413D52", dh: "#282534" },
  none: { la: "#66666A", ls: "#DFDAE3", lh: "#F2ECF4", da: "#9A9AA0", ds: "#434249", dh: "#29282E" },
};
function hueFor(id) {
  if (id === "idea") return "ideas";
  return HUE[id] ? id : "none";
}
function accVars(key, dark) {
  const h = HUE[key] || HUE.agents;
  return dark
    ? { "--acc": h.da, "--acc-ink": h.da, "--acc-soft": h.ds, "--hero": h.dh, "--h-soft": h.ds, "--on-acc": "#141218" }
    : { "--acc": h.la, "--acc-ink": h.la, "--acc-soft": h.ls, "--hero": h.lh, "--h-soft": h.ls, "--on-acc": "#fff" };
}
function countLine(n, over, filter) {
  const pf = filter === "work" ? " Work only." : filter === "personal" ? " Personal only." : "";
  return `${n} ${n === 1 ? "task" : "tasks"}${over ? `, <b>${over} overdue</b>` : ""}.${pf}`;
}
function cardReadHtml(t, run, dl, chipHtml, boardMode, secChip) {
  const pCls = t.priority === "high" ? "p-high" : "";
  const priMeta = boardMode === "priority"
    ? (secChip ? `<span class="vh">, section </span><span class="sec">${escHtml(secChip)}</span>` : "")
    : (t.priority ? `<span class="vh">, priority </span><span class="${pCls}">${escHtml(t.priority)}</span>` : "");
  const dueMeta = dl ? `<span class="vh">, </span><span class="${dl.c || ""}">${escHtml(dl.t)}</span>` : "";
  const colMeta = t.delegate && !run && t.column ? `<span class="vh">, column </span><span>${escHtml(t.column)}</span>` : "";
  const meta = priMeta + dueMeta + colMeta;
  return `<span class="c-top"><span class="c-code">${escHtml(t.code || "")}</span>${chipHtml ? `<span class="vh">, run </span>${chipHtml}` : ""}</span><span class="vh">, </span><span class="c-title">${escHtml(t.name || "")}</span>${meta ? `<span class="c-meta">${meta}</span>` : ""}`;
}
function navLabel(id, current, groupLabel, badge) {
  if (id === "tasks") return current === "tasks" ? `Tasks, ${groupLabel || ""}` : "Tasks";
  if (id === "agents") return badge ? `Agents, ${badge} need you` : "Agents";
  return "Search";
}
function hintState(stored, shownAt, now) {
  if (stored === "1") return false;
  if (!shownAt) return true;
  return now - shownAt < 6000;
}
function sectionRows(allTasks, filter, defs, boardMode) {
  const active = (Array.isArray(allTasks) ? allTasks : []).filter((t) => t.status === "active" && t.section);
  const keyFn = boardMode === "priority" ? (t) => t.priority || "none" : (t) => t.section;
  const live = liveIds(active, keyFn);
  const cols = liveCols(defs, live);
  const counts = {};
  active.forEach((t) => {
    if (filter !== "all" && t.profile !== filter) return;
    const k = keyFn(t);
    counts[k] = (counts[k] || 0) + 1;
  });
  return cols.map((d) => Object.assign({}, d, { count: counts[d.id] || 0 }));
}
const PIPE_STAGES = ["idea", "spec", "plan", "ready", "run", "review", "done"];
function pipeSteps(column) {
  const ci = PIPE_STAGES.indexOf(column);
  return PIPE_STAGES.map((id, i) => ({
    id,
    state: ci < 0 ? "" : i < ci ? "done" : i === ci ? "cur" : "",
  }));
}
function detailBarKind(task, activeRun, online) {
  if (!task || !task.delegate) return "none";
  if (activeRun) {
    if (activeRun.state === "needs-input") return "answer";
    if (activeRun.state === "review") return "review";
    return "open-run";
  }
  return online === false ? "start-disabled" : "start";
}
function slugOf(name) {
  const s = String(name || "")
    .normalize("NFKD")
    .replace(/[^\x00-\x7f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40)
    .replace(/^-+|-+$/g, "");
  return s || "untitled";
}
function branchOf(code, name) {
  const c = String(code || "").replace(/^#/, "").trim() || "task";
  return `impl/${c}-${slugOf(name)}`;
}
function startAtIso(mode, nowMs, pickVal) {
  if (mode === "now") return { ok: true, iso: "" };
  if (mode === "night") {
    const d = new Date(nowMs);
    const target = new Date(d.getFullYear(), d.getMonth(), d.getDate(), 2, 0, 0, 0);
    if (target.getTime() <= nowMs) target.setDate(target.getDate() + 1);
    return { ok: true, iso: target.toISOString() };
  }
  const d = new Date(pickVal || "");
  if (isNaN(d.getTime()) || d.getTime() <= nowMs) return { ok: false, error: "Pick a future time." };
  return { ok: true, iso: d.toISOString() };
}
// Runners your hub worker allows. Used when the project has no runner_config on the hub.
const DEFAULT_RUNNERS = ["default"];
function runnerChoices(project, task) {
  const def = (project && project.default_runner) || (task && task.runner) || "";
  let list = project && Array.isArray(project.runners) && project.runners.length
    ? project.runners
    : DEFAULT_RUNNERS;
  if (def && !list.includes(def)) list = [def, ...list];
  return list.map((name) => ({ name, isDefault: name === def }));
}
const READY_REASONS = {
  not_delegated: ["Not delegated", "Turn on Delegate before starting a run."],
  no_project: ["No project", "Assign a project to this task first."],
  project_missing: ["Project missing", "The task's project is not registered on the hub."],
  no_repo: ["No repo configured", "Set a repository on the project in the hub."],
  bad_runner: ["Runner not configured", "Check the runner name on the task or project."],
  bad_agent: ["Agent not configured", "Check the agent name on the task or project."],
  bad_model: ["Model not configured", "Check the model on the project."],
  no_done_when: ["No done-when", "Write what done means in Done when."],
  no_spec: ["No spec", "Add a spec doc before starting a run."],
  plan_conflict: ["Plan conflict", "Resolve the plan conflict on the laptop first."],
  no_plan: ["No plan", "Add a plan doc, max 12 steps."],
  too_many_steps: ["Too many steps", "Keep the plan to 12 steps or fewer."],
  plan_invalid: ["Plan invalid", "Fix the plan syntax before starting a run."],
  too_large: ["Spec and plan too large", "Keep the spec and plan under the hub size limit."],
  unknown_check: ["Unknown check", "One of the task's checks is not defined in the project."],
  unknown_blocker: ["Unknown blocker", "One of the task's blockers could not be found."],
  key_like: ["Secret detected", "Remove any API key or token from the task before running."],
  private: ["Task is private", "Clear the private flag before delegating a run."],
};
function readyReasonText(code) {
  return READY_REASONS[code] || [String(code || "unknown"), String(code || "unknown")];
}
function startErrorView(result, activeRunFound) {
  const err = (result && result.error) || "unknown";
  if (err === "not_ready") return { kind: "not_ready", reasons: Array.isArray(result.reasons) ? result.reasons : [] };
  if (err === "conflict") {
    if (activeRunFound) return { kind: "snack", title: "This task already has a run", fix: "Open the run, or cancel it first. Then start a new one.", openRun: activeRunFound };
    return { kind: "snack", title: "Run did not start", fix: "The task changed while the run started. Pull to refresh, then tap Start run again." };
  }
  if (err === "rejected") {
    const msg = result && result.message ? String(result.message) : "";
    if (!msg || /no code/i.test(msg)) {
      return { kind: "snack", title: "The task has no code yet", fix: "The hub assigns a code within a minute. Refresh, then try again." };
    }
    return { kind: "snack", title: "Run did not start", fix: msg };
  }
  if (err === "not_found") return { kind: "snack", title: "That task no longer exists.", fix: "Pull to refresh." };
  if (err === "forbidden") return { kind: "snack", title: "This phone may not pick the model", fix: "The model comes from the project. Change it on the laptop with tf." };
  if (err === "unauthorized") return { kind: "snack", title: "Token rejected", fix: "Re-pair this device. Your queued changes are kept." };
  if (err === "upgrade_required") return { kind: "snack", title: "Update the app", fix: "This app version is too old for the hub." };
  if (err === "offline") return { kind: "snack", title: "Hub not reachable", fix: "Check the network, then tap Retry. Nothing is sent twice: the retry reuses the same request ID.", retry: true };
  return { kind: "snack", title: "Run did not start", fix: result && result.message ? result.message : err };
}
function needCount(runs) {
  return (Array.isArray(runs) ? runs : []).filter((r) => r.state === "needs-input" || r.state === "review").length;
}
function agoText(ms, nowMs) {
  if (!ms) return "never";
  const s = Math.max(0, Math.floor((nowMs - ms) / 1000));
  if (s < 60) return `${s} s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} h ago`;
  return `${Math.floor(h / 24)} d ago`;
}
function isRecoveryPhase(p) { return p === "merge_close" || p === "merge_continue" || p === "split"; }
function runSubLine(r, nowMs) {
  if (!r) return "";
  const clampReason = (s) => { const t = String(s || "").replace(/\s+/g, " ").trim(); return t.length > 120 ? t.slice(0, 120).trimEnd() + "\u2026" : t; };
  const phase = r.phase || "run";
  if (r.state === "queued") {
    if (phase === "merge_close") return "Queued to merge & close";
    if (phase === "merge_continue") return "Queued to merge & continue";
    if (phase === "split") return "Queued to split blocked step";
    if (phase === "plan") return "Generating plan…";
    return r.run_at ? `Starts ${r.run_at}` : (r.reason ? clampReason(r.reason) : "Waits for a free worker");
  }
  if (r.state === "running") {
    const w = r.worker || "worker";
    const beat = agoText(r.beat_at, nowMs);
    if (phase === "merge_close") return `Merging to base on ${w}, last beat ${beat}`;
    if (phase === "merge_continue") return `Merging completed steps on ${w}, last beat ${beat}`;
    if (phase === "split") return `Splitting step on ${w}, last beat ${beat}`;
    if (phase === "plan") return `Generating plan… On ${w}, last beat ${beat}`;
    return `On ${w}, last beat ${beat}`;
  }
  if (r.state === "review") return r.reason ? clampReason(r.reason) : "Result ready for review";
  if (r.state === "needs-input") return "Waiting for your answer";
  const reason = clampReason(r.reason);
  return `Ended ${agoText(r.ended_at, nowMs)}${reason ? `: ${reason}` : ""}`;
}
function runGroups(runs) {
  const list = Array.isArray(runs) ? runs : [];
  const needs = list.filter((r) => r.state === "needs-input" || r.state === "review")
    .sort((a, b) => (a.state === "needs-input" ? 0 : 1) - (b.state === "needs-input" ? 0 : 1));
  const running = list.filter((r) => r.state === "running");
  const queued = list.filter((r) => r.state === "queued");
  const ended = list.filter((r) => !["needs-input", "review", "running", "queued"].includes(r.state)).slice(0, 20);
  return [
    { id: "needs", label: "Needs you", runs: needs },
    { id: "running", label: "Running", runs: running },
    { id: "queued", label: "Queued", runs: queued },
    { id: "ended", label: "Ended", runs: ended },
  ].filter((g) => g.runs.length > 0);
}
function isStale(run, nowMs) {
  if (!run || run.state !== "running" || !run.progress_at) return false;
  const min = run.stale_min || 10;
  return (nowMs - run.progress_at) > min * 60000;
}
function attemptText(attempt, lost) {
  if (!attempt || attempt <= 1) return "";
  const drop = lost > 0 ? ` The worker dropped it ${lost === 1 ? "once" : `${lost} times`} (3 allowed).` : "";
  return `Attempt ${attempt}.${drop}`;
}
function gateOf(events) {
  const q = lastQuestion(events);
  const m = /^Gate (G[34]) before S(\d+):\s*(.+?)(?:\.\s*Answer\s+"approve\s+S\d+"|$)/.exec(q);
  if (!m) return null;
  return { g: m[1], n: +m[2], t: m[3].trim() };
}
function lastQuestion(events) {
  const arr = Array.isArray(events) ? events : [];
  for (let i = arr.length - 1; i >= 0; i--) {
    if (arr[i] && (arr[i].kind === "question" || arr[i].kind === "gate")) return String(arr[i].text || "");
  }
  return "";
}
function byteCount(s) {
  const str = String(s || "");
  let n = 0;
  for (let i = 0; i < str.length; i++) {
    const c = str.charCodeAt(i);
    if (c < 0x80) n += 1;
    else if (c < 0x800) n += 2;
    else if (c >= 0xD800 && c <= 0xDBFF) { n += 4; i++; }
    else n += 3;
  }
  return n;
}
function canSendAnswer(s) {
  const str = String(s || "");
  return str.trim().length > 0 && byteCount(str) <= 2048;
}
function approveText(n) { return `approve S${n}`; }
function stopAllowed(s) {
  const t = String(s || "").trim();
  return t.length > 0 && !/^approve\s+s\d+$/i.test(t) && byteCount(s) <= 2048;
}
function undoPlan(state) { return state === "queued" ? "cancel" : "open"; }
function canReject(s) {
  const str = String(s || "");
  return str.trim().length > 0 && str.length <= 2000;
}
function migratePins(storage) {
  try { if (storage && typeof storage.removeItem === "function") storage.removeItem("taskhub.pins"); } catch (e) { /* ignore */ }
}
const IC = {
  back: '<path d="M15 5 8 12l7 7"/>', plus: '<path d="M12 5v14M5 12h14"/>', search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5 21 21"/>',
  refresh: '<path d="M20 12a8 8 0 1 1-2.6-5.9"/><path d="M20 4v5h-5"/>', device: '<rect x="7" y="3" width="10" height="18" rx="2"/><path d="M11 18h2"/>',
  agent: '<rect x="5" y="7" width="14" height="11" rx="3"/><path d="M12 3v4M9 12h.01M15 12h.01M9 21h6"/>', play: '<path d="M8 5v14l11-7z"/>',
  check: '<path d="M5 12l5 5L20 7"/>', x: '<path d="M6 6l12 12M18 6 6 18"/>', q: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14M12 17h.01"/>',
  eye: '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>', clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>', warn: '<path d="M12 3 2 20h20z"/><path d="M12 9v5M12 17h.01"/>',
  cloudoff: '<path d="M3 3l18 18M8 7a6 6 0 0 1 10 4h1a4 4 0 0 1 2 7.5M16 19H7a5 5 0 0 1-2-9.6"/>',
  cloud: '<path d="M7 18a5 5 0 1 1 1.2-9.9A6 6 0 0 1 19.5 10 4 4 0 0 1 18 18z"/><path d="M9.5 13.5l2 2 3.5-4"/>',
  chev: '<path d="M6 9l6 6 6-6"/>', tasks: '<rect x="4" y="4" width="16" height="16" rx="4"/><path d="M8 9h8M8 13h8M8 17h5"/>',
  right: '<path d="M9 6l6 6-6 6"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4M12 8h.01"/>',
  more: '<circle cx="5" cy="12" r="1.6" fill="currentColor"/><circle cx="12" cy="12" r="1.6" fill="currentColor"/><circle cx="19" cy="12" r="1.6" fill="currentColor"/>',
};
const ic = (n, cls = "") => `<svg class="i ${cls}" viewBox="0 0 24 24" aria-hidden="true">${IC[n] || ""}</svg>`;
function runChipHtml(r) {
  if (!r) return "";
  const phase = r.phase || "run";
  let pair;
  if ((r.state === "queued" || r.state === "running") && phase !== "run") {
    const labels = {
      plan: r.state === "running" ? ["play", "Planning"] : ["clock", "Planning"],
      merge_close: r.state === "running" ? ["play", "merging"] : ["clock", "merge queued"],
      merge_continue: r.state === "running" ? ["play", "merging"] : ["clock", "merge queued"],
      split: r.state === "running" ? ["play", "splitting"] : ["clock", "split queued"],
    };
    pair = labels[phase] || ["clock", phase];
  } else {
    const map = { "needs-input": ["q", "needs input"], review: ["eye", "review"], running: ["play", "running"], queued: ["clock", "queued"], failed: ["warn", "failed"], done: ["check", "done"], rejected: ["x", "rejected"], cancelled: ["x", "cancelled"] };
    pair = map[r.state] || ["clock", r.state || "queued"];
  }
  return `<span class="chip st-${escHtml(r.state || "queued")}">${ic(pair[0])}${escHtml(pair[1])}</span>`;
}
function runRecoveryState(run, checkpoints) {
  const cps = Array.isArray(checkpoints) ? checkpoints : [];
  const doneCount = cps.filter((c) => c && c.state === "completed" && !!String(c.commit || "").trim()).length;
  const incomplete = cps.filter((c) => c && c.state !== "completed").slice().sort((a, b) => (a.n || 0) - (b.n || 0));
  const remCount = incomplete.length;
  const totalCount = cps.length;
  const nextStepN = incomplete.length ? incomplete[0].n : null;
  const isRepoPlan = !!(run && run.snapshot && run.snapshot.plan && run.snapshot.plan.repo_plan);
  const atStepCap = totalCount >= 12;
  const canSplit = remCount > 0 && !atStepCap && !isRepoPlan;
  const phase = (run && run.phase) || "run";
  const hasReason = !!(run && run.reason && String(run.reason).trim());
  let kind = "other";
  if (run) {
    if (phase === "plan") kind = "other";
    else if ((run.state === "queued" || run.state === "running") && isRecoveryPhase(phase)) kind = "in-flight";
    else if (run.state === "review" && !hasReason) kind = "clean-review";
    else if (run.state === "review" && hasReason && remCount === 0) kind = "blocked-full-review";
    else if (run.state === "review" && hasReason && remCount > 0) kind = "blocked-partial-review";
    else if (run.state === "failed") kind = "failed";
  }
  return { kind, doneCount, remCount, totalCount, nextStepN, isRepoPlan, canSplit, atStepCap };
}
function canSendResume(answer) {
  const s = String(answer || "");
  return s.length === 0 || (s.trim().length > 0 && byteCount(s) <= 2048);
}
function canSendSplit(mode, hint, parts, totalCount) {
  if (mode === "auto") return canSendResume(hint);
  if (mode !== "manual" || !Array.isArray(parts)) return false;
  if (parts.length < 2 || parts.length > 12) return false;
  if ((Number(totalCount) || 0) - 1 + parts.length > 12) return false;
  for (let i = 0; i < parts.length; i++) {
    const p = parts[i];
    if (!p || typeof p.title !== "string") return false;
    const t = p.title;
    const tr = t.trim();
    if (!tr.length || /[\r\n\u2028\u2029]/.test(t) || [...tr].length > 200) return false;
    if (p.body != null && (typeof p.body !== "string" || byteCount(p.body) > 65536)) return false;
  }
  return true;
}
function baseBranchOf(r, proj) {
  return (r && r.snapshot && r.snapshot.base_branch) || (proj && proj.base_branch) || "main";
}
function planButtonState(t, activeRun, online, hasBundle) {
  const show = !!(t && t.delegate && t.spec_branch && !activeRun && ["spec", "plan", "ready"].includes(t.column));
  return { show, disabled: !online, label: hasBundle ? "Regenerate plan" : "Generate plan" };
}
function planTierOptions(json) {
  let a;
  try { a = JSON.parse(json); } catch (e) { a = []; }
  return (Array.isArray(a) ? a : []).map((id) => ({ id, label: id }));
}
function planCardState(res) {
  if (res && res.ok && res.bundle) return { kind: "bundle", bundle: res.bundle };
  if (res && res.error === "not_found") return { kind: "none" };
  return { kind: "offline" };
}
function planCardHtml(st) {
  if (!st || st.kind === "loading") return '<p class="h3">Plan</p><p class="callout info">Loading plan…</p>';
  if (st.kind === "none") return '<p class="h3">Plan</p><p class="callout info">No plan yet</p>';
  if (st.kind === "offline") return '<p class="h3">Plan</p><div class="callout warn" role="note">Plan unavailable offline<button class="btn text sl" type="button" data-act="plan-retry">Retry</button></div>';
  const b = st.bundle || {};
  const steps = Array.isArray(b.steps) ? b.steps : [];
  const rows = steps.map((x) => `<li><span class="mono">S${escHtml(x.n)}</span> ${escHtml(x.title)}${x.gate ? ` <span class="chip">${escHtml(x.gate)}</span>` : ""}</li>`).join("");
  return `<p class="h3">Plan <small>${escHtml(b.layout || "")}, rev ${escHtml(b.rev == null ? "" : b.rev)}</small></p>${rows ? `<ol class="steps">${rows}</ol>` : '<p class="callout info">The plan has no steps.</p>'}`;
}
function planGenErrorText(res) {
  if (res && res.reason) return `The hub refused: ${res.reason}`;
  if (res && res.error === "offline") return "Hub not reachable. Check the network, then try again.";
  if (res && res.error === "conflict") return "This task already has an active run.";
  return (res && (res.message || res.error)) || "Plan generation failed.";
}
function planSheetHtml(s) {
  const tiers = s.tiers.map((id) => `<label class="opt"><input type="radio" name="tier" value="${escHtml(id)}" ${s.tier === id ? "checked" : ""}><span>${escHtml(id)}</span></label>`).join("");
  const runners = s.runners.length
    ? `<fieldset><legend>Runner</legend><div class="opts">${s.runners.map((c) => `<label class="opt"><input type="radio" name="runner" value="${escHtml(c.name)}" ${s.runner === c.name ? "checked" : ""}><span>${escHtml(c.name)}${c.isDefault ? " (project default)" : ""}</span></label>`).join("")}</div></fieldset>`
    : "";
  return `<h2 id="sh-h">${s.hasBundle ? "Regenerate plan" : "Generate plan"}</h2><p class="lead">${escHtml(s.code)} ${escHtml(s.name)}</p>`
    + `<fieldset><legend>Tier</legend><div class="opts">${tiers}</div></fieldset>${runners}`
    + `<label class="fl" for="pg-hint">Hint (optional)</label><textarea id="pg-hint" rows="3">${escHtml(s.hint)}</textarea>`
    + `<div class="lock">${ic("lock", "s")}<span>Model: project default. Only the laptop can change it.</span></div>`
    + (s.hasBundle ? '<div class="callout warn" role="note"><b>This replaces the plan</b>Regenerating will overwrite the plan that exists now.</div>' : "")
    + (s.err ? `<div class="callout err" role="alert">${escHtml(s.err)}</div>` : "")
    + `<div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button><button class="btn fill sl" type="button" data-pg="go" ${s.busy ? 'aria-disabled="true" aria-busy="true"' : ""}>${s.busy ? "Starting…" : (s.hasBundle ? "Regenerate plan" : "Generate plan")}</button></div>`;
}
// Read-only Spec row for task detail (spec_branch + optional spec_path are hub-only; edited with `th spec link`).
function specMetaHtml(t) {
  if (!t || !t.spec_branch) return "";
  return `<dt>Spec</dt><dd>${escHtml(t.spec_branch)}${t.spec_path ? `<br>${escHtml(t.spec_path)}` : ""}</dd>`;
}
function planRunJustDone(prevState, run) {
  return !!(run && run.phase === "plan" && run.state === "done" && prevState && prevState !== "done");
}
/* pure:end */

/* Sections come from the hub (KNOWN only while the hub list is empty); ids seen on tasks but not listed get a generic tab. */
let SECTIONS = KNOWN; // defs from buildSections. Panes are the live subset (SECOLS); the detail Move row lists all of these.
let SECOLS = [KNOWN[0]]; // live section panes (Rule L)
let COLS = SECOLS; // panes of the current board
let hubSecs = []; // cached hub sections (bridge sections()); empty -> KNOWN
function syncSections() { SECTIONS = buildSections(hubSecs, tasks, KNOWN); }
let liveSec = new Set();
const PRI = [
  { id: "high", pivot: "High priority", icon: '<path d="M12 4v11M7 10l5-6 5 6"/><circle cx="12" cy="20" r="1"/>' },
  { id: "med", pivot: "Medium priority", icon: '<path d="M5 9h14M5 15h14"/>' },
  { id: "low", pivot: "Low priority", icon: '<path d="M12 20V9M7 14l5 6 5-6"/><circle cx="12" cy="4" r="1"/>' },
  { id: "none", pivot: "No priority", icon: '<circle cx="12" cy="12" r="8"/><path d="M6.3 17.7 17.7 6.3"/>' },
];
const SIZE = { "15min": 0, "1hr": 1, halfday: 2 };
const PRIO = { high: 0, med: 1, low: 2 };
const $ = (id) => document.getElementById(id);
const esc = escHtml;

let tasks = [];
let loadError = null;
let loading = true; // until first load() finishes; panes show skeleton cards
let st = Object.assign({ board: "section", filter: "all", pane: 0 }, safeParse(localStorage.getItem("tf"))); // pane: legacy index, read until sec (id) is known
let query = "";
let openDir = null;
let paneIdx = -1;

/* Material You: Kotlin hands over the system tonal palettes; map them to M3 roles. ---- */
function setInsets(t, b) {
  const r = document.documentElement.style;
  r.setProperty("--sat", t + "px"); r.setProperty("--sab", b + "px");
}
function theme() {
  let p;
  try { p = JSON.parse(window.Theme.palette()); } catch (e) { return; }
  setInsets(p.sat || 0, p.sab || 0);
  if (!p.a1) return; // pre-Android 12: CSS baseline stays
  const c = (k, t) => p[k][t];
  const mix = (a, b, n) => `color-mix(in srgb, ${a} ${n}%, ${b})`;
  const v = p.night ? {
    surface: c("n1", 900), "on-surface": c("n1", 100), "on-variant": c("n2", 200),
    container: mix(c("n1", 800), c("n1", 900), 45), "container-high": c("n1", 800), "container-highest": mix(c("n1", 800), c("n1", 700), 55),
    primary: c("a1", 200), "on-primary": c("a1", 800), "primary-c": c("a1", 700), "on-primary-c": c("a1", 100),
    "secondary-c": c("a2", 700), "on-secondary-c": c("a2", 100), "tertiary-c": c("a3", 700), "on-tertiary-c": c("a3", 100),
    outline: c("n2", 400), "outline-v": c("n2", 700), inverse: c("n1", 100), "on-inverse": c("n1", 800), "inverse-primary": c("a1", 600),
  } : {
    surface: c("n1", 10), "on-surface": c("n1", 900), "on-variant": c("n2", 700),
    container: c("n1", 50), "container-high": mix(c("n1", 50), c("n1", 100), 50), "container-highest": c("n1", 100),
    primary: c("a1", 600), "on-primary": c("a1", 0), "primary-c": c("a1", 100), "on-primary-c": c("a1", 900),
    "secondary-c": c("a2", 100), "on-secondary-c": c("a2", 900), "tertiary-c": c("a3", 100), "on-tertiary-c": c("a3", 900),
    outline: c("n2", 500), "outline-v": c("n2", 200), inverse: c("n1", 800), "on-inverse": c("n1", 50), "inverse-primary": c("a1", 200),
  };
  Object.entries(v).forEach(([k, val]) => document.documentElement.style.setProperty("--" + k, val));
}
theme();

let currentAccentKey = "working";
const darkMq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
function applyAccent(key) {
  currentAccentKey = key || "agents";
  const dark = !!(darkMq && darkMq.matches);
  const vars = accVars(currentAccentKey, dark);
  Object.entries(vars).forEach(([k, val]) => document.documentElement.style.setProperty(k, val));
}
if (darkMq && darkMq.addEventListener) {
  darkMq.addEventListener("change", () => applyAccent(currentAccentKey));
}
applyAccent(currentAccentKey);

function safeParse(s) { try { return JSON.parse(s) || {}; } catch (e) { return {}; } }
function persist() { try { localStorage.setItem("tf", JSON.stringify({ board: st.board, filter: st.filter, sec: st.sec })); } catch (e) { /* storage off: fine */ } }

/* data ------------------------------------------------------------------ */
function bridge(fn, ...a) {
  if (!window.Android || !window.Android[fn]) throw new Error("no bridge");
  return window.Android[fn](...a);
}

function readTasks() {
  try {
    const r = JSON.parse(bridge("listTasks"));
    if (Array.isArray(r)) { tasks = r.map(inboxMap); readSections(); syncSections(); loadError = null; } else { loadError = r.error || "unknown"; }
  } catch (e) { loadError = e.message === "no bridge" ? "no_bridge" : "read_failed"; }
}
function readSections() { try { const a = JSON.parse(bridge("sections")); hubSecs = Array.isArray(a) ? a : []; } catch (e) { hubSecs = []; } }
// A raw capture (inbox, no section yet) shows in the Inbox pane. `inboxSec` remembers that the section is not a real one.
function inboxMap(t) { if (!t.section && t.inbox) { t.section = "inbox"; t.inboxSec = true; } return t; }
// The review words come from Kotlin (Terms), so the page has no second copy.
let TERMS = null;
function T() {
  if (!TERMS) { try { TERMS = JSON.parse(bridge("terms")); } catch (e) { return {}; } }
  return TERMS;
}
// Hub sync state for the banners: {stale, clock, error}. Filled by onSync.
let hubStatus = {};
let syncing = false;
function updateSyncChip() {
  const el = $("sync-chip");
  if (!el) return;
  const off = hubStatus.error === "offline" || hubStatus.online === false;
  if (syncing) {
    el.className = "sync sl";
    el.setAttribute("aria-label", "Syncing");
    el.innerHTML = '<span class="spin" aria-hidden="true"></span>Syncing\u2026';
  } else if (off) {
    el.className = "sync off sl";
    el.setAttribute("aria-label", "Offline. Tap to retry.");
    el.innerHTML = `${ic("cloudoff")}Offline`;
  } else {
    el.className = "sync sl";
    el.setAttribute("aria-label", "Synced. Tap to sync now.");
    el.innerHTML = `${ic("cloud")}Synced`;
  }
}
function syncNow() {
  syncing = true;
  updateSyncChip();
  try { bridge("syncNow"); } catch (e) { syncing = false; updateSyncChip(); }
}
window.onSync = (s) => {
  syncing = false;
  hubStatus = s || {};
  updateSyncChip();
  if (window.onSyncRuns) window.onSyncRuns();
  if (openDir) { readTasks(); updateMeta(); return; } // detail open: refresh data, keep the sheet still
  load(true, true);
};
window.onResume = () => { if (openDir) syncNow(); else load(true); };
setInterval(() => { if (!document.hidden) syncNow(); }, 30000); // 30 s in the foreground; none in the background

function load(quiet, noSync) {
  if (!quiet) { syncing = true; updateSyncChip(); }
  setTimeout(() => {
    readTasks();
    loading = false;
    render();
    if (!quiet) { syncing = false; updateSyncChip(); }
    if (!noSync) syncNow();
  }, 20);
}

function save(dir, key, value) {
  try { return JSON.parse(bridge("saveField", dir, key, JSON.stringify(value))); } catch (e) { return { ok: false, error: e.message }; }
}

/* view helpers ----------------------------------------------------------- */
const today = () => { const d = new Date(); return Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()); };
function daysTo(due) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(due || "");
  return m ? Math.round((Date.UTC(+m[1], +m[2] - 1, +m[3]) - today()) / 864e5) : null;
}
const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
function dueLabel(due) {
  const d = daysTo(due);
  if (d === null) return null;
  if (d < 0) return { t: `${-d}d overdue`, c: "over" };
  if (d === 0) return { t: "today", c: "due-soon" };
  if (d === 1) return { t: "tomorrow", c: "due-soon" };
  if (d <= 6) return { t: `in ${d}d`, c: "" };
  return { t: `${MON[+due.slice(5, 7) - 1]} ${+due.slice(8, 10)}`, c: "" };
}
function fmtDT(s) {
  const d = new Date(s);
  if (isNaN(d)) return s;
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
const codeOf = (t) => t.code || (t.pending ? "pending code" : "#" + String(t.id || "").slice(-4));
const ERR = { needs_network: "needs network", invalid: "not valid", too_large: "too long", invalid_field: "not allowed", not_paired: "pair this device first", not_found: "task not found" };
const errText = (e) => ERR[e] || e;

function visible(useQuery = true) {
  const q = useQuery ? query.trim().toLowerCase() : "";
  const num = /^#?(\d{1,4})$/.exec(q);
  const want = num ? "#" + num[1].padStart(3, "0") : null;
  return tasks.filter((t) => {
    if (t.status !== "active" || !t.section) return false;
    if (st.filter !== "all" && t.profile !== st.filter) return false;
    if (!q) return true;
    if (want && t.code === want) return true;
    if (hubQ && hubQ === query.trim() && hubHits.has(t.id)) return true;
    const hay = [t.name, t.code, t.next_action, t.done_when, t.body].join("\n").toLowerCase();
    return hay.includes(q.replace(/^#/, ""));
  });
}
function order(a, b) {
  const da = daysTo(a.due), db = daysTo(b.due);
  return (b.on_deck ? 1 : 0) - (a.on_deck ? 1 : 0)
    || (da === null) - (db === null) || (da || 0) - (db || 0)
    || (st.board === "section" ? (PRIO[a.priority] ?? 3) - (PRIO[b.priority] ?? 3) : (SIZE[a.size] ?? 3) - (SIZE[b.size] ?? 3))
    || String(a.name).localeCompare(String(b.name));
}

/* boards: Section (columns = section) or Priority (high/med/low/none); both only get panes for live values (Rule L) */
const cols = () => COLS;
const keyOf = (t) => (st.board === "section" ? t.section : t.priority || "none");
function syncCols() {
  liveSec = liveIds(tasks, (t) => t.section);
  SECOLS = liveCols(SECTIONS, liveSec);
  COLS = st.board === "section" ? SECOLS : liveCols(PRI, liveIds(tasks, (t) => t.priority || "none"));
}

/* render ------------------------------------------------------------------ */
function render() {
  const pager = $("pager");
  const keep = Object.fromEntries([...pager.children].map((p) => [p.dataset.id, p.scrollTop]));
  syncCols();
  const all = visible(false);
  const C = COLS;
  const by = Object.fromEntries(C.map((s) => [s.id, []]));
  all.forEach((t) => { if (by[keyOf(t)]) by[keyOf(t)].push(t); });
  C.forEach((s) => by[s.id].sort(order));

  pager.innerHTML = C.map((s, idx) => `<section class="pane" role="tabpanel" data-id="${esc(s.id)}" aria-label="${esc(s.pivot)}">${paneHtml(s, by[s.id], idx, C.length)}</section>`).join("");
  [...pager.children].forEach((p) => {
    p.scrollTop = keep[p.dataset.id] || 0;
    p.addEventListener("scroll", () => { if (pager.children[paneIdx] === p) updateCollapse(); }, { passive: true });
    bindPull(p);
  });
  paneIdx = -1;
  const idx = paneAfter(st.sec, st.pane, C);
  goPane(idx);
  syncPivot(true, idx);
  updateSyncChip();
  updateNav();
  if (currentView === "search") renderSearch();
  if (currentView === "agents" && window.renderAgentsView) window.renderAgentsView();
  window.__counts = Object.fromEntries(C.map((s) => [s.id, by[s.id].length]));
}

let currentView = "tasks";
function setView(v) {
  if (currentView === v) return;
  currentView = v;
  $("v-tasks").hidden = v !== "tasks";
  $("v-agents").hidden = v !== "agents";
  $("v-search").hidden = v !== "search";
  updateNav();
  if (v === "tasks") {
    const cur = cols()[paneIdx >= 0 ? paneIdx : 0];
    if (cur) applyAccent(hueFor(cur.id));
    updateCollapse();
  } else if (v === "agents") {
    applyAccent("agents");
    document.documentElement.classList.remove("col");
    if (window.onAgentsOpen) window.onAgentsOpen();
    else if (window.renderAgentsView) window.renderAgentsView();
    else renderAgentsPlaceholder();
  } else if (v === "search") {
    const cur = cols()[paneIdx >= 0 ? paneIdx : 0];
    applyAccent(cur ? hueFor(cur.id) : "working");
    document.documentElement.classList.remove("col");
    renderSearch();
    $("sq").focus({ preventScroll: true });
  }
}
function updateNav() {
  const curGroup = cols()[paneIdx >= 0 ? paneIdx : 0];
  const gLabel = curGroup ? curGroup.pivot : "";
  const badgeN = window.__agentsBadge || 0;
  [["tasks", 0], ["agents", badgeN], ["search", 0]].forEach(([id, b]) => {
    const el = $("nav-" + id);
    if (!el) return;
    const sel = currentView === id;
    el.classList.toggle("sel", sel);
    el.classList.toggle("hb", id === "agents" && b > 0);
    if (sel) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
    el.setAttribute("aria-label", navLabel(id, currentView, gLabel, b));
  });
  const bg = $("agents-badge");
  if (bg) { bg.hidden = badgeN <= 0; bg.textContent = String(badgeN); }
}
function renderAgentsPlaceholder() {
  const el = $("v-agents");
  if (!el) return;
  el.innerHTML = `<header class="ab"><button class="sync sl" data-act="sync" type="button" aria-label="Synced. Tap to sync now.">${ic("cloud")}Synced</button><p class="st" aria-hidden="true">Agents</p><button class="icon sl" data-act="menu" type="button" aria-label="More options">${ic("more")}</button></header>`
    + `<div class="hero"><h1 class="lt-h"><span class="lt">Agents</span></h1><p class="cl">No runs. Refreshes every 30 s.</p></div>`
    + `<div class="empty"><div class="ill">${ic("agent")}</div><h2>No runs yet</h2><p>Open a delegated task in Ready and tap Start run. Questions and results show here.</p><button class="btn fill sl" data-act="go-tasks" type="button">Open tasks</button></div>`;
}
function renderSearch() {
  const box = $("s-results");
  if (!box) return;
  const q = query.trim();
  if (!q) {
    box.innerHTML = '<p class="shint">Find a task by #code or by words in its name.</p>';
    return;
  }
  const hits = visible(true);
  box.innerHTML = hits.length
    ? `<div class="list">${hits.map(cardHtml).join("")}</div>`
    : `<p class="shint">No task matches \u201c${esc(q)}\u201d. Offline, search covers names and the last 200 opened bodies.</p>`;
}

/* generic modal sheet & dialog manager (RUN-04) + sections sheet ---------- */
let msheetOpen = false, msheetClosing = false, msheetOnInput = null, msheetOnChange = null, msheetOnClick = null, msheetFocusBack = null;
let mdlgOpen = false, mdlgClosing = false, mdlgOnClick = null, mdlgFocusBack = null;

function setBgInert(on) {
  ["board", "ft", "detail", "v-run"].forEach((id) => { const e = $(id); if (e) e.inert = on; });
}
function openMSheet(html, opts = {}) {
  const el = $("msheet");
  if (!el) return;
  msheetOnInput = opts.onInput || null;
  msheetOnChange = opts.onChange || null;
  msheetOnClick = opts.onClick || null;
  if (!msheetOpen) {
    msheetFocusBack = opts.focusBack || document.activeElement;
    msheetOpen = true;
    history.pushState({ msheet: true }, "");
  }
  el.innerHTML = '<div class="grab" aria-hidden="true"></div>' + html;
  el.hidden = false;
  el.inert = false;
  $("scrim").hidden = false;
  $("scrim").classList.remove("off");
  setBgInert(true);
  const h = el.querySelector("h2");
  if (h) { h.setAttribute("tabindex", "-1"); h.focus({ preventScroll: true }); }
}
function closeMSheet() {
  if (msheetOpen && !msheetClosing) { msheetClosing = true; history.back(); }
}
function hideMSheet() {
  msheetOpen = false; msheetClosing = false;
  const el = $("msheet");
  if (el) { el.hidden = true; el.inert = true; el.innerHTML = ""; }
  if (!mdlgOpen && !capOpen && !rvOpen && !devOpen) {
    $("scrim").classList.add("off");
    setTimeout(() => { if (!msheetOpen && !mdlgOpen && !capOpen && !rvOpen && !devOpen) $("scrim").hidden = true; }, 300);
    setBgInert(false);
  }
  if (msheetFocusBack && msheetFocusBack.focus) msheetFocusBack.focus({ preventScroll: true });
  msheetFocusBack = null;
  if (window.onMSheetHide) window.onMSheetHide();
}

function openDlg(opts) {
  const el = $("mdlg");
  if (!el) return;
  mdlgOnClick = opts.onClick || null;
  if (!mdlgOpen) {
    mdlgFocusBack = opts.focusBack || document.activeElement;
    mdlgOpen = true;
    history.pushState({ mdlg: true }, "");
  }
  el.innerHTML = `<h2 id="dl-h" tabindex="-1">${esc(opts.h)}</h2><p id="dl-p">${esc(opts.p)}</p><div class="acts">`
    + `<button class="btn text sl" type="button" data-dlg="cancel">${esc(opts.cancel || "Cancel")}</button>`
    + `<button class="btn ${opts.danger ? "dfill" : "fill"} sl" type="button" data-dlg="ok">${esc(opts.ok)}</button></div>`;
  el.hidden = false;
  el.inert = false;
  $("scrim").hidden = false;
  $("scrim").classList.remove("off");
  setBgInert(true);
  if (msheetOpen && $("msheet")) $("msheet").inert = true;
  el.querySelector("h2")?.focus({ preventScroll: true });
}
function closeDlg() {
  if (mdlgOpen && !mdlgClosing) { mdlgClosing = true; history.back(); }
}
function hideDlg() {
  mdlgOpen = false; mdlgClosing = false;
  const el = $("mdlg");
  if (el) { el.hidden = true; el.inert = true; el.innerHTML = ""; }
  if (msheetOpen && $("msheet")) { $("msheet").inert = false; }
  if (!msheetOpen && !capOpen && !rvOpen && !devOpen) {
    $("scrim").classList.add("off");
    setTimeout(() => { if (!msheetOpen && !mdlgOpen && !capOpen && !rvOpen && !devOpen) $("scrim").hidden = true; }, 300);
    setBgInert(false);
  }
  if (mdlgFocusBack && mdlgFocusBack.focus) mdlgFocusBack.focus({ preventScroll: true });
  mdlgFocusBack = null;
}

function openSections(focusBack) {
  if (loading) return;
  if (!focusBack || !focusBack.focus) focusBack = $("nav-tasks");
  if (currentView !== "tasks") setView("tasks");
  const dark = !!(darkMq && darkMq.matches);
  const defs = st.board === "priority" ? PRI : SECTIONS;
  const rows = sectionRows(tasks, st.filter, defs, st.board);
  const curId = cols()[paneIdx >= 0 ? paneIdx : 0]?.id;
  const radio = (n, v, l, cur) => `<label class="opt"><input type="radio" name="${n}" value="${v}" ${cur === v ? "checked" : ""}><span>${l}</span></label>`;
  const html = `<h2 id="bs-h">${st.board === "priority" ? "Priority groups" : "Sections"}</h2>`
    + rows.map((d) => {
      const hs = accVars(hueFor(d.id), dark)["--h-soft"];
      return `<button class="secrow sl" type="button" data-s="${esc(d.id)}" style="--h-soft:${hs}"${d.id === curId ? ' aria-current="true"' : ""}>`
        + `<span class="sw2">${iconSvg(d)}</span><span class="grow">${esc(d.pivot)}</span>`
        + `<span class="n">${d.count}<span class="vh"> tasks</span></span></button>`;
    }).join("")
    + `<fieldset style="margin-top:16px"><legend>Show</legend><div class="opts">${radio("pf", "all", "All tasks", st.filter)}${radio("pf", "work", "Work", st.filter)}${radio("pf", "personal", "Personal", st.filter)}</div></fieldset>`
    + `<fieldset><legend>Group by</legend><div class="opts">${radio("gb", "section", "Section", st.board)}${radio("gb", "priority", "Priority", st.board)}</div></fieldset>`
    + `<div class="acts"><button class="btn fill sl" type="button" data-msclose="1">Done</button></div>`;
  openMSheet(html, {
    focusBack: focusBack || $("nav-tasks"),
    onClick: (e) => {
      const row = e.target.closest(".secrow");
      if (row) {
        const idx = cols().findIndex((c) => c.id === row.dataset.s);
        closeMSheet();
        if (idx >= 0) goPane(idx, true);
      }
    },
    onChange: (e) => {
      if (e.target.name === "pf") { st.filter = e.target.value; persist(); render(); openSections(focusBack); }
      if (e.target.name === "gb") { st.board = e.target.value; st.pane = 0; st.sec = null; persist(); render(); openSections(focusBack); }
    },
  });
}

const HINT_KEY = "taskhub.hint.sections";
let hintShownAt = 0, hintTimer = null;
function markHint() {
  try { localStorage.setItem(HINT_KEY, "1"); } catch (e) { /* ignore */ }
  const h = $("nav-hint");
  if (h) h.hidden = true;
  clearTimeout(hintTimer);
}
function updateHint() {
  const h = $("nav-hint");
  if (!h) return;
  let stored = null;
  try { stored = localStorage.getItem(HINT_KEY); } catch (e) { /* ignore */ }
  const show = currentView === "tasks" && !msheetOpen && !mdlgOpen && hintState(stored, hintShownAt, Date.now());
  h.hidden = !show;
  if (show && !hintShownAt) {
    hintShownAt = Date.now();
    clearTimeout(hintTimer);
    hintTimer = setTimeout(() => { markHint(); }, 6000);
  }
}

function paneHtml(s, list, idx, total) {
  const dots = `<div class="dots" role="img" aria-label="${st.board === "priority" ? "Group" : "Section"} ${idx + 1} of ${total}. Swipe sideways to change.">${Array.from({ length: total }, (_, i) => `<i class="${i === idx ? "on" : ""}"></i>`).join("")}</div>`;
  const over = list.filter((t) => (daysTo(t.due) ?? 0) < 0).length;
  const o = hubStatus.outbox || {};
  const rvN = (o.parked || 0) + (o.dropped || 0);
  const rvLink = rvN ? ` <button class="rvlink sl" data-act="review">${rvN} ${rvN === 1 ? "change" : "changes"} to review</button>` : "";
  const hero = `<div class="hero"><h1 class="lt-h"><button class="lt" data-act="boardsheet" aria-haspopup="dialog" aria-label="${esc(s.pivot)}. Change ${st.board === "priority" ? "group" : "section"}">${esc(s.pivot)}${ic("chev")}</button></h1><p class="cl">${loading ? "Loading\u2026" : countLine(list.length, over, st.filter) + rvLink}</p>${dots}</div>`;
  const ptr = `<div class="ptr${syncing ? " on spinning" : ""}" aria-hidden="true"><span>${ic("refresh")}</span></div>`;
  if (loading) return `${hero}${ptr}<div class="list" aria-busy="true" aria-label="Loading tasks">${'<div class="sk"></div>'.repeat(5)}</div>`;
  if (loadError) return `${hero}${ptr}${errHtml()}`;
  const ban = bannersHtml();
  if (!list.length) {
    const first = !tasks.length;
    return `${hero}${ptr}${ban}<div class="empty"><div class="ill">${ic("tasks")}</div><h2>No tasks here</h2><p>Tasks you move to ${esc(s.pivot)} show here.${first ? " Hold Tasks in the bar below to switch sections." : ""}</p><button class="btn fill sl" data-act="newtask">New task</button></div>`;
  }
  return `${hero}${ptr}${ban}<div class="list">${list.map(cardHtml).join("")}</div>`;
}
function errHtml() {
  const msg = { not_paired: "Pair this device with the hub to see your tasks.", no_bridge: "Not running inside the app.", read_failed: "Could not read the task cache." }[loadError] || "Could not read tasks (" + esc(loadError) + ").";
  const pair = window.Android && window.Android.openPair ? `<button class="btn fill sl" data-act="pair">Pair with hub</button>` : "";
  return `<div class="empty"><p>${esc(msg)}</p>${pair}</div>`;
}
function activeRunFor(taskId) {
  return (window.__activeRunsByTask && window.__activeRunsByTask[taskId]) || null;
}
function cardHtml(t) {
  const dl = dueLabel(t.due);
  const r = activeRunFor(t.id);
  const needs = r && (r.state === "needs-input" || r.state === "review");
  const starting = window.__startingTaskId === t.id;
  const sd = SECTIONS.find((x) => x.id === t.section);
  const arch = sd && sd.archived ? '<span class="c-arch">archived</span>' : "";
  const flag = t.conflict ? "conflict" : t.sync_failed ? "syncFailed" : "";
  const flagChip = flag ? `<span class="c-chip">${esc(T()[flag] || "")}</span>` : "";
  const runChip = starting
    ? '<span class="chip st-pending"><span class="spin" style="width:12px;height:12px" aria-hidden="true"></span>starting\u2026</span>'
    : r ? runChipHtml(r) : "";
  const topChips = [flagChip, arch, t.on_deck ? '<span class="c-deck">on deck</span>' : "", runChip].filter(Boolean).join("");
  const inner = cardReadHtml(
    { code: codeOf(t), name: t.name || "", priority: t.priority, delegate: t.delegate, column: t.column },
    r, dl, topChips, st.board, sd ? sd.chip : ""
  );
  let act = "";
  if (t.delegate && !r && t.column === "ready" && !starting) {
    const off = hubStatus.online === false;
    act = `<div class="c-act"><button class="btn out sl" data-act="start" data-t="${esc(t.id)}" ${off ? 'disabled aria-describedby="nn-offline"' : ""}>${ic("play", "s")}${off ? "Start run needs network" : "Start run"}</button></div>`;
  } else if (needs) {
    act = `<div class="c-act"><button class="btn fill sl" data-act="${r.state === "review" ? "openrun" : "answerfrom"}" data-r="${esc(r.id)}">${r.state === "review" ? "Review result" : "Answer"}</button></div>`;
  }
  return `<article class="card${needs ? " needs" : ""}"><button class="c-open" data-dir="${esc(t.dir)}"${flag ? ' data-flag="1"' : ""}>${inner}</button>${act}</article>`;
}
function updateCollapse() {
  const p = $("pager").children[paneIdx];
  const hero = p && p.querySelector(".hero");
  document.documentElement.classList.toggle("col", !!(hero && p.scrollTop > hero.offsetHeight - 24));
}
function bindPull(sc) {
  const p = sc.querySelector(".ptr");
  if (!p) return;
  let y0 = null, dy = 0;
  sc.addEventListener("touchstart", (e) => { if (sc.scrollTop <= 0) { y0 = e.touches[0].clientY; dy = 0; } }, { passive: true });
  sc.addEventListener("touchmove", (e) => { if (y0 == null) return; dy = Math.max(0, e.touches[0].clientY - y0); p.classList.toggle("on", dy > 24); }, { passive: true });
  sc.addEventListener("touchend", () => { if (y0 == null) return; y0 = null; if (dy > 96) syncNow(); else p.classList.remove("on"); });
}

/* pivot: header words glide with the pager ---------------------------------- */
function syncPivot(force, at) {
  const pager = $("pager"), W = pager.clientWidth || 1;
  const cur = at ?? Math.max(0, Math.min(Math.round(pager.scrollLeft / W), cols().length - 1));
  if (cur === paneIdx && !force) return;
  paneIdx = cur;
  // Keep the saved pane while the real panes are unknown (loading, unreadable folder).
  if (!loading && !loadError) { st.pane = cur; st.sec = cols()[cur].id; persist(); }
  $("ab-title").textContent = cols()[cur].pivot;
  applyAccent(hueFor(cols()[cur].id));
  updateCollapse();
  updateNav();
}
// Banners over the count: re-pair, offline (stale since HH:MM), clock skew over 2 min.
function bannersHtml() {
  const b = [];
  const o = hubStatus.outbox || {};
  if (hubStatus.error === "unauthorized") b.push('<b>Token rejected: re-pair this device.</b> <button data-act="pair">Re-pair</button> Your changes are kept.');
  else if (hubStatus.error === "upgrade_required") b.push(`<b>${esc(T().updateApp)}</b>`);
  if (hubStatus.stale && hubStatus.error !== "unauthorized") b.push(esc(hubStatus.stale));
  if (hubStatus.clock) b.push("<b>" + esc(hubStatus.clock) + "</b>");
  if (o.old) b.push(`<b>${o.old.count} old ${o.old.count === 1 ? "change" : "changes"} from ${esc(o.old.since)}</b> <button data-act="old-send">Send</button><button data-act="old-discard">Discard</button>`);
  if (o.queued && (o.error === "offline" || hubStatus.error === "offline")) b.push(`<b>${esc(T().syncFailedRetrying)}</b> <button data-act="retry-now">${esc(T().retryNow)}</button>`);
  else if (o.queued) b.push(`${o.queued} ${o.queued === 1 ? "change" : "changes"} waiting to sync`);
  if (o.parked || o.dropped) b.push(`<b>${o.parked + o.dropped} ${o.parked + o.dropped === 1 ? "change needs" : "changes need"} review</b> <button data-act="review">Review</button>`);
  return b.map((x) => `<div class="inflow" role="status"><span class="grow">${x}</span></div>`).join("");
}
function updateMeta() { if ($("pager").children.length) syncPivot(true, paneIdx >= 0 ? paneIdx : 0); }
function goPane(i, smooth) {
  const pager = $("pager");
  if (!pager.children.length) return;
  pager.scrollTo({ left: i * pager.clientWidth, behavior: smooth ? "smooth" : "instant" });
}

/* detail -------------------------------------------------------------------- */
const FIELDS = ["status", "section", "priority", "size", "profile", "due", "remind", "on_deck", "done_when", "next_action", "last_worked", "completed_on", "created", "updated"];
let taskRunsByTask = {};
function renderTaskRuns(t) {
  const box = $("d-runs");
  if (!box) return;
  if (!t.delegate) { box.innerHTML = ""; return; }
  const runs = taskRunsByTask[t.id] || [];
  const rows = runs.length
    ? runs.map((x) => `<button class="runrow sl" type="button" data-act="openrun" data-r="${esc(x.id)}"><span class="grow">${runChipHtml(x)}<small>${esc(x.runner || "")}${x.run_at ? `, starts ${esc(fmtDT(x.run_at))}` : ""}</small></span>${ic("right", "s")}</button>`).join("")
    : '<p class="callout info">No runs yet. Start run sends this task to a worker.</p>';
  box.innerHTML = `<p class="h3">Runs</p>${rows}`;
}
let planByTask = {};
function renderPlanCard(t) {
  const box = $("d-plan");
  if (!box) return;
  if (!t || !t.delegate || !t.spec_branch) { box.innerHTML = ""; return; }
  const st = planByTask[t.id] || { kind: "loading" };
  const b = planButtonState(t, activeRunFor(t.id), hubStatus.online !== false, st.kind === "bundle");
  const btn = b.show && st.kind !== "loading"
    ? `<button class="btn out wide sl" type="button" data-act="plan-gen" data-t="${esc(t.id)}" ${b.disabled ? "disabled" : ""}>${esc(b.label)}</button>${b.disabled ? '<p class="hint">Generating a plan needs the network.</p>' : ""}`
    : "";
  box.innerHTML = planCardHtml(st) + btn;
}
function loadPlanCard(t) {
  if (!t || !t.id || !t.delegate || !t.spec_branch) return;
  try { bridge("planBundle", t.id); } catch (e) { planByTask[t.id] = { kind: "offline" }; renderPlanCard(t); }
}
window.onPlanBundle = (res) => {
  if (!res || !res.task) return;
  planByTask[res.task] = planCardState(res);
  const t = tasks.find((x) => x.dir === openDir);
  if (t && t.id === res.task) renderPlanCard(t);
};
window.refreshPlanCard = () => { const t = tasks.find((x) => x.dir === openDir); if (t) renderPlanCard(t); };
function renderDetailBar(t) {
  const bar = $("d-bar");
  if (!bar) return;
  const r = activeRunFor(t.id);
  const online = hubStatus.online !== false;
  const kind = detailBarKind(t, r, online);
  if (kind === "none") {
    bar.innerHTML = '<div class="row"><button class="btn out wide sl" type="button" data-act="move">Move</button></div>';
  } else if (kind === "answer" || kind === "review" || kind === "open-run") {
    const label = kind === "review" ? "Review result" : kind === "answer" ? "Answer" : "Open the run";
    const act = kind === "answer" ? "answerfrom" : "openrun";
    bar.innerHTML = `<div class="row"><button class="btn fill wide sl" type="button" data-act="${act}" data-r="${esc(r.id)}">${label}</button></div>`;
  } else if (kind === "start-disabled") {
    bar.innerHTML = '<p class="hint" id="nn2">Start run needs the network. Moves still save offline.</p>'
      + '<div class="row"><button class="btn out sl" type="button" data-act="move">Move</button>'
      + `<button class="btn fill wide sl" type="button" disabled aria-describedby="nn2">${ic("play", "s")}Start run</button></div>`;
  } else {
    bar.innerHTML = '<p class="hint">You confirm before the run starts.</p>'
      + '<div class="row"><button class="btn out sl" type="button" data-act="move">Move</button>'
      + `<button class="btn fill wide sl" type="button" data-act="start" data-t="${esc(t.id)}">${ic("play", "s")}Start run</button></div>`;
  }
}
function openMoveSheet(t) {
  const chips = SECTIONS.filter((s) => s.id !== "inbox" && (!s.archived || s.id === t.section))
    .map((s) => `<button type="button" class="s-${esc(s.id)}" data-to="${esc(s.id)}" aria-pressed="${s.id === t.section}">${esc(s.chip)}</button>`).join("");
  openMSheet(`<h2 id="mv-h">Move to</h2><div class="chips" style="margin:12px 0 16px">${chips}</div><div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button></div>`, {
    onClick: (e) => {
      const b = e.target.closest("button[data-to]");
      if (!b) return;
      closeMSheet();
      change("section", b.dataset.to);
    },
  });
}
function openDetail(dir, push, cardEl) {
  const t = tasks.find((x) => x.dir === dir);
  if (!t) return;
  openDir = dir;
  const d = $("detail");
  applyAccent(hueFor(t.section || "working"));
  $("d-code").textContent = codeOf(t);
  $("d-title").textContent = t.name || "(untitled)";
  $("d-fields").innerHTML = FIELDS.filter((k) => t[k] !== null && t[k] !== undefined && t[k] !== "").map((k) => {
    let v = t[k];
    if (k === "remind" || k === "created" || k === "updated") v = fmtDT(v);
    else if (typeof v === "boolean") v = v ? "yes" : "no";
    return `<dt>${k.replace(/_/g, " ")}</dt><dd${k === "section" ? ' class="hue"' : ""}>${esc(v)}</dd>`;
  }).join("") + specMetaHtml(t);
  if (t.delegate) {
    const steps = pipeSteps(t.column);
    $("d-pipe").innerHTML = `<p class="h3" id="pl">Pipeline</p><ol class="pipe" aria-labelledby="pl">${steps.map((s) => `<li class="${s.state}"${s.state === "cur" ? ' aria-current="step"' : ""}><i></i>${esc(s.id)}</li>`).join("")}</ol>`;
  } else {
    $("d-pipe").innerHTML = "";
  }
  renderTaskRuns(t);
  planByTask[t.id] = undefined;
  renderPlanCard(t);
  loadPlanCard(t);
  $("d-body").innerHTML = md(t.body || "");
  if (t.id) {
    try { bridge("fetchBody", t.id); } catch (e) { /* no bridge */ }
    if (t.delegate) { try { bridge("taskRuns", t.id); } catch (e) { /* no bridge */ } }
  }
  $("d-edit").innerHTML = editHtml(t);
  renderDetailBar(t);
  $("d-scroll").scrollTop = 0;
  d.inert = false; d.setAttribute("aria-hidden", "false");
  $("board").inert = true; $("ft").inert = true;
  if (push !== false) history.pushState({ dir }, "");
  d.classList.remove("off", "enter");
  if (cardEl && !(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches)) {
    const r = cardEl.getBoundingClientRect();
    d.style.setProperty("--from-top", Math.max(0, r.top) + "px");
    d.style.setProperty("--from-h", Math.max(48, r.height) + "px");
    void d.offsetWidth;
    d.classList.add("enter");
  }
  $("d-back").focus({ preventScroll: true });
}
window.onTaskRuns = (r) => {
  if (!r || !r.ok || !Array.isArray(r.runs)) return;
  taskRunsByTask[r.task] = r.runs;
  const t = tasks.find((x) => x.dir === openDir);
  if (t && t.id === r.task) renderTaskRuns(t);
};
// Body arrives after the sheet opens: fresh from the hub, or the cached copy (null = not cached, offline).
window.onBody = (r) => {
  const t = tasks.find((x) => x.id === r.id);
  if (!t) return;
  if (r.body !== null && r.body !== undefined) t.body = r.body;
  if (openDir === t.dir) $("d-body").innerHTML = t.body ? md(t.body) : `<p class="empty">${r.fresh ? "" : "Body not cached. Connect to read it."}</p>`;
};
function closeDetail() {
  openDir = null;
  const d = $("detail");
  d.classList.add("off"); d.classList.remove("enter"); d.inert = true; d.setAttribute("aria-hidden", "true");
  $("board").inert = false; $("ft").inert = false;
  const cur = cols()[paneIdx >= 0 ? paneIdx : 0];
  if (currentView === "tasks" && cur) applyAccent(hueFor(cur.id));
  else if (currentView === "agents") applyAccent("agents");
}
const EDIT = [
  { key: "priority", label: "Priority", opts: ["high", "med", "low"], nullable: true },
  { key: "size", label: "Size", opts: ["15min", "1hr", "halfday"], nullable: true },
  { key: "profile", label: "Profile", opts: ["work", "personal"] },
  { key: "status", label: "Status", opts: ["active", "done", "closed", "dropped"] },
];
function editHtml(t) {
  return EDIT.map((e) => `<div class="e-row"><p>${e.label}</p><div class="chips" data-key="${e.key}">${e.opts.map((o) => `<button data-v="${o}" aria-pressed="${t[e.key] === o}">${o}</button>`).join("")}</div></div>`).join("");
}
// One field write + undo. Clearing is allowed only for nullable fields (tap the selected chip).
function change(key, val) {
  const t = tasks.find((x) => x.dir === openDir);
  if (!t || t[key] === val) return;
  const prev = t[key] === undefined || (key === "section" && t.inboxSec) ? null : t[key];
  const r = save(t.dir, key, val);
  if (!r.ok) return snack("Change failed: " + errText(r.error), null, true);
  tasks = tasks.map((x) => inboxMap(x.dir === t.dir ? r.task : x));
  syncSections();
  render();
  openDetail(t.dir, false);
  snack(key === "section" ? `Moved to ${SECTIONS.find((s) => s.id === val).chip}` : `${key} → ${val === null ? "none" : val}`, () => {
    const u = save(t.dir, key, prev);
    if (!u.ok) return snack("Undo failed: " + errText(u.error), null, true);
    tasks = tasks.map((x) => inboxMap(x.dir === t.dir ? u.task : x));
    syncSections();
    render();
    if (openDir === t.dir) openDetail(t.dir, false);
  });
}

let snackTimer;
function snack(text, undoOrOpts, isErr) {
  const s = $("snack");
  const opts = typeof undoOrOpts === "function" ? { actionLabel: "Undo", onAction: undoOrOpts, err: isErr } : (undoOrOpts || {});
  s.className = opts.err || isErr ? "err" : "";
  const actBtn = opts.actionLabel ? `<button type="button" data-act="snack-act">${esc(opts.actionLabel)}</button>` : "";
  s.innerHTML = `<span>${esc(text)}</span>${actBtn}`;
  s.hidden = false;
  s.onclick = (e) => { if (e.target.dataset.act === "snack-act" && opts.onAction) { s.hidden = true; opts.onAction(); } };
  clearTimeout(snackTimer);
  snackTimer = setTimeout(() => { s.hidden = true; }, opts.actionLabel ? 6000 : 4000);
}

/* capture (+): name + optional text -> outbox. Project and Delegate need the network, so they are grey offline. */
let capOpen = false, capClosing = false;
function openCapture() {
  if (capOpen || loading || loadError) return;
  capOpen = true;
  let online = true;
  try { online = JSON.parse(bridge("status")).online !== false; } catch (e) { /* no bridge */ }
  document.querySelectorAll("#cap-chips button").forEach((b) => { b.disabled = !online; b.title = online ? "" : "Needs network"; });
  $("cap-note").textContent = online ? "" : "Offline: saved on this phone, sent when you are back online.";
  history.pushState({ cap: true }, "");
  $("capture").inert = false; $("scrim").hidden = false;
  $("capture").classList.remove("off"); $("scrim").classList.remove("off");
  $("board").inert = true; $("ft").inert = true;
  fillCapSections();
  $("cap-prio").value = "";
  $("cap-name").focus();
}
// Section picker: live hub sections (not archived), default To-do. Falls back to the first one when there is no todo.
function fillCapSections() {
  const defs = SECTIONS.filter((d) => !d.archived);
  $("cap-section").innerHTML = defs.map((d) => `<option value="${esc(d.id)}">${esc(d.pivot)}</option>`).join("");
  $("cap-section").value = defs.some((d) => d.id === "todo") ? "todo" : (defs[0] ? defs[0].id : "");
}
function closeCapture() { if (capOpen && !capClosing) { capClosing = true; history.back(); } }
function hideCapture() {
  capOpen = false; capClosing = false;
  $("capture").classList.add("off"); $("scrim").classList.add("off"); $("capture").inert = true;
  setTimeout(() => { if (!capOpen && !msheetOpen && !mdlgOpen) $("scrim").hidden = true; }, 300);
  $("board").inert = false; $("ft").inert = false;
  ($("btn-add") || document.querySelector(".fabn"))?.focus({ preventScroll: true });
}
$("cap-cancel").addEventListener("click", closeCapture);
$("cap-chips").addEventListener("click", (e) => { if (e.target.closest("button") && !e.target.disabled) snack("Project and Delegate arrive in a later version"); });
$("cap-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const name = $("cap-name").value.trim();
  if (!name) return snack("Type a name first", null, true);
  let r;
  try { r = JSON.parse(bridge("createTask", name, $("cap-text").value, $("cap-section").value, $("cap-prio").value)); } catch (err) { r = { ok: false, error: err.message }; }
  if (!r.ok) return snack("Not saved: " + errText(r.error), null, true);
  $("cap-name").value = ""; $("cap-text").value = "";
  closeCapture();
  readTasks(); syncSections(); render();
  snack("Saved. It gets a code when it syncs.");
});

/* review sheet : conflicts and rejected ops. Words come from Terms; task text is escaped. ------------- */
let rvOpen = false, rvClosing = false, rvTask = null;
function rvItems() {
  try { const a = JSON.parse(bridge("reviewItems")); return Array.isArray(a) ? a : []; } catch (e) { return []; }
}
function rvItemHtml(it) {
  const t = T();
  const head = `<div class="rv-t">${esc(it.title)}</div><div class="rv-n">${esc(it.code || "pending code")} ${esc(it.name)}</div>`;
  let body = "";
  if (it.kind === "conflict") {
    body = `<dl><dt>${esc(t.yours)}</dt><dd>${esc(it.yours)}${it.yours_note ? ` <small>${esc(it.yours_note)}</small>` : ""}</dd><dt>${esc(t.hub)}</dt><dd>${esc(it.hub)}</dd></dl>`;
  } else {
    body = `<p class="rv-r"><span class="c-chip">${esc(it.chip)}</span> ${esc(it.reason || "")}</p>`;
    if (it.note) body += `<p class="rv-note">${esc(it.note)}</p>`;
  }
  if (it.dependents && it.dependents.length) {
    body += `<ul class="rv-dep">${it.dependents.map((d) => `<li>${esc(d.field)} \u2192 ${esc(d.new)}</li>`).join("")}</ul>`;
  }
  const btns = it.buttons.map((b) => `<button data-op="${esc(it.id)}" data-act="${esc(b.act)}"${b.primary ? ' class="primary"' : ""}>${esc(b.label)}</button>`).join("");
  return `<li class="rv-item">${head}${body}<div class="rv-b">${btns}</div></li>`;
}
function renderReview() {
  let items = rvItems();
  if (rvTask) items = items.filter((i) => i.task === rvTask);
  $("rv-list").innerHTML = items.map(rvItemHtml).join("");
  if (!items.length && rvOpen) closeReview();
}
function openReview(task) {
  if (rvOpen || loading || loadError) return;
  rvOpen = true; rvTask = task || null;
  history.pushState({ rv: true }, "");
  renderReview();
  if (!rvOpen) return;
  $("review").inert = false; $("scrim").hidden = false;
  $("review").classList.remove("off"); $("scrim").classList.remove("off");
  $("board").inert = true; $("ft").inert = true;
}
function closeReview() { if (rvOpen && !rvClosing) { rvClosing = true; history.back(); } }
function hideReview() {
  rvOpen = false; rvClosing = false; rvTask = null;
  $("review").classList.add("off"); $("scrim").classList.add("off"); $("review").inert = true;
  setTimeout(() => { if (!rvOpen && !capOpen && !msheetOpen && !mdlgOpen) $("scrim").hidden = true; }, 300);
  $("board").inert = false; $("ft").inert = false;
}
$("rv-list").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-op]");
  if (!b || b.disabled) return;
  b.disabled = true;
  try { bridge("resolve", b.dataset.op, b.dataset.act); } catch (err) { b.disabled = false; }
});
$("rv-close").addEventListener("click", closeReview);
window.onResolve = (r) => {
  if (r && !r.ok) snack("Not done: " + errText(r.error), null, true);
  readTasks(); syncSections(); render();
  if (rvOpen) renderReview();
};

/* devices view: read-only list + "revoke this device". Names come from the hub: escaped. ------------- */
let devOpen = false, devClosing = false;
const DEV_ERR = { offline: "Hub not reachable.", unauthorized: "Token rejected.", not_paired: "Pair this device first.", upgrade_required: "Update the app." };
function devWhen(ms) { return ms ? fmtDT(+ms) : "never"; }
function devicesHtml(list) {
  if (!list.length) return '<li class="dv-empty">No devices.</li>';
  return list.map((d) => `<li class="dv-item${d.revoked_at ? " off" : ""}"><div class="dv-t">${esc(d.name)}${d.revoked_at ? ' <em class="sr-new">revoked</em>' : ""}</div><div class="dv-n">${esc(d.scope)} \u00b7 last seen ${esc(devWhen(d.last_seen))}${d.client_version ? " \u00b7 " + esc(d.client_version) : ""}</div></li>`).join("");
}
window.onDevices = (r) => {
  $("dv-list").innerHTML = r && r.ok && Array.isArray(r.devices) ? devicesHtml(r.devices) : `<li class="dv-empty">${esc(DEV_ERR[r && r.error] || "Could not load devices.")}</li>`;
};
function openDevices() {
  if (devOpen || loading || loadError) return;
  devOpen = true;
  history.pushState({ dev: true }, "");
  $("dv-list").innerHTML = '<li class="dv-empty">Loading</li>';
  $("dv-confirm").hidden = true; $("dv-offline").hidden = true; $("dv-revoke").hidden = false;
  try { bridge("devices"); } catch (e) { window.onDevices({ ok: false, error: "offline" }); }
  $("devices").inert = false; $("scrim").hidden = false;
  $("devices").classList.remove("off"); $("scrim").classList.remove("off");
  $("board").inert = true; $("ft").inert = true;
}
function closeDevices() { if (devOpen && !devClosing) { devClosing = true; history.back(); } }
function hideDevices() {
  devOpen = false; devClosing = false;
  $("devices").classList.add("off"); $("scrim").classList.add("off"); $("devices").inert = true;
  setTimeout(() => { if (!devOpen && !rvOpen && !capOpen && !msheetOpen && !mdlgOpen) $("scrim").hidden = true; }, 300);
  $("board").inert = false; $("ft").inert = false;
}
$("btn-devices")?.addEventListener("click", openDevices);
$("dv-close").addEventListener("click", closeDevices);
$("dv-pair").addEventListener("click", () => {
  closeDevices();
  try { bridge("openPair"); } catch (e) { /* no bridge */ }
});
// Revoking cannot be undone: ask once, then call the hub.
$("dv-revoke").addEventListener("click", () => { $("dv-revoke").hidden = true; $("dv-confirm").hidden = false; $("dv-yes").focus(); });
$("dv-no").addEventListener("click", () => { $("dv-confirm").hidden = true; $("dv-revoke").hidden = false; $("dv-revoke").focus(); });
$("dv-yes").addEventListener("click", () => {
  $("dv-yes").disabled = true;
  try { bridge("revokeSelf"); } catch (e) { window.onRevoked({ ok: false, error: "offline" }); }
});
$("dv-off-cancel").addEventListener("click", () => { $("dv-offline").hidden = true; $("dv-revoke").focus(); });
$("dv-local").addEventListener("click", () => {
  $("dv-local").disabled = true;
  try { bridge("unpairLocal"); } catch (e) { window.onRevoked({ ok: true, local: true }); }
});
window.onRevoked = (r) => {
  $("dv-yes").disabled = false;
  $("dv-local").disabled = false;
  if (!r || !r.ok) {
    $("dv-confirm").hidden = true;
    $("dv-revoke").hidden = false;
    if (r && r.error === "offline") {
      $("dv-offline").hidden = false;
      $("dv-local").focus();
      return;
    }
    snack("Not revoked: " + (DEV_ERR[r && r.error] || (r && r.error) || "failed"), null, true);
    return;
  }
  $("dv-offline").hidden = true;
  closeDevices();
  readTasks(); render(); // token gone: the board shows "Pair with hub"
  try { bridge("openPair"); } catch (e) { /* no bridge */ }
};

/* markdown (read-only subset, escape-first, links shown as text) ----------------- */
function inline(src) {
  const codes = [];
  let s = src.replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
  s = esc(s)
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/\*\*([^*]+)\*\*|__([^_]+)__/g, (_, a, b) => `<strong>${a || b}</strong>`)
    .replace(/(^|[^*\w])\*([^*\s][^*]*)\*(?!\*)/g, "$1<em>$2</em>")
    .replace(/(^|[^_\w])_([^_\s][^_]*)_(?![_\w])/g, "$1<em>$2</em>")
    .replace(/~~([^~]+)~~/g, "<s>$1</s>");
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${esc(codes[+i])}</code>`);
}
function md(src) {
  const L = src.replace(/\r\n?/g, "\n").split("\n");
  let i = 0, out = "";
  const isBlock = (l) => /^(#{1,4}\s|```|>|\s*([-*+]|\d+\.)\s|(-{3,}|\*{3,})\s*$)/.test(l);
  while (i < L.length) {
    const l = L[i];
    if (!l.trim()) { i++; continue; }
    if (l.startsWith("```")) {
      const code = [];
      for (i++; i < L.length && !L[i].startsWith("```"); i++) code.push(L[i]);
      i++;
      out += `<pre><code>${esc(code.join("\n"))}</code></pre>`;
    } else if (/^#{1,4}\s/.test(l)) {
      const n = /^#+/.exec(l)[0].length;
      out += `<h${n}>${inline(l.replace(/^#+\s+/, ""))}</h${n}>`; i++;
    } else if (/^(-{3,}|\*{3,})\s*$/.test(l)) { out += "<hr>"; i++; }
    else if (l.startsWith(">")) {
      const q = [];
      for (; i < L.length && L[i].startsWith(">"); i++) q.push(L[i].replace(/^>\s?/, ""));
      out += `<blockquote>${md(q.join("\n"))}</blockquote>`;
    } else if (l.includes("|") && /^\s*\|?\s*:?-{2,}/.test(L[i + 1] || "")) {
      const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const head = cells(l); i += 2;
      let rows = "";
      for (; i < L.length && L[i].includes("|") && L[i].trim(); i++) rows += `<tr>${cells(L[i]).map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`;
      out += `<div class="tbl"><table><thead><tr>${head.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`;
    } else if (/^\s*([-*+]|\d+\.)\s/.test(l)) {
      const stack = [];
      for (; i < L.length; i++) {
        const m = /^(\s*)([-*+]|\d+\.)\s+(.*)/.exec(L[i]);
        if (!m) break;
        const lvl = Math.floor(m[1].replace(/\t/g, "  ").length / 2), tag = /\d/.test(m[2]) ? "ol" : "ul";
        while (stack.length > lvl + 1) out += `</li></${stack.pop()}>`;
        if (stack.length === lvl + 1) out += "</li>";
        while (stack.length < lvl + 1) { out += `<${tag}>`; stack.push(tag); }
        const tk = /^\[( |x|X)\]\s+(.*)/.exec(m[3]);
        out += tk ? `<li class="task${tk[1] === " " ? "" : " done"}">${inline(tk[2])}` : `<li>${inline(m[3])}`;
      }
      while (stack.length) out += `</li></${stack.pop()}>`;
    } else {
      const p = [l];
      for (i++; i < L.length && L[i].trim() && !isBlock(L[i]); i++) p.push(L[i]);
      out += `<p>${inline(p.join(" "))}</p>`;
    }
  }
  return out;
}

/* events --------------------------------------------------------------------- */
$("pager").addEventListener("scroll", () => requestAnimationFrame(() => syncPivot(false)), { passive: true });
let lpTimer = null, lpFired = false;
const navTasks = $("nav-tasks");
if (navTasks) {
  navTasks.addEventListener("pointerdown", () => {
    lpFired = false;
    clearTimeout(lpTimer);
    lpTimer = setTimeout(() => {
      lpFired = true;
      markHint();
      try { bridge("haptic"); } catch (e) { /* no bridge */ }
      openSections(navTasks);
    }, 500);
  });
  ["pointerup", "pointerleave", "pointercancel"].forEach((ev) => navTasks.addEventListener(ev, () => {
    clearTimeout(lpTimer);
    if (lpFired) setTimeout(() => { lpFired = false; }, 60);
  }));
  navTasks.addEventListener("contextmenu", (e) => e.preventDefault());
}
$("ft").addEventListener("click", (e) => {
  if (lpFired) { lpFired = false; return; }
  markHint();
  const fab = e.target.closest(".fabn");
  if (fab) return openCapture();
  const ni = e.target.closest(".ni");
  if (!ni) return;
  const to = ni.dataset.to;
  if (to === currentView) {
    const sc = currentView === "tasks" ? $("pager").children[paneIdx] : $("v-" + currentView);
    const rm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (sc) sc.scrollTo({ top: 0, behavior: rm ? "auto" : "smooth" });
    $("sr-live").textContent = "Back to the top.";
    return;
  }
  setView(to);
});
$("s-back").addEventListener("click", () => setView("tasks"));
$("s-results").addEventListener("click", (e) => {
  const actEl = e.target.closest("[data-act]");
  if (actEl) {
    const a = actEl.dataset.act;
    if (a === "start" && window.startRunForTask) return window.startRunForTask(actEl.dataset.t);
    if (a === "openrun" && window.openRunScreen) return window.openRunScreen(actEl.dataset.r, false);
    if (a === "answerfrom" && window.openRunScreen) return window.openRunScreen(actEl.dataset.r, true);
  }
  const c = e.target.closest(".c-open");
  if (c && c.dataset.flag) return openReview(c.dataset.dir);
  if (c) return openDetail(c.dataset.dir, true, c.closest(".card"));
});
$("v-agents").addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (!b) return;
  const a = b.dataset.act;
  if (a === "go-tasks") return setView("tasks");
  if (a === "sync") return syncNow();
  if (a === "menu") return setMenu($("menu").hidden);
  if (a === "openrun" && window.openRunScreen) return window.openRunScreen(b.dataset.r, false);
  if (a === "answerfrom" && window.openRunScreen) return window.openRunScreen(b.dataset.r, true);
});
$("msheet").addEventListener("click", (e) => {
  if (e.target.closest("[data-msclose]")) return closeMSheet();
  if (msheetOnClick) msheetOnClick(e);
});
$("msheet").addEventListener("input", (e) => { if (msheetOnInput) msheetOnInput(e); });
$("msheet").addEventListener("change", (e) => { if (msheetOnChange) msheetOnChange(e); });
$("mdlg").addEventListener("click", (e) => {
  const b = e.target.closest("[data-dlg]");
  if (!b) return;
  if (b.dataset.dlg === "cancel") return closeDlg();
  if (mdlgOnClick) mdlgOnClick(e);
});
$("scrim").addEventListener("click", () => { if (mdlgOpen) closeDlg(); else if (msheetOpen) closeMSheet(); else { closeCapture(); closeReview(); closeDevices(); } });
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { if (mdlgOpen) closeDlg(); else if (msheetOpen) closeMSheet(); return; }
  if (e.key === "Tab" && (mdlgOpen || msheetOpen)) {
    const m = mdlgOpen ? $("mdlg") : $("msheet");
    const f = [...m.querySelectorAll('button:not([disabled]), input, textarea, summary, a[href], [tabindex="-1"]')];
    if (!f.length) return;
    const i = f.indexOf(document.activeElement);
    if (e.shiftKey && i <= 0) { e.preventDefault(); f[f.length - 1].focus(); }
    else if (!e.shiftKey && i === f.length - 1) { e.preventDefault(); f[0].focus(); }
  }
});
function setMenu(open) {
  $("menu").hidden = !open;
  $("mscrim").hidden = !open;
  $("menu-btn").setAttribute("aria-expanded", String(open));
  if (open) $("menu").querySelector("button")?.focus();
}
$("menu-btn").addEventListener("click", () => setMenu($("menu").hidden));
$("mscrim").addEventListener("click", () => setMenu(false));
$("menu").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-mact]");
  if (!b) return;
  setMenu(false);
  const a = b.dataset.mact;
  if (a === "boardsheet") openSections($("menu-btn"));
  else if (a === "sync") syncNow();
  else if (a === "review") openReview();
  else if (a === "devices") openDevices();
});
$("sync-chip").addEventListener("click", () => syncNow());
$("pager").addEventListener("click", (e) => {
  const actEl = e.target.closest("[data-act]");
  if (actEl) {
    const a = actEl.dataset.act;
    if (a === "pair") return bridge("openPair");
    if (a === "review") return openReview();
    if (a === "retry-now") return syncNow();
    if (a === "old-send" || a === "old-discard") { try { bridge("resolveOld", a === "old-send" ? "send" : "discard"); } catch (err) { /* no bridge */ } return; }
    if (a === "boardsheet") return openSections(actEl);
    if (a === "newtask") return openCapture();
    if (a === "start" && window.startRunForTask) return window.startRunForTask(actEl.dataset.t);
    if (a === "openrun" && window.openRunScreen) return window.openRunScreen(actEl.dataset.r, false);
    if (a === "answerfrom" && window.openRunScreen) return window.openRunScreen(actEl.dataset.r, true);
  }
  const c = e.target.closest(".c-open");
  if (c && c.dataset.flag) return openReview(c.dataset.dir);
  if (c) return openDetail(c.dataset.dir, true, c.closest(".card"));
});
$("d-runs").addEventListener("click", (e) => {
  const b = e.target.closest("[data-act='openrun']");
  if (b && window.openRunScreen) window.openRunScreen(b.dataset.r, false);
});
$("d-plan").addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (!b || b.disabled) return;
  const t = tasks.find((x) => x.dir === openDir);
  if (!t) return;
  if (b.dataset.act === "plan-retry") { planByTask[t.id] = undefined; renderPlanCard(t); return loadPlanCard(t); }
  if (b.dataset.act === "plan-gen" && window.openPlanSheet) return window.openPlanSheet(t.id, (planByTask[t.id] || {}).kind === "bundle");
});
$("d-bar").addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (!b || b.disabled) return;
  const a = b.dataset.act;
  const t = tasks.find((x) => x.dir === openDir);
  if (a === "move" && t) return openMoveSheet(t);
  if (a === "start" && window.startRunForTask) return window.startRunForTask(b.dataset.t);
  if (a === "openrun" && window.openRunScreen) return window.openRunScreen(b.dataset.r, false);
  if (a === "answerfrom" && window.openRunScreen) return window.openRunScreen(b.dataset.r, true);
});
$("d-edit").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const key = b.parentElement.dataset.key, cur = b.getAttribute("aria-pressed") === "true";
  if (cur && !EDIT.find((x) => x.key === key).nullable) return;
  change(key, cur ? null : b.dataset.v);
});
$("d-back").addEventListener("click", () => history.back());
// Back order: sheet, then detail, then exit.
window.addEventListener("popstate", () => {
  if (mdlgOpen) hideDlg();
  else if (msheetOpen) hideMSheet();
  else if (devOpen) hideDevices();
  else if (rvOpen) hideReview();
  else if (capOpen) hideCapture();
  else if (window.__runOpen) { if (window.hideRunScreen) window.hideRunScreen(); }
  else if (openDir) closeDetail();
});
// Online the hub's full-text search adds matches the cache cannot see (bodies not cached). Offline the cache answers alone.
let hubHits = new Set(), hubQ = "", searchTimer;
window.onHubSearch = (r) => {
  if (r.q.trim() !== query.trim() || r.source !== "hub") return;
  hubHits = new Set(r.ids); hubQ = r.q.trim();
  renderSearch();
};
$("sq").addEventListener("input", () => {
  query = $("sq").value;
  if (query.trim() !== hubQ) hubHits = new Set();
  clearTimeout(searchTimer);
  if (query.trim()) searchTimer = setTimeout(() => { try { bridge("search", query.trim()); } catch (e) { /* no bridge */ } }, 300);
  renderSearch();
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) { if (!openDir) load(true); else syncNow(); } });
window.addEventListener("resize", () => syncPivot(true));

/* boot ------------------------------------------------------------------------ */
$("detail").hidden = false;
$("detail").classList.add("off");
$("detail").inert = true;
$("msheet").inert = true;
$("mdlg").inert = true;
$("capture").hidden = false;
$("capture").inert = true;
$("review").hidden = false;
$("review").inert = true;
$("devices").hidden = false;
$("devices").inert = true;
migratePins(window.localStorage);
render();
updateHint();
load(true);
