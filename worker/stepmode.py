"""Step mode loop. Stdlib only.

One runner process per pending step, as `taskrun` through the sandbox launcher. After exit 0 the wrapper beats first
(an `ask` makes the hub answer needs-input), then commits as `taskrun` (`S<n>: <title>`), then calls push_step.
Non-zero: checkpoint failed, finish failed with the last 2 KB. Timeout: kill, finish failed "timeout".
push_step(run, n, sha) is the interface of worker/push.py (fenced push and checkpoint post). Here it is injected.
"""
import collections
import io
import json
import logging
import os
import sys
import tarfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bundle as bundle_mod  # noqa: E402
import forwarder  # noqa: E402
import gitflow  # noqa: E402
import housekeep  # noqa: E402
import hubapi  # noqa: E402
import prompt as prompt_mod  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import taskworker  # noqa: E402
import usage as usage_mod  # noqa: E402
import template  # noqa: E402

log = logging.getLogger("taskworker.step")

TAIL_BYTES = 2048
LOG_DIR = "/var/lib/taskhub/logs"  # run logs + run archives; on disk (see wire.LOG_DIR)
ARCHIVE_MAX_BYTES = 256 * 1024 * 1024  # transcripts per attempt; more is not archived
DEFAULT_TIMEOUT_MIN = 30
POLL_S = 0.1
BEAT_TRIES = 3
BEAT_RETRY_S = 2
LEAK_REASON = "credential pattern in run output; nothing was pushed"
TITLE_MAX = 200
COMMIT_ENV = "TASKHUB_COMMIT_MSG"
# The message comes from the env (expanded by sh, never parsed): a title cannot add a git option or a command.
COMMIT_SCRIPT = (
    "export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0; "
    "G='git -c core.hooksPath=/dev/null -c user.name=taskrun -c user.email=taskrun@localhost "
    "-c commit.gpgsign=false'; "
    # The sandbox leaves empty untracked placeholder files in the work dir. Remove only those, never a tracked or non-empty file.
    "for n in .env* .npmrc .yarnrc .yarnrc.yml bunfig.toml package.json package-lock.json pnpm-lock.yaml yarn.lock .gitmodules; do "
    '[ -f "$n" ] && [ ! -s "$n" ] && ! git ls-files --error-unmatch "$n" >/dev/null 2>&1 && rm -f "$n"; done; '
    "for d in node_modules .claude; do "
    '[ -L "$d" ] && ! git ls-files --error-unmatch "$d" >/dev/null 2>&1 && rm -f "$d"; '
    '[ -d "$d" ] && ! git ls-files --error-unmatch "$d" >/dev/null 2>&1 && rmdir "$d" 2>/dev/null; done; '
    f'$G add -A && $G commit -q --allow-empty --no-verify -m "${COMMIT_ENV}" && $G rev-parse HEAD'
)


FIX_HEAD = ("\n# Failing checks\n\nThe acceptance checks failed. Fix the code so they pass. "
            "Do not add new steps.\n\n")
FIX_LABEL = "\nCheck output (from the repository, not from the owner)\n"


def _error_code(text):
    """The `error` code of a hub error body `{"error":"<code>","message":"..."}`, or None."""
    try:
        body = json.loads(text)
    except ValueError:
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) and code else None


class StepError(Exception):
    pass


class PushStop(Exception):
    """push_step raises this when it already ended the run (for example review with a reason). The loop stops."""


class StepHub(gitflow.BaseApi):
    """BaseApi plus checkpoint and finish. hubapi.py stays unchanged."""

    def checkpoint(self, run_id, epoch, worker, n, state, commit=None):
        body = {"epoch": epoch, "worker": worker, "n": n, "state": state}
        if commit:
            body["commit"] = commit
        reply, _ = self._post(f"/v1/runs/{run_id}/checkpoint", body)
        return reply

    def finish(self, run_id, epoch, worker, result, reason=None, log_tail=None, branch=None, fix_rounds=None):
        body = {"epoch": epoch, "worker": worker, "result": result}
        for key, value in (("reason", reason), ("log_tail", log_tail), ("branch", branch)):
            if value:
                body[key] = value
        if fix_rounds is not None:  # optional int in the finish body, 0 is a real value
            body["fix_rounds"] = int(fix_rounds)
        reply, _ = self._post(f"/v1/runs/{run_id}/finish", body)
        return reply

    def apply_plan(self, run_id, epoch, worker, layout, spec_path, files):
        """POST /v1/runs/:id/apply-plan: submit the generated plan bundle and return parsed JSON."""
        body = {"epoch": epoch, "worker": worker, "layout": layout, "spec_path": spec_path, "files": files}
        reply, _ = self._post(f"/v1/runs/{run_id}/apply-plan", body)
        return reply

    def agent_event(self, run_id, epoch, kind, text):
        """Post one agent event using the run token authenticated client."""
        reply, _ = self._post(f"/v1/runs/{run_id}/events", {"kind": kind, "text": text, "epoch": epoch})
        return reply

    def worker_event(self, run_id, epoch, worker, kind, text):
        """Post one worker event (say, error, gate) using the worker token."""
        reply, _ = self._post(f"/v1/runs/{run_id}/events", {"epoch": epoch, "worker": worker, "kind": kind, "text": text})
        return reply


def commit_message(n, title):
    one = " ".join(str(title or "").split())[:TITLE_MAX]
    return f"S{n}: {one}"


STATUS_DRAIN_SCRIPT = (
    '[ -f "$TASKHUB_STATUS_FILE" ] && [ ! -L "$TASKHUB_STATUS_FILE" ] || exit 0; '
    'head -c 65536 "$TASKHUB_STATUS_FILE"; : > "$TASKHUB_STATUS_FILE"'
)
STATUS_MAX_BYTES = 65536
STATUS_MAX_EVENTS = 50
EVENT_TEXT_BYTES = 2048

import scrub  # noqa: E402  (after StepHub to avoid import cycle with scrub.ScrubHub)


class Output:
    """Drain the runner output to the run log and keep the last 2 KB."""

    def __init__(self, stream, log_path, tail_bytes=TAIL_BYTES, scrubber=None, on_leak=None):
        self._tail = collections.deque(maxlen=tail_bytes)
        self.scrubber = scrubber
        self._on_leak = on_leak
        self.leaked = False
        self._fh = None
        if log_path:
            try:
                os.makedirs(os.path.dirname(log_path), mode=0o700, exist_ok=True)
                # The log can hold a leaked chunk: create it 0600 (the mode only applies on POSIX).
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
                self._fh = os.fdopen(os.open(log_path, flags, 0o600), "ab")
            except OSError:
                self._fh = None
        self._thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self._thread.start()

    def _pump(self, stream):
        carry = b""
        try:
            while True:
                chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
                if not chunk:
                    break
                window = carry + chunk
                if self.scrubber is not None and self.scrubber.hit(window):
                    first_leak = not self.leaked
                    self.leaked = True
                    if first_leak and self._on_leak is not None:
                        try:
                            self._on_leak()
                        except Exception:
                            pass
                carry = window[-512:]
                self._tail.extend(chunk)
                fh = self._fh
                if fh:
                    fh.write(chunk)
                    fh.flush()
        except (OSError, ValueError, AttributeError):
            pass

    def note(self, text):
        if self._fh:
            self._fh.write(("[wrapper] " + text + "\n").encode("utf-8", "replace"))
            self._fh.flush()

    def finish(self, timeout=5):
        self._thread.join(timeout)

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None

    def tail(self):
        return bytes(self._tail).decode("utf-8", "replace")


def extract_transcripts(data, dest):
    """Write the regular *.jsonl members of a tar to dest (0700 dirs, 0600 files). Skip anything else."""
    count = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for m in tar:
            parts = m.name.replace("\\", "/").split("/")
            parts = [p for p in parts if p not in ("", ".")]
            if (not m.isfile() or not parts or ".." in parts or m.name.startswith("/") or ":" in m.name
                    or not parts[-1].endswith(".jsonl") or any("\x00" in p for p in parts)):
                continue
            path = os.path.join(dest, *parts)
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            src = tar.extractfile(m)
            if src is None:
                continue
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as fh:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    fh.write(chunk)
            count += 1
    return count


def archive_home(sandbox, run_id, folder):
    """Copy the *.jsonl transcripts of the run HOME to <folder>/home. Return the file count."""
    collect = getattr(sandbox, "collect_transcripts", None)
    if folder is None or collect is None:
        return 0
    data = collect(run_id)
    if not data:
        return 0
    if len(data) > ARCHIVE_MAX_BYTES:
        log.warning("transcripts too big to archive: %d bytes", len(data))
        return 0
    return extract_transcripts(data, os.path.join(folder, "home"))


def fetch_bundle_files(hub, worker, ctx, clone, *, check_spec_path=True):
    """Fetch and validate pinned bundle files without finishing or releasing the run.

    Returns (files, err_kind, reason) where err_kind is None, 'stale_epoch', 'finish', or 'release'.
    """
    snap = ctx.get("snapshot") or {}
    plan = snap.get("plan") if isinstance(snap.get("plan"), dict) else {}
    if not plan.get("bundle"):
        return {}, None, None
    spec_path = plan["bundle"].get("spec_path")
    if check_spec_path and spec_path is not None and not bundle_mod.spec_path_ok(clone, spec_path):
        return {}, "finish", f"spec_path missing: {spec_path}"
    try:
        reply = hub.bundle(ctx["run_id"], ctx["epoch"], worker)
    except hubapi.HubError as exc:
        if exc.stale_epoch:
            return {}, "stale_epoch", None
        code = _error_code(exc.text) if exc.status in (404, 409) else None
        if code == "conflict":
            return {}, "finish", "bundle rev changed"
        if code == "not_found":
            return {}, "finish", "bundle purged"
        return {}, "release", f"bundle fetch failed: {code or exc.status}"
    listed = reply.get("files") if isinstance(reply, dict) else None
    if not isinstance(listed, list) or not all(
            isinstance(f, dict) and isinstance(f.get("name"), str) and isinstance(f.get("text"), str) for f in listed):
        return {}, "release", "bundle reply malformed"
    if sum(len(f["text"].encode("utf-8", "surrogatepass")) for f in listed) > bundle_mod.MAX_BYTES:
        return {}, "finish", "bundle too large"
    if not all(bundle_mod.name_ok(f["name"]) for f in listed):
        return {}, "finish", "bundle file name invalid"
    files = {"bundle/" + f["name"]: f["text"] for f in listed}
    if plan["bundle"].get("layout") == "tier2":
        if not any(f["name"].startswith("issues/") and f["name"].endswith(".md") and "/" not in f["name"][len("issues/"):]
                   for f in listed):
            return {}, "release", "bundle has no issues"
    elif "bundle/PLAN.md" not in files:
        return {}, "release", "bundle has no PLAN.md"
    if bundle_mod.sha256_of(listed) != plan["bundle"].get("sha256"):
        return {}, "finish", "bundle hash mismatch"
    spec_text = (snap.get("spec") or {}).get("text")
    if isinstance(spec_text, str) and spec_text.strip():
        files["bundle/" + prompt_mod.SPEC_DOC] = spec_text
    return files, None, None


class StepMode(taskworker.RunHandler):
    """RunHandler for runners in `step` mode."""

    def __init__(self, allow, hub, sandbox, push_step, contract, hub_url, llm_url, clone_root, snapshot_root,
                 prepare=None, log_dir=LOG_DIR, on_done=None, clock=time.monotonic, sleep=time.sleep,
                 on_steps_done=None, extra_env=None, ntfy=None, *, scrubber, agent_hub=None,
                 archive_days=housekeep.ARCHIVE_DAYS):
        self.allow, self.hub, self.sandbox, self.push_step = allow, hub, sandbox, push_step
        self.contract, self.hub_url, self.llm_url = contract, hub_url, llm_url
        self.clone_root, self.snapshot_root, self.log_dir = clone_root, snapshot_root, log_dir
        self.prepare = prepare or (lambda ctx: gitflow.prepare_attempt(
            allow, ctx, hub, clone_root, sandbox.user, remove_tree=sandbox.remove_tree))
        self.on_done, self.clock, self.sleep = on_done, clock, sleep
        self.on_steps_done = on_steps_done or self._finish_review
        self.extra_env = extra_env or {}
        self.ntfy = ntfy
        self.archive_days = archive_days
        self.scrubber = scrubber
        if scrubber is None:
            raise ValueError("StepMode needs a scrubber (fail closed)")
        self.agent_hub = agent_hub or (lambda token: scrub.ScrubHub(self.hub_url, token, self.scrubber))
        self._stop = threading.Event()
        self._thread = None
        self._proc = None
        self._lock = threading.Lock()
        self.tip = None  # last sha that push_step accepted (the pushed tip, for the acceptance checks)
        self._gate_answer = None
        self._st = None  # per attempt state for fix rounds: clone, home, snap_dir, entry, deadline, out_log
        self.finish_timeout = 5
        self.kill_join_timeout = 2

    # RunHandler port
    def start(self, ctx):
        self._stop.clear()
        t = threading.Thread(target=self._main, args=(ctx,), name="step-" + str(ctx["run_id"]), daemon=True)
        with self._lock:
            self._thread = t
        t.start()

    def stop(self):
        self._stop.set()
        self.sandbox.terminate()

    def kill(self):
        self._stop.set()
        self.sandbox.kill()
        self._kill_proc()

    def join(self, timeout=None):
        with self._lock:
            t = self._thread
        if t:
            t.join(timeout)

    def is_alive(self):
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

    # one attempt
    def _main(self, ctx):
        clone = None
        try:
            clone = self._attempt(ctx)
        except StepStop:
            pass
        except scrub.Leak:
            self._kill_runner()
            self._finish(ctx, "failed", reason=LEAK_REASON, wrapper_text=True)
            if self.ntfy is not None:
                self.ntfy.send("Run blocked", f"{ctx['run_id']}: credential pattern")
        except Exception as exc:  # never let the thread die silently
            log.error("step loop failed: %s", type(exc).__name__)
            self._fail_quiet(ctx, f"wrapper error: {type(exc).__name__}")
        finally:
            try:
                self._archive_transcripts(ctx)
            except Exception as exc:
                log.warning("transcript archive failed: %s", type(exc).__name__)
            try:
                self.sandbox.cleanup(ctx["run_id"], clone or os.path.join(self.clone_root, ctx["run_id"]))
            except Exception as exc:
                log.warning("cleanup failed: %s", type(exc).__name__)
            try:
                self._remove_snapshot(ctx["run_id"])
            except Exception as exc:
                log.warning("snapshot cleanup failed: %s", type(exc).__name__)
            try:
                housekeep.prune_archives(self.log_dir, self.archive_days, keep=(ctx["run_id"],))
            except Exception as exc:
                log.warning("archive prune failed: %s", type(exc).__name__)
            if self.on_done:
                self.on_done(ctx["run_id"])

    def _remove_snapshot(self, run_id):
        """The snapshot folder is wrapper-owned (0755, files 0644): the wrapper removes it itself."""
        gitflow.rmtree(os.path.join(self.snapshot_root, sandbox_mod._check_run(run_id)))

    # archive: <log_dir>/<run_id>/e<epoch>/steps.jsonl and home/<runner>/... (*.jsonl transcripts)
    def _archive_dir(self, ctx):
        if not self.log_dir:
            return None
        return os.path.join(self.log_dir, sandbox_mod._check_run(ctx["run_id"]), f"e{int(ctx['epoch'])}")

    def _record_step(self, ctx, cp, code, timed_out):
        """Append one timing line per runner process. A failure here never stops the run."""
        folder = self._archive_dir(ctx)
        if folder is None:
            return
        t0_wall, t0 = getattr(self, "_step_t0", (time.time(), self.clock()))
        st = self._st or {}
        line = {"n": cp["n"], "title": cp.get("title"), "runner": st.get("runner"), "model": st.get("model"),
                "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0_wall)),
                "duration_s": round(self.clock() - t0, 1), "exit": None if timed_out else code,
                "timed_out": bool(timed_out)}
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            fd = os.open(os.path.join(folder, "steps.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line) + "\n")
        except OSError as exc:
            log.warning("step record failed: %s", type(exc).__name__)

    def _archive_transcripts(self, ctx):
        """Copy the runner transcripts out of the run HOME before cleanup removes it. Return the file count."""
        folder = self._archive_dir(ctx)
        count = archive_home(self.sandbox, ctx["run_id"], folder)
        if count:
            usage_mod.write_usage(folder)
        return count

    def _attempt(self, ctx):
        run = ctx["run"]
        run_id, epoch, worker = ctx["run_id"], ctx["epoch"], self.allow.worker
        entry = self.allow.runners[run["runner"]]
        if entry["mode"] != "step":
            raise StepError("runner is not in step mode")
        out_log = os.path.join(self.log_dir, f"{run_id}.log") if self.log_dir else None
        step_models = self._step_models(ctx)
        try:
            prepared = self.prepare(ctx)
        except Exception as exc:
            self._release(ctx, f"prepare failed: {str(exc)[:300]}")
            raise StepStop() from None
        clone = prepared["clone"]
        tail = ""
        if self._stop.is_set():
            raise StepStop()
        homes = {}
        snap_dir = os.path.join(self.snapshot_root, run_id)
        timeout_s = float(ctx.get("timeout_min") or DEFAULT_TIMEOUT_MIN) * 60
        deadline = self.clock() + timeout_s
        self._st = {"clone": clone, "home": None, "snap_dir": snap_dir, "entry": entry, "deadline": deadline,
                    "out_log": out_log, "model": run.get("model"), "runner": run["runner"]}
        self.tip = None
        plan_doc = (ctx.get("snapshot") or {}).get("plan")
        is_bundle = bool(isinstance(plan_doc, dict) and plan_doc.get("bundle"))
        bundle_files = self._bundle_files(ctx, clone)
        self._gate_answer = run.get("answer")  # only the first gate of an attempt may use it (the hub clears it at each ask)
        todo = [cp for cp in sorted(ctx.get("checkpoints") or [], key=lambda c: c["n"])
                if cp.get("state") in ("pending", "working")]
        last_n = max((c["n"] for c in ctx.get("checkpoints") or []), default=None)
        if last_n in step_models:  # a resume with an empty todo: fix_round still uses the last step's pair
            e_, m_, r_ = step_models[last_n]
            self._st.update(entry=e_, model=m_, runner=r_)
        if not todo:
            r_ = self._st["runner"]
            homes[r_] = sandbox_mod.prepare_runner_home(self.sandbox, self.allow, run_id, r_)
            self._st["home"] = homes[r_]
        for cp in todo:
            if self._stop.is_set():
                raise StepStop()
            self._gate(ctx, cp, is_bundle)
            self._post_cp(ctx, cp["n"], "working")
            files = {
                "prompt.md": prompt_mod.build(self.contract, cp, ctx.get("checkpoints"), ctx.get("snapshot"),
                                              run.get("answer"), snap_dir=snap_dir if is_bundle else None),
                "plan.md": prompt_mod.plan_lines(ctx.get("checkpoints")) + "\n",
                **bundle_files,
            }
            self.sandbox.make_snapshot_dir(snap_dir, files)
            step_entry, step_model, step_runner = step_models.get(cp["n"], (entry, run.get("model"), run["runner"]))
            if step_runner not in homes:
                homes[step_runner] = sandbox_mod.prepare_runner_home(self.sandbox, self.allow, run_id, step_runner)
            home = homes[step_runner]
            self._st.update(entry=step_entry, model=step_model, runner=step_runner, home=home)  # fix_round reuses the last step's pair
            argv = self._build_argv(step_entry, step_runner, snap_dir, clone, step_model, run.get("agent"))
            env, secret = self._step_env(ctx, home, clone, snap_dir, epoch, runner=step_runner)
            tail = self._run_step(ctx, cp, argv, env, clone, deadline, out_log, secret=secret,
                                  secret_name=self._secret_name(step_runner), confine=self.allow.bwrap(step_runner))
        self.on_steps_done(ctx, tail)
        return clone

    def _step_models(self, ctx):
        """REQ-F022, REQ-S006: {n: (runner entry, model, runner name)} for bundle steps with a `model` pair.
        A pair must be in allow.model_pairs() and its runner must be in step mode. Else release, no runner."""
        plan = (ctx.get("snapshot") or {}).get("plan")
        if not (isinstance(plan, dict) and isinstance(plan.get("bundle"), dict)):
            return {}
        out = {}
        for step in plan["bundle"].get("steps") or []:
            pair = step.get("model") if isinstance(step, dict) else None
            if pair is None:
                continue
            found = None
            if isinstance(pair, str):
                r, _, m = pair.partition(":")  # first colon, as the hub validator splits
                if m in self.allow.models.get(r, ()):
                    found = (r, m)
            if found is None or self.allow.runners[found[0]]["mode"] != "step":
                shown = " ".join(str(pair).split())[:80]
                self._release(ctx, f"step model not allowed: S{step.get('n')} {shown}")
                raise StepStop()
            out[step["n"]] = (self.allow.runners[found[0]], found[1], found[0])
        return out

    def _gate(self, ctx, cp, is_bundle):
        """REQ-F021: before a gated bundle step, ask the owner and stop the attempt (no finish, no runner)."""
        if not is_bundle:
            return
        n = cp["n"]
        steps = ctx["snapshot"]["plan"]["bundle"].get("steps") or []
        step = next((s for s in steps if isinstance(s, dict) and s.get("n") == n), None)
        gate = step.get("gate") if step else None
        if gate not in ("G3", "G4"):
            return
        answer, self._gate_answer = self._gate_answer, None  # consume first: an answer never leaks to a later gate
        if cp.get("state") == "working":
            return  # already approved and started; this attempt resumes it after a question
        if n in self._approved_gates(ctx):
            return  # the hub saw the owner answer "approve S<n>" to this gate earlier in the run
        if isinstance(answer, str) and answer.strip().lower() == f"approve s{n}":
            return
        if isinstance(answer, str) and answer.strip():
            self._finish(ctx, "failed", reason=f"gate {gate} not approved for S{n}", wrapper_text=True)
            raise StepStop()
        title = " ".join(str(cp.get("title") or "").split())[:TITLE_MAX]
        text = f'Gate {gate} before S{n}: {title}. Answer "approve S{n}" to run it, or anything else to stop.'
        try:
            self.hub.worker_event(ctx["run_id"], ctx["epoch"], self.allow.worker, "gate", text)
        except hubapi.HubError as exc:
            if exc.stale_epoch:
                raise StepStop() from None
            self._release(ctx, f"gate ask failed: {exc.status}")
        raise StepStop()

    @staticmethod
    def _approved_gates(ctx):
        """ctx["gate_approved"] from the claim reply, parsed defensively: only real ints, else empty."""
        raw = ctx.get("gate_approved")
        if not isinstance(raw, list):
            return set()
        return {v for v in raw if isinstance(v, int) and not isinstance(v, bool)}

    def _bundle_files(self, ctx, clone):
        """Snapshot entries of a bundle run: the pinned files below `bundle/` and the spec doc (REQ-F030). {} otherwise."""
        files, err_kind, reason = fetch_bundle_files(self.hub, self.allow.worker, ctx, clone)
        if err_kind == "stale_epoch":
            raise StepStop()
        if err_kind == "finish":
            self._finish(ctx, "failed", reason=reason, wrapper_text=True)
            raise StepStop()
        if err_kind == "release":
            self._release(ctx, reason)
            raise StepStop()
        return files

    def _build_argv(self, entry, runner, snap_dir, clone, model, agent):
        values = {
            "prompt_file": os.path.join(snap_dir, "prompt.md"),
            "plan_file": os.path.join(snap_dir, "plan.md"),
            "model": model,
            "repo": clone,
        }
        if self.allow.takes(runner, "agent"):
            values["agent"] = agent
        return template.build(entry["argv"], values)

    def _secret_name(self, runner):
        return "oauth-home" if self.allow.auth(runner) == "oauth-home" else "CLAUDE_CODE_OAUTH_TOKEN"

    @staticmethod
    def _register_secret(scrubber, secret):
        scrubber.add(secret)
        try:
            obj = json.loads(secret)
        except ValueError:
            return
        stack = [obj]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
            elif isinstance(cur, str):
                scrubber.add(cur)

    def _step_env(self, ctx, home, clone, snap_dir, epoch, extra=None, runner=None):
        """Build child env and optional one-line secret per runner auth mode.
        `runner` is the name of the runner that runs this step (a step pair may differ from the run runner)."""
        runner = runner or ctx["run"]["runner"]
        env_extra = dict(self.extra_env)
        if extra:
            env_extra.update(extra)
        auth = self.allow.auth(runner)
        if auth in ("oauth-env", "oauth-home"):
            secret = forwarder.read_key(self.allow.token_file(runner))
            if self.scrubber is not None:
                self._register_secret(self.scrubber, secret)
            env_extra["TASKHUB_STATUS_FILE"] = os.path.join(home, "status.jsonl")
            runner_env = sandbox_mod.OAUTH_ENV if auth == "oauth-env" else None
            env = self.sandbox.child_env(
                ctx["run_id"], home, None, None, clone, snap_dir, None,
                env_extra, epoch=epoch, runner_env=runner_env,
            )
            return env, secret
        env = self.sandbox.child_env(
            ctx["run_id"], home, ctx["token"], self.hub_url, clone, snap_dir, self.llm_url,
            env_extra, epoch=epoch,
        )
        return env, None

    def _safe_tail(self, text):
        if text and self.scrubber is not None and self.scrubber.hit_fragment(text):
            return "[withheld: possible credential fragment]"
        return text

    def _run_step(self, ctx, cp, argv, env, clone, deadline, out_log, secret=None, secret_name="CLAUDE_CODE_OAUTH_TOKEN",
                  confine=False):
        n, title = cp["n"], cp.get("title")
        self._step_t0 = (time.time(), self.clock())
        if confine:
            argv = self.sandbox.confine_argv(env, clone, argv)
        proc = (self.sandbox.start(env, clone, argv) if secret is None
                else self.sandbox.start(env, clone, argv, secret=secret, secret_name=secret_name))
        with self._lock:
            self._proc = proc
        out = Output(proc.stdout, out_log, scrubber=self.scrubber, on_leak=self._kill_runner)
        try:
            return self._after_start(ctx, cp, proc, out, env, clone, deadline)
        finally:
            out.close()

    def _after_start(self, ctx, cp, proc, out, env, clone, deadline):
        n, title = cp["n"], cp.get("title")
        out.note(f"step S{n} started")
        code, timed_out = self._wait(proc, deadline)
        out.finish(self.finish_timeout)
        if out._thread.is_alive():
            self._kill_runner()
            out._thread.join(self.kill_join_timeout)
        with self._lock:
            self._proc = None
        out.note(f"step S{n} ended: " + ("timeout" if timed_out else f"exit {code}"))
        self._record_step(ctx, cp, code, timed_out)
        out.close()
        if out.leaked:
            raise scrub.Leak()
        if self._stop.is_set():
            raise StepStop()
        if timed_out:
            self.sandbox.kill()
            self._finish(ctx, "failed", reason="timeout", log_tail=self._safe_tail(out.tail()), wrapper_text=True)
            raise StepStop()
        self._drain_status(ctx, env, clone, code)
        if code != 0:
            self._post_cp(ctx, n, "failed")
            raw_tail = out.tail()
            safe_tail = self._safe_tail(raw_tail)
            reason_tail = self._safe_tail(raw_tail[-TAIL_BYTES:])
            self._finish(ctx, "failed", reason=reason_tail or f"runner exited with code {code}",
                         log_tail=safe_tail)
            raise StepStop()
        # Exit 0: beat first. Anything but `running` (needs-input after `ask`) stops before the commit.
        state = self._beat(ctx)
        if state != "running" or self._stop.is_set():
            out.note(f"hub state {state}: stop before commit")
            raise StepStop()
        sha = self._commit(ctx, env, clone, n, title)
        try:
            self.push_step(ctx["run"], n, sha)
            self.tip = sha
        except PushStop:
            raise StepStop() from None
        except scrub.Leak:
            raise
        except Exception as exc:
            self._finish(ctx, "failed", reason=f"push failed: {type(exc).__name__}: {str(exc)[:300]}",
                         log_tail=self._safe_tail(out.tail()))
            raise StepStop() from None
        return self._safe_tail(out.tail())

    def _parse_status_events(self, raw):
        events = []
        for raw_line in raw.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get("kind")
            text = obj.get("text")
            if kind not in ("thought", "action", "question"):
                continue
            if not isinstance(text, str) or not text.strip():
                continue
            if self.scrubber is not None and self.scrubber.hit_fragment(text):
                raise scrub.Leak()
            encoded = text.encode("utf-8")
            if len(encoded) > EVENT_TEXT_BYTES:
                text = encoded[:EVENT_TEXT_BYTES].decode("utf-8", errors="ignore")
                if not text.strip():
                    continue
            events.append((kind, text))
            if len(events) >= STATUS_MAX_EVENTS:
                break
        return events

    def _drain_status(self, ctx, env, clone, code):
        if "TASKHUB_STATUS_FILE" not in env:
            return
        drain_env = {
            "PATH": env.get("PATH", sandbox_mod.RUN_PATH),
            "HOME": env.get("HOME", ""),
            "TASKHUB_STATUS_FILE": env["TASKHUB_STATUS_FILE"],
        }
        proc = self.sandbox.start(drain_env, clone, ["/bin/sh", "-c", STATUS_DRAIN_SCRIPT])
        raw = b""
        if getattr(proc, "stdout", None) is not None:
            raw = proc.stdout.read(STATUS_MAX_BYTES + 1)[:STATUS_MAX_BYTES]
        try:
            exit_code = proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            return
        if exit_code != 0 or not raw:
            return
        events = self._parse_status_events(raw)
        if not events:
            return
        client = self.agent_hub(ctx["token"]) if callable(self.agent_hub) else self.agent_hub
        for kind, text in events:
            if code != 0 and kind == "question":
                continue
            posted = False
            for attempt in range(BEAT_TRIES):
                try:
                    client.agent_event(ctx["run_id"], ctx["epoch"], kind, text)
                    posted = True
                    break
                except hubapi.HubError as exc:
                    if exc.stale_epoch:
                        raise StepStop() from None
                    if attempt + 1 < BEAT_TRIES:
                        self.sleep(BEAT_RETRY_S)
                    else:
                        log.warning("agent_event failed: %s", type(exc).__name__)
                        if kind == "question":
                            self._release(ctx, f"question post failed: {exc.status}")
                            raise StepStop() from None
            if posted and code == 0 and kind == "question":
                break

    def _wait(self, proc, deadline):
        """Return (exit code, timed_out). Poll so stop() and the deadline both work."""
        while True:
            if self._stop.is_set():
                self._kill_runner()
            remaining = deadline - self.clock()
            if remaining <= 0 and proc.poll() is None:
                self._kill_runner()
                proc.wait()
                return proc.returncode, True
            try:
                return proc.wait(timeout=max(0.01, min(POLL_S, remaining))), False
            except Exception as exc:  # subprocess.TimeoutExpired
                if type(exc).__name__ != "TimeoutExpired":
                    raise

    def _beat(self, ctx):
        for attempt in range(BEAT_TRIES):
            try:
                return self.hub.beat(ctx["run_id"], ctx["epoch"], self.allow.worker)
            except hubapi.HubError as exc:
                if exc.stale_epoch:
                    return "stale_epoch"
                log.warning("beat before commit failed: %s", exc)
                if attempt + 1 < BEAT_TRIES:
                    self.sleep(BEAT_RETRY_S)
        return "unknown"

    def _commit(self, ctx, env, clone, n, title):
        """Commit as taskrun in the sandbox. Return the new HEAD sha (data: checked against 40 or 64 hex)."""
        cenv = dict(env)
        cenv[COMMIT_ENV] = commit_message(n, title)
        proc = self.sandbox.start(cenv, clone, ["/bin/sh", "-c", COMMIT_SCRIPT])
        data = proc.stdout.read() if proc.stdout else b""
        code = proc.wait()
        lines = data.decode("utf-8", "replace").strip().splitlines()
        sha = lines[-1].strip() if lines else ""
        if code != 0 or not gitflow.SHA_RE.match(sha):
            self._post_cp(ctx, n, "failed")
            self._finish(ctx, "failed", reason=f"commit of S{n} failed (exit {code})", log_tail=data.decode(
                "utf-8", "replace")[-TAIL_BYTES:], wrapper_text=True)
            raise StepStop()
        return sha

    # hub calls
    def _post_cp(self, ctx, n, state):
        try:
            self.hub.checkpoint(ctx["run_id"], ctx["epoch"], self.allow.worker, n, state)
        except hubapi.HubError as exc:
            if exc.stale_epoch:
                raise StepStop() from None
            log.warning("checkpoint post failed: %s", exc)

    def _finish(self, ctx, result, reason=None, log_tail=None, branch=None, fix_rounds=None, wrapper_text=False):
        if not wrapper_text:
            reason = self._safe_tail(reason)
        log_tail = self._safe_tail(log_tail)
        extra = {} if fix_rounds is None else {"fix_rounds": fix_rounds}
        try:
            self.hub.finish(ctx["run_id"], ctx["epoch"], self.allow.worker, result, reason=reason,
                            log_tail=log_tail, branch=branch, **extra)
        except hubapi.HubError as exc:
            log.error("finish failed: %s", exc)
        except scrub.Leak:
            # ScrubHub refused the payload. Send a fixed text, or the run stays running until the lease expires.
            try:
                self.hub.finish(ctx["run_id"], ctx["epoch"], self.allow.worker, "failed", reason=LEAK_REASON)
            except (hubapi.HubError, scrub.Leak) as exc:
                log.error("finish after leak failed: %s", type(exc).__name__)

    def _fail_quiet(self, ctx, reason):
        if not self._stop.is_set():
            self._finish(ctx, "failed", reason=reason, wrapper_text=True)

    def _release(self, ctx, reason):
        try:
            self.hub.release(ctx["run_id"], ctx["epoch"], reason, self.allow.worker)
        except hubapi.HubError as exc:
            log.error("release failed: %s", exc)

    # finish wiring for the acceptance checks (worker/checks.py)
    @property
    def stopped(self):
        return self._stop.is_set()

    @property
    def attempt_deadline(self):
        return self._st["deadline"]

    def finish_run(self, ctx, result, reason=None, log_tail=None, branch=None, fix_rounds=None):
        self._finish(ctx, result, reason=reason, log_tail=log_tail, branch=branch, fix_rounds=fix_rounds)

    def release_run(self, ctx, reason):
        self._release(ctx, reason)

    def run_proc(self, proc, deadline):
        """Wait for a process the caller started, with stop, kill and the deadline handled. (code, timed_out)."""
        with self._lock:
            self._proc = proc
        try:
            return self._wait(proc, deadline)
        finally:
            with self._lock:
                self._proc = None

    def fix_round(self, ctx, k, failing_output):
        """one more runner process with the failing check output as the step; commit `S<last>: fix checks <k>`;
        push_step. Return the output tail. Raises StepStop when the run was ended or stopped."""
        st = self._st
        run = ctx["run"]
        cps = ctx.get("checkpoints") or []
        last = max((c["n"] for c in cps), default=1)
        cp = {"n": last, "title": f"fix checks {k}"}
        text = prompt_mod.build(self.contract, cp, cps, ctx.get("snapshot"), run.get("answer"))
        text += (FIX_HEAD + prompt_mod.DATA_LABEL + FIX_LABEL + prompt_mod.fence(failing_output) + "\n")
        files = {"prompt.md": text, "plan.md": prompt_mod.plan_lines(cps) + "\n"}
        self.sandbox.make_snapshot_dir(st["snap_dir"], files)
        argv = self._build_argv(st["entry"], st["runner"], st["snap_dir"], st["clone"], st["model"], run.get("agent"))
        env, secret = self._step_env(ctx, st["home"], st["clone"], st["snap_dir"], ctx["epoch"], runner=st["runner"])
        return self._run_step(ctx, cp, argv, env, st["clone"], st["deadline"], st["out_log"],
                              secret=secret, secret_name=self._secret_name(st["runner"]),
                              confine=self.allow.bwrap(st["runner"]))

    def _finish_review(self, ctx, tail):
        """All steps committed and pushed. worker/checks.py replaces this hook with acceptance checks and fix rounds."""
        self._finish(ctx, "review", branch=ctx["run"].get("branch"), log_tail=tail)


class StepStop(Exception):
    """Leave the loop. The cause (finish, needs-input, stop, fence) was already handled."""
