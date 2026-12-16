"""COMMIT_SCRIPT removes the empty sandbox placeholders, and nothing else, before `git add -A` (T1 review, HIGH)."""
import os
import shutil
import subprocess

import pytest

from worker import stepmode

SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(SH is None or shutil.which("git") is None, reason="needs sh and git")


def _git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _run(cwd):
    env = {**os.environ, stepmode.COMMIT_ENV: "msg"}
    subprocess.run([SH, "-c", stepmode.COMMIT_SCRIPT], cwd=cwd, check=True, capture_output=True, env=env)
    return _git(cwd, "show", "--name-only", "--format=", "HEAD").split()


def _repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "tracked.txt").write_text("a\n")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return tmp_path


def test_empty_sandbox_placeholders_are_not_committed(tmp_path):
    r = _repo(tmp_path)
    for n in (".env", ".env.local", ".env.test.local", ".npmrc", ".yarnrc", ".yarnrc.yml", "bunfig.toml", "package.json",
              "package-lock.json", "pnpm-lock.yaml", "yarn.lock", ".gitmodules"):
        (r / n).write_text("")
    (r / "node_modules").mkdir()
    (r / ".claude").mkdir()
    (r / "real.py").write_text("print(1)\n")
    assert _run(r) == ["real.py"]


def test_non_empty_or_tracked_files_with_those_names_are_kept(tmp_path):
    r = _repo(tmp_path)
    (r / "package.json").write_text("{}\n")
    (r / ".npmrc").write_text("")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".npmrc")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "npmrc")
    (r / ".npmrc").write_text("x=1\n")
    assert sorted(_run(r)) == [".npmrc", "package.json"]
