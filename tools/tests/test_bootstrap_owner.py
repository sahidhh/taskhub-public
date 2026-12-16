"""Tests for tools/bootstrap_owner.py. wrangler is mocked: no subprocess runs."""
import hashlib
import importlib.util
import io
import json
import re
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "bootstrap_owner.py"
spec = importlib.util.spec_from_file_location("bootstrap_owner", SRC)
bo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bo)


def wrangler_json(n):
    return "some banner\n" + json.dumps([{"results": [{"n": n}], "success": True}])


class FakeRun:
    def __init__(self, owners=0, fail_check=False, fail_insert=False):
        self.calls = []
        self.owners, self.fail_check, self.fail_insert = owners, fail_check, fail_insert

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        sql = cmd[cmd.index("--command") + 1]
        if sql.startswith("SELECT"):
            if self.fail_check:
                return subprocess.CompletedProcess(cmd, 1, "", "boom")
            return subprocess.CompletedProcess(cmd, 0, wrangler_json(self.owners), "")
        if self.fail_insert:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        return subprocess.CompletedProcess(cmd, 0, "[]", "")


def run_main(argv, fake):
    out, err = io.StringIO(), io.StringIO()
    code = bo.main(argv, run=fake, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_refuses_when_an_owner_exists_and_inserts_nothing():
    fake = FakeRun(owners=1)
    code, out, err = run_main(["--env", "dev", "--local"], fake)
    assert code == 1
    assert out == ""
    assert "--force" in err
    assert len(fake.calls) == 1  # only the SELECT
    assert all("INSERT" not in c[0][c[0].index("--command") + 1] for c in fake.calls)


def test_inserts_only_the_hash_and_prints_the_token_once():
    fake = FakeRun(owners=0)
    code, out, _ = run_main(["--env", "dev", "--local"], fake)
    assert code == 0
    lines = [ln for ln in out.splitlines() if ln]
    token = lines[-1]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert out.count(token) == 1
    insert_cmd = fake.calls[1][0]
    sql = insert_cmd[insert_cmd.index("--command") + 1]
    assert hashlib.sha256(token.encode()).hexdigest() in sql
    for cmd, _ in fake.calls:  # the token never reaches wrangler
        assert token not in " ".join(cmd)
    assert "'owner'" in sql


def test_force_adds_an_owner_although_one_exists():
    fake = FakeRun(owners=2)
    code, out, _ = run_main(["--env", "dev", "--local", "--force"], fake)
    assert code == 0 and len(fake.calls) == 2


def test_env_and_where_map_to_wrangler_flags():
    fake = FakeRun()
    run_main(["--env", "production", "--remote"], fake)
    cmd = fake.calls[0][0]
    assert cmd[cmd.index("execute") + 1] == "taskhub"
    assert "--remote" in cmd and "--local" not in cmd
    assert cmd[cmd.index("--env") + 1] == "production"
    fake = FakeRun()
    run_main(["--env", "dev", "--local"], fake)
    cmd = fake.calls[0][0]
    assert cmd[cmd.index("execute") + 1] == "taskhub-dev"
    assert "--env" not in cmd and "--local" in cmd


def test_wrangler_failures_issue_no_token():
    code, out, _ = run_main(["--env", "dev", "--local"], FakeRun(fail_check=True))
    assert code == 2 and out == ""
    code, out, _ = run_main(["--env", "dev", "--local"], FakeRun(fail_insert=True))
    assert code == 2 and out == ""


def test_bad_arguments_exit_nonzero():
    for argv in ([], ["--env", "dev"], ["--env", "dev", "--local", "--remote"], ["--env", "x", "--local"]):
        with pytest.raises(SystemExit) as e:
            bo.main(argv, run=FakeRun())
        assert e.value.code != 0


def test_never_writes_the_token_to_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fake = FakeRun()
    code, out, _ = run_main(["--env", "dev", "--local"], fake)
    token = out.splitlines()[-1]
    assert code == 0
    assert list(tmp_path.iterdir()) == []
    src = SRC.read_text(encoding="utf-8")
    assert not re.search(r"\bopen\(|write_text|write_bytes|\.write\(", src.replace("out.write", ""))
    assert token not in src
