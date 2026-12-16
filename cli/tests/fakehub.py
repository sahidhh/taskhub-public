"""Deterministic fake hub for client tests. http.server in a thread, in memory, no randomness.

Routes (see the hub routes): POST /v1/ops, GET /v1/tasks, GET /v1/tasks/:id, GET /v1/changes.
Op answers follow schema/vectors/ops.json: set ok/conflict {current, rev}; create ok {id, code}.
Test knobs: token, fail_status (answer every request with that status), extra_headers, on_list_page(page_no),
requests (log of (method, path, body, headers)), ops_batches (list of op_id lists, one per POST /ops).
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_OPS = 40  # schema/limits.json ops_per_request; test_hubclient checks it matches
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def seq_id(n):
    """Rising, valid ULID for the integer n (no clock, no randomness)."""
    out = ""
    for _ in range(16):
        out = CROCKFORD[n & 31] + out
        n >>= 5
    return "01" + "0" * 8 + out


class IdSource:
    """Client id_factory: seq_id(start), seq_id(start + 1), ..."""

    def __init__(self, start=1000):
        self.n = start

    def __call__(self):
        self.n += 1
        return seq_id(self.n)


class FakeHub:
    def __init__(self, token="test-token-not-real"):
        self.token = token
        self.tasks = {}
        self.changes = []
        self.receipts = {}
        self.next_code = 1
        self.fail_status = None
        self.extra_headers = {}
        self.on_list_page = None
        self.requests = []
        self.ops_batches = []
        self.notes_applied = 0
        self.sections = {}  # admin routes (records, devices, docs, errors)
        self.projects = {}
        self.devices = {}
        self.docs = {}  # (task_id, kind) -> {"rev", "text"}
        self.errors = []
        self.next_device = 1
        self.runs = {}  # run routes
        self.run_events = []  # (run_id, kind, text, epoch)
        self.run_tokens = {}  # fake run token -> {"run_id", "epoch"}
        self.ready_reasons = {}  # task_id -> list of reason codes (start and column move answer 422 not_ready)
        self.scope = "owner"  # scope the fake applies to model overrides (device/web: 403)
        self.bearer = None
        self.next_run = 1
        self.bundle_puts = []
        self.bundles = {}  # task_id -> {rev, layout, files:[{name,text}]}; tests may seed hostile names
        self.bundle_reject = None  # list of problems: the PUT answers 422 rejected with current.problems
        self.lock = threading.Lock()
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in hub.extra_headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                with hub.lock:
                    hub.requests.append((method, self.path, body, dict(self.headers)))
                    if hub.fail_status:
                        return self._send(hub.fail_status, {"error": "unauthorized", "message": "x"})
                    bearer = (self.headers.get("Authorization") or "")[len("Bearer "):]
                    hub.bearer = bearer
                    if bearer != hub.token and bearer not in hub.run_tokens:
                        return self._send(401, {"error": "unauthorized", "message": "bad token"})
                    url = urlparse(self.path)
                    q = {k: v[0] for k, v in parse_qs(url.query).items()}
                    status, obj = hub.route(method, url.path, q, body)
                    self._send(status, obj)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

            def do_PATCH(self):
                self._handle("PATCH")

            def do_DELETE(self):
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.list_pages = 0

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    # ---------------- state helpers (tests call these directly) ----------------

    @property
    def seq(self):
        return len(self.changes)

    def _log(self, task_id, field, old, new):
        self.changes.append({"seq": len(self.changes) + 1, "entity": "task", "entity_id": task_id, "field": field,
                             "old": old, "new": new, "actor": "fake", "op_id": None, "client_at": None, "at": "x"})

    def add_task(self, task_id, name, **fields):
        t = {"id": task_id, "code": self.next_code, "name": name, "status": "active", "section": "working", "priority": "med", "due": None,
             "rev": 1, "body_rev": 1, "body": "secret body text", **fields}
        self.next_code += 1
        self.tasks[task_id] = t
        self._log(task_id, "create", None, name)
        return t

    def change_task(self, task_id, field, value):
        t = self.tasks[task_id]
        self._log(task_id, field, t.get(field), value)
        t[field] = value
        t["rev"] += 1

    def delete_task(self, task_id):
        del self.tasks[task_id]
        self._log(task_id, "deleted_at", None, "x")

    # ---------------- routes ----------------

    def route(self, method, path, q, body):
        admin = self._admin(method, path, q, body)
        if admin is not None:
            return admin
        runs = self._runs(method, path, q, body)
        if runs is not None:
            return runs
        if method == "PUT" and path.endswith("/plan-bundle") and path.startswith("/v1/tasks/"):
            return self._put_bundle(path[len("/v1/tasks/"):-len("/plan-bundle")], body)
        if path.startswith("/v1/tasks/") and path.endswith("/plan-bundle") and method in ("GET", "DELETE"):
            return self._bundle_rw(method, path[len("/v1/tasks/"):-len("/plan-bundle")], q)
        if method == "POST" and path == "/v1/ops":
            return self._ops(body)
        if method == "GET" and path == "/v1/tasks":
            return self._list(q)
        if method == "GET" and path.startswith("/v1/tasks/"):
            t = self.tasks.get(path[len("/v1/tasks/"):])
            if t is None:
                return 404, {"error": "not_found", "message": "no such task"}
            return 200, {"task": dict(t), "docs": [], "runs": []}
        if method == "PUT" and path.endswith("/body") and path.startswith("/v1/tasks/"):
            return self._put_body(path[len("/v1/tasks/"):-len("/body")], body)
        if method == "POST" and path.endswith("/notes") and path.startswith("/v1/tasks/"):
            return self._note(path[len("/v1/tasks/"):-len("/notes")], body)
        if method == "GET" and path == "/v1/changes":
            since, limit = int(q.get("since", 0)), int(q.get("limit", 200))
            rows = [c for c in self.changes if c["seq"] > since][:limit]
            return 200, {"changes": rows, "next_since": rows[-1]["seq"] if rows else since}
        return 404, {"error": "not_found", "message": "no route"}

    def _put_bundle(self, task_id, body):
        """Plan bundle push (hub plan-bundle.ts, thin): CAS on base_rev (409 when not current), rev = base_rev + 1; steps read from `- S<n> - title` lines of PLAN.md."""
        if task_id not in self.tasks:
            return 404, {"error": "not_found", "message": "no such task"}
        self.bundle_puts.append(body)
        if self.bundle_reject:
            return 422, {"error": "rejected", "message": "The bundle is not valid.", "current": {"problems": self.bundle_reject}}
        if body["base_rev"] != (self.bundles.get(task_id) or {}).get("rev", 0):
            return 409, {"error": "conflict", "message": "base_rev is not current."}
        self.bundles[task_id] = {"rev": body["base_rev"] + 1, "layout": body["layout"], "files": [dict(f) for f in body["files"]]}
        plan = next((f["text"] for f in body["files"] if f["name"] == "PLAN.md"), "")
        steps = [{"n": int(m.group(1)), "title": m.group(2).strip(), "files": [], "gate": None, "model": None, "requirements": []}
                 for m in re.finditer(r"^- S(\d+) - (.+?)(?: \(.*\))?$", plan, re.M)]
        return 200, {"rev": body["base_rev"] + 1, "layout": body["layout"], "spec_path": body.get("spec_path"), "total_bytes": 0, "sha256": "0" * 64,
                     "steps": steps}

    def _bundle_rw(self, method, task_id, q):
        """GET (optional `rev`: not the current rev = 404) and DELETE (active run = 409) of the plan bundle, as the hub does."""
        b = self.bundles.get(task_id)
        if task_id not in self.tasks or b is None or (method == "GET" and q.get("rev") not in (None, str(b["rev"]))):
            return 404, {"error": "not_found", "message": "No such plan bundle."}
        if method == "GET":
            files = [{"name": f["name"], "text": f["text"], "size": len(f["text"].encode("utf-8"))} for f in b["files"]]
            return 200, {"rev": b["rev"], "layout": b["layout"], "spec_path": None, "sha256": "0" * 64, "steps": [], "files": files,
                         "pushed_at": "2026-01-01T00:00:00Z", "pushed_by": "dev"}
        if any(r["task_id"] == task_id and r["state"] in ("queued", "running", "needs-input", "review") for r in self.runs.values()):
            return 409, {"error": "conflict", "message": "The task has an active run."}
        del self.bundles[task_id]
        return 200, {"deleted": True}

    def _put_body(self, task_id, body):
        """CAS on body_rev as hub/src/routes/body.ts: 200 {body_rev, rev} or 409 with current {text, body_rev}."""
        t = self.tasks.get(task_id)
        if t is None:
            return 404, {"error": "not_found", "message": "no such task"}
        if body["base_rev"] != t["body_rev"]:
            return 409, {"error": "conflict", "message": "body_rev is not current",
                         "current": {"text": t["body"], "body_rev": t["body_rev"]}}
        self.change_task(task_id, "body", body["text"])
        t["body_rev"] += 1
        return 200, {"body_rev": t["body_rev"], "rev": t["rev"]}

    def _note(self, task_id, body):
        """Append once per op_id (receipt), as hub notes: blank line between, one newline at the end."""
        key = "note:" + body["op_id"]
        if key in self.receipts:
            return self.receipts[key]
        t = self.tasks.get(task_id)
        if t is None:
            return 404, {"error": "not_found", "message": "no such task"}
        text = body["text"]
        cur = t["body"]
        new = text + "\n" if not cur.strip(" \t\r\n") else cur.rstrip("\n") + "\n\n" + text + "\n"
        self.change_task(task_id, "note", text)
        t["body"] = new
        t["body_rev"] += 1
        self.notes_applied += 1
        self.receipts[key] = (200, {"body_rev": t["body_rev"], "rev": t["rev"]})
        return self.receipts[key]

    def _list(self, q):
        self.list_pages += 1
        limit = int(q.get("limit", 200))
        cursor = q.get("cursor")
        after, seq = (cursor.split(":")[0], int(cursor.split(":")[1])) if cursor else ("", self.seq)
        ids = sorted(i for i in self.tasks if i > after)
        page = ids[:limit]
        tasks = [{k: v for k, v in self.tasks[i].items() if k != "body"} for i in page]
        nxt = f"{page[-1]}:{seq}" if len(ids) > limit else None
        page_no = self.list_pages
        if self.on_list_page:
            self.on_list_page(page_no)
        return 200, {"tasks": tasks, "next_cursor": nxt, "seq": seq}

    def _ops(self, body):
        ops = body["ops"]
        self.ops_batches.append([o["op_id"] for o in ops])
        if len(ops) > MAX_OPS:
            return 413, {"error": "too_large", "message": f"max {MAX_OPS} ops"}
        answers = []
        for op in ops:
            if op["op_id"] in self.receipts:
                answers.append(self.receipts[op["op_id"]])
                continue
            if op["kind"] == "create":
                if op["task"] in self.tasks:
                    t = self.tasks[op["task"]]
                else:
                    t = self.add_task(op["task"], **op["fields"])
                ans = {"op_id": op["op_id"], "status": "ok", "result": {"id": t["id"], "code": t["code"]}}
            else:
                t = self.tasks.get(op["task"])
                if t is None:
                    ans = {"op_id": op["op_id"], "status": "rejected:deleted", "result": None}
                elif t.get(op["field"]) != op["old"]:
                    ans = {"op_id": op["op_id"], "status": "conflict",
                           "result": {"current": t.get(op["field"]), "rev": t["rev"]}}
                else:
                    self.change_task(op["task"], op["field"], op["new"])
                    ans = {"op_id": op["op_id"], "status": "ok", "result": {"current": op["new"], "rev": t["rev"]}}
            self.receipts[op["op_id"]] = ans
            answers.append(ans)
        return 200, {"answers": answers}


    # ---------------- admin routes ----------------

    SECTION_FIELDS = ("label", "icon", "color", "order", "description", "archived")
    PROJECT_FIELDS = ("label", "repo", "plan_dir", "default_runner", "runner_config", "checks", "limits", "auto_accept",
                      "icon", "color", "order", "archived")

    def add_error(self, source, kind, message, at=1_800_000_000_000):
        self.errors.append({"seq": len(self.errors) + 1, "source": source, "kind": kind, "message": message,
                            "context": None, "at": at, "acked_at": None})

    def add_device(self, dev_id, name, scope, last_seen=None, revoked_at=None):
        self.devices[dev_id] = {"id": dev_id, "name": name, "scope": scope, "created": 1, "last_seen": last_seen,
                                "client_version": None, "revoked_at": revoked_at}

    def _admin(self, method, path, q, body):
        """Return (status, obj) for a route, or None when the path is not one of them."""
        for name, store, fields, required in (("sections", self.sections, self.SECTION_FIELDS, ("label", "icon", "color")),
                                              ("projects", self.projects, self.PROJECT_FIELDS, ("label",))):
            base = f"/v1/{name}"
            if method == "GET" and path == base:
                rows = sorted(store.values(), key=lambda r: (r["order"], r["id"]))
                return 200, {name: [dict(r) for r in rows]}
            if method == "POST" and path == base:
                bad = [k for k in body if k != "id" and k not in fields]
                miss = [k for k in required if k not in body]
                if bad or miss or not body.get("id"):
                    return 400, {"error": "rejected", "message": (bad or miss or ["id"])[0] + ": bad"}
                if body["id"] in store:
                    return 409, {"error": "conflict", "message": "exists", "current": store[body["id"]]}
                row = {"order": len(store) + 1, "archived": False, **body, "rev": 1}
                store[body["id"]] = row
                return 201, dict(row)
            if method == "PATCH" and path.startswith(base + "/"):
                row = store.get(path[len(base) + 1:])
                if row is None:
                    return 404, {"error": "not_found", "message": "no such record"}
                bad = [k for k in body if k not in fields]
                if bad or not body:
                    return 400, {"error": "rejected", "message": (bad or ["x"])[0] + ": unknown or read-only field"}
                row.update(body)
                row["rev"] += 1
                return 200, dict(row)
        if path == "/v1/devices" and method == "GET":
            return 200, {"devices": [dict(d) for d in self.devices.values()]}
        if path == "/v1/devices" and method == "POST":
            if not body.get("name") or not body.get("scope"):
                return 400, {"error": "rejected", "message": "name and scope are required"}
            dev_id = "d_%012d" % self.next_device
            self.next_device += 1
            self.add_device(dev_id, body["name"], body["scope"])
            return 201, {"id": dev_id, "token": "fake-new-token-%d" % self.next_device}
        if path.startswith("/v1/devices/"):
            rest = path[len("/v1/devices/"):]
            if method == "POST" and rest.endswith("/rotate"):
                d = self.devices.get(rest[:-len("/rotate")])
                if d is None or d["revoked_at"]:
                    return 404, {"error": "not_found", "message": "No such active device."}
                self.next_device += 1
                return 200, {"id": d["id"], "token": "fake-rotated-token-%d" % self.next_device}
            if method == "DELETE":
                d = self.devices.get(rest)
                if d is None:
                    return 404, {"error": "not_found", "message": "No such device."}
                d["revoked_at"] = d["revoked_at"] or 1_800_000_000_000
                return 200, {"ok": True, "id": rest}
        if path.startswith("/v1/tasks/") and "/docs/" in path:
            task_id, kind = path[len("/v1/tasks/"):].split("/docs/", 1)
            if task_id not in self.tasks:
                return 404, {"error": "not_found", "message": "No such task."}
            doc = self.docs.get((task_id, kind))
            if method == "GET":
                if doc is None:
                    return 404, {"error": "not_found", "message": "No such doc."}
                return 200, {"kind": kind, **doc}
            if method == "PUT":
                cur = doc["rev"] if doc else 0
                if body["base_rev"] != cur:
                    return 409, {"error": "conflict", "message": "base_rev is not current.",
                                 "current": {"text": doc["text"] if doc else "", "rev": cur}}
                self.docs[(task_id, kind)] = {"rev": cur + 1, "text": body["text"]}
                return 200, {"rev": cur + 1, "size": len(body["text"])}
        if method == "GET" and path == "/v1/errors":
            since, limit = int(q.get("since", 0)), int(q.get("limit", 100))
            rows = [e for e in self.errors if e["seq"] > since][:limit]
            return 200, {"errors": rows, "next_since": rows[-1]["seq"] if rows else since}
        if method == "POST" and path == "/v1/errors/ack":
            n = 0
            for e in self.errors:
                if e["seq"] <= body["upto_seq"] and not e["acked_at"]:
                    e["acked_at"] = 1_800_000_000_000
                    n += 1
            return 200, {"acked": n}
        return None

    # ---------------- run routes ----------------

    ACTIVE = ("queued", "running", "needs-input", "review")

    def add_run(self, task_id, state="queued", **fields):
        """Seed a run. Ids rise (seq_id(5000 + n)), so the last 6 characters differ."""
        run_id = seq_id(5000 + self.next_run)
        self.next_run += 1
        r = {"id": run_id, "task_id": task_id, "state": state, "result": None, "runner": "claude", "agent": None, "model": None,
             "project": None, "attempt": 1, "epoch": 1, "run_at": None, "reason": None, "branch": None, "pr_url": None, **fields}
        self.runs[run_id] = r
        return r

    def _not_ready(self, task_id):
        reasons = self.ready_reasons.get(task_id)
        if not reasons:
            return None
        return 422, {"error": "not_ready", "message": "Ready check failed: " + ", ".join(reasons) + ".",
                     "reasons": list(reasons), "queued_reason": None}

    def _runs(self, method, path, q, body):
        """Return (status, obj) for a route, or None. Shapes follow hub/src/routes/runs-start, run-human, run-agent, run-read."""
        if method == "GET" and path == "/v1/runs":
            rows = sorted(self.runs.values(), key=lambda r: r["id"], reverse=True)
            if q.get("state"):
                if q["state"] not in ("queued", "running", "needs-input", "review", "done", "failed", "rejected", "cancelled"):
                    return 422, {"error": "rejected", "message": "state must be one of: queued, running, ..."}
                rows = [r for r in rows if r["state"] == q["state"]]
            if q.get("cursor"):
                rows = [r for r in rows if r["id"] < q["cursor"]]
            limit = int(q.get("limit", 50))
            page = rows[:limit]
            return 200, {"runs": [dict(r) for r in page], "next_cursor": page[-1]["id"] if len(rows) > limit else None}
        if method == "POST" and path.startswith("/v1/tasks/") and path.endswith("/column"):
            task_id = path[len("/v1/tasks/"):-len("/column")]
            t = self.tasks.get(task_id)
            if t is None:
                return 404, {"error": "not_found", "message": "No such task."}
            to = (body or {}).get("to")
            if to == "ready":
                nr = self._not_ready(task_id)
                if nr:
                    return nr
            elif to in ("run", "review", "done"):
                return 422, {"error": "rejected", "message": f"The hub moves a task into {to}; a client may not."}
            if not t.get("delegate"):
                return 422, {"error": "rejected", "message": "A plain task has no column. Set delegate first."}
            if t.get("column") != to:
                self.change_task(task_id, "column", to)
            return 200, {"column": to, "rev": t["rev"]}
        if method == "POST" and path.startswith("/v1/tasks/") and path.endswith("/runs"):
            task_id = path[len("/v1/tasks/"):-len("/runs")]
            if task_id not in self.tasks:
                return 404, {"error": "not_found", "message": "No such task."}
            for r in self.runs.values():
                if r.get("op_id") == body["op_id"]:
                    return 200, {"run": dict(r)}
            if self.scope != "owner" and body.get("model"):
                return 403, {"error": "forbidden", "message": "This token's scope may not override model."}
            nr = self._not_ready(task_id)
            if nr:
                return nr
            if any(r["task_id"] == task_id and r["state"] in self.ACTIVE for r in self.runs.values()):
                return 409, {"error": "conflict", "message": "The task already has an active run. Cancel it, or accept or reject it, first."}
            r = self.add_run(task_id, op_id=body["op_id"], run_at=body.get("run_at"), runner=body.get("runner") or "claude",
                             agent=body.get("agent"), model=body.get("model"))
            self.change_task(task_id, "column", "run")
            return 200, {"run": dict(r)}
        if path.startswith("/v1/runs/"):
            run_id, _, action = path[len("/v1/runs/"):].partition("/")
            r = self.runs.get(run_id)
            if r is None:
                return 404, {"error": "not_found", "message": "No such run."}
            if method == "POST" and action == "events":
                return self._run_event(r, body)
            if method == "GET" and action == "" and self.bearer not in self.run_tokens:
                return 200, {"run": dict(r)}
            if self.bearer in self.run_tokens:
                return 403, {"error": "forbidden", "message": "A run token may post events for its own run only."}
            rule = {"cancel": (("queued", "running", "needs-input"), "cancelled", "queued, running or needs-input"),
                    "accept": (("review",), "done", "review"), "reject": (("review",), "rejected", "review"),
                    "answer": (("needs-input",), "queued", "needs-input"), "retry": (("queued",), None, "queued")}.get(action)
            if method != "POST" or rule is None:
                return None
            if action == "reject" and (not isinstance((body or {}).get("reason"), str) or not body["reason"].strip()):
                return 422, {"error": "rejected", "message": "reason is required: a non-empty string of at most 2000 characters."}
            if action == "answer" and (not isinstance((body or {}).get("text"), str) or not body["text"].strip()):
                return 422, {"error": "rejected", "message": "text must be a non-empty string."}
            if r["state"] not in rule[0]:
                return 409, {"error": "conflict", "message": f"The run is {r['state']}, not {rule[2]}.", "current": {"state": r["state"]}}
            if action == "retry":
                r["refused_by"] = []
                return 200, {"ok": True}
            r["state"] = rule[1]
            if action == "reject":
                r["reason"] = body["reason"]
            if action == "answer":
                r["answer"] = body["text"]
            return 200, {"state": r["state"]}
        return None

    def _run_event(self, r, body):
        tok = self.run_tokens.get(self.bearer)
        if tok is None or tok["run_id"] != r["id"]:
            return 403, {"error": "forbidden", "message": "A run token may post events for its own run only."}
        if body.get("epoch") is not None and body["epoch"] != tok["epoch"]:
            return 409, {"error": "stale_epoch", "message": "This call carries another epoch than the run token."}
        kind = {"thought": "thought", "action": "action", "question": "question", "say": "thought", "ask": "question"}.get(body.get("kind"))
        if kind is None:
            return 422, {"error": "rejected", "message": "kind must be thought, action or question."}
        if not isinstance(body.get("text"), str) or not body["text"].strip():
            return 422, {"error": "rejected", "message": "text must be a non-empty string."}
        if r["state"] != "running":
            return 409, {"error": "not_running", "message": f"The run is {r['state']}, not running.", "current": {"state": r["state"]}}
        self.run_events.append((r["id"], kind, body["text"], body.get("epoch")))
        if kind == "question":
            r["state"] = "needs-input"
            return 200, {"state": "needs-input"}
        return 200, {"ok": True}
