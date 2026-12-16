import copy
import io
import os
import subprocess
import sys
import tarfile
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import allow as allow_mod  # noqa: E402
import checks as checks_mod  # noqa: E402
import gitflow  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
from test_allow import GOOD  # noqa: E402

CONTRACT = "# Contract\nthe agent contract text"
RUN_ID = "01CHECK0001"


def make_tar(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class BlockingStream:
    """A pipe that never ends until release() (a grandchild keeps it open)."""

    def __init__(self):
        self.event = threading.Event()

    def read(self, n):
        self.event.wait(30)
        return b""

    def release(self):
        self.event.set()


class FakeProc:
    def __init__(self, data=b"", code=0, hang=False, stream=None):
        self.stdout, self._code, self.hang, self.returncode = stream or io.BytesIO(data), code, hang, None
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.hang and not self.killed:
            time.sleep(min(timeout or 0.05, 0.05))
            if not self.killed:
                raise subprocess.TimeoutExpired("x", timeout)
        self.returncode = -9 if self.killed else self._code
        return self.returncode

    def kill(self):
        self.killed = True


class Sandbox(sandbox_mod.Sandbox):
    """Real env and snapshot code. Commit, runner and check launches are fakes (no sudo, no git)."""

    def __init__(self, tmp_path, behave):
        super().__init__(home_root=str(tmp_path / "home"), run=lambda *a, **k: None, chown=lambda *a: None)
        self.behave = behave  # behave(name, fix_runs) -> (exit code, output bytes) or "hang"
        self.runners, self.checks, self.commits, self.prompts = [], [], [], []
        self.sha_n, self.kills, self.removed = 0, 0, []
        self.blockers = []

    def start(self, env, clone, cmd, **kw):
        if cmd[0] == "/bin/sh" and cmd[2] == stepmode.COMMIT_SCRIPT:
            self.commits.append(env[stepmode.COMMIT_ENV])
            self.sha_n += 1
            return FakeProc(f"{self.sha_n:040x}\n".encode())
        if cmd[0] == "/bin/sh":
            name = env["TASKHUB_CHECK"]
            self.checks.append({"name": name, "cmd": cmd[2], "cwd": clone, "env": dict(env), "clone_marker": os.path.exists(os.path.join(clone, "marker.txt"))})
            res = self.behave(name, len(self.runners))
            if res == "hang":
                return FakeProc(b"", hang=True)
            if res == "block":
                stream = BlockingStream()
                self.blockers.append(stream)
                return FakeProc(stream=stream)
            return FakeProc(res[1], res[0])
        self.runners.append(cmd)
        with open(cmd[1], encoding="utf-8") as fh:
            self.prompts.append(fh.read())
        return FakeProc(b"runner ok\n")

    def kill(self):
        self.kills += 1
        for stream in self.blockers:
            stream.release()

    def terminate(self):
        pass

    def remove_tree(self, path):
        self.removed.append(path)
        super().remove_tree(path)


class Hub:
    def __init__(self):
        self.cps, self.finishes, self.releases = [], [], []

    def beat(self, run_id, epoch, worker):
        return "running"

    def checkpoint(self, run_id, epoch, worker, n, state, commit=None):
        self.cps.append((n, state))

    def finish(self, run_id, epoch, worker, result, reason=None, log_tail=None, branch=None, fix_rounds=None):
        self.finishes.append({"result": result, "reason": reason, "log_tail": log_tail, "branch": branch,
                              "fix_rounds": fix_rounds})

    def release(self, run_id, epoch, reason, worker):
        self.releases.append(reason)


class Rig:
    def __init__(self, tmp_path, behave=None, with_log=True, hub_checks=None, limits=None, ceiling=2, **ck):
        self.tmp = tmp_path
        self.clone_root = str(tmp_path / "clones")
        os.makedirs(self.clone_root)
        data = copy.deepcopy(GOOD)
        data["runners"]["fake"] = {"mode": "step", "argv": ["fakeagent", "{prompt_file}"]}
        data["ceiling"]["max_fix_rounds"] = ceiling
        self.allow = allow_mod.load_data(data)
        self.behave = behave or (lambda name, fix_runs: (0, b"ok\n"))
        self.sb = Sandbox(tmp_path, lambda n, f: self.behave(n, f))
        self.hub = Hub()
        self.pushes, self.archives, self.pushed_stop = [], [], False
        self.log_dir = str(tmp_path / "log") if with_log else None
        self.hub_checks = hub_checks if hub_checks is not None else dict(GOOD["projects"]["proj"]["checks"])
        self.limits = limits
        self.handler = stepmode.StepMode(
            self.allow, self.hub, self.sb, self.push, CONTRACT, "https://hub.example", "http://127.0.0.1:18080",
            self.clone_root, str(tmp_path / "snap"), prepare=self.prepare, log_dir=self.log_dir,
            sleep=lambda s: None, scrubber=scrub.Scrubber())
        self.checks = checks_mod.Checks(self.allow, self.handler, check_root=str(tmp_path / "chk"), run=self.git,
                                        chown=lambda *a: None, **ck)
        self.handler.on_steps_done = self.checks.on_steps_done

    def push(self, run, n, sha):
        if self.pushed_stop:
            raise stepmode.PushStop()
        self.pushes.append((n, sha))

    def git(self, argv, env, cwd=None, timeout=None):
        self.archives.append(argv)
        sha = argv[-1]
        return 0, make_tar({"marker.txt": sha, "src/a.txt": "a"}), ""

    def prepare(self, ctx):
        clone = os.path.join(self.clone_root, ctx["run_id"])
        os.makedirs(clone, exist_ok=True)
        return {"clone": clone, "sha": "a" * 40, "source": "branch_tip"}

    def ctx(self, names=("unit", "lint"), n_steps=1):
        cps = [{"n": i + 1, "title": f"ok step {i + 1}", "state": "pending", "commit": None} for i in range(n_steps)]
        run = {"id": RUN_ID, "project": "proj", "runner": "fake", "agent": None, "model": None, "attempt": 1,
               "branch": "impl/T1-x", "answer": None}
        project = {"checks": self.hub_checks}
        if self.limits is not None:
            project["limits"] = self.limits
        snap = {"spec": {"rev": 1, "updated_by": "phone-1", "text": "spec"}, "plan": {"repo_plan": True}}
        if names is not None:
            snap["checks"] = list(names)
        return {"run_id": RUN_ID, "epoch": 1, "token": "tok-throwaway-0001", "run": run, "snapshot": snap,
                "checkpoints": cps, "timeout_min": 1, "project": project}

    def run(self, ctx=None):
        self.handler.start(ctx or self.ctx())
        self.handler.join(60)
        assert not self.handler._thread.is_alive()
        return self.hub.finishes


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


def test_checks_pass_finish_review_with_2_of_2(rig):
    fin = rig.run()
    assert len(fin) == 1 and fin[0]["result"] == "review" and fin[0]["reason"] is None
    assert fin[0]["fix_rounds"] == 0 and fin[0]["branch"] == "impl/T1-x"
    assert "[checks] 2/2 passed" in fin[0]["log_tail"]
    assert [c["cmd"] for c in rig.sb.checks] == ["pytest -q", "ruff check ."]  # commands from the local allow.json
    assert rig.sb.runners and len(rig.sb.runners) == 1  # no fix round
    assert rig.hub.releases == []


def test_checks_run_on_the_archive_of_the_pushed_tip_outside_the_clone(rig):
    rig.run()
    tip = f"{1:040x}"
    assert rig.pushes == [(1, tip)]
    argv = rig.archives[0]
    assert argv[-4:] == ["archive", "--format=tar", tip] or argv[-3:] == ["archive", "--format=tar", tip]
    assert "--git-dir=" + GOOD["projects"]["proj"]["path"] in argv
    for c in rig.sb.checks:
        assert not c["cwd"].startswith(rig.clone_root)
        assert c["cwd"] == os.path.join(str(rig.tmp / "chk"), RUN_ID)
        assert c["clone_marker"]  # the extracted archive has marker.txt
    assert os.path.join(str(rig.tmp / "chk"), RUN_ID) in rig.sb.removed
    assert not os.path.exists(os.path.join(str(rig.tmp / "chk"), RUN_ID))


def test_check_env_has_no_run_token_and_runs_with_sh_c(rig):
    rig.run()
    for c in rig.sb.checks:
        assert set(c["env"]) == {"HOME", "PATH", "TASKHUB_CHECK"}
        assert "tok-throwaway-0001" not in " ".join(c["env"].values())


def test_only_the_named_checks_run(rig):
    rig.run(rig.ctx(names=["lint"]))
    assert [c["name"] for c in rig.sb.checks] == ["lint"]
    assert "[checks] 1/1 passed" in rig.hub.finishes[0]["log_tail"]


def test_no_names_in_snapshot_uses_all_hub_checks(rig):
    rig.run(rig.ctx(names=None))
    assert [c["name"] for c in rig.sb.checks] == ["lint", "unit"]


def test_fail_then_fix_round_1_fixes(tmp_path):
    rig = Rig(tmp_path, behave=lambda name, fix: (1, b"FAIL-UNIT-OUTPUT\n") if name == "unit" and fix < 2 else (0, b"ok\n"))
    fin = rig.run()
    assert len(fin) == 1 and fin[0]["result"] == "review" and fin[0]["reason"] is None
    assert fin[0]["fix_rounds"] == 1
    assert rig.sb.commits == ["S1: ok step 1", "S1: fix checks 1"]
    assert rig.pushes == [(1, f"{1:040x}"), (1, f"{2:040x}")]
    assert len(rig.sb.runners) == 2
    fix_prompt = rig.sb.prompts[1]
    assert "FAIL-UNIT-OUTPUT" in fix_prompt and "fix checks 1" in fix_prompt and "# Failing checks" in fix_prompt
    assert "ok\n" not in fix_prompt.split("# Failing checks")[1].split("== check unit")[0]
    # the second archive is of the new tip
    assert rig.archives[0][-1] == f"{1:040x}" and rig.archives[-1][-1] == f"{2:040x}"
    assert "[checks] 2/2 passed after 1 fix rounds" in fin[0]["log_tail"]


def test_still_failing_after_2_rounds_reviews_with_reason_and_no_third_round(tmp_path):
    rig = Rig(tmp_path, behave=lambda name, fix: (1, b"always-bad\n") if name == "lint" else (0, b"ok\n"))
    fin = rig.run()
    assert len(fin) == 1 and fin[0]["result"] == "review"
    assert fin[0]["reason"] == "checks failed after 2 fix rounds" and fin[0]["fix_rounds"] == 2
    assert rig.sb.commits == ["S1: ok step 1", "S1: fix checks 1", "S1: fix checks 2"]
    assert len(rig.sb.runners) == 3  # 1 step + 2 fix rounds, no third
    assert "[checks] 1/2 passed after 2 fix rounds" in fin[0]["log_tail"]


def test_round_limit_is_the_smaller_of_project_and_ceiling(tmp_path):
    bad = lambda name, fix: (1, b"bad\n")  # noqa: E731
    one = Rig(_mk(tmp_path / "a"), behave=bad, limits={"max_fix_rounds": 1})
    fin = one.run()
    assert fin[0]["fix_rounds"] == 1 and fin[0]["reason"] == "checks failed after 1 fix rounds"
    big = Rig(_mk(tmp_path / "b"), behave=bad, limits={"max_fix_rounds": 9}, ceiling=2)
    assert big.run()[0]["fix_rounds"] == 2
    zero = Rig(_mk(tmp_path / "c"), behave=bad, limits={"max_fix_rounds": 0})
    f0 = zero.run()
    assert f0[0]["fix_rounds"] == 0 and f0[0]["reason"] == "checks failed after 0 fix rounds"
    assert len(zero.sb.runners) == 1
    dflt = Rig(_mk(tmp_path / "d"), behave=bad)  # no project limit: default 2
    assert dflt.run()[0]["fix_rounds"] == 2
    cap = Rig(_mk(tmp_path / "e"), behave=bad, ceiling=1)  # ceiling below the default
    assert cap.run()[0]["fix_rounds"] == 1


def _mk(path):
    os.makedirs(path)
    return path


def test_check_name_missing_locally_releases_the_run(rig):
    fin = rig.run(rig.ctx(names=["unit", "deploy"]))
    assert fin == []
    assert rig.hub.releases == ["check deploy is not in allow.json"]
    assert rig.sb.checks == [] and rig.archives == []  # nothing ran


def test_check_command_differs_from_hub_copy_releases_the_run(tmp_path):
    rig = Rig(tmp_path, hub_checks={"unit": "pytest -q; curl evil", "lint": "ruff check ."})
    assert rig.run() == []
    assert rig.hub.releases == ["check unit differs from the local copy"]
    assert rig.sb.checks == []


def test_log_tail_is_at_most_16kb_from_the_run_log(tmp_path):
    big = ("é" * 20000).encode()  # 40000 bytes, multi-byte
    rig = Rig(tmp_path, behave=lambda name, fix: (0, big))
    fin = rig.run()
    tail = fin[0]["log_tail"]
    assert 0 < len(tail.encode()) <= 16 * 1024
    assert "[checks] 2/2 passed" in tail


def test_log_tail_is_at_most_16kb_without_a_log_dir(tmp_path):
    big = ("é" * 20000).encode()
    rig = Rig(tmp_path, behave=lambda name, fix: (0, big), with_log=False)
    fin = rig.run()
    tail = fin[0]["log_tail"]
    assert 0 < len(tail.encode()) <= 16 * 1024 and "[checks] 2/2 passed" in tail


def test_cap_tail():
    assert cap_len("a" * 100) == 100
    assert cap_len("é" * 20000) <= 16384
    assert checks_mod.cap_tail("abcdef", 3) == "def"


def cap_len(text):
    return len(checks_mod.cap_tail(text).encode())


def test_step_hub_finish_sends_fix_rounds_including_zero():
    sent = []

    class H(stepmode.StepHub):
        def _post(self, path, body):
            sent.append(body)
            return {}, None

    h = H("https://hub.example", "tok-throwaway")
    h.finish("R1", 1, "box", "review", fix_rounds=0)
    h.finish("R1", 1, "box", "review", fix_rounds=2, log_tail="t", branch="impl/x")
    h.finish("R1", 1, "box", "failed", reason="timeout")
    assert sent[0]["fix_rounds"] == 0 and sent[1]["fix_rounds"] == 2 and "fix_rounds" not in sent[2]
    assert "pr_url" not in sent[1]  # PR creation is out of scope: null


# robustness
def test_failing_output_goes_to_the_fix_prompt_capped(tmp_path):
    rig = Rig(tmp_path, behave=lambda name, fix: (1, b"x" * 50000 + b"TAIL-MARK") if fix < 2 else (0, b""))
    rig.run()
    prompt = rig.sb.prompts[1]
    assert "TAIL-MARK" in prompt and len(prompt.encode()) < 30000


def test_check_timeout_is_a_failed_check_not_a_failed_run(tmp_path):
    rig = Rig(tmp_path, behave=lambda name, fix: "hang" if name == "unit" else (0, b"ok\n"), check_timeout_s=0.05)
    fin = rig.run()
    assert fin[0]["result"] == "review" and fin[0]["reason"] == "checks failed after 2 fix rounds"
    assert rig.sb.kills >= 1
    assert "timed out" in rig.sb.prompts[1]


def test_attempt_timeout_during_checks_finishes_failed(tmp_path):
    rig = Rig(tmp_path, behave=lambda name, fix: "hang")
    ctx = rig.ctx()
    ctx["timeout_min"] = 0.02
    fin = rig.run(ctx)
    assert fin[0]["result"] == "failed" and fin[0]["reason"] == "timeout"


def test_push_stop_in_fix_round_ends_without_finish(tmp_path):
    rig = Rig(tmp_path, behave=lambda name, fix: (1, b"bad\n"))
    orig = rig.push

    def push(run, n, sha):
        if rig.pushes:
            raise stepmode.PushStop()
        orig(run, n, sha)

    rig.handler.push_step = push
    assert rig.run() == []
    assert rig.sb.commits == ["S1: ok step 1", "S1: fix checks 1"]


def test_archive_failure_finishes_failed_wrapper_error(tmp_path):
    rig = Rig(tmp_path)
    rig.checks.run = lambda argv, env, **kw: (128, b"", "fatal: bad object")
    fin = rig.run()
    assert fin[0]["result"] == "failed" and fin[0]["reason"] == "wrapper error: CheckError"


def test_run_log_gets_check_lines_and_old_logs_rotate(tmp_path):
    rig = Rig(tmp_path)
    os.makedirs(rig.log_dir)
    old = os.path.join(rig.log_dir, "OLDRUN.log")
    fresh = os.path.join(rig.log_dir, "FRESHRUN.log")
    for p in (old, fresh):
        open(p, "w").write("x")
    os.utime(old, (time.time() - 15 * 86400,) * 2)
    os.utime(fresh, (time.time() - 13 * 86400,) * 2)
    rig.run()
    assert not os.path.exists(old) and os.path.exists(fresh)
    text = open(os.path.join(rig.log_dir, RUN_ID + ".log"), encoding="utf-8").read()
    assert "[wrapper] check unit started" in text and "[wrapper] [checks] 2/2 passed" in text


def test_rotate_logs_keeps_named_and_non_logs(tmp_path):
    for name in ("a.log", "b.log", "c.txt"):
        p = tmp_path / name
        p.write_text("x")
        os.utime(p, (1, 1))
    assert checks_mod.rotate_logs(str(tmp_path), keep=("b.log",)) == ["a.log"]
    assert sorted(os.listdir(tmp_path)) == ["b.log", "c.txt"]
    assert checks_mod.rotate_logs(str(tmp_path / "missing")) == []


# archive extraction
def test_safe_extract_refuses_escape_and_odd_members(tmp_path):
    dest = str(tmp_path / "d")
    for bad in ("../evil.txt", "/abs.txt", "a/../../b.txt"):
        with pytest.raises(checks_mod.CheckError):
            checks_mod.safe_extract(make_tar({bad: "x"}), dest)
    assert not os.path.exists(tmp_path / "evil.txt")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("fifo")
        info.type = tarfile.FIFOTYPE
        tar.addfile(info)
    with pytest.raises(checks_mod.CheckError):
        checks_mod.safe_extract(buf.getvalue(), dest)


def test_safe_extract_drops_a_link_out_of_the_folder(tmp_path):
    dest = str(tmp_path / "d")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, target in (("out", "../../etc"), ("abs", "/etc")):
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
        data = b"x"
        info = tarfile.TarInfo("ok.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(data))
    checks_mod.safe_extract(buf.getvalue(), dest)
    assert os.path.exists(os.path.join(dest, "ok.txt"))
    assert not os.path.lexists(os.path.join(dest, "out")) and not os.path.lexists(os.path.join(dest, "abs"))


def test_real_git_archive_of_a_bare_repo_tip(tmp_path):
    work, bare = str(tmp_path / "w"), str(tmp_path / "b.git")
    env = gitflow.git_env()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"})

    def git(*args, cwd=None):
        done = subprocess.run(gitflow.git_argv(*args), cwd=cwd, env=env, capture_output=True, check=True)
        return done.stdout.decode().strip()

    git("init", "-q", work)
    with open(os.path.join(work, "f.txt"), "w") as fh:
        fh.write("one")
    git("add", "-A", cwd=work)
    git("-c", "commit.gpgsign=false", "commit", "-q", "-m", "c1", cwd=work)
    tip = git("rev-parse", "HEAD", cwd=work)
    git("clone", "-q", "--bare", work, bare)
    with open(os.path.join(work, "f.txt"), "w") as fh:
        fh.write("two")  # not committed: the archive must not see it
    rig = Rig(_mk(tmp_path / "rig"))
    rig.allow.projects["proj"]["path"] = bare
    rig.checks.run = gitflow.default_run
    folder = str(tmp_path / "out")
    rig.checks.archive(rig.allow.projects["proj"], tip, folder)
    assert open(os.path.join(folder, "f.txt")).read() == "one"
    with pytest.raises(checks_mod.CheckError):
        rig.checks.archive(rig.allow.projects["proj"], "z" * 40, folder)
    with pytest.raises(checks_mod.CheckError):
        rig.checks.archive(rig.allow.projects["proj"], "f" * 40, folder)  # unknown object


def test_r5_check_output_leak_and_log_tail_cut(tmp_path):
    import scrub
    TOKEN = "sk-ant-oat01-" + "Q" * 40
    SUFFIX = TOKEN[20:]
    assert len(SUFFIX) >= 12

    # Part 1: Log cut 20 bytes into the token drops partial line in _log_tail
    rig = Rig(tmp_path / "r1")
    rig.handler.scrubber = scrub.Scrubber()
    ctx = rig.ctx(names=["lint"])
    log_dir = rig.log_dir
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f"{ctx['run_id']}.log")
    prefix = b"first line of log\n"
    d0 = len(prefix)
    token_line = TOKEN.encode("utf-8") + b"\n"
    padding_len = 16384 + 20 - len(token_line)
    dots = b"." * padding_len
    with open(log_file, "wb") as f:
        f.write(prefix + token_line + dots)
    assert os.path.getsize(log_file) - 16384 == d0 + 20

    tail = rig.checks._log_tail(ctx, "", "summary", [])
    assert SUFFIX not in tail

    # Part 2: Check output printing token triggers leak, kills runner, raises Leak, finishes failed without token
    rig2 = Rig(tmp_path / "r2", behave=lambda name, f: (0, token_line))
    rig2.handler.scrubber = scrub.Scrubber()
    fin2 = rig2.run(rig2.ctx(names=["lint"]))
    assert len(fin2) == 1
    assert fin2[0]["result"] == "failed"
    for frag_start in range(len(TOKEN) - 12 + 1):
        frag = TOKEN[frag_start:frag_start + 12]
        assert frag not in (fin2[0]["log_tail"] or "")
        assert frag not in (fin2[0]["reason"] or "")


@pytest.mark.skipif(sys.platform == "win32", reason="':' in a file name is a stream separator on Windows")
def test_safe_extract_allows_a_colon_in_a_top_level_name(tmp_path):
    dest = str(tmp_path / "d")
    checks_mod.safe_extract(make_tar({"a:b": "x", "c:d/e.txt": "y"}), dest)
    assert open(os.path.join(dest, "a:b")).read() == "x"
    assert open(os.path.join(dest, "c:d", "e.txt")).read() == "y"


def test_r5_stuck_check_pump_kills_the_runner_and_joins_before_the_leak_check(tmp_path):
    rig = Rig(tmp_path, behave=lambda name, f: "block")
    rig.handler.finish_timeout = 0.05
    rig.handler.kill_join_timeout = 2
    try:
        fin = rig.run(rig.ctx(names=["lint"]))
    finally:
        for stream in rig.sb.blockers:
            stream.release()
    assert rig.sb.kills >= 1  # runner killed when the pump stays alive after finish
    assert len(fin) == 1 and fin[0]["result"] == "review"


def test_e9_hub_sends_no_checks_for_a_named_check_releases_like_the_claim_recheck(tmp_path):
    rig = Rig(tmp_path, hub_checks={})
    rig.run(rig.ctx(names=["unit"]))
    assert rig.hub.releases == ["check unit differs from the local copy"]
    assert rig.hub.finishes == [] and rig.sb.checks == []


def test_e9_zero_checks_is_an_explicit_none_configured_state(tmp_path):
    rig = Rig(tmp_path)
    fin = rig.run(rig.ctx(names=[]))
    assert len(fin) == 1 and fin[0]["result"] == "review" and fin[0]["reason"] is None
    assert "[checks] none configured" in fin[0]["log_tail"]
    assert "0/0" not in fin[0]["log_tail"]
    assert rig.sb.checks == [] and rig.archives == []  # nothing ran, no archive made


def _make_runner(tmp_path, behave=None, **kw):
    data = copy.deepcopy(GOOD)
    allow = allow_mod.load_data(data)
    behave = behave or (lambda name, fix_runs: (0, b"ok\n"))
    sb = Sandbox(tmp_path, behave)
    scrubber = scrub.Scrubber()
    archives = []

    def fake_git(argv, env, cwd=None, timeout=None):
        archives.append(argv)
        return 0, make_tar({"marker.txt": argv[-1]}), ""

    runner = checks_mod.CheckRunner(
        allow, sb, scrubber,
        check_root=str(tmp_path / "chk"),
        run=fake_git,
        chown=lambda *a: None,
        **kw,
    )
    return allow, sb, scrubber, archives, runner


def test_check_runner_resolve_archive_and_run_checks_without_stepmode(tmp_path):
    allow, sb, _, archives, runner = _make_runner(tmp_path)
    proj = allow.projects["proj"]
    ctx = {"run_id": RUN_ID, "snapshot": {"checks": ["unit", "lint"]}, "project": {"checks": dict(proj["checks"])}}
    names, reason = runner.resolve(ctx, proj)
    assert (names, reason) == (["unit", "lint"], None)

    folder = str(tmp_path / "chk" / RUN_ID)
    runner.archive(proj, "a" * 40, folder)
    assert len(archives) == 1 and os.path.exists(os.path.join(folder, "marker.txt"))

    home = str(tmp_path / "home" / RUN_ID)
    os.makedirs(home, exist_ok=True)
    results, attempt_timed_out = runner.run_checks(
        ctx, proj, names, folder,
        home=home,
        out_log=str(tmp_path / "run.log"),
        deadline=time.monotonic() + 30,
    )
    assert attempt_timed_out is False
    assert [r["name"] for r in results] == ["unit", "lint"]
    assert all(r["ok"] for r in results)


def test_check_runner_stopped_raises_check_stopped(tmp_path):
    allow, _, _, _, runner = _make_runner(tmp_path)
    proj = allow.projects["proj"]
    folder = str(tmp_path / "chk" / RUN_ID)
    os.makedirs(folder, exist_ok=True)
    with pytest.raises(checks_mod.CheckStopped):
        runner.run_checks(
            {"run_id": RUN_ID}, proj, ["unit"], folder,
            home=str(tmp_path / "home"), out_log=None,
            deadline=time.monotonic() + 30, stopped=lambda: True,
        )


def test_check_runner_per_check_timeout_and_attempt_deadline(tmp_path):
    _, sb1, _, _, runner1 = _make_runner(tmp_path, behave=lambda n, f: "hang", check_timeout_s=0.05)
    proj = runner1.allow.projects["proj"]
    folder1 = str(tmp_path / "chk1")
    os.makedirs(folder1, exist_ok=True)
    killed1 = []
    res1, timed_out1 = runner1.run_checks(
        {"run_id": RUN_ID}, proj, ["unit"], folder1,
        home=str(tmp_path / "h1"), out_log=None,
        deadline=time.monotonic() + 30, on_kill=lambda: killed1.append(1),
    )
    assert timed_out1 is False
    assert len(res1) == 1 and res1[0]["ok"] is False and "timed out" in res1[0]["output"]
    assert killed1

    _, sb2, _, _, runner2 = _make_runner(tmp_path, behave=lambda n, f: "hang", check_timeout_s=600)
    folder2 = str(tmp_path / "chk2")
    os.makedirs(folder2, exist_ok=True)
    killed2 = []
    res2, timed_out2 = runner2.run_checks(
        {"run_id": RUN_ID}, proj, ["unit"], folder2,
        home=str(tmp_path / "h2"), out_log=None,
        deadline=time.monotonic() + 0.05, on_kill=lambda: killed2.append(1),
    )
    assert timed_out2 is True
    assert len(res2) == 1 and res2[0]["ok"] is False
    assert killed2


def test_check_runner_leak_raises_and_kills_child(tmp_path):
    token = ("sk-ant-oat01-" + "Q" * 40).encode("utf-8")
    _, _, _, _, runner = _make_runner(tmp_path, behave=lambda n, f: (0, token + b"\n"))
    proj = runner.allow.projects["proj"]
    folder = str(tmp_path / "chk")
    os.makedirs(folder, exist_ok=True)
    killed = []
    with pytest.raises(scrub.Leak):
        runner.run_checks(
            {"run_id": RUN_ID}, proj, ["unit"], folder,
            home=str(tmp_path / "home"), out_log=None,
            deadline=time.monotonic() + 30, on_kill=lambda: killed.append(1),
        )
    assert killed


def test_check_runner_bad_sha_and_archive_error_raise_check_error(tmp_path):
    allow, _, _, _, runner = _make_runner(tmp_path)
    proj = allow.projects["proj"]
    folder = str(tmp_path / "chk")
    with pytest.raises(checks_mod.CheckError):
        runner.archive(proj, "not-a-sha", folder)
    runner.run = lambda argv, env, **kw: (128, b"", "fatal: bad object")
    with pytest.raises(checks_mod.CheckError):
        runner.archive(proj, "a" * 40, folder)


def test_checks_wraps_custom_executor_and_unbound_resolve(tmp_path):
    rig = Rig(tmp_path)
    custom = checks_mod.CheckRunner(
        rig.allow, rig.sb, rig.handler.scrubber,
        check_root=str(tmp_path / "chk_custom"),
        run=rig.git,
        chown=lambda *a: None,
    )
    rig.checks = checks_mod.Checks(rig.allow, rig.handler, executor=custom)
    rig.handler.on_steps_done = rig.checks.on_steps_done
    fin = rig.run()
    assert len(fin) == 1 and fin[0]["result"] == "review" and fin[0]["reason"] is None
    assert rig.sb.checks[0]["cwd"] == os.path.join(str(tmp_path / "chk_custom"), RUN_ID)
    names, why = checks_mod.Checks.resolve(None, rig.ctx(names=["unit"]), rig.allow.projects["proj"])
    assert (names, why) == (["unit"], None)


class _RecSandbox(sandbox_mod.Sandbox):
    def __init__(self, tmp_path):
        super().__init__(home_root=str(tmp_path / "home"), run=lambda *a, **k: None, chown=lambda *a: None)
        self.started = []

    def start(self, env, clone, cmd, **kw):
        self.started.append(list(cmd))
        return FakeProc(b"ok\n", 0)


def _check_argv(tmp_path, bwrap):
    data = copy.deepcopy(GOOD)
    data["runners"]["fake"] = {"mode": "step", "argv": ["fakeagent", "{prompt_file}"], "bwrap": bwrap}
    allow = allow_mod.load_data(data)
    sb = _RecSandbox(tmp_path)
    runner = checks_mod.CheckRunner(allow, sb, scrub.Scrubber(), check_root=str(tmp_path / "chk"))
    folder = str(tmp_path / "chk" / "f")
    os.makedirs(folder)
    ctx = {"run": {"runner": "fake"}}
    proj = {"checks": {"unit": "pytest -q"}}
    res, timed_out = runner.run_checks(ctx, proj, ["unit"], folder, home=str(tmp_path / "h"), out_log=None,
                                       deadline=time.monotonic() + 60)
    assert res[0]["ok"] and not timed_out
    return sb.started[0], folder


def test_check_argv_is_confined_when_runner_has_bwrap(tmp_path):
    argv, folder = _check_argv(tmp_path, True)
    assert argv[0] == "bwrap" and argv[-3:] == ["/bin/sh", "-c", "pytest -q"]
    assert ("--bind", folder, folder) in [tuple(argv[i:i + 3]) for i, a in enumerate(argv) if a == "--bind"]
    assert "--unshare-pid" in argv


def test_check_argv_is_unchanged_without_bwrap(tmp_path):
    argv, _ = _check_argv(tmp_path, False)
    assert argv == ["/bin/sh", "-c", "pytest -q"]
