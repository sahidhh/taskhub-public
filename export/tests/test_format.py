"""Tests for export/format.py against schema/vectors/export.json."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
VECTORS = json.loads((ROOT / "schema" / "vectors" / "export.json").read_text(encoding="utf-8"))
CASES = VECTORS["cases"]
IDS = [c["name"] for c in CASES]


def load_format():
    spec = importlib.util.spec_from_file_location("taskhub_export_format", ROOT / "export" / "format.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def fmt():
    return load_format()


def test_vector_set_covers_the_required_shapes():
    by = {c["name"]: c for c in CASES}
    assert any(c["record"]["code"] is None for c in CASES)
    assert any(c["record"]["code"] and c["record"]["code"] >= 1000 for c in CASES)
    assert any(c["record"]["on_deck"] is True for c in CASES)
    assert any(c["docs"] for c in CASES)
    assert any(not c["record"]["name"].isascii() for c in CASES)
    assert "name_only_non_ascii_slug_untitled" in by


# case 2
@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_render_matches_expected_files(fmt, case):
    files = fmt.render_task(case["record"], case["docs"], case["at"])
    assert files == case["expected_files"]


def parse_task_md(text):
    """Minimal reader for the rendered task.md: `key: <json>` lines between two `---` lines, then the body."""
    assert text.startswith("---\n")
    head, sep, body = text[4:].partition("\n---\n")
    if not sep:
        head, body = text[4:-4], ""
    fm = {}
    for line in head.splitlines():
        key, raw = line.split(": ", 1)
        assert key not in fm
        fm[key] = json.loads(raw)
    return fm, body


# case 3: the rendered task.md reads back to the same record (golden bytes are in schema/vectors/export.json).
@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_rendered_task_md_reads_back_to_the_record(fmt, case):
    files = fmt.render_task(case["record"], case["docs"], case["at"])
    task_md = next(text for rel, text in files.items() if rel.endswith("/task.md"))
    fm, body = parse_task_md(task_md)
    record = case["record"]
    assert body == record["body"]
    assert fm["code"] == fmt.export_code(record["code"])
    assert fm["at"] == case["at"]
    for key, value in record.items():
        if key not in ("body", "code"):
            assert fm[key] == value, key
    assert list(fm) == fmt.LEGACY_FIELDS + fmt.EXTRA_FIELDS
    assert task_md == fmt.dump(fmt.frontmatter(record, case["at"]), record["body"])
    folder = next(iter(files)).split("/", 1)[0]
    assert folder == f"{record['id']}-{fmt.slug(record['name'])}"
    for kind, text in case["docs"].items():
        rel = "spec.md" if kind == "spec" else "plan.md" if kind == "plan" else f"attachments/{kind[7:]}"
        assert files[f"{folder}/{rel}"] == text


LABELS = json.loads((ROOT / "schema" / "vectors" / "legacy_labels.json").read_text(encoding="utf-8"))


def test_format_field_order_matches_frozen_legacy_fields(fmt):
    # fmt.LEGACY_FIELDS lists the old tool fields without `body`; the frozen list is the old FIELDS.
    assert [f for f in LABELS["fields"] if f != "body"] == fmt.LEGACY_FIELDS


def test_frontmatter_key_order_and_code_format(fmt):
    case = next(c for c in CASES if c["name"] == "code_padding")
    fm = fmt.frontmatter(case["record"], case["at"])
    keys = list(fm)
    assert keys[: len(fmt.LEGACY_FIELDS)] == fmt.LEGACY_FIELDS
    assert keys[len(fmt.LEGACY_FIELDS):] == fmt.EXTRA_FIELDS
    assert fm["code"] == "#007"
    assert fmt.export_code(1000) == "#1000"
    assert fmt.export_code(None) is None


def test_every_schema_field_is_exported(fmt):
    schema = json.loads((ROOT / "schema" / "task.schema.json").read_text(encoding="utf-8"))
    exported = set(fmt.LEGACY_FIELDS) | set(fmt.EXTRA_FIELDS)
    assert set(schema["properties"]) - {"body"} <= exported
    assert exported - set(schema["properties"]) == {"at"}


def test_unknown_doc_kind_is_an_error(fmt):
    record = CASES[0]["record"]
    with pytest.raises(ValueError):
        fmt.render_task(record, {"notes": "x"}, {})


def test_output_has_no_carriage_return_added(fmt):
    case = next(c for c in CASES if c["name"] == "null_fields")
    files = fmt.render_task(case["record"], case["docs"], case["at"])
    assert all("\r" not in text for text in files.values())


# plan bundles in the export (case 013-3, case 013-4) and the G3 guards.
def load_export():
    spec = importlib.util.spec_from_file_location("taskhub_export_main", ROOT / "export" / "export.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def bundle_entry(private=False, files=None, task_id="01JD7QX3B5M8T0Q7K2M9A1B2C1"):
    rec = dict(CASES[0]["record"], id=task_id, private=private)
    pb = {
        "rev": 3, "layout": "tier2", "spec_path": None, "sha256": "ab" * 32, "manifest": {"layout": "tier2", "steps": []},
        "files": files if files is not None else [{"name": "issues/01-a.md", "text": "A\n"}, {"name": "spec.md", "text": "S\n"}],
    }
    return {"record": rec, "body": "", "docs": [], "at": {}, "private": private, "deleted_at": None, "plan_bundle": pb}


def test_bundle_files_and_manifest():
    ex = load_export()
    files, _ = ex.plan([bundle_entry()], False)
    folder = "01JD7QX3B5M8T0Q7K2M9A1B2C1-" + ex.fmt.slug(CASES[0]["record"]["name"])
    assert files[f"{folder}/plan-bundle/spec.md"] == "S\n"
    assert files[f"{folder}/plan-bundle/issues/01-a.md"] == "A\n"
    man = json.loads(files[f"{folder}/plan-bundle.json"])
    assert man["rev"] == 3 and man["layout"] == "tier2" and man["sha256"] == "ab" * 32
    assert [f["name"] for f in man["files"]] == ["issues/01-a.md", "spec.md"]
    assert all(len(f["sha256"]) == 64 for f in man["files"])
    assert "pushed_at" not in man
    again, _ = ex.plan([bundle_entry()], False)
    assert again == files


@pytest.mark.parametrize("include_private", [False, True])
def test_private_task_exports_no_plan_bundle(include_private):
    ex = load_export()
    files, _ = ex.plan([bundle_entry(private=True)], include_private)
    assert not [p for p in files if "plan-bundle" in p]


def test_task_without_bundle_has_no_bundle_paths():
    ex = load_export()
    e = bundle_entry()
    e["plan_bundle"] = None
    files, _ = ex.plan([e], False)
    assert files and not [p for p in files if "plan-bundle" in p]


@pytest.mark.parametrize("bad", ["../x.md", "/abs.md", "a/../b.md", ".git/config", r"a\b.md", "a\x00.md", "C:/x.md", "", "a//b.md", "a/b/c/d/e.md"])
def test_bad_bundle_name_is_skipped_and_flagged(bad):
    ex = load_export()
    warns = []
    files, _ = ex.plan([bundle_entry(files=[{"name": bad, "text": "x"}, {"name": "spec.md", "text": "S"}])], False, warns.append)
    paths = [p for p in files if "/plan-bundle/" in p]
    assert [p.split("/plan-bundle/")[1] for p in paths] == ["spec.md"]
    assert any("plan-bundle" in w for w in warns)
    assert all(".." not in p.split("/") for p in files)


KEY_ROWS = json.loads((ROOT / "schema" / "vectors" / "key_like.json").read_text(encoding="utf-8"))["rows"]


@pytest.mark.parametrize("row", KEY_ROWS, ids=[r["name"] for r in KEY_ROWS])
def test_key_like_vector(row):
    assert bool(load_export().KEY_RX.search(row["text"])) is row["flagged"]


def test_key_like_bundle_text_is_skipped_and_never_printed():
    ex = load_export()
    secret = "sk-" + "A1b2" * 8
    warns = []
    files, _ = ex.plan([bundle_entry(files=[{"name": "spec.md", "text": f"token {secret}\n"}, {"name": "ok.md", "text": "fine"}])], False, warns.append)
    assert [p.split("/plan-bundle/")[1] for p in files if "/plan-bundle/" in p] == ["ok.md"]
    man = next(json.loads(t) for p, t in files.items() if p.endswith("plan-bundle.json"))
    assert [f["name"] for f in man["files"]] == ["ok.md"]
    assert warns and not any(secret in w for w in warns)
    assert not any(secret in t for t in files.values())


def _names(files):
    return [p.split("/plan-bundle/")[1] for p in files if "/plan-bundle/" in p]


def test_key_like_file_name_is_skipped_and_named_by_index_only():
    ex = load_export()
    key = "sk-" + "A1b2" * 4
    warns = []
    entry = bundle_entry(files=[{"name": "a.md", "text": "x"}, {"name": "b.md", "text": "x"}, {"name": key + ".md", "text": "x"}])
    files, _ = ex.plan([entry], False, warns.append)
    assert _names(files) == ["a.md", "b.md"]
    assert any("file #2" in w for w in warns)
    assert not any(key in w for w in warns) and not any(key in p for p in files)
    man = next(json.loads(t) for p, t in files.items() if p.endswith("plan-bundle.json"))
    assert [f["name"] for f in man["files"]] == ["a.md", "b.md"]


def test_unreadable_key_regex_writes_no_bundle_file(fmt):
    warns = []
    pb = bundle_entry()["plan_bundle"]
    files = fmt.render_plan_bundle("F", pb, None, warns.append)
    assert [p for p in files if "/plan-bundle/" in p] == []
    assert json.loads(files["F/plan-bundle.json"])["files"] == []
    assert warns


def test_unreadable_name_regex_writes_no_bundle_file(fmt, monkeypatch):
    monkeypatch.setattr(fmt, "_name_rx", lambda: None)
    files = fmt.render_plan_bundle("F", bundle_entry()["plan_bundle"], __import__("re").compile("zzzz"), lambda w: None)
    assert [p for p in files if "/plan-bundle/" in p] == []


def test_file_and_folder_clash_is_dropped_and_export_continues():
    ex = load_export()
    warns = []
    entry = bundle_entry(files=[{"name": "a/b", "text": "1"}, {"name": "a", "text": "2"}, {"name": "ok.md", "text": "3"}])
    files, _ = ex.plan([entry], False, warns.append)
    assert _names(files) == ["a", "ok.md"]
    assert any("file #0" in w for w in warns)
    man = next(json.loads(t) for p, t in files.items() if p.endswith("plan-bundle.json"))
    assert [f["name"] for f in man["files"]] == ["a", "ok.md"]


HEX32_ALONE = r"(?<![A-Za-z0-9_])[A-Fa-f0-9]{32,39}(?![A-Za-z0-9_])"


def test_hex32_alternative_alone_skips_hex40_and_hex64():
    import re

    rx = re.compile(HEX32_ALONE)
    assert HEX32_ALONE in load_export().KEY_RX.pattern
    assert rx.search("d41d8cd98f00b204e9800998ecf8427e")
    assert rx.search("a" * 33) and rx.search("a" * 39)
    assert not rx.search("a" * 40) and not rx.search("0123456789abcdef" * 4)
    assert not rx.search("a" * 31)


@pytest.mark.parametrize(
    "bad_name",
    [
        "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2.md",
        "AK" + "IAABCDEFGHIJKLMNOP.md",
        "xox" + "b-1234567890-abcdef.md",
        "eyJ" + "a" * 20 + "." + "b" * 20 + "." + "c" * 20 + ".md",
    ],
)
def test_key_like_name_prefixes_are_skipped_by_index(bad_name):
    ex = load_export()
    warns = []
    entry = bundle_entry(files=[{"name": bad_name, "text": "x"}, {"name": "ok.md", "text": "y"}])
    files, _ = ex.plan([entry], False, warns.append)
    assert _names(files) == ["ok.md"]
    assert any("file #0" in w for w in warns)
    assert not any(bad_name in w for w in warns) and not any(bad_name in p for p in files)


def test_long_kebab_and_hex32_file_names_are_allowed_by_name_rx():
    ex = load_export()
    warns = []
    ok_names = ["tasks/T004-push-guards-revs-race-active-run.md", "d41d8cd98f00b204e9800998ecf8427e.md"]
    entry = bundle_entry(files=[{"name": n, "text": "fine"} for n in ok_names])
    files, _ = ex.plan([entry], False, warns.append)
    assert sorted(_names(files)) == sorted(ok_names)
    assert warns == []


@pytest.mark.parametrize("bad", [".git/x", ".git/hooks/x", "../x", "01JD7QX3B5M8T0Q7K2M9A1B2C", "01JD7QX3B5M8T0Q7K2M9A1B2C1/x", "", None])
def test_render_refuses_an_id_that_is_not_a_ulid(bad):
    export = load_export()
    entry = bundle_entry(task_id=bad)
    with pytest.raises(export.ExportError):
        export.render_entry(entry)


@pytest.mark.parametrize("name", ["../x", ".git", "", "a" * 65, "a/b", "a\b", ".hidden", "x\x00y", "a b"])
def test_attach_name_is_validated(fmt, name):
    rec = dict(CASES[0]["record"])
    with pytest.raises(fmt.ExportError):
        fmt.render_task(rec, {"attach:" + name: "x"}, CASES[0].get("at", "2026-11-01T00:00:00.000Z"))


@pytest.mark.parametrize("name", ["a.txt", "a" * 64, "_x-1.md", "0"])
def test_attach_name_valid_is_kept(fmt, name):
    rec = dict(CASES[0]["record"])
    files = fmt.render_task(rec, {"attach:" + name: "x"}, CASES[0].get("at", "2026-11-01T00:00:00.000Z"))
    assert any(p.endswith("/attachments/" + name) for p in files)
