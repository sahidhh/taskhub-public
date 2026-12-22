"""Tests for worker.split SplitHandler and stepmode.fetch_bundle_files."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import allow as allow_mod  # noqa: E402
import bundle as bundle_mod  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import scrub  # noqa: E402
import split as split_mod  # noqa: E402
import stepmode  # noqa: E402
import taskworker  # noqa: E402
from test_allow import GOOD  # noqa: E402


class FakeDone:
    def __init__(self, data=b"", code=0):
        self.stdout = io.BytesIO(data)
        self._code = code
        self.returncode = code

    def poll(self):
        return self._code

    def wait(self, timeout=None):
        return self._code

    def kill(self):
        pass


class FakeSandbox(sandbox_mod.Sandbox):
    def __init__(self, tmp_path, *, split_json=None, read_rc=0, runner_rc=0, runner_out=b"ok\n", runner_hang=False):
        super().__init__(home_root=str(tmp_path / "home"), run=lambda *a, **k: None, chown=lambda *a: None)
        self.started = []
        self.kills = 0
        self.terms = 0
        self.cleanups = []
        self.split_json = split_json
        self.read_rc = read_rc
        self.runner_rc = runner_rc
        self.runner_out = runner_out
        self.runner_hang = runner_hang

    def start(self, env, clone, cmd, **kw):
        self.started.append((dict(env), clone, list(cmd), dict(kw)))
        if cmd[:2] == ["/bin/sh", "-c"] and len(cmd) == 3 and cmd[2] == split_mod.SPLIT_READ_SCRIPT:
            if self.read_rc != 0:
                return FakeDone(b"", self.read_rc)
            raw = self.split_json if isinstance(self.split_json, bytes) else (self.split_json or "").encode("utf-8")
            return FakeDone(raw[:65537], 0)
        if self.runner_hang:
            class HangProc:
                stdout = io.BytesIO(b"")
                returncode = None
                def poll(self): return None
                def wait(self, timeout=None):
                    if timeout is not None:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    self.returncode = -9
                    return -9
                def kill(self): self.returncode = -9
            return HangProc()
        return FakeDone(self.runner_out, self.runner_rc)

    def terminate(self):
        self.terms += 1

    def kill(self):
        self.kills += 1

    def cleanup(self, run_id, clone_path):
        self.cleanups.append((run_id, clone_path))
        super().cleanup(run_id, clone_path)


class FakeHub:
    def __init__(self, bundle_reply=None, bundle_err=None, beat_state="running", apply_err=None):
        self.bundle_reply = bundle_reply
        self.bundle_err = bundle_err
        self.beat_state = beat_state
        self.apply_err = apply_err
        self.finishes = []
        self.applied = []
        self.beats = 0

    def bundle(self, run_id, epoch, worker):
        if self.bundle_err is not None:
            raise self.bundle_err
        return self.bundle_reply

    def beat(self, run_id, epoch, worker):
        self.beats += 1
        return self.beat_state

    def apply_split(self, run_id, epoch, worker, files=None, plan_text=None):
        if self.apply_err is not None:
            raise self.apply_err
        self.applied.append({"run_id": run_id, "epoch": epoch, "worker": worker, "files": files, "plan_text": plan_text})
        return {"state": "queued", "phase": "run", "rev": 2, "checkpoints": []}

    def finish(self, run_id, epoch, worker, result, reason=None, log_tail=None, branch=None):
        self.finishes.append({"result": result, "reason": reason, "log_tail": log_tail, "branch": branch})


class FakeNtfy:
    def __init__(self):
        self.sent = []

    def send(self, title, body):
        self.sent.append((title, body))
        return True


def _make_allow(tmp_path, bare, *, auth="oauth-env", token_file=None):
    data = json.loads(json.dumps(GOOD))
    data["projects"]["proj"]["path"] = str(bare)
    data["projects"]["proj"]["repo"] = str(bare)
    data["runners"]["runner-a"]["auth"] = auth
    if token_file is not None:
        data["runners"]["runner-a"]["token_file"] = str(token_file)
    return allow_mod.load_data(data)


def _init_bare_repo(tmp_path, *, empty=False, with_diff_ref=None):
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    if empty:
        return bare, None
    work = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "seed"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "seed@example.com"], check=True)
    (work / "docs").mkdir()
    (work / "docs" / "spec.md").write_text("# Spec\n", encoding="utf-8")
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    base_sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    if with_diff_ref:
        run_id, secret_name = with_diff_ref
        (work / "README.md").write_text("hello\nchanged\n", encoding="utf-8")
        (work / secret_name).write_text("data\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "wip"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "origin", f"HEAD:refs/taskhub/{run_id}/2"], check=True, capture_output=True)
    return bare, base_sha


def test_resolve_step_runner():
    allow = allow_mod.load_data(GOOD)

    assert taskworker.resolve_step_runner(allow, {"runner": "plain", "model": "m1", "agent": "a1"}) == ("plain", "m1", "a1", False)
    assert taskworker.resolve_step_runner(allow, {"runner": "runner-b", "model": "opus", "agent": "other"}) == ("plain", None, None, True)

    no_step = json.loads(json.dumps(GOOD))
    no_step["runners"] = {"runner-b": GOOD["runners"]["runner-b"]}
    no_step["agents"] = {}
    no_step["models"] = {"runner-b": ["opus"]}
    assert taskworker.resolve_step_runner(allow_mod.load_data(no_step), {"runner": "runner-b"}) == (None, None, None, True)


def test_split_handler_tier3_happy_path_with_numstat_and_oauth(tmp_path):
    secret = "sk-ant-oat01-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    secret_file_frag = "secretfile-" + secret[15:30]
    tok_file = tmp_path / "oauth.tok"
    tok_file.write_text(secret + "\n", encoding="utf-8")
    tok_file.chmod(0o600)  # read_key refuses a file that others can read

    bare, base_sha = _init_bare_repo(tmp_path, with_diff_ref=("run1", secret_file_frag))
    allow = _make_allow(tmp_path, bare, auth="oauth-env", token_file=tok_file)

    b_files = [
        {"name": "PLAN.md", "text": "# Plan\nSpec: docs/spec.md\n\n- S1 - done (T001)\n- S2 - big step (T002) gate: G3\n"},
        {"name": "tasks/T001-done.md", "text": "---\nid: T001\n---\n# T001\n"},
        {"name": "tasks/T002-big.md", "text": "---\nid: T002\ngate: G3\n---\n# T002\n"},
    ]
    hub = FakeHub(bundle_reply={"files": b_files})
    parts_payload = json.dumps({"parts": [{"title": "Part A (T999) gate: G4", "body": "Do A"}, {"title": "Part B", "body": "Do B"}]})
    sb = FakeSandbox(tmp_path, split_json=parts_payload)
    scrubber = scrub.Scrubber()
    scrubber.add(secret)
    done_ids = []

    handler = split_mod.SplitHandler(
        allow, hub, sb, "# Contract", "http://127.0.0.1:8080",
        clone_root=str(tmp_path / "clones"), snapshot_root=str(tmp_path / "snaps"),
        on_done=done_ids.append, scrubber=scrubber, chown=lambda *a: None,
    )
    ctx = {
        "run_id": "run1",
        "epoch": 3,
        "token": "run-tok",
        "run": {"id": "run1", "project": "proj", "runner": "runner-a", "model": None, "agent": None, "phase": "split", "base_sha": base_sha},
        "checkpoints": [{"n": 1, "title": "done", "state": "completed", "commit": base_sha}, {"n": 2, "title": "big step", "state": "failed"}],
        "snapshot": {
            "split": {"step_n": 2, "hint": "split into two"},
            "plan": {"bundle": {"layout": "tier3", "rev": 1, "spec_path": "docs/spec.md", "sha256": bundle_mod.sha256_of(b_files), "steps": []}},
        },
    }
    handler.start(ctx)
    handler.join(timeout=10)

    assert done_ids == ["run1"]
    assert hub.finishes == []
    assert len(hub.applied) == 1
    applied = hub.applied[0]
    assert applied["plan_text"] is None
    parsed = bundle_mod.parse_bundle("tier3", applied["files"], spec_path="docs/spec.md")
    assert parsed["errors"] == []
    assert [s["title"] for s in parsed["manifest"]["steps"]] == ["done", "Part A", "Part B"]
    assert parsed["manifest"]["steps"][1]["gate"] == "G3"

    # Verify runner invocation env had no hub token/url, and secret was registered before spawn
    runner_call = next(c for c in sb.started if c[2][0] != "/bin/sh")
    env, _, argv, kw = runner_call
    assert "TASKHUB_RUN_TOKEN" not in env and "TASKHUB_TOKEN" not in env and "TASKHUB_URL" not in env
    assert "TASKHUB_LLM_URL" not in env
    assert kw["secret"] == secret and kw["secret_name"] == "CLAUDE_CODE_OAUTH_TOKEN"
    assert "--model" not in argv and "--agent" not in argv
    assert not (tmp_path / "snaps" / "run1").exists()


def test_split_handler_unborn_repo_and_legacy_plan(tmp_path):
    bare, _ = _init_bare_repo(tmp_path, empty=True)
    allow = _make_allow(tmp_path, bare, auth="forwarder")
    hub = FakeHub()
    sb = FakeSandbox(tmp_path, split_json=json.dumps({"parts": [{"title": "First half"}, {"title": "Second half"}]}))
    handler = split_mod.SplitHandler(
        allow, hub, sb, "# Contract", "http://127.0.0.1:8080",
        clone_root=str(tmp_path / "clones"), snapshot_root=str(tmp_path / "snaps"),
        scrubber=scrub.Scrubber(), chown=lambda *a: None,
    )
    ctx = {
        "run_id": "run2",
        "epoch": 1,
        "run": {"id": "run2", "project": "proj", "runner": "runner-a", "model": "sonnet", "phase": "split"},
        "checkpoints": [{"n": 1, "title": "only", "state": "pending"}],
        "snapshot": {
            "split": {"step_n": 1, "hint": None},
            "plan": {"rev": 1, "text": "# Plan\n\n- S1 - only\n"},
            "spec": {"text": "# Spec\n"},
        },
    }
    handler.start(ctx)
    handler.join(timeout=10)
    assert hub.finishes == []
    assert len(hub.applied) == 1
    assert hub.applied[0]["files"] is None
    assert [s["title"] for s in bundle_mod.parse_plan(hub.applied[0]["plan_text"])["steps"]] == ["First half", "Second half"]


@pytest.mark.parametrize("case", [
    "missing_split_json",
    "symlink_split_json",
    "oversize_split_json",
    "bundle_purged",
    "secret_in_parts",
    "runner_timeout",
    "apply_422",
    "apply_stale_epoch",
])
def test_split_handler_negative_cases(tmp_path, case):
    bare, base_sha = _init_bare_repo(tmp_path)
    allow = _make_allow(tmp_path, bare, auth="forwarder")
    ntfy = FakeNtfy()
    scrubber = scrub.Scrubber(["super-secret-value-123456"])
    b_files = [{"name": "PLAN.md", "text": "- S1 - step one (T001)\n"}, {"name": "tasks/T001-one.md", "text": "---\nid: T001\n---\n# T001\n"}]
    bundle_reply = {"files": b_files}
    bundle_err = None
    apply_err = None
    split_json = json.dumps({"parts": [{"title": "A"}, {"title": "B"}]})
    read_rc = 0
    runner_hang = False
    clock_vals = iter([0.0, 0.0, 100.0])

    if case == "missing_split_json":
        read_rc = 2
    elif case == "symlink_split_json":
        read_rc = 3
    elif case == "oversize_split_json":
        split_json = "x" * 65537
    elif case == "bundle_purged":
        bundle_err = hubapi.HubError(404, '{"error":"not_found"}')
    elif case == "secret_in_parts":
        split_json = json.dumps({"parts": [{"title": "A"}, {"title": "B secret-value-123456"}]})
    elif case == "runner_timeout":
        runner_hang = True
    elif case == "apply_422":
        apply_err = hubapi.HubError(422, '{"error":"rejected","message":"bad"}')
    elif case == "apply_stale_epoch":
        apply_err = hubapi.HubError(409, '{"error":"stale_epoch"}')

    hub = FakeHub(bundle_reply=bundle_reply, bundle_err=bundle_err, apply_err=apply_err)
    sb = FakeSandbox(tmp_path, split_json=split_json, read_rc=read_rc, runner_hang=runner_hang)
    done = []
    handler = split_mod.SplitHandler(
        allow, hub, sb, "# Contract", "http://127.0.0.1:8080",
        clone_root=str(tmp_path / "clones"), snapshot_root=str(tmp_path / "snaps"),
        on_done=done.append, scrubber=scrubber, ntfy=ntfy,
        clock=(lambda: next(clock_vals, 100.0)) if runner_hang else (lambda: 0.0),
        chown=lambda *a: None,
    )
    ctx = {
        "run_id": f"r-{case}",
        "epoch": 2,
        "timeout_min": 1,
        "run": {"id": f"r-{case}", "project": "proj", "runner": "runner-a", "phase": "split", "base_sha": base_sha},
        "checkpoints": [{"n": 1, "title": "step one", "state": "failed"}],
        "snapshot": {
            "split": {"step_n": 1},
            "plan": {"bundle": {"layout": "tier3", "rev": 1, "spec_path": "docs/spec.md", "sha256": bundle_mod.sha256_of(b_files), "steps": []}},
        },
    }
    handler.start(ctx)
    handler.join(timeout=10)

    assert done == [f"r-{case}"]
    assert sb.cleanups and sb.cleanups[0][0] == f"r-{case}"
    if case == "apply_stale_epoch":
        assert hub.finishes == []
    else:
        assert len(hub.finishes) == 1
        assert hub.finishes[0]["result"] == "review"
        if case == "secret_in_parts":
            assert hub.finishes[0]["reason"] == stepmode.LEAK_REASON
            assert hub.finishes[0]["log_tail"] is None
            assert ntfy.sent


def test_split_clones_snapshot_base_branch_tip(tmp_path, monkeypatch):
    bare, main_sha = _init_bare_repo(tmp_path)
    work = tmp_path / "seed"
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat/x"], check=True, capture_output=True)
    (work / "f.txt").write_text("feat\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "feat"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "feat/x"], check=True, capture_output=True)
    feat_sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    allow = _make_allow(tmp_path, bare)
    cloned = []

    def fake_clone(bare_path, sha, dest, *a, **kw):
        cloned.append(sha)
        os.makedirs(dest, exist_ok=True)

    monkeypatch.setattr(gitflow, "make_clone", fake_clone)
    hub = FakeHub(bundle_reply={"files": []})
    done_ids = []
    handler = split_mod.SplitHandler(
        allow, hub, FakeSandbox(tmp_path), "# Contract", "http://127.0.0.1:8080",
        clone_root=str(tmp_path / "clones"), snapshot_root=str(tmp_path / "snaps"),
        on_done=done_ids.append, scrubber=scrub.Scrubber(), chown=lambda *a: None,
    )
    ctx = {
        "run_id": "run1", "epoch": 3, "token": "run-tok",
        "run": {"id": "run1", "project": "proj", "runner": "runner-a", "model": None, "agent": None, "phase": "split", "base_sha": None},
        "checkpoints": [{"n": 1, "title": "big step", "state": "failed"}],
        "snapshot": {"split": {"step_n": 1, "hint": ""}, "base_branch": "feat/x", "plan": {"bundle": {"layout": "tier3", "rev": 1, "spec_path": "docs/spec.md", "sha256": "x", "steps": []}}},
    }
    handler.start(ctx)
    handler.join(timeout=10)
    assert cloned[0] == feat_sha != main_sha
