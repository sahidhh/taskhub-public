"""th: read commands of the taskhub CLI. Output follows the legacy task-folder listing format.

  th ls [-s STATUS] [--section S] [-q TEXT]   one line per task (default status active)
  th show REF [--body N]                      fields + first N body chars (default 600)
  th add NAME [--body T] [--section S] [--priority P] [--due D]   create (offline: queued, "pending code")
                                              defaults: section=todo, priority=med; size and due unset
  th set REF k=v [k=v ...]                    offline only section, priority, due (others: "needs network")
  th done REF                                 set status=done (the hub sets completed_on)
  th note REF TEXT                            append a note (online only)
  th edit REF                                 edit the body in $EDITOR (online only, CAS on base_rev)
  th sync                                     send the outbox, then poll the hub
  th section|project ls                       list records (archived ones marked)
  th section add ID LABEL --icon I --color #RRGGBB [--set k=json ...]
  th project add ID LABEL [--set k=json ...]  JSON fields: runner_config, checks, limits, ...
  th project onboard ID [--host H --gh-repo R --repo U]   onboard repo on worker host + GitHub deploy key
  th section|project edit ID --set k=json ... change fields (PATCH)
  th section|project archive ID               records are archived, never deleted
  th device add NAME --scope S                print the token once (and a QR code when `segno` is installed)
  th device rotate|revoke NAME                NAME is a device name or id
  th device ls                                last_seen older than 60 days shows "unused"
  th doc REF spec|plan|attach:N [--edit]      print a doc, or edit it in $EDITOR (CAS on rev)
  th errors [--since SEQ] [--all]             the hub error feed, acked rows hidden (owner only)
  th errors ack [--upto SEQ]                  hide rows up to SEQ (default: the highest seq)
  th conflicts [keep-hub|keep-file SEQ]       list freeze-watcher conflicts and body/doc diffs; keep-hub marks one
                                              resolved here; keep-file shows field, hub and file value, asks (or --yes), then sends the file value as a set op
  th delegate REF [--runner R --agent A --model M]   delegate the task and set run fields (online; --model owner only)
  th plan push REF [--dir D] [--layout L] [--spec-path P] [--cancel] [--force] [--dry-run] check, then send the folder D as the plan bundle (PLAN.md = tier3, issues/ = tier2)
                                              base_rev = the rev saved in D/.th-rev by the last push or pull; --force = the hub's current rev (overwrites)
  th plan rm REF                              delete the plan bundle (refused while a run is active)
  th plan pull REF [--run R] [--out D] [--force]   write the bundle files to D (default .scratch/<task>/ at the git top-level); --run = the rev that run pinned
  th ready REF                                move the task to Ready; prints every reason on 422
  th run REF [--at TIME] [--runner R --agent A --model M]   start a run (TIME: local time per TH_TZ, default UTC; sent as ISO UTC)
  th runs [--state S]                         newest runs first (id shown as the last 6 characters)
  th cancel|accept|retry RUN                  RUN is the last 6 characters of a run id (or the full id)
  th reject RUN --reason TEXT                 reason is required
  th answer RUN TEXT                          answer a run in needs-input
  th agent contract                           print the agent contract (cli/contract.md)
  th run say TEXT [--kind thought|action]     progress line; th run ask QUESTION (then exit 0)
                                              both read TASKHUB_URL, TASKHUB_RUN, TASKHUB_EPOCH, TASKHUB_TOKEN; online only
REF is a code (97, #097) or a ULID prefix. Data comes from the hub (after a sync) or from the cache.
Offline: the last cache, with one `stale since HH:MM` line first.
Config: TH_CONFIG (default ~/.config/taskhub/config.json); state dir: TH_STATE_DIR.
Optional config keys (or env): `timezone` (TH_TZ, IANA name, default UTC) for --at; `default_owner` (TH_GH_OWNER) for `project onboard`.
Exit codes: 0 ok, 1 error (unknown ref, no cache, re-pair).
"""
import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = Path(__file__).resolve().parent


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, HERE / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hc = _load("hubclient.py", "taskhub_th_hubclient")
bundle = _load("bundle.py", "taskhub_th_bundle")

SHOW_KEYS = ("status", "profile", "remind", "done_when", "next_action", "last_worked", "completed_on", "updated")
_CODE = re.compile(r"#?(\d+)")


class ThError(Exception):
    pass


_ESC_SEQ = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(text):
    """Hub text is data, not terminal input. Replace ESC sequences and C0/C1 control characters (not newline, tab) with `?`."""
    return _CTRL.sub("?", _ESC_SEQ.sub("?", str(text)))


class _CleanOut:
    """Wraps an output stream so every printed line passes through clean(). One choke point for all hub-supplied text."""

    def __init__(self, stream):
        self._s = stream

    def write(self, text):
        return self._s.write(clean(text))

    def flush(self):
        f = getattr(self._s, "flush", None)
        if f:
            f()

    def __getattr__(self, name):
        return getattr(self._s, name)


def code_text(t):
    """Hub code (int) as `#%03d`, as the legacy task-folder format stores it. None when the hub has not assigned one."""
    c = t.get("code")
    return "#%03d" % c if isinstance(c, int) else None


def line(t):
    due = (t.get("due") or "")[:10]
    return f'{code_text(t) or "#" + t["id"][-4:]:<5} {t.get("priority") or "-":<4} {t.get("section") or "-":<11} {t.get("size") or "-":<7} {due:<10} {t["name"]}'


def find(tasks, ref):
    m = _CODE.fullmatch(ref.strip())
    if m:
        n = int(m.group(1))
        hit = next((t for t in tasks if t.get("code") == n), None)
        if hit:
            return hit
    hits = [x for x in tasks if x["id"].upper().startswith(ref.upper())]
    if len(hits) != 1:
        raise ThError(f"th: no unique task for {ref!r}")
    return hits[0]


def stale_line(synced_at):
    when = datetime.strptime(synced_at[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).astimezone()
    return f"stale since {when:%H:%M}"


def _tasks(client):
    """Return (tasks, stale line or None). Sync first; fall back to the cache when the hub is down."""
    res = client.sync()
    if res["status"] == "unauthorized":
        raise ThError(f"th: {res['message']}")
    synced = client.stale_since()
    stale = None
    if res["status"] == "offline":
        if not synced:
            raise ThError("th: hub offline and no cache yet")
        stale = stale_line(synced)
    tasks = client.tasks()
    for t in tasks:  # a queued create has no status yet; the legacy CLI makes it active
        if t.get("pending") and "status" not in t:
            t["status"] = "active"
    return tasks, stale


def cmd_ls(client, o, out):
    tasks, stale = _tasks(client)
    ts = [t for t in tasks if (o.s == "all" or t.get("status") == o.s)
          and (not o.section or t.get("section") == o.section)
          and (not o.q or o.q.lower() in t["name"].lower())]
    ts.sort(key=lambda t: (t.get("due") or "9999", code_text(t) or "~"))
    if stale:
        print(stale, file=out)
    print("\n".join(line(t) for t in ts) or "(none)", file=out)


def cmd_show(client, o, out):
    tasks, stale = _tasks(client)
    t = find(tasks, o.ref)
    body = t.get("body") or ""  # the cache holds no bodies; only a queued create has one
    if not stale and not t.get("pending"):
        status, data = client.request("GET", f"/tasks/{t['id']}")
        if status == 404:
            raise ThError(f"th: no unique task for {o.ref!r}")
        if status != 200:
            raise ThError(f"th: hub error {status}")
        t = data["task"]
        body = t.get("body") or ""
    if stale:
        print(stale, file=out)
    print(line(t), file=out)
    for k in SHOW_KEYS:
        if t.get(k) is not None:
            print(f"{k}: {t[k]}", file=out)
    print(body[:o.body].strip(), file=out)


def val(key, raw):
    """Parse the value of `set k=v`. `null` -> None. Bool fields (schema kind) take true/false; on_deck keeps the legacy rule
    (anything but true is false). List fields (checks, blocked_by) take a JSON list and go as canonical JSON text, as validate_field wants. Else the text."""
    if not isinstance(raw, str):
        return raw
    if raw == "null":
        return None
    kind = hc._VAL.KINDS.get(key)
    if raw == "" and kind in ("spec_branch", "spec_path"):
        return None
    if key == "on_deck":
        return raw.lower() == "true"
    if kind == "bool":
        return {"true": True, "false": False}.get(raw.lower(), raw)  # anything else stays text and fails validation
    if kind in ("refs", "ulids"):
        try:
            items = json.loads(raw)
        except ValueError:
            return raw
        return hc._VAL._canonical(items) if isinstance(items, list) and all(isinstance(i, str) for i in items) else raw
    return raw


def _hub_ready(client):
    """Flush the outbox and sync. Return True when the hub answered, False when offline."""
    res = client.flush()
    if res["status"] == "unauthorized":
        raise ThError(f"th: {res['message']}")
    if res["status"] == "ok":
        res = client.sync()
        if res["status"] == "unauthorized":
            raise ThError(f"th: {res['message']}")
    return res["status"] == "ok"


def _label(t):
    return code_text(t) or "#" + t["id"][-4:]


def _current(client, t, field):
    """Value of field for CAS `old`: the cache, then queued set ops on the same task and field."""
    value = t.get(field)
    for op in client.load_outbox()[0]:
        if op["kind"] == "set" and op["task"] == t["id"] and op["field"] == field:
            value = op["new"]
    return value


def _report_parked(client, op_ids, err):
    """Print one line per op that the hub parked (conflict or reject). Return how many."""
    parked = {e["op"]["op_id"]: e for e in client.load_outbox()[1]}
    n = 0
    for oid in op_ids:
        e = parked.get(oid)
        if e:
            n += 1
            cur = (e.get("answer") or {}).get("result") or {}
            detail = f"hub has {cur['current']!r}" if isinstance(cur, dict) and "current" in cur else e["status"]
            print(f"th: {e['op']['field']}: {e['status']} ({detail}); not applied", file=err)
    return n


def _set_many(client, ref, pairs, out, err):
    online = _hub_ready(client)
    t = find(client.tasks(), ref)
    if not online:
        for key, _raw in pairs:
            if key not in hc._C.OFFLINE_FIELDS:
                raise ThError(f"th: {key}: needs network")
    ops = []
    for key, raw in pairs:
        try:
            ops.append(client.set_field(t["id"], key, _current(client, t, key), val(key, raw), online_only=online))
        except hc.NeedsNetwork:
            raise ThError(f"th: {key}: needs network")
        except ValueError as e:
            raise ThError(f"th: {e}")
    if not online:
        print(f"queued {len(ops)} change(s) for {_label(t)} (offline)", file=out)
        return 0
    _hub_ready(client)  # online writes leave the outbox at once
    bad = _report_parked(client, ops, err)
    print(f"{_label(t)}: {len(ops) - bad} of {len(ops)} change(s) applied", file=out)
    return 1 if bad else 0


# Defaults for a create without --section / --priority, so no task lands blank in `th ls`. Size and due stay unset on purpose.
DEFAULT_SECTION = "todo"
DEFAULT_PRIORITY = "med"


def cmd_add(client, o, out, err, **_):
    # status=active as the legacy CLI does: the hub stores a create without status as null, and `th ls` hides it.
    given = (("status", "active"), ("section", o.section or DEFAULT_SECTION), ("priority", o.priority or DEFAULT_PRIORITY), ("due", o.due), ("body", o.body))
    try:
        task_id = client.create_task(o.name, **{k: v for k, v in given if v is not None})
    except ValueError as e:
        raise ThError(f"th: {e}")
    if _hub_ready(client):
        t = next((x for x in client.tasks() if x["id"] == task_id), None)
        if t is not None and not t.get("pending"):
            print(f"{_label(t)} {o.name}", file=out)
            return 0
    print(f"queued: pending code ({o.name})", file=out)
    return 0


def cmd_set(client, o, out, err, **_):
    pairs = []
    for item in o.pairs:
        if "=" not in item:
            raise ThError(f"th: expected key=value, got {item!r}")
        pairs.append(tuple(item.split("=", 1)))
    return _set_many(client, o.ref, pairs, out, err)


SPEC_FILE_RX = re.compile(r"(?i)(^|/)[^/]*spec[^/]*\.md$")
SPEC_BASE = "origin/main"


def _git(args):
    r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        raise ThError(f"th: git {args[0]} failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def _is_regular_blob(path):
    out = _git(["ls-tree", "-z", "HEAD", "--", path])
    return out.split(" ", 1)[0] in ("100644", "100755")


def _refresh_spec_base():
    r = subprocess.run(["git", "fetch", "--quiet", "origin", "main"], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        raise ThError(f"th: git fetch origin main failed, cannot compare against {SPEC_BASE}: {(r.stderr or r.stdout).strip()}")
    if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/{SPEC_BASE}"], capture_output=True).returncode != 0:
        raise ThError(f"th: {SPEC_BASE} is missing after git fetch origin main; cannot compare against it")


def _spec_candidates():
    """Raw SPEC_FILE_RX matches over the added or modified paths, as the worker counts them (worker/plan.py)."""
    _refresh_spec_base()
    out = _git(["diff", "--name-only", "-z", "--no-renames", "--diff-filter=AM", f"{SPEC_BASE}...HEAD"])
    return [n for n in out.split("\0") if n and SPEC_FILE_RX.search(n)]


def _resolve_spec_path(path):
    if path is not None:
        if not hc._VAL.is_valid_spec_path(path):
            raise ThError(f"th: invalid spec path {path!r}")
        if subprocess.run(["git", "ls-files", "--error-unmatch", "--", path], capture_output=True).returncode != 0:
            raise ThError(f"th: {path} is not tracked by git")
        if not _is_regular_blob(path):
            raise ThError(f"th: {path} is not a regular file committed at HEAD")
        return path
    found = _spec_candidates()
    if len(found) != 1:
        listing = "".join(f"\n  - {n}" for n in found)
        raise ThError(f"th: need exactly one spec file changed since {SPEC_BASE}, found {len(found)}; pass --path{listing}")
    if not hc._VAL.is_valid_spec_path(found[0]):
        raise ThError(f"th: invalid spec path {found[0]!r}; pass --path")
    if not _is_regular_blob(found[0]):
        raise ThError(f"th: {found[0]} is not a regular file committed at HEAD; pass --path")
    return found[0]


def cmd_spec(client, o, out, err, **_):
    branch = o.branch or _git(["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    if not hc._VAL.is_valid_spec_branch(branch):
        raise ThError(f"th: branch {branch!r} is reserved or invalid for a spec branch (not main, master, HEAD, impl/*)")
    ref = f"refs/heads/{branch}"
    lines = (line.split("\t") for line in _git(["ls-remote", "origin", ref]).splitlines())
    remote = next((cols[0] for cols in lines if len(cols) == 2 and cols[1] == ref), None)
    if remote is None:
        raise ThError(f"th: branch {branch} is not on origin; run: git push -u origin {branch}")
    if remote != _git(["rev-parse", "HEAD"]).strip():
        raise ThError(f"th: origin/{branch} differs from local HEAD; push or pull first")
    path = _resolve_spec_path(o.path)
    t = _online_task(client, o.ref)
    print(f"linking {branch} ({path}) to {_label(t)}", file=out)
    return _set_many(client, t["id"], [("spec_branch", branch), ("spec_path", path)], out, err)


def cmd_done(client, o, out, err, **_):
    return _set_many(client, o.ref, [("status", "done")], out, err)


def _online_task(client, ref):
    """Flush and sync, then find the task. Online only; a queued create is not on the hub yet."""
    if not _hub_ready(client):
        raise ThError("th: needs network")
    t = find(client.tasks(), ref)
    if t.get("pending"):
        raise ThError("th: task is not on the hub yet; run `th sync` first")
    return t


def cmd_note(client, o, out, err, **_):
    text = " ".join(o.text).strip()
    if not text:
        raise ThError("th: empty note")
    try:
        t = _online_task(client, o.ref)
        op_id = o.op_id or client.new_id()
        path, body = f"/tasks/{t['id']}/notes", {"text": text, "op_id": op_id}
        try:
            status, data = client.request("POST", path, body)
        except hc.NetworkError:  # same op_id: the hub keeps one receipt, so the retry appends once
            status, data = client.request("POST", path, body)
    except hc.NetworkError:
        raise ThError("th: needs network")
    except hc.Unauthorized:
        raise ThError(f"th: {hc.REPAIR_MESSAGE}")
    if status != 200:
        raise ThError(f"th: note not saved: {(data or {}).get('error', status)}")
    print(f"note added to {_label(t)}", file=out)
    return 0


def run_editor(path):
    ed = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not ed:
        raise ThError("th: set $EDITOR")
    argv = [a.strip('"') for a in shlex.split(ed, posix=(os.name != "nt"))]
    subprocess.run(argv + [str(path)], check=True)


def cmd_edit(client, o, out, err, ask=input, editor=run_editor, **_):
    try:
        t = _online_task(client, o.ref)
        status, data = client.request("GET", f"/tasks/{t['id']}")
        if status != 200:
            raise ThError(f"th: hub error {status}")
        t = data["task"]
        old = t.get("body") or ""
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "body.md"
            path.write_text(old, encoding="utf-8", newline="\n")
            try:
                editor(path)
            except (subprocess.CalledProcessError, OSError) as e:
                raise ThError(f"th: editor failed: {e}")
            mine = path.read_bytes().decode("utf-8")
        if mine == old:
            print("no change", file=out)
            return 0
        rev = t.get("body_rev", 0)
        for _attempt in range(3):
            status, data = client.request("PUT", f"/tasks/{t['id']}/body", {"base_rev": rev, "text": mine})
            if status == 200:
                print("body saved", file=out)
                return 0
            if status != 409:
                raise ThError(f"th: body not saved: {(data or {}).get('error', status)}")
            cur = (data or {}).get("current") or {}
            print("th: the body changed on the hub since you opened it.", file=out)
            print("--- hub version ---", file=out)
            print(cur.get("text", ""), file=out)
            print("--- your version ---", file=out)
            print(mine, file=out)
            choice = ask("keep [h]ub version or [m]ine? ").strip().lower()
            if choice.startswith("h"):
                print("kept the hub version", file=out)
                return 0
            if not choice.startswith("m"):
                raise ThError("th: no choice made; nothing saved")
            rev = cur.get("body_rev", rev)  # mine on top of the current hub revision
        raise ThError("th: body changed again; nothing saved")
    except hc.NetworkError:
        raise ThError("th: needs network")
    except hc.Unauthorized:
        raise ThError(f"th: {hc.REPAIR_MESSAGE}")


def cmd_sync(client, o, out, err, ask=input, **_):
    def confirm_old(ops):
        first = min(op["client_at"] for op in ops)[:10]
        print(f"{len(ops)} old change(s) from {first}", file=out)
        a = ask("send or discard? [s/d] ").strip().lower()
        return "send" if a.startswith("s") else "discard" if a.startswith("d") else None

    res = client.flush(confirm_old=confirm_old)
    if res["status"] == "unauthorized":
        raise ThError(f"th: {res['message']}")
    if res["status"] == "offline":
        print(f"offline: {len(client.load_outbox()[0])} change(s) still queued", file=out)
        return 1
    s = client.sync()
    if s["status"] == "unauthorized":
        raise ThError(f"th: {s['message']}")
    if s["status"] == "offline":
        print("offline: could not poll the hub", file=out)
        return 1
    print(f"sent {res['sent']}, conflicts {res['parked']}, dropped {res['dropped']}, held (old) {res['held_old']}; "
          f"synced {s['applied']} change(s)", file=out)
    return 0


# ---------------- admin commands: section, project, device, doc, errors ----------------

DAY_MS = 86_400_000
UNUSED_DAYS = 60  #: last_seen older than 60 days shows as "unused"
_DOC_KIND = re.compile(r"spec|plan|attach:[A-Za-z0-9._-]{1,64}")
ERRORS_PAGE = 500


def _api(client, method, path, body=None, ok=(200, 201)):
    """Call the hub (online only). Return the parsed body. Raise ThError on a network, auth or 4xx failure."""
    try:
        status, data = client.request(method, path, body)
    except hc.NetworkError:
        raise ThError("th: needs network")
    except hc.Unauthorized:
        raise ThError(f"th: {hc.REPAIR_MESSAGE}")
    if status not in ok:
        d = data if isinstance(data, dict) else {}
        raise ThError(f"th: {d.get('error', status)}: {d.get('message', 'hub refused the request')}")
    return data or {}


def parse_json_sets(items):
    """`k=json` items -> dict. The value is JSON (`true`, `3`, `"text"`, `{"a":1}`)."""
    out = {}
    for item in items or []:
        key, eq, raw = item.partition("=")
        if not eq or not key:
            raise ThError(f"th: expected k=json, got {item!r}")
        try:
            out[key] = json.loads(raw)
        except ValueError:
            raise ThError(f"th: {key}: value is not valid JSON ({raw!r}); quote text, for example label='\"My label\"'")
    return out


def _rec_line(r):
    return f'{r["id"]:<16} {str(r.get("label", ""))[:40]:<40} order {r.get("order", "-")}' + ("  archived" if r.get("archived") else "")


def _setting(key, env_name, env=None):
    """An optional setting: the environment variable first, then the key in the th config file. None if unset."""
    v = (env if env is not None else os.environ).get(env_name)
    if v:
        return v.strip()
    try:
        cfg = json.loads(Path(os.environ.get("TH_CONFIG") or hc.DEFAULT_CONFIG).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    v = cfg.get(key) if isinstance(cfg, dict) else None
    return v.strip() if isinstance(v, str) and v.strip() else None


_HOST_RX = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*")
_GH_REPO_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._-]+")
_REPO_RX = re.compile(r"[A-Za-z0-9@][A-Za-z0-9@._:/~+-]*")


def cmd_project_onboard(client, o, out, err):
    """Onboard project ID on a worker host: deploy key, GitHub deploy-key, bare repo, allow.json, restart."""
    pid = o.id
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,63}$", pid):
        raise ThError(f"th: invalid project id {pid!r}")
    gh_repo = o.gh_repo
    if not gh_repo:
        owner = _setting("default_owner", "TH_GH_OWNER")
        if not owner:
            raise ThError("th: no GitHub repo: pass --gh-repo OWNER/REPO, or set TH_GH_OWNER or the config key `default_owner`")
        gh_repo = f"{owner}/{pid}"
    repo = o.repo or f"git@github.com:{gh_repo}.git"
    host = o.host
    for label, value, rx in (("--host", host, _HOST_RX), ("--gh-repo", gh_repo, _GH_REPO_RX), ("--repo", repo, _REPO_RX)):
        if not isinstance(value, str) or not rx.fullmatch(value) or "::" in value:
            raise ThError(f"th: invalid {label} {value!r}")
    q = shlex.quote
    ssh = ["ssh", "--", host]
    key_path = f"/etc/taskworker/keys/{pid}"
    bare_path = f"/srv/taskhub/{pid}.git"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def run_cmd(argv, input_text=None):
        r = subprocess.run(argv, input=input_text, text=True, capture_output=True)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
            raise ThError(f"th: {argv[0]} failed: {msg}")
        return r.stdout.strip()

    # 1. Generate deploy key on worker if missing, and register on GitHub.
    has_key = subprocess.run([*ssh, f"sudo test -f {key_path}"], capture_output=True).returncode == 0
    if not has_key:
        pub = run_cmd([
            *ssh,
            f"sudo -u taskworker ssh-keygen -t ed25519 -N '' -C 'taskworker-{pid}' -f {key_path} >/dev/null && sudo cat {key_path}.pub",
        ])
        run_cmd(["gh", "repo", "deploy-key", "add", "-", "--repo", gh_repo, "--title", f"taskworker-{pid}", "--allow-write"], input_text=pub + "\n")
        print(f"deploy key created and added to {gh_repo}", file=out)
    else:
        print(f"deploy key already exists at {key_path}", file=out)

    # 2. Bare repo + allow.json + ls-remote check + restart.
    py_update = "\n".join([
        "import json",
        "p = '/etc/taskworker/allow.json'",
        "d = json.load(open(p))",
        f"if {pid!r} not in d.get('projects', {{}}):",
        f"    d.setdefault('projects', {{}})[{pid!r}] = {{",
        f"        'repo': {repo!r}, 'path': {bare_path!r}, 'ci_checked': {today!r},",
        "        'protected_paths': ['.github/'], 'max_bundle_mb': 20, 'checks': {}, 'egress_extra': [],",
        "    }",
        "    print('UPDATED')",
        "    print(json.dumps(d, indent=2))",
        "else:",
        "    print('EXISTS')",
    ])
    res = run_cmd([*ssh, "python3 -"], input_text=py_update)
    remote_cmds = [
        f"sudo test -d {bare_path} || sudo -u taskworker git init --bare {bare_path}",
    ]
    if res.startswith("UPDATED"):
        new_json = res[len("UPDATED"):].strip() + "\n"
        run_cmd([*ssh, "sudo tee /etc/taskworker/allow.json >/dev/null"], input_text=new_json)
    remote_cmds.append(
        f"sudo -u taskworker GIT_SSH_COMMAND='ssh -i {key_path} -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/etc/taskworker/known_hosts' git ls-remote -- {q(repo)} >/dev/null"
    )
    if res.startswith("UPDATED"):
        remote_cmds.append("sudo systemctl restart taskworker.service && sudo systemctl is-active taskworker.service")
    else:
        remote_cmds.append("sudo systemctl is-active taskworker.service")
    state = run_cmd([*ssh, " && ".join(remote_cmds)])
    print(f"project {pid} onboarded on {host} (taskworker: {state.splitlines()[-1]})", file=out)

    try:
        projs = _api(client, "GET", "/projects").get("projects", [])
        if not any(p.get("id") == pid for p in projs):
            print(f"note: {pid} is not in the hub yet; run: th project add {pid} {pid!r}", file=out)
    except ThError:
        pass
    return 0


def cmd_record(client, o, out, err, **_):
    if o.cmd == "project" and o.action == "onboard":
        return cmd_project_onboard(client, o, out, err)
    base = "/" + o.cmd + "s"
    if o.action == "ls":
        rows = _api(client, "GET", base).get(o.cmd + "s", [])
        print("\n".join(_rec_line(r) for r in rows) or "(none)", file=out)
        return 0
    if o.action == "add":
        body = {"id": o.id, "label": o.label}
        if o.cmd == "section":
            body.update(icon=o.icon, color=o.color)
        body.update(parse_json_sets(o.set))
        r = _api(client, "POST", base, body)
        print(f"{o.cmd} {r.get('id', o.id)} added", file=out)
        return 0
    if o.action == "edit":
        patch = parse_json_sets(o.set)
        if not patch:
            raise ThError("th: nothing to change; pass --set k=json")
    else:  # archive
        patch = {"archived": True}
    _api(client, "PATCH", f"{base}/{o.id}", patch)
    print(f"{o.cmd} {o.id} {'archived' if o.action == 'archive' else 'updated'}", file=out)
    return 0


def _print_qr(token, out):
    """QR code of the token when the optional `segno` package is there (assumption A-05). Never raises."""
    try:
        import segno
    except ImportError:
        print("(no QR code: install the optional `segno` package, see requirements-dev.txt)", file=out)
        return
    try:
        segno.make(token, error="m").terminal(out=out, compact=True)
    except Exception:  # a QR failure must never hide the token
        print("(QR code failed; use the token above)", file=out)


def _find_device(client, ref):
    devices = _api(client, "GET", "/devices").get("devices", [])
    hits = [d for d in devices if d["id"] == ref]
    if not hits:
        hits = [d for d in devices if d["name"] == ref and not d.get("revoked_at")] or [d for d in devices if d["name"] == ref]
    if len(hits) != 1:
        raise ThError(f"th: no unique device for {ref!r}" if hits else f"th: no device {ref!r}")
    return hits[0]


def _show_token(d, token, out):
    print(f"device {d['name']} ({d['id']})", file=out)
    print(f"token (shown once, not stored): {token}", file=out)
    _print_qr(token, out)


def device_status(d, now_ms):
    if d.get("revoked_at"):
        return "revoked"
    seen = d.get("last_seen")
    return "unused" if seen is not None and now_ms - seen > UNUSED_DAYS * DAY_MS else ""


def cmd_device(client, o, out, err, **_):
    if o.action == "add":
        r = _api(client, "POST", "/devices", {"name": o.name, "scope": o.scope})
        _show_token({"name": o.name, "id": r["id"]}, r["token"], out)
        return 0
    if o.action == "ls":
        now_ms = int(client.now() * 1000)
        rows = _api(client, "GET", "/devices").get("devices", [])
        for d in rows:
            seen = d.get("last_seen")
            when = datetime.fromtimestamp(seen / 1000, timezone.utc).strftime("%Y-%m-%d") if seen is not None else "never"
            print(f'{d["name"]:<16} {d["id"]:<16} {d["scope"]:<16} {when:<10} {device_status(d, now_ms)}'.rstrip(), file=out)
        if not rows:
            print("(none)", file=out)
        return 0
    d = _find_device(client, o.name)
    if o.action == "rotate":
        now = bool(getattr(o, "now", False))
        r = _api(client, "POST", f"/devices/{d['id']}/rotate", {"immediate": True} if now else None)
        _show_token(d, r["token"], out)
        print("the old token stopped working" if now else "the old token works for 24 hours", file=out)
    else:
        _api(client, "DELETE", f"/devices/{d['id']}")
        print(f"device {d['name']} ({d['id']}) revoked", file=out)
    return 0


def _put_doc(client, path, payload):
    """PUT a doc. Return (status, data) for 200 and 409; raise ThError for anything else."""
    try:
        status, data = client.request("PUT", path, payload)
    except hc.NetworkError:
        raise ThError("th: needs network")
    except hc.Unauthorized:
        raise ThError(f"th: {hc.REPAIR_MESSAGE}")
    if status not in (200, 409):
        raise ThError(f"th: doc not saved: {(data or {}).get('error', status)}")
    return status, data or {}


def cmd_doc(client, o, out, err, ask=input, editor=run_editor, **_):
    if not _DOC_KIND.fullmatch(o.kind):
        raise ThError("th: kind must be spec, plan or attach:<name> (name: letters, digits, . _ -, up to 64)")
    t = _online_task(client, o.ref)
    path = f"/tasks/{t['id']}/docs/{o.kind}"
    try:
        status, data = client.request("GET", path)
    except hc.NetworkError:
        raise ThError("th: needs network")
    except hc.Unauthorized:
        raise ThError(f"th: {hc.REPAIR_MESSAGE}")
    if status == 404:
        old, rev = "", 0  # no doc yet: base_rev 0 creates it
    elif status == 200:
        old, rev = data.get("text") or "", data.get("rev", 0)
    else:
        raise ThError(f"th: hub error {status}")
    if not o.edit:
        if status == 404:
            raise ThError(f"th: {_label(t)} has no {o.kind} doc yet; use --edit to write it")
        print(old, end="" if old.endswith("\n") else "\n", file=out)
        return 0
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "doc.md"
        f.write_text(old, encoding="utf-8", newline="\n")
        try:
            editor(f)
        except (subprocess.CalledProcessError, OSError) as e:
            raise ThError(f"th: editor failed: {e}")
        mine = f.read_bytes().decode("utf-8")
    if mine == old:
        print("no change", file=out)
        return 0
    for _attempt in range(3):
        status, data = _put_doc(client, path, {"base_rev": rev, "text": mine})
        if status == 200:
            print(f"{o.kind} saved (rev {data.get('rev')})", file=out)
            return 0
        cur = data.get("current") or {}
        print(f"th: the {o.kind} doc changed on the hub since you opened it.", file=out)
        print("--- hub version ---", file=out)
        print(cur.get("text", ""), file=out)
        print("--- your version ---", file=out)
        print(mine, file=out)
        choice = ask("keep [h]ub version or [m]ine? ").strip().lower()
        if choice.startswith("h"):
            print("kept the hub version", file=out)
            return 0
        if not choice.startswith("m"):
            raise ThError("th: no choice made; nothing saved")
        rev = cur.get("rev", rev)  # mine on top of the current hub revision
    raise ThError("th: doc changed again; nothing saved")


def cmd_errors(client, o, out, err, **_):
    if o.action == "ack":
        upto = o.upto
        if upto is None:
            all_rows, since = [], 0
            while True:
                data = _api(client, "GET", f"/errors?since={since}&limit={ERRORS_PAGE}")
                page = data.get("errors", [])
                all_rows += page
                if len(page) < ERRORS_PAGE:
                    break
                since = data["next_since"]
            if not all_rows:
                print("(none)", file=out)
                return 0
            upto = max(e["seq"] for e in all_rows)
        data = _api(client, "POST", "/errors/ack", {"upto_seq": upto})
        print(f'acked {data.get("acked", 0)} up to seq {upto}', file=out)
        return 0
    since, rows = o.since, []
    while True:
        data = _api(client, "GET", f"/errors?since={since}&limit={ERRORS_PAGE}")
        page = data.get("errors", [])
        rows += page
        if len(page) < ERRORS_PAGE:
            break
        since = data["next_since"]
    if not o.all:
        rows = [e for e in rows if not e.get("acked_at")]
    for e in rows:
        at = datetime.fromtimestamp(e["at"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        print(f'{e["seq"]:<6} {at} {e["source"]:<8} {e["kind"]:<16} {e["message"]}', file=out)
    if not rows:
        print("(none)", file=out)
    return 0


# ---------------- freeze conflicts ----------------

RESOLVED_FILE = "conflicts-resolved.json"


def _freeze_errors(client):
    """Every `freeze_*` row of the error feed, oldest first. The context column is parsed to a dict."""
    since, rows = 0, []
    while True:
        data = _api(client, "GET", f"/errors?since={since}&limit={ERRORS_PAGE}")
        page = data.get("errors", [])
        for e in page:
            if str(e.get("kind", "")).startswith("freeze_"):
                ctx = e.get("context")
                try:
                    ctx = json.loads(ctx) if isinstance(ctx, str) else ctx
                except ValueError:
                    ctx = None
                rows.append({**e, "context": ctx if isinstance(ctx, dict) else {}})
        if len(page) < ERRORS_PAGE:
            return rows
        since = data["next_since"]


def _resolved(client):
    try:
        return set(json.loads((client.state_dir / RESOLVED_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()


def _mark_resolved(client, seq):
    done = _resolved(client) | {seq}
    hc._atomic_write(client.state_dir / RESOLVED_FILE, json.dumps(sorted(done)))


def cmd_conflicts(client, o, out, err, ask=input, **_):
    action = o.action or "ls"
    done = _resolved(client)
    rows = [e for e in _freeze_errors(client) if e["seq"] not in done]
    if action == "ls":
        for e in rows:
            at = datetime.fromtimestamp(e["at"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
            print(f'{e["seq"]:<6} {at} {e["kind"]:<15} {e["message"]}', file=out)
        if not rows:
            print("(none)", file=out)
        return 0
    if o.seq is None:
        raise ThError(f"th: conflicts {action} needs a SEQ (see `th conflicts`)")
    e = next((x for x in rows if x["seq"] == o.seq), None)
    if e is None:
        raise ThError(f"th: no open conflict with seq {o.seq}")
    ctx = e["context"]
    if action == "keep-hub":
        _mark_resolved(client, e["seq"])
        print(f"{e['seq']}: kept the hub version; marked resolved", file=out)
        return 0
    if e["kind"] != "freeze_conflict":
        raise ThError("th: body and doc diffs are never applied from here; edit with `th edit` or `th doc`, then keep-hub")
    field = ctx.get("field")
    if not field or ctx.get("task") is None:
        raise ThError("th: this item has no field to apply; use keep-hub")
    t = _online_task(client, ctx["task"])
    old = _current(client, t, field)
    print(f"{_label(t)}: field {field}", file=out)
    print(f"  hub value:  {old!r}", file=out)
    print(f"  file value: {ctx.get('file')!r}", file=out)
    if not o.yes:
        if not sys.stdin.isatty():
            raise ThError("th: keep-file replaces the hub value with the file value; run again with --yes to apply")
        if ask("apply the file value to the hub? [y/N] ").strip().lower() not in ("y", "yes"):
            print("not applied", file=out)
            return 1
    try:
        op = client.set_field(t["id"], field, old, ctx.get("file"), online_only=True)
    except ValueError as ex:
        raise ThError(f"th: {ex}")
    _hub_ready(client)
    if _report_parked(client, [op], err):
        return 1
    _mark_resolved(client, e["seq"])
    print(f"{_label(t)}: {field} set to the file value {ctx.get('file')!r}", file=out)
    return 0


# ---------------- run commands: delegate, ready, run, runs, cancel, accept, reject, answer, retry, agent ----------------

RUN_PAGE = 100
RUN_PAGES_MAX = 50
_ZONE_END = re.compile(r"(Z|[+-]\d{2}:\d{2})$")
CONTRACT = HERE / "contract.md"


def _local_tz(env=None):
    """The zone for `--at`: TH_TZ, else the config key `timezone` (IANA name), else UTC. The host timezone is never used."""
    name = _setting("timezone", "TH_TZ", env) or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ThError(f"th: unknown timezone {name!r}; use an IANA name such as Europe/Berlin (pip install tzdata if the system has no zone database)")


def parse_at(text, now_ts, tz=None):
    """`--at` -> ISO UTC `YYYY-MM-DDTHH:MM:SSZ`. Local time is the zone `tz` (default: `_local_tz()`, UTC unless TH_TZ is set).

    Forms: `YYYY-MM-DD HH:MM`, `YYYY-MM-DDTHH:MM`, `HH:MM` (the next such time in the local zone), or any ISO time with a zone.
    """
    tz = tz or _local_tz()
    s = text.strip()
    try:
        if _ZONE_END.search(s):
            dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        elif re.fullmatch(r"\d{1,2}:\d{2}", s):
            now = datetime.fromtimestamp(now_ts, tz)
            hh, mm = s.split(":")
            dt = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
        else:
            dt = datetime.fromisoformat(s).replace(tzinfo=tz)
    except ValueError:
        raise ThError(f"th: --at: cannot read {text!r}; use `YYYY-MM-DD HH:MM` or `HH:MM` (local time: {tz})")
    if dt.tzinfo is None:
        raise ThError(f"th: --at: cannot read {text!r}")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _call(client, method, path, body=None):
    """One hub call, online only. Return (status, dict). Raise ThError on a network or auth failure."""
    try:
        status, data = client.request(method, path, body)
    except hc.NetworkError:
        raise ThError("th: needs network")
    except hc.Unauthorized:
        raise ThError(f"th: {hc.REPAIR_MESSAGE}")
    return status, data if isinstance(data, dict) else {}


def _hub_failure(status, data):
    """ThError for a refused call. A 422 not_ready lists every reason, one per line."""
    if data.get("error") == "not_ready":
        lines = ["th: not ready"] + [f"  - {r}" for r in data.get("reasons") or []]
        if data.get("queued_reason"):
            lines.append(f"  queued: {data['queued_reason']}")
        return ThError("\n".join(lines))
    return ThError(f"th: {data.get('error', status)}: {data.get('message', 'hub refused the request')}")


def _short(run_id):
    return run_id[-6:]


def _find_run(client, ref):
    """Run by its last characters (6 shown) or its full id. Pages through GET /runs."""
    want, cursor = ref.strip().upper(), None
    if len(want) < 4:
        raise ThError(f"th: run id {ref!r} is too short; use the 6 characters that `th runs` shows")
    hits = []
    for _ in range(RUN_PAGES_MAX):
        status, data = _call(client, "GET", f"/runs?limit={RUN_PAGE}" + (f"&cursor={cursor}" if cursor else ""))
        if status != 200:
            raise _hub_failure(status, data)
        hits += [r for r in data.get("runs", []) if r["id"].upper().endswith(want)]
        cursor = data.get("next_cursor")
        if not cursor:
            break
    if len(hits) != 1:
        raise ThError(f"th: no unique run for {ref!r}" if hits else f"th: no run {ref!r}")
    return hits[0]


def _warn_if_spec_not_on_main(top, spec_path, err):
    """Warn if manifest.spec_path is not committed on origin/main (taskworker clones main)."""
    if not top or not spec_path:
        return
    try:
        ref_check = subprocess.run(
            ["git", "-C", str(top), "rev-parse", "--verify", "--quiet", "origin/main"],
            capture_output=True, text=True, timeout=10,
        )
        if ref_check.returncode != 0:
            print(f'warning: spec_path "{spec_path}" could not be verified on origin/main (no origin/main ref). Push it to main before starting a run.', file=err)
            return
        has_file = subprocess.run(
            ["git", "-C", str(top), "cat-file", "-e", f"origin/main:{spec_path}"],
            capture_output=True, text=True, timeout=10,
        )
        if has_file.returncode != 0:
            print(f'warning: spec_path "{spec_path}" is not on origin/main; taskworker clones main. Push it to main before starting a run.', file=err)
    except (OSError, subprocess.SubprocessError):
        return


def _warn_if_project_not_onboarded(client, task, err):
    """Warn if task.project is not in any active worker's onboarded projects list."""
    project = task.get("project")
    if not project:
        return
    try:
        status, data = _call(client, "GET", "/devices")
    except ThError:
        return
    if status != 200:
        return
    workers = [
        d for d in data.get("devices", [])
        if d.get("scope") == "worker" and not d.get("revoked_at") and d.get("projects") is not None
    ]
    if not workers:
        print(f'warning: no active worker reports "{project}" onboarded. Run: th project onboard {project}', file=err)
        return
    for w in workers:
        projs = w.get("projects")
        if isinstance(projs, str):
            try:
                projs = json.loads(projs)
            except ValueError:
                projs = []
        if isinstance(projs, list) and project in projs:
            return
    print(f'warning: project "{project}" is not onboarded on any worker. Run: th project onboard {project}', file=err)


def cmd_delegate(client, o, out, err, **_):
    pairs = [("delegate", True)] + [(k, v) for k, v in (("runner", o.runner), ("agent", o.agent), ("model", o.model)) if v is not None]
    rc = _set_many(client, o.ref, pairs, out, err)
    if rc == 0:
        _warn_if_project_not_onboarded(client, _online_task(client, o.ref), err)
    return rc


def cmd_ready(client, o, out, err, **_):
    t = _online_task(client, o.ref)
    status, data = _call(client, "POST", f"/tasks/{t['id']}/column", {"to": "ready"})
    if status != 200:
        raise _hub_failure(status, data)
    print(f"{_label(t)} is ready", file=out)
    return 0


def _bundle_layout(d, forced=None):
    """tier2 when `issues/` exists, tier3 when `PLAN.md` exists; both or neither is refused."""
    has_issues, has_plan = (d / "issues").is_dir(), (d / "PLAN.md").is_file()
    if forced:
        return forced
    if has_issues == has_plan:
        why = "has both issues/ and PLAN.md" if has_plan else "has no PLAN.md and no issues/"
        raise ThError(f"th: plan folder {d} {why}")
    return "tier2" if has_issues else "tier3"


def _is_layout_file(name, layout):
    parts = name.split("/")
    if layout == "tier3":
        return name == "PLAN.md" or (len(parts) == 2 and parts[0] == "tasks" and parts[1].startswith("T") and parts[1].endswith(".md"))
    return name == "spec.md" or (len(parts) == 2 and parts[0] == "issues" and parts[1].endswith(".md"))


def _bundle_files(d, layout):
    """Layout files only (PLAN.md + tasks/T*.md, or spec.md + issues/*.md). Returns (files, ignored names)."""
    files, ignored = [], []
    for path in sorted(d.rglob("*.md")):
        if not path.is_file() or path.is_symlink():
            continue
        name = path.relative_to(d).as_posix()
        if _is_layout_file(name, layout):
            files.append({"name": name, "text": path.read_text(encoding="utf-8")})
        else:
            ignored.append(name)
    return files, ignored


def _print_problems(problems, err):
    """One `file:line code` per problem. Never the matched text; a key-like name comes as #<index>."""
    for p in problems:
        print(f"{p['file']}:{p['line']} {p['code']}", file=err)


def _git_top(path=None):
    """Git top-level of path (or current folder), or None. Argument list, no shell."""
    cmd = ["git", "-C", str(path), "rev-parse", "--show-toplevel"] if path else ["git", "rev-parse", "--show-toplevel"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def _newest_file_mtime(d):
    """Newest mtime (whole seconds) of the files under d. Symlinks are skipped, never followed."""
    newest = 0
    for path in d.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            newest = max(newest, int(path.stat().st_mtime))
        except OSError:
            pass
    return newest


def _real_dir(path):
    return path.is_dir() and not path.is_symlink()


def _rel(top, d):
    try:
        return d.resolve().relative_to(top.resolve()).as_posix()
    except ValueError:
        return str(d)


def _pick_plan_folder(o, top, plan_dir):
    """--dir, then project plan_dir, then the newest .scratch/<f>/, then .agent/."""
    if o.dir:
        return Path(o.dir)
    if top is None:
        raise ThError("th: not in a git repository; use --dir")
    if plan_dir:
        if plan_dir.startswith("/") or ".." in plan_dir.split("/") or "\\" in plan_dir:
            raise ThError("th: project plan_dir must be a relative path inside the repo")
        d = top / plan_dir
        if not _real_dir(d):
            raise ThError(f"th: project plan_dir {plan_dir} not found in the repo")
        return d
    scratch = top / ".scratch"
    found = sorted(((_newest_file_mtime(c), c) for c in scratch.iterdir() if _real_dir(c)), key=lambda x: x[1].name) if _real_dir(scratch) else []
    if found:
        newest = max(m for m, _ in found)
        tied = [c for m, c in found if m == newest]
        if len(tied) > 1:
            raise ThError("th: these .scratch folders changed last at the same time; use --dir:" + "".join(f"\n  {_rel(top, c)}" for c in tied))
        return tied[0]
    if _real_dir(top / ".agent"):
        return top / ".agent"
    raise ThError("th: no plan folder found (.scratch/<f>/ or .agent/); use --dir")


def _tracked_in(top, d):
    """Files that git tracks inside d (REQ-C001: plans never go to git)."""
    if top is None:
        return []
    rel = _rel(top, d)
    if rel == str(d):
        return []
    try:
        r = subprocess.run(["git", "--literal-pathspecs", "ls-files", "-z", "--", rel or "."], cwd=top, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    return [f for f in r.stdout.split("\0") if f] if r.returncode == 0 else []


def _project_plan_dir(client, t):
    status, data = _call(client, "GET", "/projects")
    if status != 200:
        raise _hub_failure(status, data)
    for p in data.get("projects", []):
        if p.get("id") == t.get("project"):
            return p.get("plan_dir")
    return None


def _cancel_active_run(client, task_id, out):
    """REQ-F005: cancel the active run of the task so the PUT is not refused."""
    cursor = None
    for _ in range(RUN_PAGES_MAX):
        status, data = _call(client, "GET", f"/runs?limit={RUN_PAGE}" + (f"&cursor={cursor}" if cursor else ""))
        if status != 200:
            raise _hub_failure(status, data)
        for r in data.get("runs", []):
            if r.get("task_id") == task_id and r.get("state") in ("queued", "running", "needs-input"):
                status, data = _call(client, "POST", f"/runs/{r['id']}/cancel", None)
                if status != 200:
                    raise _hub_failure(status, data)
                print(f"run {_short(r['id'])} cancelled", file=out)
                return
        cursor = data.get("next_cursor")
        if not cursor:
            return


def cmd_plan(client, o, out, err, **_):
    """th plan push|rm|pull: dispatch on the action."""
    return {"push": _plan_push, "rm": _plan_rm, "pull": _plan_pull}[o.action](client, o, out, err)


def _plan_push(client, o, out, err):
    """th plan push REF [--dir D]: send the folder as the plan bundle of the task."""
    t = None
    if o.dir:
        d = Path(o.dir)
        if not d.is_dir():
            raise ThError(f"th: plan folder {d} not found")
        top = _git_top(d)
    else:
        top = _git_top()
        t = _online_task(client, o.ref)
        d = _pick_plan_folder(o, top, _project_plan_dir(client, t))
        if not d.is_dir():
            raise ThError(f"th: plan folder {d} not found")
    tracked = _tracked_in(top, d)
    if tracked:
        raise ThError(f"th: {tracked[0]} is tracked by git; plans never go to git (git rm --cached it)")
    folder = _rel(top, d) if top else str(d)
    layout = _bundle_layout(d, o.layout)
    files, ignored = _bundle_files(d, layout)
    manifest, problems, total = bundle.scan_bundle(layout, files, o.spec_path)
    if problems:
        _print_problems(problems, err)
        return 1
    if o.dry_run:
        print(f"folder: {folder}", file=out)
        print(f"dry run: {layout}, {len(files)} files, {total} bytes, nothing sent", file=out)
        for f in files:
            print(f"  {f['name']} {len(f['text'].encode('utf-8'))} bytes", file=out)
        for name in ignored:
            print(f"ignored: {name}", file=out)
        if manifest["spec_path"]:
            print(f"spec_path: {manifest['spec_path']}", file=out)
        for step in manifest["steps"]:
            print(f"S{step['n']} {step['title']} gate: {step['gate'] or '-'} model: {step['model'] or '-'}", file=out)
        _warn_if_spec_not_on_main(top, manifest.get("spec_path"), err)
        return 0
    t = t or _online_task(client, o.ref)
    if o.cancel:
        _cancel_active_run(client, t["id"], out)
    base = _push_base_rev(client, t, d, o)
    status, data = _call(client, "PUT", f"/tasks/{t['id']}/plan-bundle", {"base_rev": base, "layout": layout, "files": files, **({"spec_path": o.spec_path} if o.spec_path else {})})
    if status == 409:
        print(f"th: conflict: {data.get('message', 'the hub refused the push')} (sent base_rev {base}, hub rev {_bundle_rev(client, t['id'])}); nothing was overwritten. "
              f"The plan changed on the hub since your last push or pull, or the task has an active run. "
              f"Check th plan pull {o.ref} --out <other dir> and th runs (or use --cancel), then push again, or --force to overwrite", file=err)
        return 1
    if status != 200:
        rejected = ((data.get("current") or {}).get("problems") if data.get("error") == "rejected" else None) or []
        if rejected:
            _print_problems(rejected, err)
            return 1
        raise _hub_failure(status, data)
    _save_rev(d, t["id"], data["rev"])
    print(f"{_label(t)} plan bundle {data['layout']} rev {data['rev']}, {len(files)} files", file=out)
    for name in ignored:
        print(f"ignored: {name}", file=out)
    for step in data.get("steps") or []:
        print(f"S{step['n']} {step['title']}", file=out)
    _warn_if_project_not_onboarded(client, t, err)
    _warn_if_spec_not_on_main(top, manifest.get("spec_path"), err)
    return 0


REV_FILE = ".th-rev"


def _saved_rev(d, task_id):
    """The rev in D/.th-rev from the last push or pull of this task, or None (no file, or the file is for another task)."""
    f = d / REV_FILE
    if not f.is_file():
        return None
    try:
        saved = json.loads(f.read_text(encoding="utf-8"))
        task, rev = saved["task"], saved["rev"]
    except (ValueError, KeyError, TypeError):
        raise ThError(f"th: {f} is not valid (JSON with task and rev expected); delete it and use th plan pull or --force")
    if not isinstance(rev, int) or rev < 0:
        raise ThError(f"th: {f} has a bad rev; delete it and use th plan pull or --force")
    return rev if task == task_id else None


def _save_rev(d, task_id, rev):
    f = d / REV_FILE
    if f.is_symlink():
        f.unlink()
    f.write_text(json.dumps({"task": task_id, "rev": rev}) + "\n", encoding="utf-8")


def _push_base_rev(client, t, d, o):
    """CAS base for the PUT. Saved rev from the last push/pull; --force or a first push (hub rev 0) = the hub rev."""
    saved = _saved_rev(d, t["id"])
    if saved is not None and not o.force:
        return saved
    current = _bundle_rev(client, t["id"])
    if o.force or current == 0:
        return current
    raise ThError(f"th: the hub has plan bundle rev {current} and {d} has no saved rev ({REV_FILE}), so th cannot tell whether the hub plan changed. "
                  f"Use th plan pull {_label(t)} first, or --force to overwrite rev {current}")


def _bundle_rev(client, task_id):
    """The current plan bundle rev of the task (0 = no bundle). The PUT sends it as base_rev (CAS)."""
    status, data = _call(client, "GET", f"/tasks/{task_id}/plan-bundle")
    if status == 404:
        return 0
    if status != 200:
        raise _hub_failure(status, data)
    return data["rev"]


def _plan_rm(client, o, out, err):
    """th plan rm REF: DELETE the bundle (REQ-F032). On 409 name the active run and the way out."""
    t = _online_task(client, o.ref)
    status, data = _call(client, "DELETE", f"/tasks/{t['id']}/plan-bundle")
    if status == 409:
        run = _active_run(client, t["id"])
        who = f"run {_short(run['id'])} is {run['state']}" if run else "the task has an active run"
        hint = f"th cancel {_short(run['id'])}, th accept {_short(run['id'])} or th reject {_short(run['id'])} --reason TEXT" if run else "th cancel, th accept or th reject the run"
        print(f"th: conflict: {who}; the bundle stays. End it first: {hint}", file=err)
        return 1
    if status != 200:
        raise _hub_failure(status, data)
    print(f"{_label(t)} plan bundle deleted", file=out)
    return 0


def _active_run(client, task_id):
    """The first active run of the task (queued, running, needs-input, review), or None."""
    cursor = None
    for _ in range(RUN_PAGES_MAX):
        status, data = _call(client, "GET", f"/runs?limit={RUN_PAGE}" + (f"&cursor={cursor}" if cursor else ""))
        if status != 200:
            raise _hub_failure(status, data)
        for r in data.get("runs", []):
            if r.get("task_id") == task_id and r.get("state") in ("queued", "running", "needs-input", "review"):
                return r
        cursor = data.get("next_cursor")
        if not cursor:
            return None
    return None


def _pull_files(data):
    """Validate EVERY name of the hub reply before anything is written (REQ-S005). Return [(name, bytes)]. Names are never echoed."""
    files = data.get("files")
    if not isinstance(files, list):
        raise ThError("th: the hub reply has no file list")
    names = [f.get("name") if isinstance(f, dict) else None for f in files]
    for i, n in enumerate(names):
        if not isinstance(n, str) or not bundle.is_bundle_name(n) or not isinstance(files[i].get("text"), str):
            raise ThError(f"th: refused: file #{i} of the bundle has an invalid name or text; nothing written")
    low = [n.lower() for n in names]
    if len(set(low)) != len(low) or any(o.startswith(k + "/") for k in low for o in low):
        raise ThError("th: refused: the bundle has duplicate names (ignoring case) or a file that is also a folder; nothing written")
    try:
        return [(n, f["text"].encode("utf-8")) for n, f in zip(names, files)]
    except UnicodeEncodeError:
        raise ThError("th: refused: a bundle file is not valid text; nothing written")


def _pull_check_target(d, items):
    """--force into an existing D: no symlink on any path, no folder where a file goes, nothing outside D."""
    if d.is_symlink() or not d.is_dir():
        raise ThError(f"th: {d} is not a plain folder")
    root = os.path.realpath(d)
    for name, _ in items:
        p = d
        parts = name.split("/")
        for j, seg in enumerate(parts):
            p = p / seg
            if p.is_symlink():
                raise ThError(f"th: refused: {p} is a symlink; nothing written")
            if p.exists() and (p.is_dir() != (j < len(parts) - 1)):
                raise ThError(f"th: refused: {p} is a {'folder' if p.is_dir() else 'file'} where the bundle needs the other; nothing written")
        if os.path.commonpath([root, os.path.realpath(d / name)]) != root:
            raise ThError("th: refused: a bundle path leaves the output folder; nothing written")


def _pull_write(stage, items):
    for name, raw in items:
        p = stage / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        if os.name == "posix":
            os.chmod(p, 0o644)
            q = p.parent
            while q != stage.parent and q != stage:
                os.chmod(q, 0o755)
                q = q.parent


def _pull_swap(stage, d, items):
    """--force into an existing D, all or nothing: move each existing target into stage/.bak, then move the new files in.
    On any error put every backup back and remove the new files. Return None when D is as before; the backup folder when a restore failed."""
    backups, made, dirs = [], [], []
    try:
        for name, _ in items:
            t = d / name
            if t.exists():
                b = stage / ".bak" / name
                b.parent.mkdir(parents=True, exist_ok=True)
                os.replace(t, b)
                backups.append((t, b))
        for name, _ in items:
            t = d / name
            q = t.parent
            while not q.exists():
                dirs.append(q)
                q = q.parent
            t.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / name, t)
            made.append(t)
    except Exception as e:
        bad = False
        for t in made:
            try:
                os.remove(t)
            except OSError:
                bad = True
        for t, b in backups:
            try:
                os.replace(b, t)
            except OSError:
                bad = True
        for q in dirs:
            try:
                os.rmdir(q)
            except OSError:
                pass
        if bad:
            return stage / ".bak"
        raise ThError(f"th: pull failed ({type(e).__name__}); every file in {d} was restored")
    return None


_PULL_REF = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _pull_default_out(ref, err):
    """Default D: .scratch/<task> under the git top-level (else the cwd). Warn when git does not ignore it."""
    task = ref[1:] if ref.startswith("#") else ref
    if not _PULL_REF.fullmatch(task):
        raise ThError("th: plan pull: the task ref is not a safe folder name; use --out D")
    top = None
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and r.stdout.strip():
            top = Path(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    d = (top or Path.cwd()) / ".scratch" / task
    if top is not None:
        try:
            c = subprocess.run(["git", "check-ignore", "-q", str(d)], cwd=top, capture_output=True, timeout=15)
            if c.returncode == 1:
                print(f"th: warning: {d} is not gitignored; add it to .gitignore", file=err)
        except (OSError, subprocess.SubprocessError):
            pass
    return d


def _plan_pull(client, o, out, err):
    """th plan pull REF [--run R] [--out D] [--force]: write the bundle files (REQ-F006). Validate all names, stage, then move."""
    d = Path(o.out) if o.out is not None else _pull_default_out(o.ref, err)
    t = _online_task(client, o.ref)
    if (d.exists() or d.is_symlink()) and not o.force:
        raise ThError(f"th: {d} exists; use --force to overwrite the files the bundle lists (nothing else is touched)")
    query, rev = "", None
    if o.run:
        run = _find_run(client, o.run)
        if run.get("task_id") != t["id"]:
            raise ThError(f"th: run {_short(run['id'])} belongs to another task")
        status, data = _call(client, "GET", f"/runs/{run['id']}")
        if status != 200:
            raise _hub_failure(status, data)
        pin = (((data.get("run") or {}).get("snapshot") or {}).get("plan") or {}).get("bundle") or {}
        rev = pin.get("rev")
        if not isinstance(rev, int):
            raise ThError(f"th: run {_short(run['id'])} has no plan bundle")
        query = f"?rev={rev}"
    status, data = _call(client, "GET", f"/tasks/{t['id']}/plan-bundle{query}")
    if status == 404:
        why = f"the bundle rev {rev} that run {_short(run['id'])} pinned is not the current rev (the hub keeps only the current rev)" if rev else "the task has no plan bundle"
        raise ThError(f"th: not_found: {why}")
    if status != 200:
        raise _hub_failure(status, data)
    items = _pull_files(data)
    if d.exists():
        _pull_check_target(d, items)
    d.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".th-pull-", dir=d.parent))
    keep = None
    try:
        _pull_write(stage, items)
        if not d.exists():
            os.rename(stage, d)
            if os.name == "posix":
                os.chmod(d, 0o755)
        else:
            keep = _pull_swap(stage, d, items)
            if keep:
                raise ThError(f"th: pull failed and the old files could not be restored; they are kept in {keep}")
    finally:
        if not keep:
            shutil.rmtree(stage, ignore_errors=True)
    _save_rev(d, t["id"], data["rev"])
    print(f"{_label(t)} plan bundle rev {data['rev']}, {len(items)} files written to {d}", file=out)
    return 0


def _agent_event(o, out, env):
    """th run say|ask: post one event with the run token from the env. Online only; no config file needed."""
    kind, text = o.words[0], " ".join(o.words[1:]).strip()
    status_file = env.get("TASKHUB_STATUS_FILE")
    if not status_file:
        missing = [k for k in ("TASKHUB_URL", "TASKHUB_RUN", "TASKHUB_EPOCH", "TASKHUB_TOKEN") if not env.get(k)]
        if missing:
            raise ThError(f"th: run {kind}: missing env {', '.join(missing)} (set by the worker)")
    if not text:
        raise ThError(f"th: run {kind}: text is required")
    if kind == "ask" and o.kind:
        raise ThError("th: run ask takes no --kind")
    body_kind = "question" if kind == "ask" else o.kind or "thought"
    if kind == "say" and body_kind not in ("thought", "action"):
        raise ThError("th: --kind must be thought or action")
    if status_file:
        if len(text.encode("utf-8")) > 2048:
            raise ThError("th: run text exceeds 2048 bytes")
        try:
            with open(status_file, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps({"kind": body_kind, "text": text}, ensure_ascii=False) + "\n")
        except OSError as exc:
            raise ThError(f"th: run {kind}: cannot write status file: {exc}") from None
        print("asked; the run is in needs-input, exit 0 now" if kind == "ask" else "ok", file=out)
        return 0
    try:
        epoch = int(env["TASKHUB_EPOCH"])
    except ValueError:
        raise ThError("th: TASKHUB_EPOCH must be an integer")
    client = hc.HubClient(env["TASKHUB_URL"], env["TASKHUB_TOKEN"])
    try:
        status, data = _call(client, "POST", f"/runs/{env['TASKHUB_RUN']}/events", {"kind": body_kind, "text": text, "epoch": epoch})
    except ThError as e:
        if hc.REPAIR_MESSAGE in str(e):
            raise ThError("th: the run token was refused")
        raise
    if status != 200:
        raise _hub_failure(status, data)
    print("asked; the run is in needs-input, exit 0 now" if kind == "ask" else "ok", file=out)
    return 0


def cmd_run(client, o, out, err, env=None, **_):
    if o.words[0] in ("say", "ask"):
        return _agent_event(o, out, env if env is not None else os.environ)
    if len(o.words) != 1:
        raise ThError("th run: expected one task ref (or `say` / `ask` with text)")
    body = {}
    if o.at:
        body["run_at"] = parse_at(o.at, client.now(), _local_tz(env))
    for k in ("runner", "agent", "model"):
        if getattr(o, k) is not None:
            body[k] = getattr(o, k)
    t = _online_task(client, o.words[0])
    body["op_id"] = o.op_id or client.new_id()
    path = f"/tasks/{t['id']}/runs"
    try:
        try:
            status, data = client.request("POST", path, body)
        except hc.NetworkError:  # same op_id: the hub returns the run it already made
            status, data = client.request("POST", path, body)
    except hc.NetworkError:
        raise ThError("th: needs network")
    except hc.Unauthorized:
        raise ThError(f"th: {hc.REPAIR_MESSAGE}")
    data = data if isinstance(data, dict) else {}
    if status != 200:
        raise _hub_failure(status, data)
    r = data["run"]
    when = f", at {r['run_at']}" if r.get("run_at") else ""
    print(f"run {_short(r['id'])} {r['state']} for {_label(t)}{when}", file=out)
    return 0


def _run_line(r, codes):
    t = codes.get(r["task_id"])
    parts = [f"{_short(r['id']):<6}", f"{r['state']:<11}", f"{(code_text(t) if t else None) or '-':<5}", r.get("runner") or "-"]
    for k in ("agent", "model"):
        if r.get(k):
            parts.append(f"{k}={r[k]}")
    if r.get("run_at"):
        parts.append(f"run_at={r['run_at']}")
    if r.get("reason"):
        parts.append(f"({r['reason']})")
    return " ".join(parts)


def cmd_runs(client, o, out, err, **_):
    status, data = _call(client, "GET", "/runs?limit=50" + (f"&state={o.state}" if o.state else ""))
    if status != 200:
        raise _hub_failure(status, data)
    try:
        codes = {t["id"]: t for t in client.tasks()}
    except (OSError, KeyError, ValueError):
        codes = {}
    rows = data.get("runs", [])
    print("\n".join(_run_line(r, codes) for r in rows) or "(none)", file=out)
    return 0


def cmd_run_action(client, o, out, err, **_):
    body = None
    if o.cmd == "reject":
        if not (o.reason or "").strip():
            raise ThError("th: reject needs --reason TEXT")
        body = {"reason": o.reason}
    elif o.cmd == "answer":
        text = " ".join(o.text).strip()
        if not text:
            raise ThError("th: answer needs text")
        body = {"text": text}
    run = _find_run(client, o.run)
    status, data = _call(client, "POST", f"/runs/{run['id']}/{o.cmd}", body)
    if status != 200:
        raise _hub_failure(status, data)
    result = data.get("state")
    print(f"run {_short(run['id'])} {result}" if result else f"run {_short(run['id'])} {o.cmd} ok", file=out)
    return 0


def cmd_agent(client, o, out, err, **_):
    out.write(CONTRACT.read_text(encoding="utf-8"))
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="th", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ls")
    a.add_argument("-s", default="active")
    a.add_argument("--section")
    a.add_argument("-q")
    a = sub.add_parser("show")
    a.add_argument("ref")
    a.add_argument("--body", type=int, default=600)
    a = sub.add_parser("add")
    a.add_argument("name")
    a.add_argument("--body")
    a.add_argument("--section")
    a.add_argument("--priority")
    a.add_argument("--due")
    a = sub.add_parser("set")
    a.add_argument("ref")
    a.add_argument("pairs", nargs="+", metavar="k=v")
    a = sub.add_parser("spec").add_subparsers(dest="action", required=True)
    x = a.add_parser("link")
    x.add_argument("ref")
    x.add_argument("--branch")
    x.add_argument("--path")
    a = sub.add_parser("done")
    a.add_argument("ref")
    a = sub.add_parser("note")
    a.add_argument("ref")
    a.add_argument("text", nargs="+")
    a.add_argument("--op-id", help=argparse.SUPPRESS)
    a = sub.add_parser("edit")
    a.add_argument("ref")
    sub.add_parser("sync")
    for kind in ("section", "project"):
        a = sub.add_parser(kind).add_subparsers(dest="action", required=True)
        a.add_parser("ls")
        x = a.add_parser("add")
        x.add_argument("id")
        x.add_argument("label")
        if kind == "section":
            x.add_argument("--icon", required=True)
            x.add_argument("--color", required=True)
        x.add_argument("--set", action="append", metavar="k=json")
        x = a.add_parser("edit")
        x.add_argument("id")
        x.add_argument("--set", action="append", metavar="k=json")
        a.add_parser("archive").add_argument("id")
        if kind == "project":
            x = a.add_parser("onboard")
            x.add_argument("id")
            x.add_argument("--host", default="worker")
            x.add_argument("--gh-repo", dest="gh_repo")
            x.add_argument("--repo")
    a = sub.add_parser("device").add_subparsers(dest="action", required=True)
    x = a.add_parser("add")
    x.add_argument("name")
    x.add_argument("--scope", required=True)
    x = a.add_parser("rotate")
    x.add_argument("name")
    x.add_argument("--now", action="store_true", help="end the old token at once (no 24 h grace)")
    a.add_parser("revoke").add_argument("name")
    a.add_parser("ls")
    a = sub.add_parser("doc")
    a.add_argument("ref")
    a.add_argument("kind", metavar="spec|plan|attach:N")
    a.add_argument("--edit", action="store_true")
    a = sub.add_parser("errors")
    a.add_argument("action", nargs="?", choices=["ack"], default=None)
    a.add_argument("--all", action="store_true", help="also show acked rows")
    a.add_argument("--upto", type=int, default=None, help="ack: highest seq to ack (default: the highest seq)")
    a.add_argument("--since", type=int, default=0, help="only errors with seq above this")
    a = sub.add_parser("conflicts")
    a.add_argument("action", nargs="?", choices=["ls", "keep-hub", "keep-file"], default="ls")
    a.add_argument("seq", nargs="?", type=int)
    a.add_argument("--yes", action="store_true", help="keep-file: apply without asking")
    a = sub.add_parser("delegate")
    a.add_argument("ref")
    for f in ("runner", "agent", "model"):
        a.add_argument("--" + f)
    a = sub.add_parser("ready")
    a.add_argument("ref")
    a = sub.add_parser("run")
    a.add_argument("words", nargs="+", metavar="REF | say TEXT | ask TEXT")
    a.add_argument("--at")
    for f in ("runner", "agent", "model"):
        a.add_argument("--" + f)
    a.add_argument("--kind", help="for `run say`: thought or action")
    a.add_argument("--op-id", help=argparse.SUPPRESS)
    a = sub.add_parser("plan").add_subparsers(dest="action", required=True)
    x = a.add_parser("push")
    x.add_argument("ref")
    x.add_argument("--dir")
    x.add_argument("--cancel", action="store_true")
    x.add_argument("--force", action="store_true")
    x.add_argument("--dry-run", action="store_true", dest="dry_run")
    x.add_argument("--layout", choices=["tier2", "tier3"])
    x.add_argument("--spec-path", dest="spec_path")
    x = a.add_parser("rm")
    x.add_argument("ref")
    x = a.add_parser("pull")
    x.add_argument("ref")
    x.add_argument("--run")
    x.add_argument("--out", default=None)
    x.add_argument("--force", action="store_true")
    a = sub.add_parser("runs")
    a.add_argument("--state")
    for c in ("cancel", "accept", "retry"):
        sub.add_parser(c).add_argument("run")
    a = sub.add_parser("reject")
    a.add_argument("run")
    a.add_argument("--reason")  # checked in cmd_run_action: a missing reason exits 1, not argparse's 2
    a = sub.add_parser("answer")
    a.add_argument("run")
    a.add_argument("text", nargs="+")
    a = sub.add_parser("agent").add_subparsers(dest="action", required=True)
    a.add_parser("contract")
    return p


def main(argv=None, client=None, out=None, err=None, ask=input, editor=run_editor, env=None):
    out = _CleanOut(out or sys.stdout)
    err = _CleanOut(err or sys.stderr)
    o = build_parser().parse_args(argv)
    try:
        if o.cmd == "agent" or (o.cmd == "run" and o.words[0] in ("say", "ask")):
            return cmd_run(None, o, out, err, env=env) if o.cmd == "run" else cmd_agent(None, o, out, err)  # no config, no hub client
        if client is None:
            client = hc.HubClient.from_config(os.environ.get("TH_CONFIG"), state_dir=os.environ.get("TH_STATE_DIR"))
        if o.cmd in ("ls", "show"):
            {"ls": cmd_ls, "show": cmd_show}[o.cmd](client, o, out)
            rc = 0
        else:
            cmds = {"add": cmd_add, "set": cmd_set, "spec": cmd_spec, "done": cmd_done, "note": cmd_note, "edit": cmd_edit, "sync": cmd_sync,
                    "section": cmd_record, "project": cmd_record, "device": cmd_device, "doc": cmd_doc, "errors": cmd_errors, "conflicts": cmd_conflicts,
                    "delegate": cmd_delegate, "ready": cmd_ready, "plan": cmd_plan, "run": cmd_run, "runs": cmd_runs, "cancel": cmd_run_action,
                    "accept": cmd_run_action, "reject": cmd_run_action, "retry": cmd_run_action, "answer": cmd_run_action}
            rc = cmds[o.cmd](client, o, out, err, ask=ask, editor=editor, env=env)
        for w in client.warnings:
            print(f"th: warning: {w}", file=err)
        return rc
    except ThError as e:
        print(e, file=err)
        return 1
    except (OSError, KeyError, ValueError) as e:
        print(f"th: cannot read config or data: {e}", file=err)
        return 1
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
