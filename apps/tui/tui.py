"""Shared drawing helpers for the ntkanban screens (detail, devices, admin, help).

Layout rules: a popup is a tone step on the dimmed screen inside
a dim 1-cell rounded border (title in the top border when it has one), 1 column of padding inside the border, at most
5 footer hints including `? more`, everything fits 80x24. Palette: contrast values (FAINT 143,150,172 and SOFT 178,184,200).
No module here imports ntkanban, so the screens stay testable on their own."""
import re
import textwrap

E = "\x1b["


def fg(r, g, b):
    return f"{E}38;2;{r};{g};{b}m"


def bg(r, g, b):
    return f"{E}48;2;{r};{g};{b}m"


RST, BOLD = E + "0m", E + "1m"
INK, SOFT, FAINT = fg(226, 228, 233), fg(178, 184, 200), fg(143, 150, 172)
ACC, ID = fg(244, 184, 96), fg(224, 180, 76)
GREEN, RED, AMBER, BLUE, VIOLET = fg(110, 200, 150), fg(237, 106, 106), fg(232, 180, 80), fg(96, 165, 250), fg(190, 140, 230)
DIM = fg(88, 94, 108)  # the dimmed screen under a popup (same as the board's FAINT)
BORDER = fg(112, 119, 140)  # popup border: 3.9:1 on PANEL (non-text, needs 3:1)
PANEL, SEL, WARN = bg(23, 26, 35), bg(34, 38, 51), bg(42, 33, 18) + AMBER
DARK = fg(20, 22, 27)
INV, INVR, INVA = bg(178, 184, 200) + DARK + BOLD, bg(237, 106, 106) + DARK + BOLD, bg(244, 184, 96) + DARK + BOLD
QRC = bg(242, 242, 242) + fg(16, 17, 20)

ANSI = re.compile(r"\x1b\[[0-9;]*m")
_TOK = re.compile(r"(\x1b\[[0-9;]*m)|(.)", re.S)


def strip(s):
    return ANSI.sub("", s)


def vis(s):
    return len(strip(s))


def pad(s, w):
    return s + " " * max(0, w - vis(s))


def one_line(s):
    return " ".join(str(s or "").split())


def trunc(s, w):
    s = one_line(s)
    if w <= 0:
        return ""
    return s if len(s) <= w else s[: w - 1] + "…"


def cut(s, w):
    """Truncate plain text to w cells, keeping its spaces (aligned columns)."""
    s = str(s).replace("\n", " ")
    return s if len(s) <= w else (s[: w - 1] + "…" if w > 0 else "")


def clip(s, w):
    """Cut an ANSI string to w visible cells (escapes kept, `…` at the cut)."""
    if vis(s) <= w:
        return s
    if w <= 0:
        return ""
    out, n = [], 0
    for m in _TOK.finditer(s):
        if m.group(1):
            out.append(m.group(1))
        elif n < w - 1:
            out.append(m.group(2)); n += 1
        else:
            break
    return "".join(out) + "…" + RST


def wrap(text, w):
    """Wrap each paragraph; blank lines stay. Never returns an empty list."""
    out = []
    for para in str(text or "").split("\n"):
        out += textwrap.wrap(para, max(w, 4), break_long_words=True, break_on_hyphens=False) if para.strip() else [""]
    return out or [""]


def kh(key, label):
    return SOFT + BOLD + key + RST + FAINT + " " + label + RST


MORE = SOFT + BOLD + "?" + RST + FAINT + " more" + RST


def footer(hints, W, right=MORE):
    """One hint row, W wide. hints: [(key, label)]. Drops hints before the last one (Esc) until it fits."""
    right = right or ""
    room = W - 2 - (vis(right) + 2 if right else 0)
    hs = list(hints)
    while len(hs) > 2 and vis("  ".join(kh(*h) for h in hs)) > room:
        hs.pop(len(hs) - 2)
    line = clip(" " + "  ".join(kh(*h) for h in hs), max(room + 1, 1))
    if not right:
        return pad(line, W)
    return pad(line, W - vis(right) - 1) + right + " "


def selrow(on, s, w, base=SEL):
    """A row w wide; the selected one gets the SEL tone across the full width."""
    s = clip(s, w)
    if not on:
        return pad(s, w)
    return base + pad(s.replace(RST, RST + base), w) + RST


def panel(rows, w, h, tone=PANEL, title=None):
    """Popup lines: h rows of w cells. A 1-cell rounded border (╭╮╰╯), 1 column of padding, h-2 content rows.
    `title` (ANSI ok) sits in the top border. Content width is w - 4."""
    iw = w - 4
    body = list(rows)[: h - 2]
    body += [""] * (h - 2 - len(body))
    b = tone + BORDER
    if title:
        t = clip(title, max(iw - 2, 1))
        top = b + "╭─ " + RST + tone + t.replace(RST, RST + tone) + " " + b + "─" * max(0, w - 5 - vis(t)) + "╮" + RST
    else:
        top = b + "╭" + "─" * (w - 2) + "╮" + RST
    out = [top]
    for r in body:
        c = clip(r, iw).replace(RST, RST + tone)
        out.append(b + "│" + RST + tone + " " + c + " " * max(0, iw - vis(c)) + " " + b + "│" + RST)
    return out + [b + "╰" + "─" * (w - 2) + "╯" + RST]


def in_box(box, x0, y0, x, y):
    """True when screen cell (x, y) is in the popup box, border cells included."""
    return bool(box) and y0 <= y < y0 + len(box) and x0 <= x < x0 + vis(box[0])


def place(w, h, W, H, y=None):
    """(x0, y0) of a popup w x h on a W x H screen; the last row stays for the hint bar."""
    return max(0, (W - w) // 2), (max(0, (H - 1 - h) // 2) if y is None else y)


def compose(base, W, H, box=None, x0=0, y0=0, foot=None):
    """Full frame: base screen (dimmed under a popup), the popup, and the hint row. Returns the lines (H of them)."""
    lines = [pad(clip(l, W), W) for l in list(base)[:H]]
    lines += [" " * W] * (H - len(lines))
    if box:
        plain = [pad(strip(l), W)[:W] for l in lines]
        lines = [DIM + p + RST for p in plain]
        bw = vis(box[0]) if box else 0
        for i, b in enumerate(box):
            y = y0 + i
            if 0 <= y < H - 1:
                p = plain[y]
                lines[y] = DIM + p[:x0] + RST + b + DIM + p[x0 + bw:] + RST
    if foot is not None:
        lines[H - 1] = pad(clip(foot, W), W)
    return lines


def emit(lines):
    return E + "H" + (E + "K\n").join(lines) + E + "K"


def scrollbar(total, view, pos, n):
    if total <= view:
        return [" "] * n
    thumb = max(1, round(n * view / total))
    top = round((n - thumb) * pos / max(total - view, 1))
    return [SOFT + "┃" + RST if top <= i < top + thumb else " " for i in range(n)]


_TAGS = {"[done]": GREEN, "[now]": ACC, "[next]": FAINT}


def _tagged(s):
    for t, c in _TAGS.items():
        s = s.replace(t, c + t + RST + INK)
    return INK + s + RST


def md(text, w):
    """Light markdown for the terminal: # and ## headings, - and 1. lists, ``` blocks. Wraps to w."""
    out, fence = [], False
    for raw in str(text or "").replace("\r\n", "\n").split("\n"):
        if raw.strip().startswith("```"):
            fence = not fence
            continue
        if fence:
            out.append(SOFT + trunc(raw.replace("\t", "    "), w) + RST)
            continue
        if raw.startswith("# "):
            out += [ACC + BOLD + x + RST for x in wrap(raw[2:], w)]
            continue
        if re.match(r"^#{2,6} ", raw):
            out += [SOFT + BOLD + x + RST for x in wrap(raw.lstrip("#").strip(), w)]
            continue
        if not raw.strip():
            out.append("")
            continue
        m = re.match(r"^\s*(\d+\.|[-*])\s+(.*)$", raw)
        if m:
            mark = "• " if m.group(1) in "-*" else m.group(1).ljust(3)
            for i, x in enumerate(wrap(m.group(2), w - len(mark))):
                out.append((FAINT + mark + RST if i == 0 else " " * len(mark)) + _tagged(x))
            continue
        out += [INK + x + RST for x in wrap(raw, w)]
    return out


def field1(label, html, lw=13):
    return FAINT + label.ljust(lw) + RST + html


def field(label, text, iw, color=INK, lw=13):
    return [(" " * lw if i else FAINT + label.ljust(lw) + RST) + color + x + RST for i, x in enumerate(wrap(text, iw - lw))]


# ---- top-level views: the header tab strip (Tab / Shift+Tab cycle them in this order) ----
VIEWS = [("section", "Section", "Sec"), ("prio", "Priority", "Pri"), ("agents", "Agents", "Agt"), ("runs", "Runs", "Runs"),
         ("devices", "Devices", "Dev"), ("admin", "Admin", "Adm")]
VIEW_BLUE = bg(96, 165, 250) + DARK + BOLD


def views():
    return [v[0] for v in VIEWS]


def next_view(cur, step=1):
    vs = views()
    return vs[(vs.index(cur) + step) % len(vs)] if cur in vs else vs[0]


def view_bar(cur, compact=False, x=0):
    """The view tabs as one string plus clickable spots [(x0, x1, "view", id)] starting at column x. Current = filled."""
    out, spots = "", []
    for vid, lab, short in VIEWS:
        out += " " if out else ""
        x0 = x + vis(out)
        out += (VIEW_BLUE if vid == cur else SOFT) + f" {short if compact else lab} " + RST
        spots.append((x0, x + vis(out), "view", vid))
    return out, spots


def _head(cur, W, right=""):
    full = view_bar(cur)[0]
    compact = 12 + vis(full) + 30 > W  # depends on W only, so click spots do not depend on the right text
    pre = " " + ACC + BOLD + ("◆" if compact else "◆ ntkanban") + RST + "  "
    bar, spots = view_bar(cur, compact, vis(pre))
    left = pre + bar
    return pad(clip(left, W - vis(right)), W - vis(right)) + right, spots


def header(cur, W, right=""):
    """Screen title row for the runs, devices and admin screens: the view tab strip (cur = view id) and right text."""
    return _head(cur, W, right)[0]


def header_spots(cur, W):
    return _head(cur, W, "")[1]


def render_confirm(title, text, yes, no, W, H, yes_tone=None):
    """y / n confirm popup (62 wide). Returns (box, x0, y0, foot)."""
    w = min(62, W - 2)
    iw = w - 4
    rows = [INK + x + RST for x in wrap(text, iw)]
    rows += ["", (yes_tone or INVA) + " y " + RST + FAINT + f" {yes}   " + RST + INV + " n " + RST + FAINT + f" {no}" + RST]
    h = min(len(rows) + 4, H - 1)
    x0, y0 = place(w, h, W, H)
    return panel([title, ""] + rows, w, h), x0, y0, footer([("y", yes), ("n", no)], W, "")


# ---- help: one screen at a time, one column, 60 wide ----
HELP = {
    "board": ("Keys: board", [("h l ← →", "column"), ("j k ↑ ↓", "card"), ("Enter", "open task"), ("s", "start run (hub)"),
                              ("d", "delegate (hub)"), ("H L", "move card"), ("1 2 3", "Section, Priority, Agents"), ("Tab S-Tab", "next, previous view"),
                              ("p", "filter all, work, personal"), ("i", "show ideas"),
                              ("D", "devices (hub)"), (",", "admin (hub)"), ("r", "sync"), ("#NNN Enter", "jump to card"), ("q", "quit")]),
    "detail": ("Keys: task detail", [("Tab S-Tab", "next, previous tab"), ("[ ]  1-6", "previous, next, jump to tab"),
                                     ("j k ↑ ↓", "scroll one line"), ("^d ^u", "half page"), ("Space PgDn", "page down, PgUp up"),
                                     ("g G", "top, bottom"), ("m", "more fields (Details)"), ("e", "edit in $EDITOR (Body, Spec, Plan, Files)"),
                                     (", .", "pick file or run (Files, Runs)"), ("R", "this task's runs (hub)"), ("a w", "accept, answer run"),
                                     ("d", "delegate"), ("Esc q", "close")]),
    "devices": ("Keys: devices", [("j k", "select"), ("a", "add and pair (owner)"), ("r", "rotate token (owner)"),
                                  ("x", "revoke, asks y or n"), ("R", "refresh list"), ("Tab S-Tab", "next, previous view"),
                                  ("Esc", "back to board")]),
    "pair": ("Keys: pair", [("Tab", "name or scope"), ("j k", "pick scope"), ("Enter", "mint (owner: press twice)"),
                            ("c", "copy token (OSC 52)"), ("u", "copy hub URL"), ("v", "show or hide QR"),
                            ("R", "check first use"), ("Enter Esc", "done, token cleared")]),
    "admin": ("Keys: admin", [("j k", "menu or row"), ("Enter", "open"), ("x", "archive row (owner, asks y or n)"),
                              ("r", "reload rows"), ("Tab S-Tab", "next, previous view"), ("Esc", "back")]),
    "runs": ("Keys: runs", [("j k", "select run"), ("f", "filter"), ("a x", "accept, reject (review)"), ("w", "answer (needs input)"),
                            ("r", "retry (failed)"), ("c", "cancel (queued, running)"), ("Tab S-Tab", "next, previous view"), ("Esc", "back to board"), ("q", "quit")]),
}


def render_help(ctx, W, H):
    """(box, x0, y0) of the help popup for one screen."""
    title, keys = HELP.get(ctx) or HELP["board"]
    w = min(60, W - 2)
    rows = [SOFT + BOLD + pad(k, 13) + RST + INK + v + RST for k, v in keys]
    rows = rows[: max(H - 4, 1)]
    h = min(H - 2, len(rows) + 2)
    x0, y0 = place(w, h, W, H)
    return panel(rows, w, h, title=BOLD + INK + title + RST), x0, y0
