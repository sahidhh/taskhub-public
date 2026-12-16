"""runner transcripts and step timing are archived before the run HOME cleanup."""
import io
import json
import os
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import sandbox as sandbox_mod  # noqa: E402
import stepmode  # noqa: E402
from test_stepmode import Env, FakeSandbox  # noqa: E402


def _tar(members):
    """members: [(name, bytes | None, type)]; type is tarfile.REGTYPE / SYMTYPE / DIRTYPE."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data, kind in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind == tarfile.SYMTYPE:
                info.linkname = "/etc/passwd"
            if data is not None:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.addfile(info)
    return buf.getvalue()


def _tar_home(home):
    """What TRANSCRIPT_TAR_SCRIPT gives on the box: every regular *.jsonl under the run HOME, relative names."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for root, _dirs, files in os.walk(home):
            for f in files:
                if f.endswith(".jsonl"):
                    full = os.path.join(root, f)
                    tar.add(full, arcname="./" + os.path.relpath(full, home).replace(os.sep, "/"))
    return buf.getvalue()


def test_extract_keeps_only_regular_jsonl_inside_dest(tmp_path):
    data = _tar([
        ("./agy/.gemini/antigravity-cli/brain/u1/.system_generated/logs/transcript.jsonl", b'{"a":1}\n', tarfile.REGTYPE),
        ("./runner-b/.claude/projects/-clone/s1.jsonl", b'{"usage":{}}\n', tarfile.REGTYPE),
        ("./agy/.gemini/antigravity-cli/antigravity-oauth-token", b"tok", tarfile.REGTYPE),
        ("../evil.jsonl", b"x", tarfile.REGTYPE),
        ("/abs.jsonl", b"x", tarfile.REGTYPE),
        ("./link.jsonl", None, tarfile.SYMTYPE),
        ("./dir.jsonl", None, tarfile.DIRTYPE),
    ])
    dest = tmp_path / "out"
    assert stepmode.extract_transcripts(data, str(dest)) == 2
    got = sorted(os.path.relpath(os.path.join(r, f), dest).replace(os.sep, "/")
                 for r, _d, fs in os.walk(dest) for f in fs)
    assert got == ["agy/.gemini/antigravity-cli/brain/u1/.system_generated/logs/transcript.jsonl",
                   "runner-b/.claude/projects/-clone/s1.jsonl"]
    assert not (tmp_path / "evil.jsonl").exists()
    if os.name == "posix":
        assert (dest / "runner-b/.claude/projects/-clone/s1.jsonl").stat().st_mode & 0o777 == 0o600


def test_collect_transcripts_reads_the_home_as_taskrun(tmp_path):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=b"TAR", stderr=b"")

    sb = sandbox_mod.Sandbox(home_root=str(tmp_path / "homes"), run=run, chown=lambda *a: None)
    assert sb.collect_transcripts("01RUN") == b"TAR"
    assert calls[0][:5] == ["sudo", "-n", "-u", "taskrun", "--"]
    assert calls[0][5:8] == ["sh", "-c", sandbox_mod.TRANSCRIPT_TAR_SCRIPT]
    assert calls[0][-1] == os.path.join(str(tmp_path / "homes"), "01RUN")


def test_collect_transcripts_is_empty_on_failure(tmp_path):
    fail = sandbox_mod.Sandbox(home_root=str(tmp_path), chown=lambda *a: None,
                               run=lambda argv, **kw: subprocess.CompletedProcess(argv, 2, stdout=b"x", stderr=b""))
    assert fail.collect_transcripts("01RUN") == b""
    none = sandbox_mod.Sandbox(home_root=str(tmp_path), chown=lambda *a: None, run=lambda argv, **kw: None)
    assert none.collect_transcripts("01RUN") == b""


class TranscriptSandbox(FakeSandbox):
    """The runner writes a session transcript to its HOME; collect tars the HOME like the box script."""

    def start(self, env, clone, cmd, **kw):
        if cmd[0] != "/bin/sh" and env.get("HOME"):
            d = os.path.join(env["HOME"], ".claude", "projects", "-clone")
            os.makedirs(d, exist_ok=True)
            n = len(os.listdir(d)) + 1
            with open(os.path.join(d, f"s{n}.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"step": n, "usage": {"input_tokens": 10}}) + "\n")
        return super().start(env, clone, cmd, **kw)

    def collect_transcripts(self, run_id):
        return _tar_home(self.home_path(run_id))


def test_run_archives_transcripts_and_step_timing_before_cleanup(tmp_path):
    e = Env(tmp_path)
    e.sb = TranscriptSandbox(tmp_path)
    e.handler.sandbox = e.sb
    e.run(e.ctx(["ok one", "ok two"]))
    base = os.path.join(e.log_dir, "01STEP00001", "e1")
    for n in (1, 2):
        path = os.path.join(base, "home", "fake", ".claude", "projects", "-clone", f"s{n}.jsonl")
        assert json.loads(open(path, encoding="utf-8").read())["step"] == n
    steps = [json.loads(x) for x in open(os.path.join(base, "steps.jsonl"), encoding="utf-8")]
    assert [s["n"] for s in steps] == [1, 2]
    assert all(s["exit"] == 0 and not s["timed_out"] and s["runner"] == "fake" for s in steps)
    assert all(s["duration_s"] >= 0 and s["started"].endswith("Z") for s in steps)
    assert not os.path.exists(e.sb.home_path("01STEP00001"))  # cleanup still ran after the archive
    assert os.path.isfile(os.path.join(base, "usage.json"))  # the usage summary sits next to the archive


def test_archive_failure_does_not_stop_cleanup(tmp_path):
    class Broken(FakeSandbox):
        def collect_transcripts(self, run_id):
            raise RuntimeError("boom")

    e = Env(tmp_path)
    e.sb = Broken(tmp_path)
    e.handler.sandbox = e.sb
    e.run(e.ctx(["ok one"]))
    assert e.done == ["01STEP00001"]
    assert not os.path.exists(e.sb.home_path("01STEP00001"))


def test_failed_step_records_its_exit_code(tmp_path):
    e = Env(tmp_path)
    e.run(e.ctx(["fail one"]))
    steps = [json.loads(x) for x in open(os.path.join(e.log_dir, "01STEP00001", "e1", "steps.jsonl"), encoding="utf-8")]
    assert [(s["n"], s["exit"], s["timed_out"]) for s in steps] == [(1, 3, False)]
