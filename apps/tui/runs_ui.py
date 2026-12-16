"""Runs, Queue, Worker, Review & Delegate TUI views for ntkanban (API mode)."""
import re

RST = "\x1b[0m"
BOLD = "\x1b[1m"
INK = "\x1b[38;2;232;232;236m"
SOFT = "\x1b[38;2;166;166;176m"
FAINT = "\x1b[38;2;92;92;104m"
ACC = "\x1b[38;2;143;163;255m"
RED = "\x1b[38;2;224;104;92m"
AMBER = "\x1b[38;2;224;169;79m"
GREEN = "\x1b[38;2;111;191;122m"
BLUE = "\x1b[38;2;127;184;224m"
PURPLE = "\x1b[38;2;184;148;255m"
SEL = "\x1b[48;2;35;41;58m"

STATE_STYLE = {
    "review": (PURPLE, "● review"),
    "running": (BLUE, "⟳ running"),
    "needs-input": (AMBER, "? needs-in"),
    "queued": (SOFT, "◷ queued"),
    "failed": (RED, "✕ failed"),
    "done": (GREEN, "✓ done"),
    "cancelled": (FAINT, "— cancel"),
}

RUNNERS = [
    ("runner-a", "builder"),
    ("runner-b", "crew-builder"),
    ("runner-b", "crew-reviewer"),
]
MODELS = ["sonnet", "opus", "haiku"]


def _vis(s):
    return len(re.sub(r"\x1b\[[0-9;]*m", "", s))


def _one_line(s):
    return " ".join((s or "").split())


def _trunc(s, w):
    s = _one_line(s)
    return s if len(s) <= w else (s[: max(w - 1, 0)] + "…" if w >= 1 else "")


def _pad(s, w):
    n = _vis(s)
    return s + " " * (w - n) if n < w else s


def _trunc_ansi(s, w):
    if _vis(s) <= w:
        return s
    plain = re.sub(r"\x1b\[[0-9;]*m", "", s)
    return _trunc(plain, w)


def short_id(run_id):
    return (run_id or "")[-6:]


def runs_for_task(runs, task_id):
    return [r for r in runs if r.get("task_id") == task_id]


def latest_run(runs, task_id):
    for r in runs:
        if r.get("task_id") == task_id:
            return r
    return None


def run_badge(run):
    if not run:
        return ""
    col, label = STATE_STYLE.get(run.get("state"), (FAINT, run.get("state") or ""))
    return f"{col}{label} {short_id(run.get('id'))}{RST}"


def filter_runs(runs, flt, task_id=None):
    if flt == "task" and task_id:
        return [r for r in runs if r.get("task_id") == task_id]
    if flt == "review":
        return [r for r in runs if r.get("state") == "review"]
    if flt == "active":
        return [r for r in runs if r.get("state") in ("running", "queued")]
    if flt == "needs-input":
        return [r for r in runs if r.get("state") == "needs-input"]
    return list(runs)


def runs_summary_pill(runs):
    if not runs:
        return ""
    rev = sum(1 for r in runs if r.get("state") == "review")
    act = sum(1 for r in runs if r.get("state") in ("running", "queued"))
    ni = sum(1 for r in runs if r.get("state") == "needs-input")
    bits = []
    if rev:
        bits.append(f"{PURPLE}{rev} rev{RST}")
    if act:
        bits.append(f"{BLUE}{act} act{RST}")
    if ni:
        bits.append(f"{AMBER}{ni} ask{RST}")
    return " ".join(bits)


def render_runs_screen(runs, tasks_by_id, sel_idx, flt, filter_task_id, detail_cache, status, size):
    W, H = size
    rows = filter_runs(runs, flt, filter_task_id)
    sel_idx = max(0, min(sel_idx, len(rows) - 1)) if rows else 0
    sel_run = rows[sel_idx] if rows else None

    # Header
    ft = tasks_by_id.get(filter_task_id) if filter_task_id else None
    flabels = [
        ("all", f"All({len(runs)})"),
        *( [("task", f"{ft.get('code') or 'Task'}({len(runs_for_task(runs, filter_task_id))})")] if ft else [] ),
        ("review", "Review"),
        ("active", "Active"),
        ("needs-input", "Needs-In"),
    ]
    pills = []
    for k, lab in flabels:
        if k == flt:
            pills.append(f"{ACC}{BOLD}[{lab}]{RST}")
        else:
            pills.append(f"{SOFT}{lab}{RST}")
    import tui
    head_r = f"{FAINT}{_trunc(status, 28)}{RST} " if status else f"{GREEN}● hub{RST} "
    out = [tui.header("runs", W, head_r), " " + _pad(_trunc_ansi("  ".join(pills), W - 2), W - 2)]

    body_h = max(H - 3, 4)
    left_w = max(min(int(W * 0.50), W - 28), 24)
    right_w = max(W - left_w - 3, 20)

    # Left pane: runs list
    left = [f"{FAINT}RUN    STATE      TASK   TITLE{RST}"]
    if not rows:
        left.append(f"{FAINT}(no runs in this filter){RST}")
    else:
        win_h = max(body_h - 1, 1)
        start = max(0, min(sel_idx - win_h // 2, len(rows) - win_h))
        for i in range(start, min(start + win_h, len(rows))):
            r = rows[i]
            t = tasks_by_id.get(r.get("task_id"), {})
            sid = short_id(r.get("id"))
            st_col, st_txt = STATE_STYLE.get(r.get("state"), (FAINT, r.get("state") or "-"))
            code = t.get("code") or "----"
            title = _trunc(t.get("title") or r.get("task_id") or "", max(left_w - 26, 8))
            base = SEL if i == sel_idx else ""
            mark = f"{ACC}▌{RST}" if i == sel_idx else " "
            line = f"{mark}{base}{ACC}{sid:<6}{RST}{base} {st_col}{st_txt:<10}{RST}{base} {SOFT}{code:<5}{RST}{base} {INK}{title}{RST}"
            left.append(_pad(line, left_w) + RST)

    # Right pane: selected run detail
    right = []
    if sel_run:
        t = tasks_by_id.get(sel_run.get("task_id"), {})
        rid = sel_run.get("id")
        det = detail_cache.get(rid) or {}
        cps = det.get("checkpoints") or []
        evs = det.get("events") or []
        st_col, st_txt = STATE_STYLE.get(sel_run.get("state"), (FAINT, sel_run.get("state") or "-"))
        right.append(f"{BOLD}{INK}Run {short_id(rid)}{RST}  {st_col}{st_txt}{RST}  {FAINT}epoch {sel_run.get('epoch', 0)}{RST}")
        right.append(f"{FAINT}Task:{RST}   {ACC}{t.get('code', '')}{RST} {INK}{_trunc(t.get('title', ''), right_w - 14)}{RST}")
        right.append(f"{FAINT}Runner:{RST} {INK}{sel_run.get('runner') or '-'}{RST} · {SOFT}{sel_run.get('agent') or '-'}{RST} · {SOFT}{sel_run.get('model') or '-'}{RST}")
        right.append(f"{FAINT}Worker:{RST} {INK}{sel_run.get('worker') or '—'}{RST}   {FAINT}Branch:{RST} {BLUE}{_trunc(sel_run.get('branch') or '—', right_w - 28)}{RST}")
        if sel_run.get("reason"):
            right.append(f"{RED}Reason: {_trunc(sel_run['reason'], right_w - 8)}{RST}")
        if cps:
            right.append("")
            right.append(f"{FAINT}CHECKPOINTS ({sum(1 for c in cps if c.get('state')=='completed')}/{len(cps)}){RST}")
            for c in cps[:6]:
                icon = f"{GREEN}✓{RST}" if c.get("state") == "completed" else f"{BLUE}⟳{RST}" if c.get("state") == "running" else f"{FAINT}·{RST}"
                sha = (c.get("commit") or "")[:7]
                right.append(f"  {icon} S{c.get('n')}: {_trunc(c.get('title') or '', right_w - 18)} {FAINT}{sha}{RST}")
        if evs:
            right.append("")
            right.append(f"{FAINT}RECENT EVENTS{RST}")
            for ev in evs[-4:]:
                ev_txt = f"{ev.get('kind')}: {ev.get('text')}"
                right.append(f"  {SOFT}{_trunc(ev_txt, right_w - 4)}{RST}")
    else:
        right.append(f"{FAINT}No run selected.{RST}")

    for y in range(body_h):
        l = _pad(_trunc_ansi(left[y], left_w) if y < len(left) else "", left_w)
        r = _pad(_trunc_ansi(right[y], right_w) if y < len(right) else "", right_w)
        out.append(f" {l} {FAINT}│{RST} {r}")

    # Footer hints
    acts = [f"{SOFT}{BOLD}j/k{RST} {FAINT}select{RST}", f"{SOFT}{BOLD}f{RST} {FAINT}filter{RST}"]
    if sel_run:
        st = sel_run.get("state")
        if st == "review":
            acts += [f"{GREEN}{BOLD}a{RST} {FAINT}accept{RST}", f"{RED}{BOLD}x{RST} {FAINT}reject{RST}"]
        elif st == "needs-input":
            acts.append(f"{AMBER}{BOLD}w{RST} {FAINT}answer{RST}")
        elif st == "failed":
            acts.append(f"{ACC}{BOLD}r{RST} {FAINT}retry{RST}")
        elif st in ("queued", "running"):
            acts.append(f"{RED}{BOLD}c{RST} {FAINT}cancel{RST}")
    acts.append(f"{SOFT}{BOLD}Esc{RST} {FAINT}board{RST}")
    foot = " " + "  ".join(acts)
    out.append(_pad(foot, W))
    while len(out) < H:
        out.insert(-1, " " * W)
    return "\x1b[H" + "\x1b[K\n".join(out[:H]) + "\x1b[K"


def render_modal(modal, W, H):
    """Render an inline TUI modal (prompt input for reject/answer, or delegate picker)."""
    bw = min(64, W - 6)
    iw = bw - 4
    kind = modal.get("kind")
    lines = []
    if kind in ("reject", "answer"):
        title = f"{RED}✕ Reject Run {short_id(modal['run_id'])}{RST}" if kind == "reject" else f"{AMBER}? Answer Run {short_id(modal['run_id'])}{RST}"
        lines.append(f"{BOLD}{title}{RST}")
        lines.append("")
        lines.append(f"{SOFT}{'Reason (required):' if kind == 'reject' else 'Your answer:'}{RST}")
        buf = modal.get("text", "")
        lines.append(f"{INK}> {_trunc(buf, iw - 4)}{AMBER}█{RST}")
        lines.append("")
        lines.append(f"{SOFT}{BOLD}Enter{RST} {FAINT}submit   {SOFT}{BOLD}Esc{RST} {FAINT}cancel{RST}")
    elif kind == "delegate":
        t = modal["task"]
        ri, mi = modal["runner_idx"], modal["model_idx"]
        runner, agent = RUNNERS[ri]
        model = MODELS[mi]
        lines.append(f"{BOLD}{ACC}▶ Delegate & Queue Run — {t.get('code', '')}{RST}")
        lines.append(f"{INK}{_trunc(t.get('title', ''), iw)}{RST}")
        lines.append("")
        lines.append(f"{SOFT}Runner / Agent:{RST}  {ACC}◀ {runner} : {agent} ▶{RST}  {FAINT}(h/l){RST}")
        lines.append(f"{SOFT}Model:{RST}           {ACC}◀ {model} ▶{RST}  {FAINT}(m){RST}")
        lines.append("")
        lines.append(f"{GREEN}{BOLD}Enter{RST} {FAINT}delegate + queue   {SOFT}{BOLD}Esc{RST} {FAINT}cancel{RST}")
    import tui
    box = tui.panel(lines, bw, len(lines) + 2)
    return box, bw
