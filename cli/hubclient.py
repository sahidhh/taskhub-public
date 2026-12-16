"""Hub client library for the `th` commands. Stdlib only (urllib).

Pieces: config, cache (cache.json), outbox (outbox.jsonl), HTTP, flush, initial sync, change polling.
Ops go through cli/outbox_logic.py. Values are checked with cli/validate.py.

State dir: ~/.local/state/taskhub/ (also on Windows, under the user home).
Config:    ~/.config/taskhub/config.json  {"url": "...", "token_file": "..."}
The url is the hub origin; the client adds the /v1 prefix.
"""
import email.utils
import importlib.util
import ipaddress
import json
import os
import secrets
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, HERE / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_OB = _load("outbox_logic.py", "taskhub_hc_outbox_logic")
_VAL = _load("validate.py", "taskhub_hc_validate")
_C = _VAL.C

VERSION = "0.1.0"
SCHEMA = _C.SCHEMA_VERSION
MAX_OPS = _C.LIMITS["opsPerRequest"]
OLD_OP_SECONDS = 60 * 86400  #: an op older than 60 days is not sent without a prompt
SKEW_SECONDS = 120
DEFAULT_POLL_SECONDS = 30
PAGE_LIMIT = 500
CHANGES_LIMIT = 1000
REPAIR_MESSAGE = "re-pair this device"
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "taskhub"
DEFAULT_CONFIG = Path.home() / ".config" / "taskhub" / "config.json"


class NetworkError(Exception):
    """The hub did not answer (connection failed, timeout, 5xx)."""


class Unauthorized(Exception):
    """The hub answered 401."""


class HubError(Exception):
    def __init__(self, status, body):
        super().__init__(f"hub error {status}: {body}")
        self.status = status
        self.body = body


class NeedsNetwork(Exception):
    """The field cannot be edited offline."""


def load_config(path=None):
    """Return {"url", "token"} from the config file. The token text is read from `token_file`."""
    path = Path(path or DEFAULT_CONFIG)
    cfg = json.loads(path.read_text(encoding="utf-8"))
    token = Path(os.path.expanduser(cfg["token_file"])).read_text(encoding="utf-8").strip()
    return {"url": cfg["url"], "token": token}


def make_ulid(ts_ms=None, rand=None):
    """A 26-character ULID: 10 characters of time, 16 of randomness."""
    ts = int(time.time() * 1000) if ts_ms is None else ts_ms
    r = secrets.randbits(80) if rand is None else rand
    n = (ts << 80) | r
    return "".join(_CROCKFORD[(n >> (5 * i)) & 31] for i in range(25, -1, -1))


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(t * 1000) % 1000:03d}Z"


def _parse_iso(s):
    try:
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, TypeError):
        return None


def _atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A hub never redirects an API call. Refuse, so the bearer token never goes to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"hub sent a redirect (HTTP {code}); refused")


def check_base_url(url):
    """Refuse a hub URL that would send the bearer token in clear text: https, or http only on loopback."""
    u = urllib.parse.urlparse(url)
    if u.scheme == "https" and u.hostname:
        return
    host = (u.hostname or "").lower()
    loopback = host == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if u.scheme == "http" and loopback:
        return
    raise ValueError("th: the hub URL must use https (http only for localhost, 127.0.0.1 or ::1)")


class HubClient:
    def __init__(self, url, token, state_dir=None, version=VERSION, now=time.time, id_factory=None, timeout=15):
        check_base_url(url)
        self.url = url.rstrip("/")
        self._token = token
        self.state_dir = Path(state_dir or DEFAULT_STATE_DIR)
        self.version = version
        self.now = now
        self.new_id = id_factory or (lambda: make_ulid(int(self.now() * 1000)))
        self.timeout = timeout
        self.poll_seconds = DEFAULT_POLL_SECONDS
        self.warnings = []

    @classmethod
    def from_config(cls, config_path=None, **kw):
        cfg = load_config(config_path)
        return cls(cfg["url"], cfg["token"], **kw)

    # ---------------- files ----------------

    @property
    def cache_path(self):
        return self.state_dir / "cache.json"

    @property
    def outbox_path(self):
        return self.state_dir / "outbox.jsonl"

    def load_cache(self):
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"tasks": {}, "seq": None, "synced_at": None}
        data.setdefault("tasks", {})
        return data

    def save_cache(self, cache):
        _atomic_write(self.cache_path, json.dumps(cache, ensure_ascii=False, sort_keys=True))

    def load_outbox(self):
        """Return (queue, parked, dropped). Lines: {"state": "queued"|"parked"|"dropped", ...}."""
        queue, parked, dropped = [], [], []
        try:
            text = self.outbox_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return queue, parked, dropped
        for line in text.splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            state = rec["state"]
            if state == "queued":
                queue.append(rec["op"])
            elif state == "parked":
                parked.append({"op": rec["op"], "status": rec["status"], "answer": rec.get("answer")})
            elif state == "dropped":
                dropped.append(rec["op"])
        return queue, parked, dropped

    def save_outbox(self, queue, parked, dropped):
        lines = [{"state": "queued", "op": op} for op in queue]
        lines += [{"state": "parked", "op": e["op"], "status": e["status"], "answer": e.get("answer")} for e in parked]
        lines += [{"state": "dropped", "op": op} for op in dropped]
        _atomic_write(self.outbox_path, "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in lines))

    # ---------------- HTTP ----------------

    _SSL_CTX_CACHE = {}  # SSL_CERT_FILE value (None = unset) -> SSLContext; built once per distinct value

    @classmethod
    def _ssl_context(cls):
        key = os.environ.get("SSL_CERT_FILE") or None
        if key in cls._SSL_CTX_CACHE:
            return cls._SSL_CTX_CACHE[key]
        cls._SSL_CTX_CACHE[key] = ctx = cls._build_ssl_context(key)
        return ctx

    @staticmethod
    def _build_ssl_context(env_ca):
        """Verification stays ON: default context plus certifi, a Windows certifi path, or SSL_CERT_FILE."""
        if env_ca:
            return ssl.create_default_context(cafile=env_ca)
        ctx = None
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ca_candidates = [
                Path.home() / "AppData" / "Roaming" / "Python" / f"Python{sys.version_info.major}{sys.version_info.minor}" / "site-packages" / "certifi" / "cacert.pem",
                Path(sys.prefix) / "lib" / "site-packages" / "certifi" / "cacert.pem",
            ]
            for ca in ca_candidates:
                if ca.is_file():
                    try:
                        ctx = ssl.create_default_context(cafile=str(ca))
                        break
                    except Exception:
                        pass
        return ctx

    def request(self, method, path, body=None):
        """One call to /v1<path>. Return (status, parsed JSON or None).

        Raises NetworkError (no answer, 5xx) and Unauthorized (401). Other 4xx return (status, body).
        """
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + self._token,
            "X-Client": f"th/{self.version}",
            "User-Agent": f"taskhub-cli/{self.version}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.url}/v1{path}", data=data, method=method, headers=headers)
        ctx = self._ssl_context() if self.url.lower().startswith("https://") else None
        try:
            handlers = [_NoRedirect]
            if ctx is not None:
                handlers.append(urllib.request.HTTPSHandler(context=ctx))
            with urllib.request.build_opener(*handlers).open(req, timeout=self.timeout) as resp:
                status, hdrs, raw = resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            status, hdrs, raw = e.code, e.headers, e.read()
        except Exception as e:  # URLError, OSError, timeout, http.client errors: no usable answer
            raise NetworkError(str(e)) from e
        self._read_headers(hdrs)
        if status == 401:
            raise Unauthorized(REPAIR_MESSAGE)
        if status >= 500:
            raise NetworkError(f"hub answered {status}")
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = None
        return status, parsed

    def _read_headers(self, hdrs):
        poll = hdrs.get("X-Poll-Seconds")
        if poll is not None:
            try:
                value = int(poll)
                if value > 0:
                    self.poll_seconds = value
            except ValueError:
                pass
        date = hdrs.get("Date")
        if date:
            try:
                hub_time = email.utils.parsedate_to_datetime(date).timestamp()
            except (TypeError, ValueError):
                return
            diff = self.now() - hub_time
            if abs(diff) > SKEW_SECONDS:
                msg = f"clock is off by {round(abs(diff) / 60)} min"
                if msg not in self.warnings:
                    self.warnings.append(msg)

    # ---------------- reads (cache) ----------------

    def tasks(self):
        """Cached tasks plus queued creates (code None = "pending code"). Works offline."""
        cache = self.load_cache()
        out = dict(cache["tasks"])
        queue, _, _ = self.load_outbox()
        for op in queue:
            if op["kind"] == "create" and op["task"] not in out:
                out[op["task"]] = {"id": op["task"], "code": None, "pending": True, **op["fields"]}
        return sorted(out.values(), key=lambda t: t["id"])

    def stale_since(self):
        return self.load_cache().get("synced_at")

    # ---------------- writes (outbox) ----------------

    def _append_op(self, op):
        queue, parked, dropped = self.load_outbox()
        queue.append(op)
        self.save_outbox(queue, parked, dropped)

    def create_task(self, name, **fields):
        """Queue a create op. Return the new task id. Works offline."""
        fields = {"name": name, **fields}
        for key, value in fields.items():
            if key == "body":
                if not isinstance(value, str):
                    raise ValueError("invalid: body")
                continue
            errors = _VAL.validate_field(key, value)
            if errors:
                raise ValueError(f"{errors[0]}: {key}")
        op = {"op_id": self.new_id(), "kind": "create", "task": self.new_id(), "fields": fields,
              "client_at": _iso(self.now()), "schema": SCHEMA}
        self._append_op(op)
        return op["task"]

    def set_field(self, task, field, old, new, online_only=False):
        """Queue a CAS set op. Only OFFLINE_FIELDS are queued, unless online_only=True."""
        if not online_only and field not in _C.OFFLINE_FIELDS:
            raise NeedsNetwork(f"{field}: needs network")
        for value in (old, new):
            errors = _VAL.validate_field(field, value)
            if errors:
                raise ValueError(f"{errors[0]}: {field}")
        op = {"op_id": self.new_id(), "kind": "set", "task": task, "field": field, "old": old, "new": new,
              "client_at": _iso(self.now()), "schema": SCHEMA}
        self._append_op(op)
        return op["op_id"]

    # ---------------- flush ----------------

    def flush(self, confirm_old=None):
        """Send queued ops in order, at most MAX_OPS per request.

        confirm_old(ops) -> "send" | "discard" | None is asked once for ops older than 60 days.
        Without it (or on None) those ops, and later ops on the same task, stay queued.
        Return {"status": "ok"|"offline"|"unauthorized", "message", "sent", "parked", "dropped", "held_old"}.
        """
        queue, parked, dropped = self.load_outbox()
        result = {"status": "ok", "message": "", "sent": 0, "parked": 0, "dropped": 0, "held_old": 0}
        cutoff = self.now() - OLD_OP_SECONDS
        old = [op for op in queue if (_parse_iso(op.get("client_at")) or self.now()) < cutoff]
        decision = None
        if old and confirm_old:
            decision = confirm_old(list(old))
        if decision == "discard":
            gone = {op["op_id"] for op in old}
            queue = [op for op in queue if op["op_id"] not in gone]
            old = []
        elif decision == "send":
            old = []
        old_ids = {op["op_id"] for op in old}
        old_tasks = {op["task"] for op in old}
        self.save_outbox(queue, parked, dropped)
        while True:
            sendable = [op for op in queue if op["op_id"] not in old_ids and op["task"] not in old_tasks]
            batch = _OB.next_batch(sendable, parked, MAX_OPS)
            if not batch:
                break
            try:
                status, body = self.request("POST", "/ops", {"ops": batch})
            except Unauthorized:
                result.update(status="unauthorized", message=REPAIR_MESSAGE)
                break
            except NetworkError as e:
                result.update(status="offline", message=str(e))
                break
            if status != 200 or not isinstance(body, dict):
                raise HubError(status, body)
            answers = {a["op_id"]: a for a in body.get("answers", [])}
            before = len(queue)
            queue, parked, new_dropped = _OB.apply_answers(queue, parked, batch, answers)
            dropped = dropped + new_dropped
            self.save_outbox(queue, parked, dropped)
            result["sent"] += sum(1 for a in answers.values() if a["status"] == "ok")
            result["dropped"] += len(new_dropped)
            if len(queue) == before and not new_dropped:
                break  # the hub answered nothing for this batch; stop instead of looping
        result["parked"] = len(parked)
        result["held_old"] = len(old_ids)
        return result

    # ---------------- sync ----------------

    def sync(self):
        """Initial sync (page /tasks, keep seq, then /changes) or, with a cache, only /changes.

        Return {"status": "ok"|"offline"|"unauthorized", "message", "applied"}. The cache is kept on failure.
        """
        try:
            cache = self.load_cache()
            if cache.get("seq") is None:
                cache = self._initial_sync()
            applied = self._pull_changes(cache)
        except Unauthorized:
            return {"status": "unauthorized", "message": REPAIR_MESSAGE, "applied": 0}
        except NetworkError as e:
            return {"status": "offline", "message": str(e), "applied": 0}
        return {"status": "ok", "message": "", "applied": applied}

    def _initial_sync(self):
        tasks, seq, cursor = {}, None, None
        while True:
            path = f"/tasks?limit={PAGE_LIMIT}" + (f"&cursor={cursor}" if cursor else "")
            status, body = self.request("GET", path)
            if status != 200:
                raise HubError(status, body)
            if seq is None:
                seq = body["seq"]  # highest changes.seq at the start of paging
            for t in body["tasks"]:
                t.pop("body", None)
                tasks[t["id"]] = t
            cursor = body.get("next_cursor")
            if not cursor:
                break
        return {"tasks": tasks, "seq": seq, "synced_at": _iso(self.now())}

    def _pull_changes(self, cache):
        """Read the feed after cache.seq. Re-read each touched task once (idempotent), then save."""
        since = cache["seq"]
        touched = []
        while True:
            status, body = self.request("GET", f"/changes?since={since}&limit={CHANGES_LIMIT}")
            if status != 200:
                raise HubError(status, body)
            rows = body["changes"]
            for row in rows:
                if row.get("entity") == "task" and row["entity_id"] not in touched:
                    touched.append(row["entity_id"])
            if not rows or body["next_since"] <= since:
                break
            since = body["next_since"]
        tasks = cache["tasks"]
        for task_id in touched:
            status, body = self.request("GET", f"/tasks/{task_id}")
            if status == 404:
                tasks.pop(task_id, None)
            elif status == 200:
                t = body["task"]
                t.pop("body", None)
                tasks[t["id"]] = t
            else:
                raise HubError(status, body)
        cache["seq"] = since
        cache["synced_at"] = _iso(self.now())
        self.save_cache(cache)
        return len(touched)
