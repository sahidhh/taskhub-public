"""Bundle fetch, push checks, fenced push, checkpoint post. Stdlib only.

Only the wrapper pushes. `taskrun` writes a bundle; the wrapper reads it in its own bare repo with the fixed git config
(gitflow.git_env, `-c core.hooksPath=` and `transfer.fsckObjects=true`), checks it, pushes `<sha>:refs/heads/<runs.branch>`
with `--force-with-lease`, and posts checkpoint `completed` with the sha. An agent-chosen ref name is never fetched or pushed:
the fetch refspec names the expected sha and a ref the wrapper makes (`refs/taskhub/<run>/<epoch>`).

`Pusher.push_step(run, n, sha)` is the interface that stepmode.StepMode takes as `push_step`.
"""
import contextlib
import errno
import logging
import os
import stat
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gitflow  # noqa: E402
import hubapi  # noqa: E402
import pushgate  # noqa: E402
import scrub  # noqa: E402
from stepmode import PushStop  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows: tests only, a process-local lock stands in
    fcntl = None
_LOCAL_LOCKS = {}
_LOCAL_GUARD = threading.Lock()
GC_TIMEOUT_S = 300
NOT_PURGED = "objects-not-purged"

log = logging.getLogger("taskworker.push")

DEFAULT_MAX_BUNDLE_MB = 20
DEFAULT_MAX_DIFF_LINES = 800
DEFAULT_PROTECTED = (".github/", ".gitlab-ci.yml")
MAX_COMMITS = 50
GATE_MAX_OBJECTS = 20000
GATE_MAX_TOTAL = 128 * 1024 * 1024
GATE_MAX_DIFF = 64 * 1024 * 1024  # bytes of `git log -p` output the gate and the scrub read; over it the push is held
GATE_BUDGET = 120  # seconds for the whole push gate; past it the push is held (scan-timeout)
PUSH_TIMEOUT_S = 60
FENCE_S = 240  # abort a push when more than this many seconds passed since the beat
KEEP_DAYS = 14
BEAT_TRIES = 3
BEAT_RETRY_S = 2
CP_TRIES = 3
FETCH_REF = "refs/taskhub"
QUARANTINE_REF = "refs/taskhub-incoming"
REMOTE_REF = "refs/remotes/origin"
BEAT_FAILED = object()
FSCK = ("-c", "transfer.fsckObjects=true", "-c", "fetch.fsckObjects=true")


LOCK_POLL_S = 0.2


def lock_deadline_s():
    """Seconds to wait for the bare repo lock: under the fence, at least 5."""
    return max(FENCE_S - 60, 5)


@contextlib.contextmanager
def bare_lock(bare, deadline_s=None, clock=time.monotonic, sleep=time.sleep):
    """Hold an exclusive lock for one bare repo: flock on a file inside it (next to it when it does not exist yet), or a process-local lock without fcntl.

    Wait at most `deadline_s` (default lock_deadline_s()), then raise PushHeld(["lock-timeout"]).
    """
    base = os.path.abspath(bare).rstrip("/\\")
    path = os.path.join(base, "taskhub.lock") if os.path.isdir(base) else base + ".taskhub.lock"
    limit = lock_deadline_s() if deadline_s is None else deadline_s
    if fcntl is None:
        with _LOCAL_GUARD:
            lock = _LOCAL_LOCKS.setdefault(path, threading.Lock())
        if not lock.acquire(timeout=limit):
            raise PushHeld(["lock-timeout"])
        try:
            yield
        finally:
            lock.release()
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        end = clock() + limit
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= end:
                    raise PushHeld(["lock-timeout"]) from None
                sleep(LOCK_POLL_S)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class PushError(Exception):
    """The push could not be tried (bad input or wrapper fault). stepmode finishes the run `failed`."""


class CheckFailed(Exception):
    """A bundle or push check failed. The run goes to `review` with this reason, nothing is pushed."""


class PushHeld(Exception):
    """The push gate could not clear the new commits (high entropy, unscannable). Nothing is pushed.

    `kinds` are fixed scanner names, never content. The run finishes `failed` with pushgate.HOLD_REASON.
    """

    def __init__(self, kinds=()):
        super().__init__("push held for review")
        self.kinds = tuple(kinds)


def valid_branch(branch):
    """The branch is `runs.branch`, made by the hub: `impl/<code>-<slug>`. Refuse anything else."""
    if not isinstance(branch, str) or not gitflow.BRANCH_RE.match(branch) or not branch.startswith("impl/"):
        return False
    return not (".." in branch or "//" in branch or branch.endswith(("/", ".", ".lock")) or "@{" in branch
                or "/." in branch or any(part.endswith(".lock") for part in branch.split("/")))


def path_protected(path, protected):
    """True when `path` (repo relative, as git prints it) is one of the protected paths or under one."""
    low = path.casefold()
    for entry in protected:
        p = entry.replace("\\", "/").lstrip("/")
        while p.startswith("./"):
            p = p[2:]
        p = p.casefold()
        if not p:
            continue
        if p.endswith("/"):
            if low.startswith(p):
                return True
        elif low == p or low.startswith(p + "/"):
            return True
    return False


def prune_fetched(bare, now, days=KEEP_DAYS, run=gitflow.default_run, keep=()):
    """Delete refs/taskhub/* whose tip commit is older than `days` days. Return the deleted names.

    The age is the committer date of the tip. Objects stay until the next gc.
    """
    env = gitflow.git_env()
    code, out, _ = run(gitflow.git_argv("--git-dir=" + bare, "for-each-ref", "--format=%(refname)%09%(committerdate:unix)",
                                        FETCH_REF + "/"), env)
    if code != 0:
        return []
    gone = []
    for line in out.decode("utf-8", "replace").splitlines():
        name, _, stamp = line.partition("\t")
        if name in keep or not name.startswith(FETCH_REF + "/") or not stamp.strip().isdigit():
            continue
        if now - int(stamp) > days * 86400:
            code, _, _ = run(gitflow.git_argv("--git-dir=" + bare, "update-ref", "-d", name), env)
            if code == 0:
                gone.append(name)
    return gone


class Pusher:
    """Fenced push for one worker (one run at a time).

    hub:        needs beat, checkpoint, finish, release (stepmode.StepHub).
    bundle_fn:  bundle_fn(run, n, sha, base) -> path of a bundle `taskrun` wrote with the commits base..sha (and a ref
                that points at sha). Runs the bundle command as `taskrun` in the sandbox. Raise on failure.
    get_ctx:    get_ctx(run_id) -> the claim ctx dict (epoch, checkpoints, project).
    push_allowed: optional Worker.push_allowed.
    """

    def __init__(self, allow, hub, bundle_fn, get_ctx, push_allowed=None, run=gitflow.default_run, key_file=None,
                 clock=time.monotonic, wall=time.time, sleep=time.sleep, *, scrubber, ntfy=None, gitleaks=None,
                 capped_run=None):
        self.allow, self.hub, self.bundle_fn, self.get_ctx = allow, hub, bundle_fn, get_ctx
        self.push_allowed, self.run, self.key_file = push_allowed, run, key_file
        self.capped_run = capped_run  # capped_run(argv, env, cap) -> (code, out, err, over); None picks by `run`
        self.clock, self.wall, self.sleep = clock, wall, sleep
        if scrubber is None:
            raise ValueError("Pusher needs a scrubber (fail closed)")
        self.scrubber = scrubber
        self.ntfy = ntfy
        self.gitleaks = gitleaks or pushgate.gitleaks_scan  # optional second scan: skipped when not on PATH
        self._bundle_refs = ()
        self.gate_budget = GATE_BUDGET
        self._tips = {}

    # base commit of the next push
    def set_base(self, run_id, epoch, sha):
        """Record the commit the attempt starts from (the clone commit). Later pushes move it forward."""
        if not gitflow.SHA_RE.match(str(sha)):
            raise PushError("bad base commit")
        self._tips[(run_id, epoch)] = sha

    def wrap_prepare(self, prepare):
        """Wrap StepMode's `prepare` so the clone commit becomes the base of the first push."""
        def wrapped(ctx):
            prepared = prepare(ctx)
            self.set_base(ctx["run_id"], ctx["epoch"], prepared["sha"])
            return prepared
        return wrapped

    def _base(self, ctx):
        key = (ctx["run_id"], ctx["epoch"])
        tip = self._tips.get(key)
        if tip:
            return tip
        tip = gitflow.last_checkpoint_commit(ctx.get("checkpoints")) or (ctx.get("run") or {}).get("base_sha")
        if not tip or not gitflow.SHA_RE.match(str(tip)):
            raise PushError("the last checkpoint commit is not known")
        return tip

    # git
    def _git(self, bare, *args, env=None, timeout=None, input=None):
        argv = gitflow.git_argv("--git-dir=" + bare, *args)
        extra = {} if timeout is None else {"timeout": timeout}
        if input is not None:
            extra["input"] = input
        return self.run(argv, env or gitflow.git_env(), **extra)

    def _git_capped(self, bare, *args):
        """Like _git, for big output. Return (code, out, over). The runner kills git when output passes the cap."""
        argv = gitflow.git_argv("--git-dir=" + bare, *args)
        env = gitflow.git_env()
        runner = self.capped_run
        if runner is None and self.run is gitflow.default_run:
            runner = gitflow.run_capped
        if runner is not None:
            code, out, _, over = runner(argv, env, GATE_MAX_DIFF)
            return code, out, over
        code, out, _ = self.run(argv, env)
        return code, out, len(out) > GATE_MAX_DIFF

    def _remote_env(self, proj, project_id):
        key = self.key_file or gitflow.deploy_key_path(proj, project_id)
        return gitflow.git_env(key if os.path.exists(key) else None)

    # the entry point stepmode calls
    def push_step(self, run, n, sha):
        run_id = str(run["id"])
        ctx = self.get_ctx(run_id)
        epoch = ctx["epoch"]
        if not gitflow.RUN_RE.match(run_id) or not isinstance(epoch, int) or not gitflow.SHA_RE.match(str(sha)):
            raise PushError("bad run id, epoch or commit id")
        branch = run.get("branch")
        if not valid_branch(branch):
            raise PushError("bad branch name from the hub")
        proj_id = run["project"]
        proj = self.allow.projects[proj_id]
        bare = proj["path"]
        base = self._base(ctx)
        bundle_path = None
        try:
            with bare_lock(bare):  # one quarantine at a time per bare repo: gc --prune=now must not race a fetch
                try:
                    prune_fetched(bare, int(self.wall()), run=self.run)  # inside the lock: it deletes refs
                except Exception as exc:  # never block a push on housekeeping
                    log.warning("prune of fetched refs failed: %s", type(exc).__name__)
                bundle_path = self._fetch_bundle(run, ctx, n, sha, base, bare, proj)
                self._scrub_bundle(ctx, bare, base, sha, bundle_path=bundle_path, branch=branch)
            self._check(ctx, proj, bare, base, sha)
        except PushHeld as held:
            self._hold(ctx, run, held)
            raise PushStop() from None
        except CheckFailed as exc:
            self._review(ctx, run, str(exc), log_tail=self._check_tail(bare, base, sha))
            raise PushStop() from None
        finally:
            if bundle_path:
                try:
                    os.unlink(bundle_path)
                except OSError:
                    pass
        if self.push_allowed is not None and not self.push_allowed(run_id):
            raise PushStop()  # the worker lost its lease: it is fenced, so it says nothing to the hub
        self._push(ctx, run, proj_id, proj, bare, branch, sha)
        self._post_checkpoint(ctx, n, sha)
        self._tips[(run_id, epoch)] = sha

    def _scrub_bundle(self, ctx, bare, base, sha, bundle_path=None, branch=None):
        code, out, over = self._git_capped(
            bare,
            "log",
            "--diff-merges=first-parent",
            "-p",
            "--text",
            "--no-ext-diff",
            "--no-textconv",
            "--format=%H%n%an%n%ae%n%cn%n%ce%n%B",
            f"{base}..{sha}",
        )
        if over:
            kinds = ["over-size-cap"] + ([] if self._drop_quarantine(ctx, bare, bundle_path) else [NOT_PURGED])
            raise PushHeld(kinds)
        if code != 0:
            self._drop_quarantine(ctx, bare, bundle_path)  # a killed or failed log must not leave the objects behind
            raise PushError("git log failed during scrub")
        if len(out) > GATE_MAX_DIFF:
            kinds = ["over-size-cap"] + ([] if self._drop_quarantine(ctx, bare, bundle_path) else [NOT_PURGED])
            raise PushHeld(kinds)
        paths = self._changed_paths(bare, base, sha)
        if self.scrubber.hit(out) or any(self.scrubber.hit(p) for p in paths):
            purged = self._drop_quarantine(ctx, bare, bundle_path)
            raise scrub.Leak("credential pattern found" + ("" if purged else "; " + NOT_PURGED))
        try:
            res = self._gate(ctx, branch, bare, base, sha, paths)
        except BaseException:
            self._drop_quarantine(ctx, bare, bundle_path)
            raise
        if res.hard:
            log.warning("push gate: hard hit in %s: %s", ctx["run_id"], ",".join(res.hard))
            purged = self._drop_quarantine(ctx, bare, bundle_path)
            raise scrub.Leak("credential pattern found" + ("" if purged else "; " + NOT_PURGED))
        if res.hold:
            log.warning("push gate: hold for %s: %s", ctx["run_id"], ",".join(res.hold))
            purged = self._drop_quarantine(ctx, bare, bundle_path)
            raise PushHeld(list(res.hold) + ([] if purged else [NOT_PURGED]))

    def _drop_quarantine(self, ctx, bare, bundle_path=None):
        """After a leak or a hold: delete the fetched ref, the bundle file and every object only that ref held (T5)."""
        self._git(bare, "update-ref", "-d", f"{FETCH_REF}/{ctx['run_id']}/{ctx['epoch']}")
        if bundle_path:
            try:
                os.unlink(bundle_path)
            except OSError:
                pass
        code, _, err = self._git(bare, "gc", "--quiet", "--prune=now", timeout=GC_TIMEOUT_S)
        if code != 0:
            log.warning("gc after a leak or hold failed: %s", err.strip()[:200])
            return False
        return True

    def _scan(self, data, path="", *, secrets, entropy=True, decode=True, deadline=None):
        try:
            return pushgate.scan(data, secrets, path, entropy=entropy, decode=decode, deadline=deadline)
        except Exception:  # noqa: BLE001 - fail closed
            res = pushgate.Result()
            res.add_hold("scan-error")
            return res

    def _gate(self, ctx, branch, bare, base, sha, paths):
        """Scan every new object, the diff added lines, paths and ref names. Return a pushgate.Result."""
        res = pushgate.Result()
        deadline = time.monotonic() + self.gate_budget

        def late():
            if time.monotonic() > deadline:
                res.add_hold("scan-timeout")
                return True
            return False

        code, out, _ = self._git(bare, "rev-list", "--count", f"{base}..{sha}")
        if code != 0 or not out.strip().isdigit():
            raise PushError("git rev-list failed during the push gate")
        if int(out) > MAX_COMMITS:
            return res  # _check refuses this push next, so nothing leaves
        secrets = self.scrubber.secrets()
        code, out, _ = self._git(bare, "rev-list", "--objects", sha, f"^{base}")
        if code != 0:
            raise PushError("git rev-list failed during the push gate")
        names = {}
        for line in out.splitlines():
            oid, _, name = line.partition(b" ")
            oid = oid.decode("ascii", "replace")
            if not gitflow.SHA_RE.match(oid):
                raise PushError("bad object id in the push gate")
            names[oid] = name
        if len(names) > GATE_MAX_OBJECTS:
            res.add_hold("too-many-objects")
            return res
        blobs = []
        if names:
            wanted = self._gate_sizes(bare, names, res)
            for oid, kind, body in self._gate_read(bare, wanted):
                if late():
                    return res
                if kind in ("commit", "tag"):
                    if pushgate.odd_commit_header(body):
                        res.add_hold("odd-commit-header")
                    res.extend(self._scan(body, secrets=secrets, deadline=deadline))
                elif kind == "tree":
                    res.extend(self._scan(body, secrets=secrets, entropy=False, decode=False, deadline=deadline))
                else:
                    blobs.append(body)
                    res.extend(self._scan(body, names[oid].decode("utf-8", "replace"), secrets=secrets,
                                          entropy=False, deadline=deadline))
        texts = (n.decode("utf-8", "replace") for n in names.values())
        res.extend(self._scan("\n".join([branch or "", *self._bundle_refs, *paths, *texts]), secrets=secrets, deadline=deadline))
        if late():
            return res
        code, diff, over = self._git_capped(bare, "log", "--diff-merges=first-parent", "-p", "--text", "--no-ext-diff",
                                            "--no-textconv", "-U0", "--format=%x00", f"{base}..{sha}")
        if over:
            res.add_hold("over-size-cap")
            return res
        if code != 0:
            raise PushError("git log failed during the push gate")
        if len(diff) > GATE_MAX_DIFF:
            res.add_hold("over-size-cap")
            return res
        for path, added in pushgate.added_by_path(diff).items():
            if late():
                return res
            res.extend(self._scan(added, path, secrets=(), decode=False, deadline=deadline))
        if late():
            return res
        verdict = self.gitleaks(blobs, log=log.info)
        if verdict == "hit":
            res.add_hard("gitleaks")
        elif verdict == "error":
            res.add_hold("gitleaks-error")
        return res

    def _gate_sizes(self, bare, names, res):
        """Return the object ids to read. An object over the scan cap, or a total over the cap, adds a hold."""
        code, out, _ = self._git(bare, "cat-file", "--batch-check", input=("\n".join(names) + "\n").encode("ascii"))
        if code != 0:
            raise PushError("git cat-file failed during the push gate")
        wanted, total = [], 0
        for line in out.decode("ascii", "replace").splitlines():
            fields = line.split()
            if len(fields) != 3 or not fields[2].isdigit():
                raise PushError("a new object is missing")
            size = int(fields[2])
            if size > pushgate.MAX_SCAN_BYTES:
                res.add_hold("over-size-cap")
                continue
            total += size
            if total > GATE_MAX_TOTAL:
                res.add_hold("too-large-to-scan")
                break
            wanted.append(fields[0])
        return wanted

    def _gate_read(self, bare, oids):
        """Yield (oid, type, body) from one `git cat-file --batch` call."""
        if not oids:
            return
        code, out, _ = self._git(bare, "cat-file", "--batch", input=("\n".join(oids) + "\n").encode("ascii"))
        if code != 0:
            raise PushError("git cat-file failed during the push gate")
        pos = 0
        while pos < len(out):
            end = out.find(b"\n", pos)
            fields = out[pos:end].split() if end >= 0 else []
            if len(fields) != 3 or not fields[2].isdigit():
                raise PushError("a new object is missing")
            size = int(fields[2])
            yield fields[0].decode("ascii"), fields[1].decode("ascii"), out[end + 1:end + 1 + size]
            pos = end + 1 + size + 1

    def _hold(self, ctx, run, held):
        """The gate holds the push: finish the run `failed` with a fixed reason and send one distinct ntfy line."""
        log.warning("push held for %s: %s", ctx["run_id"], ",".join(held.kinds))
        busy = tuple(held.kinds) == ("lock-timeout",)  # a busy lock is not a security hold
        reason = pushgate.LOCK_BUSY_REASON if busy else pushgate.HOLD_REASON
        alert_title, alert_text = ("Push delayed", pushgate.LOCK_BUSY_NTFY) if busy else ("Push held", pushgate.HOLD_NTFY)
        try:
            self.hub.finish(ctx["run_id"], ctx["epoch"], self.allow.worker, "failed", reason=reason)
        except (hubapi.HubError, scrub.Leak) as exc:
            log.error("finish after hold failed: %s", type(exc).__name__)
        if self.ntfy is not None:
            try:
                self.ntfy.send(alert_title, f"{ctx['run_id']}: {alert_text}")
            except Exception as exc:  # noqa: BLE001 - an alert must never break the run
                log.warning("ntfy failed: %s", type(exc).__name__)

    # steps 3 and 4: bundle, fetch
    def _fetch_bundle(self, run, ctx, n, sha, base, bare, proj):
        try:
            path = self.bundle_fn(run, n, sha, base)
        except Exception as exc:
            raise CheckFailed(f"bundle failed: {type(exc).__name__}") from None
        cap_mb = proj.get("max_bundle_mb", DEFAULT_MAX_BUNDLE_MB)
        cap_bytes = cap_mb * 1024 * 1024
        path = os.path.abspath(str(path))
        if os.path.islink(path):
            raise CheckFailed("bundle is not a regular file")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            raise CheckFailed("bundle file is missing") from None
        except OSError as exc:
            if (
                os.path.isdir(path)
                or os.path.islink(path)
                or exc.errno in (getattr(errno, "ELOOP", None), getattr(errno, "EISDIR", None))
            ):
                raise CheckFailed("bundle is not a regular file") from None
            raise CheckFailed("bundle file is missing") from None
        tmp_path = None
        try:
            try:
                try:
                    st = os.fstat(fd)
                except OSError:
                    raise CheckFailed("bundle file is missing") from None
                if not stat.S_ISREG(st.st_mode):
                    raise CheckFailed("bundle is not a regular file")
                if st.st_size > cap_bytes:
                    raise CheckFailed(f"bundle too big: {st.st_size // 1024 // 1024} MB is over {cap_mb} MB")
                tmp_fd, tmp_path = tempfile.mkstemp(prefix="taskhub-b-", dir=bare)
                try:
                    total = 0
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > cap_bytes:
                            raise CheckFailed(f"bundle too big: {total // 1024 // 1024} MB is over {cap_mb} MB")
                        view = memoryview(chunk)
                        while view:
                            written = os.write(tmp_fd, view)
                            view = view[written:]
                finally:
                    os.close(tmp_fd)
            finally:
                os.close(fd)
            ref = f"{FETCH_REF}/{ctx['run_id']}/{ctx['epoch']}"
            self._quarantine_fetch(bare, tmp_path, sha, ref)
            code, out, _ = self._git(bare, "bundle", "list-heads", tmp_path)
            if code != 0:
                raise CheckFailed("cannot list the bundle refs")
            self._bundle_refs = tuple(line.partition(" ")[2] for line in out.decode("utf-8", "replace").splitlines())
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return path

    def _quarantine_fetch(self, bare, path, sha, ref):
        """Fetch the bundle into a scratch repo, then from the scratch repo into the bare repo.

        git 2.33 does not apply transfer.fsckObjects to a fetch from a bundle (checked: a tree that is not sorted gets in).
        The second fetch (local repo, normal pack transfer) does apply it, so a corrupt object never enters the bare repo.
        """
        tmp = tempfile.mkdtemp(prefix="taskhub-q-", dir=bare)
        try:
            code, _, err = self.run(gitflow.git_argv("init", "--bare", "--quiet", tmp), gitflow.git_env())
            if code != 0:
                raise PushError(f"scratch repo failed: {err.strip()[:200]}")
            alt = os.path.join(tmp, "objects", "info", "alternates")
            with open(alt, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(os.path.abspath(os.path.join(bare, "objects")).replace("\\", "/") + "\n")
            code, _, err = self._git(tmp, *FSCK, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", path,
                                     f"+{sha}:{QUARANTINE_REF}")
            if code != 0:
                raise CheckFailed(f"bundle fetch failed: {err.strip()[:200]}")
            code, _, err = self._git(bare, *FSCK, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", tmp,
                                     f"+{QUARANTINE_REF}:{ref}")
            if code != 0:
                raise CheckFailed(f"bundle fsck or fetch failed: {err.strip()[:200]}")
        finally:
            gitflow.rmtree(tmp)
        code, out, _ = self._git(bare, "rev-parse", "--verify", "-q", ref + "^{commit}")
        if code != 0 or out.decode("ascii", "replace").strip() != sha:
            raise CheckFailed("bundle does not hold the expected commit")

    # push checks
    def _limit_diff(self, ctx, proj):
        limits = (ctx.get("project") or {}).get("limits") or {}
        values = [v for v in (limits.get("max_diff_lines"), proj.get("max_diff_lines"),
                              self.allow.ceiling.get("max_diff_lines")) if isinstance(v, int) and v > 0]
        return min(values) if values else DEFAULT_MAX_DIFF_LINES

    def _check(self, ctx, proj, bare, base, sha):
        code, out, err = self._git(bare, "rev-list", "--reverse", "--topo-order", "--parents", f"{base}..{sha}")
        if code != 0:
            raise CheckFailed(f"cannot list the new commits: {err.strip()[:200]}")
        rows = [line.split() for line in out.decode("ascii", "replace").splitlines() if line.strip()]
        if not rows:
            raise CheckFailed("no new commits")
        if any(len(row) < 2 for row in rows):
            raise CheckFailed("a new root commit is not allowed (history rewrite)")
        if rows[0][1:] != [base]:
            raise CheckFailed("first new commit does not follow the last checkpoint commit (history rewrite)")
        code, _, _ = self._git(bare, "merge-base", "--is-ancestor", base, sha)
        if code != 0:
            raise CheckFailed("not a fast-forward from the last checkpoint commit")
        if len(rows) > MAX_COMMITS:
            raise CheckFailed(f"too many commits: {len(rows)} is over {MAX_COMMITS}, split")
        protected = list(proj.get("protected_paths", DEFAULT_PROTECTED))
        run_row = ctx.get("run") or {}
        spec_path = gitflow.protected_spec_path(ctx, run_row)
        if spec_path:
            protected.append(spec_path)
        for name in self._changed_paths(bare, base, sha):
            if path_protected(name, protected):
                raise CheckFailed(f"protected path changed: {name[:200]}")
        limit = self._limit_diff(ctx, proj)
        total = self._diff_lines(bare, base, sha)
        if total > limit:
            raise CheckFailed(f"too big, split: {total} changed lines is over {limit}")

    def _changed_paths(self, bare, base, sha):
        """Every path any new commit touched (a path added and removed again still counts), plus the net diff."""
        names = set()
        for args in (("diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", base, sha),
                     ("log", "-m", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                      "--pretty=format:", f"{base}..{sha}")):
            code, out, err = self._git(bare, *args)
            if code != 0:
                raise CheckFailed(f"cannot list the changed paths: {err.strip()[:200]}")
            for raw in out.split(b"\0"):
                name = raw.decode("utf-8", "replace").strip("\n")
                if name:
                    names.add(name)
        return sorted(names)

    def _diff_lines(self, bare, base, sha):
        code, out, err = self._git(bare, "diff", "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                                   base, sha)
        if code != 0:
            raise CheckFailed(f"cannot count the changed lines: {err.strip()[:200]}")
        total = 0
        for raw in out.split(b"\0"):
            fields = raw.decode("utf-8", "replace").split("\t", 2)
            if len(fields) == 3:
                for value in fields[:2]:
                    total += int(value) if value.isdigit() else 0  # a binary file shows "-"
        return total

    # step 5 of: beat, fetch origin, lease push
    def _beat(self, ctx):
        for attempt in range(BEAT_TRIES):
            try:
                return self.hub.beat(ctx["run_id"], ctx["epoch"], self.allow.worker)
            except hubapi.HubError as exc:
                if exc.stale_epoch:
                    return "stale_epoch"
                log.warning("beat before push failed: %s", exc)
                if attempt + 1 < BEAT_TRIES:
                    self.sleep(BEAT_RETRY_S)
        return BEAT_FAILED

    def _push(self, ctx, run, proj_id, proj, bare, branch, sha):
        url = proj["repo"]
        if url.startswith("-"):
            raise PushError("bad repository URL")
        env = self._remote_env(proj, proj_id)
        reason = "push rejected"
        for attempt in range(2):
            state = self._beat(ctx)
            if state is BEAT_FAILED:
                self._release(ctx, "beat failed before the push")
                raise PushStop()
            if state != "running":
                raise PushStop()  # the hub says stop (needs-input, cancelled, stale epoch): no push, no hub write
            t_beat = self.clock()
            code, _, err = self._git(bare, "fetch", "--quiet", "--prune", "--no-tags", "--no-recurse-submodules", "--", url,
                                     f"+refs/heads/*:{REMOTE_REF}/*", env=env)
            if code != 0:
                self._release(ctx, f"git fetch origin failed: {err.strip()[:200]}")
                raise PushStop()
            code, out, _ = self._git(bare, "rev-parse", "--verify", "-q", f"{REMOTE_REF}/{branch}^{{commit}}")
            tip = out.decode("ascii", "replace").strip() if code == 0 else ""
            if tip and not gitflow.SHA_RE.match(tip):
                raise PushError("bad remote tip")
            if self.clock() - t_beat > FENCE_S:
                self._release(ctx, "push aborted: more than 240 s since the beat")
                raise PushStop()
            code, _, err = self._git(bare, "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{tip}", "--", url,
                                     f"{sha}:refs/heads/{branch}", env=env, timeout=PUSH_TIMEOUT_S)
            if code == 0:
                return
            if "TimeoutExpired" in err:
                self._release(ctx, "push timed out after 60 s")
                raise PushStop()
            reason = f"push failed: {err.strip()[:200]}"
            if not _lease_failure(err):
                self._release(ctx, reason)
                raise PushStop()
            log.warning("push lease failed (attempt %d)", attempt + 1)
        self._release(ctx, "push lease failed twice: " + reason)
        raise PushStop()

    # hub writes
    def _post_checkpoint(self, ctx, n, sha):
        for attempt in range(CP_TRIES):
            try:
                self.hub.checkpoint(ctx["run_id"], ctx["epoch"], self.allow.worker, n, "completed", commit=sha)
                return
            except hubapi.HubError as exc:
                if exc.stale_epoch:
                    raise PushStop() from None
                log.warning("checkpoint post failed: %s", exc)
                if attempt + 1 < CP_TRIES:
                    self.sleep(BEAT_RETRY_S)
        raise PushError(f"checkpoint S{n} was pushed but not posted")

    def _check_tail(self, bare, base, sha):
        if not gitflow.SHA_RE.match(str(base)) or not gitflow.SHA_RE.match(str(sha)):
            return None
        try:
            code, out, _ = self._git(bare, "diff", "--stat", "--no-renames", "--no-ext-diff", "--no-textconv", base, sha)
        except Exception:
            return None
        if code != 0 or not out:
            return None
        text = out.decode("utf-8", "replace").strip()
        return text[-16384:] if text else None

    def _review(self, ctx, run, reason, log_tail=None):
        log.warning("push check failed for %s: %s", ctx["run_id"], reason)
        try:
            self.hub.finish(ctx["run_id"], ctx["epoch"], self.allow.worker, "review", reason=reason,
                            log_tail=log_tail, branch=run.get("branch"))
        except hubapi.HubError as exc:
            log.error("finish failed: %s", exc)

    def _release(self, ctx, reason):
        log.warning("release %s: %s", ctx["run_id"], reason)
        try:
            self.hub.release(ctx["run_id"], ctx["epoch"], reason, self.allow.worker)
        except hubapi.HubError as exc:
            log.error("release failed: %s", exc)


def _lease_failure(err):
    low = err.lower()
    return "stale info" in low or "rejected" in low or "fetch first" in low or "non-fast-forward" in low
