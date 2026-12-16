"""Tests for cli/th.py `ls` and `show`: golden output, offline cache, unknown ref."""
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fakehub import FakeHub, IdSource, seq_id

ROOT = Path(__file__).resolve().parent.parent.parent
GOLDEN = json.loads((ROOT / "schema" / "vectors" / "cli_read.json").read_text(encoding="utf-8"))["cases"]
_spec = importlib.util.spec_from_file_location("taskhub_th_under_test", ROOT / "cli" / "th.py")
th = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(th)
hc = th.hc

TOKEN = "test-token-not-real"
FIXED_NOW = 1_800_000_000.0  # fixed clock

# (n, name, code, fields): mixed due, code, status, section, null values, unicode, no code, 4-digit code.
TASKS = [
    (1, "Renew passport", 3, {"status": "active", "section": "todo", "priority": "high", "size": "1hr", "due": "2026-12-01", "profile": "home", "body": "Bring photos.\nForm 4.\n"}),
    (2, "Look into cheaper VPS", 1, {"status": "active", "section": "idea", "priority": "low", "size": "30min", "due": None, "body": "x" * 700}),
    (3, "Fix bus timetable parser", 2, {"status": "active", "section": "todo", "priority": "med", "size": None, "due": "2026-12-01T09:00:00.000Z", "next_action": "read feed", "done_when": "tests green"}),
    (4, "Old finished thing", 4, {"status": "done", "section": "todo", "priority": "med", "size": "1hr", "due": "2026-01-05", "completed_on": "2026-01-06", "body": "done.\n"}),
    (5, "Dropped idea VPS", 5, {"status": "dropped", "section": "idea", "priority": None, "due": None, "remind": "2026-10-20T09:00:00.000Z"}),
    (6, "Café résumé ✓", 12, {"status": "active", "section": None, "priority": "med", "size": "2hr", "due": "2026-11-20", "last_worked": "2026-11-01T10:00:00.000Z", "updated": "2026-11-02T10:00:00.000Z"}),
    (7, "No code yet", None, {"status": "active", "section": "working", "priority": "high", "due": "2026-11-25", "body": ""}),
    (8, "Big code", 1000, {"status": "closed", "section": "backlog", "priority": "low", "size": "1day", "due": None, "body": "multi\n\nline\n"}),
    (9, "No status", 7, {"status": None, "section": "todo", "priority": "med", "due": None}),
]
KEYS = ("status", "section", "priority", "size", "due", "profile", "remind", "done_when", "next_action",
        "last_worked", "completed_on", "updated", "body")


def tid(n):
    return seq_id(n)


@pytest.fixture
def hub():
    h = FakeHub(TOKEN)
    for n, name, code, f in TASKS:
        h.add_task(tid(n), name, code=code, **{k: f.get(k) for k in KEYS})
    yield h
    h.close()


def client_for(tmp_path, url, now=FIXED_NOW):
    return hc.HubClient(url, TOKEN, state_dir=tmp_path / "state", now=lambda: now, id_factory=IdSource(9000), timeout=5)


def run_th(client, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = th.main(list(argv), client=client, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


LS_CASES = [
    (), ("-s", "all"), ("-s", "done"), ("-s", "dropped"), ("-s", "closed"), ("--section", "todo"), ("--section", "idea"),
    ("-q", "vps"), ("-q", "VPS", "-s", "all"), ("-s", "all", "--section", "todo", "-q", "fix"), ("-q", "nomatch"),
    ("-q", "café"),
]


# ---------------- case 1 golden output (frozen from the reference CLI, fake data only) ----------------

@pytest.mark.parametrize("case", GOLDEN, ids=[" ".join(c["argv"]) for c in GOLDEN])
def test_read_output_matches_golden(tmp_path, hub, case):
    code, out, _ = run_th(client_for(tmp_path, hub.url), *case["argv"])
    assert code == 0
    assert out == case["out"]


def test_golden_covers_every_ls_case_and_every_task():
    argvs = [c["argv"] for c in GOLDEN]
    assert all(["ls", *a] in argvs for a in LS_CASES)
    shown = {a[1] for a in argvs if a[0] == "show"}
    assert all(("#%03d" % t[2] if t[2] is not None else tid(t[0])) in shown for t in TASKS)


def test_show_ref_forms_match_golden(tmp_path, hub):
    c = client_for(tmp_path, hub.url)
    by_ref = {g["argv"][1]: g["out"] for g in GOLDEN if g["argv"][0] == "show" and len(g["argv"]) == 2}
    for ref, want in (("3", "#003"), ("#003", "#003"), ("003", "#003"), (tid(3), "#002")):
        _, out, _ = run_th(c, "show", ref)
        assert out == by_ref[want], ref


def test_ls_default_hides_non_active_and_empty_prints_none(tmp_path, hub):
    c = client_for(tmp_path, hub.url)
    _, out, _ = run_th(c, "ls", "-s", "nope")
    assert out == "(none)\n"
    _, out, _ = run_th(c, "ls")
    assert "Old finished thing" not in out and "Renew passport" in out


def test_ls_sort_is_due_then_code(tmp_path, hub):
    _, out, _ = run_th(client_for(tmp_path, hub.url), "ls", "-s", "all")
    names = [l[42:] for l in out.splitlines()]
    assert names == ["Old finished thing", "Café résumé ✓", "No code yet", "Renew passport",
                     "Fix bus timetable parser", "Look into cheaper VPS", "Dropped idea VPS", "No status", "Big code"]


# ---------------- case 2 offline ----------------

def test_offline_ls_cache_plus_one_stale_line(tmp_path, hub):
    c = client_for(tmp_path, hub.url)
    _, online, _ = run_th(c, "ls", "-s", "all")
    url = hub.url
    hub.close()  # the hub is gone
    c2 = client_for(tmp_path, url, now=FIXED_NOW + 3600)
    code, out, _ = run_th(c2, "ls", "-s", "all")
    assert code == 0
    first, rest = out.split("\n", 1)
    assert first.startswith("stale since ") and len(first.split()[-1]) == 5  # HH:MM
    assert rest == online
    assert out.count("stale since") == 1
    # the time is the last sync (FIXED_NOW), not the time of this run
    assert first == th.stale_line(hc._iso(FIXED_NOW))


def test_offline_show_prints_fields_without_body_and_one_stale_line(tmp_path, hub):
    run_th(client_for(tmp_path, hub.url), "ls")
    url = hub.url
    hub.close()
    code, out, _ = run_th(client_for(tmp_path, url), "show", "#002")
    lines = out.splitlines()
    assert code == 0 and lines[0].startswith("stale since ")
    assert lines[1].startswith("#002") and "Fix bus timetable parser" in lines[1]
    assert "xxxx" not in out
    assert out.count("stale since") == 1


def test_offline_without_cache_exits_1(tmp_path):
    code, out, err = run_th(client_for(tmp_path, "http://127.0.0.1:1"), "ls")
    assert code == 1 and out == "" and "no cache" in err


def test_offline_queued_create_shows_in_ls(tmp_path, hub):
    run_th(client_for(tmp_path, hub.url), "ls")
    url = hub.url
    hub.close()
    c2 = client_for(tmp_path, url)
    new_id = c2.create_task("Queued while offline")
    _, out, _ = run_th(c2, "ls")
    assert f"#{new_id[-4:]}" in out and "Queued while offline" in out


def test_401_says_repair(tmp_path, hub):
    c = hc.HubClient(hub.url, "wrong-token", state_dir=tmp_path / "state", now=lambda: FIXED_NOW, timeout=5)
    code, out, err = run_th(c, "ls")
    assert code == 1 and out == "" and "re-pair this device" in err


# ---------------- case 3 unknown ref ----------------

@pytest.mark.parametrize("ref", ["999", "#999", "ZZZZ", "nothing"])
def test_show_unknown_ref_exit_1_with_message(tmp_path, hub, ref):
    code, out, err = run_th(client_for(tmp_path, hub.url), "show", ref)
    assert code == 1 and out == ""
    assert "no unique task" in err and repr(ref) in err


def test_show_ambiguous_prefix_exit_1(tmp_path, hub):
    code, out, err = run_th(client_for(tmp_path, hub.url), "show", tid(1)[:10])
    assert code == 1 and "no unique task" in err


def test_show_task_deleted_on_hub_exit_1(tmp_path, hub):
    c = client_for(tmp_path, hub.url)
    run_th(c, "ls")
    hub.delete_task(tid(1))
    code, out, err = run_th(c, "show", "#003")  # the sync runs first and drops the task from the cache
    assert code == 1 and "no unique task" in err


def test_cli_entry_runs_as_script():
    r = subprocess.run([sys.executable, str(ROOT / "cli" / "th.py"), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "th ls" in r.stdout
