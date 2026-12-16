"""hubapi base URL check: the bearer token must not travel over plain http."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import hubapi  # noqa: E402

TOKEN = "test-token-not-real"


class _FakeResp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")
        self.headers = {}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.mark.parametrize("url", ["https://hub.example.com", "https://hub.example.com/", "http://127.0.0.1:8787",
                                 "http://localhost:8787", "http://[::1]:8787"])
def test_https_and_loopback_urls_are_accepted(url):
    hubapi.HubApi(url, TOKEN)


@pytest.mark.parametrize("url", ["http://hub.example.com", "http://10.0.0.5:8787", "hub.example.com", "ftp://x.example.com",
                                 "https://", ""])
def test_other_urls_are_refused(url):
    with pytest.raises(ValueError):
        hubapi.HubApi(url, TOKEN)


def test_dev_flag_allows_plain_http_to_a_remote_host():
    hubapi.HubApi("http://hub.example.com", TOKEN, allow_http=True)


def test_dev_flag_does_not_allow_a_schemeless_url():
    with pytest.raises(ValueError):
        hubapi.HubApi("hub.example.com", TOKEN, allow_http=True)


def test_merged_posts_expected_path_and_payload():
    seen = []

    def opener(req, timeout):
        seen.append((req.get_method(), req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeResp({"state": "done", "phase": "run", "task_column": "done"})

    api = hubapi.HubApi("https://hub.example.com/", TOKEN, opener=opener)
    res = api.merged("01RUN1", 5, "box", "a" * 40)

    assert res == {"state": "done", "phase": "run", "task_column": "done"}
    assert seen == [
        ("POST", "https://hub.example.com/v1/runs/01RUN1/merged", {"epoch": 5, "worker": "box", "merge_sha": "a" * 40})
    ]


def test_apply_split_posts_files_or_plan_text_omitting_none():
    seen = []

    def opener(req, timeout):
        seen.append((req.get_method(), req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeResp({"state": "queued", "phase": "run", "rev": 2, "checkpoints": []})

    api = hubapi.HubApi("https://hub.example.com", TOKEN, opener=opener)

    files = [{"name": "PLAN.md", "text": "# Plan\n"}]
    res_bundle = api.apply_split("01RUN1", 5, "box", files=files)
    assert res_bundle == {"state": "queued", "phase": "run", "rev": 2, "checkpoints": []}

    res_legacy = api.apply_split("01RUN2", 6, "box", plan_text="# Plan\n- S1 - Part A\n")
    assert res_legacy == {"state": "queued", "phase": "run", "rev": 2, "checkpoints": []}

    assert seen == [
        ("POST", "https://hub.example.com/v1/runs/01RUN1/apply-split", {"epoch": 5, "worker": "box", "files": files}),
        (
            "POST",
            "https://hub.example.com/v1/runs/01RUN2/apply-split",
            {"epoch": 6, "worker": "box", "plan_text": "# Plan\n- S1 - Part A\n"},
        ),
    ]


def test_apply_plan_posts_layout_spec_path_and_files():
    import stepmode

    seen = []

    def opener(req, timeout):
        seen.append((req.get_method(), req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeResp({"state": "done", "rev": 3, "layout": "tier3", "spec_path": "docs/spec.md",
                          "step_count": 2, "task_column": "ready"})

    api = stepmode.StepHub("https://hub.example.com", TOKEN, opener=opener)
    files = [{"name": "PLAN.md", "text": "# Plan\n"}]
    reply = api.apply_plan("01RUN1", 5, "box", "tier3", "docs/spec.md", files)
    assert reply["state"] == "done"
    assert seen == [(
        "POST",
        "https://hub.example.com/v1/runs/01RUN1/apply-plan",
        {"epoch": 5, "worker": "box", "layout": "tier3", "spec_path": "docs/spec.md", "files": files},
    )]


def test_ops_ntfy_refuses_clear_text_url_that_is_not_loopback():
    with pytest.raises(ValueError):
        hubapi.OpsNtfy("http://ntfy.example.com", "tok")
    hubapi.OpsNtfy("https://ntfy.example.com", "tok")
    hubapi.OpsNtfy("http://127.0.0.1:2586", "tok")
    hubapi.OpsNtfy("http://ntfy.example.com", "tok", allow_http=True)
    assert hubapi.OpsNtfy("", "tok").send("t", "b") is False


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


def test_default_opener_does_not_follow_redirects_or_leak_token():
    pair = _RedirectPair()
    try:
        api = hubapi.HubApi(pair.url, "redirect-test-token-not-real")
        with pytest.raises(hubapi.HubError) as ei:
            api.claim({})
        assert ei.value.status == 0
    finally:
        pair.close()
    assert pair.seen == []
