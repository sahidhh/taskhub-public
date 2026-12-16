"""Acceptance checks, fix rounds and finish. Stdlib only.

After the last step the wrapper runs the named checks on a `git archive` of the pushed tip, extracted outside the
clone and given to `taskrun`. Commands come from the local allow.json (owner-defined, trusted) and run with
`/bin/sh -c` as `taskrun`. A failing check starts a fix round (one more runner process, StepMode.fix_round), up to
min(project max_fix_rounds, ceiling), default 2. The run then finishes `review` with `fix_rounds` and a 16 KB log tail.

Wire: StepMode(..., on_steps_done=Checks(allow, step_mode).on_steps_done). Checks needs the StepMode it serves.
"""
import io
import logging
import os
import sys
import tarfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import allow as allow_mod  # noqa: E402
import gitflow  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402

log = logging.getLogger("taskworker.checks")

LOG_TAIL_BYTES = 16 * 1024  # the hub accepts 16 KB at finish
DEFAULT_FIX_ROUNDS = 2
CHECK_TIMEOUT_S = 600  # one check; the attempt deadline still applies
FIX_OUTPUT_BYTES = 8 * 1024  # failing output given to the fix round (all failing checks together)
ARCHIVE_MAX_BYTES = 512 * 1024 * 1024
KEEP_DAYS = 14
POLL_S = 0.25


class CheckError(Exception):
    """The wrapper could not prepare the checks (archive or extract). The run finishes failed."""


class CheckStopped(Exception):
    """Check execution was stopped via the caller's stopped() callback."""


def cap_tail(text, limit=LOG_TAIL_BYTES):
    """Last `limit` bytes of text as str. A cut inside a character drops that character."""
    raw = text.encode("utf-8", "replace")[-limit:]
    return raw.decode("utf-8", "ignore")


def _inside(root, path):
    root = os.path.realpath(root)
    path = os.path.realpath(path)
    return path == root or path.startswith(root + os.sep)


def safe_extract(data, dest):
    """Extract a tar (bytes) into dest. Refuses absolute paths, `..`, links out of dest, devices and fifos.

    The wrapper writes here, so a member can never land outside dest: every path is resolved before it is written.
    Symlinks are made last, and only when their target stays inside dest.
    """
    os.makedirs(dest, exist_ok=True)
    links = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for member in tar:
            name = member.name
            if member.name == "pax_global_header" or name in (".", "./"):
                continue
            if os.path.isabs(name) or ".." in name.replace("\\", "/").split("/"):
                raise CheckError("archive member path is not safe")
            target = os.path.join(dest, name)
            if not _inside(dest, os.path.dirname(target)):
                raise CheckError("archive member escapes the folder")
            if member.isdir():
                os.makedirs(target, exist_ok=True)
            elif member.isreg():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if not _inside(dest, os.path.dirname(target)) or os.path.islink(target):
                    raise CheckError("archive member escapes the folder")
                src = tar.extractfile(member)
                with open(target, "wb") as fh:
                    fh.write(src.read())
                os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
            elif member.issym():
                links.append((target, member.linkname))
            else:
                raise CheckError("archive member type is not allowed")
    for target, linkname in links:
        resolved = os.path.normpath(os.path.join(os.path.dirname(target), linkname))
        if os.path.isabs(linkname) or not _inside(dest, resolved):
            continue  # a link out of the folder is dropped
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            os.symlink(linkname, target)
        except OSError:
            pass  # a host without symlinks (the Windows test host)


class CheckRunner:
    """Standalone acceptance check runner with no dependency on StepMode."""

    def __init__(self, allow, sandbox, scrubber, *, check_root=None, run=gitflow.default_run,
                 chown=gitflow.chown_tree, clock=time.monotonic, check_timeout_s=CHECK_TIMEOUT_S,
                 finish_timeout=5, kill_join_timeout=2):
        self.allow = allow
        self.sandbox = sandbox
        self.scrubber = scrubber
        self.check_root = check_root or os.path.join(sandbox.home_root, "checks")
        self.run = run
        self.chown = chown
        self.clock = clock
        self.check_timeout_s = check_timeout_s
        self.finish_timeout = finish_timeout
        self.kill_join_timeout = kill_join_timeout

    def resolve(self, ctx, proj):
        """Return (names, release reason). Every name needs a local command equal to the hub copy ()."""
        hub_checks = (ctx.get("project") or {}).get("checks") or {}
        names = allow_mod.check_names(ctx.get("snapshot"), hub_checks)
        return names, allow_mod.check_problem(proj.get("checks", {}), names, hub_checks)

    def archive(self, proj, tip, folder):
        """git archive of the pushed tip from the wrapper's bare repo, extracted outside the clone, given to taskrun."""
        if not gitflow.SHA_RE.match(str(tip)):
            raise CheckError("bad tip commit id")
        self.sandbox.remove_tree(folder)
        code, data, err = self.run(gitflow.git_argv("--git-dir=" + proj["path"], "archive", "--format=tar", tip),
                                   gitflow.git_env())
        if code != 0:
            raise CheckError(f"git archive failed ({code}): {err.strip()[:200]}")
        if len(data) > ARCHIVE_MAX_BYTES:
            raise CheckError("archive is too big")
        os.makedirs(os.path.dirname(folder), exist_ok=True)
        safe_extract(data, folder)
        self.chown(folder, self.sandbox.user)

    def run_checks(self, ctx, proj, names, folder, *, home, out_log, deadline,
                   stopped=lambda: False, on_kill=None):
        """Run every named check in `folder`. Return (results, attempt_timed_out)."""
        results = []
        runner = ((ctx or {}).get("run") or {}).get("runner")
        confine = runner in self.allow.runners and self.allow.bwrap(runner)
        for name in names:
            if stopped():
                raise CheckStopped()
            env = {"HOME": home, "PATH": sandbox_mod.RUN_PATH, "TASKHUB_CHECK": name}
            res, attempt_timed_out = self._run_one(
                name, proj["checks"][name], env, folder, out_log, deadline,
                stopped=stopped, on_kill=on_kill, confine=confine,
            )
            results.append(res)
            if attempt_timed_out:
                return results, True
        return results, False

    def _run_one(self, name, command, env, folder, out_log, deadline, *, stopped, on_kill, confine=False):
        end = min(self.clock() + self.check_timeout_s, deadline)
        argv = ["/bin/sh", "-c", command]
        if confine:
            argv = self.sandbox.confine_argv(env, folder, argv, bind_snapshot=False)
        proc = self.sandbox.start(env, folder, argv)

        def kill_child():
            if on_kill is not None:
                try:
                    on_kill()
                except Exception:
                    pass
            else:
                try:
                    self.sandbox.kill()
                except Exception:
                    pass
            try:
                proc.kill()
            except OSError:
                pass

        out = stepmode.Output(
            proc.stdout,
            out_log,
            tail_bytes=LOG_TAIL_BYTES,
            scrubber=self.scrubber,
            on_leak=kill_child,
        )
        try:
            out.note(f"check {name} started")
            code, timed_out = self._wait(proc, end, stopped, kill_child)
            out.finish(self.finish_timeout)
            if out._thread.is_alive():  # the pump is stuck, so kill the runner and join before the leak check
                kill_child()
                out._thread.join(self.kill_join_timeout)
            if out.leaked:
                raise scrub.Leak()
            if stopped():
                raise CheckStopped()
            if timed_out:
                kill_child()
                if self.clock() >= deadline:
                    return {"name": name, "ok": False, "output": out.tail()}, True
                out.note(f"check {name} timed out")
                return {"name": name, "ok": False, "output": out.tail() + f"\n[check {name} timed out]\n"}, False
            out.note(f"check {name} ended: exit {code}")
            return {"name": name, "ok": code == 0, "output": out.tail()}, False
        finally:
            out.close()
            if out.leaked:
                raise scrub.Leak()

    def _wait(self, proc, deadline, stopped, kill_child):
        """Return (exit code, timed_out). Poll so stop() and the deadline both work."""
        while True:
            if stopped():
                kill_child()
            remaining = deadline - self.clock()
            if remaining <= 0 and proc.poll() is None:
                kill_child()
                proc.wait()
                return proc.returncode, True
            try:
                return proc.wait(timeout=max(0.01, min(POLL_S, remaining))), False
            except Exception as exc:  # subprocess.TimeoutExpired
                if type(exc).__name__ != "TimeoutExpired":
                    raise


class Checks:
    """The `on_steps_done` hook of StepMode. One instance per StepMode (one run at a time)."""

    def __init__(self, allow, step, check_root=None, run=gitflow.default_run, chown=gitflow.chown_tree,
                 clock=time.monotonic, check_timeout_s=CHECK_TIMEOUT_S, executor=None):
        self.allow, self.step = allow, step
        self.sandbox = step.sandbox
        self.executor = executor or CheckRunner(
            allow, self.sandbox, getattr(step, "scrubber", None),
            check_root=check_root, run=run, chown=chown, clock=clock,
            check_timeout_s=check_timeout_s,
            finish_timeout=getattr(step, "finish_timeout", 5),
            kill_join_timeout=getattr(step, "kill_join_timeout", 2),
        )

    @property
    def check_root(self):
        return self.executor.check_root

    @check_root.setter
    def check_root(self, value):
        self.executor.check_root = value

    @property
    def run(self):
        return self.executor.run

    @run.setter
    def run(self, value):
        self.executor.run = value

    # entry point
    def on_steps_done(self, ctx, tail):
        step = self.step
        run = ctx["run"]
        proj_id = run["project"]
        proj = self.allow.projects[proj_id]
        if step.log_dir:
            rotate_logs(step.log_dir, keep=(f"{ctx['run_id']}.log",))
        names, reason = self.resolve(ctx, proj)
        if reason:
            step.release_run(ctx, reason)
            raise stepmode.StepStop()
        if not names:  # no checks is its own state, not "0/0 passed"
            summary = "[checks] none configured"
            self._note(ctx, summary)
            self._finish(ctx, None, 0, tail, run, summary, [])
            return
        limit = self.round_limit(ctx)
        rounds = 0
        folder = os.path.join(self.executor.check_root, str(ctx["run_id"]))
        try:
            while True:
                tip = step.tip or self._tip_fallback(ctx)
                results = self.run_all(ctx, proj, names, tip, folder)
                passed = sum(1 for r in results if r["ok"])
                summary = f"[checks] {passed}/{len(results)} passed" + (f" after {rounds} fix rounds" if rounds else "")
                self._note(ctx, summary)
                if passed == len(results):
                    self._finish(ctx, None, rounds, tail, run, summary, results)
                    return
                if rounds >= limit:
                    self._finish(ctx, f"checks failed after {rounds} fix rounds", rounds, tail, run, summary, results)
                    return
                rounds += 1
                tail = step.fix_round(ctx, rounds, self.failing_output(results))
        finally:
            self.sandbox.remove_tree(folder)

    # pieces
    def resolve(self, ctx, proj):
        """Return (names, release reason). Every name needs a local command equal to the hub copy ()."""
        if self is None:
            return CheckRunner.resolve(None, ctx, proj)
        return self.executor.resolve(ctx, proj)

    def round_limit(self, ctx):
        limits = (ctx.get("project") or {}).get("limits") or {}
        value = limits.get("max_fix_rounds")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            value = DEFAULT_FIX_ROUNDS
        return min(value, self.allow.ceiling["max_fix_rounds"])

    def _tip_fallback(self, ctx):
        done = [c for c in ctx.get("checkpoints") or [] if c.get("commit")]
        if not done:
            raise CheckError("the pushed tip is not known")
        return sorted(done, key=lambda c: c["n"])[-1]["commit"]

    def _note(self, ctx, text):
        path = self.step.log_dir and os.path.join(self.step.log_dir, f"{ctx['run_id']}.log")
        if not path:
            return
        try:
            with open(path, "ab") as fh:
                fh.write(("[wrapper] " + text + "\n").encode("utf-8", "replace"))
        except OSError:
            pass

    def archive(self, proj, tip, folder):
        """git archive of the pushed tip from the wrapper's bare repo, extracted outside the clone, given to taskrun."""
        self.executor.archive(proj, tip, folder)

    def run_all(self, ctx, proj, names, tip, folder):
        """Run every named check on the archive of `tip`. Return [{name, ok, output}]."""
        step = self.step
        self.executor.scrubber = getattr(step, "scrubber", self.executor.scrubber)
        self.executor.finish_timeout = getattr(step, "finish_timeout", self.executor.finish_timeout)
        self.executor.kill_join_timeout = getattr(step, "kill_join_timeout", self.executor.kill_join_timeout)
        self.executor.archive(proj, tip, folder)
        home = step._st["home"]
        out_log = step._st["out_log"]
        try:
            results, attempt_timed_out = self.executor.run_checks(
                ctx, proj, names, folder,
                home=home,
                out_log=out_log,
                deadline=step.attempt_deadline,
                stopped=lambda: step.stopped,
                on_kill=getattr(step, "_kill_runner", None),
            )
        except CheckStopped:
            raise stepmode.StepStop() from None
        if attempt_timed_out:
            tail = results[-1]["output"] if results else ""
            step.finish_run(ctx, "failed", reason="timeout", log_tail=cap_tail(tail))
            raise stepmode.StepStop()
        return results

    def failing_output(self, results):
        """Output of the failing checks for the fix round: the end of each, 8 KB in total."""
        bad = [r for r in results if not r["ok"]]
        share = max(256, FIX_OUTPUT_BYTES // max(1, len(bad)))
        return "\n".join(f"== check {r['name']} failed ==\n{cap_tail(r['output'], share)}" for r in bad)

    def _log_tail(self, ctx, tail, summary, results):
        """Last 16 KB of the run log (runner and check output), else of what we hold in memory."""
        path = self.step.log_dir and os.path.join(self.step.log_dir, f"{ctx['run_id']}.log")
        try:
            if path and os.path.getsize(path) > 0:
                with open(path, "rb") as fh:
                    size = os.path.getsize(path)
                    offset = max(0, size - LOG_TAIL_BYTES)
                    fh.seek(offset)
                    data = fh.read()
                    if offset > 0:
                        nl = data.find(b"\n")
                        data = data[nl + 1:] if nl != -1 else b""
                    return cap_tail(data.decode("utf-8", "ignore"))
        except OSError:
            pass
        parts = [tail or ""] + [f"== check {r['name']} ==\n{r['output']}" for r in results] + [summary]
        return cap_tail("\n".join(parts))

    def _finish(self, ctx, reason, rounds, tail, run, summary, results):
        self.step.finish_run(ctx, "review", reason=reason, log_tail=self._log_tail(ctx, tail, summary, results),
                             branch=run.get("branch"), fix_rounds=rounds)


def rotate_logs(log_dir, now=None, days=KEEP_DAYS, keep=()):
    """Remove `<run>.log` files older than `days`. Return the removed names."""
    now = time.time() if now is None else now
    removed = []
    try:
        names = os.listdir(log_dir)
    except OSError:
        return removed
    for name in names:
        if not name.endswith(".log") or name in keep:
            continue
        path = os.path.join(log_dir, name)
        try:
            if os.path.isfile(path) and now - os.path.getmtime(path) > days * 86400:
                os.remove(path)
                removed.append(name)
        except OSError:
            pass
    return removed
