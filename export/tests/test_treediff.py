"""Tests for export/treediff.py: the tree comparison used by the restore drill."""
import importlib.util
import io
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_export_treediff_t", ROOT / "export" / "treediff.py")
td = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(td)

A = "01JD7QX3B5M8T0Q7K2M9000001"
B = "01JD7QX3B5M8T0Q7K2M9000002"


def put(root, rel, text):
    f = Path(root) / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(text.encode("utf-8"))


def tree(root, private=False):
    put(root, f"{A}-one/task.md", "---\nid: \"x\"\nprivate: false\n---\nbody\n")
    put(root, f"{A}-one/spec.md", "spec\n")
    put(root, f"{A}-one/attachments/n.txt", "att\n")
    put(root, f"{B}-two/task.md", "---\nid: \"y\"\nprivate: " + ("true" if private else "false") + "\n---\n")
    return Path(root)


@pytest.fixture
def pair(tmp_path):
    return tree(tmp_path / "a"), tree(tmp_path / "b")


def test_equal_trees_have_no_difference(pair):
    assert td.diff_trees(*pair) == []


def test_ignores_files_that_are_not_task_documents(pair):
    a, b = pair
    put(b, f"{A}-one/run.md", "runs")
    put(b, f"{A}-one/plan-bundle.json", "{}")
    put(b, f"{A}-one/plan-bundle/x.md", "x")
    put(b, "README.md", "readme")
    (b / ".git").mkdir()
    put(b, "_private.txt", "")
    assert td.diff_trees(a, b) == []


def test_reports_changed_missing_and_extra_files_sorted(pair):
    a, b = pair
    put(b, f"{A}-one/spec.md", "other\n")
    (b / f"{A}-one" / "attachments" / "n.txt").unlink()
    put(b, f"{A}-one/plan.md", "plan\n")
    assert td.diff_trees(a, b) == [
        f"{A}: attachments/n.txt only in a",
        f"{A}: plan.md only in b",
        f"{A}: spec.md differs",
    ]


def test_reports_a_task_only_in_one_tree_and_a_slug_change(pair):
    a, b = pair
    (b / f"{B}-two" / "task.md").unlink()
    (b / f"{B}-two").rmdir()
    (b / f"{A}-one").rename(b / f"{A}-renamed")
    assert td.diff_trees(a, b) == [f"{A}: folder name differs ({A}-one / {A}-renamed)", f"{B}: only in a"]


def test_a_deleted_task_is_keyed_apart_from_a_live_one(pair):
    a, b = pair
    (b / "_deleted").mkdir()
    (b / f"{B}-two").rename(b / "_deleted" / f"{B}-two")
    assert td.diff_trees(a, b) == [f"{B}: only in a", f"_deleted/{B}: only in b"]


@pytest.mark.parametrize("how", ["listing", "frontmatter"])
def test_exclude_private_skips_a_task_private_in_either_tree(tmp_path, how):
    a, b = tree(tmp_path / "a"), tree(tmp_path / "b")
    (b / f"{B}-two" / "task.md").unlink()
    (b / f"{B}-two").rmdir()
    if how == "listing":
        put(b, "_private.txt", f"#002 {B}\n")
    else:
        put(a, f"{B}-two/task.md", "---\nid: \"y\"\nprivate: true\n---\n")
    assert td.diff_trees(a, b) == [f"{B}: only in a"]
    assert td.diff_trees(a, b, exclude_private=True) == []


def test_main_exit_codes_and_summary(pair, tmp_path):
    a, b = pair
    out, err = io.StringIO(), io.StringIO()
    assert td.main([str(a), str(b)], out=out, err=err) == 0 and out.getvalue() == "0 differences\n"
    put(b, f"{A}-one/spec.md", "other\n")
    out = io.StringIO()
    assert td.main([str(a), str(b)], out=out, err=err) == 1
    assert out.getvalue() == f"{A}: spec.md differs\n1 differences\n"
    assert td.main([str(a), str(tmp_path / "none")], out=io.StringIO(), err=err) == 2 and "cannot read" in err.getvalue()
