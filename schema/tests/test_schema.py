"""Tests for the schema package (T003). Run: python -m pytest -q schema"""
import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

SCHEMA_DIR = Path(__file__).resolve().parent.parent
REPO = SCHEMA_DIR.parent
FIXTURES = SCHEMA_DIR / "fixtures"


def load(name):
    return json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))


def load_no_dupes(name):
    def hook(pairs):
        keys = [k for k, _ in pairs]
        assert len(keys) == len(set(keys)), f"duplicate key in {name}: {keys}"
        return dict(pairs)

    return json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"), object_pairs_hook=hook)


@pytest.fixture(scope="module")
def legacy():
    """Label and field lists of the old reference tool, frozen in schema/vectors/legacy_labels.json."""
    d = json.loads((SCHEMA_DIR / "vectors" / "legacy_labels.json").read_text(encoding="utf-8"))
    return type("Frozen", (), {"LABELS": d["labels"], "FIELDS": d["fields"]})


@pytest.fixture(scope="module")
def task_validator():
    schema = load("task.schema.json")
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


# 3.1b field list, written out by hand from docs/SPEC.md (not read from write_table.json).
SPEC_31B_FIELDS = [
    "section", "priority", "due",
    "name", "status", "size", "profile", "remind", "on_deck", "done_when", "next_action",
    "last_worked", "project",
    "private",
    "delegate", "runner", "agent", "checks", "run_at", "blocked_by",
    "model",
    "spec_branch", "spec_path",
    "body", "notes", "docs", "column", "inbox", "id", "created",
    "code", "rev", "updated", "body_rev", "notion_id", "completed_on", "deleted_at",
]
SPEC_31B_SET_FIELDS = SPEC_31B_FIELDS[:23]


# AC-001
def test_enums_equal_legacy_labels(legacy, task_validator):
    props = task_validator.schema["properties"]
    for field in ("status", "priority", "size", "profile"):
        enum = [v for v in props[field]["enum"] if v is not None]
        assert enum == list(legacy.LABELS[field]), field
        assert None in props[field]["enum"], f"{field} must allow null"
    seeds = task_validator.schema["$defs"]["section_seed_ids"]["enum"]
    assert seeds == list(legacy.LABELS["section"])


def test_task_fields_cover_legacy_fields(legacy, task_validator):
    props = set(task_validator.schema["properties"])
    # `at` is a legacy file-merge map; the hub derives it from the changes table.
    missing = set(legacy.FIELDS) - props - {"at"}
    assert not missing, missing


# AC-002
def test_write_table_has_each_31b_field_exactly_once():
    table = load_no_dupes("write_table.json")
    names = [e["field"] for e in table["fields"]]
    assert sorted(names) == sorted(SPEC_31B_FIELDS)
    assert len(names) == len(set(names))
    for e in table["fields"]:
        assert e["path"] in {"set", "endpoint", "hub", "create"}
        assert isinstance(e["offline"], bool)
        assert e["scopes"] and set(e["scopes"]) <= set(table["scopes"])
        if e["path"] == "endpoint":
            assert e["endpoint"]


def test_write_table_scopes_and_offline_rules():
    by = {e["field"]: e for e in load("write_table.json")["fields"]}
    assert by["model"]["scopes"] == ["owner"]
    assert by["model"]["freeze"] is False
    assert by["private"]["value_scopes"] == {"false": ["owner"]}
    assert by["private"]["freeze_denied_values"] == [False]
    offline = sorted(f for f, e in by.items() if e["offline"])
    assert offline == sorted(["section", "priority", "due", "id", "created"])
    set_fields = [f for f, e in by.items() if e["path"] == "set"]
    assert sorted(set_fields) == sorted(SPEC_31B_SET_FIELDS)
    freeze = sorted(f for f, e in by.items() if e["freeze"])
    assert freeze == sorted(f for f in SPEC_31B_SET_FIELDS if f != "model")
    for f in ("spec_branch", "spec_path"):
        assert {k: by[f][k] for k in ("path", "scopes", "offline", "freeze")} == {
            "path": "set", "scopes": ["owner", "device", "web"], "offline": False, "freeze": True,
        }, f
    for f in ("code", "rev", "updated", "body_rev", "notion_id", "completed_on", "inbox"):
        assert by[f]["scopes"] == ["hub"], f


def test_op_field_enum_equals_write_table_set_fields():
    records = load("records.schema.json")
    enum = records["$defs"]["set_field_names"]["enum"]
    table = [e["field"] for e in load("write_table.json")["fields"] if e["path"] == "set"]
    assert sorted(enum) == sorted(table)


# AC-003
VALID = sorted(p.name for p in FIXTURES.glob("valid_*.json"))
INVALID = sorted(p.name for p in FIXTURES.glob("invalid_*.json"))


def test_fixture_counts():
    assert len(VALID) == 5
    assert len(INVALID) == 3


@pytest.mark.parametrize("name", VALID)
def test_valid_fixture_passes(task_validator, name):
    doc = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    errors = sorted(task_validator.iter_errors(doc), key=str)
    assert not errors, [e.message for e in errors]


@pytest.mark.parametrize("name", INVALID)
def test_invalid_fixture_fails(task_validator, name):
    doc = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert list(task_validator.iter_errors(doc)), name


def test_invalid_fixtures_fail_for_the_named_reason(task_validator):
    def failing_paths(name):
        doc = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        return [e for e in task_validator.iter_errors(doc)]

    errs = failing_paths("invalid_priority.json")
    assert any(list(e.path) == ["priority"] for e in errs)
    errs = failing_paths("invalid_name_257.json")
    assert any(list(e.path) == ["name"] and e.validator == "maxLength" for e in errs)
    errs = failing_paths("invalid_unknown_field.json")
    assert any(e.validator == "additionalProperties" and "colour" in e.message for e in errs)


def test_name_limit_boundary(task_validator):
    doc = json.loads((FIXTURES / "valid_plain.json").read_text(encoding="utf-8"))
    doc["name"] = "x" * 200
    assert not list(task_validator.iter_errors(doc))
    doc["name"] = ""
    assert list(task_validator.iter_errors(doc))


def test_records_schema_is_valid_and_ops_validate():
    records = load("records.schema.json")
    Draft202012Validator.check_schema(records)
    root = {"$schema": records["$schema"], "$defs": records["$defs"]}
    op = Draft202012Validator({**root, "$ref": "#/$defs/op"})
    ulid = "01JD7QX3B5M8T0Q7K2M9A1B2C3"
    base = {"op_id": ulid, "task": ulid, "client_at": "2026-11-11T09:02:11.120Z", "schema": 1}
    assert op.is_valid({**base, "kind": "set", "field": "section", "old": "working", "new": "pending"})
    assert op.is_valid({**base, "kind": "create", "fields": {"name": "look into cheaper VPS"}})
    assert not op.is_valid({**base, "kind": "set", "field": "body", "old": "a", "new": "b"})
    assert not op.is_valid({**base, "kind": "set", "field": "code", "old": 1, "new": 2})
    assert not op.is_valid({**base, "kind": "create", "fields": {"priority": "high"}})
    assert not op.is_valid({**base, "kind": "delete"})
    for key in ("section", "project", "column"):
        assert Draft202012Validator({**root, "$ref": f"#/$defs/{key}"}).schema


def test_project_plan_dir_vectors():
    records = load("records.schema.json")
    root = {"$schema": records["$schema"], "$defs": records["$defs"]}
    v = Draft202012Validator({**root, "$ref": "#/$defs/project"})
    base = {"id": "demo", "label": "Demo", "default_runner": None, "order": 1, "archived": False}
    assert v.is_valid({**base, "plan_dir": None})
    assert v.is_valid({**base, "plan_dir": ".scratch/x"})
    assert not v.is_valid({**base, "plan_dir": 5})


# AC-004
def test_limits_values():
    lim = load("limits.json")
    assert lim["schema_version"] == 1
    assert lim["ops_per_request"] == 40
    assert lim["name_chars"] == 256
    assert lim["text_bytes"] == 2048
    assert lim["body_bytes"] == 65536
    assert lim["doc_bytes"] == 65536
    assert lim["note_bytes"] == 8192
    assert lim["spec_plus_plan_bytes"] == 32768
    assert lim["plan_max_steps"] == 12
    assert lim["page"] == {
        "tasks": {"default": 200, "max": 500},
        "changes": {"default": 200, "max": 1000},
        "runs": {"default": 50, "max": 100},
    }
    assert lim["name_regex"] == "^[A-Za-z0-9][A-Za-z0-9.:-]{0,63}$"
    assert lim["receipt_days"] == 90
    assert lim["outbox_max_age_days"] == 60
    assert lim["receipt_days"] > lim["outbox_max_age_days"]
    assert lim["key_like_doc"]


def test_name_regex_cases():
    rx = re.compile(load("limits.json")["name_regex"])
    for ok in ("runner-a", "runner-b", "claude-plan", "a", "demo", "x.y:z-1", "A" * 64):
        assert rx.match(ok), ok
    for bad in ("", "-x", ".x", "a b", "A" * 65, "a/b"):
        assert not rx.match(bad), bad


def test_key_like_regex():
    rx = re.compile(load("limits.json")["key_like_regex"])
    rows = load("vectors/key_like.json")["rows"]
    assert len(rows) >= 30
    for row in rows:
        assert bool(rx.search(row["text"])) is row["flagged"], row["name"]


# AC-005
def canon(items):
    return json.dumps(sorted(set(items)), separators=(",", ":"), ensure_ascii=False)


def is_canonical(text):
    try:
        items = json.loads(text)
    except ValueError:
        return False
    return isinstance(items, list) and text == canon(items) and len(items) == len(set(items))


def test_canonical_json_vectors():
    spec = load("limits.json")["json_canonical"]
    assert spec["separators"] == [",", ":"] and spec["sorted"] and spec["unique"]
    assert set(spec["applies_to"]) == {"checks", "blocked_by"}
    vectors = spec["vectors"]
    assert '["lint","unit"]' in vectors["canonical"]
    assert '["lint", "unit"]' in vectors["not_canonical"]
    assert '["lint","lint","unit"]' in vectors["not_canonical"]
    for text in vectors["canonical"]:
        assert is_canonical(text), text
    for text in vectors["not_canonical"]:
        assert not is_canonical(text), text
    for case in vectors["normalize"]:
        assert canon(case["input"]) == case["output"]
        assert is_canonical(case["output"])


def test_key_like_name_regex_is_the_prefix_part():
    lim = load("limits.json")
    full, name = lim["key_like_regex"], lim["key_like_name_regex"]
    assert full.startswith(name[:-1] + "|")
    rx = re.compile(name)
    assert not rx.search("tasks/T004-push-guards-revs-race-active-run.md")
    assert not rx.search("ab12" * 10)
    assert rx.search("gh" + "p_" + "Q1" * 15)


HEX32_ALONE = r"(?<![A-Za-z0-9_])[A-Fa-f0-9]{32,39}(?![A-Za-z0-9_])"


def test_hex32_alternative_alone_skips_hex40_and_hex64():
    rx = re.compile(HEX32_ALONE)
    assert HEX32_ALONE in load("limits.json")["key_like_regex"]
    assert rx.search("d41d8cd98f00b204e9800998ecf8427e")
    assert rx.search("a" * 33) and rx.search("a" * 39)
    assert not rx.search("a" * 40) and not rx.search("0123456789abcdef" * 4)
    assert not rx.search("a" * 31)


def test_key_like_linear_time_python():
    """Best of 3 runs under a 2 s bound: a quadratic regex needs minutes on 60 KB, a loaded CI box needs well under 2 s."""
    import time
    rx = re.compile(load("limits.json")["key_like_regex"])
    for run in ("a" * 61440, "aB1" * 20480, "a1-" * 20480, "eyJ" * 20480, "0123456789abcdef" * 3840):
        best = float("inf")
        for _ in range(3):
            t0 = time.perf_counter()
            rx.search(run)
            best = min(best, time.perf_counter() - t0)
        assert best < 2.0, run[:6]
