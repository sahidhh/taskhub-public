"""Tests for cli/th.py write commands: add, set, done, note, edit, sync. Fake hub, fixed clock, rising ids."""
import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest

from fakehub import FakeHub, IdSource, seq_id

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_th_write_under_test", ROOT / "cli" / "th.py")
th = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(th)
hc = th.hc

TOKEN = "test-token-not-real"
FIXED_NOW = 1_800_000_000.0
T1 = seq_id(1)
T2 = seq_id(2)


@pytest.fixture
def hub():
    h = FakeHub(TOKEN)
    h.add_task(T1, "Renew passport", status="active", section="todo", priority="high", due="2026-12-01", body="Bring photos.\n")
    h.add_task(T2, "Fix parser", status="active", section="todo", priority="med", due=None, body="")
    yield h
    h.close()


def make_client(tmp_path, url, now=FIXED_NOW, start=9000):
    return hc.HubClient(url, TOKEN, state_dir=tmp_path / "state", now=lambda: now, id_factory=IdSource(start), timeout=5)


def run(client, *argv, ask=None, editor=None):
    out, err = io.StringIO(), io.StringIO()
    kw = {}
    if ask:
        kw["ask"] = ask
    if editor:
        kw["editor"] = editor
    code = th.main(list(argv), client=client, out=out, err=err, **kw)
    # the fixed test clock is far from the real hub Date header; drop that warning line
    errs = "".join(l + "\n" for l in err.getvalue().splitlines() if not l.startswith("th: warning: clock is off"))
    return code, out.getvalue(), errs


def go_offline(tmp_path, hub):
    """Sync once so a cache exists, return a client with the same state dir that cannot reach the hub (closed port).
    A later make_client(tmp_path, hub.url) is the same device back online."""
    c = make_client(tmp_path, hub.url)
    assert c.sync()["status"] == "ok"
    return make_client(tmp_path, "http://127.0.0.1:1", start=9500)


def ops_sent(hub):
    return [o for batch in hub.ops_batches for o in batch]


# ---------------- val() rules ----------------

def test_val_matches_tf_rules():
    assert th.val("due", "null") is None
    assert th.val("on_deck", "TRUE") is True
    assert th.val("on_deck", "no") is False
    assert th.val("priority", "low") == "low"
    assert th.val("name", "a=b") == "a=b"


@pytest.mark.parametrize("key,raw,want", [
    ("due", "null", None), ("on_deck", "true", True), ("on_deck", "False", False), ("priority", "low", "low"),
    ("name", "x y", "x y"), ("due", "2026-12-01", "2026-12-01"),
])
def test_val_frozen_reference_values(key, raw, want):
    """Values frozen from the old reference CLI (tf.val)."""
    got = th.val(key, raw)
    assert got == want and type(got) is type(want)


# ---------------- case 1 (fake hub part): offline add, then sync ----------------

def test_offline_add_prints_pending_code_then_sync_gives_code(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    code, out, err = run(c, "add", "Buy milk", "--priority", "low")
    assert (code, err) == (0, "")
    assert "pending code" in out
    queue = c.load_outbox()[0]
    assert len(queue) == 1 and queue[0]["kind"] == "create" and queue[0]["fields"]["name"] == "Buy milk"
    code, out, _ = run(c, "ls")
    assert "Buy milk" in out  # shows in ls while pending
    c2 = make_client(tmp_path, hub.url, start=9700)
    code, out, err = run(c2, "sync")
    assert (code, err) == (0, "")
    assert "sent 1" in out
    assert c2.load_outbox()[0] == []
    new = [t for t in hub.tasks.values() if t["name"] == "Buy milk"][0]
    assert isinstance(new["code"], int) and new["priority"] == "low"
    code, out, _ = run(c2, "ls")
    assert "Buy milk" in out and "#%03d" % new["code"] in out


def test_online_add_prints_code_and_sends_at_once(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "add", "Water plants", "--section", "todo", "--due", "2026-12-24", "--body", "weekly")
    assert (code, err) == (0, "")
    assert out.startswith("#003 Water plants")
    t = [t for t in hub.tasks.values() if t["name"] == "Water plants"][0]
    assert (t["section"], t["due"], t["body"]) == ("todo", "2026-12-24", "weekly")
    assert t["status"] == "active"  # else the hub stores null and `th ls` hides the task
    assert c.load_outbox()[0] == []


def test_add_defaults_section_todo_and_priority_med(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "add", "No flags")
    assert (code, err) == (0, "")
    t = [t for t in hub.tasks.values() if t["name"] == "No flags"][0]
    assert (t["section"], t["priority"]) == ("todo", "med")
    assert t.get("size") is None and t.get("due") is None
    code, _, err = run(c, "add", "With flags", "--section", "idea", "--priority", "high")
    assert (code, err) == (0, "")
    t = [t for t in hub.tasks.values() if t["name"] == "With flags"][0]
    assert (t["section"], t["priority"]) == ("idea", "high")


def test_add_name_over_256_rejected_and_nothing_queued(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "add", "x" * 257)
    assert code == 1 and "too_large" in err
    assert c.load_outbox()[0] == []
    code, out, err = run(c, "add", "x" * 256)
    assert code == 0


def test_add_bad_value_rejected(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "add", "A task", "--priority", "urgent")
    assert code == 1 and "invalid" in err
    assert c.load_outbox()[0] == []


# ---------------- case 2: offline set ----------------

def test_offline_set_priority_queues(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    code, out, err = run(c, "set", "1", "priority=low")
    assert (code, err) == (0, "")
    assert "queued 1 change" in out
    (op,) = c.load_outbox()[0]
    assert (op["kind"], op["task"], op["field"], op["old"], op["new"]) == ("set", T1, "priority", "high", "low")


def test_offline_set_section_priority_due_together_and_null(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    code, out, err = run(c, "set", "#001", "section=idea", "due=null", "priority=low")
    assert (code, err) == (0, "")
    ops = c.load_outbox()[0]
    assert [(o["field"], o["old"], o["new"]) for o in ops] == [("section", "todo", "idea"), ("due", "2026-12-01", None), ("priority", "high", "low")]


def test_offline_set_two_changes_same_field_chain_old(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    run(c, "set", "1", "priority=low")
    run(c, "set", "1", "priority=med")
    ops = c.load_outbox()[0]
    assert [(o["old"], o["new"]) for o in ops] == [("high", "low"), ("low", "med")]


def test_offline_set_name_needs_network_negative(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    code, out, err = run(c, "set", "1", "name=x")
    assert code == 1 and "needs network" in err
    assert c.load_outbox()[0] == []


@pytest.mark.parametrize("pair", ["project=home", "delegate=true", "status=closed", "size=1hr", "next_action=x"])
def test_offline_other_fields_need_network(tmp_path, hub, pair):
    c = go_offline(tmp_path, hub)
    code, _, err = run(c, "set", "1", pair)
    assert code == 1 and "needs network" in err
    assert c.load_outbox()[0] == []


def test_offline_mixed_set_queues_nothing_when_one_field_needs_network(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    code, _, err = run(c, "set", "1", "priority=low", "name=x")
    assert code == 1 and "needs network" in err
    assert c.load_outbox()[0] == []


def test_queued_offline_set_flows_on_sync(tmp_path, hub):
    c = go_offline(tmp_path, hub)  # hub closed; reopen a hub with the same task state
    run(c, "set", "1", "priority=low")
    c2 = make_client(tmp_path, hub.url, start=9800)
    code, out, err = run(c2, "sync")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["priority"] == "low"


# ---------------- online set, done, conflict ----------------

def test_online_set_applies_at_once(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "set", "1", "priority=low", "size=1hr")
    assert (code, err) == (0, "")
    assert "2 of 2" in out
    assert (hub.tasks[T1]["priority"], hub.tasks[T1]["size"]) == ("low", "1hr")
    assert c.load_outbox()[0] == []


def test_set_name_online_ok_and_name_257_rejected(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    assert run(c, "set", "1", "name=Renewed")[0] == 0
    assert hub.tasks[T1]["name"] == "Renewed"
    code, _, err = run(c, "set", "1", "name=" + "y" * 257)
    assert code == 1 and "too_large" in err
    assert hub.tasks[T1]["name"] == "Renewed"


def test_set_unknown_field_and_bad_pair(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "set", "1", "bogus=1")
    assert code == 1 and "invalid_field" in err
    code, _, err = run(c, "set", "1", "priority")
    assert code == 1 and "key=value" in err


def test_set_unknown_ref(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "set", "999", "priority=low")
    assert code == 1 and "no unique task" in err


def test_done_sets_status_done(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "done", "2")
    assert (code, err) == (0, "")
    assert hub.tasks[T2]["status"] == "done"
    assert "1 of 1" in out


def test_set_conflict_reported_not_applied(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    run(c, "ls")  # cache
    hub.change_task(T1, "priority", "low")  # another device
    hub.requests.clear()
    # the sync in `set` would refresh the cache; block that by making the hub change after the sync
    orig = c.set_field

    def late(*a, **k):
        hub.change_task(T1, "size", "1day")
        return orig(*a, **k)

    c.set_field = late
    code, out, err = run(c, "set", "1", "size=1hr")
    assert code == 1 and "conflict" in err and "not applied" in err
    assert hub.tasks[T1]["size"] == "1day"


# ---------------- case 4: note ----------------

def test_note_appends(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "note", "1", "called", "the", "office")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["body"] == "Bring photos.\n\ncalled the office\n"


def test_note_replay_same_op_id_appends_once(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    assert run(c, "note", "1", "once", "--op-id", "note-op-1")[0] == 0
    assert run(c, "note", "1", "once", "--op-id", "note-op-1")[0] == 0
    assert hub.tasks[T1]["body"].count("once") == 1
    assert hub.notes_applied == 1
    assert run(c, "note", "1", "twice", "--op-id", "note-op-2")[0] == 0
    assert hub.notes_applied == 2


def test_note_retry_after_dropped_answer_appends_once(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    run(c, "ls")
    real = c.request
    state = {"n": 0}

    def flaky(method, path, body=None):
        res = real(method, path, body)
        if method == "POST" and path.endswith("/notes"):
            state["n"] += 1
            if state["n"] == 1:
                raise hc.NetworkError("answer lost")
        return res

    c.request = flaky
    code, _, err = run(c, "note", "1", "lost answer")
    assert (code, err) == (0, "")
    assert state["n"] == 2
    assert hub.tasks[T1]["body"].count("lost answer") == 1


def test_note_offline_needs_network(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    code, _, err = run(c, "note", "1", "hi")
    assert code == 1 and "needs network" in err


def test_note_empty_rejected(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "note", "1", "  ")
    assert code == 1 and "empty note" in err


def test_note_on_pending_create_refused(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    run(c, "add", "Pending one")
    pending_id = c.load_outbox()[0][0]["task"]
    c2 = make_client(tmp_path, "http://127.0.0.1:1", start=9900)  # still offline
    code, _, err = run(c2, "note", pending_id[-6:], "x")
    assert code == 1


# ---------------- case 3: edit ----------------

def editor_writing(text, before=None):
    def ed(path):
        if before:
            before()
        Path(path).write_text(text, encoding="utf-8", newline="\n")
    return ed


def test_edit_saves_with_base_rev(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "edit", "1", editor=editor_writing("New body.\n"))
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["body"] == "New body.\n"
    assert hub.tasks[T1]["body_rev"] == 2
    put = [r for r in hub.requests if r[0] == "PUT"][0]
    assert put[2] == {"base_rev": 1, "text": "New body.\n"}


def test_edit_unchanged_sends_nothing(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, _ = run(c, "edit", "1", editor=lambda p: None)
    assert code == 0 and "no change" in out
    assert not [r for r in hub.requests if r[0] == "PUT"]


def _stale_edit(hub, other="Other device text.\n"):
    def before():
        hub.tasks[T1]["body"] = other
        hub.tasks[T1]["body_rev"] += 1
    return before


def test_edit_stale_base_shows_both_and_keep_mine(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    asked = []
    code, out, err = run(c, "edit", "1", editor=editor_writing("My text.\n", _stale_edit(hub)),
                         ask=lambda q: asked.append(q) or "m")
    assert (code, err) == (0, "")
    assert "Other device text." in out and "My text." in out
    assert "hub version" in out and "your version" in out
    assert len(asked) == 1
    assert hub.tasks[T1]["body"] == "My text.\n"
    puts = [r[2] for r in hub.requests if r[0] == "PUT"]
    assert [p["base_rev"] for p in puts] == [1, 2]


def test_edit_stale_base_keep_hub(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "edit", "1", editor=editor_writing("My text.\n", _stale_edit(hub)), ask=lambda q: "h")
    assert (code, err) == (0, "")
    assert "Other device text." in out and "My text." in out
    assert hub.tasks[T1]["body"] == "Other device text.\n"
    assert len([r for r in hub.requests if r[0] == "PUT"]) == 1


def test_edit_stale_base_no_choice_saves_nothing(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "edit", "1", editor=editor_writing("My text.\n", _stale_edit(hub)), ask=lambda q: "")
    assert code == 1 and "nothing saved" in err
    assert hub.tasks[T1]["body"] == "Other device text.\n"


def test_edit_offline_needs_network(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    code, _, err = run(c, "edit", "1", editor=editor_writing("x"))
    assert code == 1 and "needs network" in err


def test_edit_runs_editor_from_env(tmp_path, hub, monkeypatch):
    script = tmp_path / "ed.py"
    script.write_text("import sys\nopen(sys.argv[1], 'w', encoding='utf-8', newline='\\n').write('From editor.\\n')\n")
    monkeypatch.setenv("EDITOR", f'"{sys.executable}" "{script}"')
    monkeypatch.delenv("VISUAL", raising=False)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "edit", "1")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["body"] == "From editor.\n"


def test_edit_without_editor_env(tmp_path, hub, monkeypatch):
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.delenv("VISUAL", raising=False)
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "edit", "1")
    assert code == 1 and "$EDITOR" in err


# ---------------- sync ----------------

def test_sync_flushes_and_polls(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    c.create_task("Queued one")
    hub.change_task(T2, "priority", "high")
    code, out, err = run(c, "sync")
    assert (code, err) == (0, "")
    assert "sent 1" in out and "synced" in out
    assert any(t["name"] == "Queued one" for t in hub.tasks.values())
    assert [t for t in c.load_cache()["tasks"].values() if t["id"] == T2][0]["priority"] == "high"


def test_sync_offline_says_queued_exit_1(tmp_path, hub):
    c = go_offline(tmp_path, hub)
    run(c, "set", "1", "priority=low")
    code, out, _ = run(c, "sync")
    assert code == 1 and "offline: 1 change(s) still queued" in out


def test_sync_401_says_repair(tmp_path, hub):
    c = hc.HubClient(hub.url, "wrong-token-not-real", state_dir=tmp_path / "state", now=lambda: FIXED_NOW, id_factory=IdSource(9000), timeout=5)
    c.create_task("kept")
    code, _, err = run(c, "sync")
    assert code == 1 and "re-pair this device" in err
    assert len(c.load_outbox()[0]) == 1


def test_sync_old_ops_prompt_discard_and_send(tmp_path, hub):
    old_now = FIXED_NOW - 70 * 86400
    c = hc.HubClient(hub.url, TOKEN, state_dir=tmp_path / "state", now=lambda: old_now, id_factory=IdSource(9000), timeout=5)
    c.create_task("Old create")
    c2 = make_client(tmp_path, hub.url, start=9100)
    code, out, _ = run(c2, "sync", ask=lambda q: "d")
    assert code == 0 and "1 old change(s) from 2026" in out
    assert c2.load_outbox()[0] == [] and not any(t["name"] == "Old create" for t in hub.tasks.values())
    c.create_task("Old two")
    code, out, _ = run(c2, "sync", ask=lambda q: "s")
    assert code == 0 and any(t["name"] == "Old two" for t in hub.tasks.values())
