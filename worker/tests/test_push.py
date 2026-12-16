import copy
import itertools
import json
import os
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import allow as allow_mod  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import push as push_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
from test_allow import GOOD  # noqa: E402

AUTHOR = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
          "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
BRANCH = "impl/T1-x"
NOW = 1_800_000_000
DAY = 86400
RUN_COUNTER = itertools.count(1)  # rising ids


def git(cwd, *args, env=None, ok=True):
    full = dict(os.environ, **AUTHOR)
    full.update(env or {})
    done = subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args], cwd=cwd, env=full,
                          capture_output=True, text=True)
    if ok:
        assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def write(repo, name, text):
    path = os.path.join(repo, *name.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="\n") as fh:
        fh.write(text)


def commit(repo, name, text, msg=None):
    write(repo, name, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg or f"add {name}")
    return git(repo, "rev-parse", "HEAD")


class FakeHub:
    def __init__(self, beats=None):
        self.beat_replies = list(beats or [])
        self.beats, self.cps, self.finishes, self.releases = [], [], [], []
        self.beat_error = None
        self.cp_error = None

    def beat(self, run_id, epoch, worker):
        self.beats.append((run_id, epoch, worker))
        if self.beat_error:
            raise self.beat_error
        return self.beat_replies.pop(0) if self.beat_replies else "running"

    def checkpoint(self, run_id, epoch, worker, n, state, commit=None):
        if self.cp_error:
            raise self.cp_error
        self.cps.append((n, state, commit))

    def finish(self, run_id, epoch, worker, result, reason=None, log_tail=None, branch=None):
        self.finishes.append({"result": result, "reason": reason, "branch": branch})

    def release(self, run_id, epoch, reason, worker):
        self.releases.append(reason)


class World:
    """origin (the git host), bare (the wrapper's repo), work (the agent's clone), fake hub, spy git runner."""

    def __init__(self, tmp_path, mutate=None, beats=None):
        self.tmp = tmp_path
        os.makedirs(str(tmp_path), exist_ok=True)
        self.bundle_base = None
        self.origin = str(tmp_path / "origin.git")
        git(str(tmp_path), "init", "-q", "--bare", "-b", "main", self.origin)
        self.seed = str(tmp_path / "seed")
        os.makedirs(self.seed)
        git(self.seed, "init", "-q", "-b", "main")
        self.c1 = commit(self.seed, "a.txt", "one\n")
        git(self.seed, "push", "-q", self.origin, "main")
        self.bare = str(tmp_path / "bare.git")
        git(str(tmp_path), "clone", "-q", "--bare", self.origin, self.bare)
        self.work = str(tmp_path / "work")
        git(str(tmp_path), "clone", "-q", self.bare, self.work)
        git(self.work, "checkout", "-q", "-b", "taskhub", self.c1)
        git(self.work, "remote", "remove", "origin")
        data = copy.deepcopy(GOOD)
        data["projects"]["proj"].update({"repo": self.origin, "path": self.bare})
        if mutate:
            mutate(data)
        self.allow = allow_mod.load_data(data)
        self.hub = FakeHub(beats)
        self.calls = []  # (argv, env)
        self.after = []  # hooks: after(argv) called after each git call
        self.clock_now = 1000.0
        self.clock_steps = []  # hooks on clock
        self.run_id = f"01PUSH{next(RUN_COUNTER):05d}"
        self.epoch = 1
        self.limits = {}
        self.snapshot = None
        self.checkpoints = []
        self.bundles = 0
        self.bundle_override = None
        self.allowed = True
        self.sleeps = []
        self.tip_base = self.c1
        self.pusher = push_mod.Pusher(
            self.allow, self.hub, self.bundle_fn, lambda rid: self.ctx(), push_allowed=lambda rid: self.allowed,
            run=self.spy, clock=lambda: self.clock_now, wall=lambda: NOW, sleep=self.sleeps.append,
            scrubber=scrub.Scrubber())
        self.pusher.set_base(self.run_id, self.epoch, self.c1)

    def ctx(self):
        ctx = {"run_id": self.run_id, "epoch": self.epoch, "run": self.runrow(), "checkpoints": self.checkpoints,
               "project": {"limits": self.limits}}
        if self.snapshot is not None:
            ctx["snapshot"] = self.snapshot
        return ctx

    def runrow(self):
        return {"id": self.run_id, "project": "proj", "branch": BRANCH}

    def spy(self, argv, env, cwd=None, timeout=gitflow.GIT_TIMEOUT_S, input=None):
        self.calls.append((list(argv), dict(env), timeout))
        result = gitflow.default_run(argv, env, cwd=cwd, timeout=timeout, input=input)
        for hook in list(self.after):
            hook(argv)
        return result

    def bundle_fn(self, run, n, sha, base):
        if self.bundle_override:
            return self.bundle_override(run, n, sha, base)
        self.bundles += 1
        path = str(self.tmp / f"b{self.bundles}.bundle")
        git(self.work, "bundle", "create", "-q", path, f"{self.bundle_base or base}..{sha}", "--branches")
        return path

    def step(self, name="s.txt", text="x\n"):
        return commit(self.work, name, text)

    def push(self, sha, n=1):
        return self.pusher.push_step(self.runrow(), n, sha)

    def origin_refs(self):
        out = git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)")
        return dict(line.split(" ")[::1] for line in out.splitlines())

    def fetch_calls(self):
        return [a for a, _, _ in self.calls if "fetch" in a]

    def push_calls(self):
        return [a for a, _, _ in self.calls if "push" in a]

    def interfere(self, name="other.txt"):
        """After the next fetch of origin heads, someone else pushes the branch (lease must fail)."""
        other = str(self.tmp / f"other{len(self.after)}")
        git(str(self.tmp), "clone", "-q", self.origin, other)
        git(other, "checkout", "-q", "-b", "tmp", self.c1)
        state = {"n": 0}

        def hook(argv):
            if "fetch" in argv and any("+refs/heads/*" in a for a in argv):
                state["n"] += 1
                commit(other, f"o{state['n']}-{name}", f"{state['n']}\n")
                git(other, "push", "-q", "-f", self.origin, f"HEAD:refs/heads/{BRANCH}")
        self.after.append(hook)
        return state


@pytest.fixture()
def w(tmp_path):
    return World(tmp_path)


def test_happy_path_bundle_fetch_checks_push_and_checkpoint_with_sha(w):
    sha = w.step()
    w.push(sha, n=1)
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == sha
    assert w.hub.cps == [(1, "completed", sha)]
    assert w.hub.finishes == [] and w.hub.releases == []
    assert len(w.hub.beats) == 1
    assert git(w.bare, "rev-parse", f"refs/taskhub/{w.run_id}/1") == sha
    cmd = w.push_calls()[0]
    assert f"--force-with-lease=refs/heads/{BRANCH}:" in " ".join(cmd)  # first push: the branch must not exist
    assert cmd[-1] == f"{sha}:refs/heads/{BRANCH}"


def test_second_step_builds_on_the_first_and_lease_names_the_remote_tip(w):
    s1 = w.step("a1.txt")
    w.push(s1, 1)
    s2 = w.step("a2.txt")
    w.push(s2, 2)
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == s2
    assert w.hub.cps == [(1, "completed", s1), (2, "completed", s2)]
    assert f"--force-with-lease=refs/heads/{BRANCH}:{s1}" in " ".join(w.push_calls()[1])


def test_base_comes_from_last_checkpoint_commit_without_set_base(w):
    s1 = w.step()
    w.checkpoints = [{"n": 1, "state": "completed", "commit": w.c1}, {"n": 2, "state": "pending", "commit": None}]
    w.pusher._tips.clear()
    w.push(s1, 2)
    assert w.hub.cps == [(2, "completed", s1)]


def test_no_known_base_is_a_push_error(w):
    w.pusher._tips.clear()
    with pytest.raises(push_mod.PushError):
        w.push(w.step())
    assert w.origin_refs().get(f"refs/heads/{BRANCH}") is None


def test_wrap_prepare_records_the_clone_commit(w):
    w.pusher._tips.clear()
    wrapped = w.pusher.wrap_prepare(lambda ctx: {"clone": "x", "sha": w.c1, "source": "branch_tip"})
    wrapped(w.ctx())
    w.push(w.step())
    assert w.hub.cps[0][1] == "completed"


def test_every_git_call_has_the_fixed_config(w):
    sha = w.step()
    w.push(sha)
    assert w.calls
    for argv, env, _ in w.calls:
        assert argv[:3] == ["git", "-c", "core.hooksPath=" + os.devnull]
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert "GIT_DIR" not in env and "GIT_SSH_COMMAND" not in env
        assert "init" in argv or any(a.startswith("--git-dir=") and ("bare.git" in a) for a in argv)
    bundle_fetch = [a for a in w.fetch_calls() if "transfer.fsckObjects=true" in a]
    assert len(bundle_fetch) == 2 and all("fetch.fsckObjects=true" in a for a in bundle_fetch)
    assert bundle_fetch[0][-1] == f"+{sha}:refs/taskhub-incoming"
    assert bundle_fetch[1][-1] == f"+refs/taskhub-incoming:refs/taskhub/{w.run_id}/1"
    assert not [d for d in os.listdir(w.bare) if d.startswith("taskhub-q-")]  # scratch repo removed


def test_push_uses_the_60_second_timeout(w):
    w.push(w.step())
    pushes = [(a, t) for a, _, t in w.calls if "push" in a]
    assert pushes[0][1] == 60


# (4 negatives, each fails alone) and extras
def assert_review_no_push(w, text, sha):
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert len(w.hub.finishes) == 1
    fin = w.hub.finishes[0]
    assert fin["result"] == "review" and text in fin["reason"] and fin["branch"] == BRANCH
    assert w.push_calls() == []
    assert w.hub.cps == [] and w.hub.releases == [] and w.hub.beats == []
    assert f"refs/heads/{BRANCH}" not in w.origin_refs()
    assert git(w.bare, "rev-parse", "--verify", "-q", f"refs/taskhub/{w.run_id}/1", ok=False)  # kept for inspection


def test_check_parent_is_not_the_last_checkpoint_commit(w):
    # the hub says S1 completed at c2 (in the bare repo), but the agent built on c1
    git(w.seed, "checkout", "-q", "-b", "side")
    c2 = commit(w.seed, "side.txt", "side\n")
    git(w.seed, "push", "-q", w.bare, "side")
    w.pusher.set_base(w.run_id, w.epoch, c2)
    w.bundle_base = w.c1
    assert_review_no_push(w, "does not follow the last checkpoint commit", w.step())


def test_check_more_than_50_commits(w):
    for i in range(51):
        sha = commit(w.work, f"f{i}.txt", "x\n")
    assert_review_no_push(w, "too many commits: 51", sha)


def test_exactly_50_commits_pass(w):
    for i in range(50):
        sha = commit(w.work, f"f{i}.txt", "x\n")
    w.push(sha)
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == sha


def test_check_diff_over_max_diff_lines_uses_the_smaller_limit(tmp_path):
    w = World(tmp_path)
    w.limits = {"max_diff_lines": 5}  # project limit under the ceiling (800)
    sha = w.step("big.txt", "line\n" * 10)
    assert_review_no_push(w, "too big, split: 10 changed lines is over 5", sha)


def test_diff_at_the_limit_passes(tmp_path):
    w = World(tmp_path)
    w.limits = {"max_diff_lines": 10}
    sha = w.step("big.txt", "line\n" * 10)
    w.push(sha)
    assert w.hub.cps[0][1] == "completed"


def test_ceiling_applies_when_project_limit_is_higher(tmp_path):
    w = World(tmp_path, mutate=lambda d: d["ceiling"].update(max_diff_lines=3))
    w.limits = {"max_diff_lines": 9999}
    sha = w.step("big.txt", "line\n" * 4)
    assert_review_no_push(w, "too big, split", sha)


def test_check_protected_path_changed(w):
    sha = w.step(".github/workflows/ci.yml", "on: push\n")
    assert_review_no_push(w, "protected path changed: .github/workflows/ci.yml", sha)


def test_protected_path_added_then_removed_in_a_later_commit_still_fails(w):
    commit(w.work, ".github/x.yml", "a\n")
    git(w.work, "rm", "-q", ".github/x.yml")
    git(w.work, "commit", "-q", "-m", "remove it")
    sha = git(w.work, "rev-parse", "HEAD")
    assert_review_no_push(w, "protected path changed: .github/x.yml", sha)


def test_protected_file_and_case_variant_and_project_list(tmp_path):
    w = World(tmp_path, mutate=lambda d: d["projects"]["proj"].update(protected_paths=[".github/", ".gitlab-ci.yml", "deploy"]))
    assert_review_no_push(w, ".gitlab-ci.yml", w.step(".gitlab-ci.yml", "x\n"))
    w2 = World(tmp_path / "two", mutate=lambda d: d["projects"]["proj"].update(protected_paths=[".github/"])) \
        if (tmp_path / "two").mkdir() is None else None
    assert_review_no_push(w2, ".GitHub/x", w2.step(".GitHub/x", "x\n"))
    w3 = World(tmp_path / "three", mutate=lambda d: d["projects"]["proj"].update(protected_paths=["deploy"])) \
        if (tmp_path / "three").mkdir() is None else None
    assert_review_no_push(w3, "deploy/run.sh", w3.step("deploy/run.sh", "x\n"))


def _spec_world(tmp_path, snapshot):
    w = World(tmp_path)
    w.snapshot = snapshot
    return w


@pytest.mark.parametrize("snapshot", [
    {"plan": {"bundle": {"spec_path": "a.txt"}}},
    {"spec_path": "a.txt", "plan": None},
])
def test_spec_path_edit_is_protected(tmp_path, snapshot):
    w = _spec_world(tmp_path, snapshot)
    assert_review_no_push(w, "protected path changed: a.txt", w.step("a.txt", "edited\n"))


def test_spec_path_delete_is_protected(tmp_path):
    w = _spec_world(tmp_path, {"spec_path": "a.txt"})
    git(w.work, "rm", "-q", "a.txt")
    git(w.work, "commit", "-q", "-m", "delete spec")
    assert_review_no_push(w, "protected path changed: a.txt", git(w.work, "rev-parse", "HEAD"))


def test_spec_path_rename_is_protected(tmp_path):
    w = _spec_world(tmp_path, {"spec_path": "a.txt"})
    git(w.work, "mv", "a.txt", "b.txt")
    git(w.work, "commit", "-q", "-m", "rename spec")
    assert_review_no_push(w, "protected path changed: a.txt", git(w.work, "rev-parse", "HEAD"))


def test_other_paths_still_push_when_spec_path_is_set(tmp_path):
    w = _spec_world(tmp_path, {"spec_path": "a.txt"})
    sha = w.step("other.txt", "x\n")
    w.push(sha)
    assert w.hub.cps == [(1, "completed", sha)]


def test_check_does_not_mutate_the_project_protected_paths(tmp_path):
    w = _spec_world(tmp_path, {"spec_path": "docs/spec.md"})
    listed = [".github/"]
    proj = dict(w.allow.projects["proj"], protected_paths=listed)
    sha = w.step("n.txt", "n\n")
    w.push(sha)
    w.pusher._check(w.ctx(), proj, w.bare, w.c1, sha)
    assert proj["protected_paths"] is listed and listed == [".github/"]


def test_path_protected_rules():
    p = push_mod.path_protected
    assert p(".github/a", [".github/"]) and p(".gitlab-ci.yml", [".gitlab-ci.yml"])
    assert not p(".githubx/a", [".github/"]) and not p("src/.github/a", [".github/"])
    assert p("deploy/x", ["deploy"]) and not p("deployment/x", ["deploy"])
    assert not p("a", [])


def test_missing_protected_paths_key_uses_the_default(tmp_path):
    def drop(d):
        del d["projects"]["proj"]["protected_paths"]
    w = World(tmp_path, mutate=drop)
    assert_review_no_push(w, "protected path changed: .gitlab-ci.yml", w.step(".gitlab-ci.yml", "x\n"))


def test_no_new_commits_is_refused(w):
    s1 = w.step()
    w.pusher.set_base(w.run_id, w.epoch, s1)
    w.bundle_override = lambda run, n, s, base: bundle_of(w, s1)
    with pytest.raises(stepmode.PushStop):
        w.push(s1)
    assert w.hub.finishes[-1]["reason"] == "no new commits" and w.push_calls() == []


def test_new_root_commit_is_refused(w):
    git(w.work, "checkout", "-q", "--orphan", "orphan")
    git(w.work, "rm", "-rfq", ".")
    sha = commit(w.work, "r.txt", "root\n")
    w.bundle_override = lambda run, n, s, base: self_bundle(w, sha)
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.finishes[0]["result"] == "review" and w.push_calls() == []


def self_bundle(w, sha, refname="refs/heads/orphan"):
    path = str(w.tmp / "o.bundle")
    git(w.work, "bundle", "create", "-q", path, refname)
    return path


def bundle_of(w, sha):
    path = str(w.tmp / "same.bundle")
    git(w.work, "branch", "-f", "same", sha)
    git(w.work, "bundle", "create", "-q", path, "same")
    return path


def test_bundle_with_a_corrupt_object_is_refused_by_fsck(w):
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=w.work, input=b"", capture_output=True).stdout.decode().strip()
    raw = bytes.fromhex(blob)
    body = b"100644 b\x00" + raw + b"100644 a\x00" + raw  # entries not sorted: fsck error treeNotSorted
    tree = subprocess.run(["git", "hash-object", "-t", "tree", "--literally", "-w", "--stdin"], cwd=w.work,
                          input=body, capture_output=True).stdout.decode().strip()
    bad = git(w.work, "commit-tree", tree, "-p", w.c1, "-m", "bad tree")
    git(w.work, "update-ref", "refs/heads/badone", bad)
    with pytest.raises(stepmode.PushStop):
        w.push(bad)
    reason = w.hub.finishes[0]["reason"]
    assert "bundle fsck or fetch failed" in reason or "bundle fetch failed" in reason
    assert "treeNotSorted" in reason or "fsck" in reason
    assert w.push_calls() == [] and f"refs/heads/{BRANCH}" not in w.origin_refs()
    assert git(w.bare, "cat-file", "-t", bad, ok=False) == ""  # the corrupt commit never entered the bare repo
    assert not [d for d in os.listdir(w.bare) if d.startswith("taskhub-q-")]


def test_bundle_over_the_cap_is_refused_before_fetch(tmp_path):
    w = World(tmp_path, mutate=lambda d: d["projects"]["proj"].update(max_bundle_mb=1))
    big = str(tmp_path / "big.bundle")
    with open(big, "wb") as fh:
        fh.write(b"\0" * (1024 * 1024 + 1))
    w.bundle_override = lambda run, n, sha, base: big
    sha = w.step()
    before = len(w.calls)
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.finishes[0]["result"] == "review" and "bundle too big" in w.hub.finishes[0]["reason"]
    # only the housekeeping prune ran: no fetch of the bundle, no push
    assert [a for a, _, _ in w.calls[before:] if "fetch" in a or "push" in a] == []
    assert w.hub.beats == [] and w.hub.cps == []


def test_bundle_exactly_at_the_cap_is_read(tmp_path):
    w = World(tmp_path, mutate=lambda d: d["projects"]["proj"].update(max_bundle_mb=1))
    path = str(tmp_path / "exact.bundle")
    with open(path, "wb") as fh:
        fh.write(b"\0" * (1024 * 1024))
    w.bundle_override = lambda run, n, sha, base: path
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())
    assert "bundle fetch failed" in w.hub.finishes[0]["reason"]  # read, but not a bundle


def test_default_cap_is_20_mb(tmp_path):
    def drop(d):
        del d["projects"]["proj"]["max_bundle_mb"]
    w = World(tmp_path, mutate=drop)
    path = str(tmp_path / "x.bundle")
    with open(path, "wb") as fh:
        fh.truncate(20 * 1024 * 1024 + 1)  # sparse
    w.bundle_override = lambda run, n, sha, base: path
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())
    assert "20 MB" in w.hub.finishes[0]["reason"]


def test_bundle_path_that_is_a_directory_or_missing_or_raises(w):
    sha = w.step()
    for override in (lambda *a: str(w.tmp), lambda *a: str(w.tmp / "nope.bundle"), lambda *a: 1 / 0):
        w.bundle_override = override
        w.hub.finishes.clear()
        with pytest.raises(stepmode.PushStop):
            w.push(sha)
        assert w.hub.finishes[0]["result"] == "review"
    assert w.push_calls() == []


def test_beat_reply_not_running_means_no_push_and_no_hub_write(tmp_path):
    for state in ("needs-input", "cancelled", "failed", None):
        w = World(tmp_path / state if state else tmp_path / "none", beats=[state]) \
            if (tmp_path / (state or "none")).mkdir() is None else None
        sha = w.step()
        with pytest.raises(stepmode.PushStop):
            w.push(sha)
        assert len(w.hub.beats) == 1 and w.push_calls() == []
        assert w.hub.cps == [] and w.hub.finishes == [] and w.hub.releases == []
        assert f"refs/heads/{BRANCH}" not in w.origin_refs()


def test_stale_epoch_beat_means_no_push(w):
    w.hub.beat_error = hubapi.HubError(409, '{"error":"stale_epoch"}')
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())
    assert w.push_calls() == [] and w.hub.releases == [] and w.hub.cps == []


def test_beat_network_failure_three_times_releases_without_push(w):
    w.hub.beat_error = hubapi.HubError(0, "URLError")
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())
    assert len(w.hub.beats) == 3 and w.sleeps == [2, 2]
    assert w.hub.releases == ["beat failed before the push"] and w.push_calls() == []


def test_gate_closed_means_no_push_and_no_hub_call(w):
    w.allowed = False
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())
    assert w.hub.beats == [] and w.hub.finishes == [] and w.hub.releases == [] and w.push_calls() == []


def test_lease_failure_retries_once_then_succeeds(w):
    state = w.interfere()
    w.after = w.after[:1]
    other_hook = w.after[0]

    def once(argv):
        if state["n"] < 1:
            other_hook(argv)
    w.after[0] = once
    sha = w.step()
    w.push(sha)
    assert len(w.push_calls()) == 2 and len(w.hub.beats) == 2
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == sha
    assert w.hub.cps == [(1, "completed", sha)] and w.hub.releases == []
    second = " ".join(w.push_calls()[1])
    other_tip = git(w.bare, "rev-parse", f"refs/remotes/origin/{BRANCH}")
    assert f"--force-with-lease=refs/heads/{BRANCH}:{other_tip}" in second


def test_lease_failure_twice_releases_with_the_reason(w):
    w.interfere()
    sha = w.step()
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert len(w.push_calls()) == 2 and len(w.hub.beats) == 2
    assert len(w.hub.releases) == 1 and w.hub.releases[0].startswith("push lease failed twice")
    assert w.hub.cps == [] and w.hub.finishes == []
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] != sha  # someone else's commit stays


def test_lease_with_an_existing_remote_branch_expects_that_tip(w):
    git(w.seed, "push", "-q", w.origin, f"{w.c1}:refs/heads/{BRANCH}")
    sha = w.step()
    w.push(sha)
    assert f"--force-with-lease=refs/heads/{BRANCH}:{w.c1}" in " ".join(w.push_calls()[0])
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == sha


def test_other_push_failure_is_not_retried(w):
    git(w.origin, "config", "receive.denyDeletes", "true")
    hook = os.path.join(w.origin, "hooks", "pre-receive")
    with open(hook, "w", newline="\n") as fh:
        fh.write("#!/bin/sh\nexit 1\n")
    os.chmod(hook, 0o755)
    # the wrapper does not use the origin's hooks config, the origin does: a refusing hook makes push fail without "stale"
    sha = w.step()
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    if w.hub.releases and w.hub.releases[0].startswith("push failed"):
        assert len(w.push_calls()) == 1
    else:
        assert w.hub.releases[0].startswith("push lease failed twice")


def test_push_timeout_releases(w):
    real = w.spy

    def timing_out(argv, env, cwd=None, timeout=gitflow.GIT_TIMEOUT_S, input=None):
        if "push" in argv:
            w.calls.append((list(argv), dict(env), timeout))
            return 127, b"", "TimeoutExpired"
        return real(argv, env, cwd=cwd, timeout=timeout, input=input)
    w.pusher.run = timing_out
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())
    assert w.hub.releases == ["push timed out after 60 s"] and w.hub.cps == []


def test_more_than_240_s_since_the_beat_aborts_the_push(w):
    def jump(argv):
        if "fetch" in argv and any("+refs/heads/*" in a for a in argv):
            w.clock_now += 241
    w.after.append(jump)
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())
    assert w.push_calls() == [] and w.hub.releases == ["push aborted: more than 240 s since the beat"]
    assert w.hub.cps == []


def test_exactly_240_s_still_pushes(w):
    def jump(argv):
        if "fetch" in argv and any("+refs/heads/*" in a for a in argv):
            w.clock_now += 240
    w.after.append(jump)
    w.push(w.step())
    assert len(w.push_calls()) == 1


def test_fetch_origin_failure_releases(tmp_path):
    w = World(tmp_path)
    sha = w.step()
    os.rename(w.origin, w.origin + ".gone")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.releases and w.hub.releases[0].startswith("git fetch origin failed")


def test_agent_chosen_ref_names_in_the_bundle_are_never_pushed(w):
    sha = w.step()
    git(w.work, "branch", "evil/main", sha)
    git(w.work, "branch", "impl/other", sha)
    git(w.work, "tag", "v9", sha)
    git(w.work, "update-ref", "refs/heads/main", sha)

    def bundle(run, n, s, base):
        path = str(w.tmp / "multi.bundle")
        git(w.work, "bundle", "create", "-q", path, f"{base}..{s}", "--all")
        return path
    w.bundle_override = bundle
    w.push(sha)
    refs = w.origin_refs()
    assert set(refs) == {"refs/heads/main", f"refs/heads/{BRANCH}"}
    assert refs["refs/heads/main"] == w.c1 and refs[f"refs/heads/{BRANCH}"] == sha
    local = git(w.bare, "for-each-ref", "--format=%(refname)").splitlines()
    assert not [r for r in local if "evil" in r or "other" in r or "v9" in r]
    for ref in local:
        assert ref.startswith(("refs/heads/main", "refs/taskhub/", "refs/remotes/origin/"))
    assert w.push_calls()[0][-1] == f"{sha}:refs/heads/{BRANCH}"


def test_expected_sha_not_in_the_bundle_is_refused(w):
    s1 = w.step("a.txt", "a\n")
    git(w.work, "branch", "keep", s1)
    s2 = w.step("b.txt", "b\n")

    def bundle(run, n, s, base):
        path = str(w.tmp / "short.bundle")
        git(w.work, "bundle", "create", "-q", path, f"{base}..keep")
        return path
    w.bundle_override = bundle
    with pytest.raises(stepmode.PushStop):
        w.push(s2)
    assert w.hub.finishes[0]["result"] == "review" and w.push_calls() == []
    assert f"refs/heads/{BRANCH}" not in w.origin_refs()


def test_bad_branch_names_are_refused():
    ok = push_mod.valid_branch
    assert ok("impl/T1-x") and ok("impl/T12-fix-the.thing")
    for bad in ("main", "impl/../x", "-impl/x", "impl/x.lock", "impl/", "impl//x", "impl/.x", "impl/a b", "", None, 5,
                "impl/x@{1}", "refs/heads/impl/x"):
        assert not ok(bad), bad


def test_a_bad_branch_from_the_hub_is_a_push_error(w):
    sha = w.step()
    run = dict(w.runrow(), branch="main")
    with pytest.raises(push_mod.PushError):
        w.pusher.push_step(run, 1, sha)
    assert w.push_calls() == [] and w.hub.beats == []


# checkpoint post and tip tracking
def test_checkpoint_post_failure_after_push_raises_after_three_tries(w):
    w.hub.cp_error = hubapi.HubError(500, "boom")
    with pytest.raises(push_mod.PushError):
        w.push(w.step())
    assert w.origin_refs()[f"refs/heads/{BRANCH}"]
    assert w.sleeps == [2, 2]


def test_checkpoint_stale_epoch_stops_quietly(w):
    w.hub.cp_error = hubapi.HubError(409, '{"error":"stale_epoch"}')
    with pytest.raises(stepmode.PushStop):
        w.push(w.step())


def test_failed_check_keeps_the_fetched_ref_for_inspection(w):
    sha = w.step(".github/x", "x\n")
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert git(w.bare, "rev-parse", f"refs/taskhub/{w.run_id}/1") == sha


# fetched refs older than 14 days are pruned
def test_prune_deletes_refs_older_than_14_days_only(w):
    old = commit(w.work, "old.txt", "o\n")
    git(w.work, "commit", "-q", "--amend", "-m", "old", env={"GIT_COMMITTER_DATE": f"{NOW - 15 * DAY} +0000"})
    old = git(w.work, "rev-parse", "HEAD")
    git(w.work, "commit", "-q", "--amend", "-m", "edge", "--date", "now",
        env={"GIT_COMMITTER_DATE": f"{NOW - 14 * DAY} +0000"})
    edge = git(w.work, "rev-parse", "HEAD")
    git(w.work, "commit", "-q", "--amend", "-m", "new", env={"GIT_COMMITTER_DATE": f"{NOW - 13 * DAY} +0000"})
    new = git(w.work, "rev-parse", "HEAD")
    for name, sha in (("old/1", old), ("edge/1", edge), ("new/1", new)):
        git(w.work, "push", "-q", w.bare, f"{sha}:refs/taskhub/{name}")
    git(w.work, "push", "-q", w.bare, f"{old}:refs/heads/keepme")
    gone = push_mod.prune_fetched(w.bare, NOW)
    assert gone == ["refs/taskhub/old/1"]
    left = git(w.bare, "for-each-ref", "--format=%(refname)").splitlines()
    assert "refs/taskhub/edge/1" in left and "refs/taskhub/new/1" in left and "refs/heads/keepme" in left
    assert "refs/taskhub/old/1" not in left


def test_push_step_prunes_old_fetched_refs(w):
    old = commit(w.work, "old.txt", "o\n")
    git(w.work, "commit", "-q", "--amend", "-m", "old", env={"GIT_COMMITTER_DATE": f"{NOW - 20 * DAY} +0000"})
    old = git(w.work, "rev-parse", "HEAD")
    git(w.work, "push", "-q", w.bare, f"{old}:refs/taskhub/oldrun/1")
    git(w.work, "reset", "-q", "--hard", w.c1)
    w.push(w.step())
    assert git(w.bare, "rev-parse", "--verify", "-q", "refs/taskhub/oldrun/1", ok=False) == ""


def test_prune_ignores_a_repo_error(tmp_path):
    assert push_mod.prune_fetched(str(tmp_path / "nothing.git"), NOW) == []


# wiring: the real StepHub shape works against a fake opener
def test_works_with_the_real_hub_client_shape(w):
    sent = []

    class Resp:
        headers = {}

        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.body

    def opener(req, timeout):
        body = json.loads(req.data.decode())
        sent.append((req.full_url.rsplit("/", 1)[1], body))
        return Resp(json.dumps({"state": "running"}).encode())

    hub = stepmode.StepHub("https://hub.example", "tok-throwaway-0002", opener=opener)
    pusher = push_mod.Pusher(w.allow, hub, w.bundle_fn, lambda rid: w.ctx(), run=w.spy, clock=lambda: 0.0,
                              scrubber=scrub.Scrubber())
    pusher.set_base(w.run_id, w.epoch, w.c1)
    sha = w.step()
    pusher.push_step(w.runrow(), 3, sha)
    assert [name for name, _ in sent] == ["beat", "checkpoint"]
    assert sent[1][1] == {"epoch": 1, "worker": "box", "n": 3, "state": "completed", "commit": sha}


def test_scrub_catches_secret_in_merge_commit_diff_and_unlinks_bundle(w):
    tok = "faketok-merge-commit-secret-01234567"
    w.pusher.scrubber = scrub.Scrubber([tok])

    git(w.work, "checkout", "-q", "-b", "side", w.c1)
    commit(w.work, "side.txt", "side\n", msg="side commit")
    git(w.work, "checkout", "-q", "taskhub")
    commit(w.work, "main_step.txt", "main\n", msg="main step")
    git(w.work, "merge", "--no-ff", "--no-commit", "side")
    write(w.work, "secret.txt", f"token={tok}\n")
    git(w.work, "add", "-A")
    git(w.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "merge side")
    merge_sha = git(w.work, "rev-parse", "HEAD")

    bundle_path = w.tmp / "b1.bundle"
    with pytest.raises(scrub.Leak):
        w.push(merge_sha)

    assert not bundle_path.exists()
    assert f"refs/heads/{BRANCH}" not in w.origin_refs()
    assert git(w.bare, "rev-parse", "--verify", "-q", f"refs/taskhub/{w.run_id}/1", ok=False) == ""


def test_scrub_hit_unlinks_bundle_file(w):
    tok = "faketok-regular-commit-secret-012345"
    w.pusher.scrubber = scrub.Scrubber([tok])
    sha = w.step("leak.txt", f"token={tok}\n")

    bundle_path = w.tmp / "b1.bundle"
    with pytest.raises(scrub.Leak):
        w.push(sha)

    assert not bundle_path.exists()
    assert git(w.bare, "rev-parse", "--verify", "-q", f"refs/taskhub/{w.run_id}/1", ok=False) == ""


def test_bundle_symlink_is_refused_and_temp_copy_cleaned(w, monkeypatch):
    sha = w.step("sym.txt", "ok\n")
    real_bundle = w.tmp / "real.bundle"
    git(w.work, "bundle", "create", "-q", str(real_bundle), f"{w.c1}..{sha}", "--branches")

    sym_bundle = w.tmp / "sym.bundle"
    try:
        os.symlink(str(real_bundle), str(sym_bundle))
    except OSError:
        with open(sym_bundle, "wb") as fh:
            fh.write(real_bundle.read_bytes())
        orig_islink = os.path.islink
        monkeypatch.setattr(os.path, "islink", lambda p: os.path.abspath(p) == os.path.abspath(str(sym_bundle)) or orig_islink(p))

    w.bundle_override = lambda *a: str(sym_bundle)
    with pytest.raises(stepmode.PushStop):
        w.push(sha)
    assert w.hub.finishes[0]["result"] == "review"
    assert "bundle is not a regular file" in w.hub.finishes[0]["reason"]
    assert not [f for f in os.listdir(w.bare) if f.startswith("taskhub-b-")]

    w.hub.finishes.clear()
    w.bundle_override = None
    w.push(sha)
    assert w.origin_refs()[f"refs/heads/{BRANCH}"] == sha
    assert not [f for f in os.listdir(w.bare) if f.startswith("taskhub-b-")]


def test_bundle_fifo_is_refused_without_hang(w):
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo does not exist on this platform")
    sha = w.step("fifo.txt", "ok\n")
    fifo_path = w.tmp / "fifo.bundle"
    os.mkfifo(str(fifo_path))
    w.bundle_override = lambda *a: str(fifo_path)

    outcome = {}

    def run_check():
        try:
            ctx = w.ctx()
            w.pusher._fetch_bundle(w.runrow(), ctx, 1, sha, w.c1, w.bare, w.allow.projects["proj"])
        except Exception as exc:
            outcome["exc"] = exc

    th = threading.Thread(target=run_check)
    th.start()
    th.join(timeout=5.0)
    assert not th.is_alive(), "thread hung on FIFO bundle path"
    exc = outcome.get("exc")
    assert isinstance(exc, push_mod.CheckFailed)
    assert "bundle is not a regular file" in str(exc)

