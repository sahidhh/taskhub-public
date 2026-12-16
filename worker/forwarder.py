"""Localhost LLM forwarder. Stdlib only.

Runs in the wrapper (user taskworker). The runner, as taskrun, calls http://127.0.0.1:<port>; the forwarder adds the
API key from a taskworker-only file and sends the request to the configured base URL. The key never enters the
sandbox: not the env, not argv, not a file taskrun can read. A start failure means the worker must not claim.
"""
import http.client
import http.server
import os
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_PORT = 18080
MAX_BODY = 32 * 1024 * 1024
UPSTREAM_TIMEOUT_S = 600
HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                 "transfer-encoding", "upgrade", "host", "content-length"})
AUTH = frozenset({"authorization", "x-api-key", "api-key", "x-goog-api-key", "proxy-authorization"})


class ForwarderError(Exception):
    """The forwarder cannot start or is not healthy. The worker refuses to claim."""


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    # Windows SO_REUSEADDR lets a second socket bind a busy port: turn it off there.
    allow_reuse_address = os.name != "nt"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _default_open(req, timeout):
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


def read_key(path, check_mode=None):
    """Read the key file. Refuse a missing, empty or group/world readable file (posix)."""
    if check_mode is None:
        check_mode = os.name == "posix"
    try:
        if check_mode and stat.S_IMODE(os.stat(path).st_mode) & 0o077:
            raise ForwarderError("LLM key file is readable by others (need mode 0600)")
        with open(path, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
    except OSError as exc:
        raise ForwarderError(f"cannot read the LLM key file: {type(exc).__name__}") from None
    if not key or any(c in key for c in "\r\n\0"):
        raise ForwarderError("LLM key file is empty or malformed")
    return key


class Forwarder:
    def __init__(self, upstream, key_file, key_header="x-api-key", port=0, host="127.0.0.1",
                 opener=_default_open, check_mode=None, timeout=UPSTREAM_TIMEOUT_S):
        self.upstream = upstream.rstrip("/")
        self.key_file, self.key_header = key_file, key_header
        self.port, self.host = port, host
        self._open, self._check_mode, self._timeout = opener, check_mode, timeout
        self._key = None
        self._server = None
        self._thread = None

    @property
    def url(self):
        return f"http://{self.host}:{self.port}"

    def start(self):
        parts = urllib.parse.urlsplit(self.upstream)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ForwarderError("upstream base URL must be http(s)://host[/path]")
        self._key = read_key(self.key_file, self._check_mode)
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            server_version = "taskforward/1"
            sys_version = ""

            def log_message(self, *args):  # never log: a header could hold a key
                pass

            def _reply(self, status, body=b"", ctype="text/plain"):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _forward(self):
                if self.command == "GET" and self.path == "/healthz":
                    return self._reply(200, b"ok\n")
                if not self.path.startswith("/"):
                    return self._reply(400, b"bad path\n")
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self._reply(400, b"bad length\n")
                if length < 0 or length > MAX_BODY:
                    return self._reply(413, b"too large\n")
                body = self.rfile.read(length) if length else None
                req = urllib.request.Request(outer.upstream + self.path, data=body, method=self.command)
                for name, value in self.headers.items():
                    low = name.lower()
                    if low not in HOP and low not in AUTH:
                        req.add_header(name, value)
                req.add_unredirected_header(outer.key_header, outer._auth_value())
                try:
                    resp = outer._open(req, outer._timeout)
                except urllib.error.HTTPError as exc:
                    resp = exc
                except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
                    return self._reply(502, b"upstream unreachable\n")
                try:
                    self.send_response(resp.status if hasattr(resp, "status") else resp.code)
                    for name, value in resp.headers.items():
                        if name.lower() not in HOP and name.lower() not in AUTH:
                            self.send_header(name, value)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        chunk = resp.read(8192)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionError):
                    pass
                finally:
                    resp.close()

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _forward

        try:
            server = _Server((self.host, self.port), Handler)
        except OSError as exc:
            raise ForwarderError(f"cannot bind {self.host}:{self.port}: {type(exc).__name__}") from None
        self._server = server
        self.port = server.server_address[1]
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        if not self.check():
            self.stop()
            raise ForwarderError("forwarder health check failed after start")
        return self

    def _auth_value(self):
        if self.key_header.lower() == "authorization":
            return "Bearer " + self._key
        return self._key

    def check(self):
        """GET /healthz on the listening socket. True when it answers 200."""
        try:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
            try:
                conn.request("GET", "/healthz")
                return conn.getresponse().status == 200
            finally:
                conn.close()
        except (OSError, http.client.HTTPException):
            return False

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
