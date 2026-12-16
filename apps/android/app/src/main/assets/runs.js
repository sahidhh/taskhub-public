"use strict";
// Run screens and sheets (RUN-08..RUN-12). Loaded after app.js; uses globals from app.js.
(function () {
  const ACTIVE_STATES = new Set(["queued", "running", "needs-input", "review"]);
  let allRuns = [];
  let projectsCache = [];
  let openRunId = null;
  let openRunData = null;
  let pendingAutoSheet = false;
  let lastStartedRunId = null;
  let pendingUndoCheck = false;
  let pendingConflictCheckTaskId = null;
  let sheetToken = 0;
  let activeSheet = null;

  function showSheet(html, opts, reg) {
    const tok = ++sheetToken;
    activeSheet = reg ? { ...reg, token: tok } : null;
    openMSheet(html, opts);
  }

  window.onMSheetHide = () => {
    activeSheet = null;
  };

  function loadProjects() {
    try {
      const a = JSON.parse(bridge("projects"));
      if (Array.isArray(a)) projectsCache = a;
    } catch (e) { /* no bridge */ }
  }

  function indexRuns(list) {
    const byTask = {};
    (Array.isArray(list) ? list : []).forEach((r) => {
      if (r && r.task_id && ACTIVE_STATES.has(r.state) && !byTask[r.task_id]) byTask[r.task_id] = r;
    });
    window.__activeRunsByTask = byTask;
    window.__agentsBadge = needCount(list);
    trackPlanRuns(list);
    updateNav();
    if (window.refreshPlanCard) window.refreshPlanCard();
  }

  const planRunStates = new Map();
  function trackPlanRuns(list) {
    (Array.isArray(list) ? list : []).forEach((r) => {
      if (!r || r.phase !== "plan") return;
      const prev = planRunStates.get(r.id);
      planRunStates.set(r.id, r.state);
      if (!planRunJustDone(prev, r)) return;
      try { bridge("planBundle", r.task_id); } catch (e) { /* offline */ }
      syncNow();
    });
  }

  window.openPlanSheet = function openPlanSheet(taskId, hasBundle) {
    const t = tasks.find((x) => x.id === taskId || x.dir === taskId);
    if (!t) return;
    if (hubStatus.online === false) { snack("Generating a plan needs network", { err: true }); return; }
    loadProjects();
    const proj = projectsCache.find((p) => p.id === t.project) || null;
    const choices = runnerChoices(proj, t);
    let tiers = [];
    try { tiers = planTierOptions(bridge("planLayouts")).map((x) => x.id); } catch (e) { /* no bridge */ }
    const newOp = () => { try { return bridge("newOpId"); } catch (e) { return ""; } };
    const s = {
      code: codeOf(t), name: t.name || "", tiers, tier: tiers[0] || "",
      runners: choices, runner: (choices.find((c) => c.isDefault) || choices[0] || { name: "" }).name,
      hint: "", hasBundle: !!hasBundle, busy: false, err: "", opId: newOp(), taskId: t.id,
    };
    s.draw = () => showSheet(planSheetHtml(s), {
      onChange: (e) => {
        if (e.target.name === "tier") s.tier = e.target.value;
        if (e.target.name === "runner") s.runner = e.target.value;
      },
      onInput: (e) => { if (e.target.id === "pg-hint") s.hint = e.target.value; },
      onClick: (e) => {
        if (!e.target.closest("[data-pg='go']") || s.busy) return;
        s.busy = true;
        s.err = "";
        s.draw();
        try { bridge("generatePlan", s.taskId, s.opId, s.tier, s.runner, s.hint); } catch (err) { window.onPlanGenStart({ task: s.taskId, op_id: s.opId, ok: false, error: "offline" }); }
      },
    }, { id: s.taskId, action: "plan_gen" });
    window.__planGen = s;
    s.draw();
  };

  window.onPlanGenStart = (res) => {
    const s = window.__planGen;
    if (!res || !s || res.task !== s.taskId) return;
    s.busy = false;
    if (res.ok && res.run) {
      window.__planGen = null;
      if (msheetOpen) closeMSheet();
      trackPlanRuns([res.run]);
      snack("Plan generation started.");
      try { bridge("taskRuns", s.taskId); } catch (e) { /* ignore */ }
      try { bridge("listRuns", ""); } catch (e) { /* ignore */ }
      syncNow();
      return;
    }
    s.err = planGenErrorText(res);
    if (res.error !== "offline") { try { s.opId = bridge("newOpId"); } catch (e) { /* keep */ } }
    if (msheetOpen) s.draw();
  };

  function loadCachedRuns() {
    try {
      const snap = JSON.parse(bridge("cachedRuns"));
      if (snap && Array.isArray(snap.all)) {
        allRuns = snap.all;
        indexRuns(allRuns);
      } else if (snap) {
        const merged = [];
        const seen = new Set();
        ["needs-input", "review", "running", "queued"].forEach((k) => {
          (snap[k] || []).forEach((r) => { if (!seen.has(r.id)) { seen.add(r.id); merged.push(r); } });
        });
        if (merged.length) { allRuns = merged; indexRuns(allRuns); }
      }
    } catch (e) { /* no bridge */ }
  }

  function taskForRun(r) {
    if (!r) return null;
    return tasks.find((t) => t.id === r.task_id || t.dir === r.task_id) || null;
  }

  function codeForRun(r) {
    const t = taskForRun(r);
    if (t) return codeOf(t);
    return "#?";
  }

  function nameForRun(r) {
    const t = taskForRun(r);
    if (t && t.name) return t.name;
    return `Run ${String(r && r.id ? r.id : "").slice(0, 8)}`;
  }

  function baseBranchForRun(r) {
    if (!projectsCache.length) loadProjects();
    const t = taskForRun(r);
    const pid = (r && r.project) || (t && t.project);
    return baseBranchOf(r, pid ? projectsCache.find((p) => p.id === pid) : null);
  }

  function runCardHtml(r) {
    const sub = runSubLine(r, Date.now());
    const needs = r.state === "needs-input" || r.state === "review";
    const act = needs
      ? `<div class="c-act"><button class="btn fill sl" type="button" data-act="${r.state === "review" ? "openrun" : "answerfrom"}" data-r="${esc(r.id)}">${r.state === "review" ? "Review result" : "Answer"}</button></div>`
      : "";
    return `<article class="card${needs ? " needs" : ""}">`
      + `<button class="c-open" type="button" data-act="openrun" data-r="${esc(r.id)}">`
      + `<span class="c-top"><span class="c-code">${esc(codeForRun(r))}</span><span class="vh">, run </span>${runChipHtml(r)}</span>`
      + `<span class="vh">, </span><span class="c-title">${esc(nameForRun(r))}</span>`
      + `<span class="c-sub">${esc(sub)}</span></button>${act}</article>`;
  }

  window.onAgentsOpen = function onAgentsOpen() {
    loadCachedRuns();
    window.renderAgentsView();
    try { bridge("listRuns", ""); } catch (e) { /* offline */ }
  };

  window.renderAgentsView = function renderAgentsView() {
    const el = $("v-agents");
    if (!el) return;
    const groups = runGroups(allRuns);
    const n = needCount(allRuns);
    const r1 = allRuns.filter((r) => r.state === "running").length;
    const off = hubStatus.error === "offline" || hubStatus.online === false;
    const syncChip = syncing
      ? `<button class="sync sl" data-act="sync" type="button" aria-label="Syncing"><span class="spin" aria-hidden="true"></span>Syncing\u2026</button>`
      : off
        ? `<button class="sync off sl" data-act="sync" type="button" aria-label="Offline. Tap to retry.">${ic("cloudoff")}Offline</button>`
        : `<button class="sync sl" data-act="sync" type="button" aria-label="Synced. Tap to sync now.">${ic("cloud")}Synced</button>`;
    const body = groups.length
      ? `<div class="list">${groups.map((g) => `<h2 class="grp">${esc(g.label)} <span>${g.runs.length}</span></h2>${g.runs.map(runCardHtml).join("")}`).join("")}</div>`
      : `<div class="empty"><div class="ill">${ic("agent")}</div><h2>No runs yet</h2><p>Open a delegated task in Ready and tap Start run. Questions and results show here.</p><button class="btn fill sl" data-act="go-tasks" type="button">Open tasks</button></div>`;
    el.innerHTML = `<header class="ab">${syncChip}<p class="st" aria-hidden="true">Agents</p><button class="icon sl" data-act="menu" type="button" aria-label="More options"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="1.6" fill="currentColor"/><circle cx="12" cy="12" r="1.6" fill="currentColor"/><circle cx="19" cy="12" r="1.6" fill="currentColor"/></svg></button></header>`
      + `<div class="hero"><h1 class="lt-h"><span class="lt">Agents</span></h1><p class="cl">${allRuns.length ? `${n} need you, ${r1} running.` : "No runs."} Refreshes every 30 s.</p></div>${body}`;
  };

  /* ---------- RUN-08: Start run sheet ---------- */
  window.startRunForTask = function startRunForTask(taskId) {
    const t = tasks.find((x) => x.id === taskId || x.dir === taskId);
    if (!t) return;
    if (hubStatus.online === false) {
      snack("Start run needs network", { err: true });
      return;
    }
    loadProjects();
    let opId = "";
    try { opId = bridge("newOpId"); } catch (e) { opId = ""; }
    const proj = projectsCache.find((p) => p.id === t.project) || null;
    const choices = runnerChoices(proj, t);
    const state = {
      step: 1,
      when: "now",
      pickVal: defaultPickLocal(),
      runner: (choices.find((c) => c.isDefault) || choices[0] || { name: "" }).name,
      starting: false,
      opId,
    };

    function defaultPickLocal() {
      const d = new Date(Date.now() + 3600000);
      const p = (n) => String(n).padStart(2, "0");
      return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
    }

    function drawStart() {
      if (state.step === 1) {
        const capProj = proj && proj.limits && proj.limits.runs_per_day ? `Project ${esc(proj.id)}: ${proj.limits.runs_per_day} first runs a day. ` : "";
        const runnerField = choices.length
          ? `<fieldset><legend>Runner</legend><div class="opts">${choices.map((c) => `<label class="opt"><input type="radio" name="runner" value="${esc(c.name)}" ${state.runner === c.name ? "checked" : ""}><span>${esc(c.name)}${c.isDefault ? " (project default)" : ""}</span></label>`).join("")}</div></fieldset>`
          : "";
        const html = `<p class="steplbl">Step 1 of 2</p><h2 id="sh-h">Start run</h2><p class="lead">${esc(codeOf(t))} ${esc(t.name)}</p>`
          + `<fieldset><legend>When</legend><div class="opts">`
          + `<label class="opt"><input type="radio" name="when" value="now" ${state.when === "now" ? "checked" : ""}><span>Now</span></label>`
          + `<label class="opt"><input type="radio" name="when" value="night" ${state.when === "night" ? "checked" : ""}><span>Tonight 02:00</span></label>`
          + `<label class="opt"><input type="radio" name="when" value="pick" ${state.when === "pick" ? "checked" : ""}><span>Pick a time</span></label></div>`
          + (state.when === "pick" ? `<label class="fl" for="sr-at" style="margin-top:12px">Start at (local time)</label><input class="tx" id="sr-at" type="datetime-local" value="${esc(state.pickVal)}">` : "")
          + `</fieldset>${runnerField}`
          + `<div class="lock">${ic("lock", "s")}<span>Model: project default. Only the laptop can change it.</span></div>`
          + `<div class="callout info"><b>Daily cap</b>${capProj}Hub: 10 a day. Resumes do not count. A run over the cap waits in Queued.</div>`
          + `<div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button><button class="btn fill sl" type="button" data-sr="next">Next</button></div>`;
        showSheet(html, {
          onChange: (e) => {
            if (e.target.name === "when") { state.when = e.target.value; drawStart(); }
            if (e.target.name === "runner") { state.runner = e.target.value; }
          },
          onInput: (e) => {
            if (e.target.id === "sr-at") state.pickVal = e.target.value;
          },
          onClick: (e) => {
            if (e.target.closest("[data-sr='next']")) {
              const dt = startAtIso(state.when, Date.now(), state.pickVal);
              if (!dt.ok) return snack(dt.error, { err: true });
              state.step = 2;
              drawStart();
            }
          },
        });
      } else {
        const dt = startAtIso(state.when, Date.now(), state.pickVal);
        const whenTxt = state.when === "night"
          ? `Tonight 02:00 (sent as ${dt.iso.slice(11, 16)} UTC)`
          : state.when === "pick"
            ? fmtDT(dt.iso)
            : "Now, when a worker is free";
        const runnerTxt = state.runner ? `${esc(state.runner)}, agent and model from the project` : "Agent and model from the project";
        const html = `<p class="steplbl">Step 2 of 2</p><h2 id="sh-h">Start this run?</h2><p class="lead">The worker pushes to its own branch. You review the result before it counts.</p>`
          + `<dl class="sum"><dt>Task</dt><dd>${esc(codeOf(t))} ${esc(t.name)}</dd><dt>When</dt><dd>${esc(whenTxt)}</dd><dt>Runner</dt><dd>${runnerTxt}</dd><dt>Branch</dt><dd class="mono">${esc(branchOf(codeOf(t), t.name))}</dd></dl>`
          + `<div class="acts"><button class="btn text sl" type="button" data-sr="back" ${state.starting ? "disabled" : ""}>Back</button>`
          + `<button class="btn fill sl" type="button" data-sr="go" ${state.starting ? 'aria-disabled="true" aria-busy="true"' : ""}>${state.starting ? '<span class="spin" aria-hidden="true"></span>Starting\u2026' : ic("play", "s") + "Start run"}</button></div>`;
        showSheet(html, {
          onClick: (e) => {
            if (e.target.closest("[data-sr='back']") && !state.starting) { state.step = 1; drawStart(); }
            if (e.target.closest("[data-sr='go']")) {
              if (state.starting) return;
              state.starting = true;
              window.__startingTaskId = t.id;
              drawStart();
              window.__lastStartCtx = { taskId: t.id, opId: state.opId, iso: dt.iso, runner: state.runner, code: codeOf(t) };
              try { bridge("startRun", t.id, state.opId, dt.iso, state.runner); } catch (err) { window.onRunStart({ ok: false, error: "offline" }); }
            }
          },
        });
      }
    }
    drawStart();
  };

  function showNotReady(code, reasons) {
    const items = (reasons || []).map((k) => {
      const [h, f] = readyReasonText(k);
      return `<li><b>${esc(h)}</b><br><span style="color:var(--on-variant)">${esc(f)}</span></li>`;
    }).join("");
    showSheet(`<h2 id="nr-h">Not ready to run</h2><p class="lead">The hub checked ${esc(code)} and found ${(reasons || []).length} problems. Nothing started.</p><ul class="rv">${items}</ul><div class="acts"><button class="btn fill sl" type="button" data-msclose="1">Close</button></div>`, {});
  }

  window.onRunStart = (r) => {
    window.__startingTaskId = null;
    const ctx = window.__lastStartCtx || {};
    if (r && r.ok && r.run) {
      lastStartedRunId = r.run.id;
      closeMSheet();
      if (openDir) history.back();
      allRuns = [r.run].concat(allRuns.filter((x) => x.id !== r.run.id));
      indexRuns(allRuns);
      render();
      snack(`${ctx.code || codeForRun(r.run)} queued.`, {
        actionLabel: "Undo",
        onAction: () => {
          pendingUndoCheck = true;
          try { bridge("runDetail", lastStartedRunId); } catch (e) { pendingUndoCheck = false; }
        },
      });
      syncNow();
      return;
    }
    if (r && r.error === "conflict") {
      pendingConflictCheckTaskId = ctx.taskId || (r && r.task);
      try { bridge("listRuns", ""); } catch (e) { pendingConflictCheckTaskId = null; }
      closeMSheet();
      return;
    }
    const ev = startErrorView(r, null);
    if (ev.kind === "not_ready") {
      showNotReady(ctx.code || "#?", ev.reasons);
      return;
    }
    closeMSheet();
    snack(`${ev.title}. ${ev.fix}`, {
      err: true,
      actionLabel: ev.retry ? "Retry" : null,
      onAction: ev.retry && ctx.opId ? () => {
        window.__startingTaskId = ctx.taskId;
        try { bridge("startRun", ctx.taskId, ctx.opId, ctx.iso || "", ctx.runner || ""); } catch (e) { /* ignore */ }
      } : null,
    });
  };

  /* ---------- RUN-10..12: Run detail + Answer + Gate + Accept/Reject/Cancel ---------- */
  window.openRunScreen = function openRunScreen(id, sheetToo) {
    openRunId = id;
    pendingAutoSheet = !!sheetToo;
    window.__runOpen = true;
    const el = $("v-run");
    if (!el) return;
    el.hidden = false;
    el.inert = false;
    el.setAttribute("aria-hidden", "false");
    el.classList.remove("off");
    setBgInertForRun(true);
    history.pushState({ run: id }, "");
    const existing = allRuns.find((x) => x.id === id);
    if (existing) {
      openRunData = { run: existing, checkpoints: [], events: [], loaded: false };
      renderRunScreen();
    } else {
      openRunData = null;
      el.innerHTML = `<header class="d-top"><button class="icon sl" type="button" data-ract="back" aria-label="Back">${ic("back")}</button><span class="d-code">Run</span></header><div class="list" aria-busy="true">${'<div class="sk"></div>'.repeat(3)}</div>`;
    }
    try { bridge("runDetail", id); } catch (e) { /* offline */ }
  };

  function setBgInertForRun(on) {
    ["board", "ft", "detail"].forEach((id) => { const e = $(id); if (e) e.inert = on; });
  }

  window.hideRunScreen = function hideRunScreen() {
    window.__runOpen = false;
    openRunId = null;
    openRunData = null;
    pendingAutoSheet = false;
    const el = $("v-run");
    if (el) { el.classList.add("off"); el.inert = true; el.setAttribute("aria-hidden", "true"); }
    setBgInertForRun(false);
    const t = tasks.find((x) => x.dir === openDir);
    if (openDir && t) applyAccent(hueFor(t.section || "working"));
    else if (currentView === "agents") applyAccent("agents");
    else {
      const cur = cols()[paneIdx >= 0 ? paneIdx : 0];
      if (cur) applyAccent(hueFor(cur.id));
    }
  };

  function cpHtml(c) {
    const dot = c.state === "completed" ? ic("check") : c.state === "working" ? '<span class="pulse" aria-hidden="true"></span>' : c.state === "failed" ? ic("x") : `<span aria-hidden="true">${c.n}</span>`;
    return `<li class="s-${esc(c.state)}"><span class="dot">${dot}</span><span class="grow">S${c.n} ${esc(c.title)}<small>${esc(c.state)}${c.commit ? ` <span class="mono">${esc(String(c.commit).slice(0, 7))}</span>` : ""}</small></span></li>`;
  }

  function renderRunScreen() {
    const el = $("v-run");
    if (!el || !openRunData || !openRunData.run) return;
    const r = openRunData.run;
    const cps = openRunData.checkpoints || [];
    const evs = openRunData.events || [];
    const t = taskForRun(r);
    applyAccent(t && t.section ? hueFor(t.section) : "agents");

    const stale = isStale(r, Date.now());
    const staleChip = stale ? `<span class="chip st-stale">${ic("warn")}stale</span>` : "";
    const att = attemptText(r.attempt, r.lost);
    const meta = [
      r.state === "running" ? `On ${r.worker || "worker"}, last beat ${agoText(r.beat_at, Date.now())}. Refreshes every 30 s.` : "",
      r.run_at ? `Starts ${fmtDT(r.run_at)}.` : "",
      att,
    ].filter(Boolean);

    const gate = gateOf(evs);
    const qText = lastQuestion(evs);
    const rec = runRecoveryState(r, cps);
    let callout = "";
    if (r.state === "needs-input") {
      callout = `<div class="callout q" role="note"><b>${gate ? `Gate ${esc(gate.g)} before S${gate.n}` : "The agent asks"}</b>${esc(gate ? "The worker waits before this step until you answer." : qText)}</div>`;
    } else if (rec.kind === "in-flight") {
      const ph = r.phase || "run";
      const phCopy = ph === "merge_close"
        ? ["Merging & closing", "Merging completed work to the base branch and closing the task."]
        : ph === "merge_continue"
          ? ["Merging & continuing", "Merging completed steps and preparing remaining steps in Plan."]
          : ["Splitting step", "Generating sub-steps for the blocked step."];
      callout = `<div class="callout info" role="note"><b>${esc(phCopy[0])}</b>${esc(phCopy[1])}</div>`;
    } else if (stale) {
      const mins = Math.max(1, Math.round((Date.now() - r.progress_at) / 60000));
      callout = `<div class="callout warn" role="note"><b>No progress for ${mins} min</b>Stale only warns. The run continues until its timeout.</div>`;
    } else if (r.state === "failed") {
      const reason = String(r.reason || "failed").trim();
      const isPlanRun = r.phase === "plan";
      callout = `<div class="callout err" role="note"><b>${isPlanRun ? "Plan generation failed" : "Failed"}</b><div class="err-log">${esc(reason)}</div>${isPlanRun ? "The task keeps its old plan. Generate the plan again from the task." : "The task went back to Plan with this reason as a note. Fix the plan, then start a new run."}</div>`
        + (r.log_tail ? `<p class="h3">Last output</p><pre class="mono callout info err-pre">${esc(r.log_tail)}</pre>` : "");
    } else if (r.state === "review" && (r.reason || r.log_tail)) {
      const reason = String(r.reason || "").trim();
      callout = (reason ? `<div class="callout warn" role="note"><b>Needs attention</b><div class="err-log">${esc(reason)}</div></div>` : "")
        + (r.log_tail ? `<p class="h3">Last output</p><pre class="mono callout info err-pre">${esc(r.log_tail)}</pre>` : "");
    }

    const checks = r.snapshot && Array.isArray(r.snapshot.checks) && r.snapshot.checks.length ? r.snapshot.checks.join(", ") : "none";
    const revBlock = r.state === "review"
      ? `<p class="meta"><span>Checks named for this run: ${esc(checks)}. Fix rounds used: ${r.fix_rounds || 0}.</span>${r.pr_url ? `<button class="btn text sl" type="button" data-ract="openpr" data-url="${esc(r.pr_url)}" style="padding:0">Open pull request</button>` : ""}</p>`
      : "";

    const evHtml = evs.length
      ? `<p class="h3">Events</p><ol class="ev">${evs.map((e) => `<li><time>${esc(e.at ? fmtDT(e.at).slice(11, 16) : "")}</time><span>${(e.kind === "question" || e.kind === "gate") ? `<span class="q"><span class="k">${esc(e.kind)}</span><br>${esc(e.text)}</span>` : e.kind === "answer" ? `<span class="a"><span class="k">your answer</span><br>${esc(e.text)}</span>` : `<span class="k">${esc(e.kind)}</span> ${esc(e.text || "")}`}</span></li>`).join("")}</ol>`
      : "";

    const infoBtn = `<button class="icon sl" type="button" data-ract="rec-info" aria-label="Explain actions">${ic("info")}</button>`;
    let bar = "";
    if (!openRunData.loaded && (r.state === "review" || r.state === "failed")) {
      bar = `<div class="bar"><div class="row"><button class="btn out wide sl" type="button" disabled>Loading steps\u2026</button></div></div>`;
    } else if (r.state === "needs-input") {
      bar = `<div class="bar"><div class="row"><button class="btn out sl" type="button" data-ract="cancel">Cancel run</button><button class="btn fill wide sl" type="button" data-ract="${gate ? "gate" : "answer"}">${gate ? "Approve or stop" : "Answer"}</button></div></div>`;
    } else if (rec.kind === "in-flight") {
      bar = `<div class="bar"><div class="row"><button class="btn out wide sl" type="button" data-ract="cancel">Stop recovery</button></div></div>`;
    } else if (r.state === "running" || r.state === "queued") {
      bar = `<div class="bar"><div class="row"><button class="btn out wide sl" type="button" data-ract="cancel">Cancel run</button></div></div>`;
    } else if (rec.kind === "clean-review") {
      const pBtn = rec.doneCount > 0
        ? `<button class="btn fill wide sl" type="button" data-ract="merge-close">Merge &amp; Close</button>`
        : `<button class="btn fill wide sl" type="button" data-ract="accept">${ic("check", "s")}Accept</button>`;
      bar = rec.doneCount > 0
        ? `<div class="bar"><div class="row"><button class="btn out sl" type="button" data-ract="reject">Reject</button>${pBtn}</div><div class="row"><button class="btn text wide sl" type="button" data-ract="accept">Accept without merging</button>${infoBtn}</div></div>`
        : `<div class="bar"><div class="row"><button class="btn out sl" type="button" data-ract="reject">Reject</button>${pBtn}${infoBtn}</div></div>`;
    } else if (rec.kind === "blocked-full-review") {
      const p2 = rec.doneCount > 0
        ? `<button class="btn out wide sl" type="button" data-ract="merge-close-warn">Merge &amp; Close</button>`
        : `<button class="btn out wide sl" type="button" data-ract="accept-warn">Accept</button>`;
      bar = `<div class="bar"><div class="row"><button class="btn fill wide sl" type="button" data-ract="resume">Resume</button>${p2}</div><div class="row"><button class="btn danger wide sl" type="button" data-ract="reject">Reject</button>${infoBtn}</div></div>`;
    } else if (rec.kind === "blocked-partial-review") {
      const squeezeRow2 = !rec.canSplit && rec.doneCount === 0;
      const pRow = rec.canSplit
        ? `<button class="btn fill wide sl" type="button" data-ract="split">Split S${rec.nextStepN}</button><button class="btn out wide sl" type="button" data-ract="resume">Resume</button>`
        : !rec.isRepoPlan && rec.atStepCap && rec.doneCount > 0
          ? `<button class="btn fill wide sl" type="button" data-ract="resume">Resume</button><button class="btn out wide sl" type="button" data-ract="merge-continue">Merge &amp; Continue</button>`
          : `<button class="btn fill wide sl" type="button" data-ract="resume">Resume</button>${squeezeRow2 ? infoBtn : ""}`;
      const sBtn = rec.doneCount > 0
        ? `<button class="btn out wide sl" type="button" data-ract="merge-sheet">Merge\u2026</button>`
        : `<button class="btn out wide sl" type="button" data-ract="accept-warn">Accept without merging</button>`;
      bar = `<div class="bar"><div class="row">${pRow}</div><div class="row">${sBtn}<button class="btn danger sl" type="button" data-ract="reject">Reject</button>${squeezeRow2 ? "" : infoBtn}</div></div>`;
    } else if (rec.kind === "failed") {
      const sBtn = rec.canSplit ? `<button class="btn out wide sl" type="button" data-ract="split">Split S${rec.nextStepN}</button>` : "";
      bar = rec.doneCount > 0
        ? `<div class="bar"><div class="row"><button class="btn fill wide sl" type="button" data-ract="resume">Resume</button>${sBtn}</div><div class="row"><button class="btn out wide sl" type="button" data-ract="merge-sheet">Merge\u2026</button>${infoBtn}</div></div>`
        : `<div class="bar"><div class="row"><button class="btn fill wide sl" type="button" data-ract="resume">Resume</button>${sBtn}${infoBtn}</div></div>`;
    }

    el.innerHTML = `<header class="d-top"><button class="icon sl" type="button" data-ract="back" aria-label="Back">${ic("back")}</button><span class="d-code">${esc(codeForRun(r))} run</span></header>`
      + `<div id="d-scroll" style="padding-bottom:${bar ? "calc(192px + var(--sab))" : "calc(32px + var(--sab))"}">`
      + `<div class="c-top">${runChipHtml(r)}${staleChip}</div><h1 class="d-title">${esc(nameForRun(r))}</h1>`
      + (meta.length ? `<p class="meta">${meta.map((m) => `<span>${esc(m)}</span>`).join("")}</p>` : "")
      + callout
      + (cps.length ? `<p class="h3">Steps</p><ol class="steps">${cps.map(cpHtml).join("")}</ol>` : "")
      + revBlock + evHtml
      + `<details class="more"><summary>Run details</summary><dl><dt>Runner</dt><dd>${esc(r.runner || "")}${r.agent ? `, agent ${esc(r.agent)}` : ""}</dd>${r.branch ? `<dt>Branch</dt><dd class="mono">${esc(r.branch)}</dd>` : ""}<dt>Run ID</dt><dd class="mono">${esc(r.id)}</dd></dl></details>`
      + `</div>${bar}`;
  }

  function openAnswerSheet(r, evs) {
    let text = "", busy = false, err = "";
    const q = lastQuestion(evs);
    function drawAns() {
      const n = byteCount(text), over = n > 2048;
      const html = `<h2 id="an-h">Answer the agent</h2><p class="lead">${esc(codeForRun(r))} ${esc(nameForRun(r))}</p>`
        + `<div class="callout q"><b>Question</b>${esc(q)}</div>`
        + `<label class="fl" for="ans-ta">Your answer</label>`
        + `<textarea id="ans-ta" rows="4" aria-describedby="ans-hl">${esc(text)}</textarea>`
        + `<p class="help" id="ans-hl"><span>The run goes back to the queue with your answer. You cannot edit it after Send.</span><span id="ans-cnt" class="${over ? "bad" : ""}">${n}/2048</span></p>`
        + (err ? `<p class="sh-err" id="ans-err">${esc(err)}</p>` : "")
        + `<div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button>`
        + `<button class="btn fill sl" type="button" id="ans-send" ${!canSendAnswer(text) || busy ? "disabled" : ""}>${busy ? '<span class="spin" aria-hidden="true"></span>Sending\u2026' : "Send answer"}</button></div>`;
      showSheet(html, {
        onInput: (e) => {
          if (e.target.id === "ans-ta") {
            text = e.target.value;
            const c = $("ans-cnt");
            const nb = byteCount(text);
            if (c) { c.textContent = `${nb}/2048`; c.className = nb > 2048 ? "bad" : ""; }
            const sb = $("ans-send");
            if (sb) sb.disabled = !canSendAnswer(text) || busy;
          }
        },
        onClick: (e) => {
          if (e.target.closest("#ans-send") && canSendAnswer(text) && !busy) {
            busy = true; err = "";
            drawAns();
            try { bridge("runAction", r.id, "answer", text); } catch (er) { window.onRunAction({ ok: false, error: "offline", action: "answer", id: r.id }); }
          }
        },
      }, { id: r.id, action: "answer", onFail: (m) => { busy = false; err = m; drawAns(); } });
    }
    drawAns();
  }

  function openGateSheet(r, cps, gate) {
    let stopMode = false, reason = "", busy = false, err = "";
    const prevDone = [...cps].reverse().find((c) => c.state === "completed");
    const doneTxt = prevDone ? `S${prevDone.n} ${prevDone.title}${prevDone.commit ? ` (${String(prevDone.commit).slice(0, 7)})` : ""}` : "None";
    function drawGate() {
      const code = codeForRun(r);
      const errHtml = err ? `<p class="sh-err">${esc(err)}</p>` : "";
      const body = stopMode
        ? `<div class="callout err"><b>Stop ends this run as failed</b>${esc(code)} goes back to Plan with the note \u201cRun failed: gate ${esc(gate.g)} not approved for S${gate.n}.\u201d Commits on the branch stay. Start a new run after you fix the plan.</div>`
          + `<label class="fl" for="gs-ta">Why stop? (saved in the run events)</label><textarea id="gs-ta" rows="2">${esc(reason)}</textarea>`
          + errHtml
          + `<div class="acts"><button class="btn text sl" type="button" data-gt="back" ${busy ? "disabled" : ""}>Back</button><button class="btn dfill sl" type="button" id="gt-stop" ${!stopAllowed(reason) || busy ? "disabled" : ""}>${busy ? '<span class="spin" aria-hidden="true"></span>Stopping\u2026' : "Stop the run"}</button></div>`
        : `<p class="help"><span>Approve runs S${gate.n} next. Stop the run ends it as failed.</span></p>${errHtml}<div class="acts"><button class="btn danger sl" type="button" data-gt="stopopen" ${busy ? "disabled" : ""}>Stop the run</button><button class="btn fill sl" type="button" data-gt="approve" ${busy ? "disabled" : ""}>${busy ? '<span class="spin" aria-hidden="true"></span>Approving\u2026' : `${ic("check", "s")}Approve S${gate.n}`}</button></div>`;
      showSheet(`<h2 id="gt-h">Approve S${gate.n}?</h2><p class="lead">Gate ${esc(gate.g)}: the plan marks this step as risky. The worker waits for you.</p><dl class="sum"><dt>Step</dt><dd>S${gate.n} ${esc(gate.t)}</dd><dt>Task</dt><dd>${esc(code)} ${esc(nameForRun(r))}</dd><dt>Done before</dt><dd>${esc(doneTxt)}</dd></dl>${body}`, {
        onInput: (e) => {
          if (e.target.id === "gs-ta") {
            reason = e.target.value;
            const b = $("gt-stop");
            if (b) b.disabled = !stopAllowed(reason) || busy;
          }
        },
        onClick: (e) => {
          if (busy) return;
          if (e.target.closest("[data-gt='stopopen']")) { stopMode = true; err = ""; drawGate(); }
          else if (e.target.closest("[data-gt='back']")) { stopMode = false; err = ""; drawGate(); }
          else if (e.target.closest("[data-gt='approve']")) {
            busy = true; err = "";
            drawGate();
            try { bridge("runAction", r.id, "approve", String(gate.n)); } catch (er) { window.onRunAction({ ok: false, error: "offline", action: "approve", id: r.id }); }
          } else if (e.target.closest("#gt-stop") && stopAllowed(reason)) {
            openDlg({
              h: "Stop and fail this run?",
              p: `The worker ends the run as failed and ${code} goes back to Plan with a note. Commits on the branch stay.`,
              ok: "Stop the run",
              cancel: "Keep waiting",
              danger: true,
              onClick: () => {
                closeDlg();
                busy = true; err = "";
                drawGate();
                try { bridge("runAction", r.id, "stop", reason); } catch (er) { window.onRunAction({ ok: false, error: "offline", action: "stop", id: r.id }); }
              },
            });
          }
        },
      }, { id: r.id, action: stopMode ? "stop" : "approve", onFail: (m) => { busy = false; err = m; drawGate(); } });
    }
    drawGate();
  }

  function openRejectSheet(r) {
    let reason = "";
    showSheet(`<h2 id="rj-h">Reject this result</h2><p class="lead">The task goes back to Plan. Your reason becomes a note on the task.</p><label class="fl" for="rj-ta">Reason (required)</label><textarea id="rj-ta" rows="3" aria-describedby="rj-hl">${esc(reason)}</textarea><p class="help" id="rj-hl"><span>Say what to change in the plan.</span><span id="rj-cnt">0/2000</span></p><div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button><button class="btn dfill sl" type="button" id="rj-go" disabled>Reject</button></div>`, {
      onInput: (e) => {
        if (e.target.id === "rj-ta") {
          reason = e.target.value;
          const c = $("rj-cnt");
          if (c) c.textContent = `${reason.length}/2000`;
          const b = $("rj-go");
          if (b) b.disabled = !canReject(reason);
        }
      },
      onClick: (e) => {
        if (e.target.closest("#rj-go") && canReject(reason)) {
          closeMSheet();
          try { bridge("runAction", r.id, "reject", reason); } catch (err) { window.onRunAction({ ok: false, error: "offline", action: "reject", id: r.id }); }
        }
      },
    });
  }

  function confirmAccept(r, warn) {
    const code = codeForRun(r);
    const reason = String(r.reason || "").trim();
    openDlg({
      h: warn ? `Accept ${code} anyway?` : `Accept and close ${code}?`,
      p: warn
        ? `This run has a warning: ${reason}. The task moves to Done without merging. This cannot be undone from the phone.`
        : "The task moves to Done and its status becomes done. This cannot be undone from the phone.",
      ok: "Accept", cancel: "Not yet", danger: !!warn,
      onClick: () => {
        closeDlg();
        try { bridge("runAction", r.id, "accept", ""); } catch (err) { window.onRunAction({ ok: false, error: "offline", action: "accept", id: r.id }); }
      },
    });
  }

  function openResumeSheet(r, rec) {
    let text = "", busy = false, err = "";
    function drawRes() {
      const n = byteCount(text), ok = canSendResume(text);
      const html = `<h2 id="rs-h">Resume run</h2><p class="lead">${esc(codeForRun(r))} ${esc(nameForRun(r))}</p>`
        + `<p class="callout info">Resumes from S${rec.nextStepN || 1} (${rec.doneCount} completed). Does not count against daily cap.</p>`
        + `<label class="fl" for="res-ta">Note for the worker (optional)</label>`
        + `<textarea id="res-ta" rows="3">${esc(text)}</textarea>`
        + `<p class="help"><span>Leave empty to retry as-is.</span><span id="res-cnt" class="${n > 2048 ? "bad" : ""}">${n}/2048</span></p>`
        + (err ? `<p class="sh-err" id="res-err">${esc(err)}</p>` : "")
        + `<div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button>`
        + `<button class="btn fill sl" type="button" id="res-go" ${!ok || busy ? "disabled" : ""}>${busy ? '<span class="spin" aria-hidden="true"></span>Queuing\u2026' : "Resume run"}</button></div>`;
      showSheet(html, {
        onInput: (e) => {
          if (e.target.id === "res-ta") {
            text = e.target.value;
            const nb = byteCount(text), c = $("res-cnt"), b = $("res-go");
            if (c) { c.textContent = `${nb}/2048`; c.className = nb > 2048 ? "bad" : ""; }
            if (b) b.disabled = !canSendResume(text) || busy;
          }
        },
        onClick: (e) => {
          if (e.target.closest("#res-go") && canSendResume(text) && !busy) {
            busy = true; err = ""; drawRes();
            try { bridge("resumeRun", r.id, text); } catch (er) { window.onRunAction({ ok: false, error: "offline", action: "resume", id: r.id }); }
          }
        },
      }, { id: r.id, action: "resume", onFail: (m) => { busy = false; err = m; drawRes(); } });
    }
    drawRes();
  }

  function openSplitSheet(r, cps, rec) {
    let mode = "auto", hint = "", parts = [{ title: "", body: "" }, { title: "", body: "" }], busy = false, err = "";
    const stepN = rec.nextStepN, totalCount = rec.totalCount;
    function drawSplit() {
      const n = byteCount(hint), ok = canSendSplit(mode, hint, parts, totalCount);
      const canAdd = totalCount - 1 + parts.length < 12;
      const body = mode === "auto"
        ? `<label class="fl" for="sp-hint">Hint for splitting (optional)</label><textarea id="sp-hint" rows="3">${esc(hint)}</textarea>`
          + `<p class="help"><span>Worker inspects the repo and splits S${stepN}.</span><span id="sp-cnt" class="${n > 2048 ? "bad" : ""}">${n}/2048</span></p>`
        : parts.map((p, i) => `<div class="sp-part"><div class="sp-hd"><span>Part ${i + 1}</span>`
          + (parts.length > 2 ? `<button class="btn text sl" type="button" data-sp-rm="${i}">Remove</button>` : "")
          + `</div><input class="tx" type="text" data-sp-t="${i}" placeholder="Step title (required)" value="${esc(p.title)}">`
          + `<textarea rows="2" data-sp-b="${i}" placeholder="Details (optional)" style="margin-top:8px">${esc(p.body)}</textarea></div>`).join("")
          + (canAdd ? `<button class="btn out sl" type="button" data-sp="add">+ Add part</button>` : "");
      const html = `<h2 id="sp-h">Split S${stepN}</h2><p class="lead">${esc(codeForRun(r))} ${esc(nameForRun(r))}</p>`
        + `<div class="opts" style="margin-bottom:16px"><button class="btn ${mode === "auto" ? "fill" : "out"} sl" type="button" data-sp-mode="auto">Auto (AI)</button>`
        + `<button class="btn ${mode === "manual" ? "fill" : "out"} sl" type="button" data-sp-mode="manual">Manual</button></div>`
        + body + (err ? `<p class="sh-err" id="sp-err">${esc(err)}</p>` : "")
        + `<div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button>`
        + `<button class="btn fill sl" type="button" id="sp-go" ${!ok || busy ? "disabled" : ""}>${busy ? '<span class="spin" aria-hidden="true"></span>Splitting\u2026' : `Split S${stepN}`}</button></div>`;
      showSheet(html, {
        onInput: (e) => {
          const t = e.target;
          if (t.id === "sp-hint") {
            hint = t.value;
            const nb = byteCount(hint), c = $("sp-cnt");
            if (c) { c.textContent = `${nb}/2048`; c.className = nb > 2048 ? "bad" : ""; }
          } else if (t.dataset && t.dataset.spT != null) parts[+t.dataset.spT].title = t.value;
          else if (t.dataset && t.dataset.spB != null) parts[+t.dataset.spB].body = t.value;
          const b = $("sp-go");
          if (b) b.disabled = !canSendSplit(mode, hint, parts, totalCount) || busy;
        },
        onClick: (e) => {
          const mb = e.target.closest("[data-sp-mode]");
          if (mb && !busy) { mode = mb.dataset.spMode; err = ""; drawSplit(); return; }
          if (e.target.closest("[data-sp='add']") && canAdd && !busy) { parts.push({ title: "", body: "" }); drawSplit(); return; }
          const rm = e.target.closest("[data-sp-rm]");
          if (rm && parts.length > 2 && !busy) { parts.splice(+rm.dataset.spRm, 1); drawSplit(); return; }
          if (e.target.closest("#sp-go") && canSendSplit(mode, hint, parts, totalCount) && !busy) {
            busy = true; err = "";
            if (activeSheet) activeSheet.action = `split_${mode}`;
            drawSplit();
            try { bridge("splitRun", r.id, stepN, mode, mode === "auto" ? hint : "", mode === "manual" ? JSON.stringify(parts) : "[]"); }
            catch (er) { window.onRunAction({ ok: false, error: "offline", action: `split_${mode}`, id: r.id }); }
          }
        },
      }, { id: r.id, action: `split_${mode}`, onFail: (m) => { busy = false; err = m; drawSplit(); } });
    }
    drawSplit();
  }

  function confirmMergeContinue(r, rec) {
    const base = baseBranchForRun(r);
    const br = r.branch || "impl/*";
    openDlg({
      h: `Merge ${rec.doneCount} step(s) to ${base}?`,
      p: `Pushes S1\u2013S${rec.doneCount} from ${br} onto ${base} and closes this run as done (it cannot be resumed). ${rec.remCount} remaining step(s) move to Plan for a new run.`,
      ok: `Merge to ${base}`, cancel: "Not yet", danger: true,
      onClick: () => {
        closeDlg();
        try { bridge("mergeRun", r.id, "continue"); } catch (err) { window.onRunAction({ ok: false, error: "offline", action: "merge_continue", id: r.id }); }
      },
    });
  }

  function openRecoveryInfoSheet(r, rec) {
    const base = baseBranchForRun(r);
    const br = r.branch || "impl/*";
    const items = [];
    if (rec.kind !== "clean-review") {
      const resumeDesc = rec.nextStepN ? `Retries from S${rec.nextStepN}` : "Re-runs the failed check";
      items.push(`<li><b>Resume</b><br><span style="color:var(--on-variant)">${resumeDesc} on <span class="mono">${esc(br)}</span> without touching <span class="mono">${esc(base)}</span>. Does not count against your daily cap.</span></li>`);
    }
    if (rec.canSplit) {
      items.push(`<li><b>Split S${rec.nextStepN}</b><br><span style="color:var(--on-variant)">Splits S${rec.nextStepN} into smaller steps on <span class="mono">${esc(br)}</span> and re-queues this run.</span></li>`);
    }
    if (rec.doneCount > 0 && rec.remCount > 0 && !rec.isRepoPlan) {
      items.push(`<li><b>Merge &amp; Continue</b><br><span style="color:var(--on-variant)">Pushes S1\u2013S${rec.doneCount} onto <span class="mono">${esc(base)}</span>, closes this run as done (cannot resume), and moves ${rec.remCount} step(s) to Plan for a new run (counts toward daily cap).</span></li>`);
    }
    if (rec.doneCount > 0) {
      items.push(`<li><b>Merge &amp; Close</b><br><span style="color:var(--on-variant)">Pushes S1\u2013S${rec.doneCount} onto <span class="mono">${esc(base)}</span>, deletes <span class="mono">${esc(br)}</span>, and closes the task.</span></li>`);
    }
    if (r.state === "review") {
      items.push(`<li><b>Accept without merging</b><br><span style="color:var(--on-variant)">Closes the task as done without pushing <span class="mono">${esc(br)}</span> to <span class="mono">${esc(base)}</span>.</span></li>`);
      items.push(`<li><b>Reject</b><br><span style="color:var(--on-variant)">Sends the task back to Plan with your note without merging.</span></li>`);
    }
    const html = `<h2 id="ri-h">What each action does</h2><p class="lead">${esc(codeForRun(r))} ${esc(nameForRun(r))}</p>`
      + `<div class="callout info"><b>Branch vs ${esc(base)}</b>Completed steps are already committed on <span class="mono">${esc(br)}</span>. Only Merge options push to <span class="mono">${esc(base)}</span>.</div>`
      + `<ul class="rv">${items.join("")}</ul>`
      + `<div class="acts"><button class="btn fill sl" type="button" data-msclose="1">Got it</button></div>`;
    showSheet(html, {});
  }

  function openMergeSheet(r, rec) {
    let busy = false, err = "";
    const base = baseBranchForRun(r);
    const br = r.branch || "impl/*";
    function drawMerge() {
      const canCont = rec.doneCount > 0 && rec.remCount > 0 && !rec.isRepoPlan;
      const contSub = rec.isRepoPlan
        ? "Not supported for repo-managed plans."
        : rec.remCount === 0
          ? "No remaining steps."
          : `Pushes S1\u2013S${rec.doneCount} to ${base}, closes this run as done (cannot resume), and moves ${rec.remCount} step(s) to Plan for a new run.`;
      const note = !rec.canSplit && rec.remCount > 0
        ? `<p class="lead">${esc(rec.isRepoPlan ? "Split is unavailable for repo-managed plans." : "Step limit (12) reached. Merge & Continue frees step slots if you need to split later.")}</p>` : "";
      const warnBox = `<div class="callout warn"><b>Merging pushes to ${esc(base)}</b>Completed steps already live on <span class="mono">${esc(br)}</span>. Merge options push them to <span class="mono">${esc(base)}</span> and end this run.</div>`;
      const accBtn = r.state === "review"
        ? `<button class="mg-opt sl" type="button" data-mg="accept" ${busy ? "disabled" : ""}><b>Accept without merging</b><small>Close task without pushing to ${esc(base)}.</small></button>` : "";
      const html = `<h2 id="mg-h">Merge options</h2><p class="lead">${esc(codeForRun(r))} ${esc(nameForRun(r))}</p>${note}${warnBox}`
        + `<button class="mg-opt sl" type="button" data-mg="continue" ${!canCont || busy ? "disabled" : ""}><b>Merge &amp; Continue</b><small>${esc(contSub)}</small></button>`
        + `<button class="mg-opt sl" type="button" data-mg="close" ${rec.doneCount === 0 || busy ? "disabled" : ""}><b>Merge &amp; Close</b><small>Pushes completed work to ${esc(base)}, deletes ${esc(br)}, and closes task.</small></button>`
        + accBtn + (err ? `<p class="sh-err" id="mg-err">${esc(err)}</p>` : "")
        + `<div class="acts"><button class="btn text sl" type="button" data-msclose="1">Cancel</button></div>`;
      showSheet(html, {
        onClick: (e) => {
          const b = e.target.closest("[data-mg]");
          if (!b || busy) return;
          const m = b.dataset.mg;
          if (m === "accept") { activeSheet = null; closeMSheet(); confirmAccept(r, !!(r.reason && String(r.reason).trim())); return; }
          if ((m === "continue" && !canCont) || (m === "close" && rec.doneCount === 0)) return;
          busy = true; err = "";
          if (activeSheet) activeSheet.action = `merge_${m}`;
          drawMerge();
          try { bridge("mergeRun", r.id, m); } catch (er) { window.onRunAction({ ok: false, error: "offline", action: `merge_${m}`, id: r.id }); }
        },
      }, { id: r.id, action: "merge_close", onFail: (m) => { busy = false; err = m; drawMerge(); } });
    }
    drawMerge();
  }

  $("v-run").addEventListener("click", (e) => {
    const b = e.target.closest("[data-ract]");
    if (!b || !openRunData) return;
    const a = b.dataset.ract;
    const r = openRunData.run;
    const cps = openRunData.checkpoints || [];
    const rec = runRecoveryState(r, cps);
    const code = codeForRun(r);
    if (a === "back") return history.back();
    if (a === "openpr") { try { bridge("openLink", b.dataset.url); } catch (err) { /* ignore */ } return; }
    if (a === "answer") return openAnswerSheet(r, openRunData.events);
    if (a === "gate") { const g = gateOf(openRunData.events); if (g) return openGateSheet(r, cps, g); }
    if (a === "reject") return openRejectSheet(r);
    if (a === "accept" || a === "accept-warn") return confirmAccept(r, a === "accept-warn");
    if (a === "resume") return openResumeSheet(r, rec);
    if (a === "split") return openSplitSheet(r, cps, rec);
    if (a === "rec-info") return openRecoveryInfoSheet(r, rec);
    if (a === "merge-sheet") return openMergeSheet(r, rec);
    if (a === "merge-continue") return confirmMergeContinue(r, rec);
    if (a === "merge-close") { try { bridge("mergeRun", r.id, "close"); } catch (err) { window.onRunAction({ ok: false, error: "offline", action: "merge_close", id: r.id }); } return; }
    if (a === "merge-close-warn") {
      return openDlg({
        h: `Merge and close ${code}?`,
        p: `This run has a warning: ${String(r.reason || "").trim()}. Merge completed work and close ${code}?`,
        ok: "Merge & Close", cancel: "Not yet", danger: true,
        onClick: () => {
          closeDlg();
          try { bridge("mergeRun", r.id, "close"); } catch (err) { window.onRunAction({ ok: false, error: "offline", action: "merge_close", id: r.id }); }
        },
      });
    }
    if (a === "cancel") {
      const isRec = isRecoveryPhase(r.phase);
      return openDlg({
        h: isRec ? `Stop recovery for ${code}?` : `Cancel the ${code} run?`,
        p: isRec
          ? "The worker stops at its next beat. Completed checkpoints and branch stay, and the run returns to Review."
          : "The worker stops at its next beat. Commits on the branch stay. A task in Run goes back to Ready.",
        ok: isRec ? "Stop recovery" : "Cancel run",
        cancel: isRec ? "Keep waiting" : "Keep running",
        danger: true,
        onClick: () => {
          closeDlg();
          try { bridge("runAction", r.id, "cancel", ""); } catch (err) { window.onRunAction({ ok: false, error: "offline", action: "cancel", id: r.id }); }
        },
      });
    }
  });

  window.onRuns = (res) => {
    if (!res || !res.ok || !Array.isArray(res.runs)) return;
    if (res.state === "") {
      allRuns = res.runs;
      indexRuns(allRuns);
      if (res.next_cursor != null) {
        ["needs-input", "review", "running", "queued"].forEach((s) => { try { bridge("listRuns", s); } catch (e) { /* ignore */ } });
      }
      if (pendingConflictCheckTaskId) {
        const tid = pendingConflictCheckTaskId;
        pendingConflictCheckTaskId = null;
        const found = allRuns.find((r) => r.task_id === tid && ACTIVE_STATES.has(r.state));
        const ev = startErrorView({ error: "conflict" }, found || null);
        snack(`${ev.title}. ${ev.fix}`, {
          err: true,
          actionLabel: ev.openRun ? "Open" : null,
          onAction: ev.openRun ? () => openRunScreen(ev.openRun.id, false) : null,
        });
      }
    } else {
      const byId = Object.fromEntries(allRuns.filter((r) => r.state !== res.state).map((r) => [r.id, r]));
      res.runs.forEach((r) => { byId[r.id] = r; });
      allRuns = Object.values(byId);
      indexRuns(allRuns);
    }
    if (currentView === "agents") window.renderAgentsView();
    if (currentView === "tasks") render();
  };

  window.onRunDetail = (res) => {
    if (!res || !res.ok || !res.run) {
      pendingUndoCheck = false;
      pendingAutoSheet = false;
      return;
    }
    if (pendingUndoCheck && res.run.id === lastStartedRunId) {
      pendingUndoCheck = false;
      const plan = undoPlan(res.run.state);
      if (plan === "cancel") {
        try { bridge("runAction", res.run.id, "cancel", ""); } catch (e) { /* ignore */ }
      } else {
        snack(`Already ${res.run.state}. Open the run to cancel it.`, {
          actionLabel: "Open",
          onAction: () => openRunScreen(res.run.id, false),
        });
      }
      return;
    }
    const prev = allRuns.find((x) => x.id === res.run.id) || (openRunData && openRunData.run && openRunData.run.id === res.run.id ? openRunData.run : null);
    allRuns = [res.run].concat(allRuns.filter((x) => x.id !== res.run.id));
    indexRuns(allRuns);
    if (currentView === "agents") window.renderAgentsView();
    if (currentView === "tasks") render();
    if (prev && isRecoveryPhase(prev.phase) && (res.run.phase || "run") === "run" && (res.run.state === "done" || res.run.state === "review")) {
      try { bridge("listRuns", ""); } catch (e) { /* ignore */ }
      syncNow();
    }
    if (openRunId === res.run.id) {
      openRunData = { run: res.run, checkpoints: res.checkpoints || [], events: res.events || [], loaded: true };
      renderRunScreen();
      if (pendingAutoSheet) {
        pendingAutoSheet = false;
        if (res.run.state === "needs-input") {
          const g = gateOf(openRunData.events);
          if (g) openGateSheet(res.run, openRunData.checkpoints, g);
          else openAnswerSheet(res.run, openRunData.events);
        }
      }
    }
  };

  window.onRunAction = (res) => {
    const sameSheet = activeSheet && (!res || ((!res.id || res.id === activeSheet.id) && (!res.action || res.action === activeSheet.action)));
    if (!res || !res.ok) {
      if (res && res.error === "conflict") {
        if (!msheetOpen || !activeSheet || sameSheet) { activeSheet = null; if (msheetOpen) closeMSheet(); }
        snack("The run moved on. Someone answered or cancelled it on another device.", { err: true });
        if (openRunId) { try { bridge("runDetail", openRunId); } catch (e) { /* ignore */ } }
        try { bridge("listRuns", ""); } catch (e) { /* ignore */ }
        return;
      }
      const msg = (res && res.message) || (res && res.error === "too_large" ? "Input is too long." : res && res.error) || "Action failed";
      if (msheetOpen && sameSheet && activeSheet.onFail) activeSheet.onFail(msg);
      snack(msg, { err: true });
      return;
    }
    if (msheetOpen && activeSheet && !sameSheet) return;
    activeSheet = null;
    if (msheetOpen) closeMSheet();
    const r = allRuns.find((x) => x.id === res.id) || (openRunData && openRunData.run);
    const code = codeForRun(r);
    const msgs = {
      answer: "Answer sent. The run is queued again.",
      approve: "Approved. The run is queued.",
      stop: `Run stopped. ${code} failed at the gate and is back in Plan.`,
      accept: `Accepted. ${code} is done.`,
      reject: `Rejected. ${code} is back in Plan with your note.`,
      cancel: res.state === "review" ? "Recovery stopped. Returned to Review." : `Run cancelled. ${code} is back in Ready.`,
      resume: "Run queued to resume.",
      merge_close: "Merge queued. The task will close when checks pass.",
      merge_continue: "Partial merge queued: pushing to base branch, ending run, and moving remaining steps to Plan.",
      split_auto: "Split queued. The worker will break down the step.",
      split_manual: "Step split. The run is queued.",
    };
    snack(msgs[res.action] || "Done.");
    if (openRunId === res.id) { try { bridge("runDetail", res.id); } catch (e) { /* ignore */ } }
    try { bridge("listRuns", ""); } catch (e) { /* ignore */ }
    syncNow();
  };

  window.onSyncRuns = function onSyncRuns() {
    loadProjects();
    const openR = openRunData && openRunData.run;
    const openPhase = openR ? (openR.phase || "run") : "run";
    const planBusy = allRuns.some((r) => r.phase === "plan" && (r.state === "queued" || r.state === "running"));
    if (currentView === "agents" || planBusy || (openR && (openPhase !== "run" || openR.state === "queued" || openR.state === "running"))) {
      try { bridge("listRuns", ""); } catch (e) { /* ignore */ }
    } else {
      try {
        bridge("listRuns", "needs-input");
        bridge("listRuns", "review");
      } catch (e) { /* ignore */ }
    }
    if (openRunId) {
      try { bridge("runDetail", openRunId); } catch (e) { /* ignore */ }
    }
  };

  const agentsEl = $("v-agents");
  if (agentsEl) {
    agentsEl.addEventListener("scroll", () => {
      if (currentView === "agents") document.documentElement.classList.toggle("col", agentsEl.scrollTop > 80);
    }, { passive: true });
  }

  loadCachedRuns();
  loadProjects();
})();
