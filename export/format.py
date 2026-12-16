"""Render one hub task as files in today's legacy task-folder format. Stdlib only.

render_task(record, docs, at) -> {relpath: text}
  record: a task as the hub stores it (schema/task.schema.json). `code` is an int or None.
  docs:   {"spec": text, "plan": text, "attach:<name>": text}. Missing kinds write no file.
  at:     {field: ISO ms Z time}, the per-field last-write map of the legacy task-folder format.

Output is byte-identical to the legacy dump function for the same frontmatter:
  <id>-<slug>/task.md            frontmatter, then the body
  <id>-<slug>/spec.md, plan.md   docs
  <id>-<slug>/attachments/<name> attach:<name> docs
Frontmatter keys: the legacy FIELDS first (in legacy order), then the new hub fields in schema order.
Extra keys are written even when null, so every field of the record survives a round trip.
"""
import hashlib
import json
import re
import unicodedata
from pathlib import Path

# The legacy FIELDS list. `body` is not in the frontmatter.
LEGACY_FIELDS = [
    "id", "code", "name", "status", "section", "priority", "size", "profile", "due", "remind",
    "on_deck", "done_when", "next_action", "last_worked", "completed_on", "created", "updated", "at",
    "notion_id",
]
# New hub fields, in the order of schema/task.schema.json (without body).
EXTRA_FIELDS = [
    "project", "inbox", "private", "deleted_at", "delegate", "runner", "agent", "model", "column",
    "run_at", "blocked_by", "checks", "spec_branch", "spec_path", "body_rev", "rev",
]


def slug(name):
    """The legacy slug function."""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40].strip("-")
    return s or "untitled"


def _enc(key, value):
    """The legacy value encoder."""
    if key == "at":
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(value, ensure_ascii=False)


def export_code(code):
    """The export writes the string "#%03d"; null stays null."""
    return None if code is None else "#%03d" % code


def frontmatter(record, at):
    fm = {}
    for key in LEGACY_FIELDS:
        if key == "at":
            fm["at"] = dict(at)
        elif key == "code":
            fm["code"] = export_code(record.get("code"))
        else:
            fm[key] = record.get(key)
    for key in EXTRA_FIELDS:
        fm[key] = record.get(key)
    return fm


class ExportError(Exception):
    pass


def dump(fm, body):
    """The legacy dump function."""
    keys = [k for k in LEGACY_FIELDS if k in fm] + [k for k in fm if k not in LEGACY_FIELDS]
    head = "".join(f"{k}: {_enc(k, fm[k])}\n" for k in keys)
    return "---\n" + head + "---\n" + body


ATTACH_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}")
ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")  # schema/records.schema.json $defs.ulid


def render_task(record, docs, at):
    if not isinstance(record.get("id"), str) or not ULID.fullmatch(record["id"]):
        raise ExportError(f"refused: task id {str(record.get('id'))[:40]!r} is not a ULID")
    folder = f"{record['id']}-{slug(record['name'])}"
    files = {f"{folder}/task.md": dump(frontmatter(record, at), record.get("body") or "")}
    for kind in sorted(docs or {}):
        if kind in ("spec", "plan"):
            files[f"{folder}/{kind}.md"] = docs[kind]
        elif kind.startswith("attach:"):
            name = kind[len("attach:"):]
            if not ATTACH_NAME.fullmatch(name):
                raise ExportError(f"refused: attachment name {name[:40]!r} is not a safe file name")
            files[f"{folder}/attachments/{name}"] = docs[kind]
        else:
            raise ValueError(f"unknown doc kind: {kind!r}")
    return files


_SEG = r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}"
BUNDLE_NAME = re.compile(rf"{_SEG}(?:/{_SEG}){{0,3}}")
BUNDLE_NAME_MAX = 160  # schema/limits.json plan_path_chars


def safe_bundle_name(name):
    """The hub's name rule (hub/src/logic/bundle.ts isBundleName): never `..`, never absolute, never a dot-start segment."""
    return isinstance(name, str) and len(name) <= BUNDLE_NAME_MAX and BUNDLE_NAME.fullmatch(name) is not None


def _name_rx():
    """schema/limits.json key_like_name_regex, the regex the hub uses at push for file names. None if unreadable (fail closed)."""
    try:
        path = Path(__file__).resolve().parent.parent / "schema" / "limits.json"
        return re.compile(json.loads(path.read_text(encoding="utf-8"))["key_like_name_regex"])
    except (OSError, ValueError, KeyError, re.error):
        return None


def render_plan_bundle(folder, pb, key_rx, warn):
    """{relpath: text} for one bundle: <folder>/plan-bundle/<name> and <folder>/plan-bundle.json (no time stamps).

    A file is skipped, with a warning that names it by index (file #i), never by name or text, and left out of the
    manifest when: its name is unsafe or key-like, its text matches `key_rx` now, or its name clashes with another
    file (a file where another needs a folder). `key_rx` or the name regex unknown: no file is written (fail closed).
    """
    name_rx = _name_rx()
    files, listed, taken = {}, [], set()
    entries = [(i, f.get("name"), f.get("text")) for i, f in enumerate(pb.get("files") or [])]
    for i, name, text in sorted(entries, key=lambda e: (e[1] if isinstance(e[1], str) else "", e[0])):
        if not safe_bundle_name(name) or not isinstance(text, str):
            warn(f"warning: skipped plan-bundle file #{i} on {folder}: unsafe name")
            continue
        if key_rx is None or name_rx is None or name_rx.search(name) or key_rx.search(text):
            warn(f"warning: skipped plan-bundle file #{i} on {folder}: key-like name or text")
            continue
        low = name.lower()
        parts = low.split("/")
        if low in taken or any("/".join(parts[:k]) in taken for k in range(1, len(parts))) or any(t.startswith(low + "/") for t in taken):
            warn(f"warning: skipped plan-bundle file #{i} on {folder}: name clashes with another file")
            continue
        taken.add(low)
        files[f"{folder}/plan-bundle/{name}"] = text
        listed.append({"name": name, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "size": len(text.encode("utf-8"))})
    listed.sort(key=lambda x: x["name"])
    man = {"rev": pb.get("rev"), "layout": pb.get("layout"), "spec_path": pb.get("spec_path"), "sha256": pb.get("sha256"),
           "manifest": pb.get("manifest"), "files": listed}
    files[f"{folder}/plan-bundle.json"] = json.dumps(man, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return files
