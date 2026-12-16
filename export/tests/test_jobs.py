"""Tests for export/nightly.py, sqldump.py, restore_drill.py.

No network, no sleeps, fixed times. Git work uses temp repos with a local bare repo as the remote.
The hub, wrangler and ntfy are fakes. Tokens are throwaway values.
"""
import importlib.util
import io
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
TOKEN = "throwaway-test-token-not-real"
NTFY_TOKEN = "throwaway-ntfy-token-not-real"
T0 = datetime(2026, 11, 15, 2, 0, 0, tzinfo=timezone.utc)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nightly = load("t040_nightly", "export/nightly.py")
sqldump = load("t040_sqldump", "export/sqldump.py")
drill = load("t040_drill", "export/restore_drill.py")


def git(cwd, *args):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return p.stdout


def make_remote_and_clone(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True)
    git(seed, "checkout", "-q", "-b", "main")
    (seed / "README.md").write_text("tasks-export\n", encoding="utf-8")
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    git(seed, "push", "-q", "origin", "main")
    return bare


def entry(n, name, private=False, body=""):
    tid = f"01JD7QX3B5M8T0Q7K2M9{n:06d}"
    rec = {"id": tid, "code": n, "name": name, "created": "2026-11-01T08:00:00.000Z",
           "updated": "2026-11-01T08:00:00.000Z", "status": "active", "private": private}
    return {"record": rec, "body": body, "docs": [], "at": {}, "private": private, "deleted_at": None}


class FakeHub:
    def __init__(self, entries):
        self.entries = entries
        self.tokens = []

    def get(self, url, token):
        self.tokens.append(token)
        return 200, {"tasks": self.entries, "next_cursor": None}


def token_file(tmp_path, name="export.token", value=TOKEN):
    p = tmp_path / name
    p.write_text(value + "\n", encoding="utf-8")
    return p


def run_nightly(tmp_path, bare, hub, extra=(), post=None):
    out, err = io.StringIO(), io.StringIO()
    argv = ["--url", "https://hub.test", "--token-file", str(token_file(tmp_path)), "--repo", str(tmp_path / "clone"),
            "--remote", str(bare), *extra]
    code = nightly.main(argv, get=hub.get, post=post or (lambda *a: 200), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def commit_count(repo):
    return int(git(repo, "rev-list", "--count", "HEAD").strip())


# case 1
def test_nightly_commits_once_then_nothing(tmp_path):
    bare = make_remote_and_clone(tmp_path)
    hub = FakeHub([entry(1, "Alpha", body="hello"), entry(2, "Beta")])
    code, out, err = run_nightly(tmp_path, bare, hub)
    assert code == 0, err
    clone = tmp_path / "clone"
    assert commit_count(clone) == 2  # init + one export commit
    assert commit_count(bare) == 2
    code, out, err = run_nightly(tmp_path, bare, hub)
    assert code == 0, err
    assert "no change" in out
    assert commit_count(clone) == 2
    assert git(bare, "rev-list", "--count", "main").strip() == "2"
    assert git(clone, "status", "--porcelain").strip() == ""
    # a changed task makes a third commit
    hub.entries[0]["body"] = "changed"
    code, out, err = run_nightly(tmp_path, bare, hub)
    assert code == 0, err
    assert git(bare, "rev-list", "--count", "main").strip() == "3"


def test_nightly_private_text_never_reaches_repo(tmp_path):
    bare = make_remote_and_clone(tmp_path)
    hub = FakeHub([entry(1, "Public one"), entry(2, "SECRET-NAME-XYZ", private=True, body="SECRET-BODY-XYZ")])
    code, out, err = run_nightly(tmp_path, bare, hub)
    assert code == 0, err
    clone = tmp_path / "clone"
    tracked = git(clone, "ls-files").split("\n")
    assert "_private.txt" in tracked
    for f in tracked:
        if f:
            assert "SECRET" not in (clone / f).read_text(encoding="utf-8")
    assert "SECRET" not in git(clone, "log", "-p", "--all")
    assert "01JD7QX3B5M8T0Q7K2M9000002" in (clone / "_private.txt").read_text(encoding="utf-8")


# case 2
def test_nightly_include_private_exits_1(tmp_path):
    bare = make_remote_and_clone(tmp_path)
    hub = FakeHub([entry(1, "Alpha")])
    code, out, err = run_nightly(tmp_path, bare, hub, extra=["--include-private"])
    assert code == 1
    assert "refused" in err
    assert not (tmp_path / "clone").exists()  # nothing ran
    assert hub.tokens == []


def test_nightly_failure_pushes_ops_ntfy_without_token(tmp_path):
    bare = make_remote_and_clone(tmp_path)
    sent = []
    ntfy_tok = token_file(tmp_path, "ntfy.token", NTFY_TOKEN)

    class Down:
        tokens = []

        def get(self, url, token):
            return 503, {"error": "down"}

    out, err = io.StringIO(), io.StringIO()
    argv = ["--url", "https://hub.test", "--token-file", str(token_file(tmp_path)), "--repo", str(tmp_path / "clone"),
            "--remote", str(bare), "--ntfy-url", "https://ntfy.test", "--ntfy-token-file", str(ntfy_tok)]
    code = nightly.main(argv, get=Down().get, post=lambda *a: sent.append(a) or 200, out=out, err=err)
    assert code == 2
    assert [s[0] for s in sent] == ["https://ntfy.test/taskhub-ops"]
    assert sent[0][1] == NTFY_TOKEN
    assert NTFY_TOKEN not in out.getvalue() + err.getvalue()
    assert TOKEN not in out.getvalue() + err.getvalue()


# case 3
def fake_wrangler(calls, fail=False):
    def run(cmd):
        calls.append(cmd)
        if fail:
            return 1, "boom"
        Path(cmd[cmd.index("--output") + 1]).write_text("-- dump\n", encoding="utf-8")
        return 0, ""
    return run


def test_dump_rotation_keeps_exactly_8(tmp_path):
    calls = []
    out, err = io.StringIO(), io.StringIO()
    for i in range(12):
        code = sqldump.main(["--dir", str(tmp_path)], run=fake_wrangler(calls), now=T0 + timedelta(days=7 * i),
                            post=lambda *a: 200, out=out, err=err)
        assert code == 0, err.getvalue()
    names = [p.name for p in sqldump.list_dumps(tmp_path)]
    assert len(names) == 8
    assert names[0] == sqldump.dump_name(T0 + timedelta(days=7 * 4))
    assert names[-1] == sqldump.dump_name(T0 + timedelta(days=7 * 11))
    assert not list(tmp_path.glob("*.part"))
    assert calls[0][:4] == ["wrangler", "d1", "export", "taskhub"] and "--remote" in calls[0]


def test_dump_failure_keeps_old_dumps_and_alerts(tmp_path):
    ok = sqldump.main(["--dir", str(tmp_path)], run=fake_wrangler([]), now=T0, post=lambda *a: 200,
                      out=io.StringIO(), err=io.StringIO())
    assert ok == 0
    sent = []
    err = io.StringIO()
    code = sqldump.main(["--dir", str(tmp_path), "--keep", "1", "--ntfy-url", "https://ntfy.test"],
                        run=fake_wrangler([], fail=True), now=T0 + timedelta(days=7),
                        post=lambda *a: sent.append(a) or 200, out=io.StringIO(), err=err)
    assert code == 2
    assert len(sqldump.list_dumps(tmp_path)) == 1
    assert [s[0] for s in sent] == ["https://ntfy.test/taskhub-ops"]


# case 4
def drill_argv(tmp_path, *extra):
    return ["--dump-dir", str(tmp_path / "dumps"), "--repo", str(tmp_path / "repo"), "--work", str(tmp_path / "work"),
            "--drill-url", "https://drill.test", "--token-file", "/etc/taskhub/drill.token", "--python", "py",
            "--ntfy-url", "https://ntfy.test", "--ntfy-token-file", "/etc/taskhub/ntfy.token", *extra]


def test_drill_dry_run_prints_commands_in_order_and_runs_nothing(tmp_path):
    dumps = tmp_path / "dumps"
    dumps.mkdir()
    (dumps / "taskhub-20261101T020000Z.sql").write_text("a", encoding="utf-8")
    (dumps / "taskhub-20261108T020000Z.sql").write_text("b", encoding="utf-8")
    ran = []
    out, err = io.StringIO(), io.StringIO()
    code = drill.main(drill_argv(tmp_path, "--dry-run"), run=lambda c: ran.append(c) or (0, ""),
                      post=lambda *a: ran.append(a), out=out, err=err)
    assert code == 0 and ran == []
    lines = out.getvalue().strip().split("\n")
    assert len(lines) == 7
    assert [l[:2] for l in lines] == ["1.", "2.", "3.", "4.", "5.", "6.", "7."]
    assert "wrangler d1 execute taskhub-drill --remote --json --command" in lines[0]
    assert "sqlite_master" in lines[0]
    assert "drop each table listed above" in lines[1]
    assert "wrangler d1 execute taskhub-drill --remote --file" in lines[2]
    assert "taskhub-20261108T020000Z.sql" in lines[2] and "20261101" not in lines[2]
    export_cmd = shlex.split(lines[3].split(": ", 1)[1])
    assert export_cmd[0] == "py" and Path(export_cmd[1]).name == "export.py"
    assert export_cmd[2:6] == ["--url", "https://drill.test", "--token-file", "/etc/taskhub/drill.token"]
    assert "treediff.py" in lines[4] and lines[4].rstrip().endswith("--exclude-private")
    assert "https://ntfy.test/taskhub-ops" in lines[5]
    assert "https://ntfy.test/tasks" in lines[6]
    assert not (tmp_path / "work").exists()


def test_drill_dry_run_without_dumps_uses_placeholder(tmp_path):
    out = io.StringIO()
    assert drill.main(drill_argv(tmp_path, "--dry-run"), out=out, err=io.StringIO()) == 0
    assert "<latest taskhub-*.sql" in out.getvalue()


def run_drill(tmp_path, results):
    dumps = tmp_path / "dumps"
    dumps.mkdir(exist_ok=True)
    (dumps / "taskhub-20261108T020000Z.sql").write_text("b", encoding="utf-8")
    calls, sent = [], []

    def run(cmd):
        calls.append(cmd)
        return results[len(calls) - 1]

    ntfy_tok = tmp_path / "ntfy.token"
    ntfy_tok.write_text(NTFY_TOKEN, encoding="utf-8")
    argv = drill_argv(tmp_path)
    argv[argv.index("/etc/taskhub/ntfy.token")] = str(ntfy_tok)
    out, err = io.StringIO(), io.StringIO()
    code = drill.main(argv, run=run, post=lambda *a: sent.append(a) or 200, out=out, err=err)
    return code, calls, sent, out.getvalue() + err.getvalue()


def listing(*names):
    rows = [{"name": n} for n in names]
    return (0, "warning line\n" + json.dumps([{"results": rows, "success": True, "meta": {}}]))


EMPTY = listing()


def test_drill_pass_sends_ops_only(tmp_path):
    code, calls, sent, text = run_drill(tmp_path, [EMPTY, (0, ""), (0, ""), (0, "0 differences")])
    assert code == 0 and len(calls) == 4
    assert [s[0] for s in sent] == ["https://ntfy.test/taskhub-ops"]
    assert NTFY_TOKEN not in text


def test_drill_diff_failure_sends_ops_and_tasks(tmp_path):
    code, calls, sent, text = run_drill(tmp_path, [EMPTY, (0, ""), (0, ""), (1, "1 difference(s)")])
    assert code == 1
    assert [s[0] for s in sent] == ["https://ntfy.test/taskhub-ops", "https://ntfy.test/tasks"]
    assert NTFY_TOKEN not in text


def test_drill_step_failure_stops_and_alerts_both(tmp_path):
    code, calls, sent, _ = run_drill(tmp_path, [EMPTY, (1, "load failed")])
    assert code == 2 and len(calls) == 2
    assert [s[0] for s in sent] == ["https://ntfy.test/taskhub-ops", "https://ntfy.test/tasks"]


def both_alerts(sent):
    return [s[0] for s in sent] == ["https://ntfy.test/taskhub-ops", "https://ntfy.test/tasks"]


def test_drill_reset_lists_then_drops_each_and_skips_internal_tables(tmp_path):
    fake = listing("tasks", "sqlite_sequence", "_cf_KV", "notes")
    code, calls, sent, _ = run_drill(tmp_path, [fake, (0, ""), (0, ""), (0, ""), (0, "0 differences")])
    assert code == 0 and len(calls) == 5
    assert "--json" in calls[0] and "sqlite_master" in calls[0][-1]
    assert "NOT LIKE 'sqlite_%'" in calls[0][-1] and "NOT LIKE '_cf_%'" in calls[0][-1]
    sql = calls[1][-1]
    assert calls[1][:6] == ["wrangler", "d1", "execute", "taskhub-drill", "--remote", "--command"]
    assert sql.startswith("PRAGMA defer_foreign_keys = on;")
    assert 'DROP TABLE IF EXISTS "tasks"' in sql and 'DROP TABLE IF EXISTS "notes"' in sql
    assert sql.index('"tasks"') < sql.index('"notes"')
    assert "sqlite_sequence" not in sql and "_cf_KV" not in sql
    assert "--file" in calls[2]


def test_drill_reset_empty_db_is_noop_and_continues(tmp_path):
    code, calls, sent, _ = run_drill(tmp_path, [EMPTY, (0, ""), (0, ""), (0, "0 differences")])
    assert code == 0 and len(calls) == 4
    assert not any("DROP TABLE" in c[-1] for c in calls)
    assert "--file" in calls[1]
    assert [s[0] for s in sent] == ["https://ntfy.test/taskhub-ops"]


def test_drill_reset_only_internal_tables_is_noop(tmp_path):
    code, calls, _, _ = run_drill(tmp_path, [listing("sqlite_sequence", "_cf_KV"), (0, ""), (0, ""), (0, "")])
    assert code == 0 and "--file" in calls[1] and len(calls) == 4


def test_drill_reset_unparsable_list_exits_2_and_alerts(tmp_path):
    for bad in ("not json at all", "[]", '[{"success": true}]', '[{"results": [{"id": 1}]}]'):
        code, calls, sent, text = run_drill(tmp_path, [(0, bad)])
        assert code == 2 and len(calls) == 1, bad
        assert both_alerts(sent) and "cannot parse" in text


def test_drill_reset_list_failure_exits_2(tmp_path):
    code, calls, sent, _ = run_drill(tmp_path, [(1, "auth error")])
    assert code == 2 and len(calls) == 1 and both_alerts(sent)


def test_drill_reset_drop_failure_exits_2_and_stops(tmp_path):
    code, calls, sent, text = run_drill(tmp_path, [listing("tasks"), (1, "locked")])
    assert code == 2 and len(calls) == 2 and both_alerts(sent)
    assert "drop drill tables failed" in text


def test_drill_reset_escapes_quote_in_table_name(tmp_path):
    code, calls, _, _ = run_drill(tmp_path, [listing('we"ird'), (0, ""), (0, ""), (0, ""), (0, "")])
    assert code == 0
    assert 'DROP TABLE IF EXISTS "we""ird";' in calls[1][-1]


# units
UNITS = [f"taskhub-{n}.{k}" for n in ("export", "sqldump", "drill") for k in ("service", "timer")]


def test_units_have_install_and_no_secrets():
    for name in UNITS:
        text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
        assert "[Install]" in text, name
        assert not re.search(r"(?im)^\s*(Environment|ExecStart).*(token|secret|password)=", text), name
        assert "Bearer" not in text
    for n in ("export", "sqldump", "drill"):
        svc = (ROOT / "deploy" / f"taskhub-{n}.service").read_text(encoding="utf-8")
        assert "User=taskbox" in svc and "Type=oneshot" in svc
        tm = (ROOT / "deploy" / f"taskhub-{n}.timer").read_text(encoding="utf-8")
        assert f"Unit=taskhub-{n}.service" in tm
        assert re.search(r"(?m)^OnCalendar=.* UTC$", tm)
    exp = (ROOT / "deploy" / "taskhub-export.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 03:00:00 UTC" in exp


@pytest.mark.skipif(sys.platform == "win32", reason="Windows umask only knows the write bit")
def test_dump_runs_wrangler_under_umask_077_and_restores_it(tmp_path):
    seen = []

    def run(cmd):
        current = os.umask(0)
        os.umask(current)
        seen.append(current)
        Path(cmd[-1]).write_text("-- dump\n")
        return 0, ""

    before = os.umask(0o022)
    try:
        code = sqldump.main(["--dir", str(tmp_path)], run=run, now=T0, post=lambda *a: 200,
                            out=io.StringIO(), err=io.StringIO())
        after = os.umask(before)
    finally:
        os.umask(before)
    assert code == 0
    assert seen and seen[0] & 0o077 == 0o077
    assert after == 0o022


def test_nightly_never_commits_a_stale_temp_file(tmp_path):
    bare = make_remote_and_clone(tmp_path)
    hub = FakeHub([entry(1, "Alpha", body="hello")])
    assert run_nightly(tmp_path, bare, hub)[0] == 0
    clone = tmp_path / "clone"
    (clone / ".tmp-export-leftover").write_text("junk", encoding="utf-8")  # a crash between mkstemp and replace
    hub.entries[0]["body"] = "changed"
    assert run_nightly(tmp_path, bare, hub)[0] == 0
    assert ".tmp-export" not in git(clone, "ls-files")
    assert not (clone / ".tmp-export-leftover").exists()


def test_nightly_allow_shrink_is_a_manual_pass_through(tmp_path):
    bare = make_remote_and_clone(tmp_path)
    hub = FakeHub([entry(n, f"Task {n}") for n in range(1, 7)])
    assert run_nightly(tmp_path, bare, hub)[0] == 0
    hub.entries[:] = hub.entries[:1]  # five of six folders go: over half and 3 or more
    code, out, err = run_nightly(tmp_path, bare, hub)
    assert code == 2 and "allow-shrink" in err
    code, out, err = run_nightly(tmp_path, bare, hub, extra=["--allow-shrink"])
    assert code == 0, err



@pytest.mark.parametrize("remote", ["-oProxyCommand=x", "--upload-pack=x", "ext::sh -c id", "fd::3"])
def test_nightly_refuses_a_hostile_remote_before_git_runs(tmp_path, remote):
    ran = []
    out, err = io.StringIO(), io.StringIO()
    argv = ["--url", "https://hub.test", "--token-file", str(token_file(tmp_path)), "--repo", str(tmp_path / "clone"), f"--remote={remote}"]
    code = nightly.main(argv, get=FakeHub([]).get, run=lambda cmd, cwd=None: ran.append(cmd) or (0, ""), post=lambda *a: 200, out=out, err=err)
    assert code == 2 and "refused" in err.getvalue()
    assert ran == []


def test_nightly_clone_uses_double_dash_and_limits_protocols(tmp_path):
    ran = []
    out, err = io.StringIO(), io.StringIO()
    argv = ["--url", "https://hub.test", "--token-file", str(token_file(tmp_path)), "--repo", str(tmp_path / "clone"), "--remote", "git@example.com:o/r.git"]
    nightly.main(argv, get=FakeHub([]).get, run=lambda cmd, cwd=None: ran.append(cmd) or (1, "stop"), post=lambda *a: 200, out=out, err=err)
    assert ran[0][:4] == ["git", "clone", "-q", "--"]
    assert nightly.GIT_PROTOCOLS == "ssh:https:file"


class _RedirectPair:
    """Loopback server A answers 302 to loopback server B. B records every request it receives."""

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        self.seen = []
        seen = self.seen

        class Target(BaseHTTPRequestHandler):
            def _h(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            do_GET = do_POST = do_PUT = do_DELETE = _h

            def log_message(self, *a):
                pass

        self.target = HTTPServer(("127.0.0.1", 0), Target)
        dest = "http://127.0.0.1:%d/v1/x" % self.target.server_address[1]

        class Redir(BaseHTTPRequestHandler):
            def _h(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                self.send_response(302)
                self.send_header("Location", dest)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_POST = do_PUT = do_DELETE = _h

            def log_message(self, *a):
                pass

        self.redir = HTTPServer(("127.0.0.1", 0), Redir)
        self.url = "http://127.0.0.1:%d" % self.redir.server_address[1]
        for s in (self.target, self.redir):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def close(self):
        for s in (self.target, self.redir):
            s.shutdown()
            s.server_close()


def test_nightly_http_post_does_not_follow_redirects_or_leak_token():
    import urllib.error
    pair = _RedirectPair()
    try:
        with pytest.raises(urllib.error.URLError):
            nightly.http_post(pair.url + "/topic", "redirect-test-token-not-real", "t", "m", 3)
    finally:
        pair.close()
    assert pair.seen == []


def test_nightly_notify_refuses_plain_http_to_a_remote_host(tmp_path):
    import importlib.util, io
    spec = importlib.util.spec_from_file_location("nightly_under_test", "export/nightly.py")
    nm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nm)
    sent = []
    err = io.StringIO()
    ok = nm.notify(lambda *a: sent.append(a), "http://ntfy.example.com", None, "ops", "t", "m", 3, err)
    assert ok is False and sent == []
    assert "https" in err.getvalue()
    assert nm.notify(lambda *a: sent.append(a) or 200, "http://127.0.0.1:8080", None, "ops", "t", "m", 3, err) is True
