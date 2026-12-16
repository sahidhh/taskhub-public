import copy
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import allow as allow_mod  # noqa: E402
import checks as checks_mod  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import merge as merge_mod  # noqa: E402
import push as push_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
from test_allow import GOOD  # noqa: E402

SHA_BASE, SHA_TIP, SHA_MERGE, RUN_ID = "a" * 40, "b" * 40, "c" * 40, "01MERGE0001"


class FakeSandbox:
    user = "taskrun"

    def __init__(self, root):
        self.home_root = os.path.join(root, "home")
        self.removed, self.cleaned, self.kills = [], [], 0

    def prepare_home(self, run_id, name):
        p = os.path.join(self.home_root, str(run_id))
        os.makedirs(p, exist_ok=True)
        return p

    def remove_tree(self, path): self.removed.append(path)
    def cleanup(self, run_id, clone=None): self.cleaned.append((run_id, clone))
    def terminate(self): pass
    def kill(self): self.kills += 1


class FakeCheckRunner:
    def __init__(self, root, lock_probe):
        self.check_root, self.lock_probe = os.path.join(root, "checks"), lock_probe
        self.names, self.resolve_reason = ["test"], None
        self.archived, self.ran, self.run_exc = [], [], None
        self.results, self.timed_out = [{"name": "test", "ok": True, "output": "ok\n"}], False

    def resolve(self, ctx, proj): return list(self.names), self.resolve_reason

    def archive(self, proj, tip, folder):
        assert self.lock_probe(), "archive must run under bare_lock"
        self.archived.append((tip, folder))
        os.makedirs(folder, exist_ok=True)

    def run_checks(self, ctx, proj, names, folder, *, home, out_log, deadline, stopped=None, on_kill=None):
        assert not self.lock_probe(), "run_checks must run AFTER releasing bare_lock"
        self.ran.append((list(names), folder))
        if self.run_exc:
            raise self.run_exc
        return list(self.results), self.timed_out


class FakeHub:
    def __init__(self):
        self.finishes, self.releases, self.merged_calls, self.merged_errors = [], [], [], []

    def beat(self, run_id, epoch, worker): return "running"
    def finish(self, run_id, epoch, worker, result, reason=None, log_tail=None, branch=None):
        self.finishes.append({"result": result, "reason": reason, "log_tail": log_tail, "branch": branch})
    def release(self, run_id, epoch, reason, worker): self.releases.append(reason)
    def merged(self, run_id, epoch, worker, merge_sha):
        if self.merged_errors:
            raise self.merged_errors.pop(0)
        self.merged_calls.append((run_id, epoch, worker, merge_sha))
        return {"ok": True}


class FakeNtfy:
    def __init__(self): self.sent = []
    def send(self, title, body): self.sent.append((title, body)); return True


def make_rig(tmp_path, git_fn, *, phase="merge_close"):
    bare = tmp_path / "bare.git"
    bare.mkdir(exist_ok=True)
    data = copy.deepcopy(GOOD)
    data["projects"]["proj"]["path"], data["projects"]["proj"]["repo"] = str(bare), "git@example:proj.git"
    sb, hub, ntfy, done, lock_state = FakeSandbox(str(tmp_path)), FakeHub(), FakeNtfy(), [], {"held": False}

    class LockProbe:
        def __init__(self, *a, **kw): pass
        def __enter__(self): lock_state["held"] = True
        def __exit__(self, *a): lock_state["held"] = False

    cr = FakeCheckRunner(str(tmp_path), lambda: lock_state["held"])
    handler = merge_mod.MergeHandler(
        allow_mod.load_data(data), hub, cr, sb, clone_root=str(tmp_path / "clones"),
        log_dir=str(tmp_path / "logs"), on_done=done.append, push_allowed=lambda rid: True,
        scrubber=scrub.Scrubber(), ntfy=ntfy, sleep=lambda s: None, run=git_fn)
    ctx = {"run_id": RUN_ID, "epoch": 2,
           "run": {"id": RUN_ID, "project": "proj", "branch": "impl/001-fix", "phase": phase},
           "project": {"checks": dict(GOOD["projects"]["proj"]["checks"]), "limits": {"timeout_min": 5}},
           "checkpoints": [{"n": 1, "state": "completed", "commit": SHA_TIP}]}
    return handler, ctx, hub, cr, sb, ntfy, done, LockProbe


def run_sync(handler, ctx, lock_probe):
    orig = push_mod.bare_lock; push_mod.bare_lock = lock_probe
    try: handler.start(ctx); handler.join(timeout=5)
    finally: push_mod.bare_lock = orig


def _git_stub(*, ff=True, idem=False, unrev=False, conflict=False, push_errs=None, protect=False):
    def fn(argv, env, cwd=None, timeout=None):
        if "rev-parse" in argv and f"refs/heads/main^{{commit}}" in argv: return 0, f"{SHA_BASE}\n".encode(), ""
        if "rev-parse" in argv and f"refs/heads/impl/001-fix^{{commit}}" in argv: return 0, f"{'d' * 40 if unrev else SHA_TIP}\n".encode(), ""
        if "merge-base" in argv and argv[-2] == SHA_TIP: return (0 if idem else 1), b"", ""
        if "merge-base" in argv and argv[-2] == SHA_BASE: return (0 if ff else 1), b"", ""
        if conflict and "merge" in argv and "--no-ff" in argv: return 1, b"", "CONFLICT"
        if conflict and "diff" in argv and "--diff-filter=U" in argv: return 0, b"a.py\nb.py\n", ""
        if "rev-parse" in argv and argv[-1] == "HEAD": return 0, f"{SHA_MERGE}\n".encode(), ""
        if "push" in argv and (f"{SHA_TIP}:refs/heads/main" in argv or f"{SHA_MERGE}:refs/heads/main" in argv):
            if protect: return 1, b"", "remote: protected branch hook declined"
            if push_errs is not None:
                err = push_errs.pop(0)
                return (1 if err else 0), b"", err
        return 0, b"", ""
    return fn


def test_ff_merge_close_and_continue(tmp_path):
    calls = []
    stub = _git_stub(ff=True)
    handler, ctx, hub, cr, sb, _, done, lp = make_rig(tmp_path, lambda *a, **k: (calls.append(a[0]), stub(*a, **k))[1])
    run_sync(handler, ctx, lp)
    assert hub.merged_calls == [(RUN_ID, 2, "box", SHA_TIP)] and not hub.finishes
    assert len(cr.archived) == 1 and len(cr.ran) == 1
    assert any(f"{SHA_TIP}:refs/heads/main" in c for c in calls)
    assert any(f"--force-with-lease=refs/heads/impl/001-fix:{SHA_TIP}" in c for c in calls)
    assert done == [RUN_ID] and sb.cleaned == [(RUN_ID, None)]

    calls.clear()
    h2, c2, hub2, _, _, _, _, lp2 = make_rig(tmp_path, lambda *a, **k: (calls.append(a[0]), stub(*a, **k))[1], phase="merge_continue")
    run_sync(h2, c2, lp2)
    assert hub2.merged_calls == [(RUN_ID, 2, "box", SHA_TIP)]
    assert not any(":refs/heads/impl/001-fix" in c for c in calls)


def test_non_ff_merge_and_idempotent(tmp_path):
    calls = []
    stub = _git_stub(ff=False)
    handler, ctx, hub, cr, _, _, _, lp = make_rig(tmp_path, lambda *a, **k: (calls.append(a[0]), stub(*a, **k))[1])
    run_sync(handler, ctx, lp)
    assert hub.merged_calls == [(RUN_ID, 2, "box", SHA_MERGE)]
    assert cr.archived[0][0] == SHA_MERGE and len(cr.ran) == 1
    assert any(f"HEAD:refs/taskhub/{RUN_ID}/merge-2" in c for c in calls)

    h2, c2, hub2, cr2, _, _, _, lp2 = make_rig(tmp_path, _git_stub(idem=True))
    run_sync(h2, c2, lp2)
    assert hub2.merged_calls == [(RUN_ID, 2, "box", SHA_BASE)] and not cr2.archived and not cr2.ran


def test_non_ff_push_retry_and_second_failure(tmp_path):
    handler, ctx, hub, cr, _, _, _, lp = make_rig(tmp_path, _git_stub(push_errs=["! [rejected] (fetch first)", ""]))
    run_sync(handler, ctx, lp)
    assert hub.merged_calls == [(RUN_ID, 2, "box", SHA_TIP)] and len(cr.archived) == 2 and len(cr.ran) == 2

    h2, c2, hub2, _, _, _, _, lp2 = make_rig(tmp_path, _git_stub(push_errs=["non-fast-forward", "stale info"]))
    run_sync(h2, c2, lp2)
    assert not hub2.merged_calls and hub2.finishes[0]["result"] == "review"


def test_merged_retries_and_409_stop(tmp_path):
    handler, ctx, hub, _, _, _, _, lp = make_rig(tmp_path, _git_stub(idem=True), phase="merge_continue")
    hub.merged_errors = [hubapi.HubError(0, "net"), hubapi.HubError(502, "bad gw")]
    run_sync(handler, ctx, lp)
    assert hub.merged_calls == [(RUN_ID, 2, "box", SHA_BASE)]

    h2, c2, hub2, _, _, _, _, lp2 = make_rig(tmp_path, _git_stub(idem=True), phase="merge_continue")
    hub2.merged_errors = [hubapi.HubError(409, '{"error":"stale_epoch"}')]
    run_sync(h2, c2, lp2)
    assert not hub2.merged_calls and not hub2.finishes


def test_negative_paths_finish_review_never_failed(tmp_path):
    h1, c1, hub1, _, _, _, done1, lp1 = make_rig(tmp_path, _git_stub(unrev=True))
    run_sync(h1, c1, lp1)
    assert hub1.finishes[0]["result"] == "review" and "unreviewed commits" in hub1.finishes[0]["reason"] and done1 == [RUN_ID]

    h2, c2, hub2, _, _, _, _, lp2 = make_rig(tmp_path, _git_stub(ff=False, conflict=True))
    run_sync(h2, c2, lp2)
    assert hub2.finishes[0]["result"] == "review" and "a.py" in hub2.finishes[0]["reason"]

    for mode in ("fail", "timeout", "error", "leak", "protect"):
        h, c, hub, cr, sb, ntfy, done, lp = make_rig(tmp_path, _git_stub(protect=(mode == "protect")))
        if mode == "fail": cr.results = [{"name": "test", "ok": False, "output": "bad"}]
        elif mode == "timeout": cr.timed_out = True
        elif mode == "error": cr.run_exc = checks_mod.CheckError("tar bad")
        elif mode == "leak": cr.run_exc = scrub.Leak()
        run_sync(h, c, lp)
        assert hub.finishes[0]["result"] == "review" and done == [RUN_ID] and sb.cleaned
        if mode == "leak":
            assert hub.finishes[0]["reason"] == stepmode.LEAK_REASON and hub.finishes[0]["log_tail"] is None and ntfy.sent


def test_out_log_is_string_path_and_unexpected_error_finishes_review(tmp_path):
    seen_logs = []
    h, c, hub, cr, sb, _, done, lp = make_rig(tmp_path, _git_stub())
    orig_run = cr.run_checks
    def _capture(*a, **kw):
        seen_logs.append(kw.get("out_log"))
        return orig_run(*a, **kw)
    cr.run_checks = _capture
    run_sync(h, c, lp)
    assert isinstance(seen_logs[0], str) and seen_logs[0].endswith(f"{RUN_ID}.log")
    assert hub.merged_calls == [(RUN_ID, 2, "box", SHA_TIP)]

    h2, c2, hub2, cr2, sb2, _, done2, lp2 = make_rig(tmp_path, _git_stub())
    cr2.run_checks = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    run_sync(h2, c2, lp2)
    assert hub2.finishes[0]["result"] == "review" and "RuntimeError" in hub2.finishes[0]["reason"] and done2 == [RUN_ID]


SHA_FEAT = "e" * 40


def _spec_stub(*, feat_tip=SHA_FEAT, diff=b""):
    def fn(argv, env, cwd=None, timeout=None):
        if "rev-parse" in argv and any(a.startswith("refs/heads/feat/") and a.endswith("^{commit}") for a in argv):
            return (0, f"{feat_tip}\n".encode(), "") if feat_tip else (1, b"", "")
        if "diff" in argv and "--name-only" in argv and "-z" in argv: return 0, diff, ""
        return _git_stub(ff=True)(argv, env, cwd, timeout)
    return fn


def _spec_rig(tmp_path, stub, snap):
    calls = []
    rig = make_rig(tmp_path, lambda *a, **k: (calls.append(a[0]), stub(*a, **k))[1])
    rig[1]["snapshot"] = snap
    return rig, calls


def _pushes(calls): return [c for c in calls if "push" in c and any(":refs/heads/" in x for x in c)]


@pytest.mark.parametrize("snap", [
    {"spec_branch": "main", "base_branch": "main"},
    {"spec_branch": "feat/x"},
    {"spec_branch": "main", "base_branch": "feat/x"},
    {"spec_branch": "feat/a", "base_branch": "feat/b"},
    {"spec_branch": ""},
])
def test_spec_branch_resolving_to_project_base_finishes_review(tmp_path, snap):
    (handler, ctx, hub, _, _, _, done, lp), calls = _spec_rig(tmp_path, _spec_stub(), snap)
    run_sync(handler, ctx, lp)
    assert hub.finishes[0]["result"] == "review" and not hub.merged_calls and not _pushes(calls) and done == [RUN_ID]


def test_spec_branch_missing_tip_finishes_review(tmp_path):
    (handler, ctx, hub, _, _, _, _, lp), calls = _spec_rig(
        tmp_path, _spec_stub(feat_tip=None), {"spec_branch": "feat/x", "base_branch": "feat/x"})
    run_sync(handler, ctx, lp)
    assert hub.finishes[0]["result"] == "review" and not hub.merged_calls and not _pushes(calls)


def test_spec_path_modified_finishes_review(tmp_path):
    snap = {"spec_branch": "feat/x", "base_branch": "feat/x", "spec_path": "docs/spec.md"}
    (handler, ctx, hub, cr, _, _, _, lp), calls = _spec_rig(tmp_path, _spec_stub(diff=b"src/a.py\0docs/spec.md\0"), snap)
    run_sync(handler, ctx, lp)
    assert hub.finishes[0]["result"] == "review" and hub.finishes[0]["reason"] == "protected spec_path modified"
    assert not hub.merged_calls and not _pushes(calls) and not cr.ran


def test_bundle_spec_path_is_protected_when_snapshot_spec_path_is_null(tmp_path):
    snap = {"spec_branch": "feat/x", "base_branch": "feat/x", "spec_path": None,
            "plan": {"bundle": {"spec_path": "docs/spec.md"}}}
    (handler, ctx, hub, _, _, _, _, lp), calls = _spec_rig(tmp_path, _spec_stub(diff=b"docs/spec.md\x00"), snap)
    run_sync(handler, ctx, lp)
    assert hub.finishes[0]["reason"] == "protected spec_path modified" and not hub.merged_calls and not _pushes(calls)


@pytest.mark.parametrize("snap", ["not-json", "[1]", ["x"]])
def test_garbage_snapshot_finishes_review_without_push(tmp_path, snap):
    (handler, ctx, hub, _, _, _, done, lp), calls = _spec_rig(tmp_path, _spec_stub(), snap)
    run_sync(handler, ctx, lp)
    assert hub.finishes[0]["result"] == "review" and "snapshot" in hub.finishes[0]["reason"]
    assert not hub.merged_calls and not _pushes(calls) and done == [RUN_ID]


def test_json_string_snapshot_drives_spec_branch_merge(tmp_path):
    snap = json.dumps({"spec_branch": "feat/x", "base_branch": "feat/x"})
    (handler, ctx, hub, _, _, _, _, lp), calls = _spec_rig(tmp_path, _spec_stub(), snap)
    run_sync(handler, ctx, lp)
    assert hub.merged_calls == [(RUN_ID, 2, "box", SHA_TIP)]
    assert f"{SHA_TIP}:refs/heads/feat/x" in [x for c in _pushes(calls) for x in c]


def _real(argv, cwd, check=True):
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false", *argv],
                          cwd=cwd, capture_output=True, text=True)
    assert not check or done.returncode == 0, done.stderr
    return done.stdout.strip()


def _real_repo(tmp_path, *, diverge, op):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _real(["init", "--bare", "-q", "-b", "main", str(origin)], tmp_path)
    _real(["init", "-q", "-b", "main", str(work)], tmp_path)
    (work / "docs").mkdir()
    (work / "docs" / "spec.md").write_text("spec\n")
    (work / "a.txt").write_text("a\n")
    _real(["add", "."], work); _real(["commit", "-qm", "init"], work)
    _real(["checkout", "-qb", "feat/x"], work)
    _real(["checkout", "-qb", "impl/001-fix"], work)
    if op == "delete":
        _real(["rm", "-q", "docs/spec.md"], work)
    else:
        _real(["mv", "docs/spec.md", "docs/spec-renamed.md"], work)
    (work / "impl.txt").write_text("i\n")
    _real(["add", "."], work); _real(["commit", "-qm", "impl"], work)
    tip = _real(["rev-parse", "HEAD"], work)
    if diverge:
        _real(["checkout", "-q", "feat/x"], work)
        (work / "other.txt").write_text("o\n")
        _real(["add", "."], work); _real(["commit", "-qm", "other"], work)
    _real(["push", "-q", str(origin), "main", "feat/x", "impl/001-fix"], work)
    return origin, tip


@pytest.mark.parametrize("diverge", [False, True], ids=["ff", "merge_commit"])
@pytest.mark.parametrize("op", ["delete", "rename"])
def test_spec_path_deleted_or_renamed_in_real_merge_finishes_review(tmp_path, op, diverge):
    origin, tip = _real_repo(tmp_path, diverge=diverge, op=op)
    handler, ctx, hub, cr, _, _, _, lp = make_rig(tmp_path, gitflow.default_run)
    handler.allow.projects["proj"]["repo"] = str(origin)
    _real(["init", "--bare", "-q", str(tmp_path / "bare.git")], tmp_path)
    cr.names = []
    ctx["checkpoints"] = [{"n": 1, "state": "completed", "commit": tip}]
    ctx["snapshot"] = {"spec_branch": "feat/x", "base_branch": "feat/x", "spec_path": "docs/spec.md"}
    before = _real(["rev-parse", "refs/heads/feat/x"], origin)
    run_sync(handler, ctx, lp)
    assert hub.finishes and hub.finishes[0]["reason"] == "protected spec_path modified"
    assert not hub.merged_calls and _real(["rev-parse", "refs/heads/feat/x"], origin) == before
    if diverge:
        assert _real(["rev-list", "--parents", "-n1", "refs/taskhub/%s/merge-2" % RUN_ID], tmp_path / "bare.git").count(" ") == 2


def test_spec_branch_happy_path_pushes_spec_branch_only(tmp_path):
    snap = {"spec_branch": "feat/x", "base_branch": "feat/x", "spec_path": "docs/spec.md"}
    (handler, ctx, hub, _, _, _, _, lp), calls = _spec_rig(tmp_path, _spec_stub(diff=b"src/a.py\0"), snap)
    run_sync(handler, ctx, lp)
    assert hub.merged_calls == [(RUN_ID, 2, "box", SHA_TIP)] and not hub.finishes
    refspecs = [x for c in _pushes(calls) for x in c if ":refs/heads/" in x]
    assert refspecs == [f"{SHA_TIP}:refs/heads/feat/x", ":refs/heads/impl/001-fix"]
