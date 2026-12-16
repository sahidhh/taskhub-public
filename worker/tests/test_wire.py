import io
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import allow as allow_mod  # noqa: E402
import plan as plan_mod  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import stepmode  # noqa: E402
import taskworker  # noqa: E402
import wire  # noqa: E402
from test_allow import GOOD  # noqa: E402


class FakeProc:
    def __init__(self, code=0, data=b""):
        self.stdout = io.BytesIO(data)
        self._code = code

    def wait(self, timeout=None):
        return self._code


class FakeSandbox(sandbox_mod.Sandbox):
    def __init__(self, home_root, code=0, codes=None):
        super().__init__(home_root=home_root, run=lambda *a, **k: None, chown=lambda *a: None)
        self.starts = []
        self._code = code
        self._codes = list(codes) if codes is not None else None

    def start(self, env, clone, cmd, **kw):
        self.starts.append((dict(env), clone, list(cmd)))
        code = self._codes.pop(0) if self._codes else self._code
        return FakeProc(code, b"bundle error\n" if code else b"")


class FakeWorker:
    def __init__(self):
        self.active = None
        self.finished = []

    def push_allowed(self, run_id):
        return True

    def run_finished(self, run_id):
        self.finished.append(run_id)


def test_build_returns_stepmode_with_on_steps_done_and_get_ctx(tmp_path):
    allow = allow_mod.load_data(GOOD)
    worker = FakeWorker()
    sb = FakeSandbox(str(tmp_path / "home"))
    hub = stepmode.StepHub("https://hub.example", "tok")
    handler = wire.build(
        allow,
        hub,
        worker,
        sb,
        "https://hub.example",
        "http://127.0.0.1:18080",
        "# Contract",
        clone_root=str(tmp_path / "clones"),
        snapshot_root=str(tmp_path / "snaps"),
        bundle_root=str(tmp_path / "bundles"),
        log_dir=str(tmp_path / "log"),
    )
    assert isinstance(handler, wire.PhaseDispatcher)
    plan_h = handler.plan_handler
    assert isinstance(plan_h, plan_mod.PlanHandler)
    assert plan_h.hub is hub and plan_h.sandbox is sb and plan_h.on_done == worker.run_finished
    assert plan_h.scrubber is handler.split_handler.scrubber
    assert (plan_h.clone_root, plan_h.snapshot_root, plan_h.log_dir) == (
        str(tmp_path / "clones"), str(tmp_path / "snaps"), str(tmp_path / "log"))
    step_h = handler.step_handler
    assert isinstance(step_h, stepmode.StepMode)
    assert step_h.on_steps_done is not step_h._finish_review
    assert callable(step_h.on_steps_done)
    assert step_h.on_done == worker.run_finished

    get_ctx = step_h.push_step.__self__.get_ctx
    with pytest.raises(RuntimeError):
        get_ctx("01RUN0001")
    ctx = {"run_id": "01RUN0001", "epoch": 2, "run": {"id": "01RUN0001"}}
    worker.active = taskworker.Active(ctx, 100.0)
    assert get_ctx("01RUN0001") is ctx
    with pytest.raises(RuntimeError):
        get_ctx("01OTHER")


def test_make_bundle_fn_builds_exact_argv_and_raises_on_failure(tmp_path):
    sb = FakeSandbox(str(tmp_path / "home"), code=0)
    clone_root = str(tmp_path / "clones")
    bundle_root = str(tmp_path / "bundles")
    bundle_fn = wire.make_bundle_fn(sb, clone_root, bundle_root)

    base = "a" * 40
    sha = "b" * 40
    run_row = {"id": "01WIRE001"}
    path = bundle_fn(run_row, 2, sha, base)

    expected_path = os.path.join(bundle_root, "01WIRE001-2.bundle")
    assert path == expected_path
    assert len(sb.starts) == 2
    expected_env = {
        "HOME": sb.home_path("01WIRE001"),
        "PATH": sandbox_mod.RUN_PATH,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    expected_clone = os.path.join(clone_root, "01WIRE001")
    env, clone, argv = sb.starts[0]
    assert env == expected_env
    assert clone == expected_clone
    assert argv == [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "bundle",
        "create",
        expected_path,
        "refs/heads/taskhub",
        "^" + base,
    ]
    chmod_env, chmod_clone, chmod_argv = sb.starts[1]
    assert chmod_env == expected_env
    assert chmod_clone == expected_clone
    assert chmod_argv == ["chmod", "0644", expected_path]

    bad_sb = FakeSandbox(str(tmp_path / "home2"), code=1)
    bad_fn = wire.make_bundle_fn(bad_sb, clone_root, bundle_root)
    with pytest.raises(RuntimeError, match="exit 1"):
        bad_fn(run_row, 1, sha, base)
    assert len(bad_sb.starts) == 1

    chmod_fail_sb = FakeSandbox(str(tmp_path / "home3"), codes=[0, 1])
    chmod_fail_fn = wire.make_bundle_fn(chmod_fail_sb, clone_root, bundle_root)
    with pytest.raises(RuntimeError, match=r"^bundle chmod failed$"):
        chmod_fail_fn(run_row, 1, sha, base)
    assert len(chmod_fail_sb.starts) == 2


def test_child_env_holds_both_name_sets(tmp_path):
    sb = sandbox_mod.Sandbox(home_root=str(tmp_path / "home"), run=lambda *a, **k: None, chown=lambda *a: None)
    env = sb.child_env(
        "01RUN0001",
        "/home/user",
        "run-tok-1",
        "https://hub.example",
        "/clones/r1",
        "/snaps/r1",
        "http://127.0.0.1:18080",
        epoch=4,
    )
    assert env["TASKHUB_RUN_ID"] == "01RUN0001"
    assert env["TASKHUB_RUN"] == "01RUN0001"
    assert env["TASKHUB_RUN_TOKEN"] == "run-tok-1"
    assert env["TASKHUB_TOKEN"] == "run-tok-1"
    assert env["TASKHUB_EPOCH"] == "4"
    assert env["TASKHUB_URL"] == "https://hub.example"
    assert env["TASKHUB_CLONE"] == "/clones/r1"
    assert env["TASKHUB_SNAPSHOT"] == "/snaps/r1"
    assert env["TASKHUB_LLM_URL"] == "http://127.0.0.1:18080"


def test_main_wires_handler_with_llm_url(tmp_path, monkeypatch):
    allow_path = tmp_path / "allow.json"
    allow_path.write_text(json.dumps(GOOD), encoding="utf-8")
    tok_path = tmp_path / "token"
    tok_path.write_text("worker-tok\n", encoding="utf-8")
    seen = []

    def fake_run_forever(self):
        seen.append(self)

    monkeypatch.setattr(taskworker.Worker, "run_forever", fake_run_forever)
    code = taskworker.main([
        "--dev",
        "--allow", str(allow_path),
        "--token-file", str(tok_path),
        "--url", "https://hub.example",
        "--llm-url", "http://127.0.0.1:18080",
    ])
    assert code == 0
    assert len(seen) == 1
    worker = seen[0]
    assert isinstance(worker.handler, wire.PhaseDispatcher)
    assert isinstance(worker.handler.step_handler, stepmode.StepMode)
    assert worker.handler.step_handler.llm_url == "http://127.0.0.1:18080"
    assert isinstance(worker.hub, stepmode.StepHub)


def test_wire_and_stepmode_default_prepare_passes_sandbox_remove_tree(tmp_path, monkeypatch):
    allow = allow_mod.load_data(GOOD)
    worker = FakeWorker()
    sb = FakeSandbox(str(tmp_path / "home"))
    hub = stepmode.StepHub("https://hub.example", "tok")
    seen = []

    def fake_prepare(a, ctx, h, dest_root, user="taskrun", **kw):
        seen.append(kw.get("remove_tree"))
        return {"clone": str(tmp_path / "clones" / ctx["run_id"]), "sha": "a" * 40, "source": "branch_tip"}

    monkeypatch.setattr(wire.gitflow, "prepare_attempt", fake_prepare)
    handler = wire.build(
        allow, hub, worker, sb, "https://hub.example", "http://127.0.0.1:18080", "# Contract",
        clone_root=str(tmp_path / "clones"), snapshot_root=str(tmp_path / "snaps"),
        bundle_root=str(tmp_path / "bundles"), log_dir=str(tmp_path / "log"),
    )
    handler.step_handler.prepare({"run_id": "01WIRE001", "epoch": 1, "run": {"id": "01WIRE001"}})
    sm = stepmode.StepMode(
        allow, hub, sb, lambda r, n, s: None, "# Contract", "https://hub.example", "http://127.0.0.1:18080",
        str(tmp_path / "clones"), str(tmp_path / "snaps"), scrubber=stepmode.scrub.Scrubber(),
    )
    sm.prepare({"run_id": "01WIRE002", "epoch": 1, "run": {"id": "01WIRE002"}})
    assert seen == [sb.remove_tree, sb.remove_tree]


def test_phase_dispatcher_routes_forwards_and_refuses_unknown_phase():
    class SpyHandler(taskworker.RunHandler):
        def __init__(self, name):
            self.name = name
            self.started, self.stopped, self.killed, self.joined = [], 0, 0, []
            self.alive = False

        def start(self, ctx):
            self.started.append(ctx["run_id"])
            self.alive = True

        def stop(self):
            self.stopped += 1

        def kill(self):
            self.killed += 1

        def join(self, timeout=None):
            self.joined.append(timeout)

        def is_alive(self):
            return self.alive

    class SpyHub:
        def __init__(self):
            self.finishes = []

        def finish(self, run_id, epoch, worker, result, reason=None, log_tail=None, branch=None):
            self.finishes.append((run_id, epoch, worker, result, reason, branch))

    step_h, merge_h, split_h, plan_h = SpyHandler("step"), SpyHandler("merge"), SpyHandler("split"), SpyHandler("plan")
    hub = SpyHub()
    done = []
    disp = wire.PhaseDispatcher(step_h, merge_h, split_h, plan_h, hub=hub, worker_name="box", on_done=done.append)

    disp.start({"run_id": "R1", "epoch": 1, "run": {"id": "R1"}})
    assert step_h.started == ["R1"]
    assert disp.is_alive() is True
    disp.stop()
    disp.kill()
    disp.join(2.5)
    assert (step_h.stopped, step_h.killed, step_h.joined) == (1, 1, [2.5])

    disp.start({"run_id": "R2", "epoch": 1, "run": {"id": "R2", "phase": "merge_close"}})
    disp.start({"run_id": "R3", "epoch": 1, "run": {"id": "R3", "phase": "merge_continue"}})
    assert merge_h.started == ["R2", "R3"]

    disp.start({"run_id": "R4", "epoch": 1, "run": {"id": "R4", "phase": "split"}})
    assert split_h.started == ["R4"]
    disp.stop()
    assert split_h.stopped == 1

    disp.start({"run_id": "R6", "epoch": 1, "run": {"id": "R6", "phase": "plan"}})
    assert plan_h.started == ["R6"] and split_h.started == ["R4"]
    assert disp.is_alive() is True
    disp.stop()
    disp.kill()
    disp.join(1.5)
    assert (plan_h.stopped, plan_h.killed, plan_h.joined) == (1, 1, [1.5])
    assert hub.finishes == []

    disp.start({"run_id": "R5", "epoch": 3, "run": {"id": "R5", "phase": "future_x", "branch": "impl/r5"}})
    assert hub.finishes == [("R5", 3, "box", "review", "unsupported run phase: future_x", "impl/r5")]
    assert done == ["R5"]

