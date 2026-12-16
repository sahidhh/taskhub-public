"""Tests for cli/validate.py against schema/vectors/validation.json."""
import importlib.util
import json
from collections import Counter
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent.parent
VECTORS = json.loads((ROOT / "schema" / "vectors" / "validation.json").read_text(encoding="utf-8"))
CASES = VECTORS["cases"]
IDS = [c["name"] for c in CASES]


def load_validate():
    spec = importlib.util.spec_from_file_location("taskhub_cli_validate", ROOT / "cli" / "validate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = load_validate()


def run(case):
    if case["kind"] == "task":
        return V.validate_task(case["input"])
    return V.validate_field(case["input"]["field"], case["input"]["value"])


# case 1
@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_vector(case):
    errors = run(case)
    assert errors == case["errors"]
    assert (errors == []) == case["valid"]


# case 4
def test_at_least_two_invalid_cases_per_error_code():
    counts = Counter()
    for case in CASES:
        if not case["valid"]:
            counts.update(case["errors"])
    for code in ("invalid", "too_large", "invalid_field"):
        assert counts[code] >= 2, (code, counts)


def test_both_kinds_and_valid_cases_are_present():
    kinds = {c["kind"] for c in CASES}
    assert kinds == {"task", "field"}
    assert sum(c["valid"] for c in CASES) >= 20
    for kind in kinds:
        assert any(c["valid"] and c["kind"] == kind for c in CASES)
        assert any(not c["valid"] and c["kind"] == kind for c in CASES)


def test_error_lists_are_sorted_and_unique():
    for case in CASES:
        assert case["errors"] == sorted(set(case["errors"])), case["name"]


def test_kinds_cover_every_generated_field():
    assert set(V.KINDS) == set(V.C.FIELDS)


def test_patterns_equal_the_json_schema():
    defs = json.loads((ROOT / "schema" / "task.schema.json").read_text(encoding="utf-8"))["$defs"]
    for name, pattern in V.PATTERNS.items():
        assert defs[name]["pattern"] == pattern, name


# The vectors agree with task.schema.json (jsonschema) except where Python's regex engine is looser than
# the runtime validators: `$` matches before a trailing newline and `\d` matches non-ASCII digits.
ENGINE_DIFFERENCES = ("trailing newline", "arabic digits")


def test_task_vectors_agree_with_the_json_schema():
    schema = json.loads((ROOT / "schema" / "task.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    checked = 0
    for case in CASES:
        if case["kind"] != "task" or any(w in case["name"] for w in ENGINE_DIFFERENCES):
            continue
        if "too_large" in case["errors"] and case["errors"] == ["too_large"] and "multibyte" in case["name"]:
            continue  # the schema counts characters, the validators count bytes
        schema_ok = validator.is_valid(case["input"])
        assert schema_ok == case["valid"], case["name"]
        checked += 1
    assert checked > 50


def test_fixture_files_from_t003_agree():
    fixtures = ROOT / "schema" / "fixtures"
    for path in sorted(fixtures.glob("valid_*.json")):
        assert V.validate_task(json.loads(path.read_text(encoding="utf-8"))) == [], path.name
    for path in sorted(fixtures.glob("invalid_*.json")):
        assert V.validate_task(json.loads(path.read_text(encoding="utf-8"))) != [], path.name


def test_bool_is_not_an_int():
    assert V.validate_field("on_deck", 1) == ["invalid"]
    assert V.validate_task({**CASES[0]["input"], "rev": True}) == ["invalid"]
