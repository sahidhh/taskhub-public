"""Validate a task record or one `set` op value. Stdlib only.

validate_task(record)        -> sorted list of error codes ([] = valid)
validate_field(field, value) -> sorted list of error codes ([] = valid)
Codes: "invalid", "too_large", "invalid_field". They are the codes of `rejected:<code>`.

Same rules as hub/src/logic/validate.ts. Both pass schema/vectors/validation.json.
Enums, limits and the set-field list come from the generated constants.
"""
import importlib.util
import json
import re
from pathlib import Path


def _load_consts():
    path = Path(__file__).resolve().parent / "generated" / "schema_consts.py"
    spec = importlib.util.spec_from_file_location("taskhub_cli_schema_consts", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


C = _load_consts()


def _load_bundle():
    path = Path(__file__).resolve().parent / "bundle.py"
    spec = importlib.util.spec_from_file_location("taskhub_cli_validate_bundle", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_B = _load_bundle()

PATTERNS = {
    "ulid": r"^[0-9A-HJKMNP-TV-Z]{26}$",
    "iso_ms_z": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$",
    "date": r"^\d{4}-\d{2}-\d{2}$",
    "utc_datetime": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,3})?Z$",
}
_RX = {k: re.compile(v, re.ASCII) for k, v in PATTERNS.items()}
_NAME_RX = re.compile(C.NAME_REGEX, re.ASCII)

# Spec branch rule (spec-branch-plan, Reserved / Protected Branch Rule). The worker also rejects the project base branch.
_BRANCH_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", re.ASCII)
RESERVED_BRANCHES = frozenset({"main", "master", "HEAD"})


def is_valid_spec_branch(v):
    return (
        isinstance(v, str)
        and _BRANCH_RX.fullmatch(v) is not None
        and not any(bad in v for bad in ("..", "//", "/.", "@{"))
        and not v.endswith((".", "/", ".lock"))
        and v not in RESERVED_BRANCHES
        and not v.startswith("impl/")
    )


def is_valid_spec_path(v):
    return isinstance(v, str) and _B.is_bundle_name(v) and _B.NAME_KEY_RX.search(v) is None

# kind per task field. A test keeps this table equal to the generated FIELDS.
KINDS = {
    "id": "ulid", "code": "code", "name": "name",
    "status": "enum", "section": "ref", "priority": "enum", "size": "enum", "profile": "enum",
    "due": "due", "remind": "remind", "on_deck": "bool",
    "done_when": "text", "next_action": "text", "last_worked": "last_worked",
    "completed_on": "date", "created": "iso", "updated": "iso", "notion_id": "text",
    "project": "ref", "inbox": "bool", "private": "bool", "deleted_at": "iso_null",
    "delegate": "delegate", "runner": "ref", "agent": "text", "model": "text", "column": "ref",
    "run_at": "iso_null", "blocked_by": "ulids", "checks": "refs",
    "spec_branch": "spec_branch", "spec_path": "spec_path",
    "body": "body", "body_rev": "nonneg", "rev": "pos",
}
assert set(KINDS) == set(C.FIELDS), "validate.py KINDS is out of step with schema/gen.py output"


def _is_int(v):
    return type(v) is int


def _match(name, v):
    return isinstance(v, str) and _RX[name].fullmatch(v) is not None


def _nbytes(s):
    return len(s.encode("utf-8"))


def _list_ok(items, item_ok):
    return isinstance(items, list) and all(item_ok(i) for i in items) and len(set(items)) == len(items)


def _canonical(items):
    return json.dumps(sorted(set(items)), separators=(",", ":"), ensure_ascii=False)


def _check(field, kind, v, as_text):
    """Return None, "invalid" or "too_large". as_text: list fields arrive as canonical JSON text."""
    if kind == "ulid":
        return None if _match("ulid", v) else "invalid"
    if kind == "code":
        return None if v is None or (_is_int(v) and v >= 1) else "invalid"
    if kind == "name":
        if not isinstance(v, str) or len(v) == 0:
            return "invalid"
        return "too_large" if len(v) > C.LIMITS["nameChars"] else None
    if kind == "enum":
        return None if v is None or (isinstance(v, str) and v in C.ENUMS[field]) else "invalid"
    if kind == "ref":
        return None if v is None or (isinstance(v, str) and _NAME_RX.fullmatch(v)) else "invalid"
    if kind == "due":
        return None if v is None or _match("date", v) or _match("utc_datetime", v) else "invalid"
    if kind == "remind":
        return None if v is None or _match("utc_datetime", v) else "invalid"
    if kind == "last_worked":
        return None if v is None or _match("iso_ms_z", v) or _match("date", v) else "invalid"
    if kind == "date":
        return None if v is None or _match("date", v) else "invalid"
    if kind == "iso":
        return None if _match("iso_ms_z", v) else "invalid"
    if kind == "iso_null":
        return None if v is None or _match("iso_ms_z", v) else "invalid"
    if kind == "bool":
        return None if type(v) is bool else "invalid"
    if kind == "spec_branch":
        return None if v is None or is_valid_spec_branch(v) else "invalid"
    if kind == "spec_path":
        return None if v is None or is_valid_spec_path(v) else "invalid"
    if kind == "delegate":
        return None if v is None or v is True else "invalid"
    if kind == "text":
        if v is None:
            return None
        if not isinstance(v, str):
            return "invalid"
        return "too_large" if _nbytes(v) > C.LIMITS["textBytes"] else None
    if kind == "body":
        if not isinstance(v, str):
            return "invalid"
        return "too_large" if _nbytes(v) > C.LIMITS["bodyBytes"] else None
    if kind == "nonneg":
        return None if _is_int(v) and v >= 0 else "invalid"
    if kind == "pos":
        return None if _is_int(v) and v >= 1 else "invalid"
    if kind in ("ulids", "refs"):
        item_ok = (lambda i: _match("ulid", i)) if kind == "ulids" else (
            lambda i: isinstance(i, str) and _NAME_RX.fullmatch(i) is not None
        )
        items = v
        if as_text:
            if not isinstance(v, str):
                return "invalid"
            try:
                items = json.loads(v)
            except ValueError:
                return "invalid"
            if not _list_ok(items, item_ok) or v != _canonical(items):
                return "invalid"
            return None
        return None if _list_ok(items, item_ok) else "invalid"
    raise AssertionError(kind)


def validate_task(record):
    if not isinstance(record, dict):
        return ["invalid"]
    errors = set()
    for key in record:
        if key not in KINDS:
            errors.add("invalid_field")
    for key in C.REQUIRED_FIELDS:
        if key not in record:
            errors.add("invalid")
    for key, value in record.items():
        if key in KINDS:
            code = _check(key, KINDS[key], value, as_text=False)
            if code:
                errors.add(code)
    return sorted(errors)


def validate_field(field, value):
    """Validate the `new` (or `old`) value of a `set` op for `field`."""
    if not isinstance(field, str) or field not in C.SET_FIELDS:
        return ["invalid_field"]
    code = _check(field, KINDS[field], value, as_text=True)
    return [code] if code else []
