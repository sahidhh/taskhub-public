"""The worker's generated copy of key_like_regex against the shared vectors (plan bundles)."""
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("worker_consts_key_like", ROOT / "worker" / "generated" / "schema_consts.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
KEY_RX = re.compile(_mod.KEY_LIKE_REGEX)
ROWS = json.loads((ROOT / "schema" / "vectors" / "key_like.json").read_text(encoding="utf-8"))["rows"]


@pytest.mark.parametrize("row", ROWS, ids=[r["name"] for r in ROWS])
def test_key_like_vector(row):
    assert bool(KEY_RX.search(row["text"])) is row["flagged"]


HEX32_ALONE = r"(?<![A-Za-z0-9_])[A-Fa-f0-9]{32,39}(?![A-Za-z0-9_])"


def test_hex32_alternative_alone_skips_hex40_and_hex64():
    rx = re.compile(HEX32_ALONE)
    assert HEX32_ALONE in _mod.KEY_LIKE_REGEX
    assert rx.search("d41d8cd98f00b204e9800998ecf8427e")
    assert rx.search("a" * 33) and rx.search("a" * 39)
    assert not rx.search("a" * 40) and not rx.search("0123456789abcdef" * 4)
    assert not rx.search("a" * 31)
