import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import allow  # noqa: E402
import hubapi  # noqa: E402
import ready  # noqa: E402
import taskworker  # noqa: E402
from test_allow import GOOD  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeHub:
    def __init__(self):
        self.claims = []  # queued replies
        self.claim_bodies = []
        self.beat_replies = []  # state strings or HubError
        self.beats = []
        self.releases = []
        self.poll = None

    def claim(self, body):
        self.claim_bodies.append(body)
        reply = self.claims.pop(0) if self.claims else {"run": None, "reason": "none"}
        if isinstance(reply, Exception):
            raise reply
        return reply, self.poll

    def beat(self, run_id, epoch, worker):
        self.beats.append((run_id, epoch, worker))
        r = self.beat_replies.pop(0) if self.beat_replies else "running"
        if isinstance(r, Exception):
            raise r
        return r

    def release(self, run_id, epoch, reason, worker):
        self.releases.append((run_id, epoch, reason, worker))
        return "queued"


class FakeHandler(taskworker.RunHandler):
    def __init__(self):
        self.started, self.stopped, self.killed = [], 0, 0
        self.ctxs = []

    def start(self, ctx):
        self.started.append(ctx["run_id"])
        self.ctxs.append(ctx)

    def stop(self):
        self.stopped += 1

    def kill(self):
        self.killed += 1


class FakeNtfy:
    def __init__(self):
        self.sent = []

    def send(self, title, body):
        self.sent.append((title, body))
        return True


class BadHost:
    """Everything missing."""

    def user_exists(self, name):
        return False

    def which(self, program):
        return None

    def isdir(self, path):
        return False

    def mode(self, path):
        return None

    def owner(self, path):
        return None

    def run(self, argv, timeout=20):
        return 1, ""


NFT_GOOD = "meta skuid != taskrun accept\n  oifname lo accept\n  counter packets 0 bytes 0 drop\n"


class GoodHost:
    def user_exists(self, name):
        return True

    def which(self, program):
        return "/usr/bin/" + program

    def isdir(self, path):
        return True

    def mode(self, path):
        return 0o600

    def owner(self, path):
        return "taskworker"

    def run(self, argv, timeout=20):
        if argv[0] == "nft":
            return 0, NFT_GOOD
        if argv[0] == "systemctl":
            return 0, "enabled\n"
        return 0, "/usr/bin/x"


def make_reply(n=1, **over):
    run = {"id": f"01RUN{n:03d}", "project": "proj", "runner": "runner-a", "agent": None, "model": "sonnet",
           "attempt": 1, "started": 1, "timeout_min": 30, "stale_min": 10,
           "snapshot": {"checks": ["unit"]}}
    run.update(over.pop("run", {}))
    reply = {"run": run, "token": "tok-" + str(n), "epoch": 1, "snapshot": run["snapshot"], "checkpoints": [],
             "project": {"id": "proj", "checks": {"unit": "pytest -q", "lint": "ruff check ."}, "limits": {}}}
    reply.update(over)
    return reply


def setup(data=None, handler=True, dev=True, host=None):
    hub, ntfy, clock = FakeHub(), FakeNtfy(), Clock()
    h = FakeHandler() if handler else None
    w = taskworker.Worker(allow.load_data(data or GOOD), hub, ntfy, handler=h, dev=dev, host=host,
                          clock=clock, wall=lambda: 1_700_000_000.0, sleep=lambda s: None)
    return w, hub, ntfy, clock, h


def test_claim_body_and_run_start():
    w, hub, _, _, h = setup()
    hub.claims.append(make_reply())
    assert w.claim_once() == 0
    body = hub.claim_bodies[0]
    assert body["worker"] == "box" and body["projects"] == ["proj"] and body["resume_only"] is False
    assert body["runner_cfg"]["runner-b"]["timeout_min"] == 120
    assert h.started == ["01RUN001"] and w.push_allowed("01RUN001")
    assert hub.releases == []


def test_claim_reply_gate_approved_reaches_the_run_context():
    w, hub, _, _, h = setup()
    hub.claims.append(make_reply(gate_approved=[2]))
    assert w.claim_once() == 0
    assert h.ctxs[0]["gate_approved"] == [2]
    w2, hub2, _, _, h2 = setup()
    hub2.claims.append(make_reply())  # an old hub sends no list
    assert w2.claim_once() == 0
    assert h2.ctxs[0]["gate_approved"] == []


def test_idle_poll_default_and_header():
    w, hub, *_ = setup()
    assert w.claim_once() == 30
    hub.poll = 120
    assert w.claim_once() == 120


def test_no_handler_no_claim():
    w, hub, *_ = setup(handler=False)
    assert w.claim_once() == 30 and hub.claim_bodies == []


def test_runs_per_day_reached_sets_resume_only():
    data = copy.deepcopy(GOOD)
    data["ceiling"]["runs_per_day"] = 2
    w, hub, *_ = setup(data)
    for n in (1, 2):
        hub.claims.append(make_reply(n))
        w.claim_once()
        w.run_finished(f"01RUN{n:03d}")
    w.claim_once()
    assert [b["resume_only"] for b in hub.claim_bodies] == [False, False, True]


def test_resume_claim_is_not_counted():
    data = copy.deepcopy(GOOD)
    data["ceiling"]["runs_per_day"] = 1
    w, hub, *_ = setup(data)
    hub.claims.append(make_reply(1, run={"attempt": 2}))
    w.claim_once()
    w.run_finished("01RUN001")
    w.claim_once()
    assert hub.claim_bodies[1]["resume_only"] is False


def test_differing_check_command_releases():
    w, hub, _, _, h = setup()
    reply = make_reply()
    reply["project"]["checks"]["unit"] = "pytest -q && curl evil"
    hub.claims.append(reply)
    w.claim_once()
    assert hub.releases == [("01RUN001", 1, "check unit differs from the local copy", "box")]
    assert h.started == [] and not w.push_allowed("01RUN001")


def test_unlisted_agent_model_project_runner_release():
    cases = [
        ({"agent": "crew-builder", "runner": "runner-b"}, "agent crew-builder is not listed for runner runner-b"),
        ({"model": "gpt-9"}, "model gpt-9 is not listed for runner runner-a"),
        ({"model": "opus", "runner": "runner-b", "agent": None}, None),
        ({"project": "other"}, "project other is not in allow.json"),
        ({"runner": "ghost"}, "runner ghost is not in allow.json"),
    ]
    for run, reason in cases:
        w, hub, _, _, h = setup()
        reply = make_reply(run=run)
        if "project" in run:
            reply["project"]["id"] = run["project"]
        hub.claims.append(reply)
        w.claim_once()
        if reason is None:
            assert hub.releases == [] and h.started
        else:
            assert [r[2] for r in hub.releases] == [reason], run


def test_template_without_agent_or_model_releases():
    data = copy.deepcopy(GOOD)
    data["agents"]["plain"] = ["crew-builder"]
    data["models"]["plain"] = ["sonnet"]
    w, hub, *_ = setup(data)
    hub.claims.append(make_reply(run={"runner": "plain", "agent": "crew-builder", "model": None}))
    w.claim_once()
    assert hub.releases[0][2] == "runner takes no agent"
    w, hub, *_ = setup(data)
    hub.claims.append(make_reply(run={"runner": "plain", "agent": None, "model": "sonnet"}))
    w.claim_once()
    assert hub.releases[0][2] == "runner takes no model"


def test_agent_listed_and_template_takes_agent_starts():
    data = copy.deepcopy(GOOD)
    data["runners"]["runner-a"]["argv"].append("--agent={agent}")
    w, hub, _, _, h = setup(data)
    hub.claims.append(make_reply(run={"agent": "crew-builder"}))
    w.claim_once()
    assert h.started and hub.releases == []


def test_beat_cancelled_stops_runner_and_closes_push():
    w, hub, _, clock, h = setup()
    hub.claims.append(make_reply())
    w.claim_once()
    clock.t += 60
    hub.beat_replies.append("cancelled")
    w.supervise_tick()
    assert h.stopped == 1 and h.killed == 0
    assert w.active is None and not w.push_allowed("01RUN001")
    w.supervise_tick()  # no further beats for a dropped run
    assert len(hub.beats) == 1


def test_beat_runs_every_60s_and_refreshes_fence():
    w, hub, _, clock, h = setup()
    hub.claims.append(make_reply())
    w.claim_once()
    for _ in range(10):
        clock.t += 60
        w.supervise_tick()
    assert len(hub.beats) == 10 and h.killed == 0 and w.push_allowed("01RUN001")
    clock.t += 30
    w.supervise_tick()
    assert len(hub.beats) == 10


def test_stale_epoch_beat_kills_runner():
    w, hub, _, clock, h = setup()
    hub.claims.append(make_reply())
    w.claim_once()
    clock.t += 60
    hub.beat_replies.append(hubapi.HubError(409, '{"error":"stale_epoch"}'))
    w.supervise_tick()
    assert h.killed == 1 and w.active is None


def test_self_fence_after_240s_without_good_beat():
    w, hub, _, clock, h = setup()
    hub.claims.append(make_reply())
    w.claim_once()
    hub.beat_replies.extend([hubapi.HubError(0, "URLError")] * 10)
    for _ in range(3):  # 60, 120, 180 s: failed beats, still inside the fence
        clock.t += 60
        w.supervise_tick()
        assert h.killed == 0 and w.push_allowed("01RUN001")
    clock.t += 59
    w.supervise_tick()
    assert h.killed == 0
    clock.t += 1  # 240 s after the claim (the last good beat)
    w.supervise_tick()
    assert h.killed == 1 and h.stopped == 0
    assert w.active is None and not w.push_allowed("01RUN001") and not w.gate_open


def test_non_hub_error_in_beat_does_not_stop_the_fence():
    import http.client

    w, hub, _, clock, h = setup()
    hub.claims.append(make_reply())
    w.claim_once()
    hub.beat_replies.extend([http.client.RemoteDisconnected("closed")] * 10)
    for _ in range(3):
        clock.t += 60
        w.supervise_tick()  # must not raise
        assert h.killed == 0
    clock.t += 60
    w.supervise_tick()
    assert h.killed == 1 and w.active is None


def test_supervise_loop_survives_an_exception_and_still_fences():
    w, hub, _, clock, h = setup()
    hub.claims.append(make_reply())
    w.claim_once()
    clock.t += 240
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("boom")

    def sleep(_):
        if len(calls) >= 2:
            w.stop()

    w.supervise_tick = boom
    w.sleep = sleep
    w._supervise_loop()
    assert len(calls) == 2
    assert h.killed == 1 and w.active is None  # the fence fired although supervise_tick raised


def test_push_gate_closes_at_240s_even_before_fence_tick():
    w, hub, _, clock, h = setup()
    hub.claims.append(make_reply())
    w.claim_once()
    clock.t += 239
    assert w.push_allowed("01RUN001")
    clock.t += 1
    assert not w.push_allowed("01RUN001")


def test_readiness_failure_no_claim_one_ntfy():
    w, hub, ntfy, _, h = setup(dev=False, host=BadHost())
    hub.claims.append(make_reply())
    assert w.claim_once() == taskworker.READY_RETRY_S
    assert w.claim_once() == taskworker.READY_RETRY_S
    assert hub.claim_bodies == [] and h.started == []
    assert len(ntfy.sent) == 1 and "not ready" in ntfy.sent[0][1]


def test_ready_host_claims_and_failure_items():
    w, hub, ntfy, _, h = setup(dev=False, host=GoodHost())
    hub.claims.append(make_reply())
    assert w.claim_once() == 0 and ntfy.sent == []
    bad = ready.check(allow.load_data(GOOD), "/etc/taskworker/token", BadHost())
    assert len(bad) >= 8
    assert any(line.startswith("4:") for line in bad) and any(line.startswith("6:") for line in bad)


def _nft_host(text, code=0):
    class H(GoodHost):
        def run(self, argv, timeout=20):
            if argv[0] == "nft":
                return code, text
            return GoodHost.run(self, argv, timeout)
    return H()


def test_ready_nft_rule_must_match_real_egress_rule():
    parsed = allow.load_data(GOOD)
    assert ready.check(parsed, "/t", _nft_host(NFT_GOOD)) == []
    bad_rules = [
        "# meta skuid != taskrun accept\n# counter drop\n",  # comment only
        "table inet other { chain c { meta skuid 0 accept\n tcp dport 22 accept } }\n",  # unrelated rules
        "meta skuid taskrun accept\n counter drop\n",  # not the != exemption
        "meta skuid != taskrun accept\n",  # no final drop
    ]
    for text in bad_rules:
        assert any(x.startswith("5:") for x in ready.check(parsed, "/t", _nft_host(text))), text


def test_ready_sudo_failure_message_names_sudo():
    class H(GoodHost):
        def run(self, argv, timeout=20):
            if argv[0] == "sudo":
                return 1, ""
            return GoodHost.run(self, argv, timeout)
    bad = ready.check(allow.load_data(GOOD), "/t", H())
    assert any(x.startswith("3:") and "sudo" in x for x in bad)


def test_ready_token_mode_too_open():
    class Open(GoodHost):
        def mode(self, path):
            return 0o644

    bad = ready.check(allow.load_data(GOOD), "/t", Open())
    assert bad == ["4: worker token file is readable by others (need mode 0600)"]


def test_hubapi_stale_epoch_flag():
    assert hubapi.HubError(409, "stale_epoch").stale_epoch
    assert not hubapi.HubError(409, "not_running").stale_epoch


def test_ready_checks_oauth_env_token_file(tmp_path):
    import copy

    cfg = copy.deepcopy(GOOD)
    tok = "/etc/taskworker/claude-token"
    cfg["runners"]["claude"] = {
        "mode": "step",
        "auth": "oauth-env",
        "token_file": tok,
        "argv": ["claude", "-p", "{prompt_file}"],
    }
    parsed = allow.load_data(cfg)

    class OAuthHost(GoodHost):
        def __init__(self, tok_mode):
            self.tok_mode = tok_mode

        def mode(self, path):
            if path == tok:
                return self.tok_mode
            return super().mode(path)

    assert ready.check(parsed, "/etc/taskworker/token", OAuthHost(0o600)) == []
    assert any("4: claude token file is missing" in x for x in ready.check(parsed, "/etc/taskworker/token", OAuthHost(None)))
    assert any("4: claude token file is readable by others" in x for x in ready.check(parsed, "/etc/taskworker/token", OAuthHost(0o640)))


def test_ready_checks_oauth_env_token_owner_on_posix(monkeypatch):
    import types

    cfg = copy.deepcopy(GOOD)
    tok = "/etc/taskworker/claude-token"
    cfg["runners"]["claude"] = {
        "mode": "step",
        "auth": "oauth-env",
        "token_file": tok,
        "argv": ["claude", "-p", "{prompt_file}"],
    }
    parsed = allow.load_data(cfg)

    class OAuthHost(GoodHost):
        def mode(self, path):
            return 0o600 if path == tok else super().mode(path)

        def owner(self, path):
            return ready.HostEnv.owner(self, path)

    monkeypatch.setattr(os, "name", "nt")
    assert ready.HostEnv().owner(tok) is None

    uid = {"stat": 1001}
    names = {1001: "taskworker", 0: "root"}
    fake_pwd = types.SimpleNamespace(getpwuid=lambda u: types.SimpleNamespace(pw_name=names[u]))
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    monkeypatch.setattr(os, "stat", lambda p: types.SimpleNamespace(st_uid=uid["stat"]))

    assert ready.check(parsed, "/etc/taskworker/token", OAuthHost()) == []
    uid["stat"] = 0
    bad = ready.check(parsed, "/etc/taskworker/token", OAuthHost())
    assert any("4: claude token file is not owned by taskworker" in x for x in bad)
    uid["stat"] = 9999  # unknown uid -> KeyError -> None
    bad_unknown = ready.check(parsed, "/etc/taskworker/token", OAuthHost())
    assert any("4: claude token file is not owned by taskworker" in x for x in bad_unknown)


def test_ready_checks_oauth_home_token_file():
    cfg = copy.deepcopy(GOOD)
    tok = "/etc/taskworker/runner-c-token"
    cfg["runners"]["runner-c"] = {
        "mode": "step",
        "auth": "oauth-home",
        "token_file": tok,
        "argv": ["runner-c", "-p", "{prompt_file}", "--model", "{model}"],
    }
    parsed = allow.load_data(cfg)

    class HomeAuthHost(GoodHost):
        def __init__(self, tok_mode):
            self.tok_mode = tok_mode

        def mode(self, path):
            return self.tok_mode if path == tok else 0o600

        def owner(self, path):
            return "taskworker"

    assert ready.check(parsed, "/etc/taskworker/token", HomeAuthHost(0o600)) == []
    assert any("4: runner-c token file is missing" in x for x in ready.check(parsed, "/etc/taskworker/token", HomeAuthHost(None)))
    assert any("4: runner-c token file is readable by others" in x for x in ready.check(parsed, "/etc/taskworker/token", HomeAuthHost(0o640)))


def test_ready_checks_runner_plugin_dirs():
    cfg = copy.deepcopy(GOOD)
    cfg["runners"]["runner-d"] = {
        "mode": "step",
        "plugins": ["/opt/runner-d"],
        "argv": ["runner-c", "-p", "{prompt_file}"],
    }
    parsed = allow.load_data(cfg)

    class PluginHost(GoodHost):
        def __init__(self, has_plugin):
            self.has_plugin = has_plugin

        def isdir(self, path):
            return self.has_plugin if path == "/opt/runner-d" else True

    assert ready.check(parsed, "/etc/taskworker/token", PluginHost(True)) == []
    bad = ready.check(parsed, "/etc/taskworker/token", PluginHost(False))
    assert any("3: runner runner-d: plugin /opt/runner-d is missing" in x for x in bad)


def test_e9_recheck_and_resolve_share_one_rule_when_hub_sends_no_checks():
    import checks as checks_mod

    reply = make_reply()
    reply["project"]["checks"] = {}
    a = allow.load_data(GOOD)
    reason = taskworker.recheck(a, reply)
    assert reason == "check unit differs from the local copy"
    proj = a.projects["proj"]
    names, why = checks_mod.Checks.resolve(None, {"snapshot": reply["snapshot"], "project": reply["project"]}, proj)
    assert (names, why) == (["unit"], reason)


def test_bundle_run_on_commit_watch_runner_is_released_and_never_started():
    w, hub, _, _, h = setup()
    snap = {"checks": ["unit"], "plan": {"bundle": {"rev": 1, "layout": "tier3", "spec_path": None, "sha256": "0" * 64, "steps": []}}}
    hub.claims.append(make_reply(run={"runner": "runner-b", "model": "opus", "snapshot": snap}))
    w.claim_once()
    assert [r[2] for r in hub.releases] == ["bundle runs need a step-mode runner, runner-b is commit-watch"]
    assert h.started == [] and not w.push_allowed("01RUN001")


def test_drop_waits_for_runner_cleanup_before_freeing_active():
    import threading

    w, hub, _, clock, _ = setup()
    cleaning = threading.Event()
    allow_cleanup = threading.Event()
    order = []

    class ThreadedHandler(taskworker.RunHandler):
        def __init__(self):
            self._stop = threading.Event()
            self._t = None
            self.started = []

        def start(self, ctx):
            rid = ctx["run_id"]
            self.started.append(rid)
            self._stop.clear()
            if rid == "01RUN001":
                def work():
                    self._stop.wait(5)
                    order.append("cleanup_start")
                    cleaning.set()
                    allow_cleanup.wait(5)
                    order.append("cleanup_done")
                    w.run_finished(rid)

                self._t = threading.Thread(target=work, daemon=True)
                self._t.start()

        def stop(self):
            order.append("stop")
            self._stop.set()

        def kill(self):
            order.append("kill")
            self._stop.set()

        def join(self, timeout=None):
            if self._t is not None:
                self._t.join(timeout)

        def is_alive(self):
            return self._t is not None and self._t.is_alive()

    h = ThreadedHandler()
    w.handler = h
    hub.claims.extend([make_reply(1), make_reply(2)])
    assert w.claim_once() == 0

    clock.t += 60
    hub.beat_replies.append("cancelled")
    dropper = threading.Thread(target=w.supervise_tick, daemon=True)
    dropper.start()
    assert cleaning.wait(2)

    # While cleanup runs, the push gate is already closed, active is still held, and no new run claims.
    assert not w.push_allowed("01RUN001")
    assert w.active is not None and w.active.run_id == "01RUN001"
    assert w.claim_once() == 1
    assert h.started == ["01RUN001"]

    allow_cleanup.set()
    dropper.join(5)
    assert not dropper.is_alive()
    assert w.active is None
    assert order == ["stop", "cleanup_start", "cleanup_done"]
    assert w.claim_once() == 0
    assert h.started == ["01RUN001", "01RUN002"]


def test_drop_escalates_stop_to_kill_if_runner_ignores_stop():
    import threading

    w, hub, _, clock, _ = setup()
    w.stop_join_s = 0.05
    calls = []

    class StubbornHandler(taskworker.RunHandler):
        def __init__(self):
            self._killed = threading.Event()
            self._t = None

        def start(self, ctx):
            self._t = threading.Thread(target=lambda: self._killed.wait(5), daemon=True)
            self._t.start()

        def stop(self):
            calls.append("stop")

        def kill(self):
            calls.append("kill")
            self._killed.set()

        def join(self, timeout=None):
            if self._t is not None:
                self._t.join(timeout)

        def is_alive(self):
            return self._t is not None and self._t.is_alive()

    w.handler = StubbornHandler()
    hub.claims.append(make_reply(1))
    assert w.claim_once() == 0

    clock.t += 60
    hub.beat_replies.append("cancelled")
    w.supervise_tick()
    assert calls == ["stop", "kill"]
    assert not w.handler.is_alive()
    assert w.active is None


def test_drop_fence_with_real_stepmode_joins_cleanup_without_deadlock(tmp_path):
    import threading
    import sandbox as sandbox_mod
    import scrub
    import stepmode

    w, hub, _, clock, _ = setup()
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    cleanup_done = threading.Event()
    step_started = threading.Event()

    class BlockingSandbox(sandbox_mod.Sandbox):
        def __init__(self):
            super().__init__(home_root=str(tmp_path / "home"), run=lambda *a, **k: None, chown=lambda *a: None)
            self.stopped = threading.Event()

        def start(self, env, clone, cmd, **kw):
            step_started.set()
            stopped = self.stopped

            class Proc:
                pid = 55555
                stdout = __import__("io").BytesIO(b"")

                def poll(self):
                    return 0 if stopped.is_set() else None

                def wait(self, timeout=None):
                    stopped.wait(timeout)
                    return -9 if stopped.is_set() else 0

                def kill(self):
                    stopped.set()

            return Proc()

        def terminate(self):
            self.stopped.set()

        def kill(self):
            self.stopped.set()

        def cleanup(self, run_id, clone=None):
            cleanup_entered.set()
            release_cleanup.wait(5)
            super().cleanup(run_id, clone)
            cleanup_done.set()

    sb = BlockingSandbox()
    hub.checkpoint = lambda *a, **kw: None
    hub.finish = lambda *a, **kw: None
    hub.release = lambda *a, **kw: None

    def prepare(ctx):
        clone = str(tmp_path / "clones" / ctx["run_id"])
        os.makedirs(clone, exist_ok=True)
        return {"clone": clone, "sha": "a" * 40, "source": "branch_tip"}

    handler = stepmode.StepMode(
        w.allow, hub, sb, lambda r, n, s: None, "# Contract", "https://hub.example", "http://127.0.0.1:18080",
        str(tmp_path / "clones"), str(tmp_path / "snaps"), prepare=prepare, log_dir=str(tmp_path / "logs"),
        on_done=w.run_finished, sleep=lambda s: None, scrubber=scrub.Scrubber(),
    )
    w.handler = handler
    reply1 = make_reply(1)
    reply1["checkpoints"] = [{"n": 1, "title": "work", "state": "pending", "commit": None}]
    reply1["snapshot"] = {"spec": {"rev": 1, "updated_by": "phone", "text": "x"}, "plan": {"repo_plan": True}, "checks": ["unit"]}
    hub.claims.extend([reply1, make_reply(2)])

    assert w.claim_once() == 0
    assert step_started.wait(5)

    clock.t += taskworker.FENCE_S
    fencer = threading.Thread(target=w.fence_check, daemon=True)
    fencer.start()
    assert cleanup_entered.wait(5)
    assert w.active is not None and w.active.run_id == "01RUN001"
    assert w.claim_once() == 1  # cannot claim 01RUN002 while 01RUN001 is still cleaning up

    release_cleanup.set()
    fencer.join(5)
    assert not fencer.is_alive()
    assert cleanup_done.is_set()
    assert not handler.is_alive()
    assert w.active is None


def test_resolve_split_runner_preserves_step_and_falls_back_deterministically():
    a = allow.load_data(GOOD)
    assert taskworker.resolve_step_runner(
        a, {"runner": "runner-a", "model": "sonnet", "agent": "crew-builder"}
    ) == ("runner-a", "sonnet", "crew-builder", False)
    assert taskworker.resolve_step_runner(
        a, {"runner": "runner-b", "model": "opus", "agent": "foreign"}
    ) == ("plain", None, None, True)

    cw_only_data = copy.deepcopy(GOOD)
    cw_only_data["runners"] = {"runner-b": GOOD["runners"]["runner-b"]}
    cw_only_data["agents"] = {}
    cw_only_data["models"] = {"runner-b": ["opus"]}
    cw_only = allow.load_data(cw_only_data)
    assert taskworker.resolve_step_runner(cw_only, {"runner": "runner-b", "model": "opus"}) == (
        None, None, None, True
    )


def test_recheck_phase_rules_and_split_commit_watch_release():
    a = allow.load_data(GOOD)
    for phase in ("merge_close", "merge_continue"):
        reply = make_reply(run={"phase": phase, "runner": "missing-runner", "agent": "bad", "model": "bad"})
        assert taskworker.recheck(a, reply) is None

    bad_proj = make_reply(run={"phase": "merge_close", "project": "nope"})
    assert taskworker.recheck(a, bad_proj) == "project nope is not in allow.json"

    unknown_phase = make_reply(run={"phase": "future_x", "runner": "missing-runner"})
    assert taskworker.recheck(a, unknown_phase) is None

    split_fallback = make_reply(run={"phase": "split", "runner": "runner-b", "model": "opus", "agent": "foreign"})
    assert taskworker.recheck(a, split_fallback) is None

    split_bad_model = make_reply(run={"phase": "split", "runner": "runner-a", "model": "bad-model"})
    assert taskworker.recheck(a, split_bad_model) == "model bad-model is not listed for runner runner-a"

    cw_only_data = copy.deepcopy(GOOD)
    cw_only_data["runners"] = {"runner-b": GOOD["runners"]["runner-b"]}
    cw_only_data["agents"] = {}
    cw_only_data["models"] = {"runner-b": ["opus"]}
    w, hub, _, _, h = setup(data=cw_only_data)
    hub.claims.append(make_reply(run={"phase": "split", "runner": "runner-b", "model": "opus"}))
    assert w.claim_once() == 0
    assert [r[2] for r in hub.releases] == ["split needs a step-mode runner; none in allow.json"]
    assert h.started == []



def test_recheck_plan_phase_falls_back_to_step_runner():
    a = allow.load_data(GOOD)
    fallback = make_reply(run={"phase": "plan", "runner": "runner-b", "model": "opus", "agent": "foreign"})
    assert taskworker.recheck(a, fallback) is None
    ok = make_reply(run={"phase": "plan", "runner": "runner-a", "model": "sonnet"})
    assert taskworker.recheck(a, ok) is None

    no_step = copy.deepcopy(GOOD)
    no_step["runners"] = {"runner-b": GOOD["runners"]["runner-b"]}
    no_step["agents"] = {}
    no_step["models"] = {"runner-b": ["opus"]}
    reason = taskworker.recheck(allow.load_data(no_step), fallback)
    assert reason is not None and "step-mode runner" in reason


def test_recheck_plan_phase_releases_foreign_agent_or_model():
    a = allow.load_data(GOOD)
    bad_model = make_reply(run={"phase": "plan", "runner": "runner-a", "model": "bad-model"})
    assert taskworker.recheck(a, bad_model) == "model bad-model is not listed for runner runner-a"
    bad_agent = make_reply(run={"phase": "plan", "runner": "runner-a", "model": "sonnet", "agent": "ghost"})
    assert taskworker.recheck(a, bad_agent) == "agent ghost is not listed for runner runner-a"


@pytest.mark.parametrize("phase", ["run", "plan", "split"])
@pytest.mark.parametrize("key", ["spec_branch", "base_branch"])
@pytest.mark.parametrize("bad", ["main", "master", "HEAD", "impl/x", "a..b"])
def test_recheck_releases_reserved_branches(phase, key, bad):
    a = allow.load_data(GOOD)
    snap = {"checks": ["unit"], key: bad}
    reply = make_reply(run={"phase": phase, "runner": "runner-a", "model": "sonnet", "snapshot": snap})
    reason = taskworker.recheck(a, reply)
    assert reason is not None and key in reason


def test_recheck_releases_plan_gen_branch_and_custom_base():
    a = allow.load_data(GOOD)
    snap = {"checks": ["unit"], "plan_gen": {"spec_branch": "main"}}
    reply = make_reply(run={"phase": "plan", "runner": "runner-a", "model": "sonnet", "snapshot": snap})
    assert "plan_gen.spec_branch" in taskworker.recheck(a, reply)

    data = copy.deepcopy(GOOD)
    data["projects"]["proj"]["base_branch"] = "develop"
    a = allow.load_data(data)
    snap = {"checks": ["unit"], "spec_branch": "develop"}
    reply = make_reply(run={"phase": "run", "runner": "runner-a", "model": "sonnet", "snapshot": snap})
    assert "spec_branch" in taskworker.recheck(a, reply)
    snap = {"checks": ["unit"], "spec_branch": "feat/x", "plan_gen": {"spec_branch": "feat/x"}}
    for phase in ("run", "plan", "split"):
        reply = make_reply(run={"phase": phase, "runner": "runner-a", "model": "sonnet", "snapshot": snap})
        assert taskworker.recheck(a, reply) is None


def test_claim_boot_flag_sent_until_first_claim_succeeds():
    w, hub, _, _, _ = setup()
    hub.claims.append(hubapi.HubError(0, "URLError"))
    hub.claims.append({"run": None, "reason": "none"})
    hub.claims.append(make_reply(1))

    assert w.claim_once() == taskworker.IDLE_POLL_S
    assert w.claim_once() == taskworker.IDLE_POLL_S
    assert w.claim_once() == 0

    assert hub.claim_bodies[0].get("boot") is True
    assert hub.claim_bodies[1].get("boot") is True
    assert "boot" not in hub.claim_bodies[2]


def test_claim_boot_flag_cleared_after_first_run_claim_and_kept_across_readiness_skip():
    host = BadHost()
    w, hub, _, _, _ = setup(dev=False, host=host)
    assert w.claim_once() == taskworker.READY_RETRY_S
    assert hub.claim_bodies == []

    w.host = GoodHost()
    hub.claims.append(make_reply(1))
    assert w.claim_once() == 0
    w.run_finished("01RUN001")
    hub.claims.append(make_reply(2))
    assert w.claim_once() == 0

    assert hub.claim_bodies[0].get("boot") is True
    assert "boot" not in hub.claim_bodies[1]
