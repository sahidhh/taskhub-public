"""Tests for `th spec link` (spec-branch-plan REQ-SBP-003). Temp git repo with a bare origin, fake hub over HTTP."""
import importlib.util
import io
import os
import subprocess
from pathlib import Path

import pytest

from fakehub import FakeHub, IdSource, seq_id

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_th_spec_under_test", ROOT / "cli" / "th.py")
th = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(th)
hc = th.hc

TOKEN = "test-token-not-real"
T1 = seq_id(1)
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def commit_file(work, rel, text="x\n"):
    p = Path(work) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git(work, "add", rel)
    git(work, "commit", "-m", f"add {rel}")


@pytest.fixture
def hub():
    h = FakeHub(TOKEN)
    h.add_task(T1, "Link spec", status="active", section="todo", priority="high", due=None, body="")
    yield h
    h.close()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """work clone on branch feat/x, pushed, with one new docs/spec.md. origin/main holds README only."""
    bare, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    git(tmp_path, "init", "-b", "main", str(work))
    git(work, "remote", "add", "origin", str(bare))
    commit_file(work, "README.md")
    git(work, "push", "-u", "origin", "main")
    git(work, "checkout", "-b", "feat/x")
    commit_file(work, "docs/spec.md")
    git(work, "push", "-u", "origin", "feat/x")
    monkeypatch.chdir(work)
    return work


def make_client(tmp_path, url):
    return hc.HubClient(url, TOKEN, state_dir=tmp_path / "state", now=lambda: 1_800_000_000.0, id_factory=IdSource(9000), timeout=5)


def run(client, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = th.main(list(argv), client=client, out=out, err=err)
    errs = "".join(l + "\n" for l in err.getvalue().splitlines() if not l.startswith("th: warning: clock is off"))
    return code, out.getvalue(), errs


def ops_sent(hub):
    return [o for batch in hub.ops_batches for o in batch]


def test_auto_detect_links_branch_and_spec_path(tmp_path, hub, repo):
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "spec", "link", "#001")
    assert (code, err) == (0, "")
    assert len(ops_sent(hub)) == 2
    assert hub.tasks[T1]["spec_branch"] == "feat/x"
    assert hub.tasks[T1]["spec_path"] == "docs/spec.md"
    assert "feat/x" in out and "docs/spec.md" in out


def test_explicit_branch_and_path(tmp_path, hub, repo):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001", "--branch", "feat/x", "--path", "docs/spec.md")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["spec_path"] == "docs/spec.md"


def test_unpushed_branch_refused_with_push_command(tmp_path, hub, repo):
    git(repo, "checkout", "-b", "feat/new")
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "spec", "link", "#001")
    assert code == 1
    assert "git push -u origin feat/new" in err
    assert hub.ops_batches == []


def test_diverged_branch_refused(tmp_path, hub, repo):
    commit_file(repo, "docs/more.md")
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "spec", "link", "#001")
    assert code == 1
    assert "origin/feat/x" in err
    assert hub.ops_batches == []


def test_no_spec_candidate_refused(tmp_path, hub, repo):
    git(repo, "rm", "docs/spec.md")
    git(repo, "commit", "-m", "drop")
    git(repo, "push", "origin", "feat/x")
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "spec", "link", "#001")
    assert code == 1
    assert "found 0" in err
    assert hub.ops_batches == []


def test_two_spec_candidates_refused_and_listed(tmp_path, hub, repo):
    commit_file(repo, "docs/features/y/spec.md")
    git(repo, "push", "origin", "feat/x")
    c = make_client(tmp_path, hub.url)
    code, out, err = run(c, "spec", "link", "#001")
    assert code == 1
    assert "docs/spec.md" in err and "docs/features/y/spec.md" in err
    assert hub.ops_batches == []


def test_untracked_path_refused(tmp_path, hub, repo):
    (repo / "docs" / "draft-spec.md").write_text("x\n")
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001", "--path", "docs/draft-spec.md")
    assert code == 1
    assert hub.ops_batches == []


def test_symlink_path_refused(tmp_path, hub, repo):
    try:
        os.symlink("spec.md", repo / "docs" / "link-spec.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    git(repo, "add", "docs/link-spec.md")
    git(repo, "commit", "-m", "link")
    git(repo, "push", "origin", "feat/x")
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001", "--path", "docs/link-spec.md")
    assert code == 1
    assert "regular file" in err
    assert hub.ops_batches == []


@pytest.mark.parametrize("branch", ["main", "impl/x"])
def test_reserved_branch_refused(tmp_path, hub, repo, branch):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001", "--branch", branch)
    assert code == 1
    assert branch in err
    assert hub.ops_batches == []


def test_set_spec_fields_and_clear(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "set", "#001", "spec_branch=feat/x", "spec_path=docs/spec.md")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["spec_branch"] == "feat/x"
    for raw in ("null", ""):
        code, _, err = run(c, "set", "#001", f"spec_branch={raw}")
        assert (code, err) == (0, "")
        assert hub.tasks[T1]["spec_branch"] is None
        run(c, "set", "#001", "spec_branch=feat/x")
    code, _, err = run(c, "set", "#001", "spec_path=")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["spec_path"] is None


def test_stale_origin_main_is_refreshed_before_diff(tmp_path, hub, repo):
    old = git(repo, "rev-parse", "origin/main")
    git(repo, "push", "origin", "feat/x:main")
    git(repo, "update-ref", "refs/remotes/origin/main", old)
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001")
    assert code == 1
    assert "found 0" in err
    assert hub.ops_batches == []


def test_missing_origin_main_ref_is_fetched(tmp_path, hub, repo):
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["spec_path"] == "docs/spec.md"


def test_fetch_failure_refused_and_sends_nothing(tmp_path, hub, repo):
    git(repo, "--git-dir", str(tmp_path / "origin.git"), "symbolic-ref", "HEAD", "refs/heads/feat/x")
    git(repo, "push", "origin", ":main")
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001")
    assert code == 1
    assert "fetch" in err and "origin" in err
    assert hub.ops_batches == []


def test_candidate_count_matches_worker_raw_regex_count(tmp_path, hub, repo):
    try:
        os.symlink("spec.md", repo / "docs" / "link-spec.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    git(repo, "add", "docs/link-spec.md")
    git(repo, "commit", "-m", "link")
    git(repo, "push", "origin", "feat/x")
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001")
    assert code == 1
    assert "found 2" in err
    assert "docs/link-spec.md" in err and "docs/spec.md" in err
    assert hub.ops_batches == []


def test_ls_remote_uses_exact_ref_line(tmp_path, hub, repo):
    git(repo, "checkout", "-b", "x/feat")
    git(repo, "push", "-u", "origin", "x/feat")
    git(repo, "push", "origin", "origin/main:refs/heads/refs/heads/x/feat")
    c = make_client(tmp_path, hub.url)
    code, _, err = run(c, "spec", "link", "#001")
    assert (code, err) == (0, "")
    assert hub.tasks[T1]["spec_branch"] == "x/feat"
