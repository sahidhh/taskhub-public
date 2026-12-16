"""Admin screen (`,`): read hub records and archive sections or projects. Menu left, API calls and hub rows right.

Hub calls: GET /sections, GET /projects (any token), PATCH /sections|projects/:id {archived: true} (owner),
GET /errors (owner; freeze_* rows are the freeze conflicts). Devices and Runs open their screens.
Sync shows the local cache state; Agent contract is a file in the repo (cli/contract.md). Add and edit forms are not
built here: the screen names the API call instead (see docs/api.md)."""
import json
import re

import tui
from tui import ACC, AMBER, BOLD, FAINT, GREEN, INK, RST, SOFT

ITEMS = [
    {"k": "Sections", "load": "sections", "crud": "sections", "owner": True,
     "cmds": [("GET /v1/sections", "list"), ("POST /v1/sections {id, label, ...}", "add"), ("PATCH /v1/sections/:id {...}", "edit"),
              ("PATCH /v1/sections/:id {archived: true}", "archive")]},
    {"k": "Projects", "load": "projects", "crud": "projects", "owner": True,
     "cmds": [("GET /v1/projects", "list"), ("POST /v1/projects {id, label, ...}", "add"), ("PATCH /v1/projects/:id {...}", "edit"),
              ("PATCH /v1/projects/:id {archived: true}", "archive")]},
    {"k": "Devices", "goto": "devices", "owner": True,
     "cmds": [("GET /v1/devices", "list"), ("POST /v1/devices {name, scope}", "pair"), ("POST /v1/devices/:id/rotate", "rotate"), ("DELETE /v1/devices/:id", "revoke")],
     "text": ["Enter opens the Devices screen (key D)."]},
    {"k": "Runs", "goto": "runs", "owner": False,
     "cmds": [("GET /v1/runs", "list"), ("POST /v1/runs/:id/cancel|accept|retry", "act"), ("POST /v1/runs/:id/reject {reason}", "reject"), ("POST /v1/runs/:id/answer {text}", "answer")],
     "text": ["Enter opens the runs screen (key R)."]},
    {"k": "Errors", "load": "errors", "owner": True, "cmds": [("GET /v1/errors?since=SEQ", "hub error feed")]},
    {"k": "Conflicts", "load": "conflicts", "owner": True,
     "cmds": [("GET /v1/errors (freeze_* rows)", "list")],
     "note": "Resolve a conflict outside this screen: see docs/api.md."},
    {"k": "Sync", "goto": "sync", "owner": False, "cmds": [("GET /v1/changes?since=SEQ", "pull changes")]},
    {"k": "Agent contract", "owner": False, "cmds": [("cli/contract.md", "the contract file")],
     "text": ["Read only. The contract is cli/contract.md in the", "repo; ntkanban does not ship it."]},
]
NOT_IN_TH = "Not here: hub mode, runner caps, device rename"


def new():
    return {"sel": 0, "focus": "menu", "row": 0, "rows": {}, "err": {}, "loading": set(), "owner": None, "msg": "", "ov": None, "sync": []}


def item(adm):
    return ITEMS[adm["sel"]]


def needs(adm):
    """Hub data still missing for the selected menu item (lazy, one item at a time)."""
    it = item(adm)
    n = it.get("load")
    return [n] if n and n not in adm["rows"] and n not in adm["err"] and n not in adm["loading"] else []


def load(adm, name, be, message=str):
    """Fill adm["rows"][name] from the hub; a failure goes to adm["err"][name] as message(exception)."""
    try:
        if name in ("sections", "projects"):
            adm["rows"][name] = be.records(name)
        elif name == "errors":
            adm["rows"][name] = list(reversed(be.errors()))[:100]
        elif name == "conflicts":
            adm["rows"][name] = [e for e in be.errors() if str(e.get("kind", "")).startswith("freeze_")]
    except Exception as e:  # noqa: BLE001 - every failure becomes a message
        adm["err"][name] = message(e)
    finally:
        adm["loading"].discard(name)


_TAG = re.compile(r"<[^>]*>?")


def safe(v):
    """One plain line for a hub value: never markup (`<path .../>`), never raw JSON, never a newline."""
    if v is None or v == "":
        return "-"
    if isinstance(v, dict):
        v = " ".join(f"{k}={safe(x)}" for k, x in list(v.items())[:4])
    elif isinstance(v, (list, tuple)):
        v = ", ".join(safe(x) for x in v[:4])
    t = tui.one_line(_TAG.sub("", str(v)))
    if t[:1] in "{[" and t[-1:] in "}]":
        try:
            return safe(json.loads(t))
        except ValueError:
            return t.strip('{}[]" ') or "-"
    return t or "-"


def swatch(color):
    """A `●` in the record's own colour; a hollow `○` when the colour is missing or not a hex value."""
    m = re.fullmatch(r"#?([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})", str(color or "").strip())
    return (tui.fg(*(int(x, 16) for x in m.groups())) + "●" + RST) if m else FAINT + "○" + RST


def chip(r):
    return FAINT + "archived" + RST if r.get("archived") else GREEN + "● " + RST + SOFT + "active" + RST


# Table columns per rows source: (title, width); width 0 = flex (takes what the fixed columns leave).
COLS = {
    "sections": [("", 1), ("ID", 10), ("LABEL", 0), ("STATUS", 10)],
    "projects": [("ID", 11), ("LABEL", 0), ("ORDER", 6), ("STATUS", 10)],
    "errors": [("SEQ", 6), ("KIND", 16), ("MESSAGE", 0)],
    "conflicts": [("SEQ", 6), ("KIND", 16), ("MESSAGE", 0)],
}


def cells(name, r):
    if name == "sections":
        return [swatch(r.get("color")), SOFT + safe(r.get("id")) + RST, INK + safe(r.get("label")) + RST, chip(r)]
    if name == "projects":
        return [SOFT + safe(r.get("id")) + RST, INK + safe(r.get("label")) + RST, FAINT + safe(r.get("order")) + RST, chip(r)]
    return [SOFT + safe(r.get("seq")) + RST, AMBER + safe(r.get("kind")) + RST, INK + safe(r.get("message")) + RST]


EMPTY = {
    "sections": ("No sections yet.", "A section becomes a board column. Add one with the command below."),
    "projects": ("No projects yet.", "Add one with the command below."),
    "errors": ("No errors on the hub.", "Failed ops and sync problems would be listed here."),
    "conflicts": ("No freeze conflicts.", "Nothing waits for a decision."),
}


def table(name, rs, rw, sel, room):
    """Header row plus the visible rows of one table, each rw wide. sel = selected index, None while the menu has focus."""
    cols = COLS[name]
    fixed = sum(w + 1 for _, w in cols if w)
    ws = [w or max(rw - 2 - fixed, 8) for _, w in cols]
    head = "  " + " ".join(tui.pad(FAINT + BOLD + t + RST, w) for (t, _), w in zip(cols, ws))
    out = [tui.clip(head, rw)]
    shown = max(room - 1, 1)
    cur = sel if sel is not None else 0
    start = max(0, min(cur - shown + 1, len(rs) - shown)) if len(rs) > shown else 0
    for i in range(start, min(start + shown, len(rs))):
        on = sel is not None and i == sel
        line = (ACC + "▌" + RST if on else " ") + " " + " ".join(tui.pad(tui.clip(c, w), w) for c, w in zip(cells(name, rs[i]), ws))
        out.append(tui.selrow(on, line, rw))
    return out


def count_of(adm, it):
    n = it.get("load")
    if not n or n not in adm["rows"]:
        return None
    rs = adm["rows"][n]
    return len([r for r in rs if not r.get("archived")]) if n in ("sections", "projects") else len(rs)


def hint_for(adm, it):
    """The dim `api: ...` line: the call for the selected row, else the item's main calls."""
    rs = adm["rows"].get(it.get("load")) or []
    if adm["focus"] == "rows" and it.get("crud") and rs:
        r = rs[min(adm["row"], len(rs) - 1)]
        kind = it["crud"][:-1]
        return f"api: PATCH /v1/{kind}s/{safe(r.get('id'))} {{archived: true}}"
    return "api: " + "   ".join(c for c, _ in (it["cmds"][1:2] if it.get("crud") else it["cmds"][:2]))


def pane(adm, it, rw, room):
    """Right pane lines (the two footer lines are added by render)."""
    n = it.get("load")
    rs_all = adm["rows"].get(n)
    cnt = len(rs_all) if rs_all is not None else None
    L = [SOFT + f"{cnt} {'row' if cnt == 1 else 'rows'}" + RST] if cnt is not None else []
    if it["owner"] and adm["owner"] is False:
        L.append(tui.WARN + tui.pad(" Write needs the owner token.", rw) + RST)
    L += [""] if L else []
    if n:
        if n in adm["err"]:
            return L + [AMBER + safe(adm["err"][n]) + RST]
        if n not in adm["rows"]:
            return L + [FAINT + "Loading from the hub…" + RST]
        rs = adm["rows"][n]
        if not rs:
            t, sub = EMPTY[n]
            return L + [SOFT + t + RST, FAINT + sub + RST]
        adm["row"] = max(0, min(adm["row"], len(rs) - 1))
        return L + table(n, rs, rw, adm["row"] if adm["focus"] == "rows" else None, max(room - len(L), 2))
    if it["k"] == "Sync":
        return L + [SOFT + safe(x) + RST for x in adm["sync"]] + ["", FAINT + "Enter syncs now (same as r on the board)." + RST]
    return L + [SOFT + x + RST for x in it.get("text", [])]


def render(adm, W, H):
    it = item(adm)
    scope = adm["owner"]
    right_txt = (GREEN + "● " + RST + SOFT + "owner scope " if scope else AMBER + "● device scope " if scope is False else FAINT + "● scope unknown ") + RST
    L = [tui.header("admin", W, right_txt)]
    crumb = " " + FAINT + "Admin  ›  " + RST + (FAINT if adm["focus"] == "rows" else BOLD + INK) + it["k"] + RST
    rows = adm["rows"].get(it.get("load")) or []
    if adm["focus"] == "rows" and rows:
        r = rows[min(adm["row"], len(rows) - 1)]
        crumb += FAINT + "  ›  " + RST + BOLD + INK + safe(r.get("id", r.get("seq"))) + RST
    L.append(crumb)
    mw = 22
    rw = max(W - mw - 5, 20)
    body_h = H - 4
    left = []
    for i, m in enumerate(ITEMS):
        on = i == adm["sel"]
        lock = m["owner"] and adm["owner"] is False
        c = count_of(adm, m)
        tag = AMBER + "owner" + RST if lock else (SOFT + str(c) + RST if c is not None else FAINT + "›" + RST if m.get("goto") else "")
        name = (FAINT if lock else BOLD + INK if on else SOFT) + m["k"] + RST
        line = (ACC + "▌" + RST if on else " ") + " " + name
        left.append(tui.selrow(on and adm["focus"] == "menu", tui.pad(line, mw - 1 - tui.vis(tag)) + tag + " ", mw))
    room = body_h - 3
    right = pane(adm, it, rw, room)[:room]
    right += [""] * (room + 1 - len(right))
    right += [FAINT + tui.trunc(hint_for(adm, it), rw) + RST, FAINT + NOT_IN_TH + RST]
    for y in range(body_h):
        L.append(" " + tui.pad(left[y] if y < len(left) else "", mw) + "   " + tui.clip(right[y] if y < len(right) else "", rw))
    L.append(" " + (GREEN + tui.trunc(adm["msg"], W - 2) + RST if adm["msg"] else ""))
    L.append(tui.footer(hints(adm), W))
    return L


def hints(adm):
    it = item(adm)
    if adm["focus"] == "menu":
        return [("j k", "menu"), ("Enter", "open screen" if it.get("goto") in ("devices", "runs") else "sync now" if it.get("goto") == "sync" else "view rows"),
                ("Tab", "next view"), ("Esc", "back")]
    h = [("j k", "row")]
    if it.get("crud") and adm["owner"]:
        h.append(("x", "archive"))
    return h + [("r", "reload"), ("Esc", "menu")]


def key(adm, k):
    """Admin keys (no popup open). Returns an action tuple or None."""
    it = item(adm)
    adm["msg"] = ""
    if k == "?":
        return ("help", "admin")
    if k in ("\x1b", "q"):
        if adm["focus"] == "rows":
            adm["focus"] = "menu"; return ("redraw",)
        return ("back",)
    if adm["focus"] == "menu":
        if k == "j":
            adm["sel"] = min(adm["sel"] + 1, len(ITEMS) - 1); adm["row"] = 0; return ("redraw",)
        if k == "k":
            adm["sel"] = max(adm["sel"] - 1, 0); adm["row"] = 0; return ("redraw",)
        if k == "\r":
            g = it.get("goto")
            if g:
                return ("goto", g)
            if it.get("load"):
                adm["focus"] = "rows"; adm["row"] = 0
            return ("redraw",)
        return None
    n = it.get("load")
    rs = adm["rows"].get(n) or []
    if k == "j":
        adm["row"] = min(adm["row"] + 1, max(len(rs) - 1, 0)); return ("redraw",)
    if k == "k":
        adm["row"] = max(adm["row"] - 1, 0); return ("redraw",)
    if k == "r":
        adm["rows"].pop(n, None); adm["err"].pop(n, None); return ("redraw",)
    if k in ("a", "e") and it.get("crud"):
        adm["msg"] = f"No form here: {'POST' if k == 'a' else 'PATCH'} /v1/{it['crud']} (see docs/api.md)"
        return ("redraw",)
    if k == "x" and it.get("crud") and rs:
        if adm["owner"] is not True:
            adm["msg"] = "Archive needs the owner token (token_file in config.json)."
            return ("redraw",)
        r = rs[min(adm["row"], len(rs) - 1)]
        if r.get("archived"):
            adm["msg"] = f"{r.get('id')} is already archived."
            return ("redraw",)
        adm["ov"] = {"kind": it["crud"], "id": r.get("id")}
        return ("redraw",)
    return None


def confirm_key(adm, k):
    ov = adm["ov"]
    if k in ("n", "\x1b"):
        adm["ov"] = None; return ("redraw",)
    if k == "y":
        adm["ov"] = None
        return ("archive", ov["kind"], ov["id"])
    return None


def overlay(adm, W, H):
    ov = adm["ov"]
    if not ov:
        return None
    w, h = min(62, W - 2), 9
    iw = w - 4
    kind = ov["kind"][:-1]
    rows = [INK + x + RST for x in tui.wrap(f"Records are archived, never deleted. Tasks keep their {kind}; an archived {kind} shows only while a task uses it.", iw)]
    rows += ["", tui.INVA + " y " + RST + FAINT + " archive   " + RST + tui.INV + " n " + RST + FAINT + " keep" + RST]
    x0, y0 = tui.place(w, h, W, H)
    foot = tui.footer([("y", "archive"), ("n", "keep")], W, "")
    return tui.panel([ACC + BOLD + tui.trunc(f"Archive {kind} {ov['id']}?", iw) + RST, ""] + rows, w, h), x0, y0, foot
