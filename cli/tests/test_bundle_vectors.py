"""Shared vectors for the plan bundle parser. Same file the hub tests read."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_bundle_under_test", ROOT / "cli" / "bundle.py")
bundle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bundle)

VEC = json.loads((ROOT / "schema" / "vectors" / "bundle.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", VEC["names"]["accept"])
def test_name_accept(name):
    assert bundle.is_bundle_name(name)


@pytest.mark.parametrize("name", VEC["names"]["reject"])
def test_name_reject(name):
    assert not bundle.is_bundle_name(name)


@pytest.mark.parametrize("v", VEC["tier3"], ids=[v["name"] for v in VEC["tier3"]])
def test_tier3_vector(v):
    manifest, problems = bundle.parse_bundle("tier3", v["files"], v.get("spec_path"))
    if "manifest" in v["expect"]:
        assert problems == []
        assert manifest == v["expect"]["manifest"]
    else:
        assert manifest is None
        assert problems == v["expect"]["problems"]


@pytest.mark.parametrize("v", VEC["tier2"], ids=[v["name"] for v in VEC["tier2"]])
def test_tier2_vector(v):
    manifest, problems = bundle.parse_bundle("tier2", v["files"], v.get("spec_path"))
    if "manifest" in v["expect"]:
        assert problems == []
        assert manifest == v["expect"]["manifest"]
    else:
        assert manifest is None
        assert problems == v["expect"]["problems"]


KEY_ROWS = json.loads((ROOT / "schema" / "vectors" / "key_like.json").read_text(encoding="utf-8"))["rows"]


@pytest.mark.parametrize("row", KEY_ROWS, ids=[r["name"] for r in KEY_ROWS])
def test_key_like_vector(row):
    assert bool(bundle.KEY_RX.search(row["text"])) is row["flagged"]


HEX32_ALONE = r"(?<![A-Za-z0-9_])[A-Fa-f0-9]{32,39}(?![A-Za-z0-9_])"


def test_hex32_alternative_alone_skips_hex40_and_hex64():
    import re

    rx = re.compile(HEX32_ALONE)
    assert HEX32_ALONE in bundle._C.KEY_LIKE_REGEX
    assert rx.search("d41d8cd98f00b204e9800998ecf8427e")
    assert rx.search("a" * 33) and rx.search("a" * 39)
    assert not rx.search("a" * 40) and not rx.search("0123456789abcdef" * 4)
    assert not rx.search("a" * 31)
