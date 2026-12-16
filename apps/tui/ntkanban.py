#!/usr/bin/env python3
"""ntkanban: terminal kanban of active tasks, by Section; drag/H/L moves a card (one CAS set op on the hub).

Windows only (the console input loop uses msvcrt). Needs TASKHUB_URL: tasks, sections and colors come from the hub;
moves are CAS ops; the token comes from TASKHUB_TOKEN, TASKHUB_TOKEN_FILE or config.json. No TASKHUB_URL = error."""
import ipaddress, json, os, re, secrets, ssl, sys, textwrap, threading, time, urllib.error, urllib.parse, urllib.request, zlib
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runs_ui  # noqa: E402
import tui  # noqa: E402
import detail_ui  # noqa: E402
import devices_ui  # noqa: E402
import admin_ui  # noqa: E402

# Default section names, used until the hub's GET /v1/sections data is loaded (see apply_sections).
SECTION_NAMES = ["Working", "Pending", "To-Do", "Idea", "Enhancement", "Backlog", "To Learn"]
COLS = [c for c in SECTION_NAMES if c != "Idea"] + ["Idea"]  # Idea stays last: the `i` toggle hides it
FILTERS = ["all", "work", "personal"]  # `p` cycles these; they match the task `profile` field
PRIO_RANK = {"High": 0, "Med": 1, "Low": 2}
SECTION_RANK = ["Working", "To-Do", "Pending", "Enhancement", "Idea"]


NO_BACKEND = "no backend: set TASKHUB_URL (hub address)"


def mode():
    """"api" when TASKHUB_URL is set, else a clear error."""
    if api_mode():
        return "api"
    raise RuntimeError(NO_BACKEND)


def sync():
    return backend().sync() if mode() == "api" else None


def clean(name):
    """'🔴 High' -> 'High'. Leading symbols are stripped so column widths stay predictable."""
    return re.sub(r"^[^\w]+", "", name or "").strip()


def days_to(due, today):
    return (date.fromisoformat(due) - today).days if due else None


def ordered(rows, today):
    """Deck first, then due today or overdue, priority, section, due date, title."""
    def rank(r):
        d = days_to(r["due"], today)
        return (0 if r["deck"] else 1, 0 if d is not None and d <= 0 else 1, PRIO_RANK.get(r["prio"], 3),
                SECTION_RANK.index(r["section"]) if r["section"] in SECTION_RANK else 9, r["due"] or "9999", r["title"].lower())
    return sorted(rows, key=rank)


def due_label(r, today):
    d = days_to(r["due"], today)
    if d is None:
        return ""
    if d < 0:
        return f"overdue {-d}d"
    if d == 0:
        return "today"
    return f"in {d}d" if d <= 6 else date.fromisoformat(r["due"]).strftime("%b %d").replace(" 0", " ")


def synced_age(synced):
    m = int((time.time() - synced) / 60)
    return "just now" if m < 2 else f"{m}m ago" if m < 120 else f"{m // 60}h ago" if m < 2880 else f"{m // 1440}d ago"


VERSION = "0.1.0"
POLL_SECONDS = 20  # ntkanban polls every 20 s while open; the hub may raise it with X-Poll-Seconds
HUB_PAGE = 500
HUB_CHANGES = 1000
REPAIR = "re-pair this device"
HUB_SIZE = {"15min": "15m", "1hr": "1h", "halfday": "half-day"}
HUB_PRIO = {"high": "High", "med": "Med", "low": "Low"}
HUB_STATE_DIR = Path.home() / ".local" / "state" / "taskhub"
HUB_CONFIG = Path.home() / ".config" / "taskhub" / "config.json"
_STATE_HOME = Path(os.environ.get("TASKHUB_STATE_DIR") or HUB_STATE_DIR)  # not the package folder: it may be read-only
ERROR_LOG = _STATE_HOME / "ntkanban-error.log"


def api_mode():
    """TASKHUB_URL set = read from the hub."""
    return bool(os.environ.get("TASKHUB_URL"))


class HubOffline(Exception):
    """The hub did not answer (no connection, timeout, 5xx). The cache stays readable."""


class HubUnauthorized(Exception):
    """The hub answered 401."""


class HubError(Exception):
    """The hub refused a call (4xx). `body` is the parsed reply ({error, message, ...}) when there is one."""
    def __init__(self, msg, body=None):
        super().__init__(msg)
        self.body = body if isinstance(body, dict) else {}


class HubForbidden(HubError):
    """403 forbidden: the token scope may not do this (device admin needs the owner token)."""


class HubConflict(Exception):
    """A move got `conflict`: the task is in another section (or priority) on the hub. str() is the header text."""


def make_ulid(ts_ms, rand=None):
    """26-character ULID: 10 characters of time, 16 of randomness (same as taskhub cli/hubclient.py)."""
    n = (int(ts_ms) << 80) | (secrets.randbits(80) if rand is None else rand)
    return "".join("0123456789ABCDEFGHJKMNPQRSTVWXYZ"[(n >> (5 * i)) & 31] for i in range(25, -1, -1))


def iso_ms(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(t * 1000) % 1000:03d}Z"


def hex_rgb(s):
    m = re.fullmatch(r"#?([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})", s or "")
    return tuple(int(x, 16) for x in m.groups()) if m else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A hub never redirects an API call. Refuse, so the bearer token never goes to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"hub sent a redirect (HTTP {code}); refused")


def check_hub_url(url):
    """Refuse a hub URL that would send the bearer token in clear text: https, or http only on loopback."""
    u = urllib.parse.urlparse(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" and host:
        return
    loopback = host == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if u.scheme == "http" and loopback:
        return
    raise RuntimeError("ntkanban: TASKHUB_URL must use https (http only for localhost, 127.0.0.1 or ::1)")


def ssl_context(env=None):
    """Default TLS context. $SSL_CERT_FILE wins; else certifi's bundle when it is installed; else the system store."""
    cafile = (os.environ if env is None else env).get("SSL_CERT_FILE")
    if not cafile:
        try:
            import certifi
            cafile = certifi.where()
        except ImportError:
            pass
    return ssl.create_default_context(cafile=cafile or None)


def poll_due(now, last, interval):
    """True when a poll is due: `interval` seconds since the last one."""
    return now - last >= interval


class HubBackend:
    """Hub backend: sync() and load() -> (synced, rows).

    Small client of its own so ntkanban runs without the taskhub repo. Cache: initial sync pages GET /tasks
    (status=active) then follows GET /changes?since=<seq>. Sections and colors come from GET /sections."""

    def __init__(self, url, token, state_dir=None, now=time.time, timeout=10, new_id=None):
        self.base = url.rstrip("/") + "/v1"
        self._token = token
        self.cache_path = Path(state_dir or HUB_STATE_DIR) / "ntkanban-cache.json"
        self.now = now
        self.new_id = new_id or (lambda: make_ulid(int(self.now() * 1000)))
        self.timeout = timeout
        self.poll_seconds = POLL_SECONDS
        self.lock = threading.Lock()

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        check_hub_url(env["TASKHUB_URL"])
        token = env.get("TASKHUB_TOKEN", "").strip()
        if not token:
            tf = env.get("TASKHUB_TOKEN_FILE")
            if not tf:
                try:
                    tf = json.loads(HUB_CONFIG.read_text(encoding="utf-8")).get("token_file")
                except (OSError, ValueError):
                    tf = None
            try:
                if tf:
                    tp = Path(tf).expanduser()
                    if os.name == "posix" and tp.stat().st_mode & 0o077:
                        print(f"ntkanban: warning: token file {tp} is readable by other users; run chmod 600", file=sys.stderr)
                    token = tp.read_text(encoding="utf-8").strip()
                else:
                    token = ""
            except OSError:
                token = ""
        if not token:
            raise RuntimeError("no hub token: set TASKHUB_TOKEN or TASKHUB_TOKEN_FILE")
        return cls(env["TASKHUB_URL"], token, env.get("TASKHUB_STATE_DIR"))

    def call(self, path, method="GET", body=None):
        """(status, parsed reply). Raises only HubOffline (network, 5xx, bad JSON) and HubUnauthorized (401).
        The token goes in the Authorization header only; no message here ever holds it."""
        headers = {
            "Authorization": "Bearer " + self._token,
            "User-Agent": f"ntkanban/{VERSION}",
            "X-Client": f"ntkanban/{VERSION}",
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        ctx = ssl_context()
        try:
            with urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ctx)).open(req, timeout=self.timeout) as res:
                status, raw, hdrs = res.status, res.read(), res.headers
        except urllib.error.HTTPError as e:
            status, raw, hdrs = e.code, e.read(), e.headers
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise HubOffline(str(getattr(e, "reason", e))) from None
        self._read_poll(hdrs)
        if status == 401:
            raise HubUnauthorized(REPAIR)
        if status >= 500:
            raise HubOffline(f"hub HTTP {status}")
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            raise HubOffline("bad reply") from None
        return status, body

    def request(self, path, method="GET", body=None):
        status, body = self.call(path, method, body)
        if status == 404:
            return None
        if status == 403 and isinstance(body, dict) and body.get("error") == "read_only":
            raise HubError("hub is read-only", body)
        if status == 403 and isinstance(body, dict) and body.get("error") == "forbidden":
            raise HubForbidden("needs the owner token", body)
        if not 200 <= status < 300:
            msg = body.get("message", "") if isinstance(body, dict) else ""
            raise HubError(f"hub HTTP {status}: {msg}"[:80], body)
        return body

    # ---- task detail (GET /tasks/:id, docs) ----
    @property
    def url(self):
        return self.base[: -len("/v1")]

    def task_detail(self, task_id):
        """{task, docs, runs} (one task + docs index + runs summary), or None when the hub has no such task."""
        return self.request(f"/tasks/{task_id}")

    def get_doc(self, task_id, kind):
        """{kind, rev, text, size, updated, updated_by}, or {"missing": True} when the doc does not exist yet."""
        return self.request(f"/tasks/{task_id}/docs/{kind}") or {"missing": True}

    def put_text(self, task_id, kind, base_rev, text):
        """Save a body (kind "body", PUT /tasks/:id/body) or a doc (PUT /tasks/:id/docs/:kind), CAS on base_rev.
        Returns ("ok", reply) or ("conflict", current) where current holds the hub text and its rev."""
        path = f"/tasks/{task_id}/body" if kind == "body" else f"/tasks/{task_id}/docs/{kind}"
        status, data = self.call(path, "PUT", {"base_rev": base_rev, "text": text})
        d = data if isinstance(data, dict) else {}
        if status == 409 and d.get("error") == "conflict":
            return "conflict", d.get("current") or {}
        if not 200 <= status < 300:
            if status == 403 and d.get("error") == "read_only":
                raise HubError("hub is read-only", d)
            raise HubError(f"not saved: {d.get('error', status)} {d.get('message', '')}".strip()[:80], d)
        return "ok", d

    def start_run(self, task_id):
        """Key `s`: set `delegate` if empty (CAS set op), then POST /tasks/:id/runs with a fresh op_id
        (project default runner, agent and model). Returns the run. A 422 not_ready raises HubError with every reason."""
        c = self._cache()
        t = (c or {}).get("tasks", {}).get(task_id)
        if not t:
            raise HubError("task not in cache: press r")
        if not t.get("delegate"):
            op = {"op_id": self.new_id(), "kind": "set", "task": task_id, "field": "delegate", "old": t.get("delegate"), "new": 1,
                  "client_at": iso_ms(self.now()), "schema": 1}
            res = self.request("/ops", "POST", {"ops": [op]}) or {}
            ans = next((a for a in res.get("answers", []) if a.get("op_id") == op["op_id"]), None)
            if not ans or ans.get("status") != "ok":
                raise HubError(f"delegate not set: {(ans or {}).get('status', 'no answer')}")
            self._patch(task_id, "delegate", 1)
        status, data = self.call(f"/tasks/{task_id}/runs", "POST", {"op_id": self.new_id()})
        d = data if isinstance(data, dict) else {}
        if status == 422 and d.get("error") == "not_ready":
            raise HubError("not ready: " + "; ".join(d.get("reasons") or [d.get("message", "")]), d)
        if not 200 <= status < 300:
            raise HubError(f"run not started: {d.get('error', status)} {d.get('message', '')}".strip()[:80], d)
        return d.get("run") or {}

    # ---- device admin (GET|POST /devices, POST /devices/:id/rotate, DELETE /devices/:id) ----
    def owner_scope(self):
        """True when this token is owner scope, False when not, None when the hub cannot be asked.
        The hub has no who-am-I call; GET /errors is owner only, so its status tells the scope."""
        try:
            status, _ = self.call("/errors?since=0&limit=1")
        except HubOffline:
            return None
        return True if status == 200 else False if status == 403 else None

    def devices(self):
        return (self.request("/devices") or {}).get("devices", [])

    def add_device(self, name, scope):
        """POST /devices {name, scope} -> {id, token}. The token is in this reply only; the caller keeps it in memory."""
        return self.request("/devices", "POST", {"name": name, "scope": scope}) or {}

    def rotate_device(self, device_id):
        r = self.request(f"/devices/{device_id}/rotate", "POST", {})
        if r is None:
            raise HubError("no such active device")
        return r

    def revoke_device(self, device_id):
        if self.request(f"/devices/{device_id}", "DELETE") is None:
            raise HubError("no such device")

    def revoke_self(self):
        self.request("/devices/self", "DELETE")

    # ---- admin records (sections, projects, error feed) ----
    def records(self, kind):
        return (self.request(f"/{kind}") or {}).get(kind, [])

    def archive_record(self, kind, rid):
        if self.request(f"/{kind}/{rid}", "PATCH", {"archived": True}) is None:
            raise HubError(f"no such record {rid}")

    def errors(self, limit=500):
        """The error feed, oldest first (owner only). Pages through `since`; stops after 20 pages."""
        since, rows = 0, []
        for _ in range(20):
            data = self.request(f"/errors?since={since}&limit={limit}") or {}
            page = data.get("errors", [])
            rows += page
            if len(page) < limit or data.get("next_since") is None:
                break
            since = data["next_since"]
        return rows

    def _read_poll(self, hdrs):
        """X-Poll-Seconds sets the interval (never below 20 s). No header = back to 20 s."""
        raw = hdrs.get("X-Poll-Seconds") if hdrs else None
        try:
            self.poll_seconds = max(POLL_SECONDS, int(raw)) if raw is not None else POLL_SECONDS
        except ValueError:
            self.poll_seconds = POLL_SECONDS

    def _cache(self):
        try:
            c = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return c if isinstance(c.get("tasks"), dict) and isinstance(c.get("sections"), list) else None
        except (OSError, ValueError, AttributeError):
            return None

    def _save(self, c):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # task text: owner only on POSIX
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(c, ensure_ascii=False))
        os.replace(tmp, self.cache_path)

    def sync(self):
        with self.lock:
            c = self._cache()
            if c is None:
                c = self._initial()
            else:
                self._pull(c)
            c["synced"] = self.now()
            self._save(c)

    def sync_runs(self):
        with self.lock:
            c = self._cache()
            if c is None:
                return []
            c["runs"] = (self.request("/runs?limit=50") or {}).get("runs", c.get("runs", []))
            rt = c.setdefault("run_tasks", {})
            for r in c["runs"]:
                tid = r.get("task_id")
                if tid and tid not in c["tasks"] and tid not in rt:
                    try:
                        res = self.request(f"/tasks/{tid}")
                        t = res and res.get("task")
                        if t:
                            code = t.get("code")
                            rt[tid] = {"id": tid, "code": f"#{int(code):03d}" if code is not None else "", "title": (t.get("name") or "").strip() or "(untitled)"}
                    except HubError:
                        pass
            self._save(c)
            return c["runs"]

    def load_run_tasks(self):
        c = self._cache()
        return dict((c or {}).get("run_tasks") or {})

    def load_runs(self):
        c = self._cache()
        return list((c or {}).get("runs") or [])

    def run_detail(self, run_id):
        return self.request(f"/runs/{run_id}") or {}

    def run_action(self, run_id, action, body=None):
        return self.request(f"/runs/{run_id}/{action}", "POST", body if body is not None else {})

    def delegate_and_run(self, task_id, runner, agent, model):
        c = self._cache()
        t = (c or {}).get("tasks", {}).get(task_id)
        if not t:
            raise HubError("task not in cache: press r")
        now_iso = iso_ms(self.now())
        ops = [
            {"op_id": self.new_id(), "kind": "set", "task": task_id, "field": "delegate", "old": t.get("delegate"), "new": 1, "client_at": now_iso, "schema": 1},
            {"op_id": self.new_id(), "kind": "set", "task": task_id, "field": "runner", "old": t.get("runner"), "new": runner, "client_at": now_iso, "schema": 1},
            {"op_id": self.new_id(), "kind": "set", "task": task_id, "field": "agent", "old": t.get("agent"), "new": agent, "client_at": now_iso, "schema": 1},
            {"op_id": self.new_id(), "kind": "set", "task": task_id, "field": "model", "old": t.get("model"), "new": model, "client_at": now_iso, "schema": 1},
        ]
        self.request("/ops", "POST", {"ops": ops})
        return self.request(f"/tasks/{task_id}/runs", "POST", {"op_id": self.new_id(), "runner": runner, "agent": agent, "model": model})

    def _initial(self):
        secs = (self.request("/sections") or {}).get("sections", [])
        tasks, seq, cursor = {}, None, None
        while True:
            body = self.request(f"/tasks?status=active&limit={HUB_PAGE}" + (f"&cursor={cursor}" if cursor else ""))
            seq = body["seq"] if seq is None else seq  # the first reply's seq: changes after it are replayed by the feed
            for t in body["tasks"]:
                tasks[t["id"]] = t
            cursor = body.get("next_cursor")
            if not cursor:
                break
        return {"seq": seq, "sections": secs, "tasks": tasks}

    def _pull(self, c):
        since, touched, sec = c["seq"], [], False
        while True:
            body = self.request(f"/changes?since={since}&limit={HUB_CHANGES}")
            for ch in body["changes"]:
                if ch.get("entity") == "task" and ch["entity_id"] not in touched:
                    touched.append(ch["entity_id"])
                elif ch.get("entity") == "section":
                    sec = True
            if not body["changes"] or body["next_since"] <= since:
                break
            since = body["next_since"]
        if sec:
            c["sections"] = (self.request("/sections") or {}).get("sections", c["sections"])
        for tid in touched:
            res = self.request(f"/tasks/{tid}")
            t = res and res.get("task")
            if t and t.get("status") == "active":
                t.pop("body", None)
                c["tasks"][tid] = t
            else:
                c["tasks"].pop(tid, None)
        c["seq"] = since

    @staticmethod
    def section_names(secs, tasks):
        """[(id, name, rgb)] in hub order. Archived sections show only while a task uses them, tagged."""
        used = {t.get("section") for t in tasks}
        out = []
        for s in sorted(secs, key=lambda s: (s.get("order", 0), s["id"])):
            if s.get("archived") and s["id"] not in used:
                continue
            name = clean(s.get("label") or s["id"]) or s["id"]
            out.append((s["id"], name + (" (archived)" if s.get("archived") else ""), hex_rgb(s.get("color"))))
        return out

    def _patch(self, tid, field, value):
        """Write one confirmed field into the cache (keeps `synced`); the next poll sends the real row anyway."""
        with self.lock:
            c = self._cache()
            if c is not None and tid in c["tasks"]:
                c["tasks"][tid][field] = value
                self._save(c)

    def move(self, r, field, target):
        """One CAS set op {field, old, new, op_id}. Online only (no outbox here). Returns on ok.
        Raises HubConflict (hub value differs), HubOffline, HubUnauthorized or HubError."""
        c = self._cache()
        t = c and c["tasks"].get(r["id"])
        if not t:
            raise HubError("task not in cache: press r")
        if field == "section":
            ids = {n: i for i, n, _ in self.section_names(c["sections"], c["tasks"].values())}
            if target not in ids:
                raise HubError(f"unknown section {target}")
            hub_field, new = "section", ids[target]
        else:
            hub_field, new = "priority", (None if target == "None" else target.lower())
        op = {"op_id": self.new_id(), "kind": "set", "task": r["id"], "field": hub_field, "old": t.get(hub_field), "new": new,
              "client_at": iso_ms(self.now()), "schema": 1}
        body = self.request("/ops", "POST", {"ops": [op]})
        ans = next((a for a in (body or {}).get("answers", []) if a.get("op_id") == op["op_id"]), None)
        if ans is None:
            raise HubError("no answer from hub")
        if ans.get("status") == "ok":
            self._patch(r["id"], hub_field, new)
            return
        if ans.get("status") == "conflict":
            cur = (ans.get("result") or {}).get("current")
            code = r.get("code") or r.get("title", "task")
            raise HubConflict(f"conflict: {code} is now in {cur}" if field == "section" else f"conflict: {code} priority is now {cur}")
        res = ans.get("result")
        why = (res.get("message") or res.get("reason") or res.get("error")) if isinstance(res, dict) else res
        raise HubError(f"hub refused: {ans.get('status')}" + (f" ({str(why)[:80]})" if why else ""))

    def load(self):
        """(synced, rows) from the cache; (None, []) when there is none. Offline works: the cache is all it reads.
        Also installs the hub's sections as columns."""
        c = self._cache()
        if c is None:
            return None, []
        names = self.section_names(c["sections"], c["tasks"].values())
        apply_sections([(n, rgb) for _, n, rgb in names])
        by_id = {i: n for i, n, _ in names}
        rows = [hub_row(t, by_id) for t in sorted(c["tasks"].values(), key=lambda t: t["id"])]
        return c["synced"], rows


def hub_row(t, by_id):
    """Hub task -> the row dict the board uses ."""
    code = t.get("code")
    size = t.get("size") or ""
    return {"id": t["id"], "code": f"#{int(code):03d}" if code is not None else "",
            "title": (t.get("name") or "").strip() or "(untitled)", "prio": HUB_PRIO.get(t.get("priority"), ""),
            "section": by_id.get(t.get("section"), ""), "profile": (t.get("profile") or "").lower(),
            "size": HUB_SIZE.get(size, size), "due": (t.get("due") or "")[:10], "deck": bool(t.get("on_deck")),
            "next": (t.get("next_action") or "").strip(), "done": t.get("done_when") or ""}


def apply_sections(secs):
    """Make the hub's [(name, rgb|None)] the board columns: new section = new column + color, no code change. Idea stays last."""
    cols = [n for n, _ in secs if n != "Idea"] + (["Idea"] if any(n == "Idea" for n, _ in secs) else [])
    if not cols:
        return
    COLS[:] = cols
    for n, rgb in secs:
        h = zlib.crc32(n.encode())
        HUE[n] = rgb or HUE.get(n) or POOL[h % len(POOL)]
        SEC_WORD.setdefault(n, n.lower()[:8]); SEC_GLYPH.setdefault(n, GPOOL[(h >> 8) % len(GPOOL)])


_BACKEND = None


def backend():
    global _BACKEND
    if _BACKEND is None:
        _BACKEND = HubBackend.from_env()
    return _BACKEND


_ADMIN = None


def owner_from_config(board, cfg_path=None):
    """Device admin uses the token named by `token_file` in config.json (the owner token). None when
    there is no such file, or when it is the token the board already uses. The token text stays in the object."""
    try:
        cfg = json.loads(Path(cfg_path or HUB_CONFIG).read_text(encoding="utf-8"))
        tok = Path(cfg["token_file"]).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not tok or tok == board._token:
        return None
    return HubBackend(board.url, tok, board.cache_path.parent, now=board.now, timeout=board.timeout)


def admin_backend():
    """Backend for device admin and the Admin screen: the config.json owner token, else the board token."""
    global _ADMIN
    if _ADMIN is None:
        _ADMIN = owner_from_config(backend()) or backend()
    return _ADMIN


def load():
    """(synced, rows) from the hub cache."""
    return backend().load()


E = "\x1b["
fg = lambda r, g, b: f"{E}38;2;{r};{g};{b}m"
bgc = lambda r, g, b: f"{E}48;2;{r};{g};{b}m"
RST, BOLD = E + "0m", E + "1m"
INK, SOFT, FAINT, ACC = fg(226, 228, 233), fg(140, 146, 160), fg(88, 94, 108), fg(244, 184, 96)
ID = fg(224, 180, 76)
PRI = {"High": fg(237, 106, 106), "Med": fg(232, 180, 80), "Low": fg(106, 138, 196)}
WORD = {"High": "high", "Med": "med", "Low": "low"}
GLYPH = {"High": "▲", "Med": "▬", "Low": "▽"}
SEL = bgc(36, 40, 52)
HUE = {"Working": (96, 165, 250), "Pending": (232, 180, 80), "To-Do": (110, 200, 150), "Enhancement": (190, 140, 230), "Idea": (150, 150, 170),
       "High": (237, 106, 106), "Med": (232, 180, 80), "Low": (106, 138, 196), "None": (150, 150, 170),
       "Needs input": (244, 184, 96), "Review": (232, 180, 80), "Running": (96, 165, 250), "Queued": (150, 150, 170), "Ended": (237, 106, 106)}
RAIL, CARD_H = 15, 3


def vis(s):
    return len(re.sub(r"\x1b\[[0-9;]*m", "", s))


def pad(s, w):
    return s + " " * max(0, w - vis(s))


def trunc(s, w):
    return s if len(s) <= w else s[: max(w - 1, 0)] + "…"


BOARDS = ["section", "prio"]  # "agents" (board 3) is added in hub mode only
PCOLS = ["High", "Med", "Low"]
AGENT_COLS = ["Needs input", "Review", "Running", "Queued", "Ended"]
AGENT_STATE = {"needs-input": "Needs input", "review": "Review", "running": "Running", "queued": "Queued"}
SIZE_RANK = {"15m": 0, "1h": 1, "half-day": 2}
STATE = _STATE_HOME / "ntkanban-state.json"


def colof(r, board="section"):
    """Column name a row sits in on a board."""
    return r["section"] if board == "section" else (r["prio"] if r["prio"] in PCOLS else "None")


def prio_key(today):
    def key(r):
        d = days_to(r["due"], today)
        return (d is None, d or 0, SIZE_RANK.get(r["size"], 3), r["title"].lower())
    return key


def agent_col(run):
    """Agents board column of a task's latest run (needs-input, review, running, queued, then ended)."""
    return AGENT_STATE.get((run or {}).get("state"), "Ended")


def bucket(rows, today, prof="all", board="section", runs=None):
    rows = [r for r in rows if prof == "all" or r["profile"] == prof]
    if board == "agents":  # delegated tasks with a run, grouped by the state of their newest run
        latest = {}
        for run in runs or []:  # GET /runs is newest first
            latest.setdefault(run.get("task_id"), run)
        out = {c: [] for c in AGENT_COLS}
        for r in ordered(rows, today):
            if r["id"] in latest:
                out[agent_col(latest[r["id"]])].append(r)
        return out
    if board == "prio":
        out = {c: [] for c in PCOLS}
        for r in sorted(rows, key=prio_key(today)):
            if colof(r, "prio") == "None":
                out.setdefault("None", []).append(r)
            else:
                out[r["prio"]].append(r)
        return out
    out = {c: [] for c in COLS}
    for r in ordered(rows, today):
        if r["section"] in out:
            out[r["section"]].append(r)
    return out


def board_key(cur, key):
    """Board after a key: 1 = Section, 2 = Priority, 3 = Agents. Tab cycles views in main()."""
    return {"1": "section", "2": "prio", "3": "agents"}.get(key, cur)


def load_board(path=None):
    try:
        b = json.loads((path or STATE).read_text(encoding="utf-8")).get("board")
        return b if b in BOARDS + ["agents"] else "section"
    except (OSError, ValueError, AttributeError):
        return "section"


def save_board(board, path=None):
    try:
        p = path or STATE
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"board": board}), encoding="utf-8")
    except OSError:
        pass


def window(n, sel, cap):
    """(start, end) of cards shown: selected stays visible; one line is kept for '↓ N more'."""
    if n <= cap:
        return 0, n
    cap = max((cap * CARD_H - 1) // CARD_H, 1)
    start = max(0, min(sel - cap + 1, n - cap))
    return start, min(start + cap, n)


SEC_WORD = {"Working": "working", "Pending": "pending", "To-Do": "to-do", "Enhancement": "enhance", "Idea": "idea"}
SEC_GLYPH = {"Working": "▶", "Pending": "◷", "To-Do": "☐", "Enhancement": "✦", "Idea": "◇"}
# Sections with no styling above get a colour + glyph from these pools, picked by a hash of the name (stable across runs, unlike random).
POOL = [(240, 128, 128), (244, 164, 96), (226, 208, 110), (150, 210, 120), (96, 200, 190), (120, 190, 240), (160, 150, 240), (230, 140, 200)]
GPOOL = "◈ ▣ ◉ ◆ ▲ ✚ ⬢ ★".split()
for _c in COLS:
    _h = zlib.crc32(_c.encode())
    HUE.setdefault(_c, POOL[_h % len(POOL)]); SEC_WORD.setdefault(_c, _c.lower()[:8]); SEC_GLYPH.setdefault(_c, GPOOL[(_h >> 8) % len(GPOOL)])


def meta(r, w, today, board="section"):
    """Line 2; drops size, then shortens the priority (or, on the Priority board, section) word, until it fits."""
    d = days_to(r["due"], today)
    due = due_label(r, today) if d is not None else ""
    dc = PRI["High"] if d is not None and d < 0 else ACC if d is not None and d <= 1 else SOFT
    due = "tomorrow" if d == 1 else due
    for step in range(4):  # 0 full, 1 glyph, 2 glyph + compact overdue ("-7d"), 3 same with a bare space as separator
        full = step == 0
        sep = FAINT + " · " + RST if step < 3 else " "
        if board == "prio":
            sc = fg(*HUE[r["section"]]) if r["section"] in HUE else FAINT
            parts = [sc + (SEC_WORD.get(r["section"], "-") if full else SEC_GLYPH.get(r["section"], "·")) + RST]
        else:
            parts = [PRI.get(r["prio"], FAINT) + (WORD.get(r["prio"], "-") if full else GLYPH.get(r["prio"], "·")) + RST]
        if r["size"] and full:
            parts.append(FAINT + r["size"] + RST)
        if due:
            parts.append(dc + (f"-{-d}d" if step >= 2 and d < 0 else due) + RST)
        l2 = sep.join(parts)
        if vis(l2) <= w:
            break
    return l2


def card(r, cw, sel, today, board="section", run=None):
    base = SEL if sel else ""
    w = cw - 2
    bar = PRI.get(r["prio"], FAINT) + ("▌" if sel else "▎") + RST
    mark = ACC + "◆ " + RST + base if r["deck"] else ""
    code = r.get("code", "")
    cd = (ID + code + RST + base + " ") if code else ""
    l1 = mark + cd + (BOLD + INK if sel else INK) + trunc(r["title"], w - (2 if r["deck"] else 0) - (len(code) + 1 if code else 0)) + RST + base
    l2 = meta(r, w, today, board).replace(RST, RST + base)
    if run and w >= 18:
        b = runs_ui.run_badge(run).replace(RST, RST + base)
        if vis(l2) + 2 + vis(b) <= w:
            l2 = l2 + base + "  " + b
    return [bar + base + " " + pad(l, w) + RST for l in (l1, l2)]


def column(name, cards, cw, on, sel, room, today, dim=None, board="section", runs_by_task=None):
    cnt = (INK if on else FAINT) + str(len(cards)) + RST
    c = [pad((BOLD + INK if on else SOFT) + name.upper() + RST, cw - vis(cnt)) + cnt,
         (fg(*HUE[name]) if on else FAINT) + "━" * cw + RST, ""]
    if not cards:
        return c + [FAINT + "—" + RST]
    s, e = window(len(cards), sel, room // CARD_H)
    for i in range(s, e):
        r_obj = cards[i]
        cl = card(r_obj, cw, on and i == sel, today, board, (runs_by_task or {}).get(r_obj["id"]))
        if dim and r_obj["id"] == dim:
            cl = [FAINT + re.sub(r"\x1b\[[0-9;]*m", "", x) + RST for x in cl]
        c += cl + [""]
    if e < len(cards):
        c.append(FAINT + f"↓ {len(cards) - e} more" + RST)
    return c


def visible(W, ideas, b=None, board="section"):
    if board in ("prio", "agents"):  # every priority (or run state) column, no rail
        return list(b) if b else PCOLS
    if ideas and W >= 100:
        return COLS
    return COLS[:-1][: max((W - 2 - RAIL - 2) // 9, 1)]  # more sections than fit: the rest wait behind the rail


def wrap(t, w):
    return textwrap.wrap(t, max(w, 10)) or [""]


def find_code(b, vc, digits):
    """(col, row) of the card whose Code is #<digits> in the visible columns, else None."""
    want = f"#{int(digits):03d}"
    for ci, c in enumerate(vc):
        for ri, r in enumerate(b[c]):
            if r.get("code") == want:
                return ci, ri


def editor_command(path, env=None, system=None):
    """(argv, wait): the command that opens `path`. $VISUAL or $EDITOR first (wait=True: it blocks until the editor closes).
    Else the system opener: startfile on Windows (argv None), `open` on macOS, `xdg-open` elsewhere (wait=False)."""
    import shlex
    env = os.environ if env is None else env
    system = system or sys.platform
    ed = env.get("VISUAL") or env.get("EDITOR")
    if ed:
        return [a.strip('"') for a in shlex.split(ed, posix=not system.startswith("win"))] + [str(path)], True
    if system.startswith("win"):
        return None, False
    return ["open" if system == "darwin" else "xdg-open", str(path)], False


def run_editor(path):
    import subprocess
    argv, wait = editor_command(path)
    if argv is None:
        os.startfile(path)
    else:
        subprocess.run(argv, check=True)
    if not wait:  # the opener returns at once: wait for the user to save
        input("Edit and save the file, then press Enter here to continue… ")


def edit_text(text, editor=None):
    """Open text in the editor through a temp file that is gone afterwards. Returns the new text (LF line ends)."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "ntkanban-edit.md"
        f.write_text(text, encoding="utf-8", newline="\n")
        (editor or run_editor)(f)
        return f.read_bytes().decode("utf-8").replace("\r\n", "\n")


def layout(b, row, size, ideas=False, board="section"):
    """Geometry shared by frame() and hit(): visible columns, column width, rail, card windows."""
    W, H = size
    vc = visible(W, ideas, b, board)
    rail = 0 if board in ("prio", "agents") or len(vc) == len(COLS) else RAIL
    cw = max((W - 2 - (rail + 2 if rail else 0) - (len(vc) - 1)) // len(vc), 8)
    wins = {c: window(len(b[c]), row, (H - 7) // CARD_H) if b[c] else (0, 0) for c in vc}
    return dict(vc=vc, cw=cw, rail=rail, wins=wins, ids={c: [x["id"] for x in b[c]] for c in vc}, W=W, H=H)


def hit(lay, x, y):
    """(column name|None, card index|None) under 0-based screen cell (x, y)."""
    vc, cw = lay["vc"], lay["cw"]
    if y < 2 or y >= lay["H"] - 2 or x < 1:
        return None, None
    if lay["rail"] and x >= 1 + len(vc) * (cw + 1):
        return "Idea", None
    i = (x - 1) // (cw + 1)  # a separator cell counts as the left column
    if i >= len(vc):
        return None, None
    c, j = vc[i], y - 2
    if j >= 3 and (j - 3) % 3 < 2:
        s, e = lay["wins"][c]
        if s + (j - 3) // 3 < e:
            return c, s + (j - 3) // 3
    return c, None


def enable_vt():
    """Windows: turn on VT output (ANSI escapes) for the console. No-op elsewhere."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        m = ctypes.c_uint32()
        if k32.GetConsoleMode(h, ctypes.byref(m)):
            k32.SetConsoleMode(h, m.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except (AttributeError, OSError):
        pass


def console_input(enable, orig=None):
    """Windows: turn VT input on (and QuickEdit off), returning the original mode; enable=False restores orig."""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-10)
        if not enable:
            return k32.SetConsoleMode(h, orig) if orig is not None else None
        m = ctypes.c_uint32()
        if not k32.GetConsoleMode(h, ctypes.byref(m)):
            return None
        new = (m.value | 0x0200 | 0x0080) & ~0x0040
        return m.value if k32.SetConsoleMode(h, new) else None
    except Exception:
        return None


MOUSE_ON = "\x1b[?1000h\x1b[?1002h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1002l\x1b[?1000l"
ARROWS = {"A": "k", "B": "j", "C": "l", "D": "h"}
LEGACY = {"K": "h", "M": "l", "H": "k", "P": "j", "I": "PGUP", "Q": "PGDN", "G": "HOME", "O": "END", "\x0f": "BTAB"}
TILDE = {"5": "PGUP", "6": "PGDN", "1": "HOME", "7": "HOME", "4": "END", "8": "END"}  # ESC [ n ~


def parse_input(buf):
    """Tokenise console input -> (events, rest). rest holds an incomplete trailing sequence."""
    ev, i, n = [], 0, len(buf)
    while i < n:
        ch = buf[i]
        if ch in "\x00\xe0":
            if i + 1 >= n:
                break
            if buf[i + 1] in LEGACY:
                ev.append(("key", LEGACY[buf[i + 1]]))
            i += 2
        elif ch != "\x1b":
            ev.append(("key", ch)); i += 1
        elif i + 1 >= n:
            break
        elif buf[i + 1] == "O":  # SS3 arrows
            if i + 2 >= n:
                break
            if buf[i + 2] in ARROWS:
                ev.append(("key", ARROWS[buf[i + 2]]))
            i += 3
        elif buf[i + 1] != "[":
            ev.append(("key", "\x1b")); i += 1
        else:
            j = i + 2
            while j < n and not "@" <= buf[j] <= "~":
                j += 1
            if j >= n:
                break
            params, fin = buf[i + 2:j], buf[j]
            i = j + 1
            if params.startswith("<") and fin in "Mm":
                try:
                    bt, x, y = (int(v) for v in params[1:].split(";"))
                except ValueError:
                    continue
                kind = None
                if bt & 64:
                    kind = "wheel_up" if bt & 1 == 0 else "wheel_down"
                elif bt & 32:
                    kind = "drag" if bt & 3 == 0 else None
                elif fin == "M" and bt & 3 == 0:
                    kind = "down"
                elif fin == "m" or bt & 3 == 3:
                    kind = "up" if bt & 3 in (0, 3) else None
                if kind:
                    ev.append(("mouse", kind, x - 1, y - 1))
            elif fin in ARROWS and params in ("", "1"):
                ev.append(("key", ARROWS[fin]))
            elif fin == "Z" and params in ("", "1;2"):
                ev.append(("key", "BTAB"))
            elif fin in "HF" and params in ("", "1"):
                ev.append(("key", "HOME" if fin == "H" else "END"))
            elif fin == "~" and params in TILDE:
                ev.append(("key", TILDE[params]))
            elif fin in "CD" and params in ("1;2", "2"):
                ev.append(("key", "L" if fin == "C" else "H"))
    return ev, buf[i:]


def drag_step(drag, ev, lay):
    """Drag state machine: (drag, action). Actions: ("click", col, k) | ("move", id, target) | ("cancel",)."""
    _, kind, x, y = ev
    if kind == "down":
        c, kk = hit(lay, x, y)
        if kk is None:
            return None, None
        return dict(src=c, k=kk, id=lay["ids"][c][kk], x0=x, y0=y, x=x, y=y, active=False), None
    if drag is None:
        return None, None
    if kind == "drag":
        d = dict(drag, x=x, y=y)
        d["active"] = drag["active"] or abs(x - drag["x0"]) >= 2 or abs(y - drag["y0"]) >= 1
        return d, None
    if kind == "up":
        if not drag["active"]:
            return None, ("click", drag["src"], drag["k"])
        t = hit(lay, x, y)[0]
        return None, (("move", drag["id"], t) if t and t != drag["src"] else ("cancel",))
    return drag, None


FOOT_STATUS = ("move failed", "not ready", "run not started", "delegate not set", "start failed", "devices need", "admin needs",
               "start run needs", "agents board")
PROF_LABEL = {"all": ("All", "All"), "work": ("Work", "Work"), "personal": ("Personal", "Pers")}


def header(n, prof, board, synced, status, W, runs=None):
    """(header line, clickable spots [(x0, x1, kind, value)]); shrinks in steps until it fits W."""
    age = synced_age(synced) if synced else "never"
    count = INK + str(n) + FAINT + " tasks " + RST
    long_r = FAINT + f"synced {age}  ·  " + RST + count

    def build(lv):
        compact = lv >= 3
        s, spots = " " + ACC + BOLD + ("◆" if compact else "◆ ntkanban") + RST + "  ", []
        bar, sp = tui.view_bar(board, lv >= 2, vis(s))
        s, spots = s + bar, spots + sp
        s += "  " if compact else "    "
        for i, t in enumerate(FILTERS):
            lab = PROF_LABEL[t][compact]
            s += " " if i and compact else "  " if i else ""
            x0 = vis(s)
            s += (bgc(244, 184, 96) + fg(24, 24, 28) + BOLD if t == prof else SOFT) + f" {lab} " + RST
            spots.append((x0, vis(s), "prof", t))
        if runs is not None and lv < 3:
            pill = runs_ui.runs_summary_pill(runs)
            if pill:
                s += "   "
                x0 = vis(s)
                s += pill
                spots.append((x0, vis(s), "view", "runs"))
        return s + ("  " + FAINT + status + RST if status and lv < 2 else ""), spots

    for lv, right in ((0, long_r), (1, count), (2, count), (3, count)):
        left, spots = build(lv)
        if vis(left) + vis(right) <= W:
            break
    else:
        left, right = tui.clip(left, W), ""
    return pad(left, W - vis(right)) + right, spots


def spot_at(spots, x):
    return next(((kd, v) for x0, x1, kd, v in spots if x0 <= x < x1), None)


def frame(b, col, row, prof, synced, status, popup, size, ideas=False, drag=None, board="section", runs=None, modal=None,
          detail=None, dctx=None, overlay=None):
    W, H = size
    today = date.today()
    vc = visible(W, ideas, b, board)
    col = min(col, len(vc) - 1)
    out = [header(sum(map(len, b.values())), prof, board, synced, status, W, runs=runs)[0], ""]
    lay = layout(b, row, size, ideas, board)
    rail, cw = lay["rail"], lay["cw"]
    dragging = bool(drag and drag.get("active"))
    runs_by_task = {}
    for r_ in (runs or []):
        runs_by_task.setdefault(r_.get("task_id"), r_)
    cols = [column(c, b[c], cw, i == col, row, H - 7, today, drag["id"] if dragging else None, board, runs_by_task=runs_by_task) for i, c in enumerate(vc)]
    ra = [FAINT + "IDEAS" + RST + "  " + FAINT + str(len(b["Idea"])) + RST, FAINT + "─" * rail + RST, "",
          FAINT + "collapsed" + RST, SOFT + BOLD + "i" + RST + FAINT + " to open" + RST] if rail else []
    tgt = None
    if dragging:
        gc = hit(lay, drag["x"], drag["y"])[0]
        tgt = gc if gc and gc != drag["src"] else None
        if tgt in vc:
            i = vc.index(tgt)
            cnt = BOLD + INK + "+1" + RST
            cols[i][0] = pad(BOLD + fg(*HUE[tgt]) + tgt.upper() + RST, cw - 2) + cnt
            cols[i][1] = BOLD + fg(*HUE[tgt]) + "━" * cw + RST
        elif tgt == "Idea" and rail:
            ra[0] = ACC + BOLD + "IDEAS" + RST + "  " + BOLD + INK + "+1" + RST
        j = drag["y"] - 2
        if gc in vc and 0 <= j < H - 4:
            i = vc.index(gc)
            title = next((x["title"] for c in b.values() for x in c if x["id"] == drag["id"]), "")
            cols[i] += [""] * (j + 1 - len(cols[i]))
            cols[i][j] = bgc(*HUE[gc]) + fg(24, 24, 28) + BOLD + pad(" ⤓ " + trunc(title, cw - 4), cw) + RST  # solid bar: reads as floating, not card text
    for y in range(H - 4):
        line = " ".join(pad(c[y] if y < len(c) else "", cw) for c in cols)
        out.append(" " + line + ("  " + pad(ra[y] if y < len(ra) else "", rail) if rail else ""))
    kh = lambda key, lab: SOFT + BOLD + key + RST + FAINT + " " + lab + RST
    # Design review: at most 5 hints, `? more` last; the help overlay lists the rest. Narrow panes drop from the middle.
    hints = [kh("h j k l", "move"), kh("⏎", "open")] + ([kh("s", "start run")] if runs is not None else [kh("H L", "move card")])         + [kh("Tab", "view"), tui.MORE]
    n = len(b[vc[col]])
    pos = FAINT + f"{vc[col]} " + INK + str(row + 1 if n else 0) + FAINT + f"/{n} " + RST
    room = W - 2 - vis(pos)
    while len(hints) > 1 and vis("  ".join(hints)) > room:
        hints.pop(len(hints) - 2 if len(hints) > 2 else 0)  # drop middle hints, keep q quit
    if vis("  ".join(hints)) > room:
        pos = ""
    foot = "  ".join(hints)
    if dragging:
        foot = (SOFT + BOLD + "drop" + RST + FAINT + " → " + RST + INK + (tgt or "—") + RST + "   "
                + SOFT + BOLD + "esc" + RST + FAINT + " cancel" + RST)
        if vis(foot) > room:
            foot = foot[:0] + SOFT + BOLD + "esc" + RST + FAINT + " cancel" + RST
    if status.startswith(FOOT_STATUS) and not dragging:  # header drops the status in narrow panes: show failures here
        foot, pos = ACC + trunc(status, W - 2) + RST, ""
    out.append(" " + pad(foot, W - 1 - vis(pos)) + pos)
    while len(out) < H:
        out.insert(-1, " " * W)
    out = out[:H]
    if popup and not modal or overlay:
        if overlay:  # (box, x0, y0, hint row): help, confirm
            box, x0, y0, foot = overlay
        else:
            ctx = dctx or {"runs": runs or [], "codes": {}, "today": today}
            box, x0, y0, foot = detail_ui.render(detail or detail_ui.new(popup), popup, W, H, ctx)
        return tui.emit(tui.compose(out, W, H, box, x0, y0, foot))
    if modal:
        box, bw = runs_ui.render_modal(modal, W, H)
        x0, y0 = (W - bw) // 2, min(3, max(H - len(box), 0))
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", l) for l in out]
        out = [FAINT + l + RST for l in plain]
        for i, t in enumerate(box):
            if y0 + i < len(out):  # keep the dimmed board visible left and right of the box
                p = plain[y0 + i]
                out[y0 + i] = FAINT + pad(p, x0 + bw)[:x0] + RST + t + FAINT + pad(p, x0 + bw)[x0 + bw:] + RST
    return E + "H" + (E + "K\n").join(out) + E + "K"




PRIO_TARGETS = ("High", "Med", "Low", "None")  # valid drop targets on the Priority board
overrides = {}  # key -> (target, t_set, "pending"|"ok"); key = page_id (Section) or page_id|prio; guarded by LOCK
LOCK = threading.Lock()


def okey(pid, field="section"):
    return pid if field == "section" else f"{pid}|{field}"


def fval(field, target):
    """Value stored in a cache row for a column: "None" priority is the empty string."""
    return "" if field == "prio" and target == "None" else target


FILE_FIELD = {"section": "section", "prio": "priority"}  # board field -> hub field


def write_move(r, field, target):
    """Send one move to the hub. Raises on any failure (conflict, offline, refused)."""
    backend().move(r, field, target)


def apply_overrides(rows, ov, synced):
    """Copies of rows with pending/ok section/priority overrides applied; drops 'ok' entries the cache has caught up with."""
    for pid in [p for p, (_, t, st) in ov.items() if st == "ok" and synced > t]:
        del ov[pid]
    out = []
    for r in rows:
        for f, fld in (("section", "section"), ("prio", "prio")):
            k_ = okey(r["id"], f)
            if k_ in ov:
                r = dict(r, **{fld: fval(f, ov[k_][0])})
        out.append(r)
    return out


def request_move(r, target, state, runner=None, field="section"):
    """The one entry point for moving a card (mouse drop and H/L). Optimistic; rolls back on failure."""
    if field not in FILE_FIELD:  # the Agents board groups by run state: nothing to move
        return
    pid, ok = r["id"], okey(r["id"], field)
    with LOCK:
        if target == colof(r, field) or target not in (COLS if field == "section" else PRIO_TARGETS) or (ok in overrides and overrides[ok][2] == "pending"):
            return
        overrides[ok] = (target, time.time(), "pending")
    state["status"] = f"moving {trunc(r['title'], 20)} → {target}"; state["dirty"] = True

    def run():
        try:
            write_move(r, field, target)
            with LOCK:
                overrides[ok] = (target, time.time(), "ok")
            state["status"] = ""
        except Exception as e:
            with LOCK:
                overrides.pop(ok, None)
            state["status"] = (str(e) if isinstance(e, HubConflict) else f"move failed: {e}")[:60]
            try:
                ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
                with ERROR_LOG.open("a", encoding="utf-8") as f:
                    f.write(f"{time.ctime()} move {field} {pid} -> {target}: {e!r}\n")
            except OSError:
                pass
        state["dirty"] = True

    (runner or (lambda f: threading.Thread(target=f, daemon=True).start()))(run)


def kb_move(b, vc, col, row, d, state, field="section"):
    """H/L: move the selected card one visible column left/right. Returns (id, target), or None at the edges / empty column."""
    to = col + d
    if field not in FILE_FIELD:
        state["status"] = "agents board: runs move by state, not by hand"
        return None
    if not 0 <= to < len(vc) or not b[vc[col]]:
        return None
    rec = b[vc[col]][min(row, len(b[vc[col]]) - 1)]
    request_move(rec, vc[to], state, field=field)
    return rec["id"], vc[to]


def follow(b, vc, col, row, pid, target):
    """Selection follows a moved card: (col, row) after the move. Collapsed target column keeps col."""
    if target not in vc:
        return col, row
    c = vc.index(target)
    return c, next((i for i, x in enumerate(b[target]) if x["id"] == pid), 0)


def hub_message(e):
    """Short, token-free text for a hub failure."""
    if isinstance(e, HubOffline):
        return "offline: needs network"
    if isinstance(e, HubUnauthorized):
        return REPAIR
    return str(e)[:70] or e.__class__.__name__


def load_detail_key(be, dst, key):
    """Fill one detail data key ("task" or "doc:<kind>") from the hub; a failure goes to dst["err"]."""
    try:
        if key == "task":
            v = be.task_detail(dst["id"])
            if v is None:
                raise HubError("not on the hub (deleted?)")
        else:
            v = be.get_doc(dst["id"], key[4:])
        dst["data"][key] = v
    except Exception as e:
        dst["err"][key] = hub_message(e)
    finally:
        dst["loading"].discard(key)


def save_edit(be, dst, kind, rev, mine):
    """PUT the edited text (CAS). Returns the status text. On a conflict the text stays in memory (dst["pending"]),
    and the next `e` opens it on top of the hub revision, as when you choose to keep your own text."""
    try:
        res, data = be.put_text(dst["id"], kind, rev, mine)
    except Exception as e:
        dst["pending"][kind] = {"text": mine, "rev": rev}
        return f"not saved: {hub_message(e)}. e opens your text again"[:76]
    if res == "ok":
        detail_ui.saved(dst, kind)
        return f"{kind} saved"
    dst["pending"][kind] = {"text": mine, "rev": data.get("body_rev" if kind == "body" else "rev", rev)}
    return "conflict: changed on the hub. e opens your text on top of it"


def start_overlay(task, size):
    """Confirm popup for `s` (one confirm before the run starts)."""
    code = task.get("code") or trunc(task.get("title", "task"), 20)
    return tui.render_confirm(tui.ACC + tui.BOLD + f"Start a run for {code}?" + tui.RST,
                              "Sets delegate if it is empty. The hub runs the ready check, then queues a run "
                              "with the project default runner, agent and model.", "start", "cancel", *size)


def start_run_status(be, task):
    """Start the run; return the status line. A failed ready check lists its reasons (shown in the footer)."""
    code = task.get("code") or "task"
    try:
        run = be.start_run(task["id"])
        return f"run {runs_ui.short_id(run.get('id'))} {run.get('state', 'queued')} for {code}"
    except HubError as e:
        s = str(e)
        return (s if s.startswith(FOOT_STATUS) else f"start failed: {s}")[:120]
    except Exception as e:
        return f"start failed: {hub_message(e)}"[:120]


def help_overlay(ctx, size):
    box, x0, y0 = tui.render_help(ctx, *size)
    return box, x0, y0, tui.footer([("Esc", "close")], size[0], "")


def screen_lines(s):
    """A rendered screen string (ESC[H line ESC[K ...) back to its lines, so a popup can sit on it."""
    s = s[len(E + "H"):] if s.startswith(E + "H") else s
    lines = s.split(E + "K\n")
    if lines and lines[-1].endswith(E + "K"):
        lines[-1] = lines[-1][: -len(E + "K")]
    return lines


def devices_action(dev, act, H, ui):
    """Run one Devices-screen action. ui: {"admin": backend for device admin, "board": board backend, "write": stdout
    write, "spawn": start a background job, "now_ms", "url", "dirty"}. The minted token goes only into dev["pair"]."""
    a = act[0]
    p = dev.get("pair")
    spawn, now_ms = ui["spawn"], ui["now_ms"]

    def job(fn):
        def _go():
            fn()
            ui["dirty"]()
        spawn(_go)

    if a == "refresh":
        dev["msg"] = "refreshing…"
        load_devices(dev, ui)
    elif a == "close":
        dev["ov"] = None; dev["pair"] = None
    elif a == "close_token":
        name, rot = p.get("dev_name", ""), p.get("rotated")
        devices_ui.clear(p); dev["pair"] = None; dev["ov"] = None
        dev["msg"] = (f"token for {name} rotated" if rot else f"device {name} paired") + ". The token is cleared from the screen."
        load_devices(dev, ui)
    elif a == "mint":
        _, name, scope = act

        def mint():
            try:
                r = ui["admin"]().add_device(name, scope)
                if not r.get("token"):
                    raise HubError("the hub sent no token")
                devices_ui.minted(p, r, name, scope, H)
                load_devices(dev, ui)  # the new device shows in the list behind the popup
            except Exception as e:
                p["stage"] = "form"
                p["err"] = "needs the owner token (token_file in config.json)" if isinstance(e, HubForbidden) else hub_message(e)
        job(mint)
    elif a == "copy":
        text = p.get("token") if act[1] == "token" else ui["url"]()
        if text:
            ui["write"](devices_ui.osc52(text))
        p["note"] = ("Token" if act[1] == "token" else "Hub URL") + " sent to the clipboard (OSC 52). Some terminals ignore it."
    elif a == "check":
        p["note"] = "checking…"

        def check():
            try:
                p["note"] = devices_ui.first_use(ui["admin"]().devices(), p.get("id"), now_ms())
            except Exception as e:
                p["note"] = hub_message(e)
        job(check)
    elif a == "rotate":
        _, did, name, scope = act
        dev["msg"] = f"rotating {name}…"

        def rotate():
            try:
                r = ui["admin"]().rotate_device(did)
                np_ = devices_ui.new_pair()
                devices_ui.minted(np_, r, name, scope, H, rotated=True)
                dev["pair"] = np_; dev["ov"] = "pair"; dev["msg"] = ""
            except Exception as e:
                dev["msg"] = f"rotate failed: {hub_message(e)}"
        job(rotate)
    elif a == "revoke":
        _, did, name = act
        dev["msg"] = f"revoking {name}…"

        def revoke():
            try:
                ui["admin"]().revoke_device(did)
                dev["msg"] = f"device {name} ({did}) revoked"
                load_devices(dev, ui)
            except Exception as e:
                dev["msg"] = f"revoke failed: {hub_message(e)}"
        job(revoke)
    elif a == "revoke_self":
        def revoke_self():
            try:
                ui["board"]().revoke_self()
                dev["msg"] = "this device is revoked. The hub answers 401 from now on."
            except Exception as e:
                dev["msg"] = f"revoke failed: {hub_message(e)}"
        job(revoke_self)
    return act


def admin_message(e):
    return "owner only: the loaded token is not owner scope" if isinstance(e, HubForbidden) else hub_message(e)


def admin_fetch(adm, ui):
    """Start the lazy loads the Admin screen needs (owner probe once, then the selected item's rows)."""
    if "probe" not in adm["loading"] and adm.get("probed") is None:
        adm["loading"].add("probe"); adm["probed"] = False

        def probe():
            adm["owner"] = ui["admin"]().owner_scope()
            adm["probed"] = True
            adm["loading"].discard("probe")
            ui["dirty"]()
        ui["spawn"](probe)
    for n in admin_ui.needs(adm):
        adm["loading"].add(n)

        def _go(n=n):
            admin_ui.load(adm, n, ui["admin"](), admin_message)
            ui["dirty"]()
        ui["spawn"](_go)


def admin_key(adm, k, ui):
    """Admin keys; runs archive in the background. Returns the action (goto, back, help) for the caller."""
    act = admin_ui.confirm_key(adm, k) if adm["ov"] else admin_ui.key(adm, k)
    if act and act[0] == "archive":
        _, kind, rid = act
        adm["msg"] = f"archiving {rid}…"

        def _go():
            try:
                ui["admin"]().archive_record(kind, rid)
                adm["msg"] = f"{kind[:-1]} {rid} archived"
                adm["rows"].pop(kind, None)
            except Exception as e:
                adm["msg"] = f"archive failed: {admin_message(e)}"
            ui["dirty"]()
        ui["spawn"](_go)
    return act


def sync_lines(synced, seq):
    age = synced_age(synced) if synced else "never"
    return [f"Last sync {age}. Cache seq {seq if seq is not None else '-'}.", "ntkanban sends moves at once: no outbox to flush."]


def load_devices(dev, ui):
    """GET /devices plus the owner-scope probe, in the background. Failures become a message, never a crash."""
    def _go():
        try:
            be = ui["admin"]()
            dev["owner"] = be.owner_scope()
            dev["rows"] = be.devices()
            dev["err"] = ""
            if dev["msg"] == "refreshing…":
                dev["msg"] = "refreshed"
        except Exception as e:
            dev["err"] = hub_message(e)
            dev["msg"] = dev["err"] if dev["rows"] is not None else dev["msg"]
        ui["dirty"]()
    ui["spawn"](_go)


def devices_key(dev, k, H, ui):
    """Route a key to the open popup (pair form or token view, confirm) or the Devices list."""
    if dev["ov"] == "pair" and dev["pair"]:
        act = devices_ui.pair_key(dev["pair"], k, H)
    elif dev["ov"]:
        act = devices_ui.confirm_key(dev, k)
    else:
        act = devices_ui.key(dev, k)
    if not act or act[0] in ("redraw", "help", "back"):
        return act
    return devices_action(dev, act, H, ui)


__version__ = "0.1.0"
USAGE = """Terminal kanban client for a self-hosted task hub (Windows only).

Set TASKHUB_URL and a token (TASKHUB_TOKEN, TASKHUB_TOKEN_FILE or ~/.config/taskhub/config.json), then run `ntkanban`.
Press ? inside the board for the keys. NTKANBAN_MOUSE=0 turns mouse input off. See README.md."""


def pre_check(argv):
    """Handle --help and --version before the TUI starts: no msvcrt, no token, no terminal needed. Exits on those flags."""
    if not argv:
        return
    import argparse
    ap = argparse.ArgumentParser(prog="ntkanban", description=USAGE, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"ntkanban {__version__}")
    ap.parse_args(argv)


def main(argv=None):
    pre_check(sys.argv[1:] if argv is None else argv)
    import msvcrt
    mode()  # fail early (no hub URL, no token) before the alternate screen starts
    backend()
    enable_vt()
    sys.stdout.reconfigure(encoding="utf-8")
    w = sys.stdout.write
    mouse = os.environ.get("NTKANBAN_MOUSE") != "0"
    orig = console_input(True) if mouse else None
    w("\x1b[?1049h\x1b[?25l" + (MOUSE_ON if mouse else ""))
    state = {"status": "", "dirty": True}

    def refresh():
        state["status"] = "refreshing…"; state["dirty"] = True
        try:
            sync()
            backend().sync_runs()
            state["status"] = ""
        except Exception as e:
            state["status"] = f"offline ({e})"[:60]
        state["dirty"] = True

    threading.Thread(target=refresh, daemon=True).start()
    col = row = 0; prof = "all"; popup = None; jump = None; last = None; ideas = False; board = load_board()
    screen = "board"; last_screen = "board"; runs_sel = 0; runs_flt = "all"; runs_task_id = None; run_details = {}; modal = None
    buf = ""; esc_t = None; quit_ = False; drag = None
    confirm = None  # board y/n popup: {"kind": "start", "task": row}
    last_poll = time.time()
    detail = None; helpov = None; dev = None; adm = None
    size = (80, 24)

    def hub_url():
        try:
            return admin_backend().url
        except Exception:
            return os.environ.get("TASKHUB_URL", "")

    def _write(s):
        w(s); sys.stdout.flush()

    def _dirty():
        state["dirty"] = True

    ui = {"admin": admin_backend, "board": backend, "write": _write, "now_ms": lambda: int(time.time() * 1000), "url": hub_url,
          "dirty": _dirty, "spawn": lambda f: threading.Thread(target=f, daemon=True).start()}

    def devices_key_(k):
        return devices_key(dev, k, size[1], ui)

    def other_screen(scr, size_):
        W_, H_ = size_
        if scr == "devices":
            return devices_ui.render(dev, W_, H_, ui["now_ms"]()), devices_ui.overlay(dev, W_, H_, hub_url())
        return admin_ui.render(adm, W_, H_), admin_ui.overlay(adm, W_, H_)

    def dctx(rows_, runs_):
        return {"runs": runs_ or [], "codes": {x["id"]: x for x in rows_}, "today": date.today(),
                "status": (detail or {}).get("msg", "")}

    def fetch_task_data(dst):
        for key_ in detail_ui.needs(dst):
            dst["loading"].add(key_)
            def _go(key_=key_):
                load_detail_key(backend(), dst, key_)
                state["dirty"] = True
            threading.Thread(target=_go, daemon=True).start()

    def suspend():
        w((MOUSE_OFF if mouse else "") + "\x1b[?25h\x1b[?1049l"); sys.stdout.flush()
        if orig is not None:
            console_input(False, orig)

    def resume():
        nonlocal orig
        orig = console_input(True) if mouse else None
        w("\x1b[?1049h\x1b[?25l" + (MOUSE_ON if mouse else "") + "\x1b[2J"); sys.stdout.flush()
        state["dirty"] = True

    def do_edit(dst, kind):
        src = detail_ui.edit_source(dst, kind)
        if src is None:
            dst["msg"] = "still loading from the hub; try again"
            return
        text, rev = src
        suspend()
        try:
            mine = edit_text(text)
        except Exception as e:
            mine = None
            dst["msg"] = f"editor failed: {e}"[:70]
        finally:
            resume()
        if mine is None:
            return
        if mine == text and kind not in dst["pending"]:
            dst["msg"] = "no change"
            return
        dst["msg"] = f"saving {kind}…"
        def _go():
            dst["msg"] = save_edit(backend(), dst, kind, rev, mine)
            state["dirty"] = True
        threading.Thread(target=_go, daemon=True).start()

    def fetch_detail(rid):
        if not rid:
            return
        def _go():
            try:
                run_details[rid] = backend().run_detail(rid)
                state["dirty"] = True
            except Exception:
                pass
        threading.Thread(target=_go, daemon=True).start()

    def do_run_action(rid, action, body=None, label=None):
        state["status"] = f"{label or action} {runs_ui.short_id(rid)}…"; state["dirty"] = True
        def _go():
            try:
                backend().run_action(rid, action, body)
                sync()
                backend().sync_runs()
                run_details[rid] = backend().run_detail(rid)
                state["status"] = f"{action} ok"
            except Exception as e:
                state["status"] = f"{action} failed: {e}"[:60]
            state["dirty"] = True
        threading.Thread(target=_go, daemon=True).start()

    def do_delegate(task_obj, runner, agent, model):
        state["status"] = f"queueing {task_obj.get('code', '')}…"; state["dirty"] = True
        def _go():
            try:
                backend().delegate_and_run(task_obj["id"], runner, agent, model)
                sync()
                backend().sync_runs()
                state["status"] = f"queued {task_obj.get('code', '')}"
            except Exception as e:
                state["status"] = f"delegate failed: {e}"[:60]
            state["dirty"] = True
        threading.Thread(target=_go, daemon=True).start()

    def do_start(task_obj):
        state["status"] = f"starting a run for {task_obj.get('code', '')}…"; state["dirty"] = True

        def _go():
            state["status"] = start_run_status(backend(), task_obj)
            try:
                sync(); backend().sync_runs()
            except Exception:
                pass
            state["dirty"] = True
        threading.Thread(target=_go, daemon=True).start()

    def open_runs(runs_list, task_id=None):
        nonlocal screen, runs_sel, runs_flt, runs_task_id, popup
        popup = None
        screen = "runs"
        runs_task_id = task_id
        runs_flt = "task" if (task_id and runs_ui.runs_for_task(runs_list, task_id)) else "all"
        runs_sel = 0
        vis_runs = runs_ui.filter_runs(runs_list, runs_flt, runs_task_id)
        if vis_runs:
            fetch_detail(vis_runs[0].get("id"))
        state["dirty"] = True

    def goto_view(v):
        """Switch to a top-level view (header tab strip, Tab / Shift+Tab). Leaving Devices drops a minted token."""
        nonlocal screen, board, dev, adm, col, row, drag, popup
        if v == (board if screen == "board" else screen):
            return
        if dev is not None:
            devices_ui.clear(dev.get("pair")); dev = None
        adm = None; popup = None; drag = None
        if v in ("section", "prio", "agents"):
            screen = "board"; board = v; save_board(board); col = row = 0
        elif v == "runs":
            open_runs(runs or [], None)
        elif v == "devices":
            dev = devices_ui.new(); screen = "devices"; load_devices(dev, ui)
        elif v == "admin":
            adm = admin_ui.new(); screen = "admin"
        state["dirty"] = True

    def overlay_open():
        return bool(helpov or confirm or modal or popup or (screen == "devices" and dev and dev["ov"]) or (screen == "admin" and adm and adm["ov"]))

    try:
        while not quit_:
            if poll_due(time.time(), last_poll, backend().poll_seconds):  # 20 s while open, or X-Poll-Seconds
                last_poll = time.time()
                threading.Thread(target=refresh, daemon=True).start()
            sz = os.get_terminal_size(); size = (sz.columns - 1, sz.lines)
            synced, rows = load()
            runs = backend().load_runs()
            with LOCK:
                rows = apply_overrides(rows, overrides, synced)
            b = bucket(rows, date.today(), prof, board, runs=runs)
            vc = visible(size[0], ideas, b, board)
            col = min(col, len(vc) - 1); row = max(0, min(row, len(b[vc[col]]) - 1))
            dsig = None  # drag motion floods events: redraw only when the target column or row changes
            if drag and drag["active"]:
                dsig = (hit(layout(b, row, size, ideas, board), drag["x"], drag["y"])[0], drag["y"])
            if popup is None:
                detail = None
            elif detail is None or detail["id"] != popup["id"]:
                detail = detail_ui.new(popup)
            if detail is not None:
                fetch_task_data(detail)
            if screen == "admin" and adm is not None:
                admin_fetch(adm, ui)
                adm["sync"] = sync_lines(synced, (backend()._cache() or {}).get("seq"))
            sig = (size, col, row, prof, popup is not None, modal is not None, screen, runs_sel, runs_flt, runs_task_id, len(runs or []), state["status"], synced, state["dirty"], ideas, dsig, board)
            if sig != last or state["dirty"]:
                if screen != last_screen:
                    w("\x1b[2J\x1b[H")
                    last_screen = screen
                hov = help_overlay(helpov, size) if helpov else None
                if screen == "runs" and not modal:
                    tasks_by_id = {**backend().load_run_tasks(), **{x["id"]: x for x in rows}}
                    s_ = runs_ui.render_runs_screen(runs or [], tasks_by_id, runs_sel, runs_flt, runs_task_id, run_details, state["status"], size)
                    w(tui.emit(tui.compose(screen_lines(s_), size[0], size[1], *hov)) if hov else s_)
                elif screen in ("devices", "admin"):
                    base, ov = other_screen(screen, size)
                    w(tui.emit(tui.compose(base, size[0], size[1], *(hov or ov or ()))))
                else:
                    w(frame(b, col, row, prof, synced, state["status"], popup, size, ideas, drag, board, runs=runs, modal=modal,
                            detail=detail, dctx=dctx(rows, runs), overlay=hov or (start_overlay(confirm["task"], size) if confirm else None)))
                sys.stdout.flush()
                last = sig; state["dirty"] = False
            while msvcrt.kbhit():
                buf += msvcrt.getwch()
            events, buf = parse_input(buf)
            if buf == "\x1b":  # bare Esc vs start of a sequence: wait 30 ms for more input
                esc_t = esc_t or time.time()
                if time.time() - esc_t >= 0.03:
                    events.append(("key", "\x1b")); buf = ""; esc_t = None
            else:
                esc_t = None
            if not events:
                time.sleep(0.02 if buf else 0.05); continue
            for ev in events:
                if ev[0] == "mouse":
                    _, kind, x, y = ev
                    if helpov or confirm:  # click outside the box closes it; the box and its border never do
                        if kind == "down":
                            ov_ = help_overlay(helpov, size) if helpov else start_overlay(confirm["task"], size)
                            if not tui.in_box(*ov_[:3], x, y):
                                helpov = None; confirm = None; state["dirty"] = True
                        continue
                    if popup and not modal:
                        am = detail_ui.mouse(detail, size[0], size[1], kind, x, y)
                        if am and am[0] == "scroll":
                            for _ in range(3):
                                detail_ui.key(detail, "j" if am[1] > 0 else "k", popup, size[0], size[1], dctx(rows, runs))
                        elif am and am[0] == "tab":
                            detail["tab"] = am[1]
                        elif am:
                            popup = None
                        state["dirty"] = True
                        continue
                    if modal:
                        if kind == "down":
                            mbox, mbw = runs_ui.render_modal(modal, size[0], size[1])
                            if not tui.in_box(mbox, (size[0] - mbw) // 2, min(3, max(size[1] - len(mbox), 0)), x, y):
                                modal = None
                                state["dirty"] = True
                        continue
                    if y == 0 and kind == "down" and not overlay_open():  # header: view tabs (every screen), filter pills (board)
                        hs = (header(sum(map(len, b.values())), prof, board, synced, state["status"], size[0], runs=runs)[1] if screen == "board"
                              else tui.header_spots(screen, size[0]))
                        sp = spot_at(hs, x)
                        if sp and sp[0] == "view":
                            goto_view(sp[1])
                        elif sp and sp[0] == "prof" and screen == "board":
                            prof = sp[1]; row = 0
                        continue
                    if screen != "board" or y == 0:
                        continue
                    lay = layout(b, row, size, ideas, board)
                    c, kk = hit(lay, x, y)
                    if kind in ("wheel_up", "wheel_down") and c in vc:
                        if vc.index(c) != col:
                            col = vc.index(c); row = 0
                        row += 1 if kind == "wheel_down" else -1
                    elif kind in ("down", "drag", "up"):
                        drag, act = drag_step(drag, ev, lay)
                        if act and act[0] == "click":
                            ci = vc.index(act[1])
                            if (ci, act[2]) == (col, row):
                                popup = b[act[1]][act[2]]
                            else:
                                col, row = ci, act[2]
                        elif act and act[0] == "move" and board == "agents":
                            state["status"] = "agents board: runs move by state, not by hand"
                        elif act and act[0] == "move":
                            request_move(next(x for x in rows if x["id"] == act[1]), act[2], state, field=board)
                            with LOCK:
                                b = bucket(apply_overrides(rows, overrides, synced), date.today(), prof, board, runs=runs)
                            col, row = follow(b, vc, col, row, act[1], act[2])
                    continue
                k = ev[1]
                if k == "" and drag:
                    drag = None; continue
                if helpov:
                    if k in ("\x1b", "?", "q", "\r"):
                        helpov = None
                    state["dirty"] = True; continue
                if confirm:
                    if k == "y":
                        do_start(confirm["task"]); confirm = None
                    elif k in ("n", "\x1b", "q"):
                        confirm = None
                    state["dirty"] = True; continue
                if k in ("\t", "BTAB") and not overlay_open() and jump is None:
                    goto_view(tui.next_view(board if screen == "board" else screen, 1 if k == "\t" else -1))
                    continue
                if screen == "admin" and not modal:
                    act = admin_key(adm, k, ui)
                    state["dirty"] = True
                    a0 = act[0] if act else None
                    if a0 == "help":
                        helpov = act[1]
                    elif a0 == "back":
                        adm = None; screen = "board"
                    elif a0 == "goto" and act[1] in ("devices", "runs"):
                        goto_view(act[1])
                    elif a0 == "goto" and act[1] == "sync":
                        adm["msg"] = "syncing…"
                        threading.Thread(target=refresh, daemon=True).start()
                    continue
                if screen == "devices" and not modal:
                    act = devices_key_(k)
                    state["dirty"] = True
                    if act and act[0] == "help":
                        helpov = act[1]
                    elif act and act[0] == "back":
                        devices_ui.clear(dev.get("pair")); dev = None; screen = "board"
                    continue
                if modal:
                    if k == "\x1b":
                        modal = None; continue
                    mk = modal["kind"]
                    if mk in ("reject", "answer"):
                        if k == "\r":
                            txt = modal["text"].strip()
                            if mk == "reject" and not txt:
                                continue
                            do_run_action(modal["run_id"], mk, {"reason": txt} if mk == "reject" else {"text": txt})
                            modal = None
                        elif k in ("\x08", "\x7f"):
                            modal["text"] = modal["text"][:-1]
                        elif len(k) == 1 and k >= " ":
                            modal["text"] += k
                        state["dirty"] = True; continue
                    if mk == "delegate":
                        if k in ("h", "l"):
                            d_ = -1 if k == "h" else 1
                            modal["runner_idx"] = (modal["runner_idx"] + d_) % len(runs_ui.RUNNERS)
                        elif k == "m":
                            modal["model_idx"] = (modal["model_idx"] + 1) % len(runs_ui.MODELS)
                        elif k == "\r":
                            runner, agent = runs_ui.RUNNERS[modal["runner_idx"]]
                            model = runs_ui.MODELS[modal["model_idx"]]
                            do_delegate(modal["task"], runner, agent, model)
                            modal = None
                        state["dirty"] = True; continue
                if popup:
                    detail["msg"] = ""
                    act = detail_ui.key(detail, k, popup, size[0], size[1], dctx(rows, runs))
                    state["dirty"] = True
                    a0 = act[0] if act else None
                    if a0 == "close":
                        popup = None
                    elif a0 == "runs":
                        open_runs(runs or [], popup["id"])
                    elif a0 == "delegate":
                        modal = {"kind": "delegate", "task": popup, "runner_idx": 0, "model_idx": 0}; popup = None
                    elif a0 == "accept":
                        tr = act[1]
                        if tr and tr.get("state") == "review":
                            do_run_action(tr["id"], "accept"); popup = None
                        else:
                            detail["msg"] = "a accepts a run in review; this run is not"
                    elif a0 == "answer":
                        tr = act[1]
                        if tr and tr.get("state") == "needs-input":
                            modal = {"kind": "answer", "run_id": tr["id"], "text": ""}; popup = None
                        else:
                            detail["msg"] = "w answers a run that needs input; this run does not"
                    elif a0 == "edit":
                        do_edit(detail, act[1])
                    elif a0 == "help":
                        helpov = act[1]
                    elif a0 == "start":
                        confirm = {"kind": "start", "task": popup}; popup = None
                    continue
                if screen == "runs":
                    vis_runs = runs_ui.filter_runs(runs or [], runs_flt, runs_task_id)
                    sel_run = vis_runs[runs_sel] if vis_runs and 0 <= runs_sel < len(vis_runs) else None
                    if k == "?":
                        helpov = "runs"; state["dirty"] = True; continue
                    if k == "\x1b":
                        screen = "board"; state["dirty"] = True; continue
                    if k in ("q", "\x03"):
                        quit_ = True; break
                    if k == "j" and vis_runs:
                        runs_sel = min(runs_sel + 1, len(vis_runs) - 1)
                        fetch_detail(vis_runs[runs_sel].get("id"))
                    elif k == "k" and vis_runs:
                        runs_sel = max(runs_sel - 1, 0)
                        fetch_detail(vis_runs[runs_sel].get("id"))
                    elif k == "f":
                        order = (["all", "task", "review", "active", "needs-input"] if runs_task_id else ["all", "review", "active", "needs-input"])
                        runs_flt = order[(order.index(runs_flt) + 1) % len(order)] if runs_flt in order else "all"
                        runs_sel = 0
                        nr = runs_ui.filter_runs(runs or [], runs_flt, runs_task_id)
                        if nr:
                            fetch_detail(nr[0].get("id"))
                    elif sel_run:
                        st = sel_run.get("state")
                        if k == "a" and st == "review":
                            do_run_action(sel_run["id"], "accept")
                        elif k == "x" and st == "review":
                            modal = {"kind": "reject", "run_id": sel_run["id"], "text": ""}
                        elif k == "w" and st == "needs-input":
                            modal = {"kind": "answer", "run_id": sel_run["id"], "text": ""}
                        elif k == "r" and st == "failed":
                            do_run_action(sel_run["id"], "retry")
                        elif k == "c" and st in ("queued", "running"):
                            do_run_action(sel_run["id"], "cancel")
                    state["dirty"] = True; continue
                if state["status"].startswith(FOOT_STATUS[5:]):  # one-key hints ("needs the hub") clear on the next key
                    state["status"] = ""
                if jump is not None:  # "#" + digits + Enter jumps to that task's card
                    if k.isdigit(): jump += k; state["status"] = "# " + jump
                    else:
                        if k == "\r" and jump:
                            found = find_code(b, vc, jump)
                            if found: col, row = found; state["status"] = ""
                            else: state["status"] = f"no such task #{int(jump):03d}"
                        else: state["status"] = ""
                        jump = None
                    state["dirty"] = True; continue
                if k == "#": jump = ""; state["status"] = "# "; state["dirty"] = True; continue
                if k in ("q", "\x03"): quit_ = True; break
                elif k == "h": col = max(col - 1, 0); row = 0
                elif k == "l": col = min(col + 1, len(vc) - 1); row = 0
                elif k == "j": row += 1
                elif k == "k": row -= 1
                elif k == "p": prof = FILTERS[(FILTERS.index(prof) + 1) % 3]; row = 0
                elif k in ("1", "2", "3"):
                    nb = board_key(board, k)
                    if nb != board:
                        board = nb; save_board(board); col = row = 0; drag = None
                elif k == "i" and board == "section": ideas = not ideas; col = min(col, len(visible(size[0], ideas)) - 1); row = 0
                elif k in ("H", "L") and (mv := kb_move(b, vc, col, row, -1 if k == "H" else 1, state, board)):
                    with LOCK:
                        b = bucket(apply_overrides(rows, overrides, synced), date.today(), prof, board, runs=runs)
                    col, row = follow(b, vc, col, row, *mv)
                elif k == "d" and b[vc[col]]: modal = {"kind": "delegate", "task": b[vc[col]][row], "runner_idx": 0, "model_idx": 0}
                elif k == "r": threading.Thread(target=refresh, daemon=True).start()
                elif k == "\r" and b[vc[col]]: popup = b[vc[col]][row]
                elif k == "?": helpov = "board"
                elif k == "s":
                    if b[vc[col]]:
                        confirm = {"kind": "start", "task": b[vc[col]][row]}
                elif k == ",":
                    adm = admin_ui.new(); screen = "admin"
                elif k == "D":
                    dev = devices_ui.new(); screen = "devices"; load_devices(dev, ui)
                state["dirty"] = True
    except KeyboardInterrupt:
        pass
    finally:
        w((MOUSE_OFF if mouse else "") + "\x1b[?25h\x1b[?1049l"); sys.stdout.flush()
        if orig is not None:
            console_input(False, orig)


if __name__ == "__main__":
    main()
