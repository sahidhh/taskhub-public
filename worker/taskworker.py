"""taskworker daemon core: readiness, claim loop, beat loop, self-fence.

The runner is a RunHandler (start(ctx), stop(), kill()) installed by wire.build. Without a handler the worker
never claims. One run at a time. Stdlib only. Linux only, except with --dev (tests).
"""
import argparse
import datetime
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import allow as allow_mod  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import ready as ready_mod  # noqa: E402

log = logging.getLogger("taskworker")

IDLE_POLL_S = 30
BEAT_S = 60
FENCE_S = 240  # step 3: 240 s after the last good beat, on the monotonic clock
TICK_S = 5
READY_RETRY_S = 300
STOP_JOIN_S = 15


class RunHandler:
    """Port for the runner. stop() = polite stop and drop work. kill() = hard kill (fence)."""

    def start(self, ctx):
        raise NotImplementedError

    def stop(self):
        raise NotImplementedError

    def kill(self):
        raise NotImplementedError

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return False


class Active:
    def __init__(self, ctx, now):
        self.ctx = ctx
        self.run_id = ctx["run_id"]
        self.epoch = ctx["epoch"]
        self.last_good = now  # the claim itself starts the lease
        self.last_try = now
        self.dropping = False


def resolve_step_runner(allow, run):
    """Pick a step-mode runner for the split and plan phases; clear foreign model/agent on fallback."""
    orig = run.get("runner")
    if orig in allow.runners and allow.runners[orig].get("mode") == "step":
        return (orig, run.get("model"), run.get("agent"), False)
    candidates = sorted(name for name, entry in allow.runners.items() if entry.get("mode") == "step")
    if not candidates:
        return (None, None, None, True)
    return (candidates[0], None, None, True)


def _check_runner_fields(allow, runner, agent, model):
    for field, value, table, label in (("agent", agent, allow.agents, "agent"), ("model", model, allow.models, "model")):
        if value is None:
            continue
        if value not in table.get(runner, []):
            return f"{label} {value} is not listed for runner {runner}"
        if not allow.takes(runner, field):
            return f"runner takes no {label}"
    return None


def recheck(allow, reply):
    """Post-claim check. Return a release reason, or None when the run is allowed."""
    run = reply.get("run") or {}
    project = reply.get("project") or {}
    pid, runner = run.get("project"), run.get("runner")
    if pid not in allow.projects:
        return f"project {pid} is not in allow.json"
    hub_checks = project.get("checks") or {}
    snap = run.get("snapshot") or reply.get("snapshot") or {}
    problem = allow_mod.check_problem(allow.projects[pid].get("checks", {}),
                                      allow_mod.check_names(snap, hub_checks), hub_checks)
    if problem:
        return problem
    phase = run.get("phase")
    if phase is None:
        phase = "run"
    if phase not in ("run", "merge_close", "merge_continue", "split", "plan"):
        return None  # PhaseDispatcher finishes unknown phases as 'review' cleanly
    if phase in ("merge_close", "merge_continue"):
        return None
    base = allow.projects[pid].get("base_branch", "main")
    branches = [("base_branch", snap.get("base_branch")), ("spec_branch", snap.get("spec_branch"))]
    if phase == "plan":
        branches.append(("plan_gen.spec_branch", (snap.get("plan_gen") or {}).get("spec_branch")))
    for label, value in branches:
        if value is not None and not gitflow.is_valid_spec_branch(value, base):
            return f"{label} {value!r} is not a valid spec branch"
    if phase in ("split", "plan"):
        sr, sm, sa, fell_back = resolve_step_runner(allow, run)
        if sr is None:
            return f"{phase} needs a step-mode runner; none in allow.json"
        if not fell_back:
            return _check_runner_fields(allow, sr, sa, sm)
        return None
    if runner not in allow.runners:
        return f"runner {runner} is not in allow.json"
    plan = snap.get("plan") if isinstance(snap, dict) else None
    if isinstance(plan, dict) and plan.get("bundle") and allow.runners[runner].get("mode") != "step":
        return f"bundle runs need a step-mode runner, {runner} is {allow.runners[runner].get('mode')}"
    return _check_runner_fields(allow, runner, run.get("agent"), run.get("model"))


class Worker:
    def __init__(self, allow, hub, ntfy, handler=None, dev=False, token_path="/etc/taskworker/token",
                 host=None, clock=time.monotonic, wall=time.time, sleep=time.sleep, stop_join_s=STOP_JOIN_S):
        self.allow, self.hub, self.ntfy, self.handler = allow, hub, ntfy, handler
        self.dev, self.token_path, self.host = dev, token_path, host
        self.clock, self.wall, self.sleep = clock, wall, sleep
        self.stop_join_s = stop_join_s
        self.active = None
        self.gate_open = False  # push gate: closed unless a run holds a good lease
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._alerted = False
        self._boot = True
        self._day, self._first_claims = None, 0

    # readiness
    def ensure_ready(self):
        if self.dev:
            return True
        bad = ready_mod.check(self.allow, self.token_path, self.host)
        if bad:
            for line in bad:
                log.error("not ready: %s", line)
            if not self._alerted:
                self._alerted = True
                self.ntfy.send("Worker not ready", f"worker {self.allow.worker} not ready: " + "; ".join(bad))
            return False
        self._alerted = False
        return True

    # claim
    def _resume_only(self):
        day = datetime.datetime.fromtimestamp(self.wall(), datetime.timezone.utc).date()
        if day != self._day:
            self._day, self._first_claims = day, 0
        return self._first_claims >= self.allow.ceiling["runs_per_day"]

    def claim_once(self):
        """Try one claim. Return the seconds to wait before the next poll (0 = a run started)."""
        with self._lock:
            if self.active is not None:
                return 1
        if self.handler is None:
            log.warning("no runner handler installed: not claiming")
            return IDLE_POLL_S
        if not self.ensure_ready():
            return READY_RETRY_S
        a = self.allow
        body = {
            "worker": a.worker, "projects": sorted(a.projects), "runners": sorted(a.runners),
            "agent_pairs": a.agent_pairs(), "model_pairs": a.model_pairs(),
            "resume_only": self._resume_only(), "runner_cfg": a.runner_cfg(),
        }
        if self._boot:
            body["boot"] = True
        try:
            reply, poll = self.hub.claim(body)
        except hubapi.HubError as exc:
            log.warning("claim failed: %s", exc)
            return IDLE_POLL_S
        self._boot = False
        wait = poll if poll else IDLE_POLL_S
        run = reply.get("run")
        if not run:
            return wait
        if run.get("attempt") == 1:
            self._first_claims += 1
        ctx = {
            "run_id": run["id"], "epoch": reply["epoch"], "token": reply.get("token"), "run": run,
            "snapshot": reply.get("snapshot"), "checkpoints": reply.get("checkpoints", []),
            "project": reply.get("project"), "timeout_min": run.get("timeout_min"),
            "stale_min": run.get("stale_min"),
            "gate_approved": reply.get("gate_approved") or [],  # gates the owner approved (from run_events)
        }
        reason = recheck(a, reply)
        if reason:
            self._release(ctx, reason)
            return 0
        with self._lock:
            self.active = Active(ctx, self.clock())
            self.gate_open = True
        try:
            self.handler.start(ctx)
        except Exception as exc:  # the runner failed to start: give the run back
            log.error("runner start failed: %s", type(exc).__name__)
            self._drop(self.active, "start failed", kill=True)
            self._release(ctx, f"runner start failed: {type(exc).__name__}")
        return 0

    def _release(self, ctx, reason):
        log.warning("release %s: %s", ctx["run_id"], reason)
        try:
            self.hub.release(ctx["run_id"], ctx["epoch"], reason, self.allow.worker)
        except hubapi.HubError as exc:
            log.error("release failed: %s", exc)

    # beat and fence
    def _drop(self, a, why, kill=False):
        with self._lock:
            if a is None or self.active is not a or a.dropping:
                return
            a.dropping = True
            self.gate_open = False
            handler = self.handler
            log.warning("run %s dropped: %s", a.run_id, why)
        try:
            if handler is not None:
                (handler.kill if kill else handler.stop)()
                self._wait_handler(handler, kill)
        finally:
            with self._lock:
                if self.active is a:
                    self.active = None

    def _wait_handler(self, handler, kill):
        join = getattr(handler, "join", None)
        if not callable(join):
            return
        is_alive = getattr(handler, "is_alive", None)
        if not callable(is_alive):
            join(self.stop_join_s)
            return
        if not kill and is_alive():
            join(self.stop_join_s)
            if is_alive():
                log.warning("runner did not stop within %ss; escalating to kill", self.stop_join_s)
                handler.kill()
        while is_alive():
            join(60)
            if is_alive():
                log.warning("waiting for dropped runner thread to exit")

    def beat_once(self):
        with self._lock:
            a = self.active
            if a is None or a.dropping:
                return
            a.last_try = self.clock()
        try:
            state = self.hub.beat(a.run_id, a.epoch, self.allow.worker)
        except hubapi.HubError as exc:
            if exc.stale_epoch:
                self._drop(a, "stale epoch", kill=True)
            else:
                log.warning("beat failed: %s", exc)
            return
        if state == "running":
            with self._lock:
                a.last_good = self.clock()
        else:
            self._drop(a, f"hub state is {state}")

    def fence_check(self):
        with self._lock:
            a = self.active
            drop = a is not None and not a.dropping and self.clock() - a.last_good >= FENCE_S
        if drop:
            self._drop(a, "self-fence: no good beat for 240 s", kill=True)

    def supervise_tick(self):
        with self._lock:
            a = self.active
            due = a is not None and not a.dropping and self.clock() - a.last_try >= BEAT_S
        if due:
            try:
                self.beat_once()
            except Exception as exc:  # e.g. http.client.HTTPException: the fence below must still run
                log.warning("beat error: %s", type(exc).__name__)
        self.fence_check()

    def push_allowed(self, run_id):
        """The wrapper asks before each push."""
        with self._lock:
            a = self.active
            return bool(self.gate_open and a is not None and a.run_id == run_id
                        and self.clock() - a.last_good < FENCE_S)

    def run_finished(self, run_id):
        """The runner calls this when its work ends (finish was sent)."""
        with self._lock:
            if self.active is not None and self.active.run_id == run_id and not self.active.dropping:
                self.active, self.gate_open = None, False

    # main loops
    def _supervise_loop(self):
        while not self._stop.is_set():
            try:
                self.supervise_tick()
            except Exception as exc:  # the thread must never die: beats and the self-fence depend on it
                log.error("supervise error: %s", type(exc).__name__)
                try:
                    self.fence_check()
                except Exception as exc2:
                    log.error("fence check error: %s", type(exc2).__name__)
            self.sleep(TICK_S)

    def stop(self):
        self._stop.set()

    def run_forever(self):
        threading.Thread(target=self._supervise_loop, daemon=True).start()
        while not self._stop.is_set():
            wait = self.claim_once()
            if wait:
                self.sleep(wait)


def _read_token(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def _days(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number of days: {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError("days must be 0 (keep forever) or more")
    return value


def main(argv=None):
    p = argparse.ArgumentParser(prog="taskworker")
    p.add_argument("--allow", default="/etc/taskworker/allow.json")
    p.add_argument("--token-file", default="/etc/taskworker/token")
    p.add_argument("--url", default=os.environ.get("TASKHUB_URL", ""))
    p.add_argument("--llm-url", default=os.environ.get("TASKHUB_LLM_URL", ""))
    p.add_argument("--ntfy-url", default=os.environ.get("NTFY_URL", ""))
    p.add_argument("--ntfy-token-file", default=os.environ.get("NTFY_TOKEN_FILE", "/etc/taskworker/ops-token"))
    p.add_argument("--log-dir", default=os.environ.get("TASKWORKER_LOG_DIR") or None,
                   help="run logs and run archives (default /var/lib/taskhub/logs)")
    p.add_argument("--archive-days", type=_days, default=os.environ.get("TASKWORKER_ARCHIVE_DAYS") or "30",
                   help="keep run archives this many days (0 = keep forever)")
    p.add_argument("--dev", action="store_true", help="skip host readiness items (tests)")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not args.dev and not sys.platform.startswith("linux"):
        log.error("taskworker runs on Linux only (use WSL2 on Windows)")
        return 2
    if not args.url:
        log.error("TASKHUB_URL or --url is required")
        return 2
    contract_path = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cli", "contract.md"))
    try:
        allow = allow_mod.load(args.allow)
        token = _read_token(args.token_file)
        with open(contract_path, "r", encoding="utf-8") as fh:
            contract = fh.read()
    except (allow_mod.AllowError, OSError) as exc:
        log.error("refusing to start: %s", exc)
        return 2
    try:
        ntfy_token = _read_token(args.ntfy_token_file)
    except OSError:
        ntfy_token = ""
    import housekeep
    import sandbox as sandbox_mod
    import scrub
    import stepmode
    import wire

    log_dir = args.log_dir or wire.LOG_DIR
    scrubber = scrub.Scrubber()
    hub = scrub.ScrubHub(args.url, token, scrubber, allow_http=args.dev)
    worker = Worker(allow, hub, hubapi.OpsNtfy(args.ntfy_url, ntfy_token, allow_http=args.dev),
                    dev=args.dev, token_path=args.token_file)
    sandbox = sandbox_mod.Sandbox()
    worker.handler = wire.build(allow, hub, worker, sandbox, args.url, args.llm_url, contract,
                                scrubber=scrubber, allow_http=args.dev, archive_days=args.archive_days,
                                log_dir=log_dir)
    if not args.dev:
        try:
            housekeep.prune_archives(log_dir, args.archive_days)
            housekeep.sweep_leftovers(
                sandbox, log_dir, lambda run_id, dest: stepmode.archive_home(sandbox, run_id, dest),
                roots=(wire.CLONE_ROOT, wire.SNAPSHOT_ROOT), check_root=os.path.join(sandbox.home_root, "checks"),
                active=lambda: worker.active.run_id if worker.active is not None else None)
            housekeep.sweep_bare_locks(p["path"] for p in allow.projects.values())
        except Exception as exc:  # housekeeping must never stop the worker
            log.warning("startup housekeeping failed: %s", type(exc).__name__)
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        worker.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
