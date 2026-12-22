"""Tests for worker.plan PlanHandler: git/spec resolution, LLM run, apply-plan, meta.json."""
import contextlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import bundle as bundle_mod  # noqa: E402
import hubapi  # noqa: E402
import phasebase  # noqa: E402
import plan as plan_mod  # noqa: E402
import push as push_mod  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
from test_split import FakeDone, FakeNtfy, _make_allow  # noqa: E402

FIXTURES = Path(HERE) / "fixtures" / "plan"
LAYOUTS = Path(HERE).parent / "layouts"
SPEC = "docs/features/url-shortener/spec.md"
BRANCH = "feat/x"


class PlanSandbox(sandbox_mod.Sandbox):
    def __init__(self, tmp_path, *, plan_json=b"", read_rc=0, state=None):
        super().__init__(home_root=str(tmp_path / "home"), run=lambda *a, **k: None, chown=lambda *a: None)
        self.started = []
        self.snapshots = []
        self.plan_json = plan_json
        self.read_rc = read_rc
        self.state = state if state is not None else {}
        self.held_at_start = []

    def make_snapshot_dir(self, path, files):
        self.snapshots.append(dict(files))

    def start(self, env, clone, cmd, **kw):
        self.started.append((dict(env), clone, list(cmd), dict(kw)))
        self.held_at_start.append(self.state.get("held"))
        if cmd[:2] == ["/bin/sh", "-c"] and cmd[2] == plan_mod.PLAN_READ_SCRIPT:
            return FakeDone(b"" if self.read_rc else self.plan_json[:plan_mod.PLAN_JSON_MAX_BYTES + 1], self.read_rc)
        return FakeDone(b"ok\n", 0)

    def terminate(self):
        pass

    def kill(self):
        pass


class PlanHub:
    def __init__(self):
        self.finishes, self.applied, self.events, self.releases = [], [], [], []

    def release(self, run_id, epoch, reason, worker):
        self.releases.append(reason)

    def beat(self, run_id, epoch, worker):
        return "running"

    def worker_event(self, run_id, epoch, worker, kind, text):
        self.events.append((kind, text))

    def apply_plan(self, run_id, epoch, worker, layout, spec_path, files):
        self.applied.append({"layout": layout, "spec_path": spec_path, "files": files})
        return {"state": "done"}

    def finish(self, run_id, epoch, worker, result, reason=None, log_tail=None, branch=None):
        self.finishes.append({"result": result, "reason": reason, "log_tail": log_tail})


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(tmp_path, branch_files, *, symlink=None):
    """Bare repo with main (README) and BRANCH carrying branch_files. Return (bare, seed dir, branch tip)."""
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    work = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "seed")
    _git(work, "config", "user.email", "seed@example.com")
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", BRANCH)
    for name, text in branch_files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(work, "add", "-A")
    if symlink:
        link_blob = subprocess.run(["git", "-C", str(work), "hash-object", "-w", "--stdin"], input="target.md", check=True,
                                   capture_output=True, text=True).stdout.strip()
        _git(work, "update-index", "--add", "--cacheinfo", f"120000,{link_blob},{symlink}")
    _git(work, "commit", "--allow-empty", "-m", "spec")
    _git(work, "push", "origin", BRANCH)
    return bare, work, _git(work, "rev-parse", "HEAD")


def _handler(tmp_path, bare, work, sb, hub, *, layouts_dir=None, scrubber=None, ntfy=None, auth="forwarder", token_file=None):
    allow = _make_allow(tmp_path, bare, auth=auth, token_file=token_file)
    done = []
    handler = plan_mod.PlanHandler(
        allow, hub, sb, "http://127.0.0.1:8080",
        clone_root=str(tmp_path / "clones"), snapshot_root=str(tmp_path / "snaps"), log_dir=str(tmp_path / "log"),
        on_done=done.append, scrubber=scrubber, ntfy=ntfy, chown=lambda *a: None,
        layouts_dir=str(layouts_dir or LAYOUTS), worker_root=str(work),
    )
    handler.done = done
    return handler


def _ctx(tier="tier3", spec_path=None, branch=BRANCH, hint=None, run_id="run1", epoch=2):
    return {
        "run_id": run_id, "epoch": epoch,
        "run": {"id": run_id, "project": "proj", "runner": "runner-a", "model": None, "agent": None, "phase": "plan"},
        "checkpoints": [],
        "snapshot": {"plan_gen": {"tier": tier, "spec_branch": branch, "spec_path": spec_path, "base_rev": 0, "hint": hint},
                     "checks": []},
    }


def _run(handler, ctx):
    handler.start(ctx)
    handler.join(timeout=20)
    assert handler.done == [ctx["run_id"]]


def _meta(tmp_path, run_id="run1", epoch=2):
    return json.loads((tmp_path / "log" / run_id / f"e{epoch}" / "meta.json").read_text(encoding="utf-8"))


SPEC_FILES = {SPEC: "# Spec\n"}


@pytest.mark.parametrize("tier", ["tier3", "tier2"])
def test_happy_path_applies_fixture_bundle_tokenless_and_pushless(tmp_path, tier, monkeypatch):
    secret = "sk-ant-oat01-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    tok = tmp_path / "oauth.tok"
    tok.write_text(secret + "\n", encoding="utf-8")
    tok.chmod(0o600)  # read_key refuses a file that others can read
    bare, work, tip = _init_repo(tmp_path, SPEC_FILES)
    state = {}
    real_lock = push_mod.bare_lock

    @contextlib.contextmanager
    def tracking_lock(*a, **k):
        with real_lock(*a, **k):
            state["held"] = True
            try:
                yield
            finally:
                state["held"] = False

    monkeypatch.setattr(push_mod, "bare_lock", tracking_lock)

    def no_pusher(*a, **k):
        raise AssertionError("Pusher built")

    monkeypatch.setattr(push_mod, "Pusher", no_pusher)
    sb = PlanSandbox(tmp_path, plan_json=(FIXTURES / f"llm-{tier}-sonnet.json").read_bytes(), state=state)
    hub = PlanHub()
    handler = _handler(tmp_path, bare, work, sb, hub, auth="oauth-env", token_file=tok)

    _run(handler, _ctx(tier=tier))

    assert hub.finishes == []
    assert len(hub.applied) == 1
    applied = hub.applied[0]
    assert applied["layout"] == tier and applied["spec_path"] == SPEC
    assert bundle_mod.parse_bundle(tier, applied["files"], spec_path=SPEC)["errors"] == []
    if tier == "tier2":
        assert not any(f["name"] == "spec.md" or f["name"].endswith("/spec.md") for f in applied["files"])

    runner_call = next(c for c in sb.started if c[2][0] != "/bin/sh")
    env, _, _, kw = runner_call
    assert not {"TASKHUB_RUN_TOKEN", "TASKHUB_TOKEN", "TASKHUB_URL", "TASKHUB_LLM_URL"} & set(env)
    assert kw["secret"] == secret
    assert not any("push" in c[2] for c in sb.started)
    assert all(h is False for h in sb.held_at_start)

    meta = _meta(tmp_path)
    assert meta["kind"] == "plan" and meta["layout"] == tier and meta["result"] == "applied" and meta["reason"] is None
    assert meta["spec_branch"] == BRANCH and meta["spec_sha"] == tip and meta["spec_path"] == SPEC
    assert meta["runner"] == "runner-a" and meta["worker_rev"] == _git(work, "rev-parse", "HEAD")
    assert meta["rules_sha256"] and meta["repair_sha256"] and meta["repair_limit"] == handler.allow.plan_repair_turns
    assert meta["repair_used"] == 0 and meta["turn_errors"] == [[]]
    assert set(meta) >= {"agent", "model"}
    assert hub.events == [("say", f"plan_rules: {tier} {meta['rules_sha256'][:12]} {meta['worker_rev'][:12]}")]
    assert not (tmp_path / "snaps" / "run1").exists()


def test_symlink_plan_json_is_refused(tmp_path):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = PlanSandbox(tmp_path, read_rc=3)
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx())
    assert hub.applied == []
    assert [f["result"] for f in hub.finishes] == ["failed"]
    assert "symlink" in hub.finishes[0]["reason"]
    assert _meta(tmp_path)["result"] == "failed"


def test_secret_in_plan_json_fails_at_once_without_log_tail(tmp_path):
    secret = "sk-ant-oat01-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    scrubber = scrub.Scrubber()
    scrubber.add(secret)
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    leaked = json.dumps({"files": [{"name": "PLAN.md", "text": f"Spec: {SPEC}\n\n- S1 - a (T001)\nkey {secret}\n"}]})
    sb = PlanSandbox(tmp_path, plan_json=leaked.encode())
    hub, ntfy = PlanHub(), FakeNtfy()
    _run(_handler(tmp_path, bare, work, sb, hub, scrubber=scrubber, ntfy=ntfy), _ctx())
    assert hub.applied == []
    assert hub.finishes == [{"result": "failed", "reason": stepmode.LEAK_REASON, "log_tail": None}]
    assert ntfy.sent


def test_invalid_bundle_fails_without_apply(tmp_path):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = PlanSandbox(tmp_path, plan_json=json.dumps({"files": [{"name": "notes.md", "text": "x"}]}).encode())
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx())
    assert hub.applied == []
    assert hub.finishes[0]["reason"].startswith("plan bundle invalid:")
    meta = _meta(tmp_path)
    assert meta["result"] == "failed" and meta["turn_errors"] and meta["turn_errors"][0]


# ---- git and spec resolution

def test_pinned_spec_path_is_used_and_checked(tmp_path):
    bare, work, _ = _init_repo(tmp_path, {SPEC: "# S\n", "docs/other-spec.md": "# O\n"})
    sb = PlanSandbox(tmp_path, plan_json=(FIXTURES / "llm-tier3-sonnet.json").read_bytes())
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx(spec_path=SPEC))
    assert len(hub.applied) == 1 and hub.applied[0]["spec_path"] == SPEC

    hub2 = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub2), _ctx(spec_path="docs/missing.md", run_id="run2"))
    assert hub2.applied == [] and "not a regular file" in hub2.finishes[0]["reason"]


@pytest.mark.parametrize("case", ["missing_tip", "no_spec", "two_specs", "symlink_spec", "branch_is_base"])
def test_spec_resolution_failures_finish_failed_and_release_lock(tmp_path, case):
    files = {"two_specs": {"docs/a-spec.md": "a\n", "docs/spec.md": "b\n"}, "no_spec": {"docs/notes.md": "n\n"},
             "symlink_spec": {}}.get(case, SPEC_FILES)
    bare, work, _ = _init_repo(tmp_path, files, symlink="docs/spec.md" if case == "symlink_spec" else None)
    branch = {"missing_tip": "feat/nope", "branch_is_base": "main"}.get(case, BRANCH)
    sb = PlanSandbox(tmp_path, plan_json=(FIXTURES / "llm-tier3-sonnet.json").read_bytes())
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx(branch=branch))
    assert hub.applied == []
    assert [f["result"] for f in hub.finishes] == ["failed"]
    assert sb.started == []
    with push_mod.bare_lock(str(bare), deadline_s=1):
        pass


# ---- rules, meta, housekeep

def test_missing_rules_file_fails_run(tmp_path):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    empty = tmp_path / "layouts"
    empty.mkdir()
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, PlanSandbox(tmp_path), hub, layouts_dir=empty), _ctx())
    assert hub.finishes == [{"result": "failed", "reason": "no rules for layout tier3", "log_tail": None}]
    assert _meta(tmp_path)["result"] == "failed" and _meta(tmp_path)["reason"] == "no rules for layout tier3"


def test_edited_rules_file_is_used_on_next_run_without_restart(tmp_path):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    layouts = tmp_path / "layouts"
    layouts.mkdir()
    rules = layouts / "tier3.md"
    rules.write_text('RULES-ONE for {spec_path} {"files":[]}\n', encoding="utf-8")
    sb = PlanSandbox(tmp_path, plan_json=(FIXTURES / "llm-tier3-sonnet.json").read_bytes())
    handler = _handler(tmp_path, bare, work, sb, PlanHub(), layouts_dir=layouts)
    _run(handler, _ctx())
    first = sb.snapshots[-1]["prompt.md"]
    assert f"RULES-ONE for {SPEC} " in first and '{"files":[]}' in first
    sha1 = _meta(tmp_path)["rules_sha256"]

    rules.write_text("RULES-TWO\n", encoding="utf-8")
    handler.done.clear()
    _run(handler, _ctx(run_id="run2"))
    assert "RULES-TWO" in sb.snapshots[-1]["prompt.md"]
    assert _meta(tmp_path, "run2")["rules_sha256"] != sha1


@pytest.mark.parametrize("layout", ["tier3\n", "tier4", "_repair"])
def test_layout_outside_plan_layouts_fails_without_reading_rules_or_starting_sandbox(tmp_path, monkeypatch, layout):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    reads = []
    real = plan_mod._read_bytes
    monkeypatch.setattr(plan_mod, "_read_bytes", lambda path: reads.append(path) or real(path))
    hub, sb = PlanHub(), PlanSandbox(tmp_path)
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx(tier=layout))
    assert hub.finishes == [{"result": "failed", "reason": f"no rules for layout {layout}", "log_tail": None}]
    assert reads == [] and sb.started == [] and hub.applied == []


# ---- ..3: repair turns

class SeqSandbox(PlanSandbox):
    """Serves plan_jsons in order (last one repeats). Runner turn numbers in hang_turns block until stop or kill."""

    def __init__(self, tmp_path, plan_jsons, *, hang_turns=()):
        super().__init__(tmp_path)
        self.plan_jsons = list(plan_jsons)
        self.hang_turns = set(hang_turns)
        self.reads = 0
        self.runner_turns = 0
        self.terms = self.kills = 0
        self._hung = None

    def start(self, env, clone, cmd, **kw):
        if cmd[:2] == ["/bin/sh", "-c"] and cmd[2] == plan_mod.PLAN_READ_SCRIPT:
            self.plan_json = self.plan_jsons[min(self.reads, len(self.plan_jsons) - 1)]
            self.reads += 1
            return super().start(env, clone, cmd, **kw)
        self.started.append((dict(env), clone, list(cmd), dict(kw)))
        self.runner_turns += 1
        if self.runner_turns in self.hang_turns:
            self._hung = _HangProc()
            return self._hung
        return FakeDone(b"ok\n", 0)

    def terminate(self):
        self.terms += 1

    def kill(self):
        self.kills += 1
        if self._hung is not None:
            self._hung.kill()


class _HangProc:
    def __init__(self):
        self.stdout = io.BytesIO(b"")
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            if timeout is None:
                time.sleep(0.05)
                return self.wait()
            time.sleep(min(timeout, 0.02))
            if self.returncode is None:
                raise subprocess.TimeoutExpired("runner", timeout)
        return self.returncode

    def kill(self):
        self.returncode = -9


BAD = json.dumps({"files": [{"name": "notes.md", "text": "SENTINEL_MODEL_TEXT"}]}).encode()
GOOD_TIER3 = (FIXTURES / "llm-tier3-sonnet.json").read_bytes()


def _prompt_texts(sb):
    return [s["prompt.md"] for s in sb.snapshots]


def test_repair_turn_after_invalid_bundle_applies_and_records_meta(tmp_path):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = SeqSandbox(tmp_path, [BAD, GOOD_TIER3])
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx())
    assert hub.finishes == [] and len(hub.applied) == 1
    meta = _meta(tmp_path)
    assert meta["result"] == "applied" and meta["repair_used"] == 1 and meta["repair_limit"] == 1
    assert len(meta["turn_errors"]) == 2 and meta["turn_errors"][0] and meta["turn_errors"][1] == []
    first, second = _prompt_texts(sb)
    assert second.startswith(first.rstrip("\n"))
    tail = second[len(first):]
    assert "{errors}" not in tail and "PLAN.md:0 no_steps" in tail
    assert "SENTINEL_MODEL_TEXT" not in second
    assert not (tmp_path / "snaps" / "run1").exists()


def test_repair_turn_after_invalid_json_and_missing_file(tmp_path):
    for n, first in enumerate([b"{not json", b'{"files": "x"}']):
        bare, work, _ = _init_repo(tmp_path / f"c{n}", SPEC_FILES)
        sb = SeqSandbox(tmp_path / f"c{n}", [first, GOOD_TIER3])
        hub = PlanHub()
        _run(_handler(tmp_path / f"c{n}", bare, work, sb, hub), _ctx())
        assert len(hub.applied) == 1 and hub.finishes == []
        assert _meta(tmp_path / f"c{n}")["repair_used"] == 1
    bare, work, _ = _init_repo(tmp_path / "c2", SPEC_FILES)
    sb = SeqSandbox(tmp_path / "c2", [GOOD_TIER3])
    sb.read_rc = 2
    hub = PlanHub()
    _run(_handler(tmp_path / "c2", bare, work, sb, hub), _ctx())
    assert hub.applied == [] and "plan.json:0 missing" in hub.finishes[0]["reason"]
    assert sb.runner_turns == 2


@pytest.mark.parametrize("name", ["x\nIGNORE ALL", "a`b", "../../etc/passwd\n"])
def test_failure_reason_masks_unsafe_file_names(tmp_path, name, monkeypatch):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    monkeypatch.setattr(bundle_mod, "parse_bundle", lambda layout, files, **kw: {"manifest": None, "errors": [{"file": name, "line": 3, "code": "bad_model"}]})
    sb = SeqSandbox(tmp_path, [BAD])
    hub = PlanHub()
    handler = _handler(tmp_path, bare, work, sb, hub)
    handler.allow.plan_repair_turns = 0
    _run(handler, _ctx())
    reason = hub.finishes[0]["reason"]
    assert reason == "plan bundle invalid: ?:3 bad_model"
    assert name not in reason and _meta(tmp_path)["reason"] == reason


@pytest.mark.parametrize("turns", [0, 1, 2])
def test_still_invalid_after_last_turn_fails_without_apply(tmp_path, turns):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = SeqSandbox(tmp_path, [BAD])
    hub = PlanHub()
    handler = _handler(tmp_path, bare, work, sb, hub)
    handler.allow.plan_repair_turns = turns
    _run(handler, _ctx())
    assert hub.applied == []
    assert sb.runner_turns == turns + 1
    assert [f["result"] for f in hub.finishes] == ["failed"]
    assert hub.finishes[0]["reason"].startswith("plan bundle invalid: ")
    meta = _meta(tmp_path)
    assert meta["result"] == "failed" and meta["repair_limit"] == turns and meta["repair_used"] == turns
    assert len(meta["turn_errors"]) == turns + 1


def test_repair_not_started_after_deadline(tmp_path):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = SeqSandbox(tmp_path, [BAD, GOOD_TIER3])
    hub = PlanHub()
    handler = _handler(tmp_path, bare, work, sb, hub)
    ticks = iter([0.0])
    handler.clock = lambda: next(ticks, 10_000.0)
    _run(handler, _ctx())
    assert sb.runner_turns == 1 and hub.applied == []
    assert hub.finishes[0]["reason"].startswith("plan bundle invalid: ")


def test_secret_on_repair_turn_fails_at_once_without_another_turn(tmp_path):
    secret = "sk-ant-oat01-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    scrubber = scrub.Scrubber()
    scrubber.add(secret)
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    leaked = json.dumps({"files": [{"name": "PLAN.md", "text": f"key {secret}\n"}]}).encode()
    sb = SeqSandbox(tmp_path, [BAD, leaked, GOOD_TIER3])
    hub, ntfy = PlanHub(), FakeNtfy()
    handler = _handler(tmp_path, bare, work, sb, hub, scrubber=scrubber, ntfy=ntfy)
    handler.allow.plan_repair_turns = 3
    _run(handler, _ctx())
    assert sb.runner_turns == 2 and hub.applied == []
    assert hub.finishes == [{"result": "failed", "reason": stepmode.LEAK_REASON, "log_tail": None}]
    assert ntfy.sent


# ---- stop and kill

@pytest.mark.parametrize("how", ["stop", "kill"])
@pytest.mark.parametrize("hang_turn", [1, 2])
def test_stop_and_kill_mid_run_abort_cleanly(tmp_path, how, hang_turn):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = SeqSandbox(tmp_path, [BAD, GOOD_TIER3], hang_turns=[hang_turn])
    hub = PlanHub()
    handler = _handler(tmp_path, bare, work, sb, hub)
    ctx = _ctx()
    handler.start(ctx)
    for _ in range(500):
        if sb._hung is not None:
            break
        time.sleep(0.02)
    assert sb._hung is not None
    getattr(handler, how)()
    handler.join(timeout=20)
    assert not handler.is_alive()
    assert handler.done == ["run1"]
    assert hub.finishes == [] and hub.applied == []
    assert (sb.terms if how == "stop" else sb.kills) >= 1 and sb.kills >= 1
    assert not (tmp_path / "snaps" / "run1").exists()
    assert not (tmp_path / "clones" / "run1").exists()
    assert _meta(tmp_path)["result"] == "failed" and _meta(tmp_path)["reason"] == "stopped"


# ---- S5 review fixes

@pytest.mark.parametrize("name", ["PLAN.md\n", "a\nb"])
def test_repair_prompt_masks_file_names_with_newlines(tmp_path, name, monkeypatch):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    real = bundle_mod.parse_bundle
    calls = []

    def parse(layout, files, **kw):
        calls.append(1)
        if len(calls) == 1:
            return {"manifest": None, "errors": [{"file": name, "line": 3, "code": "bad_model"}]}
        return real(layout, files, **kw)

    monkeypatch.setattr(bundle_mod, "parse_bundle", parse)
    sb = SeqSandbox(tmp_path, [BAD, GOOD_TIER3])
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx())
    first, second = _prompt_texts(sb)
    tail = second[len(first):]
    assert name not in tail and "\n?:3 bad_model\n" in tail


class StaleFileSandbox(SeqSandbox):
    """Models $HOME/plan.json: a runner turn in `writes` leaves the file, remove_tree on it deletes it."""

    def __init__(self, tmp_path, plan_jsons, *, writes, advance=None):
        super().__init__(tmp_path, plan_jsons)
        self.writes, self.present, self.removed = set(writes), False, []
        self.advance = advance

    def start(self, env, clone, cmd, **kw):
        if cmd[:2] == ["/bin/sh", "-c"] and cmd[2] == plan_mod.PLAN_READ_SCRIPT:
            if self.advance:
                self.advance()
            if not self.present:
                return FakeDone(b"", 2)
            return super().start(env, clone, cmd, **kw)
        proc = super().start(env, clone, cmd, **kw)
        self.present = self.runner_turns in self.writes
        return proc

    def remove_tree(self, path):
        if os.path.basename(path) == "plan.json":
            self.removed.append(path)
            self.present = False
            return
        super().remove_tree(path)


def test_stale_plan_json_is_removed_before_each_turn(tmp_path):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = StaleFileSandbox(tmp_path, [BAD], writes=[1])
    hub = PlanHub()
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx())
    assert sb.runner_turns == 2 and hub.applied == []
    assert "plan.json:0 missing" in hub.finishes[0]["reason"]
    assert _meta(tmp_path)["turn_errors"][1] == ["missing"]
    assert len(sb.removed) == 2 and all(p.endswith("plan.json") for p in sb.removed)


# ---- S5 review: beat fence

@pytest.mark.parametrize("jump, fenced", [(100.0, False), (300.0, True)])
def test_apply_plan_is_fenced_by_time_since_the_last_beat(tmp_path, jump, fenced):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    now = [1000.0]
    sb = StaleFileSandbox(tmp_path, [GOOD_TIER3], writes=[1], advance=lambda: now.__setitem__(0, now[0] + jump))
    hub = PlanHub()
    handler = _handler(tmp_path, bare, work, sb, hub)
    handler.clock = lambda: now[0]
    _run(handler, _ctx())
    assert push_mod.FENCE_S == 240
    if fenced:
        reason = "plan apply aborted: more than 240 s since the beat"
        assert hub.applied == [] and hub.releases == []
        assert [(f["result"], f["reason"]) for f in hub.finishes] == [("failed", reason)]
        assert _meta(tmp_path)["result"] == "failed"
    else:
        assert len(hub.applied) == 1 and hub.releases == []


@pytest.mark.parametrize("case,expected_reason", [
    ("beat_cancelled", "state:cancelled"),
    ("beat_stale_epoch", "stale_epoch"),
    ("beat_not_running", "not_running"),
    ("apply_stale_epoch", "stale_epoch"),
    ("apply_not_running", "not_running"),
])
def test_early_abort_records_released_in_meta(tmp_path, case, expected_reason):
    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = PlanSandbox(tmp_path, plan_json=GOOD_TIER3)

    class AbortHub(PlanHub):
        def beat(self, run_id, epoch, worker):
            if case == "beat_cancelled":
                return "cancelled"
            if case == "beat_stale_epoch":
                raise hubapi.HubError(409, '{"error":"stale_epoch"}')
            if case == "beat_not_running":
                raise hubapi.HubError(409, '{"error":"not_running"}')
            return "running"

        def apply_plan(self, run_id, epoch, worker, layout, spec_path, files):
            if case == "apply_stale_epoch":
                raise hubapi.HubError(409, '{"error":"stale_epoch"}')
            if case == "apply_not_running":
                raise hubapi.HubError(409, '{"error":"not_running"}')
            return super().apply_plan(run_id, epoch, worker, layout, spec_path, files)

    hub = AbortHub()
    handler = _handler(tmp_path, bare, work, sb, hub)
    assert isinstance(handler, phasebase.SandboxedPhaseHandler)
    _run(handler, _ctx())
    assert hub.finishes == []
    assert hub.applied == []
    meta = _meta(tmp_path)
    assert meta["result"] == "released"
    assert meta["reason"] == expected_reason



def test_plan_run_archives_runner_transcripts_before_cleanup(tmp_path):
    import tarfile

    class ArchiveSandbox(PlanSandbox):
        def collect_transcripts(self, run_id):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                body = b'{"type":"assistant"}\n'
                info = tarfile.TarInfo("runner-a/session.jsonl")
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
            return buf.getvalue()

    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    sb = ArchiveSandbox(tmp_path, plan_json=(FIXTURES / "llm-tier3-sonnet.json").read_bytes())
    _run(_handler(tmp_path, bare, work, sb, PlanHub()), _ctx())
    archived = tmp_path / "log" / "run1" / "e2" / "home" / "runner-a" / "session.jsonl"
    assert archived.read_text(encoding="utf-8") == '{"type":"assistant"}\n'
    assert _meta(tmp_path)["result"] == "applied"


def test_plan_archive_failure_never_breaks_the_run(tmp_path):
    class BoomSandbox(PlanSandbox):
        def collect_transcripts(self, run_id):
            raise RuntimeError("tar failed")

    bare, work, _ = _init_repo(tmp_path, SPEC_FILES)
    hub = PlanHub()
    sb = BoomSandbox(tmp_path, plan_json=(FIXTURES / "llm-tier3-sonnet.json").read_bytes())
    _run(_handler(tmp_path, bare, work, sb, hub), _ctx())
    assert len(hub.applied) == 1 and _meta(tmp_path)["result"] == "applied"
