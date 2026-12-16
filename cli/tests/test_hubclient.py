"""Tests for cli/hubclient.py against the fake hub. Deterministic: rising ids, no random ordering."""
import importlib.util
import json
import re
import time
from pathlib import Path

import pytest

import fakehub
from fakehub import FakeHub, IdSource, seq_id

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_hubclient_under_test", ROOT / "cli" / "hubclient.py")
hc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hc)

TOKEN = "test-token-not-real"
DAY = 86400


@pytest.fixture
def hub():
    h = FakeHub(TOKEN)
    yield h
    h.close()


class Clock:
    def __init__(self, t=None):
        self.t = time.time() if t is None else t

    def __call__(self):
        return self.t


def make_client(tmp_path, url, ids=None, now=None, token=TOKEN):
    return hc.HubClient(url, token, state_dir=tmp_path / "state", now=now or time.time,
                        id_factory=ids or IdSource(5000), timeout=5)


def outbox_lines(client):
    return [json.loads(l) for l in client.outbox_path.read_text(encoding="utf-8").splitlines() if l.strip()]


# ---------------- case 1 ----------------

def test_offline_create_queues_one_op(tmp_path):
    c = make_client(tmp_path, "http://127.0.0.1:1")  # nothing listens on port 1
    task_id = c.create_task("look into cheaper VPS")
    lines = outbox_lines(c)
    assert len(lines) == 1 and lines[0]["state"] == "queued"
    op = lines[0]["op"]
    assert op["kind"] == "create" and op["task"] == task_id and op["fields"] == {"name": "look into cheaper VPS"}
    assert op["schema"] == 1
    res = c.flush()
    assert res["status"] == "offline"
    assert len(outbox_lines(c)) == 1  # a network error keeps the op
    shown = c.tasks()
    assert shown[0]["id"] == task_id and shown[0]["code"] is None  # pending code


def test_flush_sends_in_order_max_ops_per_request(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    ids = [c.create_task(f"task {i:02d}") for i in range(2 * hc.MAX_OPS + 10)]
    queued = [l["op"]["op_id"] for l in outbox_lines(c)]
    res = c.flush()
    assert res["status"] == "ok" and res["sent"] == 2 * hc.MAX_OPS + 10
    assert [len(b) for b in hub.ops_batches] == [hc.MAX_OPS, hc.MAX_OPS, 10]
    assert fakehub.MAX_OPS == hc.MAX_OPS == 40
    assert [o for b in hub.ops_batches for o in b] == queued  # queue order
    assert sorted(hub.tasks) == sorted(ids)
    assert c.load_outbox() == ([], [], [])


def test_client_sends_x_client_header(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    c.sync()
    assert hub.requests
    for _m, _p, _b, headers in hub.requests:
        assert re.fullmatch(r"th/\d+\.\d+\.\d+", headers["X-Client"])


def test_outbox_write_is_atomic_no_temp_left(tmp_path):
    c = make_client(tmp_path, "http://127.0.0.1:1")
    for i in range(3):
        c.create_task(f"n{i}")
    names = sorted(p.name for p in c.state_dir.iterdir())
    assert names == ["outbox.jsonl"]


def test_offline_edit_limited_to_offline_fields(tmp_path):
    c = make_client(tmp_path, "http://127.0.0.1:1")
    t = seq_id(1)
    c.set_field(t, "priority", "med", "high")
    with pytest.raises(hc.NeedsNetwork):
        c.set_field(t, "project", None, "x")
    with pytest.raises(ValueError):
        c.set_field(t, "priority", "med", "nope")
    with pytest.raises(ValueError):
        c.create_task("x" * 257)  # SI-001: name cap 256
    c.create_task("x" * 256)
    assert len(outbox_lines(c)) == 2


# ---------------- case 2 ----------------

def test_conflict_parks_op_and_other_task_still_sends(tmp_path, hub):
    a, b = seq_id(1), seq_id(2)
    hub.add_task(a, "task a", priority="low")
    hub.add_task(b, "task b", priority="low")
    c = make_client(tmp_path, hub.url)
    op_a = c.set_field(a, "priority", "med", "high")  # hub has low: conflict
    op_b = c.set_field(b, "priority", "low", "high")  # other task: sends
    res = c.flush()
    op_a2 = c.set_field(a, "priority", "low", "high")  # same task and field: stays behind the parked op
    op_c = c.set_field(b, "priority", "high", "med")  # queued after the park, other task: sends
    c.flush()
    queue, parked, dropped = c.load_outbox()
    assert [e["op"]["op_id"] for e in parked] == [op_a] and parked[0]["status"] == "conflict"
    assert parked[0]["answer"]["result"]["current"] == "low"
    assert [o["op_id"] for o in queue] == [op_a2]
    assert dropped == []
    assert hub.tasks[b]["priority"] == "med" and hub.tasks[a]["priority"] == "low"
    assert res["sent"] == 1 and res["parked"] == 1
    sent_ids = [o for batch in hub.ops_batches for o in batch]
    assert op_b in sent_ids and op_c in sent_ids and sent_ids.count(op_a2) == 0


# ---------------- case 3 ----------------

def test_401_keeps_outbox_and_says_repair(tmp_path, hub):
    c = make_client(tmp_path, hub.url, token="revoked-token-not-real")
    c.create_task("keep me")
    c.set_field(seq_id(9), "priority", "med", "high")
    before = c.outbox_path.read_text(encoding="utf-8")
    res = c.flush()
    assert res["status"] == "unauthorized" and res["message"] == "re-pair this device"
    assert c.outbox_path.read_text(encoding="utf-8") == before
    assert hub.tasks == {}
    # the same outbox is sent after re-pairing (new token)
    c2 = make_client(tmp_path, hub.url, token=TOKEN)
    res = c2.flush()
    assert res["sent"] == 1 and res["parked"] == 1  # the create is applied; the set on an unknown task is parked
    assert len(hub.ops_batches) == 1


def test_401_on_sync_keeps_cache(tmp_path, hub):
    hub.add_task(seq_id(1), "t")
    c = make_client(tmp_path, hub.url)
    assert c.sync()["status"] == "ok"
    cached = c.cache_path.read_text(encoding="utf-8")
    hub.token = "rotated-not-real"
    res = c.sync()
    assert res["status"] == "unauthorized" and res["message"] == "re-pair this device"
    assert c.cache_path.read_text(encoding="utf-8") == cached


def test_5xx_keeps_ops(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    c.create_task("keep")
    hub.fail_status = 503
    assert c.flush()["status"] == "offline"
    assert len(c.load_outbox()[0]) == 1


# ---------------- old ops ----------------

def test_old_ops_need_a_prompt(tmp_path, hub):
    clock = Clock()
    c = make_client(tmp_path, hub.url, now=clock)
    start = clock.t
    clock.t = start - 61 * DAY
    old_id = c.create_task("old one")
    clock.t = start
    new_id = c.create_task("new one")
    # no prompt: the old op stays, the new one is sent
    res = c.flush()
    assert res["held_old"] == 1 and list(hub.tasks) == [new_id]
    # discard
    asked = []
    res = c.flush(confirm_old=lambda ops: asked.append([o["task"] for o in ops]) or "discard")
    assert asked == [[old_id]] and c.load_outbox() == ([], [], []) and list(hub.tasks) == [new_id]
    # send
    clock.t = start - 61 * DAY
    old2 = c.create_task("old two")
    clock.t = start
    c.flush(confirm_old=lambda ops: "send")
    assert old2 in hub.tasks


# ---------------- case 4 ----------------

def test_initial_sync_pages_then_applies_changes_once(tmp_path, hub, monkeypatch):
    monkeypatch.setattr(hc, "PAGE_LIMIT", 2)
    ids = [seq_id(i) for i in range(1, 6)]
    for i, tid in enumerate(ids):
        hub.add_task(tid, f"task {i}")
    start_seq = hub.seq

    def during(page_no):
        if page_no == 2:  # page 1 is already read: change its first task twice, and add a new one
            hub.change_task(ids[0], "priority", "high")
            hub.change_task(ids[0], "section", "pending")
            hub.add_task(seq_id(6), "task new")

    hub.on_list_page = during
    c = make_client(tmp_path, hub.url)
    res = c.sync()
    assert res["status"] == "ok"
    pages = [r for r in hub.requests if r[1].startswith("/v1/tasks?")]
    assert len(pages) == 3  # 5 tasks at 2 per page
    cache = c.load_cache()
    assert cache["seq"] == hub.seq and hub.seq > start_seq
    assert sorted(cache["tasks"]) == ids + [seq_id(6)]
    assert cache["tasks"][ids[0]]["priority"] == "high" and cache["tasks"][ids[0]]["section"] == "pending"
    assert cache["tasks"][ids[0]]["rev"] == 3
    assert all("body" not in t for t in cache["tasks"].values())
    assert cache["synced_at"]
    # the changed task is read once, not once per change
    detail = [r for r in hub.requests if r[1] == f"/v1/tasks/{ids[0]}"]
    assert len(detail) == 1
    assert res["applied"] == 2  # the changed task and the new task
    # a second sync reads only the feed
    hub.requests.clear()
    c.sync()
    assert [r[1] for r in hub.requests] == [f"/v1/changes?since={hub.seq}&limit=1000"]


def test_change_poll_updates_and_removes(tmp_path, hub):
    a, b = seq_id(1), seq_id(2)
    hub.add_task(a, "a")
    hub.add_task(b, "b")
    c = make_client(tmp_path, hub.url)
    c.sync()
    hub.change_task(a, "name", "a2")
    hub.delete_task(b)
    c.sync()
    cache = c.load_cache()
    assert cache["tasks"][a]["name"] == "a2" and b not in cache["tasks"]


def test_sync_offline_keeps_cache(tmp_path, hub):
    hub.add_task(seq_id(1), "t")
    c = make_client(tmp_path, hub.url)
    c.sync()
    cached = c.cache_path.read_text(encoding="utf-8")
    dead = make_client(tmp_path, "http://127.0.0.1:1")
    assert dead.sync()["status"] == "offline"
    assert c.cache_path.read_text(encoding="utf-8") == cached
    assert [t["id"] for t in dead.tasks()] == [seq_id(1)]


# ---------------- case 5 ----------------

def test_clock_skew_over_2_min_warns(tmp_path, hub):
    c = make_client(tmp_path, hub.url, now=lambda: time.time() + 600)
    c.sync()
    assert len(c.warnings) == 1 and "clock is off by 10 min" in c.warnings[0]
    c.sync()
    assert len(c.warnings) == 1  # one warning, not one per request


def test_small_skew_is_silent(tmp_path, hub):
    c = make_client(tmp_path, hub.url, now=lambda: time.time() + 30)
    c.sync()
    assert c.warnings == []


def test_poll_seconds_header_updates_interval(tmp_path, hub):
    c = make_client(tmp_path, hub.url)
    assert c.poll_seconds == 30
    hub.extra_headers = {"X-Poll-Seconds": "90"}
    c.sync()
    assert c.poll_seconds == 90
    hub.extra_headers = {"X-Poll-Seconds": "junk"}
    c.sync()
    assert c.poll_seconds == 90


# ---------------- config and ids ----------------

def test_load_config_reads_token_file(tmp_path):
    tok = tmp_path / "token"
    tok.write_text(TOKEN + "\n", encoding="utf-8")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"url": "https://h.test", "token_file": str(tok)}), encoding="utf-8")
    assert hc.load_config(cfg) == {"url": "https://h.test", "token": TOKEN}
    c = hc.HubClient.from_config(cfg, state_dir=tmp_path / "s")
    assert c.url == "https://h.test"


def test_make_ulid_is_valid_and_rising():
    a = hc.make_ulid(1_000_000, 5)
    b = hc.make_ulid(1_000_001, 0)
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", a) and a < b
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", seq_id(123456))
    assert seq_id(1) < seq_id(2) < seq_id(1000)


def test_ssl_context_is_built_once_per_cert_file_value_and_keeps_verification(monkeypatch):
    import ssl
    built = []
    real = ssl.create_default_context

    def counting(*a, **kw):
        built.append(kw.get("cafile"))
        return real(*a, **kw)

    monkeypatch.setattr(hc.ssl, "create_default_context", counting)
    monkeypatch.setattr(hc.HubClient, "_SSL_CTX_CACHE", {})
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    first = hc.HubClient._ssl_context()
    assert hc.HubClient._ssl_context() is first
    after_default = len(built)
    assert after_default <= 1  # certifi/default path built at most once
    import certifi
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    env_ctx = hc.HubClient._ssl_context()
    assert hc.HubClient._ssl_context() is env_ctx and hc.HubClient._ssl_context() is env_ctx
    assert len(built) == after_default + 1  # one build for the new value, none for repeats
    monkeypatch.delenv("SSL_CERT_FILE")
    assert hc.HubClient._ssl_context() is first and len(built) == after_default + 1
    for ctx in (first, env_ctx):
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


@pytest.mark.parametrize("url", ["http://example.com", "ftp://example.com", "example.com", "http://127.0.0.1.evil.com", "https://"])
def test_hubclient_refuses_insecure_or_odd_url(tmp_path, url):
    with pytest.raises(ValueError):
        hc.HubClient(url, "tok", state_dir=tmp_path / "state")


@pytest.mark.parametrize("url", ["https://hub.example.com", "http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787"])
def test_hubclient_allows_https_and_loopback_http(tmp_path, url):
    assert hc.HubClient(url, "tok", state_dir=tmp_path / "state").url == url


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


def test_hubclient_does_not_follow_redirects_or_leak_token(tmp_path):
    pair = _RedirectPair()
    try:
        c = hc.HubClient(pair.url, "redirect-test-token-not-real", state_dir=tmp_path / "state")
        with pytest.raises(hc.NetworkError):
            c.request("GET", "/tasks")
    finally:
        pair.close()
    assert pair.seen == []


def test_hubclient_check_base_url_still_refuses_remote_http():
    with pytest.raises(ValueError):
        hc.check_base_url("http://example.com")
