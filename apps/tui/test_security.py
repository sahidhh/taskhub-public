"""Security rules of the ntkanban hub client: no redirects with the token, https-only hub URL."""
import os, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import ntkanban as k

_SAVED_ENV = {}


def setUpModule():
    for name in [n for n in os.environ if n.startswith("TASKHUB_")]:
        _SAVED_ENV[name] = os.environ.pop(name)


def tearDownModule():
    os.environ.update(_SAVED_ENV)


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



class Redirects(unittest.TestCase):
    def test_call_does_not_follow_redirects_or_leak_token(self):
        pair = _RedirectPair()
        try:
            with tempfile.TemporaryDirectory() as d:
                b = k.HubBackend(pair.url, "redirect-test-token-not-real", state_dir=d)
                with self.assertRaises(k.HubOffline):
                    b.call("/tasks")
        finally:
            pair.close()
        self.assertEqual(pair.seen, [])


class HubUrl(unittest.TestCase):
    def env(self, url):
        return {"TASKHUB_URL": url, "TASKHUB_TOKEN": "url-test-token-not-real"}

    def test_remote_http_rejected(self):
        for url in ("http://example.com", "ftp://example.com", "example.com", "http://127.0.0.1.evil.com", "file:///etc/passwd"):
            with self.assertRaises(RuntimeError) as cm:
                k.HubBackend.from_env(self.env(url))
            self.assertIn("https", str(cm.exception))

    def test_https_and_loopback_http_allowed(self):
        for url in ("https://hub.example.com", "http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787"):
            k.HubBackend.from_env(self.env(url))


if __name__ == "__main__":
    unittest.main()
