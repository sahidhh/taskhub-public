import os
import shutil
import subprocess
import sys

import pytest

if shutil.which("sh") is None:
    pytest.skip("sh is not available", allow_module_level=True)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from stepmode import STATUS_DRAIN_SCRIPT  # noqa: E402


def _run_drain(path):
    return subprocess.run(
        ["sh", "-c", STATUS_DRAIN_SCRIPT],
        env={"PATH": os.environ["PATH"], "TASKHUB_STATUS_FILE": str(path)},
        capture_output=True,
    )


def test_drain_script_reads_two_lines_and_empties_file(tmp_path):
    sf = tmp_path / "status.jsonl"
    content = b'{"kind":"thought","text":"one"}\n{"kind":"action","text":"two"}\n'
    sf.write_bytes(content)

    res = _run_drain(sf)
    assert res.returncode == 0
    assert res.stdout == content
    assert sf.read_bytes() == b""


def test_drain_script_skips_symlink_and_leaves_target_unchanged(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_bytes(b"keep-me\n")
    link = tmp_path / "status.jsonl"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"os.symlink not permitted: {exc}")

    res = _run_drain(link)
    assert res.returncode == 0
    assert res.stdout == b""
    assert target.read_bytes() == b"keep-me\n"


def test_drain_script_missing_file_returns_zero_empty(tmp_path):
    res = _run_drain(tmp_path / "missing.jsonl")
    assert res.returncode == 0
    assert res.stdout == b""


def test_drain_script_truncates_70000_bytes_to_65536(tmp_path):
    sf = tmp_path / "big.jsonl"
    sf.write_bytes(b"a" * 70000)

    res = _run_drain(sf)
    assert res.returncode == 0
    assert len(res.stdout) == 65536
    assert res.stdout == b"a" * 65536
    assert sf.read_bytes() == b""
