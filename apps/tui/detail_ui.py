"""Task detail popup (Enter on a card): tabs Details, Body, Spec, Plan, Files, Runs.

Data comes lazily from the hub: GET /tasks/:id on open (task, docs index, runs summary), GET /tasks/:id/docs/:kind
when a doc tab opens (spec, plan, attach:<name>). The popup only says what it needs (`needs`); the caller fetches
and stores the reply in st["data"] (or a message in st["err"]). Keys return an action tuple for the caller."""
from datetime import date, datetime, timezone

import tui
from tui import ACC, AMBER, BOLD, FAINT, GREEN, ID, INK, RED, RST, SOFT, VIOLET, BLUE

TABS = ["Details", "Body", "Spec", "Plan", "Files", "Runs"]
PRI_C = {"high": RED, "med": AMBER, "low": BLUE, "High": RED, "Med": AMBER, "Low": BLUE}
RUN_C = {"review": AMBER, "running": BLUE, "needs-input": ACC, "failed": RED, "done": GREEN, "queued": FAINT, "cancelled": FAINT}
EDIT_TABS = (1, 2, 3, 4)


def new(row):
    return {"id": row["id"], "tab": 0, "scroll": [0] * 6, "more": False, "file": 0, "run": 0,
            "data": {}, "err": {}, "loading": set(), "pending": {}}


def geom(W, H):
    w, h = min(W - 4, 88), min(H - 3, 28)
    return {"w": w, "h": h, "x": max(0, (W - w) // 2), "y": 1, "iw": w - 4, "VH": max(h - 6, 1)}  # 4 head rows + 2 border rows


def tab_bar(st, iw):
    """(tab row, underline row, spots [(x0, x1, tab index)]) for the tab strip, x relative to the content column.
    Inactive: dim digit + soft label (both >= 4.5:1 on the panel). Active: bold accent label over a heavy accent underline."""
    top, under, spots, x = "", "", [], 0
    for i, name in enumerate(TABS):
        on = i == st["tab"]
        cell = len(name) + 4  # " 1 Name "
        top += (tui.ACC + BOLD + f" {i + 1} {name} " + RST) if on else (" " + FAINT + str(i + 1) + " " + RST + SOFT + name + RST + " ")
        under += (tui.ACC + "━" * cell if on else tui.BORDER + "─" * cell) + RST
        spots.append((x, x + cell, i)); x += cell
    return top, under + tui.BORDER + "─" * max(0, iw - x) + RST, spots


def hit(W, H, x, y, st=None):
    """What is under screen cell (x, y): ("tab", i), ("in",) for any other popup cell (border included), None outside."""
    g = geom(W, H)
    if not (g["x"] <= x < g["x"] + g["w"] and g["y"] <= y < g["y"] + g["h"]):
        return None
    if g["y"] + 3 <= y <= g["y"] + 4:
        for x0, x1, i in tab_bar(st or {"tab": -1}, g["iw"])[2]:
            if x0 <= x - g["x"] - 2 < x1:
                return ("tab", i)
    return ("in",)


def task(st):
    return ((st["data"].get("task") or {}).get("task")) or {}


def attachments(st):
    return [d for d in (st["data"].get("task") or {}).get("docs") or [] if d.get("kind") == "attach" and d.get("name")]


def doc_kind(st):
    """Hub doc kind for the current tab: body, spec, plan or attach:<name>; None when the tab has no text to edit."""
    t = st["tab"]
    if t == 1:
        return "body"
    if t in (2, 3):
        return TABS[t].lower()
    if t == 4:
        a = attachments(st)
        return f"attach:{a[min(st['file'], len(a) - 1)]['name']}" if a else None
    return None


def needs(st):
    """Data keys still missing for the open tab: "task" and "doc:<kind>"."""
    want = ["task"]
    if "task" in st["data"]:
        k = doc_kind(st)
        if k and k != "body":
            want.append("doc:" + k)
    return [w for w in want if w not in st["data"] and w not in st["err"] and w not in st["loading"]]


def runs_of(st, ctx):
    rs = (st["data"].get("task") or {}).get("runs")
    if rs is None:
        rs = [r for r in ctx.get("runs") or [] if r.get("task_id") == st["id"]]
    return list(rs)


def _when(v):
    """ISO text or ms epoch -> 'YYYY-MM-DD HH:MM' (UTC). Empty for None."""
    if v is None or v == "":
        return ""
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v / 1000, timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        return str(v).replace("T", " ")[:16] + ("Z" if "T" in str(v) else "")
    except (ValueError, OSError, OverflowError):
        return str(v)


def _status(st, key):
    if key in st["loading"] or (key not in st["data"] and key not in st["err"]):
        return [FAINT + "loading from the hub…" + RST]
    if key in st["err"]:
        return [AMBER + tui.trunc(st["err"][key], 70) + RST]
    return None


def details(st, row, iw, ctx):
    t = task(st)
    L = []
    L += tui.field("next action", t.get("next_action") or row.get("next") or "(none)", iw)
    L += tui.field("done when", t.get("done_when") or row.get("done") or "(none)", iw)
    blocked = t.get("blocked_by") or []
    codes = ctx.get("codes") or {}
    if blocked:
        b = codes.get(blocked[0]) or {}
        more = f"  +{len(blocked) - 1}" if len(blocked) > 1 else ""
        L.append(tui.field1("blocked by", ID + (b.get("code") or blocked[0][-6:]) + RST + INK + "  " + tui.trunc(b.get("title", ""), iw - 30) + RST + FAINT + more + RST))
    L.append("")
    due = (t.get("due") or row.get("due") or "")[:10]
    dtxt = INK + due + RST if due else FAINT + "none" + RST
    if due:
        try:
            n = (date.fromisoformat(due) - (ctx.get("today") or date.today())).days
            dtxt += FAINT + ("  today" if n == 0 else f"  in {n} days" if n > 0 else "  ") + RST + (RED + f"{-n} days late" + RST if n < 0 else "")
        except ValueError:
            pass
    L.append(tui.field1("due", dtxt))
    runs = runs_of(st, ctx)
    if t.get("delegate"):
        d = GREEN + "yes" + RST + FAINT + "  " + (t.get("runner") or "project default") + RST
        if runs:
            d += FAINT + ", latest run " + RST + RUN_C.get(runs[0].get("state"), SOFT) + str(runs[0].get("state")) + RST
        L.append(tui.field1("delegate", d))
    elif t:
        L.append(tui.field1("delegate", FAINT + "no  (s starts a run, d delegates)" + RST))
    if t:
        L.append(tui.field1("project", INK + (t.get("project") or "-") + RST))
        L += ["", tui.field1("updated", SOFT + (_when(t.get("updated")) or "-") + RST)]
    s = _status(st, "task")
    if s:
        L += [""] + s
    if st["more"]:
        L += ["",
              tui.field1("created", SOFT + (_when(t.get("created")) or "-") + RST),
              tui.field1("last worked", SOFT + (_when(t.get("last_worked")) or "-") + RST),
              tui.field1("section", INK + (row.get("section") or "-") + RST + FAINT + "  profile " + RST + INK + (row.get("profile") or "-") + RST
                         + FAINT + "  on deck " + RST + (ACC + "◆ yes" if row.get("deck") else FAINT + "no") + RST),
              tui.field1("model", INK + (t.get("model") or "-") + RST + FAINT + "  checks " + RST + INK + (", ".join(t.get("checks") or []) or "-") + RST),
              tui.field1("revisions", FAINT + "body " + RST + SOFT + str(t.get("body_rev", "-")) + RST + "".join(
                  FAINT + f"  {d.get('kind') if d.get('kind') != 'attach' else d.get('name')} " + RST + SOFT + str(d.get("rev")) + RST
                  for d in ((st["data"].get("task") or {}).get("docs") or [])[:3]) + FAINT + "  task " + RST + SOFT + str(t.get("rev", "-")) + RST),
              tui.field1("ids", SOFT + str(st["id"]) + RST + FAINT + "  code " + RST + ID + (row.get("code") or "-") + RST)]
    else:
        L += ["", FAINT + "m shows 6 more fields" + RST]
    return L


def _doc_lines(st, key, w, what):
    s = _status(st, key)
    if s:
        return s
    d = st["data"][key]
    if not d or d.get("missing"):
        return [FAINT + f"No {what} yet. e writes one." + RST]
    head = FAINT + f"rev {d.get('rev', '-')}" + (f"  by {d.get('updated_by')}" if d.get("updated_by") else "") + (f"  {_when(d.get('updated'))}" if d.get("updated") else "") + RST
    return [head, ""] + tui.md(d.get("text") or "", w)


def mouse(st, W, H, kind, x, y):
    """Mouse event on the open popup -> ("close",) | ("tab", i) | ("scroll", +-3) | None (no-op).
    A click outside the popup closes it; a click inside (border included) never does, a tab label picks that tab."""
    if kind in ("wheel_up", "wheel_down"):
        return ("scroll", 3 if kind == "wheel_down" else -3)
    if kind != "down":
        return None
    h = hit(W, H, x, y, st)
    return ("close",) if h is None else h if h[0] == "tab" else None


def content(st, row, W, H, ctx):
    g = geom(W, H)
    iw, w = g["iw"], g["iw"] - 2
    tab = st["tab"]
    if tab == 0:
        return details(st, row, w, ctx)
    s = _status(st, "task")
    if s:
        return s
    if tab == 1:
        body = task(st).get("body") or ""
        if not body.strip():
            return [FAINT + "Empty body. e writes one." + RST]
        return [FAINT + f"rev {task(st).get('body_rev', '-')}" + RST, ""] + tui.md(body, w)
    if tab in (2, 3):
        return _doc_lines(st, "doc:" + TABS[tab].lower(), w, TABS[tab].lower() + " doc")
    if tab == 4:
        a = attachments(st)
        if not a:
            return [FAINT + "No attachments. PUT /v1/tasks/:id/docs/attach:NAME adds one (see docs/api.md)." + RST]
        st["file"] = min(st["file"], len(a) - 1)
        L = [FAINT + BOLD + "  " + "Name".ljust(24) + "Size".ljust(10) + "Updated by" + RST]
        for i, d in enumerate(a):
            on = i == st["file"]
            size = d.get("size")
            sz = f"{size / 1024:.1f} KB" if isinstance(size, (int, float)) and size >= 1024 else f"{size} B" if size is not None else "-"
            L.append(tui.selrow(on, (ACC + "▌" + RST if on else " ") + " " + INK + BOLD + tui.trunc(d["name"], 22).ljust(24) + RST
                                + FAINT + sz.ljust(10) + RST + SOFT + tui.trunc(d.get("updated_by") or "-", 16) + RST, w))
        L += ["", SOFT + BOLD + a[st["file"]]["name"] + RST, ""]
        return L + _doc_lines(st, "doc:attach:" + a[st["file"]]["name"], w, "text")
    runs = runs_of(st, ctx)
    if not runs:
        return [FAINT + "No runs yet. s starts one, d delegates." + RST]
    st["run"] = min(st["run"], len(runs) - 1)
    L = [FAINT + BOLD + "  " + "Run".ljust(10) + "State".ljust(13) + "Runner".ljust(12) + "Started" + RST]
    for i, r in enumerate(runs):
        on = i == st["run"]
        started = _when(r.get("started_at") or r.get("queued_at") or r.get("run_at"))
        L.append(tui.selrow(on, (ACC + "▌" + RST if on else " ") + " " + INK + BOLD + ("…" + str(r.get("id", ""))[-6:]).ljust(10) + RST
                            + RUN_C.get(r.get("state"), SOFT) + str(r.get("state") or "-").ljust(13) + RST
                            + SOFT + tui.trunc(r.get("runner") or "-", 11).ljust(12) + started + RST, w))
    r = runs[st["run"]]
    note = r.get("reason") or r.get("result") or ""
    L.append("")
    if note:
        L += tui.field("note", str(note), w)
    if r.get("branch"):
        L.append(tui.field1("branch", BLUE + tui.trunc(r["branch"], w - 14) + RST))
    if r.get("attempt") is not None:
        L.append(tui.field1("attempt", SOFT + str(r["attempt"]) + RST))
    return L


def hints(st):
    h = [("Tab", "tab"), ("j k", "scroll")]
    t = st["tab"]
    if t == 0:
        h.append(("m", "less" if st["more"] else "more"))
    elif t in (1, 2, 3):
        h.append(("e", "edit"))
    elif t == 4:
        h.append((", .", "pick file"))
    elif t == 5:
        h.append((", .", "pick run"))
    return h + [("Esc", "close")]


def render(st, row, W, H, ctx):
    """(box, x0, y0, foot) for the popup and its hint row."""
    g = geom(W, H)
    iw, VH = g["iw"], g["VH"]
    t = task(st)
    code = row.get("code") or ""
    title = (ID + code + RST + "  " if code else "") + BOLD + INK + tui.trunc(t.get("name") or row.get("title", ""), iw - len(code) - 6) + RST
    prio = row.get("prio") or ""
    meta = PRI_C.get(prio, FAINT) + (prio or "no priority") + RST + FAINT + "  " + (row.get("size") or "") + "  " + RST + SOFT + (row.get("section") or "") + RST
    tabs, under, _ = tab_bar(st, iw)
    lines = content(st, row, W, H, ctx)
    n = len(lines)
    sc = max(0, min(st["scroll"][st["tab"]], max(0, n - VH)))
    st["scroll"][st["tab"]] = sc
    bar = tui.scrollbar(n, VH, sc, VH)
    body = [tui.pad(tui.clip(lines[sc + i], iw - 2) if sc + i < n else "", iw - 2) + " " + bar[i] for i in range(VH)]
    box = tui.panel([meta, "", tabs, under] + body, g["w"], g["h"], title=title)
    pos = FAINT + f"{sc + 1}-{min(n, sc + VH)} of {n}  " + RST if n > VH else ""
    msg = ctx.get("status") or ""
    foot = tui.footer(hints(st), W, pos + tui.MORE) if not msg else " " + ACC + tui.trunc(msg, W - 2) + RST
    return box, g["x"], g["y"], foot


def selected_run(st, ctx):
    runs = runs_of(st, ctx)
    if st["tab"] == 5 and runs:
        return runs[min(st["run"], len(runs) - 1)]
    return runs[0] if runs else None


def key(st, k, row, W, H, ctx):
    """Handle one key. Returns an action tuple, ("redraw",) or None (ignored)."""
    g = geom(W, H)
    VH = g["VH"]
    n = len(content(st, row, W, H, ctx))
    mx = max(0, n - VH)
    cur = st["scroll"][st["tab"]]

    def sc(v):
        st["scroll"][st["tab"]] = max(0, min(mx, v))
        return ("redraw",)

    if k in ("\x1b", "q", "\r"):
        return ("close",)
    if k == "?":
        return ("help", "detail")
    if k in ("\t", "]"):
        st["tab"] = (st["tab"] + 1) % 6; return ("redraw",)
    if k in ("BTAB", "["):
        st["tab"] = (st["tab"] - 1) % 6; return ("redraw",)
    if k in "123456" and len(k) == 1:
        st["tab"] = int(k) - 1; return ("redraw",)
    if k == "m" and st["tab"] == 0:
        st["more"] = not st["more"]; return ("redraw",)
    if k == "\x04":
        return sc(cur + VH // 2)
    if k == "\x15":
        return sc(cur - VH // 2)
    if k in (" ", "PGDN"):
        return sc(cur + VH - 1)
    if k == "PGUP":
        return sc(cur - VH + 1)
    if k == "j":
        return sc(cur + 1)
    if k == "k":
        return sc(cur - 1)
    if k in ("g", "HOME"):
        return sc(0)
    if k in ("G", "END"):
        return sc(mx)
    if k in (",", ".") and st["tab"] in (4, 5):
        items = attachments(st) if st["tab"] == 4 else runs_of(st, ctx)
        if items:
            f = "file" if st["tab"] == 4 else "run"
            st[f] = (st[f] + (1 if k == "." else -1)) % len(items)
            st["scroll"][st["tab"]] = 0
        return ("redraw",)
    if k == "e" and st["tab"] in EDIT_TABS:
        return ("edit", doc_kind(st)) if doc_kind(st) else ("redraw",)
    if k == "R":
        return ("runs",)
    if k == "d":
        return ("delegate",)
    if k == "s":
        return ("start",)
    if k == "a":
        return ("accept", selected_run(st, ctx))
    if k == "w":
        return ("answer", selected_run(st, ctx))
    return None


def edit_source(st, kind):
    """(text, base_rev) to open in the editor, or None while the data is not loaded. A text kept after a conflict wins."""
    if kind == "body":
        if "task" not in st["data"]:
            return None
        t = task(st)
        text, rev = t.get("body") or "", t.get("body_rev", 0)
    else:
        d = st["data"].get("doc:" + kind)
        if d is None:
            return None
        text, rev = ("", 0) if d.get("missing") else (d.get("text") or "", d.get("rev", 0))
    p = st["pending"].get(kind)
    if p:
        return p["text"], p["rev"]
    return text, rev


def saved(st, kind):
    """After a save: drop the cached copy so the next draw fetches the new revision."""
    st["pending"].pop(kind, None)
    st["data"].pop("task" if kind == "body" else "doc:" + kind, None)
    if kind == "body":
        st["data"].pop("task", None)
