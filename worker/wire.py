"""Production wiring for taskworker: StepMode + Pusher + Checks. Stdlib only.

Host note: `bundle_root` (default `/var/lib/taskhub/bundles`) must be writable by `taskrun`
and readable by `taskworker` (mode `1733`: `0733` plus the sticky bit, or one folder per run
with `chown`).
"""
import logging
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import checks as checks_mod  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import merge as merge_mod  # noqa: E402
import plan as plan_mod  # noqa: E402
import push as push_mod  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import scrub as scrub_mod  # noqa: E402
import split as split_mod  # noqa: E402
import stepmode  # noqa: E402
import taskworker  # noqa: E402

log = logging.getLogger("taskworker.wire")

# Disk, not /var/log: a RAM-backed /var/log can truncate files and lose logs.
LOG_DIR = stepmode.LOG_DIR
CLONE_ROOT = "/var/lib/taskhub/clones"
SNAPSHOT_ROOT = "/var/lib/taskhub/snaps"


class PhaseDispatcher(taskworker.RunHandler):
    """Dispatch claimed runs to step, merge, split, or plan handlers; refuse unknown phases as review."""

    def __init__(self, step_handler, merge_handler, split_handler, plan_handler, *, hub, worker_name, on_done=None):
        self.step_handler = step_handler
        self.merge_handler = merge_handler
        self.split_handler = split_handler
        self.plan_handler = plan_handler
        self.hub = hub
        self.worker_name = worker_name
        self.on_done = on_done
        self._lock = threading.Lock()
        self._active = None

    def start(self, ctx):
        run = ctx.get("run") or {}
        phase = run.get("phase")
        if phase is None:
            phase = "run"
        if phase == "run":
            handler = self.step_handler
        elif phase in ("merge_close", "merge_continue"):
            handler = self.merge_handler
        elif phase == "split":
            handler = self.split_handler
        elif phase == "plan":
            handler = self.plan_handler
        else:
            with self._lock:
                self._active = None
            try:
                self.hub.finish(
                    ctx["run_id"],
                    ctx["epoch"],
                    self.worker_name,
                    "review",
                    reason=f"unsupported run phase: {phase}",
                    branch=run.get("branch"),
                )
            except hubapi.HubError as exc:
                log.error("unsupported phase finish failed: %s", exc)
            finally:
                if self.on_done:
                    self.on_done(ctx["run_id"])
            return
        with self._lock:
            self._active = handler
        handler.start(ctx)

    def stop(self):
        with self._lock:
            h = self._active
        if h is not None:
            h.stop()

    def kill(self):
        with self._lock:
            h = self._active
        if h is not None:
            h.kill()

    def join(self, timeout=None):
        with self._lock:
            h = self._active
        if h is not None:
            h.join(timeout)

    def is_alive(self):
        with self._lock:
            h = self._active
        return bool(h is not None and h.is_alive())


def make_bundle_fn(sandbox, clone_root, bundle_root):
    """Return bundle_fn(run, n, sha, base) that creates a git bundle as `taskrun`."""

    def bundle_fn(run, n, sha, base):
        run_id = str(run["id"])
        home = sandbox.home_path(run_id)
        clone = os.path.join(clone_root, run_id)
        path = os.path.join(bundle_root, f"{run_id}-{int(n)}.bundle")
        if os.path.lexists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
        env = {
            "HOME": home,
            "PATH": sandbox_mod.RUN_PATH,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        argv = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "bundle",
            "create",
            path,
            "refs/heads/taskhub",
            "^" + str(base),
        ]
        proc = sandbox.start(env, clone, argv)
        out = proc.stdout.read() if getattr(proc, "stdout", None) else b""
        code = proc.wait()
        if code != 0:
            detail = out.decode("utf-8", "replace").strip()[-300:]
            raise RuntimeError(
                f"git bundle create failed (exit {code}): {detail}"
                if detail
                else f"git bundle create failed (exit {code})"
            )
        chmod_proc = sandbox.start(env, clone, ["chmod", "0644", path])
        if getattr(chmod_proc, "stdout", None) is not None:
            chmod_proc.stdout.read()
        if chmod_proc.wait() != 0:
            raise RuntimeError("bundle chmod failed")
        return path

    return bundle_fn


def build(allow, hub, worker, sandbox, hub_url, llm_url, contract,
          clone_root=CLONE_ROOT,
          snapshot_root=SNAPSHOT_ROOT,
          bundle_root="/var/lib/taskhub/bundles",
          log_dir=LOG_DIR,
          scrubber=None,
          ntfy=None,
          allow_http=False,
          archive_days=stepmode.housekeep.ARCHIVE_DAYS):
    """Assemble and return a StepMode RunHandler wired to Pusher, Checks and Worker."""

    def get_ctx(run_id):
        active = getattr(worker, "active", None)
        if active is None or active.run_id != run_id:
            raise RuntimeError("no active run")
        return active.ctx

    if scrubber is None:
        scrubber = scrub_mod.Scrubber()
    if ntfy is None:
        ntfy = getattr(worker, "ntfy", None)
    bundle_fn = make_bundle_fn(sandbox, clone_root, bundle_root)
    pusher = push_mod.Pusher(allow, hub, bundle_fn, get_ctx, push_allowed=worker.push_allowed, scrubber=scrubber,
                            ntfy=ntfy)
    prepare = pusher.wrap_prepare(lambda ctx: gitflow.prepare_attempt(
        allow, ctx, hub, clone_root, sandbox.user, remove_tree=sandbox.remove_tree))
    check_runner = checks_mod.CheckRunner(allow, sandbox, scrubber)
    step_handler = stepmode.StepMode(
        allow,
        hub,
        sandbox,
        pusher.push_step,
        contract,
        hub_url,
        llm_url,
        clone_root,
        snapshot_root,
        prepare=prepare,
        log_dir=log_dir,
        on_done=worker.run_finished,
        ntfy=ntfy,
        scrubber=scrubber,
        agent_hub=lambda token: scrub_mod.ScrubHub(hub_url, token, scrubber, allow_http=allow_http),
        archive_days=archive_days,
    )
    step_handler.on_steps_done = checks_mod.Checks(allow, step_handler, executor=check_runner).on_steps_done
    merge_handler = merge_mod.MergeHandler(
        allow,
        hub,
        check_runner,
        sandbox,
        clone_root=clone_root,
        log_dir=log_dir,
        on_done=worker.run_finished,
        push_allowed=worker.push_allowed,
        scrubber=scrubber,
        ntfy=ntfy,
    )
    split_handler = split_mod.SplitHandler(
        allow,
        hub,
        sandbox,
        contract,
        llm_url,
        clone_root=clone_root,
        snapshot_root=snapshot_root,
        log_dir=log_dir,
        on_done=worker.run_finished,
        scrubber=scrubber,
        ntfy=ntfy,
    )
    plan_handler = plan_mod.PlanHandler(
        allow,
        hub,
        sandbox,
        llm_url,
        clone_root=clone_root,
        snapshot_root=snapshot_root,
        log_dir=log_dir,
        on_done=worker.run_finished,
        scrubber=scrubber,
        ntfy=ntfy,
        archive_days=archive_days,
    )
    return PhaseDispatcher(
        step_handler,
        merge_handler,
        split_handler,
        plan_handler,
        hub=hub,
        worker_name=allow.worker,
        on_done=worker.run_finished,
    )
