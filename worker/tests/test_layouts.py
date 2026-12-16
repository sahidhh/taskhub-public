from pathlib import Path

from worker import bundle
from worker.generated import schema_consts

LAYOUTS = Path(__file__).resolve().parent.parent / "layouts"


def test_every_plan_layout_has_a_rules_file_and_parses():
    for layout in schema_consts.PLAN_LAYOUTS:
        assert (LAYOUTS / f"{layout}.md").is_file(), layout
        result = bundle.parse_bundle(layout, [])
        assert result["manifest"] is None and result["errors"]


def test_repair_template_exists_with_errors_placeholder():
    assert "{errors}" in (LAYOUTS / "_repair.md").read_text(encoding="utf-8")


def test_layout_files_use_spec_path_placeholder_and_generic_ids():
    for layout in schema_consts.PLAN_LAYOUTS:
        text = (LAYOUTS / f"{layout}.md").read_text(encoding="utf-8")
        assert "spec-branch-plan" not in text
        assert "REQ-SBP" not in text
        assert "=== SPEC" not in text
    assert "{spec_path}" in (LAYOUTS / "tier3.md").read_text(encoding="utf-8")
