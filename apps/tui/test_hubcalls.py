"""Hub client calls for the detail popup, device admin and the Admin screen, against a small fake hub (no taskhub repo)."""
import json, os, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).parent))
import ntkanban as k

_SAVED_ENV = {}


def setUpModule():
    for name in [n for n in os.environ if n.startswith("TASKHUB_")]:
        _SAVED_ENV[name] = os.environ.pop(name)


def tearDownModule():
    os.environ.update(_SAVED_ENV)


OWNER = "fake-owner-token-not-real"
DEVICE = "fake-device-token-not-real"
MINTED = "thd_FAKE_MINTED_TOKEN_not_real_0000000000000"


class Hub:
    """Routes: {(METHOD, path): reply} where reply is (status, body) or a callable(req) -> (status, body).
    Owner-only routes answer 403 forbidden to the device token. Records every request as a dict."""
    OWNER_ONLY = {("GET", "/v1/errors"), ("POST", "/v1/devices"), ("DELETE", "/v1/devices/:id"), ("POST", "/v1/devices/:id/rotate"),
                  ("PATCH", "/v1/sections/:id"), ("PATCH", "/v1/projects/:id")}

    def __init__(self):
        self.routes, self.requests = {}, []
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _do(self):
                n = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(n) if n else b""
                url = urlparse(self.path)
                req = {"method": self.command, "path": url.path, "query": url.query, "headers": dict(self.headers),
                       "body": json.loads(raw) if raw else None}
                hub.requests.append(req)
                auth = self.headers.get("Authorization", "")
                if auth not in ("Bearer " + OWNER, "Bearer " + DEVICE):
                    return self.send(401, {"error": "unauthorized", "message": "bad token"})
                key = hub.match(self.command, url.path)
                if key in hub.OWNER_ONLY and auth != "Bearer " + OWNER:
                    return self.send(403, {"error": "forbidden", "message": "This token's scope may not do this."})
                rep = hub.routes.get((self.command, url.path)) or hub.routes.get(key)
                if rep is None:
                    return self.send(404, {"error": "not_found", "message": "x"})
                st, obj = rep(req) if callable(rep) else rep
                self.send(st, obj)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _do

            def send(self, st, obj):
                b = json.dumps(obj).encode()
                self.send_response(st); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def match(self, method, path):
        if (method, path) in self.routes:
            return (method, path)
        parts = path.split("/")
        for m, p in list(self.routes) + [(a, b) for a, b in self.OWNER_ONLY]:
            pp = p.split("/")
            if m == method and len(pp) == len(parts) and all(x == y or x.startswith(":") for x, y in zip(pp, parts)):
                return (m, p)
        return (method, path)

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


class HubCalls(unittest.TestCase):
    def setUp(self):
        self.hub = Hub(); self.addCleanup(self.hub.close)
        self.dir = Path(tempfile.mkdtemp())
        self.be = k.HubBackend(self.hub.url, OWNER, self.dir, now=lambda: 1000.0)
        self.dev = k.HubBackend(self.hub.url, DEVICE, self.dir, now=lambda: 1000.0)

    def test_task_detail_and_docs(self):
        self.hub.routes[("GET", "/v1/tasks/T1")] = (200, {"task": {"id": "T1", "body": "b"}, "docs": [{"kind": "spec", "name": "", "rev": 3}], "runs": []})
        self.hub.routes[("GET", "/v1/tasks/T1/docs/spec")] = (200, {"kind": "spec", "rev": 3, "text": "# S"})
        self.assertEqual(self.be.task_detail("T1")["docs"][0]["rev"], 3)
        self.assertEqual(self.be.get_doc("T1", "spec")["text"], "# S")
        self.assertEqual(self.be.get_doc("T1", "plan"), {"missing": True})  # 404 = no doc yet
        self.assertIsNone(self.be.task_detail("NOPE"))

    def test_put_text_ok_and_conflict(self):
        self.hub.routes[("PUT", "/v1/tasks/T1/body")] = (200, {"body_rev": 8})
        self.hub.routes[("PUT", "/v1/tasks/T1/docs/spec")] = (409, {"error": "conflict", "message": "x", "current": {"text": "hub", "rev": 4}})
        self.assertEqual(self.be.put_text("T1", "body", 7, "new"), ("ok", {"body_rev": 8}))
        self.assertEqual(self.hub.requests[-1]["body"], {"base_rev": 7, "text": "new"})
        self.assertEqual(self.be.put_text("T1", "spec", 3, "mine"), ("conflict", {"text": "hub", "rev": 4}))
        self.hub.routes[("PUT", "/v1/tasks/T1/docs/plan")] = (413, {"error": "too_large", "message": "64 KB"})
        with self.assertRaises(k.HubError) as cm:
            self.be.put_text("T1", "plan", 0, "x")
        self.assertIn("too_large", str(cm.exception))

    def test_device_calls_match_th(self):
        self.hub.routes[("POST", "/v1/devices")] = lambda req: (201, {"id": "d_abc", "token": MINTED})
        self.hub.routes[("GET", "/v1/devices")] = (200, {"devices": [{"id": "d_abc", "name": "tab", "scope": "device", "created": 1, "last_seen": None, "revoked_at": None}]})
        self.hub.routes[("POST", "/v1/devices/:id/rotate")] = lambda req: (200, {"id": req["path"].split("/")[3], "token": MINTED})
        self.hub.routes[("DELETE", "/v1/devices/:id")] = (200, {"ok": True})
        self.hub.routes[("DELETE", "/v1/devices/self")] = (200, {"ok": True})
        r = self.be.add_device("tab", "device")  # 201 is a success
        self.assertEqual(r, {"id": "d_abc", "token": MINTED})
        self.assertEqual(self.hub.requests[-1]["body"], {"name": "tab", "scope": "device"})
        self.assertEqual(self.be.devices()[0]["name"], "tab")
        self.assertEqual(self.be.rotate_device("d_abc")["id"], "d_abc")
        self.be.revoke_device("d_abc")
        self.assertEqual((self.hub.requests[-1]["method"], self.hub.requests[-1]["path"]), ("DELETE", "/v1/devices/d_abc"))
        self.dev.revoke_self()
        self.assertEqual(self.hub.requests[-1]["path"], "/v1/devices/self")

    def test_device_token_is_forbidden_and_scope_probe(self):
        self.hub.routes[("GET", "/v1/errors")] = (200, {"errors": [], "next_since": 0})
        self.assertTrue(self.be.owner_scope())
        self.assertFalse(self.dev.owner_scope())
        with self.assertRaises(k.HubForbidden):
            self.dev.add_device("x", "device")
        self.hub.close()
        self.assertIsNone(self.be.owner_scope())  # offline: unknown, never a crash

    def test_start_run_sets_delegate_then_posts_run(self):
        self.be._save({"seq": 0, "sections": [], "tasks": {"T1": {"id": "T1", "delegate": None}}})
        self.hub.routes[("POST", "/v1/ops")] = lambda req: (200, {"answers": [{"op_id": op["op_id"], "status": "ok"} for op in req["body"]["ops"]]})
        self.hub.routes[("POST", "/v1/tasks/T1/runs")] = (200, {"run": {"id": "R1", "state": "queued"}})
        self.assertEqual(self.be.start_run("T1")["state"], "queued")
        ops = self.hub.requests[0]["body"]["ops"]
        self.assertEqual((ops[0]["field"], ops[0]["old"], ops[0]["new"]), ("delegate", None, 1))
        self.assertIn("op_id", self.hub.requests[1]["body"])
        self.assertEqual(self.be._cache()["tasks"]["T1"]["delegate"], 1)
        self.hub.routes[("POST", "/v1/tasks/T1/runs")] = (422, {"error": "not_ready", "message": "x", "reasons": ["no runner", "no spec"]})
        with self.assertRaises(k.HubError) as cm:
            self.be.start_run("T1")
        self.assertEqual(str(cm.exception), "not ready: no runner; no spec")
        self.assertEqual(len([r for r in self.hub.requests if r["path"] == "/v1/ops"]), 1)  # delegate already set: no second op

    def test_records_archive_errors(self):
        self.hub.routes[("GET", "/v1/sections")] = (200, {"sections": [{"id": "todo", "label": "To-Do"}]})
        self.hub.routes[("PATCH", "/v1/sections/:id")] = (200, {"id": "todo", "archived": True})
        self.hub.routes[("GET", "/v1/errors")] = (200, {"errors": [{"seq": 1, "kind": "k", "message": "m"}], "next_since": 1})
        self.assertEqual(self.be.records("sections")[0]["id"], "todo")
        self.be.archive_record("sections", "todo")
        self.assertEqual(self.hub.requests[-1]["body"], {"archived": True})
        self.assertEqual(self.be.errors()[0]["seq"], 1)
        with self.assertRaises(k.HubForbidden):
            self.dev.errors()

    def test_owner_from_config(self):
        tf = self.dir / "owner.tok"; tf.write_text(OWNER + "\n", encoding="utf-8")
        cfg = self.dir / "config.json"; cfg.write_text(json.dumps({"url": "x", "token_file": str(tf)}), encoding="utf-8")
        a = k.owner_from_config(self.dev, cfg)
        self.assertEqual((a.url, a._token), (self.hub.url, OWNER))
        self.assertIsNone(k.owner_from_config(self.be, cfg))  # same token as the board: reuse it
        self.assertIsNone(k.owner_from_config(self.dev, self.dir / "none.json"))
        self.assertNotIn(OWNER, repr(a.__dict__.get("base")))

    def test_no_token_in_any_error_text(self):
        self.hub.routes[("POST", "/v1/devices")] = (422, {"error": "rejected", "message": "name used"})
        with self.assertRaises(k.HubError) as cm:
            self.be.add_device("x", "device")
        self.assertNotIn(OWNER, str(cm.exception))
        bad = k.HubBackend(self.hub.url, "wrong-fake-token", self.dir)
        with self.assertRaises(k.HubUnauthorized) as cm:
            bad.devices()
        self.assertNotIn("wrong-fake-token", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
