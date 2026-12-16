"""Tests for worker.bundle parsers and deterministic plan rebuilders."""
import json
from pathlib import Path
import pytest

from worker import bundle

ROOT = Path(__file__).resolve().parents[2]
RUNS_VECTORS = json.loads((ROOT / "schema" / "vectors" / "runs.json").read_text(encoding="utf-8"))["plan"]
BUNDLE_VECTORS = json.loads((ROOT / "schema" / "vectors" / "bundle.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("vec", RUNS_VECTORS, ids=[v["name"] for v in RUNS_VECTORS])
def test_parse_plan_vectors(vec):
    assert bundle.parse_plan(vec["input"]) == {"steps": vec["steps"], "errors": vec["errors"]}


@pytest.mark.parametrize("layout", ["tier3", "tier2"])
def test_parse_bundle_vectors(layout):
    for vec in BUNDLE_VECTORS[layout]:
        got = bundle.parse_bundle(layout, vec["files"], spec_path=vec.get("spec_path"))
        exp = vec["expect"]
        if "manifest" in exp:
            assert got == {"manifest": exp["manifest"], "errors": []}, vec["name"]
        else:
            assert got["manifest"] is None and got["errors"] == exp["problems"], vec["name"]


def test_rebuild_tier2_split_and_merge_continue():
    files = [
        {"name": "spec.md", "text": "# Spec\n"},
        {"name": "issues/01-a.md", "text": "# 01: A\n\n**Blocked by:** None\n"},
        {"name": "issues/02-b.md", "text": "---\ngate: G3\nmodel: claude:sonnet\nrequirements: [REQ-1]\ndependencies: [01]\n---\n# 02: B\n"},
        {"name": "issues/03-c.md", "text": "# 03: C\n\n**Blocked by:** 01, 02\n"},
    ]
    split_out = bundle.rebuild_tier2(files, mode="split", step_n=2, parts=[{"title": "B part 1", "body": "First"}, {"title": "B part 2"}])
    res = bundle.parse_bundle("tier2", split_out)
    assert res["errors"] == []
    assert [s["files"][0] for s in res["manifest"]["steps"]] == ["issues/01-a.md", "issues/02-b-part-1.md", "issues/03-b-part-2.md", "issues/04-c.md"]
    assert res["manifest"]["steps"][1]["gate"] == "G3" and res["manifest"]["steps"][2]["gate"] is None
    assert res["manifest"]["steps"][1]["model"] == "claude:sonnet" and res["manifest"]["steps"][2]["requirements"] == ["REQ-1"]
    by_name = {f["name"]: f["text"] for f in split_out}
    assert "dependencies: [02]" in by_name["issues/03-b-part-2.md"] and "**Blocked by:** 01, 03" in by_name["issues/04-c.md"]

    cont_out = bundle.rebuild_tier2(files, mode="merge_continue", checkpoints=[{"n": 1, "state": "completed"}, {"n": 2, "state": "pending"}, {"n": 3, "state": "pending"}])
    res2 = bundle.parse_bundle("tier2", cont_out)
    assert res2["errors"] == [] and [s["files"][0] for s in res2["manifest"]["steps"]] == ["issues/01-b.md", "issues/02-c.md"]
    by_name2 = {f["name"]: f["text"] for f in cont_out}
    assert "dependencies: []" in by_name2["issues/01-b.md"] and "**Blocked by:** 01" in by_name2["issues/02-c.md"]

    spec_out = bundle.rebuild_tier2([{"name": "issues/01-a.md", "text": "# 01: A\n"}], mode="split", step_n=1, parts=[{"title": "A1"}, {"title": "A2"}], spec_path="docs/spec.md")
    assert bundle.parse_bundle("tier2", spec_out, spec_path="docs/spec.md")["manifest"]["spec_path"] == "docs/spec.md"


def test_rebuild_tier3_split_and_merge_continue():
    files = [
        {"name": "PLAN.md", "text": "# Plan\nSpec: docs/spec.md\n\n- S1 - shared (T001)\n- S2 - target (T001+T002) gate: G4\n- S3 - last (T003)\n"},
        {"name": "tasks/T001-shared.md", "text": "---\nid: T001\nmodel: claude:sonnet\nrequirements: [REQ-1]\n---\n# Obj\n"},
        {"name": "tasks/T002-only.md", "text": "---\nid: T002\nrequirements: [REQ-2]\n---\n# Obj\n"},
        {"name": "tasks/T003-last.md", "text": "---\nid: T003\n---\n# Obj\n"},
    ]
    split_out = bundle.rebuild_tier3(files, mode="split", step_n=2, parts=[{"title": "Part one (T999) gate: G3"}, {"title": "Part two (T888)"}], spec_path="docs/spec.md")
    res = bundle.parse_bundle("tier3", split_out, spec_path="docs/spec.md")
    assert res["errors"] == [] and [(s["n"], s["title"], s["gate"]) for s in res["manifest"]["steps"]] == [(1, "shared", None), (2, "Part one", "G4"), (3, "Part two", None), (4, "last", None)]
    names = {f["name"] for f in split_out}
    assert {"tasks/T001-shared.md", "tasks/T004-part-one.md", "tasks/T005-part-two.md"} <= names and "tasks/T002-only.md" not in names

    cont_out = bundle.rebuild_tier3(files, mode="merge_continue", checkpoints=[{"n": 1, "state": "completed"}, {"n": 2, "state": "failed"}, {"n": 3, "state": "pending"}], spec_path="docs/spec.md")
    res2 = bundle.parse_bundle("tier3", cont_out, spec_path="docs/spec.md")
    assert res2["errors"] == [] and [s["title"] for s in res2["manifest"]["steps"]] == ["target", "last"]


def test_rebuild_legacy_plan():
    plan = "# Plan\n\n- S1 - first\n- S2 - second\n- S3 - third\n"
    out = bundle.rebuild_legacy_plan(plan, mode="split", step_n=2, parts=[{"title": "second a", "body": "line 1\n- S9 - tricky"}, {"title": "second b"}])
    assert bundle.parse_plan(out) == {"steps": [{"n": 1, "title": "first"}, {"n": 2, "title": "second a"}, {"n": 3, "title": "second b"}, {"n": 4, "title": "third"}], "errors": []}
    assert "  - S9 - tricky" in out
    cont = bundle.rebuild_legacy_plan(plan, mode="merge_continue", checkpoints=[{"n": 1, "state": "completed"}, {"n": 2, "state": "pending"}, {"n": 3, "state": "pending"}])
    assert bundle.parse_plan(cont)["steps"] == [{"n": 1, "title": "second"}, {"n": 2, "title": "third"}]


@pytest.mark.parametrize("case", ["too_many_steps_tier3", "empty_title_after_strip", "missing_plan", "missing_issues", "over_spec_plus_plan_bytes", "over_bundle_bytes"])
def test_rebuild_negative_cases(case):
    with pytest.raises(ValueError):
        if case == "too_many_steps_tier3":
            bundle.rebuild_tier3([{"name": "PLAN.md", "text": "\n".join(f"- S{i} - s{i}" for i in range(1, 13)) + "\n"}], mode="split", step_n=1, parts=[{"title": "a"}, {"title": "b"}])
        elif case == "empty_title_after_strip":
            bundle.rebuild_tier3([{"name": "PLAN.md", "text": "- S1 - a\n"}], mode="split", step_n=1, parts=[{"title": " (T001) gate: G3"}, {"title": "ok"}])
        elif case == "missing_plan":
            bundle.rebuild_tier3([], mode="merge_continue", checkpoints=[{"n": 1, "state": "pending"}])
        elif case == "missing_issues":
            bundle.rebuild_tier2([{"name": "spec.md", "text": "# Spec\n"}], mode="merge_continue", checkpoints=[])
        elif case == "over_spec_plus_plan_bytes":
            bundle.rebuild_legacy_plan("- S1 - a\n", mode="split", step_n=1, parts=[{"title": "x"}, {"title": "y"}], spec_bytes=bundle.LIMITS["specPlusPlanBytes"])
        elif case == "over_bundle_bytes":
            bundle.rebuild_tier3([{"name": "PLAN.md", "text": "- S1 - a\n"}], mode="split", step_n=1, parts=[{"title": "a", "body": "x" * bundle.MAX_BYTES}, {"title": "b"}])
