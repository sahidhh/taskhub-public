"""Push gate wired into worker/push.py (T3, T4, T5). All tokens here are FAKE."""
import base64
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import gitflow  # noqa: E402
import push as push_mod  # noqa: E402
import pushgate  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
from test_push import BRANCH, World, commit, git, write  # noqa: E402

TOKEN = "sk-ant-" + "oat01-" + "Qx7fKp2LmZ9vR4tYw8NbC3" + "hJdE6gUaS1oXiVn0MqPrTy"  # fake
RANDOM_BLOB = "kV3mQz9TqL7xWb2NcR8yHd4J" + "fS6gPa1UeZo5XiAt0MnBvC" + "Ht7LwKs2RqYe9DjFx4GpNu3ZcVb"  # fake high entropy text, 73 chars


class FakeNtfy:
    def __init__(self):
        self.sent = []

    def send(self, title, body):
        self.sent.append((title, body))
        return True


@pytest.fixture()
def w(tmp_path):
    world = World(tmp_path)
    world.pusher.scrubber = scrub.Scrubber([TOKEN])
    world.ntfy = FakeNtfy()
    world.pusher.ntfy = world.ntfy
    world.pusher.gitleaks = lambda blobs, log=None: "absent"
    return world


def b64(text):
    return base64.b64encode(text.encode()).decode()


def blob_exists(repo, oid):
    done = subprocess.run(["git", "--git-dir=" + repo, "cat-file", "-e", oid], capture_output=True)
    return done.returncode == 0


def no_trace(w, bundle=True):
    assert f"refs/heads/{BRANCH}" not in w.origin_refs()
    assert w.push_calls() == []
    assert git(w.bare, "rev-parse", "--verify", "-q", f"refs/taskhub/{w.run_id}/1", ok=False) == ""
    if bundle:
        assert not (w.tmp / "b1.bundle").exists()
    assert w.hub.cps == []


@pytest.mark.parametrize("name,text", [
    ("base64", b64(TOKEN)),
    ("base64 shifted", "zz" + b64("q" + TOKEN)),
    ("reversed", TOKEN[::-1]),
    ("rot13", __import__("codecs").encode(TOKEN, "rot13")),
    ("hex", TOKEN.encode().hex()),
    ("split", "-".join(TOKEN[i:i + 6] for i in range(0, len(TOKEN), 6))),
])
def test_encoded_token_in_a_blob_is_a_leak_and_the_objects_are_dropped(w, name, text):
    sha = w.step("notes.txt", f"build id: {text}\n")
    blob = git(w.work, "rev-parse", f"{sha}:notes.txt")
    with pytest.raises(scrub.Leak):
        w.push(sha)
    no_trace(w)
    assert not blob_exists(w.bare, blob)  # T5: gc --prune=now dropped the quarantined object
    assert not blob_exists(w.bare, sha)


def test_leak_in_a_commit_message_is_a_leak(w):
    sha = commit(w.work, "a.txt", "a\n", msg="fix\n\n" + b64(TOKEN))
    with pytest.raises(scrub.Leak):
        w.push(sha)
    no_trace(w)


def test_leak_in_a_path_name_is_a_leak(w):
    sha = w.step("dir/" + TOKEN[::-1] + ".txt", "x\n")
    with pytest.raises(scrub.Leak):
        w.push(sha)
    no_trace(w)


def craft_commit(w, header_line):
    """A commit object with one extra header, as a `git commit` cannot make it (T4)."""
    tree = git(w.work, "rev-parse", "HEAD^{tree}")
    parent = git(w.work, "rev-parse", "HEAD")
    body = (f"tree {tree}\nparent {parent}\nauthor t <t@e> 1700000000 +0000\ncommitter t <t@e> 1700000000 +0000\n"
            f"{header_line}\n\nmessage\n")
    done = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--literally", "--stdin"], cwd=w.work,
                          input=body.encode(), capture_output=True)
    assert done.returncode == 0, done.stderr
    sha = done.stdout.decode().strip()
    git(w.work, "update-ref", "refs/heads/taskhub", sha)
    return sha


def test_token_in_a_commit_header_is_a_leak(w):
    w.step("a.txt", "a\n")
    sha = craft_commit(w, "x-note " + b64(TOKEN))
    msg = git(w.work, "log", "-1", "--format=%B", sha)
    assert TOKEN not in msg and b64(TOKEN) not in msg  # the %B format hides the header: T4
    with pytest.raises(scrub.Leak):
        w.push(sha)
    no_trace(w)


def test_gpgsig_style_header_is_a_leak_when_it_holds_the_token(w):
    w.step("a.txt", "a\n")
    sha = craft_commit(w, "gpgsig " + b64(TOKEN)[::-1])
    with pytest.raises(scrub.Leak):
        w.push(sha)
    no_trace(w)


def test_unusual_commit_header_without_a_secret_is_a_hold(w):
    w.step("a.txt", "a\n")
    sha = craft_commit(w, "x-note hello")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.finishes == [{"result": "failed", "reason": pushgate.HOLD_REASON, "branch": None}]
    assert w.ntfy.sent == [("Push held", f"{w.run_id}: push held for review")]
    no_trace(w)


def test_high_entropy_blob_is_held_not_pushed(w):
    sha = w.step("data.txt", f"payload = '{RANDOM_BLOB}'\n")
    blob = git(w.work, "rev-parse", f"{sha}:data.txt")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.finishes == [{"result": "failed", "reason": pushgate.HOLD_REASON, "branch": None}]
    assert w.hub.releases == [] and w.hub.beats == []
    assert w.ntfy.sent == [("Push held", f"{w.run_id}: push held for review")]
    no_trace(w)
    assert not blob_exists(w.bare, blob)  # dropped after a hold too


def test_a_leak_sends_no_hold_alert(w):
    # a leak is raised as scrub.Leak: stepmode sends "Run blocked". The pusher itself sends no ntfy for it.
    sha = w.step("a.txt", b64(TOKEN) + "\n")
    with pytest.raises(scrub.Leak):
        w.push(sha)
    assert w.ntfy.sent == [] and w.hub.finishes == []


def test_hold_text_has_no_content(w):
    sha = w.step("data.txt", f"payload = '{RANDOM_BLOB}'\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    text = repr(w.hub.finishes) + repr(w.ntfy.sent)
    assert RANDOM_BLOB[:12] not in text


def test_entropy_only_counts_added_lines(w, monkeypatch):
    monkeypatch.setattr(pushgate, "ENTROPY_BITS", 99)  # let the seed commit in
    keep = f"keep = '{RANDOM_BLOB}'\n"
    seed = w.step("big.txt", keep)
    w.push(seed)
    monkeypatch.setattr(pushgate, "ENTROPY_BITS", 4.5)
    sha = commit(w.work, "big.txt", keep + "more = 1\n")  # the old line is not an addition
    w.push(sha, n=2)
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == sha
    sha2 = commit(w.work, "big.txt", keep + "more = 1\n" + f"new = '{RANDOM_BLOB[::-1]}'\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha2, n=3)


def test_merge_commit_with_an_encoded_token_in_the_merge_is_a_leak(w):
    git(w.work, "checkout", "-q", "-b", "side", w.c1)
    commit(w.work, "side.txt", "side\n", msg="side commit")
    git(w.work, "checkout", "-q", "taskhub")
    commit(w.work, "main_step.txt", "main\n", msg="main step")
    git(w.work, "merge", "--no-ff", "--no-commit", "side")
    write(w.work, "evil.txt", f"x {b64(TOKEN)[::-1]}\n")
    git(w.work, "add", "-A")
    git(w.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "merge side")
    merge_sha = git(w.work, "rev-parse", "HEAD")
    with pytest.raises(scrub.Leak):
        w.push(merge_sha)
    no_trace(w)


def test_token_hidden_in_a_side_commit_of_a_merge_is_a_leak(w):
    git(w.work, "checkout", "-q", "-b", "side", w.c1)
    commit(w.work, "side.txt", b64(TOKEN) + "\n", msg="side commit")
    git(w.work, "checkout", "-q", "taskhub")
    commit(w.work, "main_step.txt", "main\n", msg="main step")
    git(w.work, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-q", "-m", "merge", "side")
    merge_sha = git(w.work, "rev-parse", "HEAD")
    git(w.work, "rm", "-q", "side.txt")  # the final tree is clean: only the history holds the token
    git(w.work, "commit", "-q", "-m", "remove")
    final = git(w.work, "rev-parse", "HEAD")
    assert merge_sha != final
    with pytest.raises(scrub.Leak):
        w.push(final)
    no_trace(w)


def test_ordinary_diffs_pass_and_push(w):
    w.step("src/app.py", "def f(a, b):\n    return a + b\n")
    w.step("README.md", "# Title\n\nsome text. commit " + "452f41b6e0c1f2d3a4b5" + "c6d7e8f9a0b1c2d3e4f5\n")
    w.step("package-lock.json", '{"integrity": "sha512-' + ("kV3mQz9TqL7xWb2NcR8yHd4J" + "fS6gPa1UeZo5XiAt0MnBvC") * 2 + '"}\n')
    w.step("notes/short.txt", "fragment " + TOKEN[:12] + "\n")
    sha = w.step("empty.txt", "")
    w.push(sha)
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == sha
    assert w.hub.finishes == [] and w.ntfy.sent == []


def test_gate_runs_after_the_quarantine_fetch_and_before_the_push(w):
    sha = w.step("a.txt", "a\n")
    order = []
    real = w.pusher._gate

    def spy_gate(*a, **k):
        order.append("gate")
        assert git(w.bare, "rev-parse", "--verify", "-q", f"refs/taskhub/{w.run_id}/1") == sha
        assert w.push_calls() == []
        return real(*a, **k)
    w.pusher._gate = spy_gate
    w.push(sha)
    assert order == ["gate"]


def test_scanner_exception_fails_closed_as_a_hold(w, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(pushgate, "scan", boom)
    sha = w.step("a.txt", "a\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.finishes[0]["reason"] == pushgate.HOLD_REASON
    no_trace(w)


def test_git_failure_in_the_gate_fails_closed(w):
    sha = w.step("a.txt", "a\n")
    real = w.pusher.run

    def failing(argv, env, cwd=None, timeout=gitflow.GIT_TIMEOUT_S, input=None):
        if "cat-file" in argv:
            return 1, b"", "boom"
        return real(argv, env, cwd=cwd, timeout=timeout, input=input)
    w.pusher.run = failing
    with pytest.raises(push_mod.PushError):
        w.push(sha)
    assert w.push_calls() == []
    assert f"refs/heads/{BRANCH}" not in w.origin_refs()


def test_scrubber_is_still_required():
    with pytest.raises(TypeError):
        push_mod.Pusher(None, None, None, None)
    with pytest.raises(ValueError):
        push_mod.Pusher(None, None, None, None, scrubber=None)


def test_gitleaks_hit_is_a_leak_and_error_is_a_hold(w):
    sha = w.step("a.txt", "plain\n")
    w.pusher.gitleaks = lambda blobs, log=None: "hit"
    with pytest.raises(scrub.Leak):
        w.push(sha)
    no_trace(w)
    w2 = World(w.tmp / "second")
    w2.pusher.scrubber = scrub.Scrubber([TOKEN])
    w2.pusher.ntfy = FakeNtfy()
    w2.pusher.gitleaks = lambda blobs, log=None: "error"
    with pytest.raises(stepmode.PushStop):
        w2.push(w2.step("a.txt", "plain\n"))
    assert w2.hub.finishes[0]["reason"] == pushgate.HOLD_REASON


def test_gitleaks_receives_the_added_blobs(w):
    got = []
    w.pusher.gitleaks = lambda blobs, log=None: got.append(list(blobs)) or "clean"
    sha = w.step("a.txt", "hello gitleaks\n")
    w.push(sha)
    assert any(b"hello gitleaks" in blob for blob in got[0])


def test_bundle_ref_names_are_scanned(w):
    # the agent chose this ref name in its bundle. It is never pushed, but a name is a text channel too.
    sha = w.step("a.txt", "a\n")
    git(w.work, "branch", "x/" + b64(TOKEN).replace("=", "").replace("+", "-"), sha)
    with pytest.raises(scrub.Leak):
        w.push(sha)
    no_trace(w)


def test_gate_budget_exceeded_is_a_scan_timeout_hold(w):
    w.pusher.gate_budget = -1
    sha = w.step("a.txt", "a" + chr(10))
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.finishes[0]["reason"] == pushgate.HOLD_REASON
    no_trace(w)


def test_gate_exception_drops_the_quarantine_and_reraises(w, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(w.pusher, "_gate_sizes", boom)
    sha = w.step("a.txt", "a" + chr(10))
    with pytest.raises(RuntimeError):
        w.push(sha)
    no_trace(w)


def test_gate_read_truncated_output_is_a_push_error(w, monkeypatch):
    monkeypatch.setattr(w.pusher, "_git", lambda *a, **k: (0, b"abc", ""))
    with pytest.raises(push_mod.PushError):
        list(w.pusher._gate_read("bare", ["a" * 40]))


def test_diff_log_uses_first_parent_not_m(w, monkeypatch):
    seen = []
    real = w.pusher.run

    def spy(argv, env, **kw):
        if "log" in argv and "-p" in argv:
            seen.append(list(argv))
        return real(argv, env, **kw)

    monkeypatch.setattr(w.pusher, "run", spy)
    w.push(w.step("a.txt", "hello\n"))
    assert seen and all("--diff-merges=first-parent" in a and "-m" not in a for a in seen)


def test_diff_over_the_cap_is_a_hold(w, monkeypatch):
    monkeypatch.setattr(push_mod, "GATE_MAX_DIFF", 10)
    sha = w.step("a.txt", "hello\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.push_calls() == []
    assert w.ntfy.sent == [("Push held", f"{w.run_id}: push held for review")]


def test_bare_lock_is_exclusive_per_repo(tmp_path):
    import threading
    bare = str(tmp_path / "r.git")
    order = []
    with push_mod.bare_lock(bare):
        t = threading.Thread(target=lambda: (push_mod.bare_lock(bare).__enter__(), order.append("in")))
        t.daemon = True
        t.start()
        t.join(0.3)
        assert order == []  # second holder waits
        with push_mod.bare_lock(str(tmp_path / "other.git")):
            order.append("other")  # another repo is not blocked
    assert order == ["other"]


def test_push_step_holds_the_bare_lock_during_gate_and_gc(w, monkeypatch):
    held = []
    real = push_mod.bare_lock

    @push_mod.contextlib.contextmanager
    def spy(bare):
        with real(bare):
            held.append("on")
            try:
                yield
            finally:
                held.append("off")

    monkeypatch.setattr(push_mod, "bare_lock", spy)
    sha = w.step("data.txt", f"payload = '{RANDOM_BLOB}'\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert held == ["on", "off"]


def test_gc_failure_is_reported_as_objects_not_purged(w, monkeypatch, caplog):
    real = w.pusher.run

    def run(argv, env, **kw):
        if "gc" in argv:
            return 1, b"", "gc boom"
        return real(argv, env, **kw)

    monkeypatch.setattr(w.pusher, "run", run)
    sha = w.step("data.txt", f"payload = '{RANDOM_BLOB}'\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert "objects-not-purged" in caplog.text


def test_run_capped_kills_a_process_that_passes_the_cap():
    code_src = "import sys\nwhile True:\n    sys.stdout.buffer.write(b'x' * 65536); sys.stdout.buffer.flush()\n"
    code, out, err, over = gitflow.run_capped([sys.executable, "-c", code_src], os.environ.copy(), 100000, timeout=30)
    assert over and len(out) == 100001
    assert code != 0


def test_run_capped_returns_output_under_the_cap_unchanged():
    src = "import sys\nsys.stdout.buffer.write(b'abc' * 1000)\nsys.stderr.write('e' * 200000)\n"
    code, out, err, over = gitflow.run_capped([sys.executable, "-c", src], os.environ.copy(), 100000, timeout=30)
    assert (code, out, over) == (0, b"abc" * 1000, False)
    assert len(err) <= 500


def test_capped_runner_over_marker_holds_and_drops_quarantine(w):
    w.pusher.capped_run = lambda argv, env, cap: (-9, b"x", "", True)
    sha = w.step("a.txt", "hello\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    no_trace(w)
    assert w.ntfy.sent == [("Push held", f"{w.run_id}: push held for review")]


class FakeFcntl:
    LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8

    def __init__(self, busy=True):
        self.busy, self.calls = busy, []

    def flock(self, fd, op):
        self.calls.append(op)
        if op & self.LOCK_NB and self.busy:
            raise BlockingIOError()


def test_bare_lock_flock_times_out_with_lock_timeout(tmp_path, monkeypatch):
    fake = FakeFcntl(busy=True)
    monkeypatch.setattr(push_mod, "fcntl", fake)
    now = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    with pytest.raises(push_mod.PushHeld) as ei:
        with push_mod.bare_lock(str(tmp_path / "r.git"), deadline_s=1, clock=lambda: now[0], sleep=sleep):
            pytest.fail("must not get the lock")
    assert ei.value.kinds == ("lock-timeout",)
    assert sleeps and all(s == push_mod.LOCK_POLL_S for s in sleeps)
    assert fake.LOCK_UN not in fake.calls


def test_bare_lock_flock_gets_the_lock_after_a_retry(tmp_path, monkeypatch):
    fake = FakeFcntl(busy=True)
    monkeypatch.setattr(push_mod, "fcntl", fake)
    ran = []

    def sleep(s):
        fake.busy = False

    with push_mod.bare_lock(str(tmp_path / "r.git"), deadline_s=5, sleep=sleep):
        ran.append(1)
    assert ran == [1] and fake.calls[-1] == fake.LOCK_UN


def test_bare_lock_thread_fallback_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(push_mod, "fcntl", None)
    bare = str(tmp_path / "r.git")
    with push_mod.bare_lock(bare):
        with pytest.raises(push_mod.PushHeld) as ei:
            with push_mod.bare_lock(bare, deadline_s=0.05):
                pytest.fail("must not get the lock")
    assert ei.value.kinds == ("lock-timeout",)


def test_lock_deadline_is_under_the_fence(monkeypatch):
    assert push_mod.lock_deadline_s() == push_mod.FENCE_S - 60 < push_mod.FENCE_S
    monkeypatch.setattr(push_mod, "FENCE_S", 30)
    assert push_mod.lock_deadline_s() == 5


def test_lock_timeout_is_a_normal_hold(w, monkeypatch):
    @push_mod.contextlib.contextmanager
    def busy(bare, **kw):
        raise push_mod.PushHeld(["lock-timeout"])
        yield

    monkeypatch.setattr(push_mod, "bare_lock", busy)
    sha = w.step("a.txt", "hello\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.push_calls() == []
    assert w.hub.finishes == [{"result": "failed", "reason": pushgate.LOCK_BUSY_REASON, "branch": None}]
    assert w.ntfy.sent == [("Push delayed", f"{w.run_id}: {pushgate.LOCK_BUSY_NTFY}")]


def test_bare_lock_file_is_inside_an_existing_bare_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(push_mod, "fcntl", FakeFcntl(busy=False))
    bare = tmp_path / "r.git"
    bare.mkdir()
    with push_mod.bare_lock(str(bare)):
        pass
    assert (bare / "taskhub.lock").exists()
    assert not (tmp_path / "r.git.taskhub.lock").exists()


def test_bare_lock_file_is_adjacent_when_the_dir_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(push_mod, "fcntl", FakeFcntl(busy=False))
    with push_mod.bare_lock(str(tmp_path / "r.git")):
        pass
    assert (tmp_path / "r.git.taskhub.lock").exists()


def test_bare_lock_opens_with_nofollow(tmp_path, monkeypatch):
    monkeypatch.setattr(push_mod, "fcntl", FakeFcntl(busy=False))
    monkeypatch.setattr(os, "O_NOFOLLOW", 0x40000, raising=False)
    flags = []
    real = os.open
    monkeypatch.setattr(push_mod.os, "open", lambda p, f, m=0o777: (flags.append(f), real(p, f & ~0x40000, m))[1])
    with push_mod.bare_lock(str(tmp_path / "r.git")):
        pass
    assert flags and flags[0] & 0x40000


def test_gc_and_prune_run_inside_the_lock(w, monkeypatch):
    order = []
    real_lock, real_prune, real_drop = push_mod.bare_lock, push_mod.prune_fetched, w.pusher._drop_quarantine

    @push_mod.contextlib.contextmanager
    def spy(bare, **kw):
        with real_lock(bare, **kw):
            order.append("lock-on")
            try:
                yield
            finally:
                order.append("lock-off")

    def prune(*a, **kw):
        order.append("prune")
        return real_prune(*a, **kw)

    def drop(*a, **kw):
        order.append("gc")
        return real_drop(*a, **kw)

    monkeypatch.setattr(push_mod, "bare_lock", spy)
    monkeypatch.setattr(push_mod, "prune_fetched", prune)
    monkeypatch.setattr(w.pusher, "_drop_quarantine", drop)
    sha = w.step("data.txt", f"payload = '{RANDOM_BLOB}'\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert order == ["lock-on", "prune", "gc", "lock-off"]


def test_gate_own_over_size_cap_branch(w):
    """Only the gate diff read reports over the cap; the scrub read passes."""
    seen = []
    real = w.pusher.run

    def capped(argv, env, cap):
        gate = "-U0" in argv
        seen.append(gate)
        code, out, _ = real(argv, env)
        return code, out, "", gate

    w.pusher.capped_run = capped
    sha = w.step("a.txt", "hello\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert seen == [False, True]  # the scrub read came first and passed, the gate read held
    no_trace(w)
    assert w.ntfy.sent == [("Push held", f"{w.run_id}: push held for review")]


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX only")
def test_run_capped_timeout_kills_a_grandchild_that_holds_the_pipe():
    import time
    start = time.monotonic()
    code, out, err, over = gitflow.run_capped(["sh", "-c", "sleep 30 & wait"], os.environ.copy(), 100000, timeout=2)
    assert time.monotonic() - start < 10

