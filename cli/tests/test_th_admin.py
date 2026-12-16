"""Tests for cli/th.py admin commands: section, project, device, doc, errors. Fake hub, fixed clock, rising ids."""
import importlib.util
import io
import sys
import types
from pathlib import Path

import pytest

from fakehub import FakeHub, IdSource, seq_id

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_th_admin_under_test", ROOT / "cli" / "th.py")
th = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(th)
hc = th.hc

TOKEN = "test-token-not-real"
FIXED_NOW = 1_800_000_000.0  # seconds; the same instant in ms is NOW_MS
NOW_MS = int(FIXED_NOW * 1000)
DAY_MS = 86_400_000
T1 = seq_id(1)


@pytest.fixture
def hub():
    h = FakeHub(TOKEN)
    h.add_task(T1, "Renew passport", status="active", section="todo", priority="high", due=None, body="")
    yield h
    h.close()


def make_client(tmp_path, url, now=FIXED_NOW):
    return hc.HubClient(url, TOKEN, state_dir=tmp_path / "state", now=lambda: now, id_factory=IdSource(9000), timeout=5)


def run(client, *argv, ask=None, editor=None):
    out, err = io.StringIO(), io.StringIO()
    kw = {}
    if ask:
        kw["ask"] = ask
    if editor:
        kw["editor"] = editor
    code = th.main(list(argv), client=client, out=out, err=err, **kw)
    errs = "".join(l + "\n" for l in err.getvalue().splitlines() if not l.startswith("th: warning: clock is off"))
    return code, out.getvalue(), errs


def writer(text):
    """Editor stand-in: replace the file content."""
    return lambda path: Path(path).write_text(text, encoding="utf-8", newline="\n")


def no_segno(monkeypatch):
    monkeypatch.setitem(sys.modules, "segno", None)  # `import segno` raises ImportError


# ---------------- section and project ----------------

@pytest.mark.parametrize("kind", ["section", "project"])
def test_record_ls_add_edit_archive(tmp_path, hub, kind):
    c = make_client(tmp_path, hub.url)
    extra = ["--icon", "folder", "--color", "#6750A4"] if kind == "section" else []
    assert run(c, kind, "ls") == (0, "(none)\n", "")
    code, out, err = run(c, kind, "add", "alpha", "Alpha one", *extra)
    assert (code, out, err) == (0, f"{kind} alpha added\n", "")
    store = hub.sections if kind == "section" else hub.projects
    assert store["alpha"]["label"] == "Alpha one"
    code, out, _ = run(c, kind, "ls")
    assert code == 0 and "alpha" in out and "Alpha one" in out and "archived" not in out
    assert run(c, kind, "edit", "alpha", "--set", 'label="Alpha two"', "--set", "order=7")[1] == f"{kind} alpha updated\n"
    assert store["alpha"]["label"] == "Alpha two" and store["alpha"]["order"] == 7
    assert run(c, kind, "archive", "alpha")[1] == f"{kind} alpha archived\n"
    assert store["alpha"]["archived"] is True
    assert "archived" in run(c, kind, "ls")[1]
    patches = [r for r in hub.requests if r[0] == "PATCH"]
    assert [r[2] for r in patches][-1] == {"archived": True}


def test_project_set_json_fields(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "project", "add", "taskhub", "Taskhub", "--set", 'checks={"unit":"pytest -q"}',
                       "--set", "auto_accept=true", "--set", 'repo="C:/r/taskhub"')
    assert (code, err) == (0, "")
    p = hub.projects["taskhub"]
    assert p["checks"] == {"unit": "pytest -q"} and p["auto_accept"] is True and p["repo"] == "C:/r/taskhub"
    code, out, err = run(c, "project", "edit", "taskhub", "--set", 'limits={"timeout_min":30}')
    assert code == 0 and hub.projects["taskhub"]["limits"] == {"timeout_min": 30}


def test_record_bad_input_and_hub_rejects(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "project", "edit", "x", "--set", "limits={not json")
    assert code == 1 and "not valid JSON" in err and not hub.requests
    code, _, err = run(c, "project", "edit", "x", "--set", "novalue")
    assert code == 1 and "expected k=json" in err
    code, _, err = run(c, "project", "edit", "x")
    assert code == 1 and "nothing to change" in err
    code, _, err = run(c, "project", "edit", "nope", "--set", "order=1")  # hub 404
    assert code == 1 and "not_found" in err
    run(c, "project", "add", "dup", "Dup")
    code, _, err = run(c, "project", "add", "dup", "Dup")  # hub 409
    assert code == 1 and "conflict" in err
    code, _, err = run(c, "project", "add", "bad", "Bad", "--set", "nope=1")  # hub 400
    assert code == 1 and "rejected" in err


# ---------------- device ----------------

def test_device_add_prints_token_once_and_stores_nothing(tmp_path, hub, monkeypatch):
    no_segno(monkeypatch)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "device", "add", "phone", "--scope", "device")
    assert code == 0 and err == ""
    assert "d_000000000001" in hub.devices
    token = "fake-new-token-2"
    assert out.count(token) == 1
    assert hub.requests[-1][2] == {"name": "phone", "scope": "device"}
    for f in tmp_path.rglob("*"):  # the state dir must not hold the token
        if f.is_file():
            assert token not in f.read_text(encoding="utf-8", errors="replace")


def test_device_add_without_segno_prints_token_no_traceback(tmp_path, hub, monkeypatch):
    no_segno(monkeypatch)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "device", "add", "phone", "--scope", "device")
    assert code == 0
    assert "fake-new-token-2" in out and "Traceback" not in out + err and err == ""
    assert "no QR code" in out


def test_device_add_with_segno_prints_qr(tmp_path, hub, monkeypatch):
    calls = []

    class Qr:
        def terminal(self, out=None, compact=False):
            calls.append(compact)
            print("##QR##", file=out)

    fake = types.ModuleType("segno")
    fake.make = lambda data, error=None: (calls.append(data), Qr())[1]
    monkeypatch.setitem(sys.modules, "segno", fake)
    code, out, err = run(make_client(tmp_path, hub.url), "device", "add", "phone", "--scope", "device")
    assert code == 0 and "##QR##" in out and "fake-new-token-2" in out and calls == ["fake-new-token-2", True]


def test_device_add_qr_failure_still_prints_token(tmp_path, hub, monkeypatch):
    fake = types.ModuleType("segno")

    def boom(data, error=None):
        raise RuntimeError("qr broke")

    fake.make = boom
    monkeypatch.setitem(sys.modules, "segno", fake)
    code, out, err = run(make_client(tmp_path, hub.url), "device", "add", "phone", "--scope", "device")
    assert code == 0 and "fake-new-token-2" in out and "QR code failed" in out and err == ""


def test_device_add_hub_rejects_scope(tmp_path, hub):
    code, out, err = run(make_client(tmp_path, hub.url), "device", "add", "x", "--scope", "")
    assert code == 1 and "rejected" in err and out == ""


def test_device_ls_marks_unused_after_60_days(tmp_path, hub):
    hub.add_device("d_old", "oldphone", "device", last_seen=NOW_MS - 61 * DAY_MS)
    hub.add_device("d_edge", "edge", "device", last_seen=NOW_MS - 60 * DAY_MS)
    hub.add_device("d_new", "laptop", "owner", last_seen=NOW_MS - 1 * DAY_MS)
    hub.add_device("d_never", "fresh", "worker", last_seen=None)
    hub.add_device("d_rev", "lost", "device", last_seen=NOW_MS - 90 * DAY_MS, revoked_at=NOW_MS - DAY_MS)
    code, out, err = run(make_client(tmp_path, hub.url), "device", "ls")
    assert (code, err) == (0, "")
    rows = {l.split()[0]: l.split()[1:] for l in out.splitlines()}
    assert rows["oldphone"][-1] == "unused"
    assert rows["edge"][-1] != "unused" and rows["laptop"][-1] != "unused"
    assert rows["fresh"][-1] == "never"
    assert rows["lost"][-1] == "revoked"


def test_device_ls_empty(tmp_path, hub):
    assert run(make_client(tmp_path, hub.url), "device", "ls") == (0, "(none)\n", "")


def test_device_rotate_now_sends_immediate(tmp_path, hub, monkeypatch):
    no_segno(monkeypatch)
    hub.add_device("d_one", "phone", "device", last_seen=NOW_MS)
    code, out, err = run(make_client(tmp_path, hub.url), "device", "rotate", "phone", "--now")
    assert code == 0 and err == "" and "stopped working" in out and "24 hours" not in out
    bodies = [b for m, p, b, _h in hub.requests if (m, p) == ("POST", "/v1/devices/d_one/rotate")]
    assert len(bodies) == 1 and "immediate" in str(bodies[0]) and "True" in str(bodies[0]).replace("true", "True")


def test_device_rotate_and_revoke_by_name(tmp_path, hub, monkeypatch):
    no_segno(monkeypatch)
    hub.add_device("d_one", "phone", "device", last_seen=NOW_MS)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "device", "rotate", "phone")
    assert code == 0 and err == "" and "fake-rotated-token-2" in out and "24 hours" in out
    assert ("POST", "/v1/devices/d_one/rotate") in [(m, p) for m, p, _b, _h in hub.requests]
    code, out, err = run(c, "device", "revoke", "phone")
    assert code == 0 and "revoked" in out and hub.devices["d_one"]["revoked_at"]
    code, _, err = run(c, "device", "rotate", "phone")  # revoked: the hub says not found
    assert code == 1 and "not_found" in err
    code, _, err = run(c, "device", "revoke", "ghost")
    assert code == 1 and "no device 'ghost'" in err


def test_device_revoke_ambiguous_name(tmp_path, hub):
    hub.add_device("d_a", "twin", "device")
    hub.add_device("d_b", "twin", "device")
    code, _, err = run(make_client(tmp_path, hub.url), "device", "revoke", "twin")
    assert code == 1 and "no unique device" in err and not hub.devices["d_a"]["revoked_at"]
    assert run(make_client(tmp_path, hub.url), "device", "revoke", "d_b")[0] == 0  # by id


# ---------------- doc ----------------

def test_doc_edit_creates_then_updates_and_prints(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "doc", "1", "spec")
    assert code == 1 and "no spec doc yet" in err
    code, out, err = run(c, "doc", "1", "spec", "--edit", editor=writer("# Spec\n\nv1\n"))
    assert (code, err) == (0, "") and "spec saved (rev 1)" in out
    assert hub.docs[(T1, "spec")] == {"rev": 1, "text": "# Spec\n\nv1\n"}
    assert run(c, "doc", "1", "spec")[1] == "# Spec\n\nv1\n\n"[:-1]
    code, out, _ = run(c, "doc", "#001", "spec", "--edit", editor=writer("# Spec\n\nv2\n"))
    assert "spec saved (rev 2)" in out
    assert run(c, "doc", "1", "spec", "--edit", editor=lambda p: None)[1] == "no change\n"
    run(c, "doc", "1", "attach:notes.txt", "--edit", editor=writer("n\n"))
    assert hub.docs[(T1, "attach:notes.txt")]["rev"] == 1


def test_doc_edit_stale_rev_prompts_hub_wins(tmp_path, hub):
    hub.docs[(T1, "plan")] = {"rev": 1, "text": "- S1 - one\n"}
    c = make_client(tmp_path, hub.url)

    def racing_editor(path):  # someone else saves while the editor is open
        hub.docs[(T1, "plan")] = {"rev": 2, "text": "- S1 - theirs\n"}
        Path(path).write_text("- S1 - mine\n", encoding="utf-8", newline="\n")

    prompts = []
    code, out, err = run(c, "doc", "1", "plan", "--edit", editor=racing_editor, ask=lambda q: (prompts.append(q), "h")[1])
    assert code == 0 and err == ""
    assert "changed on the hub" in out and "- S1 - theirs" in out and "- S1 - mine" in out
    assert "kept the hub version" in out and len(prompts) == 1
    assert hub.docs[(T1, "plan")] == {"rev": 2, "text": "- S1 - theirs\n"}


def test_doc_edit_stale_rev_prompt_mine_retries_on_current_rev(tmp_path, hub):
    hub.docs[(T1, "plan")] = {"rev": 1, "text": "a\n"}

    def racing_editor(path):
        hub.docs[(T1, "plan")] = {"rev": 5, "text": "theirs\n"}
        Path(path).write_text("mine\n", encoding="utf-8", newline="\n")

    code, out, _ = run(make_client(tmp_path, hub.url), "doc", "1", "plan", "--edit", editor=racing_editor, ask=lambda q: "m")
    assert code == 0 and "plan saved (rev 6)" in out
    assert hub.docs[(T1, "plan")] == {"rev": 6, "text": "mine\n"}
    puts = [r[2] for r in hub.requests if r[0] == "PUT"]
    assert [p["base_rev"] for p in puts] == [1, 5]


def test_doc_edit_stale_rev_bad_answer_saves_nothing(tmp_path, hub):
    hub.docs[(T1, "spec")] = {"rev": 1, "text": "a\n"}

    def racing_editor(path):
        hub.docs[(T1, "spec")] = {"rev": 2, "text": "theirs\n"}
        Path(path).write_text("mine\n", encoding="utf-8", newline="\n")

    code, _, err = run(make_client(tmp_path, hub.url), "doc", "1", "spec", "--edit", editor=racing_editor, ask=lambda q: "")
    assert code == 1 and "nothing saved" in err
    assert hub.docs[(T1, "spec")]["text"] == "theirs\n"


def test_doc_bad_kind_and_unknown_task(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "doc", "1", "notes")
    assert code == 1 and "kind must be" in err
    code, _, err = run(c, "doc", "1", "attach:bad name")
    assert code == 1 and "kind must be" in err
    code, _, err = run(c, "doc", "999", "spec")
    assert code == 1 and "no unique task" in err


# ---------------- errors ----------------

def test_errors_lists_feed_and_since(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    assert run(c, "errors") == (0, "(none)\n", "")
    hub.add_error("hub", "ntfy_failed", "ntfy send failed", at=NOW_MS)
    hub.add_error("freeze", "conflict", "body differs", at=NOW_MS + 60_000)
    code, out, err = run(c, "errors")
    lines = out.splitlines()
    assert (code, err) == (0, "") and len(lines) == 2
    assert lines[0].startswith("1") and "ntfy_failed" in lines[0] and "2027-01-15 08:00:00" in lines[0]
    assert "conflict" in lines[1] and "body differs" in lines[1]
    code, out, _ = run(c, "errors", "--since", "1")
    assert out.splitlines() == [lines[1]]
    assert hub.requests[-1][1] == "/v1/errors?since=1&limit=500"


def test_errors_pages_past_500(tmp_path, hub):
    for i in range(501):
        hub.add_error("hub", "k", f"m{i}", at=NOW_MS)
    code, out, _ = run(make_client(tmp_path, hub.url), "errors")
    assert code == 0 and len(out.splitlines()) == 501 and out.splitlines()[-1].endswith("m500")


def test_errors_ack_hides_rows_and_all_shows_them(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    for i in range(3):
        hub.add_error("hub", "k", f"m{i}", at=NOW_MS)
    code, out, _ = run(c, "errors", "ack", "--upto", "2")
    assert code == 0 and out == "acked 2 up to seq 2\n"
    assert hub.requests[-1][1] == "/v1/errors/ack"
    code, out, _ = run(c, "errors")
    assert len(out.splitlines()) == 1 and out.splitlines()[0].endswith("m2")
    code, out, _ = run(c, "errors", "--all")
    assert len(out.splitlines()) == 3


def test_errors_ack_default_is_highest_seq(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    assert run(c, "errors", "ack") == (0, "(none)\n", "")
    for i in range(3):
        hub.add_error("hub", "k", f"m{i}", at=NOW_MS)
    assert run(c, "errors", "ack") == (0, "acked 3 up to seq 3\n", "")
    assert run(c, "errors") == (0, "(none)\n", "")


# ---------------- failures common to all ----------------

def test_admin_offline_says_needs_network(tmp_path):
    c = make_client(tmp_path, "http://127.0.0.1:1")
    for argv in (["section", "ls"], ["device", "ls"], ["errors"], ["project", "archive", "x"]):
        code, out, err = run(c, *argv)
        assert (code, out, err) == (1, "", "th: needs network\n")


def test_admin_bad_token_says_repair(tmp_path, hub):
    c = hc.HubClient(hub.url, "wrong-token-not-real", state_dir=tmp_path / "state", now=lambda: FIXED_NOW, timeout=5)
    code, out, err = run(c, "device", "ls")
    assert code == 1 and "re-pair this device" in err


# ---------------- project onboard: owner default ----------------

@pytest.fixture
def _no_owner(monkeypatch, tmp_path):
    monkeypatch.delenv("TH_GH_OWNER", raising=False)
    monkeypatch.setenv("TH_CONFIG", str(tmp_path / "no-such-config.json"))


def test_project_onboard_needs_gh_repo_or_owner(tmp_path, hub, _no_owner, monkeypatch):
    calls = []
    monkeypatch.setattr(th.subprocess, "run", lambda *a, **k: calls.append(a) or None)
    code, out, err = run(make_client(tmp_path, hub.url), "project", "onboard", "demo", "--host", "box")
    assert code == 1 and "--gh-repo" in err and "TH_GH_OWNER" in err and "default_owner" in err
    assert calls == []  # nothing ran on the host


@pytest.mark.parametrize("source", ["env", "config"])
def test_project_onboard_owner_default(tmp_path, hub, _no_owner, monkeypatch, source):
    if source == "env":
        monkeypatch.setenv("TH_GH_OWNER", "acme")
    else:
        cfg = tmp_path / "config.json"
        cfg.write_text('{"default_owner": "acme"}', encoding="utf-8")
        monkeypatch.setenv("TH_CONFIG", str(cfg))
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        raise th.ThError("th: stop here")  # the first host call: the repo name is already resolved

    monkeypatch.setattr(th.subprocess, "run", fake_run)
    code, out, err = run(make_client(tmp_path, hub.url), "project", "onboard", "demo", "--host", "box")
    assert code == 1 and "stop here" in err and "--gh-repo" not in err


# ---------------- project onboard: hardening ----------------

def _onboard_calls(monkeypatch):
    calls = []

    class R:
        returncode = 0
        stdout = "UPDATED\n{}"
        stderr = ""

    def fake_run(argv, **kw):
        calls.append((argv, kw.get("input")))
        return R()

    monkeypatch.setattr(th.subprocess, "run", fake_run)
    return calls


def test_project_onboard_uses_no_fixed_tmp_file(tmp_path, hub, _no_owner, monkeypatch):
    calls = _onboard_calls(monkeypatch)
    code, out, err = run(make_client(tmp_path, hub.url), "project", "onboard", "demo", "--host", "box", "--gh-repo", "acme/demo")
    assert code == 0, err
    text = "\n".join(str(a) + str(i) for a, i in calls)
    assert "/tmp/allow.json" not in text
    assert any("sudo tee /etc/taskworker/allow.json" in str(a) and i for a, i in calls)  # JSON goes through stdin


@pytest.mark.parametrize("flag,value", [
    ("--host", "-oProxyCommand=x"), ("--host", "box;id"), ("--host", "a b"),
    ("--repo", "-oProxyCommand=x"), ("--repo", "git@h:o/r.git; id"), ("--repo", "ext::sh -c id"),
    ("--gh-repo", "-x/y"), ("--gh-repo", "acme/demo; id"),
])
def test_project_onboard_refuses_hostile_args(tmp_path, hub, _no_owner, monkeypatch, flag, value):
    calls = _onboard_calls(monkeypatch)
    given = {"--host": "box", "--gh-repo": "acme/demo"}
    given[flag] = value
    argv = ["project", "onboard", "demo", *(f"{k}={v}" for k, v in given.items())]
    code, out, err = run(make_client(tmp_path, hub.url), *argv)
    assert code == 1 and "invalid" in err and flag in err
    assert calls == []


def test_project_onboard_ssh_argv_has_double_dash(tmp_path, hub, _no_owner, monkeypatch):
    calls = _onboard_calls(monkeypatch)
    run(make_client(tmp_path, hub.url), "project", "onboard", "demo", "--host", "me@box.example", "--gh-repo", "acme/demo")
    ssh_calls = [a for a, _ in calls if a[0] == "ssh"]
    assert ssh_calls and all(a[1:3] == ["--", "me@box.example"] for a in ssh_calls)
