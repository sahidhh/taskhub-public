"""Write the hub as a task tree in today's legacy task-folder format.

Usage:
    python export/export.py --url https://hub.example --token-file FILE --out DIR [--include-private]
The token file holds one service:export token. The tool never prints it.

Layout under DIR:
    <id>-<slug>/task.md, spec.md, plan.md, attachments/<name>   live tasks
    <id>-<slug>/plan-bundle/<name>, plan-bundle.json             a non-private task with a plan bundle
    <id>-<slug>/run.md                                           read-only table of runs; only for a task with runs
    _deleted/<id>-<slug>/...                                     soft-deleted tasks (the legacy loader skips `_`)
    _private.txt                                                 one line per private task: code and id
Private tasks get no folder unless --include-private (a local folder, never pushed). A private task that
is also deleted is treated as private.
The tool fetches every page first and writes after, so a failed fetch leaves DIR unchanged. It removes only
folders it could have written (name `<26-char ULID>-*`) that are no longer in the export.
Exit codes: 0 done, 2 setup or hub failure.
"""
import argparse
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ULID_DIR = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}-")
HERE = Path(__file__).resolve().parent


def _load_format():
    spec = importlib.util.spec_from_file_location("taskhub_export_format", HERE / "format.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fmt = _load_format()


def _load_key_rx():
    """The shared key regex (schema/limits.json key_like_regex). None if it cannot be read: bundles are then skipped."""
    try:
        return re.compile(json.loads((HERE.parent / "schema" / "limits.json").read_text(encoding="utf-8"))["key_like_regex"])
    except (OSError, ValueError, KeyError, re.error):
        return None


KEY_RX = _load_key_rx()


ExportError = fmt.ExportError  # one class: render_task raises it too


def check_hub_url(url, allow_http=False):
    """Refuse a hub URL that is not https, unless the host is loopback or allow_http is set."""
    u = urllib.parse.urlparse(url)
    if u.scheme == "https" or (allow_http and u.scheme == "http"):
        return
    host = (u.hostname or "").lower()
    loopback = host == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if u.scheme == "http" and loopback:
        return
    raise ExportError("refused: the hub URL must use https (or a loopback host). Use --allow-http to override.")


def warn_token_mode(path, warn):
    """Warn once if a token file is group or world readable (POSIX only)."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return
    if os.name == "posix" and mode & 0o077:
        warn(f"warning: token file {path} is readable by group or others (mode {mode & 0o777:o}). Run chmod 600.")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A hub never redirects an API call. Refuse, so the bearer token never goes to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"hub sent a redirect (HTTP {code}); refused")


def http_get(url, token):
    """GET JSON. Returns (status, parsed body). The token goes only in the Authorization header."""
    req = urllib.request.Request(url, headers={"authorization": f"Bearer {token}", "user-agent": "taskhub/1.0"}, method="GET")
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")
        except ValueError:
            return e.code, {}


def fetch_all(base_url, token, get=http_get):
    """Every export entry, page by page. Raises ExportError on a hub refusal or a repeated cursor."""
    entries, cursor, seen = [], None, set()
    while True:
        url = base_url.rstrip("/") + "/v1/export"
        if cursor:
            url += "?cursor=" + urllib.parse.quote(cursor, safe="")
        status, body = get(url, token)
        if status != 200:
            msg = f"hub refused the export: HTTP {status} {body.get('error', '')} {body.get('message', '')}"
            raise ExportError(msg.rstrip())
        tasks = body.get("tasks") if isinstance(body, dict) else None
        if not isinstance(tasks, list):
            raise ExportError("hub reply has no tasks list.")
        entries.extend(tasks)
        cursor = body.get("next_cursor")
        if not cursor:
            return entries
        if cursor in seen:
            raise ExportError("hub returned the same cursor twice.")
        seen.add(cursor)


ATTACH_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}")


def safe_attach_name(name):
    """True if `name` is a safe attachment file name. Never trust the hub (U1): a name may not start with a dot (`.git`, `..`)."""
    return isinstance(name, str) and ATTACH_NAME.fullmatch(name) is not None


def _warn_stderr(msg):
    print(msg, file=sys.stderr)


def doc_map(docs, warn=_warn_stderr, task_id=""):
    """{kind: text}. A doc with a bad attachment name is skipped with a warning; it never aborts the export."""
    out = {}
    for d in docs or []:
        if d["kind"] == "attach":
            if not safe_attach_name(d.get("name")):
                warn(f"warning: skipped doc with unsafe attachment name {d.get('name')!r} on task {task_id or '?'}")
                continue
            out[f"attach:{d['name']}"] = d["text"]
        else:
            out[d["kind"]] = d["text"]
    return out


def render_entry(entry, warn=_warn_stderr):
    """{relpath: text} for one export entry. Paths start with the task folder name."""
    record = dict(entry["record"])
    record["body"] = entry.get("body") or ""
    files = fmt.render_task(record, doc_map(entry.get("docs"), warn, entry["record"].get("id", "")), entry.get("at") or {})
    folder = next(iter(files)).split("/", 1)[0]
    if entry.get("runs"):
        files[folder + "/run.md"] = render_runs(entry["runs"])
    flag = entry.get("private", entry["record"].get("private"))
    if flag is False and isinstance(entry.get("plan_bundle"), dict):  # a private task never exports a bundle, even with --include-private
        files.update(fmt.render_plan_bundle(folder, entry["plan_bundle"], KEY_RX, warn))
    for rel in files:
        parts = rel.split("/")
        if ".." in parts or rel.startswith("/") or "\\" in rel or ":" in rel.split("/", 1)[0]:
            raise ExportError(f"unsafe path from the hub: {rel!r}")
    return files


def _cell(v):
    """One markdown table cell: empty for null, no pipe or line break."""
    s = "" if v is None else str(v)
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_runs(runs):
    """run.md text (A-08): a read-only markdown table of the runs of one task. Old code ignores the file."""
    lines = ["# Runs (read-only: written by the exporter, never edit)", "",
             "| run | state | result | branch | checkpoints |", "|---|---|---|---|---|"]
    for r in runs:
        lines.append(
            f"| {_cell(str(r['id'])[-6:])} | {_cell(r.get('state'))} | {_cell(r.get('result'))} | {_cell(r.get('branch'))} "
            f"| {int(r.get('cp_done') or 0)}/{int(r.get('cp_total') or 0)} |"
        )
    return "\n".join(lines) + "\n"


def private_line(record):
    code = fmt.export_code(record.get("code")) or "-"
    return f"{code} {record['id']}"


def plan(entries, include_private, warn=_warn_stderr):
    """(files, private_lines): files = {relpath under out: text}."""
    files, lines, warned = {}, [], False
    for e in entries:
        record = e["record"]
        flag = e.get("private", record.get("private"))
        if flag is None and not warned:
            warn("warning: an entry has no `private` key; treated as private (fail closed).")
            warned = True
        if flag is not False:
            lines.append(private_line(record))
            if not include_private:
                continue
        deleted = e.get("deleted_at") or record.get("deleted_at")
        prefix = "_deleted/" if deleted else ""
        for rel, text in render_entry(e, warn).items():
            files[prefix + rel] = text
    lines.sort(key=lambda s: s.split(" ", 1)[1])
    return files, lines


def _mkdirs(out, parent, private):
    """Make `parent` and its parents below `out`. Mode 0700 for private, 0755 otherwise (POSIX)."""
    mode = 0o700 if private else 0o755
    todo = []
    d = parent
    while d != out and not d.is_dir():
        todo.append(d)
        d = d.parent
    for d in reversed(todo):
        d.mkdir()
        os.chmod(d, mode)


def _write(path, text, out=None, private=False):
    """Atomic write: temp file in the same folder, then os.replace. Mode 0600 for private, 0644 otherwise."""
    data = text.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        return
    _mkdirs(Path(out) if out else path.parent, path.parent, private)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-export-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600 if private else 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _folder_key(rel):
    parts = rel.split("/")
    return "/".join(parts[:2]) if parts[0] == "_deleted" else parts[0]


def _our_folders(out):
    """(key, path) of every folder this tool could have written."""
    found = []
    for root, prefix in ((out, ""), (out / "_deleted", "_deleted/")):
        if root.is_dir():
            found += [(prefix + p.name, p) for p in root.iterdir() if p.is_dir() and ULID_DIR.match(p.name)]
    return found


MASS_DELETE_MIN = 3  # a small repo may lose one or two folders without a flag


def write_tree(out, files, lines, allow_shrink=False, private=False):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    if private:
        os.chmod(out, 0o700)
    want = {_folder_key(rel) for rel in files}
    existing = _our_folders(out)
    stale = [(k, f) for k, f in existing if k not in want]
    if stale and not allow_shrink and len(stale) >= MASS_DELETE_MIN and len(stale) * 2 > len(existing):
        raise ExportError(f"refused: the export would delete {len(stale)} of {len(existing)} task folders. "
                          "If this is right, run once by hand: python3 /opt/taskhub/export/nightly.py --allow-shrink ... (see docs/self-hosting.md).")
    for key, folder in stale:
        shutil.rmtree(folder)
    for rel, text in files.items():
        _write(out / rel, text, out, private)
    # Remove files of a kept folder that the export no longer has (a dropped attachment).
    for key, folder in _our_folders(out):
        for f in [p for p in folder.rglob("*") if p.is_file()]:
            if f"{key}/{f.relative_to(folder).as_posix()}" not in files:
                f.unlink()
        for d in sorted((p for p in folder.rglob("*") if p.is_dir()), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
    _write(out / "_private.txt", "".join(line + "\n" for line in lines), out, private)


def main(argv=None, get=http_get, out=sys.stdout, err=sys.stderr):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--include-private", action="store_true", help="local folder only; never push it")
    ap.add_argument("--allow-http", action="store_true", help="allow a plain http hub URL (sends the token in clear text)")
    ap.add_argument("--allow-shrink", action="store_true", help="allow the export to delete more than half of the task folders")
    args = ap.parse_args(argv)
    try:
        check_hub_url(args.url, args.allow_http)
    except ExportError as e:
        print(str(e), file=err)
        return 2
    warn_token_mode(args.token_file, lambda m: print(m, file=err))
    try:
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
    except OSError as e:
        print(f"cannot read the token file: {e.strerror}", file=err)
        return 2
    if not token:
        print("the token file is empty.", file=err)
        return 2
    try:
        entries = fetch_all(args.url, token, get)
        files, lines = plan(entries, args.include_private, lambda m: print(m, file=err))
        write_tree(args.out, files, lines, args.allow_shrink, args.include_private)
    except ExportError as e:
        print(str(e), file=err)
        return 2
    except (urllib.error.URLError, OSError) as e:
        print(f"export failed: {type(e).__name__}", file=err)
        return 2
    mode = "included" if args.include_private else "left out"
    print(f"exported {len(entries)} tasks, {len(lines)} private ({mode})", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
