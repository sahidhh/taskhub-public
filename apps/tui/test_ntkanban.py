import io, json, re, sys, unittest
from unittest import mock
from datetime import date
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import os
import ntkanban as k


_SAVED_ENV = {}


def setUpModule():
    """A TASKHUB_* variable in the shell must not leak into the tests."""
    for name in [n for n in os.environ if n.startswith("TASKHUB_")]:
        _SAVED_ENV[name] = os.environ.pop(name)


def tearDownModule():
    os.environ.update(_SAVED_ENV)

T = date(2026, 10, 12)
def r(t, sec, prio="", due="", deck=False, prof="work"):
    return dict(id=t, title=t, section=sec, prio=prio, due=due, deck=deck, profile=prof, size="", next="")

class T_(unittest.TestCase):
    def test_bucket_sort_filter(self):
        rows = [r("a", "Idea", "Low"), r("b", "To-Do", "Low"), r("c", "To-Do", "High"),
                r("d", "To-Do", "Low", deck=True), r("e", "To-Do", "Low", due="2026-10-01"), r("f", "Bogus"),
                r("g", "To-Do", "High", prof="personal")]
        b = k.bucket(rows, T)
        self.assertEqual([x["title"] for x in b["To-Do"]], ["d", "e", "c", "g", "b"])
        self.assertEqual(len(b["Idea"]), 1)
        self.assertEqual([x["title"] for x in k.bucket(rows, T, "personal")["To-Do"]], ["g"])
    def test_trunc(self):
        self.assertEqual(k.trunc("abcdef", 4), "abc…")
        self.assertEqual(k.trunc("abc", 4), "abc")
class V2(unittest.TestCase):
    def test_window(self):
        self.assertEqual(k.window(3, 2, 3), (0, 3))
        s, e = k.window(10, 9, 3)
        self.assertEqual(e, 10); self.assertTrue(s <= 9 < e); self.assertEqual(e - s, 2)
        self.assertEqual(k.window(10, 0, 3), (0, 2))
    def test_meta_narrow(self):
        x = dict(r("a", "To-Do", "High", due="2026-10-13"), size="1h")
        full = k.meta(x, 40, T)
        self.assertIn("high", full); self.assertIn("1h", full); self.assertIn("tomorrow", full)
        narrow = k.meta(x, 14, T)
        self.assertIn("▲", narrow); self.assertNotIn("1h", narrow); self.assertNotIn("high", narrow)
    def test_meta_overdue_fits(self):
        x = r("a", "Enhancement", "Med", due="2026-10-05")  # 7d overdue
        self.assertIn("overdue 7d", k.meta(x, 30, T))
        m = k.meta(x, 11, T)  # real column width at 81 cols is 11
        self.assertLessEqual(k.vis(m), 11); self.assertIn("-7d", m)
    def test_frame_runs(self):
        b = k.bucket([r("a", "To-Do", "High")] * 9, T)
        for w in (60, 120):
            self.assertIn("TO-DO", k.frame(b, 2, 8, "all", 1, "", None, (w, 24), True))
            self.assertIn("next action", k.frame(b, 2, 0, "all", 1, "", b["To-Do"][0], (w, 24)))

PFX = {"Working": "Wo", "Pending": "Pe", "To-Do": "To", "Enhancement": "En", "Backlog": "Ba", "Idea": "Id", "To Learn": "TL"}
def board(n=3):
    rows = [r(f"Z{PFX[c]}{i:02d}", c, "High") for c in k.COLS for i in range(n)]
    return k.bucket(rows, T)
def textlines(s):
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", s).split("\n")

class S1(unittest.TestCase):
    def test_mouse_events(self):
        P = k.parse_input
        self.assertEqual(P("\x1b[<0;10;5M"), ([("mouse", "down", 9, 4)], ""))
        self.assertEqual(P("\x1b[<32;11;5M")[0], [("mouse", "drag", 10, 4)])
        self.assertEqual(P("\x1b[<0;11;5m")[0], [("mouse", "up", 10, 4)])
        self.assertEqual(P("\x1b[<64;3;3M")[0], [("mouse", "wheel_up", 2, 2)])
        self.assertEqual(P("\x1b[<65;3;3M")[0], [("mouse", "wheel_down", 2, 2)])
        self.assertEqual(P("\x1b[<2;1;1M"), ([], ""))
    def test_split_sequence(self):
        ev, rest = k.parse_input("\x1b[<0;1")
        self.assertEqual((ev, rest), ([], "\x1b[<0;1"))
        self.assertEqual(k.parse_input(rest + "0;5M"), ([("mouse", "down", 9, 4)], ""))
    def test_keys(self):
        P = k.parse_input
        self.assertEqual(P("j\x1b[Bq"), ([("key", "j"), ("key", "j"), ("key", "q")], ""))
        self.assertEqual(P("\x1b"), ([], "\x1b"))
        self.assertEqual(P("\x1b[1;2C")[0], [("key", "L")])
        self.assertEqual(P("\x1b[1;2D")[0], [("key", "H")])
        self.assertEqual(P("\x00K\xe0M")[0], [("key", "h"), ("key", "l")])
        self.assertEqual(P("\x1b[200~x")[0], [("key", "x")])
    def test_layout_hit(self):
        for size, ideas in (((120, 30), True), ((120, 30), False), ((60, 24), False)):
            b = board(12)
            for row in (0, 5):
                lay = k.layout(b, row, size, ideas)
                lines = textlines(k.frame(b, 0, row, "all", 1, "", None, size, ideas))
                found = 0
                for y, ln in enumerate(lines):
                    for m in re.finditer(r"Z(..)(\d+)", ln):
                        c = next(n for n, p in PFX.items() if p == m.group(1))
                        self.assertEqual(k.hit(lay, m.start(), y), (c, int(m.group(2))), (size, ideas, row, y))
                        self.assertEqual(k.hit(lay, m.start(), y + 1)[0], c)
                        found += 1
                self.assertGreater(found, 4)
    def test_hit_edges(self):
        b = board(2)
        lay = k.layout(b, 0, (120, 30), False)
        self.assertEqual(k.hit(lay, 5, 0), (None, None))
        self.assertEqual(k.hit(lay, 5, 29), (None, None))
        self.assertEqual(k.hit(lay, 5, 2)[1], None)
        self.assertEqual(k.hit(lay, 5, 7), ("Working", None))   # gap line of card 0
        self.assertEqual(k.hit(lay, lay["cw"] + 1, 5), ("Working", 0))  # separator -> left column
        self.assertEqual(k.hit(lay, 118, 5), ("Idea", None))  # rail
        lay5 = k.layout(b, 0, (120, 30), True)
        self.assertEqual(lay5["rail"], 0)
        self.assertEqual(k.hit(lay5, 105, 5)[0], "Idea")
        self.assertEqual(k.hit(lay5, 0, 5), (None, None))

class S2(unittest.TestCase):
    def setUp(self):
        import json, tempfile
        self.json = json
        self.old = (k.ERROR_LOG, k.write_move, dict(k.overrides))
        k.ERROR_LOG = Path(tempfile.mkdtemp()) / "err.log"
        k.overrides.clear()
        self.calls = []
        k.write_move = lambda rec, field, target: self.calls.append((rec["id"], field, target))
    def tearDown(self):
        k.ERROR_LOG, k.write_move = self.old[0], self.old[1]
        k.overrides.clear()
    def test_apply_overrides(self):
        rows = [r("a", "To-Do"), r("b", "Idea")]
        ov = {"a": ("Pending", 200, "pending"), "b": ("Working", 200, "ok")}
        out = k.apply_overrides(rows, ov, 150)
        self.assertEqual([x["section"] for x in out], ["Pending", "Working"])
        self.assertEqual(rows[0]["section"], "To-Do")  # input not mutated
        out = k.apply_overrides(rows, ov, 300)  # cache caught up -> ok entry dropped, pending stays
        self.assertEqual([x["section"] for x in out], ["Pending", "Idea"])
        self.assertNotIn("b", ov)
    def test_request_move_ok(self):
        st = {"status": "", "dirty": False}
        k.request_move(r("a", "To-Do"), "Pending", st, runner=lambda f: f())
        self.assertEqual(self.calls, [("a", "section", "Pending")])
        self.assertEqual(k.overrides["a"][0::2], ("Pending", "ok"))
        self.assertEqual(st["status"], ""); self.assertTrue(st["dirty"])
    def test_request_move_fail_rolls_back(self):
        def boom(rec, field, target): raise RuntimeError("hub HTTP 500")
        k.write_move = boom
        st = {"status": "", "dirty": False}
        k.request_move(r("a", "To-Do"), "Pending", st, runner=lambda f: f())
        self.assertNotIn("a", k.overrides)
        self.assertTrue(st["status"].startswith("move failed"))
        self.assertIn("move section a -> Pending", k.ERROR_LOG.read_text(encoding="utf-8"))
    def test_request_move_noops(self):
        st = {"status": "", "dirty": False}
        k.request_move(r("a", "To-Do"), "To-Do", st, runner=lambda f: f())
        k.request_move(r("a", "To-Do"), "Bogus", st, runner=lambda f: f())
        self.assertEqual(self.calls, []); self.assertEqual(st["status"], "")
        queued = []
        k.request_move(r("a", "To-Do"), "Pending", st, runner=queued.append)  # pending, not run yet
        k.request_move(r("a", "To-Do"), "Working", st, runner=lambda f: f())
        self.assertEqual(self.calls, []); self.assertEqual(len(queued), 1)
        self.assertIn("moving", st["status"])
    def test_follow(self):
        b = k.bucket([r("a", "Pending"), r("z", "Pending")] + [r("m", "To-Do")], T)
        vc = k.COLS[:-1]
        self.assertEqual(k.follow(b, vc, 2, 0, "z", "Pending"), (1, b["Pending"].index(next(x for x in b["Pending"] if x["id"] == "z"))))
        self.assertEqual(k.follow(b, vc, 2, 0, "z", "Idea"), (2, 0))

class S3(unittest.TestCase):
    def setUp(self):
        self.b = board(3)
        self.lay = k.layout(self.b, 0, (120, 30), False)
        cw = self.lay["cw"]
        self.x = {c: 2 + i * (cw + 1) for i, c in enumerate(self.lay["vc"])}  # inside each column
    def run_seq(self, evs):
        d, act = None, None
        for kind, c, y in evs:
            d, a = k.drag_step(d, ("mouse", kind, self.x[c], y), self.lay)
            act = a or act
        return d, act
    def test_click(self):
        d, act = self.run_seq([("down", "To-Do", 5), ("up", "To-Do", 5)])
        self.assertEqual((d, act), (None, ("click", "To-Do", 0)))
    def test_jitter_stays_click(self):
        d = None
        d, _ = k.drag_step(d, ("mouse", "down", self.x["To-Do"], 5), self.lay)
        d, _ = k.drag_step(d, ("mouse", "drag", self.x["To-Do"] + 1, 5), self.lay)
        self.assertFalse(d["active"])
        d, act = k.drag_step(d, ("mouse", "up", self.x["To-Do"] + 1, 5), self.lay)
        self.assertEqual(act, ("click", "To-Do", 0))
    def test_move_and_cancel(self):
        d, act = self.run_seq([("down", "To-Do", 5), ("drag", "Pending", 6), ("up", "Pending", 6)])
        self.assertEqual((d, act), (None, ("move", self.lay["ids"]["To-Do"][0], "Pending")))
        d, act = self.run_seq([("down", "To-Do", 5), ("drag", "Pending", 6), ("drag", "To-Do", 9), ("up", "To-Do", 9)])
        self.assertEqual((d, act), (None, ("cancel",)))
        d, act = self.run_seq([("down", "To-Do", 5), ("drag", "To-Do", 12), ("up", "To-Do", 12)])
        self.assertEqual(act, ("cancel",))  # active drag released over its own column
    def test_down_elsewhere_and_rail(self):
        d, act = k.drag_step(None, ("mouse", "down", self.x["To-Do"], 2), self.lay)
        self.assertEqual((d, act), (None, None))
        d, _ = k.drag_step(None, ("mouse", "down", self.x["To-Do"], 5), self.lay)
        d, _ = k.drag_step(d, ("mouse", "drag", 118, 6), self.lay)
        d, act = k.drag_step(d, ("mouse", "up", 118, 6), self.lay)
        self.assertEqual(act[0::2], ("move", "Idea"))
    def test_frame_drag(self):
        b = board(3)
        for W in (60, 120):
            lay = k.layout(b, 0, (W, 24), False)
            x = 2 + (lay["cw"] + 1) * 1
            dr = {"src": "To-Do", "k": 0, "id": "ZTo00", "x0": 2, "y0": 5, "x": x, "y": 7, "active": True}
            out = k.frame(b, 0, 0, "all", 1, "", None, (W, 24), False, drag=dr)
            txt = "\n".join(textlines(out))
            self.assertIn("drop → Pending", txt)
            self.assertIn("⤓ ZTo00", txt)  # ghost carries the dragged card's title
            for ln in textlines(out):
                self.assertLessEqual(k.vis(ln), W)
            dr["x"] = dr["x0"]  # over the source column: no drop target
            self.assertNotIn("drop → To-Do", "\n".join(textlines(k.frame(b, 0, 0, "all", 1, "", None, (W, 24), False, drag=dr))))
            dr["x"] = 118; dr["active"] = True  # rail (or off-board at 60 cols) must not crash
            k.frame(b, 0, 0, "all", 1, "", None, (W, 24), False, drag=dr)

class S4(unittest.TestCase):
    def setUp(self):
        self.old = k.request_move
        self.calls = []
        k.request_move = lambda rec, target, st, runner=None, field="section": self.calls.append((rec["id"], target))
    def tearDown(self):
        k.request_move = self.old
    def test_kb_move(self):
        b = k.bucket([r("a", "Working"), r("b", "Pending")], T)
        vc = k.COLS[:-1]
        self.assertFalse(k.kb_move(b, vc, 0, 0, -1, {}))  # left edge
        self.assertTrue(k.kb_move(b, vc, 0, 0, 1, {}))
        self.assertEqual(self.calls, [("a", "Pending")])
        self.assertFalse(k.kb_move(b, vc, 2, 0, 1, {}))  # empty column
        self.assertFalse(k.kb_move(b, vc, 3, 0, 1, {}))  # right edge
        self.assertEqual(len(self.calls), 1)
    def test_footer_hint_dropped_first(self):
        b = k.bucket([r("a", "Working")], T)
        wide = "\n".join(textlines(k.frame(b, 0, 0, "all", 1, "", None, (120, 24), True)))
        self.assertIn("H L move", wide)
        narrow = "\n".join(textlines(k.frame(b, 0, 0, "all", 1, "", None, (60, 24))))
        self.assertNotIn("p filter", narrow); self.assertIn("? more", narrow)  # design review: <= 5 hints, `? more` stays
        tiny = "\n".join(textlines(k.frame(b, 0, 0, "all", 1, "", None, (45, 24))))
        self.assertNotIn("H L move", tiny); self.assertIn("? more", tiny)

def rs(t, sec="To-Do", prio="", due="", size="", **kw):
    return dict(r(t, sec, prio, due), size=size, **kw)

class P1(unittest.TestCase):
    def test_bucket_prio(self):
        rows = [rs("a", "Idea", "High"), rs("b", prio="High", due="2026-10-20"), rs("c", prio="High", due="2026-10-01"),
                rs("d", prio="High", size="1h"), rs("e", prio="High", size="15m"), rs("f", prio="High", size="15m", due="2026-10-20"),
                rs("g", prio="Med"), rs("h", prio="Low", profile="personal")]
        b = k.bucket(rows, T, "all", "prio")
        self.assertEqual(list(b), ["High", "Med", "Low"])
        # overdue, due asc (size breaks ties), undated last: size small first, then title
        self.assertEqual([x["title"] for x in b["High"]], ["c", "f", "b", "e", "d", "a"])
        self.assertEqual([x["title"] for x in k.bucket(rows, T, "personal", "prio")["Low"]], ["h"])
    def test_bucket_prio_none_column(self):
        b = k.bucket([rs("a", prio="Low"), rs("b", "Idea")], T, "all", "prio")
        self.assertEqual(list(b), ["High", "Med", "Low", "None"])
        self.assertEqual([x["title"] for x in b["None"]], ["b"])
    def test_section_unchanged(self):
        self.assertEqual(list(k.bucket([], T)), k.COLS)
    def test_board_switch(self):
        self.assertEqual(k.board_key("section", "b"), "section")  # b is gone: Tab cycles views
        self.assertEqual(k.board_key("section", "2"), "prio")
        self.assertEqual(k.board_key("prio", "1"), "section")
        self.assertEqual(k.board_key("prio", "x"), "prio")
    def test_state(self):
        import tempfile
        f = Path(tempfile.mkdtemp()) / "s.json"
        self.assertEqual(k.load_board(f), "section")
        k.save_board("prio", f); self.assertEqual(k.load_board(f), "prio")
        f.write_text("{not json"); self.assertEqual(k.load_board(f), "section")
        f.write_text('{"board": "bogus"}'); self.assertEqual(k.load_board(f), "section")
    def test_overrides_per_field(self):
        rows = [rs("a", "To-Do", "Low")]
        ov = {"a": ("Pending", 200, "pending"), "a|prio": ("High", 200, "pending")}
        out = k.apply_overrides(rows, ov, 150)[0]
        self.assertEqual((out["section"], out["prio"]), ("Pending", "High"))
        out = k.apply_overrides(rows, {"a|prio": ("None", 200, "ok")}, 150)[0]
        self.assertEqual((out["section"], out["prio"]), ("To-Do", ""))
        ov = {"a|prio": ("High", 200, "ok")}
        k.apply_overrides(rows, ov, 300); self.assertEqual(ov, {})
    def test_request_move_prio(self):
        import tempfile
        old = (k.ERROR_LOG, k.write_move); calls = []
        k.ERROR_LOG = Path(tempfile.mkdtemp()) / "err.log"
        k.write_move = lambda rec, field, target: calls.append((rec["id"], field, target))
        k.overrides.clear(); st = {"status": "", "dirty": False}
        try:
            k.request_move(rs("a", prio="Low"), "Low", st, runner=lambda f: f(), field="prio")  # same column: no-op
            k.request_move(rs("a", prio="Low"), "To-Do", st, runner=lambda f: f(), field="prio")  # not a priority
            self.assertEqual(calls, [])
            k.request_move(rs("a", prio="Low"), "None", st, runner=lambda f: f(), field="prio")
            self.assertEqual(calls, [("a", "prio", "None")])
            self.assertEqual(k.overrides["a|prio"][0::2], ("None", "ok"))
            def boom(rec, field, target): raise RuntimeError("hub HTTP 500")
            k.write_move = boom; k.overrides.clear()
            k.request_move(rs("a", prio="Low"), "High", st, runner=lambda f: f(), field="prio")
            self.assertNotIn("a|prio", k.overrides); self.assertTrue(st["status"].startswith("move failed"))
        finally:
            k.ERROR_LOG, k.write_move = old; k.overrides.clear()
    def test_kb_move_prio(self):
        calls = []; old = k.request_move
        k.request_move = lambda rec, t, st, runner=None, field="section": calls.append((rec["id"], t, field))
        try:
            b = k.bucket([rs("a", prio="High")], T, "all", "prio")
            self.assertTrue(k.kb_move(b, list(b), 0, 0, 1, {}, "prio"))
            self.assertEqual(calls, [("a", "Med", "prio")])
        finally: k.request_move = old

class P2(unittest.TestCase):
    def test_frames_fit(self):
        rows = [rs(f"T{i}", c, p, due="2026-10-0%d" % (i % 9 + 1), size="1h", deck=i % 3 == 0)
                for i, (c, p) in enumerate((c, p) for c in k.COLS for p in ("High", "Med", "Low", ""))]
        for board in ("section", "prio"):
            b = k.bucket(rows, T, "all", board)
            for W in (60, 120):
                for ideas in (False, True):
                    for status in ("", "move failed: hub HTTP 500"):
                        for popup in (None, b[next(iter(b))][0]):
                            out = k.frame(b, 0, 0, "all", 1, status, popup, (W, 24), ideas, board=board)
                            for ln in textlines(out):
                                self.assertLessEqual(k.vis(ln), W, (board, W, ln))
            self.assertIn("Priority" if board else "", "\n".join(textlines(k.frame(b, 0, 0, "all", 1, "", None, (120, 24), board=board))))
        pr = "\n".join(textlines(k.frame(k.bucket(rows, T, "all", "prio"), 0, 0, "all", 1, "", None, (120, 24), True, board="prio")))
        self.assertIn("HIGH", pr); self.assertNotIn("IDEAS", pr); self.assertNotIn("i ideas", pr)
        self.assertIn("? more", pr)
    def test_header_spots(self):
        for W in (60, 120):
            line, spots = k.header(5, "all", "section", 1, "", W)
            self.assertLessEqual(k.vis(line), W)
            txt = re.sub(r"\x1b\[[0-9;]*m", "", line)
            kinds = {(kd, v) for _, _, kd, v in spots}
            self.assertEqual(kinds, {("view", v) for v in ("section", "prio", "agents", "runs", "devices", "admin")} | {("prof", "all"), ("prof", "work"), ("prof", "personal")})
            for x0, x1, kd, v in spots:
                self.assertIn(txt[x0:x1].strip()[:3].lower(), {"sec", "pri", "age", "agt", "run", "dev", "adm", "all", "wor", "per"})
                self.assertEqual(k.spot_at(spots, x0), (kd, v)); self.assertEqual(k.spot_at(spots, x1 - 1), (kd, v))
            self.assertIsNone(k.spot_at(spots, 0))
    def test_meta_prio_board(self):
        x = rs("a", "Working", "High", due="2026-10-05", size="1h")
        m = k.meta(x, 40, T, "prio")
        self.assertIn("working", m); self.assertNotIn("high", m)
        self.assertLessEqual(k.vis(k.meta(x, 11, T, "prio")), 11)
    def test_hit_prio_layout(self):
        rows = [rs(f"Z{p}{i:02d}", c, p) for p in ("Hi", "Me", "Lo") for i, c in enumerate(k.COLS)]
        for r_ in rows: r_["prio"] = {"Hi": "High", "Me": "Med", "Lo": "Low"}[r_["id"][1:3]]
        b = k.bucket(rows, T, "all", "prio")
        lay = k.layout(b, 0, (120, 30), True, "prio")
        self.assertEqual(lay["rail"], 0); self.assertEqual(lay["vc"], list(b))
        lay = k.layout(b, 0, (120, 30), False, "prio")
        self.assertEqual(lay["rail"], 0); self.assertEqual(k.hit(lay, 100, 5)[0], "Low")

class TestCode(unittest.TestCase):
    def test_find_code_and_card(self):
        r = {"id": "a", "code": "#005", "title": "Write release notes", "prio": "High", "deck": False,
             "size": "1 hr", "due": "", "profile": "work", "section": "To-Do", "next": ""}
        b = {"A": [], "B": [{**r, "code": "#004"}, r]}
        self.assertEqual(k.find_code(b, ["A", "B"], "5"), (1, 1))
        self.assertIsNone(k.find_code(b, ["A", "B"], "99"))
        self.assertIn("#005", k.card(r, 30, False, date(2026, 10, 15))[0])


# ---- T038/T039: API backend. A small fake hub is vendored here so the tests need no taskhub repo. ----
import json as _json, os, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlparse

TOKEN = "test-token-not-real"
SECS = {"working": "Working", "pending": "Pending", "todo": "To-Do", "idea": "Idea", "enhancement": "Enhancement", "backlog": "Backlog", "to-learn": "To Learn"}


class FakeHub:
    """In-memory hub: GET /v1/sections, /tasks, /tasks/:id, /changes. Records (path, headers) of each request."""
    def __init__(self):
        self.tasks, self.changes, self.requests = {}, [], []
        self.sections = {}
        self.poll = None
        self.fail = None
        self.fail_body = None  # optional JSON body for forced failures (e.g. {"error": "read_only"})
        self.op_result = None
        self.ops, self.op_status = [], None  # POSTed ops; op_status forces an answer status (e.g. "rejected:invalid")
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                url = urlparse(self.path); q = {a: b[0] for a, b in parse_qs(url.query).items()}
                hub.requests.append((self.path, dict(self.headers)))
                if hub.fail:
                    return self.send(hub.fail, {"error": "x", "message": "x"})
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self.send(401, {"error": "unauthorized", "message": "bad token"})
                st, obj = hub.route(url.path, q)
                self.send(st, obj)
            def do_POST(self):
                body = _json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                hub.requests.append((self.path, dict(self.headers)))
                if hub.fail:
                    return self.send(hub.fail, hub.fail_body or {"error": "x", "message": "x"})
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self.send(401, {"error": "unauthorized", "message": "bad token"})
                if urlparse(self.path).path != "/v1/ops":
                    return self.send(404, {"error": "not_found", "message": "x"})
                self.send(200, {"answers": [hub.run_op(op) for op in body["ops"]]})
            def send(self, st, obj):
                raw = _json.dumps(obj).encode()
                self.send_response(st)
                self.send_header("Content-Length", str(len(raw)))
                if hub.poll:
                    self.send_header("X-Poll-Seconds", str(hub.poll))
                self.end_headers(); self.wfile.write(raw)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown(); self.srv.server_close()

    def log(self, entity, eid, field="x"):
        self.changes.append({"seq": len(self.changes) + 1, "entity": entity, "entity_id": eid, "field": field})

    def add_section(self, sid, label, color, order=None, archived=False):
        self.sections[sid] = {"id": sid, "label": label, "icon": "i", "color": color, "archived": archived,
                              "order": order if order is not None else len(self.sections) + 1, "rev": 1}
        self.log("section", sid)

    def add_task(self, tid, name, code, **f):
        self.tasks[tid] = {"id": tid, "code": code, "name": name, "status": "active", "section": "todo", "priority": None,
                           "size": None, "profile": None, "due": None, "on_deck": False, "next_action": None,
                           "done_when": None, **f}
        self.log("task", tid)

    def change(self, tid, **f):
        self.tasks[tid].update(f); self.log("task", tid)

    def run_op(self, op):
        """CAS set: change the field only if it still equals `old` (one answer per op)."""
        self.ops.append(op)
        t = self.tasks[op["task"]]
        if self.op_status:
            return {"op_id": op["op_id"], "status": self.op_status, "result": self.op_result}
        rev = t.get("rev", 1)
        if t.get(op["field"]) != op["old"]:
            return {"op_id": op["op_id"], "status": "conflict", "result": {"current": t.get(op["field"]), "rev": rev}}
        t[op["field"]] = op["new"]; t["rev"] = rev + 1; self.log("task", op["task"], op["field"])
        return {"op_id": op["op_id"], "status": "ok", "result": {"current": op["new"], "rev": rev + 1}}

    def route(self, path, q):
        if path == "/v1/sections":
            return 200, {"sections": list(self.sections.values())}
        if path == "/v1/tasks":
            after, seq = (q["cursor"].split(":")[0], int(q["cursor"].split(":")[1])) if "cursor" in q else ("", len(self.changes))
            ids = sorted(i for i, t in self.tasks.items() if i > after and t["status"] == q.get("status", t["status"]))
            lim = int(q.get("limit", 200)); page = ids[:lim]
            return 200, {"tasks": [self.tasks[i] for i in page], "seq": seq, "next_cursor": f"{page[-1]}:{seq}" if len(ids) > lim else None}
        if path.startswith("/v1/tasks/"):
            t = self.tasks.get(path[len("/v1/tasks/"):])
            return (200, {"task": dict(t, body="secret"), "docs": [], "runs": []}) if t else (404, {"error": "not_found", "message": "x"})
        if path == "/v1/changes":
            rows = [c for c in self.changes if c["seq"] > int(q["since"])][:int(q.get("limit", 200))]
            return 200, {"changes": rows, "next_since": rows[-1]["seq"] if rows else int(q["since"])}
        return 404, {"error": "not_found", "message": "x"}


class T_Api(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub(); self.addCleanup(self.hub.close)
        self.dir = Path(tempfile.mkdtemp())
        self.clock = [1000.0]
        self.be = k.HubBackend(self.hub.url, TOKEN, self.dir, now=lambda: self.clock[0])
        cols, hue, word, glyph = list(k.COLS), dict(k.HUE), dict(k.SEC_WORD), dict(k.SEC_GLYPH)
        def restore():
            k.COLS[:] = cols
            for d, s in ((k.HUE, hue), (k.SEC_WORD, word), (k.SEC_GLYPH, glyph)):
                d.clear(); d.update(s)
        self.addCleanup(restore)
        for sid, name in SECS.items():
            self.hub.add_section(sid, name, "#6ac896")

    def titles(self, rows, prof="all"):
        return {c: [x["title"] for x in v] for c, v in k.bucket(rows, T, prof).items()}

    def test_tasks_per_section(self):  # AC-001
        spec = [("Ship it", "working", "high", "work", "1hr", "2026-10-20", True, "do it", "done"), ("Plan", "todo", "low", "personal", None, None, False, "", ""),
                ("Later", "idea", None, "work", "halfday", None, False, "", ""), ("Fix", "todo", "med", "work", "15min", "2026-10-01", False, "x", ""),
                ("Pend", "pending", "med", "work", None, None, False, "", "")]
        for n, (name, sec, pr, prof, size, due, deck, nxt, dw) in enumerate(spec, 1):
            self.hub.add_task(f"T{n:03d}", name, n, status="active", section=sec, priority=pr, profile=prof, size=size, due=due, on_deck=deck, next_action=nxt, done_when=dw)
        self.hub.add_task("T900", "Gone", 9, status="done", section="todo")  # not active: absent
        self.be.sync()
        synced, hrows = self.be.load()
        self.assertEqual(synced, 1000.0)
        self.assertEqual(self.titles(hrows)["To-Do"], ["Fix", "Plan"])
        self.assertEqual(self.titles(hrows)["Working"], ["Ship it"])
        self.assertEqual(self.titles(hrows, "work")["To-Do"], ["Fix"])
        self.assertNotIn("Gone", [x["title"] for x in hrows])
        self.assertEqual([r["code"] for r in sorted(hrows, key=lambda r: r["id"])], ["#001", "#002", "#003", "#004", "#005"])

    def test_new_section_shows_with_color(self):  # AC-002
        self.hub.add_task("T001", "Study", 1, section="todo")
        self.be.sync()
        self.be.load()
        self.assertNotIn("Research", k.COLS)
        self.hub.add_section("research", "Research", "#112233", order=0)
        self.hub.add_task("T002", "Read papers", 2, section="research")
        self.be.sync()  # incremental: the feed carries the section change
        _, rows = self.be.load()
        self.assertIn("Research", k.COLS)
        self.assertEqual(k.HUE["Research"], (0x11, 0x22, 0x33))
        self.assertEqual(self.titles(rows)["Research"], ["Read papers"])
        self.assertEqual(k.COLS[-1], "Idea")
        self.assertIn("Research", k.visible(200, True))

    def test_new_section_on_initial_sync_and_recolor(self):
        self.hub.add_section("research", "Research", "#112233")
        self.be.sync(); self.be.load()
        self.assertEqual(k.HUE["Research"], (17, 34, 51))
        self.hub.sections["research"]["color"] = "#ff0000"; self.hub.log("section", "research", "color")
        self.be.sync(); self.be.load()
        self.assertEqual(k.HUE["Research"], (255, 0, 0))

    def test_archived_section_shows_only_while_used(self):
        self.hub.add_section("old", "Old", "#010203", archived=True)
        self.hub.add_task("T001", "Legacy", 1, section="old")
        self.be.sync(); _, rows = self.be.load()
        self.assertEqual(self.titles(rows)["Old (archived)"], ["Legacy"])
        self.hub.change("T001", section="todo")
        self.be.sync(); self.be.load()
        self.assertNotIn("Old (archived)", k.COLS)

    def test_incremental_sync_uses_changes_only(self):
        self.hub.add_task("T001", "A", 1); self.hub.add_task("T002", "B", 2)
        self.be.sync()
        self.hub.requests.clear()
        self.be.sync()
        self.assertEqual([p.split("?")[0] for p, _ in self.hub.requests], ["/v1/changes"])
        self.hub.change("T001", section="working", name="A2"); self.hub.change("T002", status="done")
        self.hub.add_task("T003", "C", 3)
        self.be.sync()
        _, rows = self.be.load()
        self.assertEqual(sorted((r["title"], r["section"]) for r in rows), [("A2", "Working"), ("C", "To-Do")])
        self.assertTrue(all("body" not in t for t in self.be._cache()["tasks"].values()))

    def test_paging_keeps_first_seq(self):
        for n in range(5):
            self.hub.add_task(f"T{n:03d}", f"t{n}", n + 1)
        with mock.patch.object(k, "HUB_PAGE", 2):
            self.be.sync()
        self.assertEqual(len(self.be.load()[1]), 5)
        self.assertEqual(sum(p.startswith("/v1/tasks?") for p, _ in self.hub.requests), 3)
        self.assertEqual(self.be._cache()["seq"], len(self.hub.changes))

    def test_x_client_header_and_bearer(self):
        self.be.sync()
        self.assertTrue(self.hub.requests)
        for _, h in self.hub.requests:
            self.assertEqual(h["X-Client"], f"ntkanban/{k.VERSION}")
        self.assertTrue(k.VERSION)

    def test_poll_seconds(self):
        self.assertEqual(self.be.poll_seconds, 20)
        self.hub.poll = 120
        self.be.sync()
        self.assertEqual(self.be.poll_seconds, 120)
        self.hub.poll = 5  # never below 20 s
        self.be.sync()
        self.assertEqual(self.be.poll_seconds, 20)
        self.hub.poll = 120; self.be.sync()
        self.hub.poll = None; self.be.sync()  # header gone: back to 20 s
        self.assertEqual(self.be.poll_seconds, 20)

    def test_poll_due_clock(self):
        self.assertFalse(k.poll_due(119.9, 100, 20))
        self.assertTrue(k.poll_due(120, 100, 20))
        self.assertFalse(k.poll_due(120, 100, 120))
        self.assertTrue(k.poll_due(220, 100, 120))

    def test_offline_reads_cache_only(self):
        self.hub.add_task("T001", "Keep", 1, section="working")
        self.be.sync()
        self.clock[0] = 2000.0
        self.hub.close()
        with self.assertRaises(k.HubOffline):
            self.be.sync()
        synced, rows = self.be.load()
        self.assertEqual(synced, 1000.0)  # stale time stays, cache intact
        self.assertEqual(self.titles(rows)["Working"], ["Keep"])

    def test_5xx_is_offline_and_keeps_cache(self):
        self.hub.add_task("T001", "Keep", 1)
        self.be.sync()
        self.hub.fail = 503
        with self.assertRaises(k.HubOffline):
            self.be.sync()
        self.assertEqual(len(self.be.load()[1]), 1)

    def test_401_says_repair_and_keeps_cache(self):
        self.hub.add_task("T001", "Keep", 1)
        self.be.sync()
        bad = k.HubBackend(self.hub.url, "wrong-not-real", self.dir, now=lambda: 5.0)
        with self.assertRaises(k.HubUnauthorized) as cm:
            bad.sync()
        self.assertIn("re-pair this device", str(cm.exception))
        self.assertNotIn("wrong-not-real", str(cm.exception))
        self.assertEqual(len(self.be.load()[1]), 1)

    def test_no_cache_is_empty(self):
        self.assertEqual(self.be.load(), (None, []))

    def test_other_4xx_is_hub_error(self):
        self.hub.fail = 400
        with self.assertRaises(k.HubError):
            self.be.sync()

    def test_from_env_token_sources(self):
        tf = self.dir / "tok"; tf.write_text(TOKEN + "\n")
        with mock.patch.object(k, "HUB_CONFIG", self.dir / "none.json"):
            be = k.HubBackend.from_env({"TASKHUB_URL": self.hub.url, "TASKHUB_TOKEN_FILE": str(tf), "TASKHUB_STATE_DIR": str(self.dir)})
            be.sync(); self.assertEqual(len(be.load()[1]), 0)
            be = k.HubBackend.from_env({"TASKHUB_URL": self.hub.url, "TASKHUB_TOKEN": TOKEN, "TASKHUB_STATE_DIR": str(self.dir / "b")})
            be.sync()
            with self.assertRaises(RuntimeError) as cm:
                k.HubBackend.from_env({"TASKHUB_URL": self.hub.url})
            self.assertIn("no hub token", str(cm.exception))

    def test_off_by_default_and_switch(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("TASKHUB_URL", None)
            self.assertFalse(k.api_mode())
        with mock.patch.dict(os.environ, {"TASKHUB_URL": self.hub.url}), mock.patch.object(k, "_BACKEND", self.be):
            self.assertTrue(k.api_mode())
            self.hub.add_task("T001", "Via module", 1)
            k.sync()
            self.assertEqual([x["title"] for x in k.load()[1]], ["Via module"])
            self.assertEqual(k.mode(), "api")

    # ---- T039: moves ----
    def move_setup(self):
        self.hub.add_task("T003", "Ship it", 3, section="working", priority="high")
        self.be.sync()
        _, rows = self.be.load()
        self.row = rows[0]
        self.assertEqual((self.row["code"], self.row["section"]), ("#003", "Working"))
        self.st = {"status": "", "dirty": False}
        k.overrides.clear()
        self.addCleanup(k.overrides.clear)
        self.addCleanup(setattr, k, "ERROR_LOG", k.ERROR_LOG)
        k.ERROR_LOG = self.dir / "err.log"  # error log goes to the temp dir, never the repo
        p = mock.patch.dict(os.environ, {"TASKHUB_URL": self.hub.url}); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(k, "_BACKEND", self.be); p.start(); self.addCleanup(p.stop)

    def test_move_ok_sends_one_cas_op(self):  # AC-002
        self.move_setup()
        self.be.new_id = lambda: "01M7Z00000000000000000TEST"
        k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertEqual(self.hub.ops, [{"op_id": "01M7Z00000000000000000TEST", "kind": "set", "task": "T003", "field": "section",
                                         "old": "working", "new": "pending", "client_at": k.iso_ms(1000.0), "schema": 1}])
        self.assertEqual(self.hub.tasks["T003"]["section"], "pending")  # hub has the new value
        self.assertEqual(k.overrides["T003"][0::2], ("Pending", "ok"))  # card stays
        self.assertEqual(self.st["status"], "")
        _, rows = self.be.load()
        self.assertEqual(self.titles(rows)["Pending"], ["Ship it"])
        self.assertEqual(self.titles(k.apply_overrides(rows, k.overrides, 0))["Pending"], ["Ship it"])

    def test_move_conflict_rolls_back_with_exact_header(self):  # AC-001
        self.move_setup()
        self.hub.change("T003", section="todo")  # the phone moved it first; our cache still says working
        k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertEqual(self.st["status"], "conflict: #003 is now in todo")
        self.assertNotIn("T003", k.overrides)  # rolled back
        self.assertEqual(self.hub.tasks["T003"]["section"], "todo")  # hub untouched by our op
        _, rows = self.be.load()
        self.assertEqual(self.titles(k.apply_overrides(rows, k.overrides, 0))["Working"], ["Ship it"])  # card back in the old section
        self.assertTrue(self.st["dirty"])
        self.assertIn("conflict: #003 is now in todo", (self.dir / "err.log").read_text(encoding="utf-8"))
        k.overrides.clear(); self.be.sync()  # the next poll shows the hub value
        self.assertEqual(self.titles(self.be.load()[1])["To-Do"], ["Ship it"])
        line = k.header(1, "all", "section", 1, self.st["status"], 200)[0]
        self.assertIn("conflict: #003 is now in todo", re.sub(r"\x1b\[[0-9;]*m", "", line))

    def test_move_priority_cas_and_conflict(self):
        self.move_setup()
        k.request_move(self.row, "None", self.st, runner=lambda f: f(), field="prio")
        self.assertEqual((self.hub.ops[0]["field"], self.hub.ops[0]["old"], self.hub.ops[0]["new"]), ("priority", "high", None))
        self.assertIsNone(self.hub.tasks["T003"]["priority"])
        self.assertEqual(self.be.load()[1][0]["prio"], "")
        k.overrides.clear(); self.hub.change("T003", priority="low")
        k.request_move(self.be.load()[1][0], "Med", self.st, runner=lambda f: f(), field="prio")  # cache says None, hub says low
        self.assertEqual(self.st["status"], "conflict: #003 priority is now low")
        self.assertNotIn("T003|prio", k.overrides)

    def test_move_offline_rolls_back_with_move_failed(self):
        self.move_setup()
        self.hub.close()
        k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertTrue(self.st["status"].startswith("move failed: "), self.st["status"])
        self.assertNotIn("T003", k.overrides)
        self.assertEqual(self.be._cache()["tasks"]["T003"]["section"], "working")

    def test_move_read_only_403_says_hub_is_read_only(self):  # O14
        self.move_setup()
        self.hub.fail = 403
        self.hub.fail_body = {"error": "read_only", "message": "The hub is frozen."}
        k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertEqual(self.st["status"], "move failed: hub is read-only")
        self.assertNotIn("T003", k.overrides)

    def test_move_refused_includes_reason(self):  # O15
        self.move_setup()
        self.hub.op_status = "rejected:invalid"
        self.hub.op_result = {"message": "bad field"}
        k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertEqual(self.st["status"], "move failed: hub refused: rejected:invalid (bad field)")

    @unittest.skipUnless(os.name == "posix", "POSIX modes only")
    def test_token_file_world_readable_warns(self):  # O17
        import io
        from contextlib import redirect_stderr
        tf = self.dir / "tok"
        tf.write_text(TOKEN, encoding="utf-8"); tf.chmod(0o644)
        buf = io.StringIO()
        with redirect_stderr(buf):
            k.HubBackend.from_env({"TASKHUB_URL": self.hub.url, "TASKHUB_TOKEN_FILE": str(tf), "TASKHUB_STATE_DIR": str(self.dir)})
        self.assertIn("readable by other users", buf.getvalue())
        self.assertNotIn(TOKEN, buf.getvalue())

    def test_move_5xx_401_and_refused_use_move_failed(self):
        self.move_setup()
        self.hub.fail = 503
        k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertTrue(self.st["status"].startswith("move failed: "), self.st["status"])
        self.hub.fail = None; self.hub.op_status = "rejected:invalid"
        k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertEqual(self.st["status"], "move failed: hub refused: rejected:invalid")
        self.assertNotIn("T003", k.overrides)
        self.hub.op_status = None
        bad = k.HubBackend(self.hub.url, "wrong-not-real", self.dir, now=lambda: 5.0)
        with mock.patch.object(k, "_BACKEND", bad):
            k.request_move(self.row, "Pending", self.st, runner=lambda f: f())
        self.assertEqual(self.st["status"], "move failed: re-pair this device")
        self.assertEqual(self.hub.tasks["T003"]["section"], "working")

    def test_move_same_column_and_unknown_target_send_nothing(self):
        self.move_setup()
        k.request_move(self.row, "Working", self.st, runner=lambda f: f())
        k.request_move(self.row, "Bogus", self.st, runner=lambda f: f())
        self.assertEqual(self.hub.ops, [])

    def test_move_uses_hub_section_ids_for_new_sections(self):
        self.hub.add_section("research", "Research", "#112233")
        self.move_setup()
        k.request_move(self.row, "Research", self.st, runner=lambda f: f())
        self.assertEqual(self.hub.ops[0]["new"], "research")

    # ---- T039: backend selection ----
    def test_backend_selection(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("TASKHUB_URL", None)
            with self.assertRaises(RuntimeError) as cm:
                k.mode()
            self.assertIn("TASKHUB_URL", str(cm.exception))
            with self.assertRaises(RuntimeError):
                k.sync()
            os.environ["TASKHUB_URL"] = self.hub.url
            self.assertEqual(k.mode(), "api")

    def test_no_retired_backend_reference_left(self):  # AC-003
        for f in ("ntkanban.py", "test_ntkanban.py", "README.md"):
            text = (Path(__file__).parent / f).read_text(encoding="utf-8").lower()
            self.assertNotIn("not" + "ion", text, f)

    def test_hub_row_shape(self):
        row = k.hub_row({"id": "X", "code": 7, "name": " Hi ", "priority": "med", "size": "halfday", "profile": "Work",
                         "section": "todo", "due": "2026-10-20T00:00:00Z", "on_deck": True, "next_action": " n ", "done_when": "d"},
                        {"todo": "To-Do"})
        self.assertEqual(row, {"id": "X", "code": "#007", "title": "Hi", "prio": "Med", "section": "To-Do", "profile": "work",
                               "size": "half-day", "due": "2026-10-20", "deck": True, "next": "n", "done": "d"})
        self.assertEqual(k.hub_row({"id": "Y"}, {})["title"], "(untitled)")
        self.assertEqual(k.find_code({"To-Do": [row]}, ["To-Do"], "7"), (0, 0))


class Portable(unittest.TestCase):
    """The app runs for a stranger: standard TLS, system editor, owner-only cache, importable anywhere."""
    def test_import_needs_no_windows_modules(self):
        import subprocess, tempfile
        here = Path(__file__).parent
        code = ("import sys; sys.path.insert(0, %r); import ntkanban; "
                "sys.exit(1 if 'msvcrt' in sys.modules else 0)" % str(here))
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "HOME": home, "USERPROFILE": home}
            res = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_help_and_version_need_no_tui_and_no_token(self):
        import subprocess
        here = Path(__file__).parent
        env = {k_: v for k_, v in os.environ.items() if not k_.startswith("TASKHUB_")}
        for flag, want in (("--help", "TASKHUB_URL"), ("--version", "ntkanban " + k.__version__)):
            res = subprocess.run([sys.executable, str(here / "ntkanban.py"), flag], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(want, res.stdout)
        res = subprocess.run([sys.executable, str(here / "ntkanban.py"), "--bogus"], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 2)

    def test_pre_check_exits_before_main_starts(self):
        for flag in ("--help", "--version"):
            with self.assertRaises(SystemExit) as cm, mock.patch("sys.stdout", io.StringIO()):
                k.main([flag])
            self.assertEqual(cm.exception.code, 0)

    def test_ssl_context_prefers_ssl_cert_file(self):
        with mock.patch.object(k.ssl, "create_default_context") as m:
            k.ssl_context({"SSL_CERT_FILE": "/etc/ca.pem"})
        m.assert_called_once_with(cafile="/etc/ca.pem")

    def test_ssl_context_uses_certifi_when_importable(self):
        fake = mock.Mock(where=lambda: "/certifi/cacert.pem")
        with mock.patch.dict(sys.modules, {"certifi": fake}), mock.patch.object(k.ssl, "create_default_context") as m:
            k.ssl_context({})
        m.assert_called_once_with(cafile="/certifi/cacert.pem")

    def test_ssl_context_without_certifi_uses_system_store(self):
        with mock.patch.dict(sys.modules, {"certifi": None}), mock.patch.object(k.ssl, "create_default_context") as m:
            k.ssl_context({})
        m.assert_called_once_with(cafile=None)

    def test_editor_command_prefers_visual_then_editor(self):
        self.assertEqual(k.editor_command("f.md", {"VISUAL": "code -w", "EDITOR": "vi"}, "linux"), (["code", "-w", "f.md"], True))
        self.assertEqual(k.editor_command("f.md", {"EDITOR": "vi"}, "win32"), (["vi", "f.md"], True))

    def test_editor_command_system_opener(self):
        self.assertEqual(k.editor_command("f.md", {}, "win32"), (None, False))  # os.startfile
        self.assertEqual(k.editor_command("f.md", {}, "darwin"), (["open", "f.md"], False))
        self.assertEqual(k.editor_command("f.md", {}, "linux"), (["xdg-open", "f.md"], False))

    def test_run_editor_windows_fallback_uses_startfile(self):
        with mock.patch.object(k, "editor_command", return_value=(None, False)), mock.patch.object(k.os, "startfile", create=True) as sf,                 mock.patch("builtins.input", return_value=""):
            k.run_editor("f.md")
        sf.assert_called_once_with("f.md")

    def test_enable_vt_is_a_noop_off_windows(self):
        with mock.patch.object(k.os, "name", "posix"):
            self.assertIsNone(k.enable_vt())

    def test_cache_file_is_owner_only(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        be = k.HubBackend("http://hub.invalid", TOKEN, d)
        real, modes = os.open, []
        def spy(path, flags, mode=0o777, **kw):
            modes.append(mode); return real(path, flags, mode, **kw)
        with mock.patch.object(k.os, "open", spy):
            be._save({"seq": 1, "tasks": {}, "sections": [], "synced": 1})
        self.assertEqual(modes, [0o600])
        if os.name == "posix":
            self.assertEqual(be.cache_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(be.cache_path.read_text(encoding="utf-8"))["seq"], 1)


if __name__ == "__main__": unittest.main()
