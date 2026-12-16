"""Tests for cli/outbox_logic.py and the v2 vectors.

ops.json is data for the hub tests. Here a small reference model computes the answers from
start_state, so the vectors are proven coherent with the spec rules before the hub exists.
"""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
VEC = ROOT / "schema" / "vectors"


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_module(rel, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


OB = load_module("cli/outbox_logic.py", "taskhub_outbox_logic")
VALIDATE = load_module("cli/validate.py", "taskhub_validate_for_outbox")
OUTBOX = load_json(VEC / "outbox.json")
OPS = load_json(VEC / "ops.json")
ERRORS = load_json(VEC / "errors.json")
WRITE_TABLE = {e["field"]: e for e in load_json(ROOT / "schema" / "write_table.json")["fields"]}


# ---------------- outbox.json (case 1) ----------------

def run_outbox_case(case):
    queue = copy.deepcopy(case["queue"])
    parked = copy.deepcopy(case["parked_before"])
    kwargs = {"max": case["max"]} if "max" in case else {}
    sent = OB.next_batch(queue, parked, **kwargs)
    new_queue, new_parked, dropped = OB.apply_answers(queue, parked, sent, case["answers"])
    return {
        "sent": [op["op_id"] for op in sent],
        "queue_after": [op["op_id"] for op in new_queue],
        "parked": [{"op_id": e["op"]["op_id"], "status": e["status"]} for e in new_parked],
        "dropped_dependents": [op["op_id"] for op in dropped],
    }


@pytest.mark.parametrize("case", OUTBOX["cases"], ids=[c["name"] for c in OUTBOX["cases"]])
def test_outbox_vector(case):
    assert run_outbox_case(case) == case["expected"]


def test_inputs_are_not_changed():
    for case in OUTBOX["cases"]:
        queue = copy.deepcopy(case["queue"])
        parked = copy.deepcopy(case["parked_before"])
        sent = OB.next_batch(queue, parked)
        OB.apply_answers(queue, parked, sent, case["answers"])
        assert queue == case["queue"] and parked == case["parked_before"], case["name"]


def test_a_parked_conflict_does_not_block_another_task():
    case = next(c for c in OUTBOX["cases"] if c["name"] == "a parked conflict blocks the same task and field only")
    out = run_outbox_case(case)
    assert "op6" in out["sent"]  # another task: sent
    assert "op5" in out["sent"]  # same task, other field: sent
    assert "op4" not in out["sent"] and "op4" in out["queue_after"]  # same task and field: held


def test_default_max_is_the_ops_limit():
    limits = load_json(ROOT / "schema" / "limits.json")
    assert OB.MAX_OPS == limits["ops_per_request"] == OUTBOX["max_default"]


def test_unknown_status_is_an_error():
    op = {"op_id": "x", "kind": "set", "task": "T", "field": "section"}
    with pytest.raises(ValueError):
        OB.apply_answers([op], [], [op], {"x": {"op_id": "x", "status": "maybe", "result": None}})


def test_outbox_cases_cover_the_rules():
    names = " ".join(c["name"] for c in OUTBOX["cases"])
    for word in ("conflict", "rejected create", "network error", "batch limit", "partial", "parent_failed"):
        assert word in names, word


# ---------------- ops.json (case 3) ----------------

def canon(items):
    return json.dumps(sorted(set(items)), separators=(",", ":"), ensure_ascii=False)


def task_value(task, field):
    value = task.get(field)
    return canon(value) if field in ("checks", "blocked_by") else value


def scope_allows(scope, field, value):
    entry = WRITE_TABLE[field]
    if scope == "freeze":
        return bool(entry["freeze"]) and value not in entry.get("freeze_denied_values", [])
    if scope not in entry["scopes"]:
        return False
    narrowed = entry.get("value_scopes", {}).get(json.dumps(value))
    return narrowed is None or scope in narrowed


def reference_answers(case):
    """The spec rules (3.1b, 4.2, 4.3, 4.4) as plain Python. One rule per case."""
    state = copy.deepcopy(case["start_state"])
    tasks = {t["id"]: t for t in state["tasks"]}
    receipts = dict(state["receipts"])
    failed_creates = set()
    next_code = state["next_code"]
    answers = []

    def done(op_id, status, result=None):
        answer = {"op_id": op_id, "status": status, "result": result}
        receipts.setdefault(op_id, answer)
        return receipts[op_id]

    for op in case["ops"]:
        if op["op_id"] in receipts:  # replay: the first answer
            answers.append(receipts[op["op_id"]])
            continue
        if op["kind"] == "create":
            if op["task"] in tasks:
                existing = tasks[op["task"]]
                answers.append(done(op["op_id"], "ok", {"id": existing["id"], "code": existing["code"]}))
                continue
            codes = set()
            for field, value in op["fields"].items():
                codes.update(VALIDATE.validate_field(field, value))
            if "name" not in op["fields"]:
                codes.add("invalid")
            if codes:
                failed_creates.add(op["task"])
                reason = "too_large" if "too_large" in codes else "invalid_field" if "invalid_field" in codes else "invalid"
                answers.append(done(op["op_id"], f"rejected:{reason}"))
                continue
            new = {"id": op["task"], "code": next_code, "rev": 1, "deleted_at": None, "delegate": None,
                   "checks": [], "blocked_by": [], **op["fields"]}
            tasks[new["id"]] = new
            next_code += 1
            answers.append(done(op["op_id"], "ok", {"id": new["id"], "code": new["code"]}))
            continue

        field, new_value = op["field"], op["new"]
        if op["task"] in failed_creates:
            answers.append(done(op["op_id"], "rejected:parent_failed"))
            continue
        if field not in VALIDATE.C.SET_FIELDS:
            answers.append(done(op["op_id"], "rejected:invalid_field"))
            continue
        if not scope_allows(case["scope"], field, new_value):
            answers.append(done(op["op_id"], "rejected:forbidden"))
            continue
        codes = VALIDATE.validate_field(field, new_value)
        if codes:
            answers.append(done(op["op_id"], f"rejected:{codes[0]}"))
            continue
        if field == "section" and new_value is not None and new_value not in state["sections"]:
            answers.append(done(op["op_id"], "rejected:invalid"))
            continue
        if field == "project" and new_value is not None and new_value not in state["projects"]:
            answers.append(done(op["op_id"], "rejected:invalid"))
            continue
        task = tasks[op["task"]]
        if field == "private" and new_value is True and task.get("delegate"):
            answers.append(done(op["op_id"], "rejected:delegated"))
            continue
        if task.get("deleted_at"):
            answers.append(done(op["op_id"], "rejected:deleted",
                                {"current": task_value(task, field), "rev": task["rev"]}))
            continue
        if task_value(task, field) != op["old"]:
            answers.append(done(op["op_id"], "conflict", {"current": task_value(task, field), "rev": task["rev"]}))
            continue
        task[field] = json.loads(new_value) if field in ("checks", "blocked_by") else new_value
        task["rev"] += 1
        answers.append(done(op["op_id"], "ok", {"current": task_value(task, field), "rev": task["rev"]}))
    return answers


@pytest.mark.parametrize("case", OPS["cases"], ids=[c["name"] for c in OPS["cases"]])
def test_ops_vector_is_coherent_with_the_reference_model(case):
    assert reference_answers(case) == case["expected_answers"]


def test_ops_vectors_cover_every_answer_kind():
    statuses = {a["status"] for c in OPS["cases"] for a in c["expected_answers"]}
    assert {"ok", "conflict"} <= statuses
    for reason in OPS["reasons"]:
        assert f"rejected:{reason}" in statuses, reason
    assert len(OPS["reasons"]) == 7


def test_ops_vectors_cover_replay_and_scopes():
    names = " ".join(c["name"] for c in OPS["cases"])
    assert "replay" in names and "worked example" in names
    scopes = {c["scope"] for c in OPS["cases"]}
    assert {"owner", "device", "web", "worker", "freeze"} <= scopes
    assert scopes <= set(OPS["scopes"])


def test_every_op_in_ops_vectors_has_one_answer():
    for case in OPS["cases"]:
        assert len(case["ops"]) == len(case["expected_answers"]), case["name"]
        for op, answer in zip(case["ops"], case["expected_answers"]):
            assert op["op_id"] == answer["op_id"], case["name"]
            assert answer["status"] == "ok" or answer["status"] == "conflict" or answer["status"].startswith("rejected:")


# ---------------- errors.json (also checked in hub/test/errors.test.ts) ----------------

def test_errors_vector_matches_the_spec_table():
    assert ERRORS == {
        "unauthorized": 401, "forbidden": 403, "read_only": 403, "not_found": 404, "conflict": 409,
        "stale_epoch": 409, "not_running": 409, "too_large": 413, "upgrade_required": 426,
        "not_ready": 422, "rejected": 422, "cap_reached": 200,
    }
