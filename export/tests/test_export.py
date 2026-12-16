"""Tests for export/export.py. The hub is faked by FakeHub; the live task folder is never read.

case 1 evidence: hand-written records -> FakeHub -> export/export.py main() -> export/treediff.py against a
source tree rendered by export/format.py. FakeHub is a fake HTTP layer (get is injected). The real hub side of the
same shapes is covered by hub/test/export.test.ts, which asserts the exact page shape FakeHub copies.
A run against a local wrangler hub is not part of this suite.
"""
import importlib.util
import io
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
TOKEN = "throwaway-test-token-not-real"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ex = load("taskhub_export_export", "export/export.py")
td = load("taskhub_export_treediff", "export/treediff.py")
fmt = ex.fmt


def ulid(n):
    return f"01JD7QX3B5M8T0Q7K2M9{n:06d}"


def make_record(n, **fields):
    """A full hub record (every schema field) with fake data. `body` is kept apart from the record."""
    created = f"2026-11-0{n % 9 + 1}T08:00:00.000Z"
    rec = {k: None for k in fmt.LEGACY_FIELDS + fmt.EXTRA_FIELDS if k != "at"}
    rec.update(on_deck=False, inbox=False, private=False, blocked_by=[], checks=[], body_rev=0, rev=1,
               id=ulid(n), code=n, name=f"Task {n}", created=created, updated=created,
               status="active", section="todo", priority="high")
    rec.update(fields)
    return rec


class Fixture:
    """A source tree on disk plus the matching hub entries."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir()
        self.entries = []

    def __fspath__(self):
        return str(self.path)

    def add(self, n, body=None, spec=None, plan=None, **fields):
        rec = make_record(n, **fields)
        text = f"body {n}\nline two with é and ☃" if body is None else body
        at = {"name": rec["created"], "priority": "2026-11-09T09:00:00.000Z"}
        docs = {}
        if spec is not None:
            docs["spec"] = spec
        if plan is not None:
            docs["plan"] = plan
        for rel, content in fmt.render_task(dict(rec, body=text), docs, at).items():
            f = self.path / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(content.encode("utf-8"))
        self.entries.append({"record": rec, "body": text, "at": at,
                             "docs": [{"kind": k, "text": v} for k, v in docs.items()]})


class FakeHub:
    """GET /v1/export with the shape of the real hub (hub/src/routes/export.ts)."""

    def __init__(self, page=50):
        self.page, self.tasks, self.gets, self.runs = page, {}, [], {}

    def load(self, entries):
        for e in entries:
            self.tasks[e["record"]["id"]] = {
                "record": dict(e["record"]), "body": e["body"], "docs": list(e["docs"]),
                "at": dict(e["at"]), "deleted_at": None,
            }

    def get(self, url, token):
        assert token == TOKEN
        self.gets.append(url)
        start = 0
        if "cursor=" in url:
            start = int(url.split("cursor=", 1)[1])
        ids = sorted(self.tasks)[start:start + self.page]
        out = []
        for i in ids:
            t = self.tasks[i]
            rec = {"project": None, "inbox": False, "private": False, "delegate": None, "runner": None,
                   "agent": None, "model": None, "column": None, "run_at": None, "blocked_by": [],
                   "checks": [], "body_rev": 0, "rev": 0, "deleted_at": t["deleted_at"], **t["record"]}
            out.append({"record": rec, "body": t["body"], "docs": t["docs"], "at": t["at"], "runs": self.runs.get(i, []),
                        "private": bool(rec["private"]), "deleted_at": t["deleted_at"]})
        more = start + self.page < len(self.tasks)
        return 200, {"tasks": out, "next_cursor": str(start + self.page) if more else None}


@pytest.fixture
def token_file(tmp_path):
    p = tmp_path / "token.txt"
    p.write_text(TOKEN + "\n", encoding="utf-8")
    return p


def do_import(fixture, hub):
    hub.load(fixture.entries)


def do_export(out_dir, hub, token_file, *flags):
    out, err = io.StringIO(), io.StringIO()
    code = ex.main(["--url", "https://hub.test", "--token-file", str(token_file), "--out", str(out_dir), *flags],
                   get=hub.get, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def diff(a, b, *flags):
    out, err = io.StringIO(), io.StringIO()
    code = td.main([os.fspath(a), os.fspath(b), *flags], out=out, err=err)
    return code, out.getvalue() + err.getvalue()


@pytest.fixture
def fixture_tree(tmp_path):
    fx = Fixture(tmp_path / "src")
    fx.add(1, spec="# Spec\n\ntext\n", plan="1. a\n2. b\n", project="proj", checks=["lint"])
    fx.add(2, body="")
    fx.add(3, private=True, name="Secret thing")
    fx.add(4, due="2026-12-01", on_deck=True, done_when="it works", next_action="start")
    return fx


def test_ac001_round_trip_has_zero_differences(tmp_path, fixture_tree, token_file):
    hub = FakeHub(page=2)  # 4 tasks over 2 pages
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    code, msg, err = do_export(out_dir, hub, token_file, "--include-private")
    assert code == 0, err
    assert len(hub.gets) == 2
    rc, text = diff(fixture_tree, out_dir)
    assert rc == 0, text
    assert text.strip() == "0 differences"
    assert (out_dir / f"{ulid(1)}-task-1" / "spec.md").read_text(encoding="utf-8") == "# Spec\n\ntext\n"
    assert (out_dir / f"{ulid(3)}-secret-thing" / "task.md").is_file()


def test_ac002_private_task_has_no_folder_and_one_line_without_the_flag(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    code, msg, err = do_export(out_dir, hub, token_file)
    assert code == 0, err
    assert not [p for p in out_dir.iterdir() if p.name.startswith(ulid(3))]
    assert (out_dir / "_private.txt").read_text(encoding="utf-8") == f"#003 {ulid(3)}\n"
    assert "Secret" not in "".join(p.read_text(encoding="utf-8") for p in out_dir.rglob("*") if p.is_file())
    rc, text = diff(fixture_tree, out_dir, "--exclude-private")
    assert rc == 0, text
    rc, text = diff(fixture_tree, out_dir)  # without the option the private task is reported
    assert rc == 1 and f"{ulid(3)}: only in a" in text


def test_ac002_include_private_keeps_the_private_line_and_folder(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    assert (out_dir / "_private.txt").read_text(encoding="utf-8") == f"#003 {ulid(3)}\n"
    assert (out_dir / f"{ulid(3)}-secret-thing" / "task.md").is_file()


def test_ac002_private_and_deleted_stays_private(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    hub.tasks[ulid(3)]["deleted_at"] = "2026-11-10T00:00:00.000Z"
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file)[0] == 0
    assert not (out_dir / "_deleted").exists()
    assert (out_dir / "_private.txt").read_text(encoding="utf-8") == f"#003 {ulid(3)}\n"


def test_ac003_deleted_task_goes_under_deleted(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    hub.tasks[ulid(2)]["deleted_at"] = "2026-11-10T00:00:00.000Z"
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file)[0] == 0
    assert (out_dir / "_deleted" / f"{ulid(2)}-task-2" / "task.md").is_file()
    assert not (out_dir / f"{ulid(2)}-task-2").exists()
    rc, text = diff(fixture_tree, out_dir, "--exclude-private")  # the live folder is gone, the deleted one is extra
    assert rc == 1 and f"{ulid(2)}: only in a" in text and f"_deleted/{ulid(2)}: only in b" in text
    # restore: the folder moves back
    hub.tasks[ulid(2)]["deleted_at"] = None
    assert do_export(out_dir, hub, token_file)[0] == 0
    assert (out_dir / f"{ulid(2)}-task-2" / "task.md").is_file()
    assert not (out_dir / "_deleted" / f"{ulid(2)}-task-2").exists()


def test_attachments_are_written_as_files(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    hub.tasks[ulid(1)]["docs"].append({"kind": "attach", "name": "notes.txt", "text": "attached\n"})
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file)[0] == 0
    assert (out_dir / f"{ulid(1)}-task-1" / "attachments" / "notes.txt").read_text(encoding="utf-8") == "attached\n"
    del hub.tasks[ulid(1)]["docs"][-1]
    assert do_export(out_dir, hub, token_file)[0] == 0
    assert not (out_dir / f"{ulid(1)}-task-1" / "attachments" / "notes.txt").exists()


def test_stale_ulid_folders_go_and_foreign_folders_stay(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    (out_dir / "README-notes").mkdir()
    (out_dir / "README-notes" / "keep.txt").write_text("mine", encoding="utf-8")
    (out_dir / ".git").mkdir()
    (out_dir / "short-id-folder").mkdir()
    del hub.tasks[ulid(4)]
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    assert not (out_dir / f"{ulid(4)}-task-4").exists()
    assert (out_dir / f"{ulid(1)}-task-1" / "task.md").is_file()
    assert (out_dir / "README-notes" / "keep.txt").is_file()
    assert (out_dir / ".git").is_dir() and (out_dir / "short-id-folder").is_dir()


def test_a_second_run_changes_no_file(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    before = sorted((str(p), p.stat().st_mtime_ns) for p in out_dir.rglob("*") if p.is_file())
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    assert sorted((str(p), p.stat().st_mtime_ns) for p in out_dir.rglob("*") if p.is_file()) == before


def test_hub_refusal_exits_2_leaves_the_tree_alone_and_never_prints_the_token(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file)[0] == 0
    before = sorted((str(p), p.read_bytes()) for p in out_dir.rglob("*") if p.is_file())
    refuse = lambda url, token: (403, {"error": "forbidden", "message": "no"})
    out, err = io.StringIO(), io.StringIO()
    code = ex.main(["--url", "https://hub.test", "--token-file", str(token_file), "--out", str(out_dir)],
                   get=refuse, out=out, err=err)
    assert code == 2 and "403" in err.getvalue()
    assert TOKEN not in out.getvalue() + err.getvalue()
    assert sorted((str(p), p.read_bytes()) for p in out_dir.rglob("*") if p.is_file()) == before


def test_missing_token_file_exits_2(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    code = ex.main(["--url", "http://x", "--token-file", str(tmp_path / "none"), "--out", str(tmp_path / "o")],
                   get=FakeHub().get, out=out, err=err)
    assert code == 2


@pytest.mark.parametrize("bad", ["../evil", "..", ".", "...", "a/b", "a\\b", "", ".git", ".gitignore", ".hidden", "a\n", "..\n"])
def test_u1_unsafe_attachment_name_is_skipped_with_a_warning_and_the_export_goes_on(tmp_path, fixture_tree, token_file, bad):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    hub.tasks[ulid(1)]["docs"].append({"kind": "attach", "name": bad, "text": "x"})
    hub.tasks[ulid(1)]["docs"].append({"kind": "attach", "name": "good.txt", "text": "ok\n"})
    out_dir = tmp_path / "out"
    code, msg, err = do_export(out_dir, hub, token_file)
    assert code == 0, err
    assert "skipped" in err and "unsafe" in err
    assert (out_dir / f"{ulid(1)}-task-1" / "attachments" / "good.txt").read_text(encoding="utf-8") == "ok\n"
    assert (out_dir / f"{ulid(2)}-task-2" / "task.md").is_file()
    assert not (tmp_path / "evil").exists()
    assert sorted(p.name for p in (out_dir / f"{ulid(1)}-task-1" / "attachments").iterdir()) == ["good.txt"]


def test_t062_run_md_only_for_a_task_with_runs_and_load_all_stays_clean(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    hub.runs[ulid(1)] = [
        {"id": "01JD7QX3B5M8T0Q7K2Q7K2M9", "state": "done", "result": "done", "branch": "impl/1-a|b", "cp_done": 3, "cp_total": 3},
        {"id": "01JD7QX3B5M8T0Q7K2ZZZZZZ", "state": "queued", "result": None, "branch": None, "cp_done": 0, "cp_total": 0},
    ]
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    run_md = out_dir / f"{ulid(1)}-task-1" / "run.md"
    text = run_md.read_text(encoding="utf-8")
    assert r"| Q7K2M9 | done | done | impl/1-a\|b | 3/3 |" in text
    assert "| ZZZZZZ | queued |  |  | 0/0 |" in text
    assert not (out_dir / f"{ulid(2)}-task-2" / "run.md").exists()
    rc, diff_text = diff(fixture_tree, out_dir)  # run.md is not a doc file: no difference
    assert rc == 0, diff_text
    # the runs go away: the stale run.md is removed
    hub.runs.clear()
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    assert not run_md.exists()


def test_u8_reply_without_tasks_key_fails_and_keeps_the_tree(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    for body in ({}, {"tasks": None}, {"tasks": "x"}):
        out, err = io.StringIO(), io.StringIO()
        code = ex.main(["--url", "https://hub.test", "--token-file", str(token_file), "--out", str(out_dir)],
                       get=lambda u, t, b=body: (200, b), out=out, err=err)
        assert code == 2 and "no tasks list" in err.getvalue()
    assert (out_dir / f"{ulid(1)}-task-1" / "task.md").is_file()


def test_u8_shrink_over_half_is_refused_unless_allowed(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    for n in (1, 2, 4):
        del hub.tasks[ulid(n)]
    code, _, err = do_export(out_dir, hub, token_file, "--include-private")
    assert code == 2 and "--allow-shrink" in err
    assert (out_dir / f"{ulid(1)}-task-1" / "task.md").is_file()
    assert do_export(out_dir, hub, token_file, "--include-private", "--allow-shrink")[0] == 0
    assert not (out_dir / f"{ulid(1)}-task-1").exists()


def test_u9_entry_without_private_key_is_private_and_warns_once(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    real = hub.get

    def get(url, token):
        status, body = real(url, token)
        for e in body["tasks"]:
            if e["record"]["id"] in (ulid(1), ulid(2)):
                del e["private"]
                e["record"].pop("private", None)
        return status, body

    out_dir = tmp_path / "out"
    out, err = io.StringIO(), io.StringIO()
    code = ex.main(["--url", "https://hub.test", "--token-file", str(token_file), "--out", str(out_dir)],
                   get=get, out=out, err=err)
    assert code == 0 and err.getvalue().count("no `private` key") == 1
    assert not (out_dir / f"{ulid(1)}-task-1").exists() and not (out_dir / f"{ulid(2)}-task-2").exists()
    assert (out_dir / f"{ulid(4)}-task-4" / "task.md").is_file()
    assert ulid(1) in (out_dir / "_private.txt").read_text(encoding="utf-8")


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@posix_only
def test_u10_include_private_writes_0600_files_and_0700_dirs(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file, "--include-private")[0] == 0
    assert (out_dir.stat().st_mode & 0o777) == 0o700
    for p in out_dir.rglob("*"):
        assert (p.stat().st_mode & 0o777) == (0o700 if p.is_dir() else 0o600), p


@posix_only
def test_u10_public_export_keeps_0644_and_0755(tmp_path, fixture_tree, token_file):
    hub = FakeHub()
    do_import(fixture_tree, hub)
    out_dir = tmp_path / "out"
    assert do_export(out_dir, hub, token_file)[0] == 0
    for p in out_dir.rglob("*"):
        assert (p.stat().st_mode & 0o777) == (0o755 if p.is_dir() else 0o644), p


def test_u10_write_is_atomic_and_leaves_no_temp_file(tmp_path, monkeypatch):
    target = tmp_path / "d" / "f.txt"
    ex._write(target, "one", tmp_path)
    seen = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (seen.append(Path(a).name), real(a, b)))
    ex._write(target, "two", tmp_path)
    assert seen and seen[0].startswith(".tmp-export-") and target.read_text() == "two"
    monkeypatch.setattr(os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError):
        ex._write(target, "three", tmp_path)
    assert target.read_text() == "two" and [p.name for p in target.parent.iterdir()] == ["f.txt"]


@pytest.mark.parametrize("url,flags,ok", [
    ("http://hub.example", [], False), ("ftp://hub.example", [], False), ("https://hub.example", [], True),
    ("http://127.0.0.1:8787", [], True), ("http://localhost:8787", [], True), ("http://[::1]:8787", [], True),
    ("http://hub.example", ["--allow-http"], True),
])
def test_u25_hub_url_scheme(tmp_path, token_file, url, flags, ok):
    out, err = io.StringIO(), io.StringIO()
    called = []

    def get(u, t):
        called.append(u)
        return 200, {"tasks": [], "next_cursor": None}

    code = ex.main(["--url", url, "--token-file", str(token_file), "--out", str(tmp_path / "o"), *flags], get=get, out=out, err=err)
    if ok:
        assert code == 0 and called
    else:
        assert code == 2 and "https" in err.getvalue() and not called


@posix_only
def test_u26_group_readable_token_file_warns_once(tmp_path, token_file):
    token_file.chmod(0o644)
    out, err = io.StringIO(), io.StringIO()
    hub = lambda u, t: (200, {"tasks": [], "next_cursor": None})
    ex.main(["--url", "https://hub.test", "--token-file", str(token_file), "--out", str(tmp_path / "o")], get=hub, out=out, err=err)
    assert err.getvalue().count("readable by group or others") == 1 and TOKEN not in err.getvalue()
    token_file.chmod(0o600)
    err2 = io.StringIO()
    ex.main(["--url", "https://hub.test", "--token-file", str(token_file), "--out", str(tmp_path / "o")], get=hub, out=out, err=err2)
    assert "readable" not in err2.getvalue()


def test_t016_page_byte_budget_split_exports_all_tasks_and_bundles(tmp_path, fixture_tree, token_file):
    hub = FakeHub(page=50)
    do_import(fixture_tree, hub)
    ids = sorted(hub.tasks)
    for idx, tid in enumerate(ids):
        hub.tasks[tid]["private"] = False
        hub.tasks[tid]["record"]["private"] = False
        hub.tasks[tid]["plan_bundle"] = {
            "rev": 1, "layout": "tier2", "spec_path": None, "sha256": f"sha-{idx}",
            "manifest": {"layout": "tier2", "steps": []},
            "files": [{"name": "spec.md", "text": f"spec {idx}\n"}],
        }
    real_get = hub.get

    def budgeted_get(url, token):
        status, body = real_get(url, token)
        # Simulate hub stopping page 1 after 1 task due to 4 MB bundle byte budget
        if "cursor=" not in url and len(body["tasks"]) > 1:
            return status, {"tasks": body["tasks"][:1], "next_cursor": "1"}
        return status, body

    # Override FakeHub.get to also carry plan_bundle
    def get_with_bundle(url, token):
        status, body = budgeted_get(url, token)
        for entry in body["tasks"]:
            tid = entry["record"]["id"]
            if "plan_bundle" in hub.tasks[tid]:
                entry["plan_bundle"] = hub.tasks[tid]["plan_bundle"]
        return status, body

    out_dir = tmp_path / "out"
    out, err = io.StringIO(), io.StringIO()
    code = ex.main(["--url", "https://hub.test", "--token-file", str(token_file), "--out", str(out_dir)],
                   get=get_with_bundle, out=out, err=err)
    assert code == 0, err.getvalue()
    assert len(hub.gets) == 2
    for idx, tid in enumerate(ids):
        slug = hub.tasks[tid]["record"]["name"].lower().replace(" ", "-")
        assert (out_dir / f"{tid}-{slug}" / "plan-bundle" / "spec.md").read_text(encoding="utf-8") == f"spec {idx}\n"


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


def test_http_get_does_not_follow_redirects_or_leak_token():
    import urllib.error
    pair = _RedirectPair()
    try:
        with pytest.raises(urllib.error.URLError):
            ex.http_get(pair.url + "/v1/tasks", "redirect-test-token-not-real")
    finally:
        pair.close()
    assert pair.seen == []
