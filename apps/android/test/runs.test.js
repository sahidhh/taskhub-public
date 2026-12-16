"use strict";
// Pure run/v4 UI helpers from app.js (between the pure markers); no DOM, no deps. Run: node --test "test/*.test.js"
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function loadPure() {
  const src = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "app.js"), "utf8");
  const block = src.slice(src.indexOf("/* pure:start */"), src.indexOf("/* pure:end */"));
  return vm.runInNewContext(`${block}; ({
    accVars, hueFor,
    countLine: typeof countLine !== "undefined" ? countLine : undefined,
    cardReadHtml: typeof cardReadHtml !== "undefined" ? cardReadHtml : undefined,
    navLabel: typeof navLabel !== "undefined" ? navLabel : undefined,
    hintState: typeof hintState !== "undefined" ? hintState : undefined,
    sectionRows: typeof sectionRows !== "undefined" ? sectionRows : undefined,
    pipeSteps: typeof pipeSteps !== "undefined" ? pipeSteps : undefined,
    detailBarKind: typeof detailBarKind !== "undefined" ? detailBarKind : undefined,
    slugOf: typeof slugOf !== "undefined" ? slugOf : undefined,
    branchOf: typeof branchOf !== "undefined" ? branchOf : undefined,
    startAtIso: typeof startAtIso !== "undefined" ? startAtIso : undefined,
    runnerChoices: typeof runnerChoices !== "undefined" ? runnerChoices : undefined,
    readyReasonText: typeof readyReasonText !== "undefined" ? readyReasonText : undefined,
    startErrorView: typeof startErrorView !== "undefined" ? startErrorView : undefined,
    needCount: typeof needCount !== "undefined" ? needCount : undefined,
    runGroups: typeof runGroups !== "undefined" ? runGroups : undefined,
    runSubLine: typeof runSubLine !== "undefined" ? runSubLine : undefined,
    isStale: typeof isStale !== "undefined" ? isStale : undefined,
    attemptText: typeof attemptText !== "undefined" ? attemptText : undefined,
    gateOf: typeof gateOf !== "undefined" ? gateOf : undefined,
    lastQuestion: typeof lastQuestion !== "undefined" ? lastQuestion : undefined,
    byteCount: typeof byteCount !== "undefined" ? byteCount : undefined,
    canSendAnswer: typeof canSendAnswer !== "undefined" ? canSendAnswer : undefined,
    approveText: typeof approveText !== "undefined" ? approveText : undefined,
    stopAllowed: typeof stopAllowed !== "undefined" ? stopAllowed : undefined,
    undoPlan: typeof undoPlan !== "undefined" ? undoPlan : undefined,
    canReject: typeof canReject !== "undefined" ? canReject : undefined,
    migratePins: typeof migratePins !== "undefined" ? migratePins : undefined,
    runChipHtml: typeof runChipHtml !== "undefined" ? runChipHtml : undefined,
    runRecoveryState: typeof runRecoveryState !== "undefined" ? runRecoveryState : undefined,
    canSendResume: typeof canSendResume !== "undefined" ? canSendResume : undefined,
    canSendSplit: typeof canSendSplit !== "undefined" ? canSendSplit : undefined,
    isRecoveryPhase: typeof isRecoveryPhase !== "undefined" ? isRecoveryPhase : undefined,
    baseBranchOf: typeof baseBranchOf !== "undefined" ? baseBranchOf : undefined,
    planButtonState: typeof planButtonState !== "undefined" ? planButtonState : undefined,
    planTierOptions: typeof planTierOptions !== "undefined" ? planTierOptions : undefined,
    planCardState: typeof planCardState !== "undefined" ? planCardState : undefined,
    planCardHtml: typeof planCardHtml !== "undefined" ? planCardHtml : undefined,
    planSheetHtml: typeof planSheetHtml !== "undefined" ? planSheetHtml : undefined,
    planGenErrorText: typeof planGenErrorText !== "undefined" ? planGenErrorText : undefined,
    planRunJustDone: typeof planRunJustDone !== "undefined" ? planRunJustDone : undefined,
    specMetaHtml: typeof specMetaHtml !== "undefined" ? specMetaHtml : undefined
  })`, {});
}

test("RUN-01: accVars and hueFor", () => {
  const f = loadPure();
  const light = f.accVars("working", false);
  assert.strictEqual(light["--acc"], "#197088");
  assert.strictEqual(light["--hero"], "#E5F1FD");
  assert.strictEqual(light["--on-acc"], "#fff");

  const dark = f.accVars("working", true);
  assert.strictEqual(dark["--acc"], "#2CC4EE");
  assert.strictEqual(dark["--hero"], "#182E3A");
  assert.strictEqual(dark["--on-acc"], "#141218");

  assert.strictEqual(f.accVars("unknown-section", false)["--acc"], "#6750A4");
  assert.strictEqual(f.hueFor("idea"), "ideas");
  assert.strictEqual(f.hueFor("working"), "working");
  assert.strictEqual(f.hueFor("backlog"), "none");
  assert.strictEqual(f.hueFor("high"), "high");
});

test("RUN-02: countLine and cardReadHtml", () => {
  const f = loadPure();
  assert.strictEqual(f.countLine(3, 1, "work"), "3 tasks, <b>1 overdue</b>. Work only.");
  assert.strictEqual(f.countLine(1, 0, "all"), "1 task.");
  assert.strictEqual(f.countLine(0, 0, "personal"), "0 tasks. Personal only.");

  const html = f.cardReadHtml(
    { code: "#180", name: "Fuzzy search", priority: "high", delegate: true, column: "ready" },
    { state: "needs-input" },
    { t: "2d overdue", c: "over" },
    '<span class="chip st-needs-input">needs input</span>'
  );
  assert.ok(html.includes('<span class="c-code">#180</span>'));
  assert.ok(html.includes('<span class="vh">, run </span>'));
  assert.ok(html.includes('<span class="vh">, </span><span class="c-title">Fuzzy search</span>'));
  assert.ok(html.includes('<span class="vh">, priority </span><span class="p-high">high</span>'));
  assert.ok(html.includes('<span class="vh">, </span><span class="over">2d overdue</span>'));
});

test("RUN-03: navLabel", () => {
  const f = loadPure();
  assert.strictEqual(f.navLabel("tasks", "tasks", "Working", 0), "Tasks, Working");
  assert.strictEqual(f.navLabel("tasks", "agents", "Working", 0), "Tasks");
  assert.strictEqual(f.navLabel("agents", "tasks", "Working", 2), "Agents, 2 need you");
  assert.strictEqual(f.navLabel("agents", "agents", "Working", 0), "Agents");
  assert.strictEqual(f.navLabel("search", "tasks", "Working", 0), "Search");
});

test("RUN-04: hintState and sectionRows", () => {
  const f = loadPure();
  assert.strictEqual(f.hintState(null, 0, 1000), true);
  assert.strictEqual(f.hintState("1", 0, 1000), false);
  assert.strictEqual(f.hintState(null, 1000, 6999), true);
  assert.strictEqual(f.hintState(null, 1000, 7000), false);

  const defs = [{ id: "working", pivot: "Working" }, { id: "todo", pivot: "To-do" }, { id: "idea", pivot: "Ideas" }];
  const tasks = [
    { status: "active", section: "working", profile: "work" },
    { status: "active", section: "working", profile: "personal" },
    { status: "active", section: "todo", profile: "personal" },
    { status: "done", section: "idea", profile: "work" },
  ];
  const rows = f.sectionRows(tasks, "work", defs);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(rows.map((r) => [r.id, r.count]))), [["working", 1], ["todo", 0]]);
});

test("RUN-07: pipeSteps and detailBarKind", () => {
  const f = loadPure();
  const steps = f.pipeSteps("ready");
  assert.strictEqual(steps.length, 7);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(steps.map((s) => [s.id, s.state]))), [
    ["idea", "done"], ["spec", "done"], ["plan", "done"], ["ready", "cur"], ["run", ""], ["review", ""], ["done", ""],
  ]);

  assert.strictEqual(f.detailBarKind({ delegate: false }, null, true), "none");
  assert.strictEqual(f.detailBarKind({ delegate: true }, { state: "needs-input" }, true), "answer");
  assert.strictEqual(f.detailBarKind({ delegate: true }, { state: "review" }, true), "review");
  assert.strictEqual(f.detailBarKind({ delegate: true }, { state: "running" }, true), "open-run");
  assert.strictEqual(f.detailBarKind({ delegate: true }, null, true), "start");
  assert.strictEqual(f.detailBarKind({ delegate: true }, null, false), "start-disabled");
});

test("RUN-08: slugOf, branchOf, startAtIso, runnerChoices, readyReasonText, startErrorView", () => {
  const f = loadPure();
  assert.strictEqual(f.slugOf("demo search: add fuzzy match"), "demo-search-add-fuzzy-match");
  assert.strictEqual(f.slugOf("!!!"), "untitled");
  assert.strictEqual(f.branchOf("#180", "demo search: add fuzzy match"), "impl/180-demo-search-add-fuzzy-match");

  const now = new Date(2026, 10, 22, 10, 0, 0).getTime(); // 10:00 local
  const night = f.startAtIso("night", now, "");
  assert.strictEqual(night.ok, true);
  assert.ok(night.iso.endsWith("Z"));
  assert.strictEqual(new Date(night.iso).getHours(), 2);
  assert.strictEqual(new Date(night.iso).getDate(), 23);

  const past = f.startAtIso("pick", now, "2026-11-22T09:00");
  assert.strictEqual(past.ok, false);

  const rc = f.runnerChoices({ default_runner: "alpha", runners: ["beta", "alpha"] }, {});
  assert.deepStrictEqual(JSON.parse(JSON.stringify(rc)), [
    { name: "beta", isDefault: false },
    { name: "alpha", isDefault: true },
  ]);
  // No runner_config on the hub -> the default runner list, default flagged.
  const names = (r) => JSON.parse(JSON.stringify(r)).map((c) => c.name);
  assert.deepStrictEqual(names(f.runnerChoices({ runners: [] }, { runner: "default" })), ["default"]);
  assert.strictEqual(f.runnerChoices({ runners: [] }, { runner: "other" }).find((c) => c.isDefault).name, "other");
  assert.deepStrictEqual(names(f.runnerChoices(null, {})), ["default"]);
  assert.deepStrictEqual(names(f.runnerChoices({ runners: [], default_runner: "claude-step" }, {})), ["claude-step", "default"]);

  assert.deepStrictEqual(JSON.parse(JSON.stringify(f.readyReasonText("no_done_when"))), ["No done-when", "Write what done means in Done when."]);
  assert.strictEqual(f.readyReasonText("unknown_xyz")[0], "unknown_xyz");

  assert.strictEqual(f.startErrorView({ error: "not_ready", reasons: ["no_plan"] }, null).kind, "not_ready");
  assert.strictEqual(f.startErrorView({ error: "conflict" }, { id: "R1" }).title, "This task already has a run");
  assert.strictEqual(f.startErrorView({ error: "conflict" }, null).title, "Run did not start");
  assert.strictEqual(f.startErrorView({ error: "unauthorized" }, null).title, "Token rejected");
  assert.strictEqual(f.startErrorView({ error: "offline" }, null).retry, true);
  assert.strictEqual(f.startErrorView({ error: "rejected" }, null).title, "The task has no code yet");
  assert.strictEqual(f.startErrorView({ error: "rejected", message: "The task has no code yet. Wait for the hub to assign it." }, null).title, "The task has no code yet");
  const onboardErr = f.startErrorView({ error: "rejected", message: 'Project "demo-project" is not onboarded on any worker.' }, null);
  assert.strictEqual(onboardErr.title, "Run did not start");
  assert.ok(onboardErr.fix.includes("not onboarded"));
});

test("RUN-09: needCount, runGroups, runSubLine", () => {
  const f = loadPure();
  const runs = [
    { id: "1", state: "review" },
    { id: "2", state: "needs-input" },
    { id: "3", state: "running", worker: "vps", beat_at: 1000 },
    { id: "4", state: "queued" },
    ...Array.from({ length: 25 }, (_, i) => ({ id: "e" + i, state: "done", ended_at: 1000 })),
  ];
  assert.strictEqual(f.needCount(runs), 2);
  const g = f.runGroups(runs);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(g.map((x) => x.id))), ["needs", "running", "queued", "ended"]);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(g[0].runs.map((r) => r.state))), ["needs-input", "review"]);
  assert.strictEqual(g[3].runs.length, 20);
  assert.strictEqual(f.runSubLine({ state: "review" }, 5000), "Result ready for review");
  assert.strictEqual(f.runSubLine({ state: "review", reason: "too big, split: 875 changed lines is over 800" }, 5000), "too big, split: 875 changed lines is over 800");
  assert.strictEqual(f.runSubLine({ state: "needs-input" }, 5000), "Waiting for your answer");
  const longSub = f.runSubLine({ state: "failed", ended_at: 1000, reason: "x".repeat(300) }, 5000);
  assert.ok(longSub.endsWith("\u2026"), "Expected clamped runSubLine to end with ellipsis");
  assert.ok(longSub.length <= 150, `Expected clamped runSubLine <= 150 chars, got ${longSub.length}`);
});

test("RUN-10: isStale, attemptText, gateOf, lastQuestion", () => {
  const f = loadPure();
  assert.strictEqual(f.isStale({ state: "running", progress_at: 1000, stale_min: 10 }, 1000 + 10 * 60000), false);
  assert.strictEqual(f.isStale({ state: "running", progress_at: 1000, stale_min: 10 }, 1000 + 10 * 60000 + 1), true);
  assert.strictEqual(f.isStale({ state: "queued", progress_at: 1000, stale_min: 10 }, 99999999), false);

  assert.strictEqual(f.attemptText(1, 0), "");
  assert.strictEqual(f.attemptText(2, 1), "Attempt 2. The worker dropped it once (3 allowed).");
  assert.strictEqual(f.attemptText(3, 2), "Attempt 3. The worker dropped it 2 times (3 allowed).");

  const evGate = [{ kind: "question", text: 'Gate G3 before S2: apply migration on drill. Answer "approve S2" to run it, or anything else to stop.' }];
  assert.deepStrictEqual(JSON.parse(JSON.stringify(f.gateOf(evGate))), { g: "G3", n: 2, t: "apply migration on drill" });
  const evRealGate = [{ kind: "gate", text: 'Gate G3 before S1: DB migration "x". Answer "approve S1" to run it, or anything else to stop.' }];
  assert.deepStrictEqual(JSON.parse(JSON.stringify(f.gateOf(evRealGate))), { g: "G3", n: 1, t: 'DB migration "x"' });
  assert.strictEqual(f.lastQuestion(evRealGate), evRealGate[0].text);
  const evQ = [{ kind: "question", text: "Which token scope?" }];
  assert.strictEqual(f.gateOf(evQ), null);
  assert.strictEqual(f.lastQuestion(evQ), "Which token scope?");
});

test("RUN-11: byteCount, canSendAnswer, approveText, stopAllowed", () => {
  const f = loadPure();
  assert.strictEqual(f.byteCount("é"), 2);
  assert.strictEqual(f.canSendAnswer("   "), false);
  assert.strictEqual(f.canSendAnswer("é".repeat(1024)), true);
  assert.strictEqual(f.canSendAnswer("é".repeat(1024) + "a"), false);
  assert.strictEqual(f.approveText(2), "approve S2");
  assert.strictEqual(f.stopAllowed("approve S2"), false);
  assert.strictEqual(f.stopAllowed("  approve s12 "), false);
  assert.strictEqual(f.stopAllowed("wrong migration"), true);
});

test("RUN-12: undoPlan and canReject", () => {
  const f = loadPure();
  assert.strictEqual(f.undoPlan("queued"), "cancel");
  assert.strictEqual(f.undoPlan("running"), "open");
  assert.strictEqual(f.canReject(""), false);
  assert.strictEqual(f.canReject("x".repeat(2000)), true);
  assert.strictEqual(f.canReject("x".repeat(2001)), false);
});

test("RUN-13: migratePins removes taskhub.pins safely", () => {
  const f = loadPure();
  assert.doesNotThrow(() => f.migratePins(null));
  assert.doesNotThrow(() => f.migratePins({ removeItem() { throw new Error("boom"); } }));
  const map = new Map([["taskhub.pins", '["working","todo"]']]);
  f.migratePins({ removeItem(k) { map.delete(k); } });
  assert.strictEqual(map.has("taskhub.pins"), false);
});

test("RUN-14: app.css has no :hover outside @media (hover:hover)", () => {
  const css = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "app.css"), "utf8");
  const stripped = css.replace(/@media\s*\(\s*hover\s*:\s*hover\s*\)\s*\{[\s\S]*?\}\s*\}/g, "");
  assert.strictEqual(/:hover\b/.test(stripped), false, "Found :hover outside @media (hover:hover)");
  assert.ok(/\.c-sub\s*\{[^}]*-webkit-line-clamp:\s*2/.test(css), "Missing 2-line clamp on .c-sub");
  assert.ok(/\.callout\s*\{[^}]*overflow-wrap:\s*anywhere/.test(css), "Missing overflow-wrap: anywhere on .callout");
  assert.ok(/#v-agents\s*>\s*\.ab\s*\{[^}]*position:\s*sticky/.test(css), "Missing sticky header on #v-agents > .ab");
});

test("RUN-14: app.js has no dead pin/loader symbols and defines core runtime functions", () => {
  const appJs = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "app.js"), "utf8");
  for (const dead of ["hasMore", "pinned", "MORE_ICON", "sheetOpen", "PIN_ICON", "startLoader", "stopLoader", "buildPill"]) {
    assert.strictEqual(new RegExp(`\\b${dead}\\b`).test(appJs), false, `Dead symbol still present: ${dead}`);
  }
  for (const live of ["function readTasks", "function syncNow", "function updateSyncChip", "const IC =", "const ic =", "pager.innerHTML ="]) {
    assert.strictEqual(appJs.includes(live), true, `Missing required symbol: ${live}`);
  }
});

test("RUN-15: runRecoveryState classifies all 5 recovery kinds + other and probe fixtures", () => {
  const f = loadPure();
  assert.strictEqual(f.runRecoveryState({ state: "queued", phase: "merge_close" }, [{ n: 1, state: "completed", commit: "abc" }]).kind, "in-flight");
  assert.strictEqual(f.runRecoveryState({ state: "running", phase: "split" }, [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "pending" }]).kind, "in-flight");

  const clean = f.runRecoveryState(
    { id: "01HRVN00000000000000000176", state: "review", reason: null, snapshot: { checks: ["pytest", "ruff"] } },
    [{ n: 1, title: "budget check", state: "completed", commit: "3f2a1c9" }, { n: 2, title: "tests", state: "completed", commit: "e902aa1" }]
  );
  assert.deepStrictEqual(JSON.parse(JSON.stringify(clean)), {
    kind: "clean-review", doneCount: 2, remCount: 0, totalCount: 2,
    nextStepN: null, isRepoPlan: false, canSplit: false, atStepCap: false,
  });

  const fullBlk = f.runRecoveryState({ state: "review", reason: "check failed" }, [{ n: 1, state: "completed", commit: "abc" }]);
  assert.strictEqual(fullBlk.kind, "blocked-full-review");
  assert.strictEqual(fullBlk.canSplit, false);

  const partBlk = f.runRecoveryState(
    { state: "review", reason: "too big" },
    [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "completed", commit: "" }, { n: 3, state: "failed" }]
  );
  assert.strictEqual(partBlk.kind, "blocked-partial-review");
  assert.strictEqual(partBlk.doneCount, 1);
  assert.strictEqual(partBlk.remCount, 1);
  assert.strictEqual(partBlk.nextStepN, 3);
  assert.strictEqual(partBlk.canSplit, true);

  const repoBlk = f.runRecoveryState({ state: "review", reason: "err", snapshot: { plan: { repo_plan: true } } }, [{ n: 1, state: "pending" }]);
  assert.strictEqual(repoBlk.isRepoPlan, true);
  assert.strictEqual(repoBlk.canSplit, false);

  const capCps = Array.from({ length: 12 }, (_, i) => ({ n: i + 1, state: i < 11 ? "completed" : "failed", commit: i < 11 ? "abc" : null }));
  const capBlk = f.runRecoveryState({ state: "review", reason: "err" }, capCps);
  assert.strictEqual(capBlk.atStepCap, true);
  assert.strictEqual(capBlk.canSplit, false);

  const failed = f.runRecoveryState(
    { id: "01HRVN00000000000000000170", state: "failed", reason: "timeout", snapshot: { checks: ["pytest"] } },
    [{ n: 1, title: "remove module", state: "completed", commit: "7aa01bc" }, { n: 2, title: "update docs", state: "failed", commit: null }]
  );
  assert.strictEqual(failed.kind, "failed");
  assert.strictEqual(failed.doneCount, 1);
  assert.strictEqual(failed.canSplit, true);

  const running = f.runRecoveryState(
    { id: "01HRVN00000000000000000181", state: "running", snapshot: { checks: ["pytest"] } },
    [{ n: 1, state: "completed", commit: "a71c2e0" }, { n: 2, state: "working", commit: null }]
  );
  assert.strictEqual(running.kind, "other");
  assert.strictEqual(f.runRecoveryState({ state: "needs-input" }, []).kind, "other");
  assert.strictEqual(f.runRecoveryState({ state: "done" }, []).kind, "other");
});

test("RUN-16: canSendResume, canSendSplit, and phase labels in runChipHtml/runSubLine", () => {
  const f = loadPure();
  assert.strictEqual(f.canSendResume(""), true);
  assert.strictEqual(f.canSendResume(null), true);
  assert.strictEqual(f.canSendResume("   "), false);
  assert.strictEqual(f.canSendResume("\t\n"), false);
  assert.strictEqual(f.canSendResume("é".repeat(1024)), true);
  assert.strictEqual(f.canSendResume("é".repeat(1024) + "a"), false);

  assert.strictEqual(f.canSendSplit("auto", "", [], 5), true);
  assert.strictEqual(f.canSendSplit("auto", "   ", [], 5), false);
  assert.strictEqual(f.canSendSplit("auto", "split it", [], 5), true);
  assert.strictEqual(f.canSendSplit("auto", "é".repeat(1024) + "a", [], 5), false);

  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "only one" }], 5), false);
  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "a" }, { title: "b" }], 11), true);
  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "a" }, { title: "b" }], 12), false);
  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "a\nb" }, { title: "b" }], 5), false);
  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "a\u2028b" }, { title: "b" }], 5), false);
  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "😀".repeat(200) }, { title: "b" }], 5), true);
  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "😀".repeat(201) }, { title: "b" }], 5), false);
  assert.strictEqual(f.canSendSplit("manual", "", [{ title: "a", body: "x".repeat(65537) }, { title: "b" }], 5), false);

  // Phase labels in runChipHtml and runSubLine
  assert.ok(f.runChipHtml({ state: "running", phase: "merge_close" }).includes("merging"));
  assert.ok(f.runChipHtml({ state: "running", phase: "merge_continue" }).includes("merging"));
  assert.ok(f.runChipHtml({ state: "running", phase: "split" }).includes("splitting"));
  assert.ok(f.runChipHtml({ state: "queued", phase: "merge_close" }).includes("merge"));
  assert.ok(f.runChipHtml({ state: "queued", phase: "split" }).includes("split"));

  assert.ok(f.runSubLine({ state: "queued", phase: "merge_close" }, 5000).toLowerCase().includes("merge"));
  assert.ok(f.runSubLine({ state: "queued", phase: "merge_continue" }, 5000).toLowerCase().includes("merge"));
  assert.ok(f.runSubLine({ state: "queued", phase: "split" }, 5000).toLowerCase().includes("split"));
  assert.ok(f.runSubLine({ state: "running", phase: "merge_close", worker: "vps", beat_at: 1000 }, 5000).toLowerCase().includes("merging"));
  assert.ok(f.runSubLine({ state: "running", phase: "merge_continue", worker: "vps", beat_at: 1000 }, 5000).toLowerCase().includes("merging"));
  assert.ok(f.runSubLine({ state: "running", phase: "split", worker: "vps", beat_at: 1000 }, 5000).toLowerCase().includes("splitting"));
});

function loadRunsHarness(opts = {}) {
  const appSrc = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "app.js"), "utf8");
  const runsSrc = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "runs.js"), "utf8");
  const calls = [];
  const els = new Map();
  const makeEl = (id) => {
    const listeners = {};
    let html = "";
    const el = {
      id, hidden: true, inert: false, value: "", textContent: "", className: "",
      dataset: {}, children: [], scrollTop: 0, disabled: false,
      style: { setProperty() {} },
      classList: { toggle() {}, add() {}, remove() {} },
      setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
      focus() {}, scrollTo() {},
      addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
      dispatch(t, ev) { (listeners[t] || []).forEach((fn) => fn(ev)); },
      querySelector() { return null; }, querySelectorAll() { return []; },
      get innerHTML() { return html; },
      set innerHTML(v) { html = String(v); },
    };
    return el;
  };
  const getEl = (id) => { if (!els.has(id)) els.set(id, makeEl(id)); return els.get(id); };
  const historyStack = [];
  const ctx = {
    console, Date, JSON, Math, Set, Map, Object, Array, String, Number, Boolean, Error, RegExp, TextEncoder, URL,
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
    requestAnimationFrame: (fn) => fn(), cancelAnimationFrame() {},
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    history: {
      pushState(s) { historyStack.push(s); },
      back() { historyStack.pop(); (ctx.window._listeners.popstate || []).forEach((fn) => fn()); },
    },
    document: {
      hidden: false, activeElement: null,
      documentElement: { style: { setProperty() {} }, classList: { toggle() {}, add() {}, remove() {} } },
      getElementById: getEl,
      querySelector: () => null, querySelectorAll: () => [],
      addEventListener() {},
    },
    window: {
      _listeners: {},
      matchMedia: () => ({ matches: false, addEventListener() {} }),
      addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
      Android: {
        listTasks: () => JSON.stringify(opts.tasks || [{ id: "T1", dir: "T1", code: "#101", name: "Fix auth", section: "working", column: "run", delegate: true }]),
        sections: () => "[]", projects: () => JSON.stringify(opts.projects || []),
        cachedRuns: () => JSON.stringify(opts.cachedRuns || {}),
        status: () => JSON.stringify({ online: true }),
        sync: () => {}, newOpId: () => "op1",
        listRuns: (s) => calls.push(["listRuns", s]),
        runDetail: (id) => calls.push(["runDetail", id]),
        runAction: (id, a, arg) => calls.push(["runAction", id, a, arg]),
        mergeRun: (id, m) => calls.push(["mergeRun", id, m]),
        resumeRun: (id, a) => calls.push(["resumeRun", id, a]),
        splitRun: (id, n, m, h, p) => calls.push(["splitRun", id, n, m, h, p]),
        syncNow: () => calls.push(["syncNow"]),
        planBundle: (id) => calls.push(["planBundle", id]),
        taskRuns: (id) => calls.push(["taskRuns", id]),
        planLayouts: () => JSON.stringify(opts.layouts || ["a", "b", "c"]),
        generatePlan: (id, op, tier, runner, hint) => calls.push(["generatePlan", id, op, tier, runner, hint]),
      },
    },
  };
  ctx.window.window = ctx.window;
  ctx.window.history = ctx.history;
  ctx.self = ctx.window;
  vm.createContext(ctx);
  vm.runInContext(appSrc, ctx);
  ctx.readTasks();
  vm.runInContext(runsSrc, ctx);
  calls.length = 0;
  return { ctx, getEl, calls };
}

test("RUN-17: recovery action bars, loading gate, and confirm dialogs", () => {
  const cachedRun = { id: "R1", task_id: "T1", state: "review", reason: "" };
  const h = loadRunsHarness({ cachedRuns: { all: [cachedRun] } });
  const { ctx, getEl } = h;

  ctx.window.openRunScreen("R1", false);
  const vrun = getEl("v-run");
  assert.ok(vrun.innerHTML.includes("Loading steps\u2026"), "Expected disabled loading bar before detail arrives");
  assert.ok(!vrun.innerHTML.includes('data-ract="accept"'), "Must not flash Accept while !loaded");

  const cases = [
    ["clean-review (done>0)", { id: "R1", task_id: "T1", state: "review" }, [{ n: 1, state: "completed", commit: "abc" }], ['data-ract="merge-close"', 'data-ract="accept"', 'data-ract="reject"']],
    ["clean-review (done=0)", { id: "R1", task_id: "T1", state: "review" }, [{ n: 1, state: "completed", commit: "" }], ['data-ract="accept"', 'data-ract="reject"']],
    ["blocked-full (done>0)", { id: "R1", task_id: "T1", state: "review", reason: "tests failed" }, [{ n: 1, state: "completed", commit: "abc" }], ['data-ract="resume"', 'data-ract="merge-close-warn"', 'data-ract="reject"']],
    ["blocked-partial (canSplit)", { id: "R1", task_id: "T1", state: "review", reason: "too big" }, [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "failed" }], ['data-ract="split"', "Split S2", 'data-ract="resume"', 'data-ract="merge-sheet"']],
    ["blocked-partial (atStepCap, done>0)", { id: "R1", task_id: "T1", state: "review", reason: "cap" }, Array.from({ length: 12 }, (_, i) => ({ n: i + 1, state: i < 11 ? "completed" : "failed", commit: i < 11 ? "abc" : "" })), ['class="btn fill wide sl" type="button" data-ract="resume"', 'class="btn out wide sl" type="button" data-ract="merge-continue"', 'data-ract="rec-info"']],
    ["blocked-partial (atStepCap, done=0)", { id: "R1", task_id: "T1", state: "review", reason: "cap" }, Array.from({ length: 12 }, (_, i) => ({ n: i + 1, state: "failed" })), ['data-ract="accept-warn"', "Accept without merging", 'data-ract="resume"']],
    ["blocked-partial (repo_plan)", { id: "R1", task_id: "T1", state: "review", reason: "err", snapshot: { plan: { repo_plan: true } } }, [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "failed" }], ['data-ract="resume"', 'data-ract="merge-sheet"']],
    ["failed (done>0)", { id: "R1", task_id: "T1", state: "failed", reason: "boom" }, [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "failed" }], ['data-ract="resume"', 'data-ract="split"', 'data-ract="merge-sheet"']],
    ["in-flight (merge_close)", { id: "R1", task_id: "T1", state: "running", phase: "merge_close" }, [], ["Stop recovery", "callout info"]],
  ];
  for (const [label, run, cps, wants] of cases) {
    ctx.window.onRunDetail({ ok: true, run, checkpoints: cps, events: [] });
    for (const w of wants) {
      assert.ok(vrun.innerHTML.includes(w), `${label}: missing ${w}`);
    }
  }

  // Recovery cancel confirm copy vs standard cancel
  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "running", phase: "split" }, checkpoints: [], events: [] });
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "cancel" } } : null) } });
  assert.ok(getEl("mdlg").innerHTML.includes("Stop recovery for #101?"), "Expected recovery cancel dialog");
  ctx.window.history.back();

  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "running", phase: "run" }, checkpoints: [], events: [] });
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "cancel" } } : null) } });
  assert.ok(getEl("mdlg").innerHTML.includes("Cancel the #101 run?"), "Expected standard cancel dialog");
  ctx.window.history.back();

  // Blocked accept-warn names r.reason
  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "review", reason: "lint failed" }, checkpoints: [{ n: 1, state: "failed" }], events: [] });
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "accept-warn" } } : null) } });
  assert.ok(getEl("mdlg").innerHTML.includes("lint failed"), "Expected warning dialog to name r.reason");
});

test("RUN-18: sheets, error preservation, stale callback, and 409 reload", () => {
  const h = loadRunsHarness();
  const { ctx, getEl, calls } = h;
  const vrun = getEl("v-run");
  const msheet = getEl("msheet");

  const run = { id: "R1", task_id: "T1", state: "failed", reason: "step failed" };
  const cps = [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "failed" }];
  ctx.window.openRunScreen("R1", false);
  ctx.window.onRunDetail({ ok: true, run, checkpoints: cps, events: [] });

  // Merge sheet hides/disables Accept when state !== "review"
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "merge-sheet" } } : null) } });
  assert.ok(!msheet.hidden, "Merge sheet should open");
  assert.ok(!msheet.innerHTML.includes('data-mg="accept"'), "Accept without merging must be hidden/disabled on failed run");
  ctx.window.history.back();

  // Split sheet: onInput updates counter without full innerHTML redraw, preserves inputs on 422
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "split" } } : null) } });
  const beforeInputHtml = msheet.innerHTML;
  msheet.dispatch("input", { target: { id: "sp-hint", value: "split into two", matches: () => false, dataset: {} } });
  assert.strictEqual(msheet.innerHTML, beforeInputHtml, "Split onInput must not redraw innerHTML");

  // Submit split_auto and simulate 422 with server message
  msheet.dispatch("click", { target: { closest: (s) => (s === "#sp-go" ? {} : null) } });
  assert.deepStrictEqual(calls.pop(), ["splitRun", "R1", 2, "auto", "split into two", "[]"]);
  ctx.window.onRunAction({ ok: false, error: "rejected", message: "Custom server 422", id: "R1", action: "split_auto" });
  assert.strictEqual(msheet.hidden, false, "Sheet must stay open on 422");
  assert.ok(msheet.innerHTML.includes("Custom server 422"), "Sheet must show server message");
  assert.ok(msheet.innerHTML.includes("split into two"), "Sheet must preserve typed hint");
  assert.ok(!msheet.innerHTML.includes('id="sp-go" disabled'), "Submit button must re-enable after 422");

  // Stale callback for another action/id must not close active sheet
  ctx.window.onRunAction({ ok: true, id: "R_OTHER", action: "resume" });
  assert.strictEqual(msheet.hidden, false, "Stale callback must not close unrelated sheet");

  // 409 conflict closes sheet + reloads runDetail + listRuns("")
  calls.length = 0;
  ctx.window.onRunAction({ ok: false, error: "conflict", id: "R1", action: "split_auto" });
  assert.strictEqual(msheet.hidden, true, "Sheet must close on 409");
  assert.ok(calls.some((c) => c[0] === "runDetail" && c[1] === "R1"));
  assert.ok(calls.some((c) => c[0] === "listRuns" && c[1] === ""));

  // Recovery cancel toast
  ctx.window.onRunAction({ ok: true, id: "R1", action: "cancel", state: "review" });
  assert.ok(getEl("snack").innerHTML.includes("Recovery stopped. Returned to Review."));
});

test("RUN-19: onRunDetail, onSyncRuns, and onRuns sync rules", () => {
  const h = loadRunsHarness();
  const { ctx, calls } = h;

  // onRunDetail recovery exit triggers listRuns("")
  ctx.window.openRunScreen("R1", false);
  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "running", phase: "merge_close" }, checkpoints: [], events: [] });
  calls.length = 0;
  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "done", phase: "run" }, checkpoints: [], events: [] });
  assert.ok(calls.some((c) => c[0] === "listRuns" && c[1] === ""), "Recovery exit must call listRuns('')");

  // onSyncRuns normalizes missing phase -> "run" (no listRuns("") on review run without phase)
  calls.length = 0;
  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "review" }, checkpoints: [], events: [] });
  ctx.window.onSyncRuns();
  assert.strictEqual(calls.some((c) => c[0] === "listRuns" && c[1] === ""), false, "Non-recovery review run must not trigger listRuns('')");
  assert.ok(calls.some((c) => c[0] === "listRuns" && c[1] === "needs-input"));

  // onRuns pagination with next_cursor != null refreshes active states
  calls.length = 0;
  ctx.window.onRuns({ ok: true, state: "", runs: [{ id: "R1", task_id: "T1", state: "done" }], next_cursor: "c1" });
  for (const s of ["needs-input", "review", "running", "queued"]) {
    assert.ok(calls.some((c) => c[0] === "listRuns" && c[1] === s), `Expected listRuns(${s}) when next_cursor != null`);
  }
});

test("RUN-20: cancelling sheet or accepting via Merge sheet clears activeSheet for direct onRunAction", () => {
  const h = loadRunsHarness();
  const { ctx, getEl, calls } = h;
  const vrun = getEl("v-run");
  const msheet = getEl("msheet");
  const snack = getEl("snack");

  const run = { id: "R1", task_id: "T1", state: "review", reason: "step failed" };
  const cps = [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "failed" }];
  ctx.window.openRunScreen("R1", false);
  ctx.window.onRunDetail({ ok: true, run, checkpoints: cps, events: [] });

  // 1. Open Resume sheet, cancel via back/hideMSheet, then direct merge_close onRunAction must not be dropped
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "resume" } } : null) } });
  assert.strictEqual(msheet.hidden, false, "Resume sheet should open");
  ctx.window.history.back();
  assert.strictEqual(msheet.hidden, true, "Resume sheet should close on cancel");

  calls.length = 0;
  snack.innerHTML = "";
  ctx.window.onRunAction({ ok: true, id: "R1", action: "merge_close" });
  assert.ok(snack.innerHTML.includes("Merge queued."), "Direct merge_close after sheet cancel must show toast");
  assert.ok(calls.some((c) => c[0] === "runDetail" && c[1] === "R1"), "Direct merge_close must reload runDetail");
  assert.ok(calls.some((c) => c[0] === "listRuns" && c[1] === ""), "Direct merge_close must reload listRuns");

  // 2. Open Merge sheet, click Accept without merging, then accept onRunAction must not be dropped
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "merge-sheet" } } : null) } });
  assert.strictEqual(msheet.hidden, false, "Merge sheet should open");
  msheet.dispatch("click", { target: { closest: (s) => (s === "[data-mg]" ? { dataset: { mg: "accept" } } : null) } });
  assert.strictEqual(msheet.hidden, true, "Merge sheet should close when choosing Accept");
  assert.strictEqual(getEl("mdlg").hidden, false, "Confirm accept dialog should open");
  ctx.window.history.back();

  calls.length = 0;
  snack.innerHTML = "";
  ctx.window.onRunAction({ ok: true, id: "R1", action: "accept" });
  assert.ok(snack.innerHTML.includes("Accepted. #101 is done."), "Accept after Merge sheet must show toast");
  assert.ok(calls.some((c) => c[0] === "runDetail" && c[1] === "R1"), "Accept must reload runDetail");
  assert.ok(calls.some((c) => c[0] === "listRuns" && c[1] === ""), "Accept must reload listRuns");
});

test("RUN-21: Merge & Continue confirm dialog, main warnings, Resume primary at step cap, and info sheet", () => {
  const h = loadRunsHarness({
    projects: [{ id: "demo-project", base_branch: "main" }],
    tasks: [{ id: "T1", dir: "T1", code: "#001", name: "Release pipeline", project: "demo-project", section: "working", column: "run", delegate: true }],
  });
  const { ctx, getEl, calls } = h;
  const vrun = getEl("v-run");
  const mdlg = getEl("mdlg");
  const msheet = getEl("msheet");

  const run = { id: "R1", task_id: "T1", project: "demo-project", branch: "impl/001-release", state: "review", reason: "protected path" };
  const cps = Array.from({ length: 12 }, (_, i) => ({ n: i + 1, state: i < 5 ? "completed" : "pending", commit: i < 5 ? "abc1234" : "" }));
  ctx.window.openRunScreen("R1", false);
  ctx.window.onRunDetail({ ok: true, run, checkpoints: cps, events: [] });

  // 1. At step cap, Resume stays primary (btn fill) and Merge & Continue is secondary (btn out)
  assert.ok(vrun.innerHTML.includes('class="btn fill wide sl" type="button" data-ract="resume"'));
  assert.ok(vrun.innerHTML.includes('class="btn out wide sl" type="button" data-ract="merge-continue"'));
  assert.ok(vrun.innerHTML.includes('data-ract="rec-info"'));

  // 2. Direct Merge & Continue requires confirmation naming main and closing the run
  calls.length = 0;
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "merge-continue" } } : null) } });
  assert.strictEqual(calls.filter((c) => c[0] === "mergeRun").length, 0, "Must not merge immediately without confirm");
  assert.strictEqual(mdlg.hidden, false, "Confirm dialog must open for Merge & Continue");
  assert.ok(mdlg.innerHTML.includes("main"), "Confirm dialog must name base branch");
  assert.ok(mdlg.innerHTML.includes("cannot be resumed"), "Confirm dialog must warn run ends as done");

  mdlg.dispatch("click", { target: { closest: (s) => (s === "[data-dlg]" ? { dataset: { dlg: "ok" } } : null) } });
  assert.deepStrictEqual(calls.find((c) => c[0] === "mergeRun"), ["mergeRun", "R1", "continue"]);

  // 3. Info button opens explanation sheet distinguishing impl/* vs main
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "rec-info" } } : null) } });
  assert.strictEqual(msheet.hidden, false, "Info sheet should open");
  assert.ok(msheet.innerHTML.includes("What each action does"));
  assert.ok(msheet.innerHTML.includes("impl/001-release"));
  assert.ok(msheet.innerHTML.includes("main"));
  assert.ok(msheet.innerHTML.includes("closes this run as done"));
  ctx.window.history.back();

  // 4. Merge sheet explicitly warns about pushing to main and closing this run
  vrun.dispatch("click", { target: { closest: (s) => (s === "[data-ract]" ? { dataset: { ract: "merge-sheet" } } : null) } });
  assert.strictEqual(msheet.hidden, false, "Merge sheet should open");
  assert.ok(msheet.innerHTML.includes("Merging pushes to main"));
  assert.ok(msheet.innerHTML.includes("closes this run as done"));
  ctx.window.history.back();
});

test("SBP-01: isRecoveryPhase and baseBranchOf", () => {
  const f = loadPure();
  ["merge_close", "merge_continue", "split"].forEach((p) => assert.strictEqual(f.isRecoveryPhase(p), true, p));
  ["plan", "run", "", undefined, null].forEach((p) => assert.strictEqual(f.isRecoveryPhase(p), false, String(p)));
  assert.strictEqual(f.baseBranchOf({ snapshot: { base_branch: "spec/x" } }, { base_branch: "dev" }), "spec/x");
  assert.strictEqual(f.baseBranchOf({ snapshot: {} }, { base_branch: "dev" }), "dev");
  assert.strictEqual(f.baseBranchOf({}, null), "main");
});

test("SBP-02: plan-phase run chip, subline and recovery state", () => {
  const f = loadPure();
  assert.ok(f.runChipHtml({ state: "running", phase: "plan" }).includes("Planning"));
  assert.ok(f.runChipHtml({ state: "queued", phase: "plan" }).includes("Planning"));
  assert.strictEqual(f.runSubLine({ state: "running", phase: "plan", worker: "w", beat_at: 1000 }, 5000).startsWith("Generating plan…"), true);
  assert.strictEqual(f.runSubLine({ state: "queued", phase: "plan" }, 5000), "Generating plan…");
  assert.strictEqual(f.runRecoveryState({ state: "running", phase: "plan" }, []).kind, "other");
  assert.strictEqual(f.runRecoveryState({ state: "queued", phase: "plan" }, []).kind, "other");
  assert.strictEqual(f.runRecoveryState({ state: "failed", phase: "plan", reason: "x" }, [{ n: 1, state: "failed" }]).kind, "other");
  assert.strictEqual(f.runRecoveryState({ state: "failed", phase: "run" }, [{ n: 1, state: "failed" }]).kind, "failed");
});

test("SBP-03: plan card states", () => {
  const f = loadPure();
  assert.strictEqual(f.planCardState({ ok: true, bundle: { steps: [] } }).kind, "bundle");
  assert.strictEqual(f.planCardState({ error: "not_found", status: 404 }).kind, "none");
  assert.strictEqual(f.planCardState({ error: "offline" }).kind, "offline");
  assert.strictEqual(f.planCardState({ error: "bad_reply" }).kind, "offline");
  const none = f.planCardHtml({ kind: "none" });
  assert.ok(none.includes("No plan yet"));
  const off = f.planCardHtml({ kind: "offline" });
  assert.ok(off.includes("Plan unavailable offline") && off.includes('data-act="plan-retry"'));
  assert.ok(!off.includes("No plan yet"));
  const bundle = { kind: "bundle", bundle: { layout: "tier2", steps: [{ n: 1, id: "S1", title: "Do <x>", gate: "G2" }, { n: 2, id: "S2", title: "Next" }] } };
  const html = f.planCardHtml(bundle);
  assert.ok(html.includes("Do &lt;x&gt;") && html.includes("G2") && html.includes("Next"));
  assert.ok(!html.includes("<input") && !html.includes("<textarea"));
});

test("SBP-04: tier options come from the bridged list; hint kept after 422", () => {
  const f = loadPure();
  const tiers = f.planTierOptions('["a","b","c"]');
  assert.deepStrictEqual(Array.from(tiers, (x) => x.id), ["a", "b", "c"]);
  assert.deepStrictEqual(Array.from(tiers, (x) => x.label), ["a", "b", "c"]);
  assert.deepStrictEqual(Array.from(f.planTierOptions("nope")), []);
  const s = { code: "#9", name: "T", tiers: ["a", "b", "c"], tier: "b", runners: [{ name: "r1", isDefault: true }], runner: "r1", hint: "keep <me>", hasBundle: false, busy: false, err: f.planGenErrorText({ error: "invalid", reason: "task is not in spec" }) };
  const html = f.planSheetHtml(s);
  assert.strictEqual((html.match(/name="tier"/g) || []).length, 3);
  assert.ok(html.includes('value="b" checked'));
  assert.ok(html.includes("keep &lt;me&gt;") && html.includes("task is not in spec"));
  assert.ok(html.includes("Only the laptop can change it"));
  assert.ok(!html.includes("overwrite"));
  assert.ok(f.planSheetHtml({ ...s, hasBundle: true }).includes("overwrite"));
  assert.ok(f.planGenErrorText({ error: "offline" }).length > 0);
  assert.ok(f.planGenErrorText({ error: "conflict" }).length > 0);
});

test("SBP-05: Generate or Regenerate button (AC-017-5, AC-017-6)", () => {
  const f = loadPure();
  const t = { delegate: true, spec_branch: "spec/x", column: "plan" };
  assert.deepStrictEqual({ ...f.planButtonState(t, null, true, false) }, { show: true, disabled: false, label: "Generate plan" });
  assert.strictEqual(f.planButtonState(t, null, true, true).label, "Regenerate plan");
  assert.strictEqual(f.planButtonState(t, null, false, true).disabled, true);
  assert.strictEqual(f.planButtonState({ ...t, delegate: false }, null, true, false).show, false);
  assert.strictEqual(f.planButtonState({ ...t, spec_branch: null }, null, true, false).show, false);
  assert.strictEqual(f.planButtonState(t, { id: "R", state: "running" }, true, false).show, false);
  ["spec", "plan", "ready"].forEach((c) => assert.strictEqual(f.planButtonState({ ...t, column: c }, null, true, false).show, true, c));
  ["run", "review", "done"].forEach((c) => assert.strictEqual(f.planButtonState({ ...t, column: c }, null, true, false).show, false, c));
});

test("SBP-06: plan run done is detected once", () => {
  const f = loadPure();
  assert.strictEqual(f.planRunJustDone("running", { phase: "plan", state: "done" }), true);
  assert.strictEqual(f.planRunJustDone("done", { phase: "plan", state: "done" }), false);
  assert.strictEqual(f.planRunJustDone(undefined, { phase: "plan", state: "done" }), false);
  assert.strictEqual(f.planRunJustDone("running", { phase: "run", state: "done" }), false);
  assert.strictEqual(f.planRunJustDone("running", { phase: "plan", state: "failed" }), false);
});

const PLAN_TASK = { id: "T1", dir: "T1", code: "#101", name: "Fix auth", section: "working", column: "plan", delegate: true, spec_branch: "spec/x" };
const clickOn = (sel) => ({ target: { closest: (q) => (q === sel ? { dataset: {} } : null) } });

test("SBP-07: Plan card shows 404, offline and bundle states (AC-017-3, AC-017-5, AC-017-6)", () => {
  const h = loadRunsHarness({ tasks: [PLAN_TASK, { ...PLAN_TASK, id: "T2", dir: "T2", spec_branch: null }] });
  const { ctx, getEl, calls } = h;
  const box = getEl("d-plan");
  ctx.openDetail("T1", false);
  assert.ok(calls.some((c) => c[0] === "planBundle" && c[1] === "T1"));
  ctx.window.onPlanBundle({ task: "T1", error: "not_found", status: 404 });
  assert.ok(box.innerHTML.includes("No plan yet") && box.innerHTML.includes("Generate plan") && !box.innerHTML.includes("Regenerate"));
  ctx.window.onPlanBundle({ task: "T1", error: "offline" });
  assert.ok(box.innerHTML.includes("Plan unavailable offline") && box.innerHTML.includes("Retry") && !box.innerHTML.includes("No plan yet"));
  calls.length = 0;
  box.dispatch("click", { target: { closest: (q) => (q === "[data-act]" ? { dataset: { act: "plan-retry" } } : null) } });
  assert.ok(calls.some((c) => c[0] === "planBundle" && c[1] === "T1"));
  ctx.window.onPlanBundle({ task: "T1", ok: true, bundle: { layout: "tier2", rev: 3, steps: [{ n: 1, title: "First", gate: "G3" }] } });
  assert.ok(box.innerHTML.includes("First") && box.innerHTML.includes("G3") && box.innerHTML.includes("Regenerate plan"));
  ctx.openDetail("T2", false);
  assert.strictEqual(box.innerHTML, "");
});

test("SBP-08: Generate sheet builds tiers from the bridge and keeps the hint after a 422", () => {
  const h = loadRunsHarness({ tasks: [PLAN_TASK] });
  const { ctx, getEl, calls } = h;
  const sheet = getEl("msheet");
  ctx.window.openPlanSheet("T1", true);
  assert.strictEqual((sheet.innerHTML.match(/name="tier"/g) || []).length, 3);
  assert.ok(sheet.innerHTML.includes("overwrite"));
  sheet.dispatch("input", { target: { id: "pg-hint", value: "focus on auth" } });
  sheet.dispatch("change", { target: { name: "tier", value: "c" } });
  sheet.dispatch("click", clickOn("[data-pg='go']"));
  const gen = calls.find((c) => c[0] === "generatePlan");
  assert.deepStrictEqual([gen[1], gen[3], gen[5]], ["T1", "c", "focus on auth"]);
  ctx.window.onPlanGenStart({ task: "T1", op_id: gen[2], ok: false, error: "invalid", reason: "task is not in spec" });
  assert.ok(sheet.innerHTML.includes("focus on auth") && sheet.innerHTML.includes("task is not in spec"));
  assert.ok(sheet.innerHTML.includes('value="c" checked'));
});

test("SBP-09: plan run done syncs and reloads the bundle once", () => {
  const h = loadRunsHarness({ tasks: [PLAN_TASK] });
  const { ctx, calls } = h;
  const run = (state) => ({ id: "R1", task_id: "T1", state, phase: "plan" });
  ctx.window.onRuns({ ok: true, state: "", runs: [run("running")] });
  assert.strictEqual(calls.filter((c) => c[0] === "syncNow").length, 0);
  ctx.window.onRuns({ ok: true, state: "", runs: [run("done")] });
  ctx.window.onRuns({ ok: true, state: "", runs: [run("done")] });
  assert.strictEqual(calls.filter((c) => c[0] === "syncNow").length, 1);
  assert.strictEqual(calls.filter((c) => c[0] === "planBundle" && c[1] === "T1").length, 1);
});

test("SBP-10: plan run screen shows Cancel run, failed plan run has no recovery bar", () => {
  const h = loadRunsHarness({ tasks: [PLAN_TASK] });
  const { ctx, getEl } = h;
  const vrun = getEl("v-run");
  ctx.window.openRunScreen("R1", false);
  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "running", phase: "plan", worker: "w", beat_at: 1 }, checkpoints: [], events: [] });
  assert.ok(vrun.innerHTML.includes("Planning") && vrun.innerHTML.includes('data-ract="cancel">Cancel run'));
  assert.ok(!vrun.innerHTML.includes("Stop recovery"));
  ctx.window.onRunDetail({ ok: true, run: { id: "R1", task_id: "T1", state: "failed", phase: "plan", reason: "bad" }, checkpoints: [{ n: 1, state: "completed", commit: "abc" }, { n: 2, state: "failed" }], events: [] });
  assert.ok(vrun.innerHTML.includes("Plan generation failed"));
  ["resume", "split", "merge-sheet", "reject"].forEach((x) => assert.ok(!vrun.innerHTML.includes(`data-ract="${x}"`), x));
});

test("SBP-016b: specMetaHtml shows spec_branch and optional spec_path, escaped, hidden when unset", () => {
  const f = loadPure();
  assert.strictEqual(f.specMetaHtml({ spec_branch: null, spec_path: "docs/x.md" }), "");
  assert.strictEqual(f.specMetaHtml({}), "");
  assert.strictEqual(f.specMetaHtml({ spec_branch: "feat/x" }), "<dt>Spec</dt><dd>feat/x</dd>");
  assert.strictEqual(f.specMetaHtml({ spec_branch: "feat/x", spec_path: "docs/features/x/spec.md" }), "<dt>Spec</dt><dd>feat/x<br>docs/features/x/spec.md</dd>");
  const h = f.specMetaHtml({ spec_branch: "<script>alert(1)</script>", spec_path: "<img onerror=x>" });
  assert.ok(!h.includes("<script>") && !h.includes("<img"));
  assert.ok(h.includes("&lt;script&gt;") && h.includes("&lt;img onerror=x&gt;"));
});
