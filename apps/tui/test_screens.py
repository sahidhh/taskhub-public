"""Screens: task detail, devices and pairing, admin, help. Hub calls are mocked."""
import os, re, sys, unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import ntkanban as k
import detail_ui as D
import tui

_SAVED_ENV = {}


def setUpModule():
    for name in [n for n in os.environ if n.startswith("TASKHUB_")]:
        _SAVED_ENV[name] = os.environ.pop(name)


def tearDownModule():
    os.environ.update(_SAVED_ENV)


T = date(2026, 11, 19)
FAKE_TOKEN = "thd_FAKE_TOKEN_for_tests_only_0000000000000"
SIZES = [(80, 24), (79, 24), (100, 32), (120, 40)]


def plain(s):
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07", "", s).split("\n")


def row(tid="T1", **kw):
    r = dict(id=tid, code="#001", title="Pair devices from ntkanban (QR + token screen)", prio="High", section="Working",
             profile="work", size="half-day", due="2026-11-22", deck=True, next="Review the keys", done="phone pairs")
    r.update(kw)
    return r


LONG = "\n".join(["# Goal", "Mint a device token.", "", "## Notes"] + [f"- note line {i} " + "word " * 12 for i in range(40)])
TASK = {"task": {"id": "T1", "name": "Pair devices", "body": LONG, "body_rev": 7, "rev": 31, "delegate": 1, "runner": "runner-a",
                 "project": "taskhub", "updated": "2026-11-19T08:41:00.000Z", "created": "2026-11-17T18:02:00.000Z",
                 "blocked_by": ["T2"], "checks": ["unit", "lint"], "model": "sonnet", "next_action": "Review the keys",
                 "done_when": "device pairing works", "due": "2026-11-22"},
        "docs": [{"kind": "spec", "name": "", "rev": 3, "size": 900, "updated_by": "laptop"},
                 {"kind": "attach", "name": "handoff.md", "rev": 1, "size": 2100, "updated_by": "run Q7K2M9"},
                 {"kind": "attach", "name": "hub-urls.txt", "rev": 1, "size": 300, "updated_by": "admin-cli"}],
        "runs": [{"id": "01RUN000000000000000Q7K2M9", "state": "review", "runner": "runner-a", "started_at": "2026-11-19T08:02:00Z",
                  "branch": "impl/001-pair-qr", "attempt": 2, "result": "checks pass"},
                 {"id": "01RUN0000000000000004R1B0X", "state": "failed", "runner": "runner-a", "reason": "lease expired x3", "attempt": 3}]}


def loaded():
    st = D.new(row())
    st["data"]["task"] = TASK
    st["data"]["doc:spec"] = {"kind": "spec", "rev": 3, "text": "# Spec\n1. D opens Devices", "updated_by": "laptop"}
    st["data"]["doc:plan"] = {"missing": True}
    st["data"]["doc:attach:handoff.md"] = {"rev": 1, "text": "# Handoff\nState: 3 of 6"}
    return st


CTX = {"runs": [], "codes": {"T2": {"code": "#002", "title": "stage A"}}, "today": T}


def check_fit(tc, out, W, H, tag=""):
    lines = plain(out)
    tc.assertEqual(len(lines), H, tag)
    for ln in lines:
        tc.assertLessEqual(len(ln), W, (tag, ln))


class Detail(unittest.TestCase):
    def frame(self, st, size=(80, 24), ctx=CTX, r=None):
        b = k.bucket([r or row()], T)
        return k.frame(b, 0, 0, "all", 1, "", r or row(), size, detail=st, dctx=ctx)

    def test_every_tab_fits_every_size(self):
        st = loaded()
        for W, H in SIZES:
            for tab in range(6):
                for more in (False, True):
                    for scroll in (0, 5, 999):
                        st["tab"], st["more"], st["scroll"][tab] = tab, more, scroll
                        check_fit(self, self.frame(st, (W, H)), W, H, (W, H, tab, more, scroll))

    def test_popup_is_76x21_at_80x24_with_rounded_border(self):
        g = D.geom(80, 24)
        self.assertEqual((g["w"], g["h"], g["VH"]), (76, 21, 15))
        box, x0, y0, foot = D.render(loaded(), row(), 80, 24, CTX)
        self.assertEqual(len(box), 21)
        self.assertTrue(all(tui.vis(b) == 76 for b in box))
        plain_box = [tui.strip(b) for b in box]
        self.assertTrue(plain_box[0].startswith("╭─ #001  Pair devices ") and plain_box[0].endswith("╮"))  # title in the border
        self.assertTrue(plain_box[-1].startswith("╰") and plain_box[-1].endswith("╯"))
        for ln in plain_box[1:-1]:
            self.assertTrue(ln.startswith("│ ") and ln.endswith(" │"), ln)  # border + 1 column of padding
        self.assertLessEqual(tui.vis(foot), 80)

    def test_tab_bar_reads_as_tabs(self):
        st = loaded()
        top, under, spots = D.tab_bar(st, 72)
        self.assertEqual(tui.vis(top), 52); self.assertEqual(tui.vis(under), 72)
        t = tui.strip(top)
        for i, name in enumerate(D.TABS):
            self.assertIn(f"{i + 1} {name}", t)  # digit shown on every tab
        self.assertIn(tui.ACC + "[1m 1 Details", top)  # active: bold accent
        self.assertEqual(under.count("━"), len(" 1 Details ") + 0)  # heavy underline only under the active tab
        self.assertNotIn(tui.INV, top)
        self.assertEqual([i for *_, i in spots], list(range(6)))

    def test_tab_contrast_at_least_4_5(self):
        def lum(c):
            f = lambda v: (v / 255 / 12.92) if v / 255 <= 0.03928 else ((v / 255 + 0.055) / 1.055) ** 2.4
            return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2])
        rgb = lambda code: tuple(int(x) for x in code.split("38;2;")[1].rstrip("m").split(";"))
        bgc = (23, 26, 35)
        for name in ("SOFT", "FAINT", "ACC"):
            c = rgb(getattr(tui, name))
            ratio = (lum(c) + 0.05) / (lum(bgc) + 0.05)
            self.assertGreaterEqual(ratio, 4.5, name)

    def test_hit_tab_inside_outside(self):
        g = D.geom(80, 24)
        st = loaded()
        tx = g["x"] + 2
        self.assertEqual(D.hit(80, 24, tx + 1, g["y"] + 3, st), ("tab", 0))
        self.assertEqual(D.hit(80, 24, tx + 11 + 2, g["y"] + 3, st), ("tab", 1))  # " 1 Details " is 11 wide
        self.assertEqual(D.hit(80, 24, tx + 11 + 2, g["y"] + 4, st), ("tab", 1))  # underline row counts too
        self.assertEqual(D.hit(80, 24, tx + 60, g["y"] + 3, st), ("in",))          # empty tab-row space
        self.assertEqual(D.hit(80, 24, tx + 5, g["y"] + 10, st), ("in",))          # scroll area
        self.assertEqual(D.hit(80, 24, g["x"], g["y"], st), ("in",))               # border corner is inside
        self.assertEqual(D.hit(80, 24, g["x"] + g["w"] - 1, g["y"] + 8, st), ("in",))
        self.assertIsNone(D.hit(80, 24, g["x"] - 1, g["y"] + 5, st))
        self.assertIsNone(D.hit(80, 24, 5, 0, st))
        self.assertIsNone(D.hit(80, 24, g["x"] + 3, g["y"] + g["h"], st))

    def test_tabs_keys(self):
        st, r = loaded(), row()
        key = lambda c: D.key(st, c, r, 80, 24, CTX)
        key("\t"); self.assertEqual(st["tab"], 1)
        key("BTAB"); key("BTAB"); self.assertEqual(st["tab"], 5)
        key("]"); self.assertEqual(st["tab"], 0)
        key("["); self.assertEqual(st["tab"], 5)
        key("3"); self.assertEqual(st["tab"], 2)
        key("1"); key("m"); self.assertTrue(st["more"])
        key("2"); key("m"); self.assertTrue(st["more"])  # m only on Details
        self.assertEqual(key("q"), ("close",)); self.assertEqual(key("\x1b"), ("close",)); self.assertEqual(key("\r"), ("close",))
        self.assertEqual(key("?"), ("help", "detail"))
        self.assertIsNone(key("Z"))  # ignored, popup stays

    def test_scroll_keys(self):
        st, r = loaded(), row()
        st["tab"] = 1
        key = lambda c: D.key(st, c, r, 80, 24, CTX)
        n = len(D.content(st, r, 80, 24, CTX)); mx = n - 15
        self.assertGreater(mx, 20)
        key("j"); key("j"); self.assertEqual(st["scroll"][1], 2)
        key("k"); self.assertEqual(st["scroll"][1], 1)
        key("\x04"); self.assertEqual(st["scroll"][1], 8)   # ^d half page
        key("\x15"); self.assertEqual(st["scroll"][1], 1)   # ^u
        key(" "); self.assertEqual(st["scroll"][1], 15)     # page
        key("PGUP"); self.assertEqual(st["scroll"][1], 1)
        key("G"); self.assertEqual(st["scroll"][1], mx)
        key("j"); self.assertEqual(st["scroll"][1], mx)     # clamped
        key("g"); self.assertEqual(st["scroll"][1], 0)
        key("k"); self.assertEqual(st["scroll"][1], 0)
        st["scroll"][1] = 3
        foot = tui.strip(D.render(st, r, 80, 24, CTX)[3])
        self.assertIn(f"4-18 of {n}", foot)
        self.assertIn("? more", foot)

    def test_pick_file_and_run(self):
        st, r = loaded(), row()
        key = lambda c: D.key(st, c, r, 80, 24, CTX)
        key("5"); key("."); self.assertEqual(st["file"], 1)
        self.assertEqual(D.doc_kind(st), "attach:hub-urls.txt")
        self.assertEqual(D.needs(st), ["doc:attach:hub-urls.txt"])  # lazy: fetched when picked
        key("."); self.assertEqual(st["file"], 0); key(","); self.assertEqual(st["file"], 1)
        key("6"); key("."); self.assertEqual(st["run"], 1)
        self.assertEqual(key("a"), ("accept", TASK["runs"][1]))  # Runs tab: the selected run
        key("1"); self.assertEqual(key("a"), ("accept", TASK["runs"][0]))  # elsewhere: the latest run
        self.assertEqual(key("w")[0], "answer")
        for c, want in (("R", "runs"), ("d", "delegate")):
            self.assertEqual(key(c), (want,))

    def test_edit_kinds(self):
        st, r = loaded(), row()
        key = lambda c: D.key(st, c, r, 80, 24, CTX)
        key("2"); self.assertEqual(key("e"), ("edit", "body"))
        key("3"); self.assertEqual(key("e"), ("edit", "spec"))
        key("4"); self.assertEqual(key("e"), ("edit", "plan"))
        key("5"); self.assertEqual(key("e"), ("edit", "attach:handoff.md"))
        key("1"); self.assertEqual(key("e"), None)  # Details: not editable
        self.assertEqual(D.edit_source(st, "body"), (LONG, 7))
        self.assertEqual(D.edit_source(st, "plan"), ("", 0))  # missing doc: base_rev 0 creates it
        self.assertEqual(D.edit_source(st, "spec"), ("# Spec\n1. D opens Devices", 3))

    def test_lazy_needs_and_states(self):
        st = D.new(row())
        self.assertEqual(D.needs(st), ["task"])
        st["loading"].add("task")
        self.assertEqual(D.needs(st), [])
        st["tab"] = 1
        self.assertIn("loading from the hub", "\n".join(map(tui.strip, D.content(st, row(), 80, 24, CTX))))
        st["loading"].clear(); st["err"]["task"] = "offline: needs network"
        self.assertIn("offline: needs network", "\n".join(map(tui.strip, D.content(st, row(), 80, 24, CTX))))
        st = loaded(); st["tab"] = 3
        self.assertIn("No plan doc yet. e writes one.", tui.strip(D.content(st, row(), 80, 24, CTX)[0]))
        st["tab"] = 2
        self.assertEqual(D.needs(st), [])  # spec already loaded
        del st["data"]["doc:spec"]
        self.assertEqual(D.needs(st), ["doc:spec"])
        empty = D.new(row()); empty["data"]["task"] = {"task": {"id": "T1", "body": ""}, "docs": [], "runs": []}
        for tab, want in ((1, "Empty body"), (4, "No attachments"), (5, "No runs yet")):
            empty["tab"] = tab
            self.assertIn(want, tui.strip(D.content(empty, row(), 80, 24, CTX)[0]))

    def test_details_fields_and_more(self):
        st = loaded()
        txt = "\n".join(map(tui.strip, D.content(st, row(), 80, 24, CTX)))
        for want in ("next action", "done when", "blocked by   #002", "due          2026-11-22  in 3 days", "delegate     yes  runner-a, latest run review",
                     "project      taskhub", "m shows 6 more fields"):
            self.assertIn(want, txt)
        st["more"] = True
        txt = "\n".join(map(tui.strip, D.content(st, row(), 80, 24, CTX)))
        for want in ("created", "last worked", "section", "model        sonnet  checks unit, lint", "revisions    body 7", "ids          T1  code #001"):
            self.assertIn(want, txt)

    def test_load_detail_key_and_errors(self):
        st = D.new(row())
        be = mock.Mock()
        be.task_detail.return_value = TASK
        be.get_doc.return_value = {"missing": True}
        st["loading"].add("task")
        k.load_detail_key(be, st, "task")
        self.assertIs(st["data"]["task"], TASK); self.assertNotIn("task", st["loading"])
        k.load_detail_key(be, st, "doc:attach:handoff.md")
        be.get_doc.assert_called_with("T1", "attach:handoff.md")
        be.task_detail.side_effect = k.HubOffline("x")
        st2 = D.new(row()); k.load_detail_key(be, st2, "task")
        self.assertEqual(st2["err"]["task"], "offline: needs network")
        be.task_detail.side_effect = k.HubUnauthorized("re-pair this device")
        k.load_detail_key(be, st2, "task"); self.assertEqual(st2["err"]["task"], "re-pair this device")
        be.task_detail.side_effect = None; be.task_detail.return_value = None
        k.load_detail_key(be, st2, "task"); self.assertIn("not on the hub", st2["err"]["task"])

    def test_save_edit_ok_conflict_and_retry(self):
        st = loaded()
        be = mock.Mock()
        be.put_text.return_value = ("ok", {"body_rev": 8})
        self.assertEqual(k.save_edit(be, st, "body", 7, "new"), "body saved")
        be.put_text.assert_called_with("T1", "body", 7, "new")
        self.assertNotIn("task", st["data"])  # refetched on the next draw
        st = loaded()
        be.put_text.return_value = ("conflict", {"text": "hub text", "rev": 4})
        msg = k.save_edit(be, st, "spec", 3, "mine")
        self.assertTrue(msg.startswith("conflict"))
        self.assertEqual(D.edit_source(st, "spec"), ("mine", 4))  # next e: my text on top of the hub rev
        be.put_text.side_effect = k.HubOffline("down")
        self.assertIn("offline", k.save_edit(be, st, "spec", 4, "mine2"))
        self.assertEqual(st["pending"]["spec"], {"text": "mine2", "rev": 4})

    def test_edit_text_uses_temp_file_and_lf(self):
        seen = {}
        def ed(path):
            seen["p"] = path
            self.assertEqual(path.read_text(encoding="utf-8"), "a\nb")
            path.write_bytes(b"a\r\nb\r\nc")
        self.assertEqual(k.edit_text("a\nb", ed), "a\nb\nc")
        self.assertFalse(seen["p"].exists())  # temp dir removed

    def test_new_input_tokens(self):
        P = lambda s: [e[1] for e in k.parse_input(s)[0]]
        self.assertEqual(P("\x1b[Z"), ["BTAB"])
        self.assertEqual(P("\x1b[5~\x1b[6~\x1b[H\x1b[F"), ["PGUP", "PGDN", "HOME", "END"])
        self.assertEqual(P("\x00\x0f\xe0I\xe0Q\xe0G\xe0O"), ["BTAB", "PGUP", "PGDN", "HOME", "END"])
        self.assertEqual(P("\x04\x15\t"), ["\x04", "\x15", "\t"])
        self.assertEqual(P("\x1b[A\x1b[1;2C"), ["k", "L"])  # old tokens unchanged
        self.assertEqual(k.parse_input("\x1b[<0;10;5M")[0], [("mouse", "down", 9, 4)])


import devices_ui as DV

NOW = 1_763_540_000_000  # ms
DEVS = [
    {"id": "d_01k8a2000001", "name": "admin-cli", "scope": "owner", "created": NOW - 30 * 86_400_000, "last_seen": NOW - 1000, "revoked_at": None},
    {"id": "d_01k8a9000002", "name": "ntkanban-laptop", "scope": "device", "created": NOW - 16 * 86_400_000, "last_seen": NOW - 12_000, "revoked_at": None},
    {"id": "d_01k9g7000003", "name": "calendar-box", "scope": "service:calendar", "created": NOW - 9 * 86_400_000, "last_seen": None, "revoked_at": None},
    {"id": "d_01k7z1000004", "name": "old-tablet", "scope": "device", "created": NOW - 120 * 86_400_000, "last_seen": NOW - 80 * 86_400_000, "revoked_at": None},
    {"id": "d_01k7q3000005", "name": "phone-old", "scope": "device", "created": NOW - 150 * 86_400_000, "last_seen": NOW - 90 * 86_400_000, "revoked_at": NOW - 60 * 86_400_000},
]


class FakeAdmin:
    """Mock hub for device admin: records calls; owner or device scope."""
    def __init__(self, owner=True):
        self.owner, self.calls, self.rows = owner, [], [dict(d) for d in DEVS]
        self.url = "https://hub.example.invalid"

    def owner_scope(self):
        return self.owner

    def devices(self):
        self.calls.append(("devices",)); return [dict(d) for d in self.rows]

    def add_device(self, name, scope):
        self.calls.append(("add", name, scope))
        if not self.owner:
            raise k.HubForbidden("needs the owner token")
        self.rows.append({"id": "d_new000000006", "name": name, "scope": scope, "created": NOW, "last_seen": None, "revoked_at": None})
        return {"id": "d_new000000006", "token": FAKE_TOKEN}

    def rotate_device(self, did):
        self.calls.append(("rotate", did)); return {"id": did, "token": FAKE_TOKEN}

    def revoke_device(self, did):
        self.calls.append(("revoke", did))

    def revoke_self(self):
        self.calls.append(("revoke_self",))


def ui_for(admin, written):
    return {"admin": lambda: admin, "board": lambda: admin, "write": written.append, "spawn": lambda f: f(),
            "now_ms": lambda: NOW, "url": lambda: admin.url, "dirty": lambda: None}


def screen(dev, W, H, url="https://hub.example.invalid"):
    ov = DV.overlay(dev, W, H, url)
    return tui.emit(tui.compose(DV.render(dev, W, H, NOW), W, H, *(ov or ())))


class Devices(unittest.TestCase):
    def setUp(self):
        self.admin, self.written = FakeAdmin(), []
        self.ui = ui_for(self.admin, self.written)
        self.dev = DV.new()
        k.load_devices(self.dev, self.ui)

    def key(self, c, H=24):
        return k.devices_key(self.dev, c, H, self.ui)

    def test_list_fits_and_statuses(self):
        for W, H in SIZES:
            for owner in (True, False, None):
                self.dev["owner"] = owner
                check_fit(self, screen(self.dev, W, H), W, H, (W, H, owner))
        self.dev["owner"] = True
        txt = "\n".join(plain(screen(self.dev, 80, 24)))
        for want in ("Name", "Last seen", "admin-cli", "● active", "● waiting", "● unused", "● revoked", "12s ago", "never", "j k select", "a add", "? more"):
            self.assertIn(want, txt)
        self.assertNotIn("Created", txt)  # 4 columns at 80
        self.assertIn("Created", "\n".join(plain(screen(self.dev, 100, 32))))
        self.dev["owner"] = False
        txt = "\n".join(plain(screen(self.dev, 80, 24)))
        self.assertIn("Device token: read only. x revokes this device.", txt)
        self.assertIn("x revoke this device", txt); self.assertNotIn("a add", txt)

    def test_many_devices_scroll_window(self):
        self.dev["rows"] = [dict(DEVS[1], id=f"d_{i}", name=f"dev{i}") for i in range(40)]
        self.dev["sel"] = 39
        lines = plain(screen(self.dev, 80, 24))
        self.assertEqual(len(lines), 24)
        self.assertTrue(any("dev39" in l for l in lines))

    def test_device_scope_is_read_only(self):
        self.admin.owner = False
        k.load_devices(self.dev, self.ui)
        self.assertFalse(self.dev["owner"])
        self.key("a"); self.assertIsNone(self.dev["ov"]); self.assertIn("owner token", self.dev["msg"])
        self.key("r"); self.assertIsNone(self.dev["ov"])
        self.key("x"); self.assertEqual(self.dev["ov"], "revoke_self")
        self.assertIn("Revoke this device?", "\n".join(plain(screen(self.dev, 80, 24))))
        self.key("y")
        self.assertEqual(self.admin.calls[-1], ("revoke_self",))
        self.assertNotIn(("add",), [c[:1] for c in self.admin.calls])

    def test_offline_never_crashes(self):
        class Down(FakeAdmin):
            def owner_scope(self): return None
            def devices(self): raise k.HubOffline("x")
        dev = DV.new(); k.load_devices(dev, ui_for(Down(), []))
        self.assertEqual(dev["err"], "offline: needs network")
        check_fit(self, screen(dev, 80, 24), 80, 24)
        self.assertIn("offline: needs network", "\n".join(plain(screen(dev, 80, 24))))

    def test_pair_flow_owner_needs_second_enter_and_token_shown_once(self):
        self.key("a"); self.assertEqual(self.dev["ov"], "pair")
        self.key("\r"); self.assertEqual(self.dev["pair"]["err"], "Type a name first.")
        for c in "tab-1!":  # ! is not allowed
            self.key(c)
        self.assertEqual(self.dev["pair"]["name"], "tab-1")
        self.key("\x08"); self.key("2"); self.assertEqual(self.dev["pair"]["name"], "tab-2")
        self.key("\t"); self.key("k")  # wraps to owner
        self.assertEqual(DV.SCOPES[self.dev["pair"]["scope"]]["id"], "owner")
        for W, H in SIZES:
            check_fit(self, screen(self.dev, W, H), W, H, ("form", W, H))
        self.key("\r")
        self.assertTrue(self.dev["pair"]["armed"]); self.assertNotIn("add", [c[0] for c in self.admin.calls])
        self.assertIn("Press Enter again", "\n".join(plain(screen(self.dev, 80, 24))))
        self.key("j"); self.assertFalse(self.dev["pair"]["armed"])  # a scope change disarms
        self.key("\r")  # device scope: one Enter mints
        self.assertEqual(self.admin.calls[-2], ("add", "tab-2", "device"))
        p = self.dev["pair"]
        self.assertEqual((p["stage"], p["token"]), ("token", FAKE_TOKEN))
        txt = "\n".join(plain(screen(self.dev, 80, 24)))
        self.assertIn(FAKE_TOKEN, txt)  # shown once, in full
        self.assertIn("https://hub.example.invalid", txt)
        self.assertIn("Shown once", txt)
        self.assertNotIn(FAKE_TOKEN, self.dev["msg"])
        self.key("c")
        self.assertEqual(self.written, [DV.osc52(FAKE_TOKEN)])
        self.assertNotIn(FAKE_TOKEN, p["note"])
        self.key("u"); self.assertEqual(self.written[-1], DV.osc52("https://hub.example.invalid"))
        self.key("R"); self.assertEqual(p["note"], "GET /devices: tab-2 not seen yet.")
        self.key("\r")
        self.assertIsNone(self.dev["pair"]); self.assertIsNone(self.dev["ov"])
        self.assertIn("The token is cleared", self.dev["msg"])
        self.assertNotIn(FAKE_TOKEN, "\n".join(plain(screen(self.dev, 80, 24))))

    def test_mint_forbidden_and_rejected(self):
        self.key("a")
        for c in "x":
            self.key(c)
        self.admin.owner = False  # the token lost owner scope meanwhile
        self.key("\r")
        self.assertEqual(self.dev["pair"]["stage"], "form")
        self.assertIn("needs the owner token", self.dev["pair"]["err"])

    def test_token_view_qr_toggle_and_fit(self):
        p = DV.new_pair(); DV.minted(p, {"id": "d_x", "token": FAKE_TOKEN}, "tab", "device", 24)
        self.dev["pair"], self.dev["ov"] = p, "pair"
        self.assertFalse(DV.show_qr(p, 24)); self.assertTrue(DV.show_qr(p, 32))  # QR by default at 100x32 and up
        for W, H in SIZES:
            for qr in (False, True):
                p["qr"] = qr
                check_fit(self, screen(self.dev, W, H), W, H, ("token", W, H, qr))
        p["qr"] = None
        DV.pair_key(p, "v", 24); self.assertTrue(p["qr"])
        if DV.qr_matrix("x") is not None:
            box = DV.overlay(self.dev, 80, 24, "https://h")[0]
            self.assertEqual(len(box), 23)  # 76x23 at 80x24
            self.assertTrue(all(tui.vis(b) == 76 for b in box))
            self.assertIn("▀", "".join(map(tui.strip, box)))
        with mock.patch.object(DV, "qr_matrix", lambda t: None):
            box, *_ = DV.render_token(p, 80, 24, "https://h", matrix_fn=lambda t: None)
            self.assertIn("install the optional `segno` package", "\n".join(map(tui.strip, box)))
            self.assertIn(FAKE_TOKEN, "\n".join(map(tui.strip, box)))  # no QR never hides the token

    def test_qr_half_blocks(self):
        m = [[True, False, True], [True, True, False], [False, True, False]]
        self.assertEqual([tui.strip(x) for x in DV.qr_lines(m)], ["█▄▀", " ▀ "])

    def test_rotate_and_revoke_confirm(self):
        self.dev["sel"] = 1
        self.key("r"); self.assertEqual(self.dev["ov"], "rotate")
        self.assertIn("Rotate token for ntkanban-laptop?", "\n".join(plain(screen(self.dev, 80, 24))))
        self.key("n"); self.assertIsNone(self.dev["ov"]); self.assertNotIn("rotate", [c[0] for c in self.admin.calls])
        self.key("r"); self.key("y")
        self.assertIn(("rotate", "d_01k8a9000002"), self.admin.calls)
        self.assertEqual(self.dev["pair"]["token"], FAKE_TOKEN)
        self.assertIn("old token works for 24 hours", self.dev["pair"]["note"])
        self.key("\x1b"); self.assertIsNone(self.dev["pair"])
        self.dev["sel"] = 0
        self.key("x"); self.assertEqual(self.dev["ov"], "revoke")
        txt = "\n".join(plain(screen(self.dev, 80, 24)))
        self.assertIn("Revoke admin-cli?", txt); self.assertIn("only owner token", txt)
        for W, H in SIZES:
            check_fit(self, screen(self.dev, W, H), W, H)
        self.key("\x1b"); self.assertIsNone(self.dev["ov"])
        self.key("x"); self.key("y")
        self.assertIn(("revoke", "d_01k8a2000001"), self.admin.calls)
        self.assertIn("revoked", self.dev["msg"])
        self.dev["sel"] = 4  # already revoked: x and r do nothing
        self.key("x"); self.key("r"); self.assertIsNone(self.dev["ov"])

    def test_keys_back_help_refresh(self):
        self.assertEqual(self.key("?"), ("help", "devices"))
        self.assertEqual(self.key("\x1b"), ("back",))
        n = len(self.admin.calls)
        self.key("R"); self.assertGreater(len(self.admin.calls), n)
        self.key("j"); self.key("j"); self.assertEqual(self.dev["sel"], 2)
        self.key("k"); self.assertEqual(self.dev["sel"], 1)

    def test_token_never_on_disk(self):
        d = Path(__import__("tempfile").mkdtemp())
        with mock.patch.object(k, "STATE", d / "state.json"), mock.patch.object(k, "ERROR_LOG", d / "err.log"):
            self.key("a")
            for c in "tab":
                self.key(c)
            self.key("\r")
            k.save_board("section")
            self.key("\r")
        for f in d.iterdir():
            self.assertNotIn(FAKE_TOKEN, f.read_text(encoding="utf-8"))
        for f in Path(k.__file__).parent.glob("ntkanban-*"):
            if f.is_file():
                self.assertNotIn(FAKE_TOKEN, f.read_text(encoding="utf-8", errors="replace"))


import admin_ui as AD


class FakeRecords(FakeAdmin):
    def records(self, kind):
        self.calls.append(("records", kind))
        if kind == "sections":
            return [{"id": "todo", "label": "To-Do", "icon": "○", "color": "#6ec896"}, {"id": "idea", "label": "Idea", "icon": "◇", "color": "#9696aa", "archived": True}]
        return [{"id": "taskhub", "label": "Taskhub", "order": 1}]

    def errors(self):
        self.calls.append(("errors",))
        if not self.owner:
            raise k.HubForbidden("needs the owner token")
        return [{"seq": 1, "kind": "unauthorized", "message": "old token"}, {"seq": 2, "kind": "freeze_conflict", "message": "#003 section"}]

    def archive_record(self, kind, rid):
        self.calls.append(("archive", kind, rid))


def admin_screen(adm, W, H):
    ov = AD.overlay(adm, W, H)
    return tui.emit(tui.compose(AD.render(adm, W, H), W, H, *(ov or ())))


class Admin(unittest.TestCase):
    def setUp(self):
        self.be = FakeRecords()
        self.ui = ui_for(self.be, [])
        self.adm = AD.new()
        k.admin_fetch(self.adm, self.ui)

    def key(self, c):
        act = k.admin_key(self.adm, c, self.ui)
        k.admin_fetch(self.adm, self.ui)
        return act

    def test_menu_items_match_th_only(self):
        self.assertEqual([i["k"] for i in AD.ITEMS], ["Sections", "Projects", "Devices", "Runs", "Errors", "Conflicts", "Sync", "Agent contract"])
        txt = "\n".join(plain(admin_screen(self.adm, 80, 24)))
        self.assertIn("Not here: hub mode, runner caps, device rename", txt)
        self.assertIn("api: POST /v1/sections", txt)  # the command is a dim hint line
        self.assertNotIn("<path", txt)
        self.assertIn("todo       To-Do", txt)

    def test_every_item_fits(self):
        self.adm["sync"] = k.sync_lines(None, 12)
        for W, H in SIZES:
            for owner in (True, False):
                self.adm["owner"] = owner
                for i in range(len(AD.ITEMS)):
                    self.adm["sel"] = i
                    for focus in ("menu", "rows"):
                        self.adm["focus"] = focus
                        k.admin_fetch(self.adm, self.ui)
                        check_fit(self, admin_screen(self.adm, W, H), W, H, (W, H, owner, i, focus))
        self.adm["ov"] = {"kind": "sections", "id": "todo"}
        check_fit(self, admin_screen(self.adm, 80, 24), 80, 24)

    def test_no_raw_markup_or_json_on_any_item(self):
        svg = '<path d="M13 3 5 13h6l-1 8 8-10h-6z"/>'
        self.adm["rows"] = {
            "sections": [{"id": "todo", "label": "To-Do " + svg, "icon": svg, "color": "#6ec896"}, {"id": "x" * 40, "label": "L" * 90, "color": "nothex", "archived": True}],
            "projects": [{"id": "taskhub", "label": '{"a": 1}', "order": 2}, {"id": "p2", "label": "P" * 80, "order": 3, "archived": True}],
            "errors": [{"seq": 9, "kind": "bad_op", "message": '{"error": "conflict", "detail": ["x", "y"]}'}, {"seq": 8, "kind": "k" * 40, "message": svg + " " + "word " * 60}],
            "conflicts": [{"seq": 2, "kind": "freeze_x", "message": {"field": "section", "hub": "a", "file": "b"}}],
        }
        self.adm["sync"] = k.sync_lines(None, 12)
        self.adm["owner"] = True
        for W, H in SIZES:
            for i in range(len(AD.ITEMS)):
                self.adm["sel"], self.adm["row"] = i, 0
                for focus in ("menu", "rows"):
                    self.adm["focus"] = focus
                    out = admin_screen(self.adm, W, H)
                    check_fit(self, out, W, H, (W, H, i, focus))
                    txt = "\n".join(plain(out))
                    for bad in ("<path", "/>", '{"', "M13 3", "nothex"):
                        self.assertNotIn(bad, txt, (W, H, AD.ITEMS[i]["k"], bad))
        self.adm["sel"], self.adm["focus"] = 0, "rows"
        txt = "\n".join(plain(admin_screen(self.adm, 80, 24)))
        self.assertIn("todo", txt); self.assertIn("●", txt); self.assertIn("…", txt)  # swatch dot, truncation ellipsis
        self.assertIn(tui.fg(110, 200, 150) + "●", "\n".join(AD.render(self.adm, 80, 24)))  # dot in the section colour

    def test_admin_empty_states(self):
        self.adm["rows"] = {"sections": [], "projects": [], "errors": [], "conflicts": []}
        for i, want in ((0, "No sections yet."), (1, "No projects yet."), (4, "No errors on the hub."), (5, "No freeze conflicts.")):
            self.adm["sel"] = i
            self.assertIn(want, "\n".join(plain(admin_screen(self.adm, 80, 24))))

    def test_lazy_loads_and_owner_errors(self):
        self.assertEqual(self.be.calls, [("records", "sections")])  # only the selected item
        for _ in range(4):
            self.key("j")
        self.assertIn(("errors",), self.be.calls)
        self.assertIn("unauthorized", "\n".join(plain(admin_screen(self.adm, 80, 24))))
        dev = AD.new(); be = FakeRecords(owner=False); ui = ui_for(be, [])
        dev["sel"] = 4; k.admin_fetch(dev, ui)
        txt = "\n".join(plain(admin_screen(dev, 80, 24)))
        self.assertIn("owner only", txt); self.assertTrue(any("Errors" in ln and ln.split("Errors")[1].strip().startswith("owner") for ln in txt.split("\n")), txt)
        self.key("j")  # conflicts: freeze_* rows only
        self.assertEqual([r["seq"] for r in self.adm["rows"]["conflicts"]], [2])

    def test_archive_confirm_owner_only(self):
        self.key("\r"); self.assertEqual(self.adm["focus"], "rows")
        self.adm["owner"] = None
        self.key("x"); self.assertIsNone(self.adm["ov"])  # owner unknown (probe failed): no write
        self.adm["owner"] = True
        self.key("x"); self.assertEqual(self.adm["ov"], {"kind": "sections", "id": "todo"})
        self.assertIn("Archive section todo?", "\n".join(plain(admin_screen(self.adm, 80, 24))))
        self.key("n"); self.assertIsNone(self.adm["ov"])
        self.key("x"); self.key("y")
        self.assertIn(("archive", "sections", "todo"), self.be.calls)
        self.assertIn("archived", self.adm["msg"])
        self.key("j"); self.key("x")
        self.assertIn("already archived", self.adm["msg"])
        self.key("a"); self.assertIn("POST /v1/sections", self.adm["msg"])
        self.assertEqual(self.key("\x1b"), ("redraw",)); self.assertEqual(self.adm["focus"], "menu")
        self.assertEqual(self.key("\x1b"), ("back",))

    def test_goto_and_help(self):
        self.assertEqual(self.key("?"), ("help", "admin"))
        self.key("j"); self.key("j"); self.assertEqual(self.key("\r"), ("goto", "devices"))
        self.key("j"); self.assertEqual(self.key("\r"), ("goto", "runs"))
        for _ in range(3):
            self.key("j")
        self.assertEqual(AD.item(self.adm)["k"], "Sync")
        self.assertEqual(self.key("\r"), ("goto", "sync"))


RUNS = [{"id": "R1", "task_id": "T1", "state": "review"}, {"id": "R0", "task_id": "T1", "state": "failed"},
        {"id": "R2", "task_id": "T2", "state": "needs-input"}, {"id": "R3", "task_id": "T3", "state": "running"},
        {"id": "R4", "task_id": "T4", "state": "queued"}, {"id": "R5", "task_id": "T5", "state": "cancelled"}]


def board_rows():
    return [row(f"T{i}", code=f"#{i:03d}", title=f"task {i} " * 3, section="To-Do") for i in range(1, 8)]


class BoardKeys(unittest.TestCase):
    def test_agents_bucket_groups_by_latest_run(self):
        b = k.bucket(board_rows(), T, "all", "agents", runs=RUNS)
        self.assertEqual(list(b), k.AGENT_COLS)
        got = {c: [x["id"] for x in v] for c, v in b.items()}
        self.assertEqual(got, {"Needs input": ["T2"], "Review": ["T1"], "Running": ["T3"], "Queued": ["T4"], "Ended": ["T5"]})  # T6, T7: no run
        self.assertEqual(k.bucket(board_rows(), T, "all", "agents"), {c: [] for c in k.AGENT_COLS})

    def test_board_key_3_is_agents(self):
        self.assertEqual(k.board_key("section", "3"), "agents")
        self.assertEqual(k.board_key("prio", "b"), "prio")  # b removed
        self.assertEqual(k.board_key("agents", "1"), "section")

    def test_agents_board_frame_fits_and_pill(self):
        b = k.bucket(board_rows(), T, "all", "agents", runs=RUNS)
        for W, H in SIZES:
            out = k.frame(b, 0, 0, "all", 1, "", None, (W, H), board="agents", runs=RUNS)
            check_fit(self, out, W, H, (W, H))
        txt = "\n".join(plain(k.frame(b, 0, 0, "all", 1, "", None, (120, 24), board="agents", runs=RUNS)))
        self.assertIn("NEEDS INPUT", txt); self.assertIn("Agt", txt)
        line, spots = k.header(1, "all", "agents", 1, "", 120, runs=RUNS)
        self.assertIn(("view", "agents"), {(kd, v) for *_, kd, v in spots})

    def test_agents_board_blocks_moves(self):
        st = {"status": ""}
        b = k.bucket(board_rows(), T, "all", "agents", runs=RUNS)
        with mock.patch.object(k, "write_move", side_effect=AssertionError("moved")):
            self.assertIsNone(k.kb_move(b, list(b), 1, 0, 1, st, "agents"))
            k.request_move(board_rows()[0], "Running", st, runner=lambda f: f(), field="agents")
        self.assertIn("agents board", st["status"])
        self.assertEqual(k.overrides, {})

    def test_board_footer_at_most_5_hints(self):
        b = k.bucket(board_rows(), T)
        for runs in (None, RUNS):
            foot = plain(k.frame(b, 0, 0, "all", 1, "", None, (80, 24), runs=runs))[-1]
            self.assertIn("? more", foot)
            n = sum(foot.count(x) for x in ("move", "open", "start run", "devices", "filter", "more"))
            self.assertLessEqual(n, 5, foot)
        foot = plain(k.frame(b, 0, 0, "all", 1, "", None, (80, 24), runs=RUNS))[-1]
        for want in ("h j k l move", "⏎ open", "s start run", "Tab view"):
            self.assertIn(want, foot)

    def test_start_run_confirm_and_status(self):
        r = row()
        box, x0, y0, foot = k.start_overlay(r, (80, 24))
        self.assertIn("Start a run for #001?", "\n".join(map(tui.strip, box)))
        check_fit(self, k.frame(k.bucket([r], T), 0, 0, "all", 1, "", None, (80, 24), overlay=(box, x0, y0, foot)), 80, 24)
        be = mock.Mock()
        be.start_run.return_value = {"id": "01RUNXXXXXXXXXXXXXXXQ7K2M9", "state": "queued"}
        self.assertEqual(k.start_run_status(be, r), "run Q7K2M9 queued for #001")
        be.start_run.side_effect = k.HubError("not ready: no runner; no spec")
        self.assertEqual(k.start_run_status(be, r), "not ready: no runner; no spec")
        foot = plain(k.frame(k.bucket([r], T), 0, 0, "all", 1, "not ready: no runner; no spec", None, (80, 24), runs=[]))[-1]
        self.assertIn("not ready: no runner", foot)  # shown even when the header has no room
        be.start_run.side_effect = k.HubOffline("x")
        self.assertEqual(k.start_run_status(be, r), "start failed: offline: needs network")

    def test_detail_s_starts_run(self):
        st = loaded()
        self.assertEqual(D.key(st, "s", row(), 80, 24, CTX), ("start",))


class Help(unittest.TestCase):
    def test_help_per_screen_fits(self):
        for ctx in tui.HELP:
            for W, H in SIZES:
                ov = k.help_overlay(ctx, (W, H))
                box = ov[0]
                self.assertLessEqual(len(box), H - 1)
                self.assertTrue(all(tui.vis(x) <= min(60, W) for x in box))
                check_fit(self, k.frame(k.bucket([row()], T), 0, 0, "all", 1, "", None, (W, H), overlay=ov), W, H, (ctx, W, H))
        txt = "\n".join(map(tui.strip, k.help_overlay("detail", (80, 24))[0]))
        for want in ("Keys: task detail", "Tab S-Tab", "m", "more fields", "e", "$EDITOR"):
            self.assertIn(want, txt)
        board = "\n".join(map(tui.strip, k.help_overlay("board", (80, 24))[0]))
        for want in ("1 2 3", "start run", "D", "devices", ",", "admin", "#NNN Enter"):
            self.assertIn(want, board)

    def test_help_over_runs_screen(self):
        import runs_ui
        s = runs_ui.render_runs_screen([], {}, 0, "all", None, {}, "", (80, 24))
        lines = k.screen_lines(s)
        self.assertEqual(len(lines), 24)
        out = tui.emit(tui.compose(lines, 80, 24, *k.help_overlay("runs", (80, 24))))
        check_fit(self, out, 80, 24)
        self.assertIn("Keys: runs", "\n".join(plain(out)))


class FakeConsole:
    """msvcrt stand-in: one key per main-loop turn, then 'q'."""
    def __init__(self, keys, out=None):
        self.q, self.gave, self.out = list(keys), False, out

    def kbhit(self):
        while self.q and isinstance(self.q[0], tuple):  # ("mark", name): note the point in the output stream
            self.out.parts.append(f"<<{self.q.pop(0)[1]}>>")
        if self.gave or not self.q:
            self.gave = False
            return False
        return True

    def getwch(self):
        self.gave = True
        return self.q.pop(0)


class FakeOut:
    def __init__(self):
        self.parts = []
    def write(self, s):
        self.parts.append(s)
    def flush(self):
        pass
    def reconfigure(self, **kw):
        pass


class FakeBoard(FakeRecords):
    """Board backend for the main-loop smoke test (cache, runs, detail, devices, admin, start run)."""
    poll_seconds = 9999
    _token = "fake-board-token"

    def sync(self): pass
    def sync_runs(self): return RUNS
    def load(self):
        k.apply_sections([("To-Do", None), ("Idea", None)])
        return 1.0, [dict(r, prio="High") for r in board_rows()]
    def load_runs(self): return RUNS
    def load_run_tasks(self): return {}
    def _cache(self): return {"seq": 5}
    def run_detail(self, rid): return {}
    def task_detail(self, tid): return TASK
    def get_doc(self, tid, kind): return {"rev": 1, "text": "# doc"}
    def start_run(self, tid):
        self.calls.append(("start", tid)); return {"id": "01RUNXXXXXXXXXXXXXXXQ7K2M9", "state": "queued"}


class MainSmoke(unittest.TestCase):
    """Drives main() through every new screen. Cannot test a real terminal; this checks wiring, not looks."""
    def run_main(self, keys):
        import tempfile, time as _t
        _sleep = _t.sleep
        d = Path(tempfile.mkdtemp())
        be = FakeBoard()
        out = FakeOut()
        con = FakeConsole(keys + ["q"], out)
        env = {"NTKANBAN_MOUSE": "0", "TASKHUB_URL": "https://hub.example.invalid"}
        cols, hue = list(k.COLS), dict(k.HUE)
        try:
            with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {"msvcrt": con}), \
                    mock.patch.object(k, "_BACKEND", be), mock.patch.object(k, "_ADMIN", be), \
                    mock.patch.object(k, "STATE", d / "state.json"), mock.patch.object(k, "ERROR_LOG", d / "err.log"), \
                    mock.patch.object(k.os, "get_terminal_size", lambda: os.terminal_size((81, 24))), \
                    mock.patch.object(k, "enable_vt", lambda: None), mock.patch.object(sys, "stdout", out), \
                    mock.patch.object(k, "load", lambda cache=None: be.load()), mock.patch.object(k, "sync", lambda: None), \
                    mock.patch.object(k.time, "sleep", lambda s: _sleep(0.002)):
                k.main([])
        finally:
            k.COLS[:] = cols; k.HUE.clear(); k.HUE.update(hue)
        return be, "".join(out.parts), d

    def test_every_new_screen_through_main(self):
        keys = ["\r", "\t", "\t", "j", "\x00", "\x0f", "]", "5", ".", "6", ",", "?", "\x1b", "1", "m", "\x1b",  # detail
                "3", "2", "1", "b",                                                                            # boards
                "D", "j", "a", "t", "a", "b", "\r", "c", "v", "R", "\r",                                       # devices + pair
                "r", "n", "x", "n", "?", "\x1b", "\x1b",                                                       # rotate/revoke/help
                ",", "j", "\r", "\x1b", "j", "j", "j", "j", "\r", "\x1b", "?", "\x1b", "\x1b",                  # admin
                "s", "y", "?", "\x1b"]                                                                         # start run, help
        be, out, d = self.run_main(keys)
        self.assertIn(("add", "tab", "device"), be.calls)
        self.assertIn(("start", "T1"), be.calls)
        self.assertIn(("records", "sections"), be.calls)
        self.assertIn(DV.osc52(FAKE_TOKEN), out)  # c copied the token to the terminal clipboard
        for f in d.iterdir():  # state and cache files never hold a token
            self.assertNotIn(FAKE_TOKEN, f.read_text(encoding="utf-8"))
        self.assertTrue(out.endswith("\x1b[?25h\x1b[?1049l"))  # terminal restored

    def test_popup_mouse_through_main(self):
        g = D.geom(80, 24)
        sgr = lambda x, y, kind="M", btn=0: f"\x1b[<{btn};{x + 1};{y + 1}{kind}"
        click = lambda x, y: [sgr(x, y), sgr(x, y, "m")]
        tab_x = lambda i: g["x"] + 2 + sum(len(n) + 4 for n in D.TABS[:i]) + 2
        tabs_y = g["y"] + 3
        on = lambda i: tui.ACC + tui.BOLD + f" {i + 1} {D.TABS[i]} "
        title = "╭─ #001"
        steps = [  # (name, console input, check on the frames drawn after that input)
            ("open", ["\r"], lambda t: self.assertIn(title, tui.strip(t))),
            ("inside", click(g["x"] + 10, g["y"] + 10), lambda t: self.assertIn(title, tui.strip(t))),
            ("key6", ["6"], lambda t: self.assertIn(on(5), t)),                      # popup still open: 6 switched the tab
            ("corner", click(g["x"], g["y"]), lambda t: self.assertIn(title, tui.strip(t))),    # border cell counts as inside
            ("key4", ["4"], lambda t: self.assertIn(on(3), t)),
            ("tab3", click(tab_x(2), tabs_y), lambda t: self.assertIn(on(2), t)),    # tab label click picks "3 Spec"
            ("tab2", click(tab_x(1), tabs_y + 1), lambda t: self.assertIn(on(1), t)),  # underline row picks a tab too
            ("wheel", [sgr(40, 10, "M", 65)], lambda t: self.assertIn(title, tui.strip(t))),
            ("outside", click(0, 22), lambda t: self.assertNotIn(title, tui.strip(t))),         # click outside closes it
            ("key6b", ["6"], lambda t: self.assertNotIn(on(5), t)),                  # 6 no longer reaches a popup
        ]
        keys = []
        for name, ev, _ in steps:
            keys += [c for s_ in ev for c in s_] + [("mark", name)]
        be, out, d = self.run_main(keys)
        for i, (name, _, check) in enumerate(steps):  # a marker sits right after its input; its frames follow it
            end = out.index(f"<<{steps[i + 1][0]}>>") if i + 1 < len(steps) else len(out)
            check(out[out.index(f"<<{name}>>"):end])

    def test_tab_cycles_every_view_through_main(self):
        views = ["Priority", "Agt", "Runs", "Dev", "Adm", "Sec", "Adm", "Dev"]  # forward x5 wraps to Section, then Shift+Tab back
        steps = [("t%d" % i, ["\t"]) for i in range(1, 7)] + [("b%d" % i, ["\x00", "\x0f"]) for i in range(1, 3)]
        keys = []
        for name, ev in steps:
            keys += ev + [("mark", name)]
        keys += ["z", ("mark", "end"), "\x1b"]  # Esc leaves Devices, then the final q quits
        be, out, d = self.run_main(keys)
        names = [n for n, _ in steps] + ["end"]
        cur = ["Pri", "Agt", "Runs", "Dev", "Adm", "Sec", "Adm", "Dev"]
        # the current view is the filled tab: VIEW_BLUE + label
        for i, (name, want) in enumerate(zip(names, ["Pri", "Agt", "Runs", "Dev", "Adm", "Sec", "Adm", "Dev"])):
            t = out[out.index(f"<<{name}>>"):out.index(f"<<{names[i + 1]}>>")]
            self.assertIn(tui.VIEW_BLUE + f" {want} ", t, name)
        self.assertIn(("records", "sections"), be.calls)
        self.assertEqual([x for x in be.calls if x[0] == "start"], [])

    def test_header_click_switches_view(self):
        sgr = lambda x, y: [f"\x1b[<0;{x + 1};{y + 1}M", f"\x1b[<0;{x + 1};{y + 1}m"]
        spots = tui.header_spots("section", 80)
        x_runs = next(a for a, b_, kd, v in spots if v == "runs") + 1
        keys = [c for s_ in sgr(x_runs, 0) for c in s_] + [("mark", "runs")]
        be, out, d = self.run_main(keys)
        self.assertIn(tui.VIEW_BLUE + " Runs ", out)  # the board header never fills Runs, so the click switched the view
        self.assertEqual([v for *_, v in tui.header_spots("section", 80)], ["section", "prio", "agents", "runs", "devices", "admin"])

    def test_admin_items_through_main_show_no_raw_markup(self):
        svg = '<path d="M13 3 5 13h6l-1 8 8-10h-6z"/>'
        recs = lambda self, kind: [{"id": "todo", "label": "To-Do", "icon": svg, "color": "#6ec896", "order": 1}]
        keys = [",", "\r", "\x1b", "j", "\r", "\x1b"] + ["j"] * 3 + ["\r", "\x1b", "j", "\r", "\x1b", "j", "j", "z", "\x1b"]
        with mock.patch.object(FakeBoard, "records", recs):
            be, out, d = self.run_main(keys)
        txt = "\n".join(plain(out))
        self.assertIn("Admin", txt)
        self.assertIn(("errors",), be.calls)
        self.assertIn("todo", txt)
        for bad in ("<path", "M13 3", "/>"):
            self.assertNotIn(bad, txt)



if __name__ == "__main__":
    unittest.main()
