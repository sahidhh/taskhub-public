"""Shared base handler for sandboxed phase runners (PlanHandler, SplitHandler). Stdlib only."""
import json
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import forwarder  # noqa: E402
import gitflow  # noqa: E402
import pushgate  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
import taskworker  # noqa: E402
import template  # noqa: E402

REASON_MAX = 2000


class _PhaseStop(Exception):
    """Internal control-flow signal when a phase attempt already recorded its outcome."""


def _error_code(text):
    """Return the `error` string code from a JSON hub error body, or None."""
    try:
        body = json.loads(text)
    except ValueError:
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) and code else None


error_code = _error_code


class SandboxedPhaseHandler(taskworker.RunHandler):
    """Shared lifecycle, sandbox launch, output scrubbing, wait, and cleanup for sandboxed phases."""

    _phase_name = "phase"
    _plan_file_name = "plan.md"
    _log = logging.getLogger("taskworker.phase")

    def __init__(self, allow, hub, sandbox, llm_url, *,
                 clone_root="/var/lib/taskhub/clones",
                 snapshot_root="/var/lib/taskhub/snaps",
                 log_dir=None, on_done=None, scrubber=None, ntfy=None,
                 clock=time.monotonic, sleep=time.sleep,
                 run=gitflow.default_run, chown=gitflow.chown_tree):
        self.allow, self.hub, self.sandbox, self.llm_url = allow, hub, sandbox, llm_url
        self.clone_root, self.snapshot_root, self.log_dir = clone_root, snapshot_root, log_dir
        self.on_done, self.ntfy = on_done, ntfy
        self.scrubber = scrubber if scrubber is not None else scrub.Scrubber()
        self.clock, self.sleep, self.run, self.chown = clock, sleep, run, chown
        self._stop = threading.Event()
        self._thread = None
        self._proc = None
        self._lock = threading.Lock()
        self.finish_timeout = 5
        self.kill_join_timeout = 2

    def start(self, ctx):
        """Start the phase worker thread for `ctx`."""
        self._stop.clear()
        t = threading.Thread(target=self._main, args=(ctx,), name=f"{self._phase_name}-{ctx['run_id']}", daemon=True)
        with self._lock:
            self._thread = t
        t.start()

    def stop(self):
        """Politely request the phase attempt to stop and terminate its sandbox."""
        self._stop.set()
        self.sandbox.terminate()

    def kill(self):
        """Force-kill the sandbox and any tracked runner process."""
        self._stop.set()
        self.sandbox.kill()
        self._kill_proc()

    def join(self, timeout=None):
        """Wait for the phase worker thread to exit."""
        with self._lock:
            t = self._thread
        if t:
            t.join(timeout)

    def is_alive(self):
        """True while the phase worker thread is still running."""
        with self._lock:
            t = self._thread
        return bool(t is not None and t.is_alive())

    def _kill_proc(self):
        with self._lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

    def _kill_runner(self):
        try:
            self.sandbox.kill()
        except Exception:
            pass
        self._kill_proc()

    def _safe_tail(self, text):
        if text and self.scrubber.hit_fragment(text):
            return "[withheld: possible credential fragment]"
        return text

    def _sanitize_failure(self, reason, log_tail=None, wrapper_text=True):
        if not wrapper_text:
            reason = self._safe_tail(reason)
        if self.scrubber.hit_fragment(reason):
            reason, log_tail = stepmode.LEAK_REASON, None
        log_tail = self._safe_tail(log_tail) if log_tail else None
        if log_tail and self.scrubber.hit_fragment(log_tail):
            log_tail = None
        reason = reason[:REASON_MAX] if reason else None
        return reason, log_tail

    def _abort(self, ctx, reason, log_tail=None, wrapper_text=True):
        raise NotImplementedError

    def _secret_name(self, runner):
        return "oauth-home" if self.allow.auth(runner) == "oauth-home" else "CLAUDE_CODE_OAUTH_TOKEN"

    def _build_argv(self, entry, runner, snap_dir, clone, model, agent):
        values = {
            "prompt_file": os.path.join(snap_dir, "prompt.md"),
            "plan_file": os.path.join(snap_dir, self._plan_file_name),
            "model": model,
            "repo": clone,
        }
        if self.allow.takes(runner, "agent"):
            values["agent"] = agent
        return template.build(entry["argv"], values)

    def _wait(self, proc, deadline):
        while True:
            if self._stop.is_set():
                self._kill_runner()
            remaining = deadline - self.clock()
            if remaining <= 0 and proc.poll() is None:
                self._kill_runner()
                proc.wait()
                return proc.returncode, True
            try:
                return proc.wait(timeout=max(0.01, min(stepmode.POLL_S, remaining))), False
            except Exception as exc:
                if type(exc).__name__ != "TimeoutExpired":
                    raise

    def _run_sandboxed_llm(self, ctx, runner, model, agent, clone, snap_dir, home, snap_files, deadline):
        """Build argv, write snapshot dir, launch tokenless sandboxed LLM, and stream/scrub output."""
        entry = self.allow.runners[runner]
        try:
            argv = self._build_argv(entry, runner, snap_dir, clone, model, agent)
        except template.TemplateError as exc:
            self._abort(ctx, f"{self._phase_name} argv error: {exc}")
            raise _PhaseStop() from None
        self.sandbox.make_snapshot_dir(snap_dir, snap_files)
        auth = self.allow.auth(runner)
        if auth in ("oauth-env", "oauth-home"):
            secret = forwarder.read_key(self.allow.token_file(runner))
            stepmode.StepMode._register_secret(self.scrubber, secret)
            runner_env = sandbox_mod.OAUTH_ENV if auth == "oauth-env" else None
            env = self.sandbox.child_env(
                ctx["run_id"], home, None, None, clone, snap_dir, None,
                epoch=ctx["epoch"], runner_env=runner_env,
            )
            if self.allow.bwrap(runner):
                argv = self.sandbox.confine_argv(env, clone, argv)
            proc = self.sandbox.start(env, clone, argv, secret=secret, secret_name=self._secret_name(runner))
        else:
            env = self.sandbox.child_env(
                ctx["run_id"], home, None, None, clone, snap_dir, self.llm_url,
                epoch=ctx["epoch"],
            )
            if self.allow.bwrap(runner):
                argv = self.sandbox.confine_argv(env, clone, argv)
            proc = self.sandbox.start(env, clone, argv)
        with self._lock:
            self._proc = proc

        out_log = os.path.join(self.log_dir, f"{ctx['run_id']}.log") if self.log_dir else None
        out = stepmode.Output(proc.stdout, out_log, scrubber=self.scrubber, on_leak=self._kill_runner)
        try:
            code, timed_out = self._wait(proc, deadline)
            out.finish(self.finish_timeout)
            if out._thread.is_alive():
                self._kill_runner()
                out._thread.join(self.kill_join_timeout)
        finally:
            with self._lock:
                self._proc = None
            out.close()

        if out.leaked:
            raise scrub.Leak()
        if self._stop.is_set():
            raise _PhaseStop()
        if timed_out:
            self.sandbox.kill()
            self._abort(ctx, f"{self._phase_name} timed out", log_tail=out.tail())
            raise _PhaseStop()
        if code != 0:
            tail = out.tail()
            self._abort(
                ctx,
                tail[-stepmode.TAIL_BYTES:] or f"{self._phase_name} runner exited with code {code}",
                log_tail=tail,
                wrapper_text=False,
            )
            raise _PhaseStop()

    def _read_sandbox_file(self, clone, home, env_var, file_path, script, max_bytes):
        """Read a bounded output file from the sandboxed home directory via `/bin/sh`."""
        read_env = {"PATH": sandbox_mod.RUN_PATH, "HOME": home, env_var: file_path}
        proc = self.sandbox.start(read_env, clone, ["/bin/sh", "-c", script])
        raw = proc.stdout.read(max_bytes + 1) if getattr(proc, "stdout", None) else b""
        rc = proc.wait(timeout=5)
        return raw, rc

    def _scan_texts_for_leak(self, texts):
        """Raise `scrub.Leak` if any text matches registered secrets or pushgate rules."""
        secrets = self.scrubber.secrets()
        for text in texts:
            if not text:
                continue
            res = pushgate.scan(text, secrets=secrets)
            if self.scrubber.hit_fragment(text) or res.hard or res.hold:
                raise scrub.Leak()

    def _before_attempt(self, ctx):
        pass

    def _before_cleanup(self, ctx):
        pass

    def _after_cleanup(self, ctx, run_id):
        pass

    def _attempt(self, ctx, clone, snap_dir):
        raise NotImplementedError

    def _main(self, ctx):
        run_id = ctx["run_id"]
        clone = os.path.join(self.clone_root, run_id)
        snap_dir = os.path.join(self.snapshot_root, run_id)
        self._before_attempt(ctx)
        try:
            self._attempt(ctx, clone, snap_dir)
        except _PhaseStop:
            pass
        except scrub.Leak:
            self._kill_runner()
            if self.ntfy is not None:
                self.ntfy.send("Run blocked", f"{run_id}: credential pattern")
            self._abort(ctx, stepmode.LEAK_REASON)
        except Exception as exc:
            self._log.error("%s failed: %s", self._phase_name, type(exc).__name__)
            if not self._stop.is_set():
                self._abort(ctx, f"{self._phase_name} wrapper error: {type(exc).__name__}")
        finally:
            self._before_cleanup(ctx)
            try:
                self.sandbox.cleanup(run_id, clone)
            except Exception as exc:
                self._log.warning("%s cleanup failed: %s", self._phase_name, type(exc).__name__)
            try:
                gitflow.rmtree(snap_dir)
            except Exception:
                pass
            self._after_cleanup(ctx, run_id)
            if self.on_done:
                self.on_done(run_id)
