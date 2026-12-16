"""Devices screen (`D`), pair form, one-time token view with QR, revoke and rotate confirms.

Hub calls (see docs/api.md): GET /devices, POST /devices {name, scope},
POST /devices/:id/rotate, DELETE /devices/:id (owner), DELETE /devices/self (device). Device admin is owner only;
with a device token the screen is read only plus "revoke this device".
The minted token lives only in the pair state dict (memory). It is never logged, cached or written to a file,
and closing the token view drops it. The QR holds the token only."""
import base64
from datetime import datetime, timezone

import tui
from tui import ACC, AMBER, BOLD, FAINT, GREEN, INK, RED, RST, SOFT

DAY_MS = 86_400_000
UNUSED_DAYS = 60  # a device not seen for this many days shows as unused
NAME_MAX = 26
NAME_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
# The scopes a person pairs from a screen. `web` uses the hub's access proxy (no token); service:import|freeze
# are for migration only. The hub accepts all of them; this list does not check.
SCOPES = [
    {"id": "device", "who": "phone, ntkanban", "can": "tasks, docs, runs; read devices; revoke self"},
    {"id": "worker", "who": "worker agent", "can": "claim, beat, finish runs; own-run notes"},
    {"id": "service:calendar", "who": "calendar service", "can": "read list, public tasks only"},
    {"id": "service:export", "who": "nightly export job", "can": "read list and export"},
    {"id": "service:enrich", "who": "enrichment", "can": "read list, write suggestions"},
    {"id": "owner", "who": "admin CLI", "can": "everything, incl. device admin", "danger": True},
]
STATUS_C = {"revoked": RED, "unused": AMBER, "waiting": FAINT, "active": GREEN}


def new():
    return {"sel": 0, "rows": None, "err": "", "loading": False, "owner": None, "msg": "", "ov": None, "pair": None}


def status(d, now_ms):
    if d.get("revoked_at"):
        return "revoked"
    seen = d.get("last_seen")
    if seen is None:
        return "waiting"
    return "unused" if now_ms - seen > UNUSED_DAYS * DAY_MS else "active"


def ago(ms, now_ms):
    if ms is None:
        return "never"
    s = max(0, (now_ms - ms) // 1000)
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return day(ms)


def day(ms):
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d") if ms is not None else "-"
    except (OSError, OverflowError, ValueError, TypeError):
        return "-"


def scope_can(sid):
    return next((s["can"] for s in SCOPES if s["id"] == sid), "see docs/api.md")


def scope_tag(owner):
    if owner is True:
        return GREEN + "● " + RST + SOFT + "owner scope" + RST + " "
    if owner is False:
        return AMBER + "● device scope" + RST + " "
    return FAINT + "● scope unknown" + RST + " "


def rows_of(dev):
    return dev["rows"] or []


def selected(dev):
    rs = rows_of(dev)
    return rs[min(dev["sel"], len(rs) - 1)] if rs else None


def render(dev, W, H, now_ms):
    """Base screen lines (H of them)."""
    L = [tui.header("devices", W, scope_tag(dev["owner"])), ""]
    wide = W >= 100
    nw, sw, lw = 19, 19, 13
    if dev["owner"] is False:
        L += [" " + tui.WARN + tui.pad(" Device token: read only. x revokes this device. Add and rotate need owner.", W - 2) + RST, ""]
    elif dev["owner"] is None and dev["rows"] is not None:
        L += [" " + tui.WARN + tui.pad(" Scope unknown: the hub did not answer. R retries.", W - 2) + RST, ""]
    L.append(" " + FAINT + BOLD + "  " + "Name".ljust(nw) + "Scope".ljust(sw) + "Last seen".ljust(lw)
             + ("ID".ljust(16) + "Created".ljust(12) if wide else "") + "Status" + RST)
    rs = rows_of(dev)
    room = max(H - len(L) - 5, 1)
    if dev["rows"] is None:
        L.append("   " + (FAINT + "loading from the hub…" + RST if not dev["err"] else AMBER + tui.trunc(dev["err"], W - 6) + RST))
    elif not rs:
        L.append("   " + FAINT + "(no devices)" + RST)
    else:
        dev["sel"] = max(0, min(dev["sel"], len(rs) - 1))
        start = max(0, min(dev["sel"] - room + 1, len(rs) - room)) if len(rs) > room else 0
        for i in range(start, min(start + room, len(rs))):
            d = rs[i]
            on = i == dev["sel"]
            stt = status(d, now_ms)
            dim = FAINT if stt == "revoked" else INK
            line = ((ACC + "▌" + RST if on else " ") + " " + dim + BOLD + tui.trunc(d.get("name", ""), nw - 1).ljust(nw) + RST
                    + (AMBER if d.get("scope") == "owner" else SOFT) + tui.trunc(d.get("scope", ""), sw - 1).ljust(sw) + RST
                    + (FAINT if stt == "revoked" else SOFT) + ago(d.get("last_seen"), now_ms).ljust(lw) + RST
                    + (FAINT + tui.trunc(d.get("id", ""), 15).ljust(16) + day(d.get("created")).ljust(12) + RST if wide else "")
                    + STATUS_C[stt] + "● " + stt + RST)
            L.append(" " + tui.selrow(on, line, W - 2))
    d = selected(dev)
    L.append("")
    if d:
        L.append(" " + FAINT + "  can".ljust(7) + RST + SOFT + tui.trunc(scope_can(d.get("scope")), W - 10) + RST)
        st = status(d, now_ms)
        note = (FAINT + "revoked: gets 401" + RST if st == "revoked" else AMBER + f"last seen over {UNUSED_DAYS} days ago" + RST if st == "unused"
                else FAINT + "not used yet" + RST if st == "waiting" else "")
        if not wide:
            L.append(" " + FAINT + "  id".ljust(7) + RST + SOFT + d.get("id", "") + "  created " + day(d.get("created")) + RST + ("   " + note if note else ""))
        elif note:
            L.append(" " + FAINT + "  note".ljust(7) + RST + note)
    L = L[: H - 2]
    L += [""] * (H - 2 - len(L))
    msg = dev["msg"]
    L.append(" " + (GREEN + tui.trunc(msg, W - 2) + RST if msg else FAINT + (f"{len(rs)} devices" if dev["rows"] is not None else "") + RST))
    return L + [tui.footer(hints(dev), W)]


def hints(dev):
    if dev["owner"] is True:
        return [("j k", "select"), ("a", "add"), ("r", "rotate"), ("x", "revoke"), ("Esc", "back")]
    return [("j k", "select"), ("x", "revoke this device"), ("Esc", "back")]


def key(dev, k):
    """Devices screen keys (no popup open). Returns an action tuple or None."""
    d = selected(dev)
    dev["msg"] = "" if k in ("j", "k") else dev["msg"]
    if k in ("\x1b", "q"):
        return ("back",)
    if k == "?":
        return ("help", "devices")
    if k == "j":
        dev["sel"] = min(dev["sel"] + 1, max(len(rows_of(dev)) - 1, 0)); return ("redraw",)
    if k == "k":
        dev["sel"] = max(dev["sel"] - 1, 0); return ("redraw",)
    if k == "R":
        return ("refresh",)
    if k == "a":
        if dev["owner"] is not True:
            dev["msg"] = "Add needs the owner token (token_file in config.json)."; return ("redraw",)
        dev["pair"] = new_pair(); dev["ov"] = "pair"; return ("redraw",)
    if k == "r":
        if dev["owner"] is not True:
            dev["msg"] = "Rotate needs the owner token (token_file in config.json)."; return ("redraw",)
        if d and not d.get("revoked_at"):
            dev["ov"] = "rotate"
        return ("redraw",)
    if k == "x":
        if dev["owner"] is True:
            if d and not d.get("revoked_at"):
                dev["ov"] = "revoke"
        else:
            dev["ov"] = "revoke_self"
        return ("redraw",)
    return None


# ---- pair form and token view ----
def new_pair():
    return {"stage": "form", "name": "", "scope": 0, "focus": 0, "armed": False, "err": "", "token": None, "id": None,
            "qr": None, "note": "", "dev_name": "", "dev_scope": "", "rotated": False}


def pair_key(p, k, H):
    """Pair popup keys. Returns an action tuple or None. Never puts the token in a return value or a message."""
    if p["stage"] == "token":
        if k in ("\r", "\x1b"):
            return ("close_token",)
        if k == "c":
            return ("copy", "token")
        if k == "u":
            return ("copy", "url")
        if k == "v":
            p["qr"] = not show_qr(p, H); return ("redraw",)
        if k == "R":
            return ("check",)
        if k == "?":
            return ("help", "pair")
        return None
    if p["stage"] == "minting":
        return None
    if k == "\x1b":
        return ("close",)
    if k == "\t" or k == "BTAB":
        p["focus"] = 1 - p["focus"]; return ("redraw",)
    if p["focus"] == 1 and k in ("j", "k"):
        p["scope"] = (p["scope"] + (1 if k == "j" else -1)) % len(SCOPES)
        p["armed"] = False; p["err"] = ""
        return ("redraw",)
    if k == "\r":
        name = p["name"].strip()
        if not name:
            p["err"] = "Type a name first."; return ("redraw",)
        if SCOPES[p["scope"]].get("danger") and not p["armed"]:
            p["armed"] = True; return ("redraw",)
        p["stage"] = "minting"; p["err"] = ""
        return ("mint", name, SCOPES[p["scope"]]["id"])
    if p["focus"] == 0:
        if k in ("\x08", "\x7f"):
            p["name"] = p["name"][:-1]; p["err"] = ""; return ("redraw",)
        if len(k) == 1 and k in NAME_OK and len(p["name"]) < NAME_MAX:
            p["name"] += k; p["err"] = ""; return ("redraw",)
    return None


def minted(p, reply, name, scope, H, rotated=False):
    """Move the popup to the token view. reply = {id, token} from POST /devices or /rotate."""
    p.update(stage="token", token=reply.get("token") or "", id=reply.get("id"), dev_name=name, dev_scope=scope, rotated=rotated,
             qr=None, note="The old token works for 24 hours." if rotated else "")


def show_qr(p, H):
    return p["qr"] if p["qr"] is not None else H >= 30


def clear(p):
    """Drop the token from memory (close and clear)."""
    if p:
        p["token"] = None
        p.clear()


def render_form(p, W, H):
    w, h = min(64, W - 2), min(18, H - 1)
    iw = w - 4
    lab = lambda i, t: (ACC + BOLD + "▌ " if p["focus"] == i else FAINT + "  ") + t.ljust(8) + RST
    nm = p["name"]
    cur = tui.INV + " " + RST if p["focus"] == 0 else " "
    rows = [lab(0, "Name") + SOFT + "[ " + RST + INK + nm + RST + cur + " " * max(0, NAME_MAX + 1 - len(nm)) + SOFT + "]" + RST,
            " " * 10 + FAINT + "letters, digits, - and _" + RST, ""]
    for i, sc in enumerate(SCOPES):
        pick = i == p["scope"]
        cell = ((AMBER if sc.get("danger") else ACC) + "(●) " + RST if pick else FAINT + "( ) " + RST) \
            + (BOLD + INK if pick else SOFT) + sc["id"].ljust(18) + RST + FAINT + tui.trunc(sc["who"], iw - 32) + RST
        rows.append((lab(1, "Scope") if i == 0 else " " * 10) + tui.selrow(pick and p["focus"] == 1, cell, iw - 10))
    sc = SCOPES[p["scope"]]
    rows += ["", tui.field1("can", SOFT + tui.trunc(sc["can"], iw - 10) + RST, 10),
             tui.field1("request", ACC + tui.trunc(f"POST /v1/devices {nm or 'NAME'} {sc['id']}", iw - 10) + RST, 10),
             " " * 10 + FAINT + "uses the owner token in config.json" + RST, ""]
    if p["stage"] == "minting":
        rows.append(FAINT + "minting the token…" + RST)
    elif p["err"]:
        rows.append(RED + tui.trunc(p["err"], iw) + RST)
    elif sc.get("danger"):
        rows.append(tui.WARN + tui.pad(" Press Enter again to mint an owner token." if p["armed"] else " Full control. Use device for a phone. Enter asks again.", iw) + RST)
    x0, y0 = tui.place(w, h, W, H)
    foot = tui.footer([("Tab", "field"), ("j k", "scope"), ("Enter", "mint token"), ("Esc", "cancel")], W, "")
    return tui.panel(rows, w, h, title=BOLD + INK + "Pair a device" + RST), x0, y0, foot


def qr_matrix(text, border=2):
    """Rows of booleans (True = dark) with a quiet zone, or None when the optional `segno` package is missing."""
    try:
        import segno
    except ImportError:
        return None
    try:
        return [[bool(c) for c in r] for r in segno.make(text, error="m").matrix_iter(scale=1, border=border)]
    except Exception:  # a QR failure must never hide the token
        return None


def qr_lines(m):
    """Half-block rendering: one text row per two module rows, dark modules on a light background."""
    out = []
    for y in range(0, len(m), 2):
        top, bot = m[y], (m[y + 1] if y + 1 < len(m) else [False] * len(m[y]))
        out.append(tui.QRC + "".join("█" if t and b else "▀" if t else "▄" if b else " " for t, b in zip(top, bot)) + RST)
    return out


def render_token(p, W, H, hub_url, matrix_fn=qr_matrix):
    title = (AMBER + BOLD + "Pair device: token" + RST) if not p["rotated"] else (AMBER + BOLD + "Rotated: new token" + RST)
    sc = p["dev_scope"]
    tok = p["token"] or ""
    warn = " Shown once. Close this screen and the token is gone."
    foot = tui.footer([("c", "copy token"), ("v", "hide QR" if show_qr(p, H) else "show QR"), ("u", "copy URL"), ("Enter", "done")], W, "")
    m = matrix_fn(tok) if show_qr(p, H) else None
    if show_qr(p, H) and m is not None:
        q = qr_lines(m)
        qw = len(m[0]) if m else 0
        w, h = min(max(qw + 39, 76), W - 2), min(len(q) + 4, H - 1)
        iw = w - 4
        rw = iw - qw - 3
        if rw >= 20 and len(q) + 4 <= H - 1:
            right = [tui.WARN + tui.pad(" " + x, rw) + RST for x in tui.wrap(warn.strip(), rw - 2)]
            right += ["", BOLD + INK + tui.trunc(p["dev_name"], rw - len(sc) - 2) + RST + FAINT + "  " + sc + RST, "",
                      SOFT + "In the app:" + RST, SOFT + "Settings, Pair device, Scan." + RST, "",
                      FAINT + "Hub URL, typed by hand" + RST] + [SOFT + x + RST for x in tui.wrap(hub_url, rw)] + [
                      FAINT + "The QR holds the token only." + RST, ""]
            right.append(FAINT + "Waiting for first use…" + RST if not p["note"] else GREEN + tui.trunc(p["note"], rw) + RST)
            rows = [q[i] + "   " + (right[i] if i < len(right) else "") if i < len(q) else "" for i in range(len(q))]
            x0, y0 = tui.place(w, h, W, H)
            return tui.panel(rows, w, h, title=title), x0, y0, foot
    w, h = min(70, W - 2), min(14, H - 1)
    iw = w - 4
    rows = [tui.WARN + tui.pad(warn, iw) + RST, "",
            tui.field1("device", BOLD + INK + p["dev_name"] + RST + FAINT + "  " + sc + RST, 10)]
    for i, part in enumerate([tok[j:j + iw - 10] for j in range(0, len(tok), iw - 10)] or [""]):
        rows.append(tui.field1("token" if i == 0 else "", ACC + BOLD + part + RST, 10))
    rows += [tui.field1("hub URL", SOFT + tui.trunc(hub_url, iw - 10) + RST, 10), "",
             SOFT + "In the app: Settings, Pair device. Type the hub URL and the token," + RST,
             SOFT + "or press " + BOLD + "v" + RST + SOFT + " and scan the QR." + RST, ""]
    if show_qr(p, H) and m is None:
        rows.append(AMBER + tui.trunc("No QR: install the optional `segno` package (pip install segno).", iw) + RST)
    elif show_qr(p, H):
        rows.append(AMBER + "No room for the QR: it needs 80x24 or more." + RST)
    rows.append(GREEN + tui.trunc(p["note"], iw) + RST if p["note"] else FAINT + "Waiting for first use…" + RST)
    x0, y0 = tui.place(w, h, W, H)
    return tui.panel(rows, w, h, title=title), x0, y0, foot


def osc52(text):
    """Terminal clipboard sequence. Not every terminal passes it on."""
    return "\x1b]52;c;" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "\x07"


def first_use(devices, dev_id, now_ms):
    d = next((x for x in devices if x.get("id") == dev_id), None)
    if not d:
        return "Device not in the list (revoked?)."
    if d.get("last_seen") is None:
        return f"GET /devices: {d.get('name')} not seen yet."
    return f"First use seen {ago(d['last_seen'], now_ms)}."


# ---- revoke and rotate confirms ----
def render_confirm(dev, W, H):
    kind = dev["ov"]
    d = selected(dev) or {}
    w, h = min(62, W - 2), 10
    iw = w - 4
    if kind == "rotate":
        title = ACC + BOLD + tui.trunc(f"Rotate token for {d.get('name')}?", iw) + RST
        text = "A new token is made and shown once. The old token works for 24 hours, so an offline device can still sync."
        yes = tui.INVA + " y " + RST + FAINT + " rotate   " + RST
        no = "cancel"
    elif kind == "revoke_self":
        title = RED + BOLD + "Revoke this device?" + RST
        text = "The token ntkanban uses stops working at once (DELETE /devices/self). The next request gets 401."
        yes = tui.INVR + " y " + RST + FAINT + " revoke   " + RST
        no = "keep"
    else:
        title = RED + BOLD + tui.trunc(f"Revoke {d.get('name')}?", iw - len(d.get("scope", "")) - 2) + RST + FAINT + "  " + d.get("scope", "") + RST
        text = "The next request from this device gets 401. Ops still queued on it are lost. This cannot be undone."
        yes = tui.INVR + " y " + RST + FAINT + " revoke   " + RST
        no = "keep"
    rows = [INK + x + RST for x in tui.wrap(text, iw)] + ["", yes + tui.INV + " n " + RST + FAINT + " " + no + RST]
    if kind == "revoke" and d.get("scope") == "owner":
        owners = [x for x in rows_of(dev) if x.get("scope") == "owner" and not x.get("revoked_at")]
        if len(owners) <= 1:
            rows += ["", tui.WARN + tui.pad(" The only owner token. You may lock yourself out.", iw) + RST]
    elif kind == "revoke_self":
        rows += ["", tui.WARN + tui.pad(" You use this device now. ntkanban will ask to re-pair.", iw) + RST]
    x0, y0 = tui.place(w, h, W, H)
    foot = tui.footer([("y", "rotate" if kind == "rotate" else "revoke"), ("n", no)], W, "")
    return tui.panel([title, ""] + rows, w, h), x0, y0, foot


def confirm_key(dev, k):
    kind = dev["ov"]
    if k in ("n", "\x1b"):
        dev["ov"] = None; return ("redraw",)
    if k != "y":
        return None
    dev["ov"] = None
    d = selected(dev) or {}
    if kind == "rotate":
        return ("rotate", d.get("id"), d.get("name"), d.get("scope"))
    if kind == "revoke_self":
        return ("revoke_self",)
    return ("revoke", d.get("id"), d.get("name"))


def overlay(dev, W, H, hub_url):
    """(box, x0, y0, foot) of the popup open on the Devices screen, or None."""
    if dev["ov"] == "pair" and dev["pair"]:
        return render_token(dev["pair"], W, H, hub_url) if dev["pair"]["stage"] == "token" else render_form(dev["pair"], W, H)
    if dev["ov"] in ("revoke", "rotate", "revoke_self"):
        return render_confirm(dev, W, H)
    return None
