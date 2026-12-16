"""CLI low fixes: terminal escapes in hub text, set value types, conflicts keep-file confirmation."""
import json

import pytest

from fakehub import seq_id
from test_th_write import T1, hub, make_client, run, th  # noqa: F401  (hub is a fixture)

ESC = "\x1b[31mRED\x1b]0;pwn\x07\x01\x9b"


def test_clean_keeps_newline_tab_and_replaces_controls():
    assert th.clean("a\tb\nc") == "a\tb\nc"
    out = th.clean(ESC)
    assert "\x1b" not in out and "\x07" not in out and "\x01" not in out and "\x9b" not in out
    assert th.clean("x\x1b[2Jy") == "x?y"


def _no_ctrl(text):
    return not any(c in text for c in "\x1b\x07\x01\x9b\x7f")


def test_ls_show_clean_task_name_and_body(tmp_path, hub):
    t = hub.add_task(seq_id(7), "evil " + ESC, body="body " + ESC + "\n", status="active", section="todo")
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "ls")
    assert code == 0 and "evil" in out and _no_ctrl(out)
    code, out, err = run(c, "show", str(t["code"]))
    assert code == 0 and "body" in out and _no_ctrl(out)


def test_errors_and_conflicts_clean_message(tmp_path, hub):
    hub.add_error("hub", "boom", "msg " + ESC)
    hub.add_error("freeze", "freeze_conflict", "conf " + ESC)
    c = make_client(tmp_path, hub.url)
    for argv, word in ((("errors",), "msg"), (("conflicts",), "conf")):
        code, out, err = run(c, *argv)
        assert code == 0 and word in out and _no_ctrl(out)


def test_runs_clean_reason(tmp_path, hub):
    hub.add_run(T1, "failed", reason="why " + ESC)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "runs")
    assert code == 0 and "why" in out and _no_ctrl(out)


def test_error_stream_cleaned(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "show", "no-such-" + ESC)
    assert code == 1 and "no unique task" in err and _no_ctrl(err)


# ---------------- th set value types ----------------

def _sent(hub):
    return [o for m, path, body, h in hub.requests if m == "POST" and path.endswith("/ops") for o in body["ops"]]


def test_val_converts_by_schema_kind():
    assert th.val("private", "true") is True
    assert th.val("inbox", "FALSE") is False
    assert th.val("private", "maybe") == "maybe"
    assert th.val("on_deck", "no") is False
    assert th.val("checks", '["b","a"]') == '["a","b"]'
    assert th.val("checks", "[]") == "[]"
    assert th.val("checks", "not json") == "not json"
    assert th.val("checks", '{"a":1}') == '{"a":1}'
    assert th.val("private", "null") is None


def test_set_private_sends_json_boolean(tmp_path, hub):
    hub.tasks[T1].update(private=False)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "set", "1", "private=true")
    assert (code, err) == (0, "")
    sent = [o for o in _sent(hub) if o["field"] == "private"]
    assert sent and sent[0]["new"] is True


def test_set_checks_sends_canonical_json_text(tmp_path, hub):
    hub.tasks[T1].update(checks="[]")
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "set", "1", 'checks=["tests","lint"]')
    assert (code, err) == (0, "")
    sent = {o["field"]: o for o in _sent(hub)}
    assert sent["checks"]["new"] == '["lint","tests"]'


def test_set_private_bad_text_rejected_and_nothing_sent(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "set", "1", "private=maybe")
    assert code == 1 and "private" in err
    assert not _sent(hub)


# ---------------- conflicts keep-file needs confirmation ----------------

class _Tty:
    def isatty(self):
        return True


def _conflict(hub, field="priority", file="low"):
    hub.add_error("freeze", "freeze_conflict", "file differs", at=1_800_000_000_000)
    hub.errors[-1]["context"] = json.dumps({"task": T1, "field": field, "file": file})


def _ops(hub):
    return [o for m, path, body, h in hub.requests if m == "POST" and path.endswith("/ops") for o in body["ops"]]


def test_keep_file_without_yes_sends_nothing(tmp_path, hub):
    _conflict(hub)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "conflicts", "keep-file", "1")
    assert code == 1 and "--yes" in err
    assert "priority" in out and "'high'" in out and "'low'" in out
    assert not _ops(hub) and hub.tasks[T1]["priority"] == "high"


def test_keep_file_yes_applies(tmp_path, hub):
    _conflict(hub)
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "conflicts", "keep-file", "1", "--yes")
    assert (code, err) == (0, "") and hub.tasks[T1]["priority"] == "low"


def test_keep_file_tty_prompt_no_sends_nothing(tmp_path, hub, monkeypatch):
    _conflict(hub)
    monkeypatch.setattr(th.sys, "stdin", _Tty())
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "conflicts", "keep-file", "1", ask=lambda prompt: "n")
    assert code == 1 and "not applied" in out
    assert not _ops(hub) and hub.tasks[T1]["priority"] == "high"


def test_keep_file_tty_prompt_yes_applies(tmp_path, hub, monkeypatch):
    _conflict(hub)
    monkeypatch.setattr(th.sys, "stdin", _Tty())
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "conflicts", "keep-file", "1", ask=lambda prompt: "y")
    assert (code, err) == (0, "") and hub.tasks[T1]["priority"] == "low"
