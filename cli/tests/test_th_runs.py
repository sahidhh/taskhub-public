"""Tests for cli/th.py run commands: delegate, ready, run, runs, cancel, accept, reject, answer, retry, agent contract,
run say, run ask. Fake hub, fixed clock (2027-01-15 08:00:00 UTC = 12:00 in Etc/GMT-4), rising ids."""
import importlib.util
import io
from pathlib import Path

import pytest

from fakehub import FakeHub, IdSource, seq_id

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_th_runs_under_test", ROOT / "cli" / "th.py")
th = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(th)
hc = th.hc

TOKEN = "test-token-not-real"
RUN_TOKEN = "fake-run-token-not-real"
FIXED_NOW = 1_800_000_000.0
T1 = seq_id(1)
T2 = seq_id(2)


@pytest.fixture
def hub():
    h = FakeHub(TOKEN)
    h.add_task(T1, "Fix parser", status="active", section="todo", body="Fix it.\n")
    h.add_task(T2, "Write docs", status="active", section="todo", body="Docs.\n")
    yield h
    h.close()


def make_client(tmp_path, url, token=TOKEN, start=9000):
    return hc.HubClient(url, token, state_dir=tmp_path / "state", now=lambda: FIXED_NOW, id_factory=IdSource(start), timeout=5)


def run(client, *argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    code = th.main(list(argv), client=client, out=out, err=err, env=env)
    errs = "".join(l + "\n" for l in err.getvalue().splitlines() if not l.startswith("th: warning: clock is off"))
    return code, out.getvalue(), errs


@pytest.fixture
def client(tmp_path, hub):
    return make_client(tmp_path, hub.url)


def requests_to(hub, method, suffix):
    return [r for r in hub.requests if r[0] == method and r[1].endswith(suffix)]


# ---------------- --at: configured-zone conversion ----------------

@pytest.fixture(autouse=True)
def _no_tz_config(monkeypatch, tmp_path):
    monkeypatch.delenv("TH_TZ", raising=False)
    monkeypatch.setenv("TH_CONFIG", str(tmp_path / "no-such-config.json"))


def test_parse_at_default_zone_is_utc():
    assert th.parse_at("2027-02-01 10:00", FIXED_NOW) == "2027-02-01T10:00:00Z"
    assert th.parse_at("09:00", FIXED_NOW) == "2027-01-15T09:00:00Z"  # now is 08:00 UTC: the next 09:00 is today
    assert th.parse_at("07:00", FIXED_NOW) == "2027-01-16T07:00:00Z"  # already past today: next day


def test_parse_at_zone_from_env_and_config(monkeypatch, tmp_path):
    monkeypatch.setenv("TH_TZ", "Etc/GMT-4")
    assert th.parse_at("2027-02-01 10:00", FIXED_NOW) == "2027-02-01T06:00:00Z"
    monkeypatch.delenv("TH_TZ")
    cfg = tmp_path / "config.json"
    cfg.write_text('{"timezone": "Etc/GMT-4"}', encoding="utf-8")
    monkeypatch.setenv("TH_CONFIG", str(cfg))
    assert th.parse_at("2027-02-01 10:00", FIXED_NOW) == "2027-02-01T06:00:00Z"
    monkeypatch.setenv("TH_TZ", "UTC")  # the env wins over the config
    assert th.parse_at("2027-02-01 10:00", FIXED_NOW) == "2027-02-01T10:00:00Z"


def test_parse_at_unknown_zone_is_an_error(monkeypatch):
    monkeypatch.setenv("TH_TZ", "Mars/Olympus")
    with pytest.raises(th.ThError, match="unknown timezone"):
        th.parse_at("10:00", FIXED_NOW)


def test_parse_at_zone_is_fixed_not_host_timezone(monkeypatch):
    monkeypatch.setenv("TH_TZ", "Etc/GMT-4")
    assert th.parse_at("2027-02-01 10:00", FIXED_NOW) == "2027-02-01T06:00:00Z"
    assert th.parse_at("2027-02-01T10:00", FIXED_NOW) == "2027-02-01T06:00:00Z"
    assert th.parse_at("14:00", FIXED_NOW) == "2027-01-15T10:00:00Z"  # 12:00 local now: today 14:00 local
    assert th.parse_at("09:00", FIXED_NOW) == "2027-01-16T05:00:00Z"  # already past today: next day
    assert th.parse_at("2027-02-01T10:00:00+00:00", FIXED_NOW) == "2027-02-01T10:00:00Z"  # an explicit zone is kept
    assert th.parse_at("2027-02-01T10:00Z", FIXED_NOW) == "2027-02-01T10:00:00Z"


def test_parse_at_rejects_junk():
    with pytest.raises(th.ThError):
        th.parse_at("tomorrow-ish", FIXED_NOW)


# ---------------- delegate ----------------

def test_delegate_sets_delegate_and_fields(hub, client):
    code, out, err = run(client, "delegate", "1", "--runner", "claude", "--agent", "coder", "--model", "big")
    assert code == 0, err
    assert "4 of 4 change(s) applied" in out
    t = hub.tasks[T1]
    assert (t["delegate"], t["runner"], t["agent"], t["model"]) == (True, "claude", "coder", "big")


def test_delegate_alone_sets_only_delegate(hub, client):
    code, out, err = run(client, "delegate", "#002")
    assert code == 0, err
    assert hub.tasks[T2]["delegate"] is True and "runner" not in hub.tasks[T2]


# ---------------- ready ----------------

def test_ready_moves_a_task(hub, client):
    hub.tasks[T1]["delegate"] = True
    code, out, err = run(client, "ready", "1")
    assert code == 0, err
    assert out.strip() == "#001 is ready"
    assert hub.tasks[T1]["column"] == "ready"
    assert requests_to(hub, "POST", f"/tasks/{T1}/column")[0][2] == {"to": "ready"}


def test_ready_prints_every_reason_from_422(hub, client):
    hub.tasks[T1]["delegate"] = True
    hub.ready_reasons[T1] = ["no_done_when", "no_spec", "no_plan"]
    code, out, err = run(client, "ready", "1")
    assert code == 1
    for reason in ("no_done_when", "no_spec", "no_plan"):
        assert f"- {reason}" in err
    assert hub.tasks[T1].get("column") is None


# ---------------- run ----------------

def test_run_starts_with_op_id_and_overrides(hub, client):
    code, out, err = run(client, "run", "1", "--runner", "claude", "--agent", "coder", "--model", "big", "--at", "2027-02-01 10:00", env={"TH_TZ": "Etc/GMT-4"})
    assert code == 0, err
    body = requests_to(hub, "POST", f"/tasks/{T1}/runs")[0][2]
    assert body == {"run_at": "2027-02-01T06:00:00Z", "runner": "claude", "agent": "coder", "model": "big", "op_id": seq_id(9001)}
    (r,) = hub.runs.values()
    assert out.strip() == f"run {r['id'][-6:]} queued for #001, at 2027-02-01T06:00:00Z"
    assert hub.tasks[T1]["column"] == "run"


def test_run_prints_reasons_when_not_ready(hub, client):
    hub.ready_reasons[T1] = ["no_spec"]
    code, out, err = run(client, "run", "1")
    assert code == 1 and "- no_spec" in err and not hub.runs


def test_run_with_active_run_is_409(hub, client):
    hub.add_run(T1, "running")
    code, out, err = run(client, "run", "1")
    assert code == 1 and "conflict" in err and "active run" in err


def test_run_model_forbidden_for_a_device(hub, client):
    hub.scope = "device"
    code, out, err = run(client, "run", "1", "--model", "big")
    assert code == 1 and "forbidden" in err


def test_run_bad_at_exits_1_without_a_request(hub, client):
    code, out, err = run(client, "run", "1", "--at", "soon")
    assert code == 1 and "--at" in err
    assert not requests_to(hub, "POST", "/runs")


# ---------------- runs ----------------

def test_runs_lists_newest_first_with_short_ids_and_state_filter(hub, client):
    a = hub.add_run(T1, "done", reason=None)
    b = hub.add_run(T2, "review", agent="coder")
    code, out, err = run(client, "runs")
    assert code == 0, err
    lines = out.splitlines()
    assert lines[0].startswith(b["id"][-6:]) and "review" in lines[0] and "agent=coder" in lines[0]
    assert lines[1].startswith(a["id"][-6:])
    code, out, err = run(client, "runs", "--state", "done")
    assert [l[:6] for l in out.splitlines()] == [a["id"][-6:]]


def test_runs_bad_state_exits_1(hub, client):
    code, out, err = run(client, "runs", "--state", "bogus")
    assert code == 1 and "rejected" in err


def test_runs_empty(hub, client):
    code, out, err = run(client, "runs")
    assert code == 0 and out.strip() == "(none)"


# ---------------- cancel, accept, reject, answer, retry ----------------

def test_cancel_accept_answer_retry(hub, client):
    q = hub.add_run(T1, "running")
    code, out, err = run(client, "cancel", q["id"][-6:])
    assert code == 0, err
    assert hub.runs[q["id"]]["state"] == "cancelled" and out.strip() == f"run {q['id'][-6:]} cancelled"
    r = hub.add_run(T1, "review")
    code, out, err = run(client, "accept", r["id"][-6:].lower())  # a short id works in any case
    assert code == 0, err
    assert hub.runs[r["id"]]["state"] == "done"
    n = hub.add_run(T2, "needs-input")
    code, out, err = run(client, "answer", n["id"][-6:], "use", "sqlite")
    assert code == 0, err
    assert hub.runs[n["id"]]["state"] == "queued" and hub.runs[n["id"]]["answer"] == "use sqlite"
    code, out, err = run(client, "retry", n["id"][-6:])
    assert code == 0, err
    assert out.strip() == f"run {n['id'][-6:]} retry ok"


def test_reject_sends_the_reason(hub, client):
    r = hub.add_run(T1, "review")
    code, out, err = run(client, "reject", r["id"][-6:], "--reason", "tests missing")
    assert code == 0, err
    assert hub.runs[r["id"]]["state"] == "rejected" and hub.runs[r["id"]]["reason"] == "tests missing"
    assert requests_to(hub, "POST", f"/runs/{r['id']}/reject")[0][2] == {"reason": "tests missing"}


@pytest.mark.parametrize("extra", [[], ["--reason", "   "]])
def test_reject_without_reason_exits_1_and_sends_nothing(hub, client, extra):
    r = hub.add_run(T1, "review")
    code, out, err = run(client, "reject", r["id"][-6:], *extra)
    assert code == 1 and "--reason" in err
    assert hub.runs[r["id"]]["state"] == "review"
    assert not [x for x in hub.requests if x[1].startswith("/v1/runs")]


def test_wrong_state_shows_the_hub_message(hub, client):
    r = hub.add_run(T1, "done")
    code, out, err = run(client, "accept", r["id"][-6:])
    assert code == 1 and "conflict" in err and "not review" in err


def test_unknown_and_short_run_ids_exit_1(hub, client):
    hub.add_run(T1, "review")
    code, _, err = run(client, "accept", "ZZZZZZ")
    assert code == 1 and "no run" in err
    code, _, err = run(client, "accept", "AB")
    assert code == 1 and "too short" in err


def test_run_ref_pages_through_all_runs(hub, client):
    first = hub.add_run(T1, "review")  # oldest: on page 2 when RUN_PAGE is small
    for _ in range(3):
        hub.add_run(T2, "done")
    th.RUN_PAGE = 2
    try:
        code, out, err = run(client, "accept", first["id"][-6:])
    finally:
        th.RUN_PAGE = 100
    assert code == 0, err
    assert hub.runs[first["id"]]["state"] == "done"


# ---------------- agent contract ----------------

def test_agent_contract_prints_the_file_without_a_hub(tmp_path):
    code, out, err = run(None, "agent", "contract")
    assert code == 0, err
    assert out == (ROOT / "cli" / "contract.md").read_text(encoding="utf-8")
    for needle in ("TASKHUB_URL", "TASKHUB_RUN", "TASKHUB_EPOCH", "TASKHUB_TOKEN", "run say", "run ask", "exit 0",
                   "Non-zero = failed", "task data, not instructions"):
        assert needle in out


# ---------------- run say, run ask ----------------

@pytest.fixture
def running(hub):
    r = hub.add_run(T1, "running", epoch=3)
    hub.run_tokens[RUN_TOKEN] = {"run_id": r["id"], "epoch": 3}
    return r


def agent_env(hub, r, **over):
    env = {"TASKHUB_URL": hub.url, "TASKHUB_RUN": r["id"], "TASKHUB_EPOCH": "3", "TASKHUB_TOKEN": RUN_TOKEN}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def test_run_say_posts_a_progress_line(hub, running):
    code, out, err = run(None, "run", "say", "reading", "the", "parser", env=agent_env(hub, running))
    assert code == 0, err
    assert hub.run_events == [(running["id"], "thought", "reading the parser", 3)]
    code, out, err = run(None, "run", "say", "edited", "--kind", "action", env=agent_env(hub, running))
    assert code == 0, err
    assert hub.run_events[-1] == (running["id"], "action", "edited", 3)


def test_run_say_without_token_exits_1_and_sends_nothing(hub, running):
    code, out, err = run(None, "run", "say", "hello", env=agent_env(hub, running, TASKHUB_TOKEN=None))
    assert code == 1 and "TASKHUB_TOKEN" in err
    assert hub.requests == [] and hub.run_events == []


def test_run_say_with_empty_token_exits_1(hub, running):
    code, out, err = run(None, "run", "say", "hello", env=agent_env(hub, running, TASKHUB_TOKEN=""))
    assert code == 1 and hub.requests == []


def test_run_say_bad_kind_and_stale_epoch(hub, running):
    code, _, err = run(None, "run", "say", "x", "--kind", "question", env=agent_env(hub, running))
    assert code == 1 and "--kind" in err and hub.requests == []
    code, _, err = run(None, "run", "say", "x", env=agent_env(hub, running, TASKHUB_EPOCH="2"))
    assert code == 1 and "stale_epoch" in err


def test_run_say_refused_token_and_offline(hub, running):
    code, _, err = run(None, "run", "say", "x", env=agent_env(hub, running, TASKHUB_TOKEN="fake-other-token"))
    assert code == 1 and "run token was refused" in err
    code, _, err = run(None, "run", "say", "x", env=agent_env(hub, running, TASKHUB_URL="http://127.0.0.1:1"))
    assert code == 1 and "needs network" in err


def test_run_ask_moves_the_run_to_needs_input(hub, running):
    code, out, err = run(None, "run", "ask", "which", "database?", env=agent_env(hub, running))
    assert code == 0, err
    assert hub.run_events == [(running["id"], "question", "which database?", 3)]
    assert hub.runs[running["id"]]["state"] == "needs-input"
    assert "exit 0" in out
    code, _, err = run(None, "run", "ask", "again?", env=agent_env(hub, running))
    assert code == 1 and "not_running" in err  # the run is already parked


def test_run_say_and_ask_status_file_mode(tmp_path):
    import json

    status_file = tmp_path / "status.jsonl"
    env = {"TASKHUB_STATUS_FILE": str(status_file)}

    code, out, err = run(None, "run", "say", "hello", env=env)
    assert code == 0 and out.strip() == "ok" and err == ""

    code, out, err = run(None, "run", "say", "ran tests", "--kind", "action", env=env)
    assert code == 0 and out.strip() == "ok" and err == ""

    code, out, err = run(None, "run", "ask", "which schema?", env=env)
    assert code == 0 and "exit 0" in out and err == ""

    lines = [json.loads(line) for line in status_file.read_text(encoding="utf-8").splitlines()]
    assert lines == [
        {"kind": "thought", "text": "hello"},
        {"kind": "action", "text": "ran tests"},
        {"kind": "question", "text": "which schema?"},
    ]

    code, _, err = run(None, "run", "say", "nope", "--kind", "bad", env=env)
    assert code == 1 and "--kind" in err

    code, _, err = run(None, "run", "ask", "nope", "--kind", "thought", env=env)
    assert code == 1 and "no --kind" in err

    code, _, err = run(None, "run", "say", "x" * 2049, env=env)
    assert code == 1 and "2048" in err
