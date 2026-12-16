"""MergeHandler for deterministic merge_close and merge_continue runs. Stdlib only."""
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import checks as checks_mod  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import push as push_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
import taskworker  # noqa: E402

log = logging.getLogger("taskworker.merge")
TRANSIENT_HTTP = (0, 500, 502, 503, 504)


def _is_non_ff_rejection(err):
    low = (err or "").lower()
    return any(tok in low for tok in ("non-fast-forward", "fetch first", "stale info"))


def _try_branch_tip(bare, branch, run=gitflow.default_run):
    if not gitflow.BRANCH_RE.match(str(branch)):
        return None
    code, out, _ = run(gitflow.git_argv("--git-dir=" + bare, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}"), gitflow.git_env())
    if code != 0:
        return None
    sha = out.decode("ascii", "replace").strip()
    return sha if gitflow.SHA_RE.match(sha) else None


class MergeHandler(taskworker.RunHandler):
    """RunHandler for `merge_close` and `merge_continue` phases."""

    def __init__(self, allow, hub, check_runner, sandbox, *, clone_root="/var/lib/taskhub/clones",
                 log_dir=None, on_done=None, push_allowed=None, scrubber=None, ntfy=None,
                 clock=time.monotonic, sleep=time.sleep, run=gitflow.default_run):
        self.allow, self.hub, self.check_runner, self.sandbox = allow, hub, check_runner, sandbox
        self.clone_root, self.log_dir, self.on_done = clone_root, log_dir, on_done
        self.push_allowed, self.scrubber, self.ntfy = push_allowed, scrubber, ntfy
        self.clock, self.sleep, self.run = clock, sleep, run
        self._stop, self._thread, self._lock = threading.Event(), None, threading.Lock()

    def start(self, ctx):
        self._stop.clear()
        t = threading.Thread(target=self._main, args=(ctx,), name=f"merge-{ctx['run_id']}", daemon=True)
        with self._lock:
            self._thread = t
        t.start()

    def stop(self):
        self._stop.set(); self.sandbox.terminate()

    def kill(self):
        self._stop.set(); self.sandbox.kill()

    def join(self, timeout=None):
        with self._lock: t = self._thread
        if t: t.join(timeout)

    def is_alive(self):
        with self._lock: t = self._thread
        return bool(t is not None and t.is_alive())

    def _safe(self, text, limit=2000):
        return stepmode.LEAK_REASON if (self.scrubber and self.scrubber.hit(text)) else text[:limit]

    def _finish_review(self, ctx, reason, log_tail=None):
        if self.scrubber and log_tail and self.scrubber.hit(log_tail):
            log_tail = None
        try:
            self.hub.finish(ctx["run_id"], ctx["epoch"], self.allow.worker, "review",
                            reason=self._safe(reason), log_tail=log_tail, branch=(ctx.get("run") or {}).get("branch"))
        except hubapi.HubError as exc:
            log.error("merge finish review failed: %s", exc)

    def _beat_running(self, ctx):
        try:
            return self.hub.beat(ctx["run_id"], ctx["epoch"], self.allow.worker) == "running"
        except hubapi.HubError as exc:
            log.warning("merge beat failed: %s", exc)
            return False

    def _results_tail(self, results):
        parts = [f"[{r['name']}]\n{r.get('output', '')}" for r in results if not r.get("ok") or r.get("output")]
        text = checks_mod.cap_tail("\n".join(parts))
        return None if (not text or (self.scrubber and self.scrubber.hit(text))) else text

    def _non_ff_merge(self, bare, base_tip, base_branch, target_sha, tmp_clone, run_id, epoch):
        gitflow.rmtree(tmp_clone)
        os.makedirs(os.path.dirname(tmp_clone), exist_ok=True)
        env = gitflow.git_env()
        try:
            for args in (("clone", "--no-hardlinks", "--no-tags", bare, tmp_clone),
                         ("-C", tmp_clone, "checkout", "-q", "-b", "merge-tmp", base_tip)):
                code, _, err = self.run(gitflow.git_argv(*args), env)
                if code != 0:
                    return None, f"merge setup failed: {err.strip()}"
            code, _, err = self.run(gitflow.git_argv(
                "-C", tmp_clone, "-c", "user.name=taskworker", "-c", "user.email=taskworker@localhost",
                "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-edit", target_sha), env)
            if code != 0:
                _, u_out, _ = self.run(gitflow.git_argv("-C", tmp_clone, "diff", "--name-only", "--diff-filter=U"), env)
                files = ", ".join(u_out.decode("utf-8", "replace").split())
                detail = f": {files}" if files else (f": {err.strip()}" if err.strip() else "")
                return None, f"merge conflict with {base_branch}{detail}"
            code, out, err = self.run(gitflow.git_argv("-C", tmp_clone, "rev-parse", "HEAD"), env)
            merge_sha = out.decode("ascii", "replace").strip()
            if code != 0 or not gitflow.SHA_RE.match(merge_sha):
                return None, f"merge rev-parse failed: {err.strip()}"
            code, _, err = self.run(gitflow.git_argv(
                "--git-dir=" + bare, "fetch", "--no-tags", tmp_clone, f"HEAD:refs/taskhub/{run_id}/merge-{epoch}"), env)
            return (merge_sha, None) if code == 0 else (None, f"merge fetch failed: {err.strip()}")
        finally:
            gitflow.rmtree(tmp_clone)

    def _main(self, ctx):
        run_id, epoch = str(ctx["run_id"]), ctx["epoch"]
        run = ctx.get("run") or {}
        phase, proj_id, branch = run.get("phase", "merge_close"), run.get("project"), run.get("branch")
        proj = self.allow.projects.get(proj_id)
        check_folder = os.path.join(self.check_runner.check_root, run_id)
        tmp_clone = os.path.join(self.clone_root, f"{run_id}-merge")
        out_log = None
        try:
            if not gitflow.RUN_RE.match(run_id) or not proj:
                return self._finish_review(ctx, f"invalid merge project {proj_id}")
            if not push_mod.valid_branch(branch):
                return self._finish_review(ctx, f"invalid run branch {branch!r}")
            try:
                snap = gitflow.snapshot_of(ctx, run)
            except gitflow.GitflowError as exc:
                return self._finish_review(ctx, str(exc))
            spec_branch, spec_path = snap.get("spec_branch"), gitflow.protected_spec_path(ctx, run)
            base_branch = gitflow.base_branch_of(ctx, run, proj)
            if not gitflow.BRANCH_RE.match(str(base_branch)):
                return self._finish_review(ctx, f"invalid base branch {base_branch!r}")
            if spec_branch is not None and (spec_branch != base_branch
                                or not gitflow.is_valid_spec_branch(spec_branch, proj.get("base_branch", "main"))):
                return self._finish_review(ctx, f"invalid spec branch {spec_branch!r}")
            target_sha = gitflow.last_checkpoint_commit(ctx.get("checkpoints"))
            if not target_sha:
                return self._finish_review(ctx, "no completed checkpoint commit to merge")
            names, rel_reason = self.check_runner.resolve(ctx, proj)
            if rel_reason:
                try:
                    self.hub.release(run_id, epoch, rel_reason, self.allow.worker)
                except hubapi.HubError as exc:
                    log.error("merge release failed: %s", exc)
                return
            t_min = ((ctx.get("project") or {}).get("limits") or {}).get("timeout_min")
            t_min = t_min if isinstance(t_min, int) and not isinstance(t_min, bool) and t_min > 0 else stepmode.DEFAULT_TIMEOUT_MIN
            deadline = self.clock() + t_min * 60
            if self.log_dir:
                os.makedirs(self.log_dir, exist_ok=True)
                out_log = os.path.join(self.log_dir, f"{run_id}.log")
            bare, url = proj["path"], proj["repo"]
            key = gitflow.deploy_key_path(proj, proj_id)
            key_file = key if os.path.exists(key) else None
            already_merged, merge_sha = False, None

            for attempt in range(2):
                with push_mod.bare_lock(bare, clock=self.clock, sleep=self.sleep):
                    if self._stop.is_set():
                        return
                    try:
                        gitflow.refresh(self.allow, proj_id, run=self.run, key_file=key_file)
                    except gitflow.GitflowError as exc:
                        return self._finish_review(ctx, str(exc))
                    base_tip = _try_branch_tip(bare, base_branch, run=self.run)
                    if spec_branch is not None and base_tip is None:
                        return self._finish_review(ctx, f"spec branch {base_branch} not found")
                    if self.run(gitflow.git_argv("--git-dir=" + bare, "cat-file", "-e", f"{target_sha}^{{commit}}"), gitflow.git_env())[0] != 0:
                        return self._finish_review(ctx, f"target commit {target_sha[:12]} not found in repository")
                    if base_tip is not None and self.run(gitflow.git_argv("--git-dir=" + bare, "merge-base", "--is-ancestor", target_sha, f"refs/heads/{base_branch}"), gitflow.git_env())[0] == 0:
                        already_merged, merge_sha = True, base_tip
                    if not already_merged:
                        if _try_branch_tip(bare, branch, run=self.run) != target_sha:
                            return self._finish_review(ctx, f"merge aborted: branch {branch} differs from last completed checkpoint (unreviewed commits)")
                        ff = base_tip is None or self.run(gitflow.git_argv("--git-dir=" + bare, "merge-base", "--is-ancestor", base_tip, target_sha), gitflow.git_env())[0] == 0
                        if ff:
                            merge_sha = target_sha
                        else:
                            merge_sha, err_msg = self._non_ff_merge(bare, base_tip, base_branch, target_sha, tmp_clone, run_id, epoch)
                            if err_msg:
                                return self._finish_review(ctx, err_msg)
                        if spec_path and base_tip is not None:
                            code, d_out, d_err = self.run(gitflow.git_argv(
                                "--git-dir=" + bare, "diff", "--name-only", "-z", "--no-renames", f"{base_tip}..{merge_sha}"), gitflow.git_env())
                            if code != 0:
                                return self._finish_review(ctx, f"merge diff failed: {d_err.strip()}")
                            if any(push_mod.path_protected(n, [spec_path]) for n in d_out.decode("utf-8", "replace").split("\0") if n):
                                return self._finish_review(ctx, "protected spec_path modified")
                        if names:
                            try:
                                self.check_runner.archive(proj, merge_sha, check_folder)
                            except checks_mod.CheckError as exc:
                                return self._finish_review(ctx, str(exc))

                if already_merged:
                    break
                if names:
                    home = self.sandbox.prepare_home(run_id, "checks")
                    try:
                        results, timed_out = self.check_runner.run_checks(
                            ctx, proj, names, check_folder, home=home, out_log=out_log, deadline=deadline,
                            stopped=lambda: self._stop.is_set(), on_kill=self.sandbox.kill)
                    except checks_mod.CheckStopped:
                        return
                    except scrub.Leak:
                        if self.ntfy:
                            self.ntfy.send("Credential leak in merge checks", f"run {run_id} ({proj_id}): {stepmode.LEAK_REASON}")
                        return self._finish_review(ctx, stepmode.LEAK_REASON, log_tail=None)
                    except checks_mod.CheckError as exc:
                        return self._finish_review(ctx, str(exc))
                    finally:
                        self.sandbox.remove_tree(check_folder)
                    if timed_out:
                        return self._finish_review(ctx, "merge checks timed out", log_tail=self._results_tail(results))
                    failed = [r["name"] for r in results if not r["ok"]]
                    if failed:
                        return self._finish_review(ctx, f"merge checks failed: {', '.join(failed)}", log_tail=self._results_tail(results))

                if self._stop.is_set() or not self._beat_running(ctx):
                    return
                if self.push_allowed is not None and not self.push_allowed(run_id):
                    return
                code, _, err = self.run(
                    gitflow.git_argv("--git-dir=" + bare, "push", "--quiet", "--", url, f"{merge_sha}:refs/heads/{base_branch}"),
                    gitflow.git_env(key_file), timeout=push_mod.PUSH_TIMEOUT_S)
                if code == 0:
                    break
                if attempt == 0 and _is_non_ff_rejection(err):
                    log.warning("merge push non-ff for %s, retrying once", run_id)
                    continue
                return self._finish_review(ctx, f"merge push rejected: {err.strip()}" if err.strip() else "merge push failed")

            if phase == "merge_close" and _try_branch_tip(bare, branch, run=self.run) is not None:
                code, _, err = self.run(
                    gitflow.git_argv("--git-dir=" + bare, "push", "--quiet",
                                     f"--force-with-lease=refs/heads/{branch}:{target_sha}", "--", url, f":refs/heads/{branch}"),
                    gitflow.git_env(key_file), timeout=push_mod.PUSH_TIMEOUT_S)
                if code != 0:
                    log.warning("merge_close branch delete failed for %s: %s", branch, err.strip())

            for i in range(3):
                try:
                    self.hub.merged(run_id, epoch, self.allow.worker, merge_sha)
                    return
                except hubapi.HubError as exc:
                    if exc.status == 409 and ("stale_epoch" in exc.text or "not_running" in exc.text):
                        return
                    if exc.status in TRANSIENT_HTTP and i < 2:
                        self.sleep(push_mod.BEAT_RETRY_S)
                        continue
                    return self._finish_review(ctx, f"hub.merged failed ({exc.status}): {exc.text}")
        except Exception as exc:
            log.error("merge failed for %s: %s", run_id, type(exc).__name__)
            self._finish_review(ctx, f"merge error: {type(exc).__name__}")
        finally:
            gitflow.rmtree(tmp_clone); self.sandbox.remove_tree(check_folder); self.sandbox.cleanup(run_id)
            if self.on_done is not None: self.on_done(run_id)
