"""SplitHandler for sandboxed auto step splitting. Stdlib only."""
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bundle as bundle_mod  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import phasebase  # noqa: E402
import prompt as prompt_mod  # noqa: E402
import push as push_mod  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import stepmode  # noqa: E402
import taskworker  # noqa: E402

log = logging.getLogger("taskworker.split")

NUMSTAT_MAX_BYTES = 16384
SPLIT_MAX_BYTES = 65536
SPLIT_READ_SCRIPT = (
    '[ ! -L "$TASKHUB_SPLIT_FILE" ] || exit 3; '
    '[ -f "$TASKHUB_SPLIT_FILE" ] || exit 2; '
    'head -c 65537 "$TASKHUB_SPLIT_FILE"'
)

_SplitStop = phasebase._PhaseStop
_error_code = phasebase._error_code


def _try_branch_tip(bare, branch, run=gitflow.default_run):
    if not gitflow.BRANCH_RE.match(str(branch)):
        return None
    code, out, _ = run(
        gitflow.git_argv("--git-dir=" + bare, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}"),
        gitflow.git_env(),
    )
    if code != 0:
        return None
    sha = out.decode("ascii", "replace").strip()
    return sha if gitflow.SHA_RE.match(sha) else None


class SplitHandler(phasebase.SandboxedPhaseHandler):
    """RunHandler for `phase == 'split'` runs."""

    _phase_name = "split"
    _plan_file_name = "plan.md"
    _log = log

    def __init__(self, allow, hub, sandbox, contract, llm_url, *,
                 clone_root="/var/lib/taskhub/clones",
                 snapshot_root="/var/lib/taskhub/snaps",
                 log_dir=None, on_done=None, scrubber=None, ntfy=None,
                 clock=time.monotonic, sleep=time.sleep,
                 run=gitflow.default_run, chown=gitflow.chown_tree):
        super().__init__(
            allow, hub, sandbox, llm_url,
            clone_root=clone_root, snapshot_root=snapshot_root, log_dir=log_dir,
            on_done=on_done, scrubber=scrubber, ntfy=ntfy,
            clock=clock, sleep=sleep, run=run, chown=chown,
        )
        self.contract = contract

    def _finish_review(self, ctx, reason, log_tail=None, wrapper_text=True):
        reason, log_tail = self._sanitize_failure(reason, log_tail, wrapper_text=wrapper_text)
        try:
            self.hub.finish(
                ctx["run_id"], ctx["epoch"], self.allow.worker, "review",
                reason=reason, log_tail=log_tail,
                branch=(ctx.get("run") or {}).get("branch"),
            )
        except hubapi.HubError as exc:
            log.error("split finish review failed: %s", exc)

    _abort = _finish_review

    def _blocked_numstat(self, bare, run_id, base_sha):
        if not base_sha:
            return None
        prefix = f"refs/taskhub/{run_id}/"
        env = gitflow.git_env()
        code, out, _ = self.run(gitflow.git_argv("--git-dir=" + bare, "for-each-ref", "--format=%(refname)", prefix), env)
        if code != 0 or not out:
            return None
        candidates = []
        for raw in out.decode("utf-8", "replace").splitlines():
            ref = raw.strip()
            if ref.startswith(prefix):
                tail = ref[len(prefix):]
                if tail.isdigit():
                    candidates.append((int(tail), ref))
        for _, ref in sorted(candidates, reverse=True):
            c_anc, _, _ = self.run(
                gitflow.git_argv("--git-dir=" + bare, "merge-base", "--is-ancestor", base_sha, ref), env
            )
            if c_anc == 0:
                c_diff, d_out, _ = self.run(
                    gitflow.git_argv(
                        "--git-dir=" + bare, "diff", "--numstat", "--no-renames",
                        "--no-ext-diff", "--no-textconv", base_sha, ref,
                    ),
                    env,
                )
                if c_diff != 0 or not d_out:
                    return None
                lines = []
                for line in d_out.decode("utf-8", "replace").splitlines():
                    lines.append("[redacted]" if self.scrubber.hit_fragment(line) else line)
                joined = "\n".join(lines).encode("utf-8")[:NUMSTAT_MAX_BYTES]
                return joined.decode("utf-8", "ignore").strip() or None
        return None

    def _build_prompt(self, ctx, step_n, max_parts, home, numstat, base_sha, snap_dir, bundle_files):
        snap = ctx.get("snapshot") or {}
        split_cfg = snap.get("split") or {}
        hint = split_cfg.get("hint")
        plan = snap.get("plan") if isinstance(snap.get("plan"), dict) else {}
        is_bundle = bool(plan.get("bundle"))
        split_path = os.path.join(home, "split.json")
        parts = [
            self.contract.rstrip(),
            (
                f"# Split Task\n\nSplit step S{step_n} into 2 to {max_parts} smaller steps.\n"
                f"Inspect the repository read-only. Do NOT make git commits or push.\n"
                f'Write ONLY a JSON object `{{"parts":[{{"title":"...","body":"..."}}]}}` to `{split_path}`.'
            ),
        ]
        if base_sha is None:
            parts.append("Note: the repository is currently empty (no commits yet).")
        lines = prompt_mod.plan_lines(ctx.get("checkpoints"))
        if lines:
            parts.append(f"# Plan\n\n{lines}")
        if is_bundle:
            block = prompt_mod._bundle_block(step_n, plan["bundle"], snap_dir, bool(((snap.get("spec") or {}).get("text") or "").strip()))
            if block:
                parts.append(block)
        data_blocks = []
        if hint and str(hint).strip():
            data_blocks.append(f"{prompt_mod.DATA_LABEL}\nOwner hint\n{prompt_mod.fence(str(hint))}")
        if numstat:
            data_blocks.append(f"{prompt_mod.DATA_LABEL}\nBlocked attempt diff --numstat\n{prompt_mod.fence(numstat)}")
        if not is_bundle:
            for label, doc in (("Spec", snap.get("spec")), ("Plan", snap.get("plan"))):
                blk = prompt_mod._doc(label, doc)
                if blk:
                    data_blocks.append(blk)
        if data_blocks:
            parts.append("# Task data\n\n" + "\n\n".join(data_blocks))
        return "\n\n".join(parts) + "\n"

    def _run_llm(self, ctx, split_runner, split_model, split_agent, clone, snap_dir, home, files_map, numstat, base_sha, step_n, max_parts):
        prompt_text = self._build_prompt(ctx, step_n, max_parts, home, numstat, base_sha, snap_dir, files_map)
        snap_files = {
            "prompt.md": prompt_text,
            "plan.md": prompt_mod.plan_lines(ctx.get("checkpoints")) + "\n",
            **files_map,
        }
        timeout_s = float(ctx.get("timeout_min") or stepmode.DEFAULT_TIMEOUT_MIN) * 60
        deadline = self.clock() + timeout_s
        self._run_sandboxed_llm(ctx, split_runner, split_model, split_agent, clone, snap_dir, home, snap_files, deadline)

    def _read_split_json(self, ctx, clone, home, max_parts):
        raw, rc = self._read_sandbox_file(
            clone, home, "TASKHUB_SPLIT_FILE", os.path.join(home, "split.json"),
            SPLIT_READ_SCRIPT, SPLIT_MAX_BYTES,
        )
        if rc == 2:
            self._finish_review(ctx, "split.json missing")
            raise _SplitStop()
        if rc == 3:
            self._finish_review(ctx, "split.json symlink refused")
            raise _SplitStop()
        if rc != 0:
            self._finish_review(ctx, f"split.json read failed (exit {rc})")
            raise _SplitStop()
        if len(raw) > SPLIT_MAX_BYTES:
            self._finish_review(ctx, "split.json exceeds 64 KB")
            raise _SplitStop()
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._finish_review(ctx, "split.json is not valid JSON")
            raise _SplitStop() from None
        parts = obj.get("parts") if isinstance(obj, dict) else None
        if not isinstance(parts, list) or not (2 <= len(parts) <= max_parts):
            self._finish_review(ctx, f"split.json parts must contain 2..{max_parts} items")
            raise _SplitStop()
        clean_parts = []
        for idx, p in enumerate(parts, 1):
            if not isinstance(p, dict) or not isinstance(p.get("title"), str):
                self._finish_review(ctx, f"split.json part {idx} missing title")
                raise _SplitStop()
            title = p["title"]
            trimmed = title.strip()
            if not trimmed or any(c in trimmed for c in ("\r", "\n", "\u2028", "\u2029")) or len(trimmed) > stepmode.TITLE_MAX:
                self._finish_review(ctx, f"split.json part {idx} invalid title")
                raise _SplitStop()
            body = p.get("body")
            if body is not None:
                if not isinstance(body, str) or len(body.encode("utf-8")) > bundle_mod.LIMITS["docBytes"]:
                    self._finish_review(ctx, f"split.json part {idx} invalid body")
                    raise _SplitStop()
            self._scan_texts_for_leak((title, body or ""))
            clean_parts.append({"title": title, "body": body})
        return clean_parts

    def _attempt(self, ctx, clone, snap_dir):
        run = ctx["run"]
        run_id, epoch = ctx["run_id"], ctx["epoch"]
        split_runner, split_model, split_agent, _ = taskworker.resolve_step_runner(self.allow, run)
        if split_runner is None:
            self._finish_review(ctx, "split needs a step-mode runner; none in allow.json")
            return
        checkpoints = ctx.get("checkpoints") or []
        split_cfg = (ctx.get("snapshot") or {}).get("split") or {}
        step_n = split_cfg.get("step_n")
        target_cp = next((c for c in checkpoints if c.get("n") == step_n), None) if isinstance(step_n, int) and not isinstance(step_n, bool) else None
        if target_cp is None or target_cp.get("state") == "completed":
            self._finish_review(ctx, "invalid or completed split target step")
            return
        max_parts = bundle_mod.LIMITS["planMaxSteps"] - len(checkpoints) + 1
        if max_parts < 2:
            self._finish_review(ctx, "cannot split: at 12-step limit")
            return
        proj_id = run.get("project")
        proj = self.allow.projects.get(proj_id)
        if not proj:
            self._finish_review(ctx, f"project {proj_id} not in allow.json")
            return
        bare, base_branch = proj["path"], gitflow.base_branch_of(ctx, run, proj)

        with push_mod.bare_lock(bare):
            gitflow.refresh(self.allow, proj_id, run=self.run)
            base_sha = gitflow.last_checkpoint_commit(checkpoints) or run.get("base_sha") or _try_branch_tip(bare, base_branch, run=self.run)
            numstat = self._blocked_numstat(bare, run_id, base_sha)
            if base_sha is not None:
                gitflow.make_clone(bare, base_sha, clone, self.sandbox.user, run=self.run, chown=self.chown, remove_tree=self.sandbox.remove_tree)
            else:
                self.sandbox.remove_tree(clone)
                os.makedirs(clone, mode=0o555, exist_ok=True)
                self.chown(clone, self.sandbox.user)
                os.chmod(clone, 0o555)

        files_map, err_kind, reason = stepmode.fetch_bundle_files(
            self.hub, self.allow.worker, ctx, clone, check_spec_path=(base_sha is not None)
        )
        if err_kind == "stale_epoch":
            return
        if err_kind is not None:
            self._finish_review(ctx, reason)
            return

        home = sandbox_mod.prepare_runner_home(self.sandbox, self.allow, run_id, split_runner)
        self._run_llm(ctx, split_runner, split_model, split_agent, clone, snap_dir, home, files_map, numstat, base_sha, step_n, max_parts)

        try:
            state = self.hub.beat(run_id, epoch, self.allow.worker)
        except hubapi.HubError:
            return
        if state != "running" or self._stop.is_set():
            return

        parts = self._read_split_json(ctx, clone, home, max_parts)
        snap = ctx.get("snapshot") or {}
        plan = snap.get("plan") if isinstance(snap.get("plan"), dict) else {}
        bundle_meta = plan.get("bundle")
        try:
            if bundle_meta:
                layout = bundle_meta.get("layout")
                spec_path = bundle_meta.get("spec_path")
                orig_files = [
                    {"name": k[len("bundle/"):], "text": v}
                    for k, v in files_map.items()
                    if k.startswith("bundle/") and k != "bundle/" + prompt_mod.SPEC_DOC
                ]
                if layout == "tier2":
                    new_files = bundle_mod.rebuild_tier2(orig_files, mode="split", step_n=step_n, parts=parts, spec_path=spec_path)
                else:
                    new_files = bundle_mod.rebuild_tier3(orig_files, mode="split", step_n=step_n, parts=parts, spec_path=spec_path, strip_suffix=True)
                if bundle_mod.parse_bundle(layout, new_files, spec_path=spec_path)["errors"]:
                    raise ValueError("rebuilt bundle validation failed")
                self.hub.apply_split(run_id, epoch, self.allow.worker, files=new_files)
            else:
                spec_bytes = len(((snap.get("spec") or {}).get("text") or "").encode("utf-8"))
                new_plan = bundle_mod.rebuild_legacy_plan(plan.get("text") or "", mode="split", step_n=step_n, parts=parts, spec_bytes=spec_bytes)
                if bundle_mod.parse_plan(new_plan)["errors"]:
                    raise ValueError("rebuilt plan validation failed")
                self.hub.apply_split(run_id, epoch, self.allow.worker, plan_text=new_plan)
        except ValueError as exc:
            self._finish_review(ctx, f"invalid split rebuild: {exc}")
        except hubapi.HubError as exc:
            if exc.stale_epoch or _error_code(exc.text) == "not_running":
                return
            self._finish_review(ctx, f"apply_split failed ({exc.status}): {exc.text[:200]}")
