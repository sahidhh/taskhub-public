"""run archive retention and leftover run dir sweep."""
import json
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import housekeep  # noqa: E402
import taskworker  # noqa: E402
import wire  # noqa: E402

DAY = 86400
NOW = 2_000_000_000


def _touch(path, mtime, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.utime(path, (mtime, mtime))


def _age(path, mtime):
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files + dirs:
            os.utime(os.path.join(root, name), (mtime, mtime))
    os.utime(path, (mtime, mtime))


# ---- job 1: archive retention

def test_prune_removes_only_old_archive_folders(tmp_path):
    log = tmp_path / "log"
    old = NOW - 31 * DAY
    new = NOW - 2 * DAY
    _touch(str(log / "01OLD" / "e1" / "steps.jsonl"), old)
    _touch(str(log / "01OLD" / "e1" / "home" / "agy" / "t.jsonl"), old)
    _age(str(log / "01OLD" / "e1"), old)
    _touch(str(log / "01MIX" / "e1" / "steps.jsonl"), old)
    _age(str(log / "01MIX" / "e1"), old)
    _touch(str(log / "01MIX" / "e2" / "steps.jsonl"), new)
    _touch(str(log / "01NEW" / "e3" / "steps.jsonl"), new)
    # an old file deep inside keeps a folder whose newest file is recent
    _touch(str(log / "01DEEP" / "e1" / "steps.jsonl"), old)
    _touch(str(log / "01DEEP" / "e1" / "home" / "x.jsonl"), new)
    os.utime(str(log / "01DEEP" / "e1"), (old, old))
    # things that are not archives: never touched, however old
    _touch(str(log / "01OLD.log"), old)
    _touch(str(log / "01OLD" / "notes.txt"), old)
    _touch(str(log / "01OTHER" / "keep" / "f"), old)
    _touch(str(log / "odd.name" / "e1" / "f"), old)
    _touch(str(log / "stray.txt"), old)

    removed = housekeep.prune_archives(str(log), 30, now=NOW)

    assert sorted(os.path.relpath(p, log).replace(os.sep, "/") for p in removed) == ["01MIX/e1", "01OLD/e1"]
    assert not (log / "01OLD" / "e1").exists()
    assert (log / "01OLD" / "notes.txt").exists()  # the run folder is not empty, so it stays
    assert (log / "01MIX" / "e2" / "steps.jsonl").exists()
    assert (log / "01NEW" / "e3" / "steps.jsonl").exists()
    assert (log / "01DEEP" / "e1" / "home" / "x.jsonl").exists()
    for kept in ("01OLD.log", "01OTHER/keep/f", "odd.name/e1/f", "stray.txt"):
        assert (log / kept).exists(), kept


def test_prune_removes_the_run_folder_it_empties(tmp_path):
    log = tmp_path / "log"
    old = NOW - 40 * DAY
    _touch(str(log / "01RUN" / "e1" / "steps.jsonl"), old)
    _touch(str(log / "01RUN" / "e2" / "steps.jsonl"), old)
    _age(str(log / "01RUN"), old)
    os.makedirs(str(log / "01EMPTY"))  # empty already: not ours to remove
    housekeep.prune_archives(str(log), 30, now=NOW)
    assert not (log / "01RUN").exists()
    assert (log / "01EMPTY").exists()


def test_prune_keeps_listed_runs_and_honours_days(tmp_path):
    log = tmp_path / "log"
    old = NOW - 10 * DAY
    _touch(str(log / "01CUR" / "e1" / "steps.jsonl"), old)
    _touch(str(log / "01PREV" / "e1" / "steps.jsonl"), old)
    _age(str(log / "01CUR"), old)
    _age(str(log / "01PREV"), old)
    assert housekeep.prune_archives(str(log), 30, now=NOW) == []
    assert housekeep.prune_archives(str(log), 0, now=NOW) == []  # 0 = keep forever
    removed = housekeep.prune_archives(str(log), 7, keep=("01CUR",), now=NOW)
    assert [os.path.relpath(p, log).replace(os.sep, "/") for p in removed] == ["01PREV/e1"]
    assert (log / "01CUR" / "e1" / "steps.jsonl").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")
def test_prune_never_follows_symlinks(tmp_path):
    log = tmp_path / "log"
    outside = tmp_path / "outside"
    _touch(str(outside / "e1" / "f"), NOW - 99 * DAY)
    _age(str(outside), NOW - 99 * DAY)
    os.makedirs(str(log / "01RUN"))
    os.symlink(str(outside / "e1"), str(log / "01RUN" / "e1"))
    os.symlink(str(outside), str(log / "01LINK"))
    assert housekeep.prune_archives(str(log), 30, now=NOW) == []
    assert (outside / "e1" / "f").exists()


def test_prune_missing_log_dir_is_a_no_op(tmp_path):
    assert housekeep.prune_archives(str(tmp_path / "nope"), 30) == []
    assert housekeep.prune_archives(None, 30) == []


def test_stepmode_prunes_old_archives_after_a_run(tmp_path):
    from test_stepmode import Env

    e = Env(tmp_path)
    old = time.time() - 60 * DAY
    _touch(os.path.join(e.log_dir, "01GONE", "e1", "steps.jsonl"), old)
    _age(os.path.join(e.log_dir, "01GONE"), old)
    e.handler.archive_days = 30
    e.run(e.ctx(["ok one"]))
    assert not os.path.exists(os.path.join(e.log_dir, "01GONE"))
    assert os.path.exists(os.path.join(e.log_dir, "01STEP00001", "e1", "steps.jsonl"))


def test_archive_days_parser_refuses_bad_values():
    assert taskworker._days("30") == 30
    assert taskworker._days("0") == 0
    for bad in ("-1", "abc", "1.5"):
        with pytest.raises(taskworker.argparse.ArgumentTypeError):
            taskworker._days(bad)


def test_main_passes_archive_days_to_stepmode(tmp_path, monkeypatch):
    from test_wire import GOOD

    allow_path = tmp_path / "allow.json"
    allow_path.write_text(json.dumps(GOOD), encoding="utf-8")
    tok = tmp_path / "token"
    tok.write_text("worker-tok\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(taskworker.Worker, "run_forever", lambda self: seen.append(self))
    monkeypatch.setenv("TASKWORKER_ARCHIVE_DAYS", "12")
    assert taskworker.main(["--dev", "--allow", str(allow_path), "--token-file", str(tok),
                            "--url", "https://hub.example"]) == 0
    assert seen[0].handler.step_handler.archive_days == 12
    assert isinstance(seen[0].handler, wire.PhaseDispatcher)


# ---- job 2: the run log folder is on disk, not a RAM-backed /var/log

def test_log_dir_default_is_not_under_var_log():
    assert wire.LOG_DIR == "/var/lib/taskhub/logs"
    assert not wire.LOG_DIR.startswith("/var/log")
    import inspect
    assert inspect.signature(wire.build).parameters["log_dir"].default == wire.LOG_DIR


def test_main_passes_log_dir_flag_and_env(tmp_path, monkeypatch):
    from test_wire import GOOD

    allow_path = tmp_path / "allow.json"
    allow_path.write_text(json.dumps(GOOD), encoding="utf-8")
    tok = tmp_path / "token"
    tok.write_text("worker-tok\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(taskworker.Worker, "run_forever", lambda self: seen.append(self))
    base = ["--dev", "--allow", str(allow_path), "--token-file", str(tok), "--url", "https://hub.example"]
    monkeypatch.delenv("TASKWORKER_LOG_DIR", raising=False)
    assert taskworker.main(base) == 0
    assert seen[-1].handler.step_handler.log_dir == wire.LOG_DIR
    monkeypatch.setenv("TASKWORKER_LOG_DIR", str(tmp_path / "envlogs"))
    assert taskworker.main(base) == 0
    assert seen[-1].handler.step_handler.log_dir == str(tmp_path / "envlogs")
    assert taskworker.main(base + ["--log-dir", str(tmp_path / "flaglogs")]) == 0
    handler = seen[-1].handler
    assert handler.step_handler.log_dir == str(tmp_path / "flaglogs")
    assert handler.merge_handler.log_dir == handler.split_handler.log_dir == str(tmp_path / "flaglogs")


# ---- job 3: leftover run folders

import sandbox as sandbox_mod  # noqa: E402
import stepmode  # noqa: E402
from test_archive import _tar_home  # noqa: E402


class LocalSandbox(sandbox_mod.Sandbox):
    """Real remove_tree; sudo calls return None; collect tars the HOME like the box script."""

    def __init__(self, home_root):
        super().__init__(home_root=str(home_root), run=lambda *a, **k: None, chown=lambda *a: None)

    def collect_transcripts(self, run_id):
        return _tar_home(self.home_path(run_id))


def test_rm_local_removes_empty_runner_homes_without_opening_them(tmp_path, monkeypatch):
    # Box case: taskrun emptied <run>/<runner dir> but could not unlink it; rmtree cannot open the 0700 taskrun dir.
    base = tmp_path / "01RUN"
    os.makedirs(str(base / "agy"))
    os.makedirs(str(base / "runner-b"))
    calls = []
    monkeypatch.setattr(sandbox_mod.gitflow, "rmtree", lambda p: calls.append(p))  # rmtree fails on the box
    sandbox_mod._rm_local(str(base))
    assert not base.exists()
    assert calls == []


def test_rm_local_falls_back_to_rmtree_for_non_empty_children(tmp_path):
    base = tmp_path / "01RUN"
    _touch(str(base / "agy" / ".gemini" / "x"), time.time())
    sandbox_mod._rm_local(str(base))
    assert not base.exists()


def _layout(tmp_path):
    home = tmp_path / "taskrun"
    _touch(str(home / "01LEFT" / "agy" / ".gemini" / "t" / "transcript.jsonl"), time.time(), '{"a":1}\n')
    _touch(str(home / "01LEFT" / "agy" / ".gemini" / "oauth-token"), time.time(), "secret-not-archived")
    os.makedirs(str(home / "01EMPTY" / "agy"))
    os.makedirs(str(home / "01OLDLAYOUT"))
    _touch(str(home / "01ACTIVE" / "claude" / "s.jsonl"), time.time())
    os.makedirs(str(home / "checks" / "01CHK"))
    os.makedirs(str(home / "odd.name"))
    _touch(str(home / "stray.txt"), time.time())
    os.makedirs(str(tmp_path / "clones" / "01LEFT"))
    os.makedirs(str(tmp_path / "clones" / "01ACTIVE"))
    _touch(str(tmp_path / "snaps" / "01SNAP" / "prompt.md"), time.time())
    return home


def test_sweep_archives_then_removes_only_inactive_run_folders(tmp_path):
    home = _layout(tmp_path)
    sb = LocalSandbox(home)
    log = tmp_path / "log"
    archived = []

    def archive(run_id, dest):
        archived.append(run_id)
        return stepmode.archive_home(sb, run_id, dest)

    removed = housekeep.sweep_leftovers(
        sb, str(log), archive, roots=(str(tmp_path / "clones"), str(tmp_path / "snaps")),
        check_root=str(home / "checks"), active=lambda: "01ACTIVE")

    assert archived == ["01EMPTY", "01LEFT", "01OLDLAYOUT"]
    rel = sorted(os.path.relpath(p, tmp_path).replace(os.sep, "/") for p in removed)
    assert rel == ["clones/01LEFT", "snaps/01SNAP", "taskrun/01EMPTY", "taskrun/01LEFT", "taskrun/01OLDLAYOUT",
                   "taskrun/checks/01CHK"]
    got = log / "01LEFT" / "e0" / "home" / "agy" / ".gemini" / "t" / "transcript.jsonl"
    assert got.read_text(encoding="utf-8") == '{"a":1}\n'
    assert not (log / "01LEFT" / "e0" / "home" / "agy" / ".gemini" / "oauth-token").exists()
    # kept: the active run, the checks root, names that are not run ids, files
    for kept in ("taskrun/01ACTIVE/claude/s.jsonl", "taskrun/checks", "taskrun/odd.name", "taskrun/stray.txt",
                 "clones/01ACTIVE"):
        assert (tmp_path / kept).exists(), kept
    # the swept archive is an e<N> folder, so retention covers it
    assert housekeep.ARCHIVE_RE.match(housekeep.SWEPT)


def test_sweep_keeps_the_folder_when_the_archive_fails(tmp_path):
    home = _layout(tmp_path)
    sb = LocalSandbox(home)

    def archive(run_id, dest):
        if run_id == "01LEFT":
            raise OSError("disk full")
        return 0

    removed = housekeep.sweep_leftovers(sb, str(tmp_path / "log"), archive)
    assert (home / "01LEFT" / "agy" / ".gemini" / "t" / "transcript.jsonl").exists()
    assert str(home / "01EMPTY") in removed


def test_sweep_with_missing_roots_is_a_no_op(tmp_path):
    sb = LocalSandbox(tmp_path / "nope")
    assert housekeep.sweep_leftovers(sb, str(tmp_path / "log"), lambda r, d: 0,
                                     roots=(str(tmp_path / "x"),), check_root=str(tmp_path / "y")) == []


def test_stepmode_removes_the_snapshot_folder_after_the_run(tmp_path):
    from test_stepmode import Env

    e = Env(tmp_path)
    e.run(e.ctx(["ok one"]))
    assert e.done == ["01STEP00001"]
    assert not os.path.exists(os.path.join(str(tmp_path / "snap"), "01STEP00001"))
    assert not os.path.exists(e.sb.home_path("01STEP00001"))


def test_prune_removes_plan_meta_json_archive(tmp_path):
    log = tmp_path / "log"
    meta = log / "01PLAN" / "e1" / "meta.json"
    _touch(str(meta), NOW - 31 * DAY, text="{}")
    _age(str(log / "01PLAN" / "e1"), NOW - 31 * DAY)

    removed = housekeep.prune_archives(str(log), 30, now=NOW)

    assert [os.path.relpath(p, log).replace(os.sep, "/") for p in removed] == ["01PLAN/e1"]
    assert not meta.exists()


# ---- job 4: bare repo lock sweep

def test_sweep_bare_locks_removes_stale_git_locks_and_preserves_taskhub_lock(tmp_path, caplog):
    bare = tmp_path / "proj.git"
    other = tmp_path / "other.git"
    keep_files = [
        bare / "HEAD",
        bare / "taskhub.lock",
        bare / "refs" / "heads" / "main",
        bare / "refs" / "heads" / "taskhub.lock",
        bare / "objects" / "pack" / "pack-1.pack",
        other / "taskhub.lock",
    ]
    stale_files = [
        bare / "HEAD.lock",
        bare / "packed-refs.lock",
        bare / "refs" / "heads" / "main.lock",
        bare / "gc.pid",
        other / "config.lock",
    ]
    for p in keep_files + stale_files:
        _touch(str(p), NOW)

    with caplog.at_level("INFO", logger="taskworker.housekeep"):
        removed = housekeep.sweep_bare_locks([
            "",
            None,
            str(tmp_path / "missing.git"),
            str(bare / "HEAD"),  # regular file, not a dir
            str(bare),
            str(other),
        ])

    assert sorted(removed) == sorted(str(p) for p in stale_files)
    for p in stale_files:
        assert not p.exists(), p
    for p in keep_files:
        assert p.exists(), p
    assert any("removed 5 stale bare repo lock files" in rec.message for rec in caplog.records)


def test_sweep_bare_locks_handles_oserror_and_preserves_islink(tmp_path, monkeypatch, caplog):
    bare = tmp_path / "proj.git"
    busy = bare / "HEAD.lock"
    ok = bare / "gc.pid"
    sym = bare / "linked.lock"
    for p in (busy, ok, sym):
        _touch(str(p), NOW)

    real_islink = os.path.islink
    real_unlink = os.unlink

    monkeypatch.setattr(os.path, "islink", lambda p: True if str(p) == str(sym) else real_islink(p))

    def fake_unlink(p):
        if str(p) == str(busy):
            raise PermissionError("busy")
        real_unlink(p)

    monkeypatch.setattr(os, "unlink", fake_unlink)

    with caplog.at_level("WARNING", logger="taskworker.housekeep"):
        removed = housekeep.sweep_bare_locks([str(bare)])

    assert removed == [str(ok)]
    assert not ok.exists()
    assert busy.exists()
    assert sym.exists()
    assert any("PermissionError" in rec.message for rec in caplog.records)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")
def test_sweep_bare_locks_never_follows_symlinks(tmp_path):
    outside = tmp_path / "outside"
    _touch(str(outside / "HEAD.lock"), NOW)
    _touch(str(outside / "gc.pid"), NOW)

    bare = tmp_path / "proj.git"
    os.makedirs(str(bare))
    os.symlink(str(outside), str(bare / "linked-dir"))
    os.symlink(str(outside / "HEAD.lock"), str(bare / "HEAD.lock"))
    os.symlink(str(outside), str(tmp_path / "linked-root.git"))

    removed = housekeep.sweep_bare_locks([str(tmp_path / "linked-root.git"), str(bare)])

    assert removed == []
    assert (outside / "HEAD.lock").exists()
    assert (outside / "gc.pid").exists()
    assert os.path.islink(str(bare / "HEAD.lock"))


def test_main_startup_housekeep_sweeps_bare_locks(tmp_path, monkeypatch):
    from test_wire import GOOD

    cfg = json.loads(json.dumps(GOOD))
    bare = tmp_path / "proj.git"
    _touch(str(bare / "HEAD.lock"), NOW)
    _touch(str(bare / "taskhub.lock"), NOW)
    cfg["projects"]["proj"]["path"] = str(bare)

    allow_path = tmp_path / "allow.json"
    allow_path.write_text(json.dumps(cfg), encoding="utf-8")
    tok = tmp_path / "token"
    tok.write_text("worker-tok\n", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(taskworker.Worker, "run_forever", lambda self: None)
    monkeypatch.setattr(housekeep, "prune_archives", lambda *a, **k: [])
    monkeypatch.setattr(housekeep, "sweep_leftovers", lambda *a, **k: [])
    import wire as wire_mod
    monkeypatch.setattr(wire_mod, "build", lambda *a, **k: None)

    assert taskworker.main(["--allow", str(allow_path), "--token-file", str(tok),
                            "--url", "https://hub.example", "--log-dir", str(tmp_path / "logs")]) == 0
    assert not (bare / "HEAD.lock").exists()
    assert (bare / "taskhub.lock").exists()
