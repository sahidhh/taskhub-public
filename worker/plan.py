"""PlanHandler for sandboxed plan generation from a spec branch (REQ-SBP-010, -011, -017). Stdlib only."""
import hashlib
import json
import logging
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bundle as bundle_mod  # noqa: E402
import gitflow  # noqa: E402
import housekeep  # noqa: E402
import hubapi  # noqa: E402
import phasebase  # noqa: E402
import prompt as prompt_mod  # noqa: E402
import push as push_mod  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import stepmode  # noqa: E402
import taskworker  # noqa: E402
import usage as usage_mod  # noqa: E402
from generated import schema_consts  # noqa: E402

log = logging.getLogger("taskworker.plan")

SPEC_FILE_RX = re.compile(r"(^|/)[^/]*spec[^/]*\.md$", re.IGNORECASE)
PLAN_JSON_MAX_BYTES = bundle_mod.LIMITS["planBundleBytes"] + 65536
PLAN_READ_SCRIPT = (
    '[ ! -L "$TASKHUB_PLAN_FILE" ] || exit 3; '
    '[ -f "$TASKHUB_PLAN_FILE" ] || exit 2; '
    f'head -c {PLAN_JSON_MAX_BYTES + 1} "$TASKHUB_PLAN_FILE"'
)
LAYOUTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "layouts")
WORKER_ROOT = "/opt/taskhub"
REPAIR_FILE_RX = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,99}")
REPAIR_MAX_LINES = 10

_PlanStop = phasebase._PhaseStop
_error_code = phasebase._error_code


def _repair_lines(errors):
    """Deterministic `file:line code` lines. File names come from the model, so unsafe ones are masked."""
    lines = []
    for e in errors[:REPAIR_MAX_LINES]:
        name = e["file"] if isinstance(e["file"], str) and REPAIR_FILE_RX.fullmatch(e["file"]) else "?"
        lines.append(f"{name}:{int(e['line'])} {e['code']}")
    return "\n".join(lines)


def _read_bytes(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


class PlanHandler(phasebase.SandboxedPhaseHandler):
    """RunHandler for `phase == 'plan'` runs. Never pushes: the only write is `apply-plan`."""

    _phase_name = "plan"
    _plan_file_name = "prompt.md"
    _log = log

    def __init__(self, allow, hub, sandbox, llm_url, *,
                 clone_root="/var/lib/taskhub/clones",
                 snapshot_root="/var/lib/taskhub/snaps",
                 log_dir=None, on_done=None, scrubber=None, ntfy=None,
                 archive_days=housekeep.ARCHIVE_DAYS, layouts_dir=LAYOUTS_DIR, worker_root=WORKER_ROOT,
                 clock=time.monotonic, sleep=time.sleep,
                 run=gitflow.default_run, chown=gitflow.chown_tree):
        super().__init__(
            allow, hub, sandbox, llm_url,
            clone_root=clone_root, snapshot_root=snapshot_root, log_dir=log_dir,
            on_done=on_done, scrubber=scrubber, ntfy=ntfy,
            clock=clock, sleep=sleep, run=run, chown=chown,
        )
        self.archive_days, self.layouts_dir = archive_days, layouts_dir
        self.worker_rev = self._read_worker_rev(worker_root)
        self._meta = {}
        self._repair_tpl = None

    def _read_worker_rev(self, root):
        try:
            code, out, _ = self.run(["git", "-C", root, "rev-parse", "HEAD"], gitflow.git_env())
        except OSError:
            return None
        sha = out.decode("ascii", "replace").strip() if code == 0 else ""
        return sha if gitflow.SHA_RE.match(sha) else None

    def _fail(self, ctx, reason, log_tail=None, wrapper_text=True):
        reason, log_tail = self._sanitize_failure(reason, log_tail, wrapper_text=wrapper_text)
        self._meta.update(result="failed", reason=reason)
        try:
            self.hub.finish(ctx["run_id"], ctx["epoch"], self.allow.worker, "failed", reason=reason, log_tail=log_tail)
        except hubapi.HubError as exc:
            log.error("plan finish failed: %s", exc)

    _abort = _fail

    def _read_rules(self, layout):
        """Rules text and hashes, read fresh at the start of each run (REQ-SBP-017 b)."""
        raw = None
        if isinstance(layout, str) and layout in schema_consts.PLAN_LAYOUTS:
            raw = _read_bytes(os.path.join(self.layouts_dir, layout + ".md"))
        if raw is None:
            return None
        repair = _read_bytes(os.path.join(self.layouts_dir, "_repair.md"))
        self._meta["rules_sha256"] = hashlib.sha256(raw).hexdigest()
        self._meta["repair_sha256"] = hashlib.sha256(repair).hexdigest() if repair is not None else None
        self._repair_tpl = repair.decode("utf-8") if repair is not None else None
        return raw.decode("utf-8")

    def _git_out(self, bare, *args):
        return gitflow._git(self.run, gitflow.git_env(), "--git-dir=" + bare, *args)

    def _resolve_spec_path(self, bare, base_branch, spec_branch, tip, pinned):
        if pinned:
            if not gitflow._spec_blob_ok(bare, tip, pinned, self.run):
                raise gitflow.GitflowError(f"spec_path {pinned} is not a regular file on {spec_branch}")
            return pinned
        out = self._git_out(bare, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=AM",
                            f"refs/heads/{base_branch}...refs/heads/{spec_branch}")
        names = [n.decode("utf-8", "replace") for n in out.split(b"\0") if n]
        found = [n for n in names if SPEC_FILE_RX.search(n)]
        if len(found) != 1:
            raise gitflow.GitflowError(f"found {len(found)} spec files on {spec_branch}, need exactly 1")
        if not gitflow._spec_blob_ok(bare, tip, found[0], self.run):
            raise gitflow.GitflowError(f"spec file {found[0]} is not a regular file")
        return found[0]

    def _build_prompt(self, rules, spec_path, clone, home, hint):
        text = rules.replace("{spec_path}", spec_path)
        parts = [
            text.rstrip(),
            (
                f"# Plan Task\n\nThe spec is `{os.path.join(clone, spec_path)}`. Read it. "
                f"The repository is read-only. Do NOT make git commits or push.\n"
                f"Write ONLY the JSON object to `{os.path.join(home, 'plan.json')}`."
            ),
        ]
        if hint and str(hint).strip():
            parts.append(f"# Task data\n\n{prompt_mod.DATA_LABEL}\nOwner hint\n{prompt_mod.fence(str(hint))}")
        return "\n\n".join(parts) + "\n"

    def _run_llm(self, ctx, runner, model, agent, clone, snap_dir, home, prompt_text, deadline):
        self.sandbox.remove_tree(os.path.join(home, "plan.json"))
        self._run_sandboxed_llm(ctx, runner, model, agent, clone, snap_dir, home, {"prompt.md": prompt_text}, deadline)

    def _read_plan_json(self, ctx, clone, home):
        raw, rc = self._read_sandbox_file(
            clone, home, "TASKHUB_PLAN_FILE", os.path.join(home, "plan.json"),
            PLAN_READ_SCRIPT, PLAN_JSON_MAX_BYTES,
        )
        if rc == 2:
            return None, [{"file": "plan.json", "line": 0, "code": "missing"}]
        problem = {3: "plan.json symlink refused"}.get(rc)
        if problem is None and rc != 0:
            problem = f"plan.json read failed (exit {rc})"
        if problem is None and len(raw) > PLAN_JSON_MAX_BYTES:
            problem = "plan.json exceeds size limit"
        if problem:
            self._fail(ctx, problem)
            raise _PlanStop()
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, [{"file": "plan.json", "line": 0, "code": "invalid_json"}]
        files = obj.get("files") if isinstance(obj, dict) else None
        if not isinstance(files, list) or not all(
            isinstance(f, dict) and isinstance(f.get("name"), str) and isinstance(f.get("text"), str) for f in files
        ):
            return None, [{"file": "plan.json", "line": 0, "code": "bad_shape"}]
        files = [{"name": f["name"], "text": f["text"]} for f in files]
        self._scan_texts_for_leak(text for f in files for text in (f["name"], f["text"]))
        return files, []

    def _archive_folder(self, ctx):
        if not self.log_dir:
            return None
        return os.path.join(self.log_dir, sandbox_mod._check_run(ctx["run_id"]), f"e{int(ctx['epoch'])}")

    def _write_meta(self, ctx):
        folder = self._archive_folder(ctx)
        if folder is None:
            return
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            fd = os.open(os.path.join(folder, "meta.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._meta, fh)
        except OSError as exc:
            log.warning("plan meta write failed: %s", type(exc).__name__)

    def _before_attempt(self, ctx):
        self._meta = {
            "kind": "plan", "layout": None, "runner": None, "agent": None, "model": None,
            "worker_rev": self.worker_rev, "spec_branch": None, "spec_sha": None, "spec_path": None,
            "rules_sha256": None, "repair_sha256": None, "repair_limit": self.allow.plan_repair_turns,
            "repair_used": 0, "turn_errors": [], "result": "failed", "reason": "stopped",
        }

    def _before_cleanup(self, ctx):
        self._write_meta(ctx)
        try:
            folder = self._archive_folder(ctx)
            if stepmode.archive_home(self.sandbox, ctx["run_id"], folder):
                usage_mod.write_usage(folder)
        except Exception as exc:
            log.warning("plan transcript archive failed: %s", type(exc).__name__)

    def _after_cleanup(self, ctx, run_id):
        try:
            housekeep.prune_archives(self.log_dir, self.archive_days, keep=(run_id,))
        except Exception as exc:
            log.warning("archive prune failed: %s", type(exc).__name__)

    def _attempt(self, ctx, clone, snap_dir):
        run = ctx["run"]
        run_id, epoch, worker = ctx["run_id"], ctx["epoch"], self.allow.worker
        try:
            snap = gitflow.snapshot_of(ctx, run)
        except gitflow.GitflowError as exc:
            self._fail(ctx, str(exc))
            return
        pg = snap.get("plan_gen") if isinstance(snap.get("plan_gen"), dict) else {}
        layout, spec_branch = pg.get("tier"), pg.get("spec_branch")
        self._meta.update(layout=layout, spec_branch=spec_branch)
        rules = self._read_rules(layout)
        if rules is None:
            self._fail(ctx, f"no rules for layout {layout}")
            return
        runner, model, agent, _ = taskworker.resolve_step_runner(self.allow, run)
        if runner is None:
            self._fail(ctx, "plan needs a step-mode runner; none in allow.json")
            return
        self._meta.update(runner=runner, agent=agent, model=model)
        proj_id = run.get("project")
        proj = self.allow.projects.get(proj_id)
        if not proj:
            self._fail(ctx, f"project {proj_id} not in allow.json")
            return
        bare, base_branch = proj["path"], proj.get("base_branch", "main")
        if not gitflow.is_valid_spec_branch(spec_branch, base_branch):
            self._fail(ctx, f"spec_branch {spec_branch!r} is not a valid spec branch")
            return

        try:
            with push_mod.bare_lock(bare):
                gitflow.refresh(self.allow, proj_id, run=self.run)
                tip = gitflow.branch_tip(bare, spec_branch, run=self.run)
                self._meta["spec_sha"] = tip
                spec_path = self._resolve_spec_path(bare, base_branch, spec_branch, tip, pg.get("spec_path"))
                gitflow.make_clone(bare, tip, clone, self.sandbox.user, run=self.run, chown=self.chown,
                                   remove_tree=self.sandbox.remove_tree)
        except gitflow.GitflowError as exc:
            self._fail(ctx, str(exc))
            return
        self._meta["spec_path"] = spec_path

        rules_sha12 = self._meta["rules_sha256"][:12]
        try:
            self.hub.worker_event(run_id, epoch, worker, "say",
                                  f"plan_rules: {layout} {rules_sha12} {(self.worker_rev or 'none')[:12]}")
        except hubapi.HubError as exc:
            log.warning("plan_rules event failed: %s", exc)

        home = sandbox_mod.prepare_runner_home(self.sandbox, self.allow, run_id, runner)
        prompt_text = self._build_prompt(rules, spec_path, clone, home, pg.get("hint"))
        base_prompt = prompt_text
        timeout_s = float(ctx.get("timeout_min") or stepmode.DEFAULT_TIMEOUT_MIN) * 60
        deadline = self.clock() + timeout_s
        turn = 0
        while True:
            self._run_llm(ctx, runner, model, agent, clone, snap_dir, home, prompt_text, deadline)
            try:
                state = self.hub.beat(run_id, epoch, worker)
            except hubapi.HubError as exc:
                if exc.stale_epoch:
                    reason = "stale_epoch"
                elif _error_code(exc.text) == "not_running":
                    reason = "not_running"
                else:
                    reason = f"beat_error:{exc.status}"
                self._meta.update(result="released", reason=reason)
                return
            t_beat = self.clock()
            if self._stop.is_set():
                return
            if state != "running":
                self._meta.update(result="released", reason=f"state:{state}")
                return
            files, errors = self._read_plan_json(ctx, clone, home)
            if not errors:
                errors = bundle_mod.parse_bundle(layout, files, spec_path=spec_path)["errors"]
            self._meta["turn_errors"].append([e["code"] for e in errors])
            if not errors:
                break
            if turn >= self.allow.plan_repair_turns or self._repair_tpl is None or self.clock() >= deadline:
                self._fail(ctx, "plan bundle invalid: " + _repair_lines(errors).replace("\n", ", "))
                return
            turn += 1
            self._meta["repair_used"] = turn
            prompt_text = base_prompt + "\n" + self._repair_tpl.replace("{errors}", _repair_lines(errors))
        if self.clock() - t_beat > push_mod.FENCE_S:
            self._fail(ctx, "plan apply aborted: more than 240 s since the beat")
            return
        try:
            self.hub.apply_plan(run_id, epoch, worker, layout, spec_path, files)
        except hubapi.HubError as exc:
            if exc.stale_epoch or _error_code(exc.text) == "not_running":
                self._meta.update(
                    result="released",
                    reason="stale_epoch" if exc.stale_epoch else "not_running",
                )
                return
            self._fail(ctx, f"apply_plan failed ({exc.status}): {exc.text[:200]}")
            return
        self._meta.update(result="applied", reason=None)
