"""Git flow steps 1 and 2: refresh the wrapper's bare repo, make a fresh remote-less clone. Stdlib only.

The wrapper never runs git inside a clone after `taskrun` owns it. Every git call uses the fixed config:
GIT_CONFIG_GLOBAL and GIT_CONFIG_NOSYSTEM in the env, `-c core.hooksPath=` on the command line.
Bundle and push (steps 3 to 6) belong to worker/push.py.
"""
import json
import os
import re
import shlex
import shutil
import stat
import subprocess

import hubapi

NULL = os.devnull  # "/dev/null" on Linux
GIT_TIMEOUT_S = 600
SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
RESERVED_BRANCHES = frozenset({"main", "master", "HEAD"})
RUN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LFS_RE = re.compile(rb"filter\s*=\s*lfs", re.IGNORECASE)
KEEP_ENV = ("PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "LANG", "LC_ALL")
DEFAULT_KEY_DIR = "/etc/taskworker/keys"


def is_valid_spec_branch(name, base_branch=None):
    """Spec branch rule. Mirrors hub/src/logic/validate.ts, plus the project base branch."""
    return (
        isinstance(name, str)
        and BRANCH_RE.fullmatch(name) is not None
        and not any(bad in name for bad in ("..", "//", "/.", "@{"))
        and not name.endswith((".", "/", ".lock"))
        and name not in RESERVED_BRANCHES
        and not name.startswith("impl/")
        and name != base_branch
    )


class GitflowError(Exception):
    """A git flow step failed. The run cannot start this attempt."""


def git_env(key_file=None, environ=None):
    """Fixed env for every wrapper git call. No GIT_* or SSH_* value is inherited."""
    environ = os.environ if environ is None else environ
    env = {k: environ[k] for k in KEEP_ENV if k in environ}
    env["GIT_CONFIG_GLOBAL"] = NULL
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ALLOW_PROTOCOL"] = "ssh:https:file"
    if key_file:
        ssh = ["ssh", "-i", key_file, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=yes"]
        env["GIT_SSH_COMMAND"] = " ".join(shlex.quote(p) for p in ssh)
    return env


def git_argv(*args):
    return ["git", "-c", "core.hooksPath=" + NULL, *args]


def default_run(argv, env, cwd=None, timeout=GIT_TIMEOUT_S, input=None):
    """Return (exit code, stdout bytes, stderr text). Fixed argv lists only, no shell. `input` is bytes for stdin."""
    try:
        done = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, timeout=timeout, input=input)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, b"", type(exc).__name__
    return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace")[-500:]


def _kill_group(proc):
    """Kill git and everything it started (POSIX: own process group). Falls back to the child alone."""
    try:
        if os.name == "posix":
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
            return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_capped(argv, env, cap, cwd=None, timeout=GIT_TIMEOUT_S):
    """Run git and read stdout in chunks. Kill it once stdout passes `cap` bytes.

    Return (exit code, stdout bytes, stderr text, over). When `over` is true, stdout holds at most cap + 1 bytes.
    """
    import threading

    try:
        proc = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=(os.name == "posix"))
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, b"", type(exc).__name__, False
    err_tail = []

    def drain():
        tail = b""
        for chunk in iter(lambda: proc.stderr.read(65536), b""):
            tail = (tail + chunk)[-500:]
        err_tail.append(tail)

    t = threading.Thread(target=drain, daemon=True)
    t.start()
    timer = threading.Timer(timeout, _kill_group, args=(proc,))
    timer.start()
    parts, size, over = [], 0, False
    try:
        for chunk in iter(lambda: proc.stdout.read(65536), b""):
            parts.append(chunk)
            size += len(chunk)
            if size > cap:
                over = True
                _kill_group(proc)
                break
    finally:
        timer.cancel()
        proc.stdout.close()
        if proc.poll() is None:
            _kill_group(proc)  # a read error must not leave wait() blocked on a running git
        code = proc.wait()
        t.join(5)
        try:
            proc.stderr.close()
        except OSError:
            pass
    out = b"".join(parts)
    if over:
        out = out[:cap + 1]
    err = (err_tail[0] if err_tail else b"").decode("utf-8", "replace")
    return code, out, err, over


def _git(run, env, *args, cwd=None):
    code, out, err = run(git_argv(*args), env, cwd=cwd)
    if code != 0:
        raise GitflowError(f"git {args[0] if args else ''} failed ({code}): {err.strip()[:300]}")
    return out


def chown_tree(path, user):
    """Give a tree to a unix user (Linux). Chown children bottom-up before 0700 roots."""
    import pwd  # Unix only

    pw = pwd.getpwnam(user)
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files + dirs:
            os.lchown(os.path.join(root, name), pw.pw_uid, pw.pw_gid)
    os.lchown(path, pw.pw_uid, pw.pw_gid)


def _force_rm(func, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(path)
    except OSError:
        pass


def rmtree(path):
    shutil.rmtree(path, onerror=_force_rm)


def refresh(allow, project_id, run=default_run, key_file=None):
    """Step 1: fetch all branches from the git host into the bare repo with the deploy key and fixed config."""
    proj = allow.projects[project_id]
    bare = proj["path"]
    if not os.path.isdir(bare):
        raise GitflowError(f"bare repo {bare} is missing")
    key = key_file or deploy_key_path(proj, project_id)
    env = git_env(key if os.path.exists(key) else None)
    _git(run, env, "--git-dir=" + bare, "fetch", "--prune", "--no-tags", "--no-recurse-submodules",
         "--", proj["repo"], "+refs/heads/*:refs/heads/*")
    return bare


def deploy_key_path(proj, project_id):
    """The host setup does not say where the deploy key lives: `deploy_key` in the project entry, else a default."""
    return proj.get("deploy_key") or f"{DEFAULT_KEY_DIR}/{project_id}"


def branch_tip(bare, branch, run=default_run):
    if not BRANCH_RE.match(branch):
        raise GitflowError(f"bad base branch name {branch!r}")
    out = _git(run, git_env(), "--git-dir=" + bare, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
    sha = out.decode("ascii", "replace").strip()
    if not SHA_RE.match(sha):
        raise GitflowError(f"branch {branch} has no commit")
    return sha


def last_checkpoint_commit(checkpoints):
    """The commit of the highest completed checkpoint that has one, else None (hub list is the truth)."""
    best = None
    for cp in checkpoints or []:
        if cp.get("state") == "completed" and SHA_RE.match(str(cp.get("commit") or "")):
            if best is None or cp["n"] > best["n"]:
                best = cp
    return best["commit"] if best else None


class BaseApi(hubapi.HubApi):
    """HubApi plus POST /runs/:id/base. hubapi.py itself stays unchanged."""

    def post_base(self, run_id, epoch, worker, sha):
        reply, _ = self._post(f"/v1/runs/{run_id}/base", {"epoch": epoch, "worker": worker, "sha": sha})
        return reply.get("base_sha")


BASE_IN_TEXT = re.compile(r'"base_sha"\s*:\s*"([0-9a-f]{40}|[0-9a-f]{64})"')


def _stored_base(exc):
    """The 409 body holds the stored base_sha (hub run-progress.ts). Read it from the text."""
    found = BASE_IN_TEXT.search(exc.text or "")
    return found.group(1) if found else None


def snapshot_of(ctx, run_row):
    """The run snapshot as a dict. Missing is {}. A JSON string is parsed. Anything else raises: callers fail closed."""
    snap = ctx.get("snapshot") or run_row.get("snapshot")
    if isinstance(snap, str):
        try:
            snap = json.loads(snap)
        except ValueError:
            raise GitflowError("run snapshot is not valid JSON") from None
    if snap is None:
        return {}
    if not isinstance(snap, dict):
        raise GitflowError("run snapshot is not an object")
    return snap


def base_branch_of(ctx, run_row, proj):
    """The branch a run starts from: the spec branch the snapshot names, else the project base branch."""
    return snapshot_of(ctx, run_row).get("base_branch") or proj.get("base_branch", "main")


def _spec_path_from(ctx, run_row):
    snap = snapshot_of(ctx, run_row)
    plan = snap.get("plan")
    if not isinstance(plan, dict):
        return None
    bundle = plan.get("bundle")
    return bundle.get("spec_path") if isinstance(bundle, dict) else None


def protected_spec_path(ctx, run_row):
    """The spec_path a run must not change: the plan bundle value first, else the snapshot value (same rule as the Pusher)."""
    return _spec_path_from(ctx, run_row) or snapshot_of(ctx, run_row).get("spec_path")


def _spec_blob_ok(bare, sha, spec_path, run):
    """True when ls-tree lists exactly one entry at sha: a regular blob (100644 or 100755) whose path equals spec_path."""
    try:
        out = _git(run, git_env(), "--git-dir=" + bare, "ls-tree", "-z", sha, "--", spec_path)
    except GitflowError:
        return False
    records = out.split(b"\0")
    if records and not records[-1]:
        records.pop()
    if len(records) != 1:
        return False
    meta, sep, path = records[0].partition(b"\t")
    fields = meta.split()
    return bool(sep) and len(fields) == 3 and fields[0] in (b"100644", b"100755") and fields[1] == b"blob" \
        and path.decode("utf-8", "surrogateescape") == spec_path


def choose_commit(allow, ctx, hub, bare, run=default_run):
    """Return (sha, source). Checkpoint first, then runs.base_sha, else the branch tip posted once."""
    cp = last_checkpoint_commit(ctx.get("checkpoints"))
    if cp:
        return cp, "checkpoint"
    run_row = ctx["run"]
    spec_path = _spec_path_from(ctx, run_row)
    base = run_row.get("base_sha")
    if base and (not spec_path or _spec_blob_ok(bare, base, spec_path, run)):
        return base, "base_sha"
    proj = allow.projects[run_row["project"]]
    sha = branch_tip(bare, base_branch_of(ctx, run_row, proj), run)
    if base or (spec_path and not _spec_blob_ok(bare, sha, spec_path, run)):
        return sha, "branch_tip"
    try:
        hub.post_base(ctx["run_id"], ctx["epoch"], allow.worker, sha)
    except hubapi.HubError as exc:
        stored = _stored_base(exc) if exc.status == 409 else None
        if not stored:
            raise GitflowError(f"base_sha post failed: {exc}") from None
        sha = stored  # another attempt of this run posted first: the hub value wins
    return sha, "branch_tip"


def check_no_lfs(bare, sha, run=default_run):
    """Refuse `filter=lfs` in any .gitattributes of the commit. Read from the bare repo, before any checkout."""
    env = git_env()
    out = _git(run, env, "--git-dir=" + bare, "ls-tree", "-r", "-z", "--name-only", sha)
    for name in out.split(b"\0"):
        if name.split(b"/")[-1] == b".gitattributes":
            blob = _git(run, env, "--git-dir=" + bare, "cat-file", "blob", f"{sha}:" + name.decode("utf-8", "replace"))
            if LFS_RE.search(blob):
                raise GitflowError("LFS is not supported: .gitattributes has filter=lfs")


def make_clone(bare, sha, dest, user="taskrun", run=default_run, chown=chown_tree, remove_tree=None):
    """Step 2: fresh clone at `sha`, remote removed, no LFS, given to `user`. Returns dest."""
    if not SHA_RE.match(sha):
        raise GitflowError("bad commit id")
    env = git_env()
    code, _, _ = run(git_argv("--git-dir=" + bare, "cat-file", "-e", sha + "^{commit}"), env)
    if code != 0:
        raise GitflowError(f"commit {sha[:12]} is not in the bare repo")
    check_no_lfs(bare, sha, run)
    if remove_tree is None:
        import sandbox as sandbox_mod

        remove_tree = sandbox_mod.Sandbox(user=user).remove_tree
    if os.path.lexists(dest):
        remove_tree(dest)
        if os.path.lexists(dest):
            raise GitflowError(f"cannot remove existing clone {dest}")
    try:
        _git(run, env, "clone", "--quiet", "--no-checkout", "--no-hardlinks", "--no-tags", bare, dest)
        _git(run, env, "-C", dest, "checkout", "--quiet", "-b", "taskhub", sha)
        _git(run, env, "-C", dest, "remote", "remove", "origin")
        chown(dest, user)
    except Exception:
        if os.path.lexists(dest):
            remove_tree(dest)
        raise
    return dest


def prepare_attempt(allow, ctx, hub, dest_root, user="taskrun", run=default_run, chown=chown_tree, key_file=None,
                    remove_tree=None):
    """Refresh, choose the commit, clone. Return {clone, sha, source}."""
    run_row = ctx["run"]
    if not RUN_RE.match(str(ctx["run_id"])):
        raise GitflowError("bad run id")
    bare = refresh(allow, run_row["project"], run, key_file)
    sha, source = choose_commit(allow, ctx, hub, bare, run)
    clone = make_clone(bare, sha, os.path.join(dest_root, ctx["run_id"]), user, run, chown, remove_tree=remove_tree)
    return {"clone": clone, "sha": sha, "source": source}
