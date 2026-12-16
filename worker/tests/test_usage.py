"""Token usage summary of archived transcripts (synthetic fixtures only)."""
import json
import os
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import usage  # noqa: E402

CLAUDE_REL = "home/runner-b/.claude/projects/-clone/s1.jsonl"
AGY_LOGS = "home/agy/.gemini/antigravity-cli/brain/b1/.system_generated/logs"


def _write(folder, rel, lines):
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(l if isinstance(l, str) else json.dumps(l) for l in lines) + "\n")


def _assistant(mid, inp, out, c_read, c_write, model="m-1"):
    return {"type": "assistant", "message": {"id": mid, "model": model, "usage": {
        "input_tokens": inp, "output_tokens": out,
        "cache_read_input_tokens": c_read, "cache_creation_input_tokens": c_write}}}


def _cost(session="s1", cost=0.5):
    return {"type": "cost-state", "sessionId": session, "totalCostUSD": cost, "modelUsage": {"m-1": {
        "inputTokens": 10, "outputTokens": 100, "thinkingTokens": 7, "cacheReadInputTokens": 1000,
        "cacheCreationInputTokens": 200, "costUSD": cost}}}


def _planner(step, inp, out, c_read, model="g-1"):
    return {"type": "PLANNER_RESPONSE", "step_index": step, "model": model,
            "input_tokens": inp, "output_tokens": out, "cache_read_tokens": c_read}


def test_claude_cost_state_preferred_over_messages(tmp_path):
    _write(tmp_path, CLAUDE_REL, [_assistant("a", 1, 2, 3, 4), _cost()])
    fam = usage.summarize(str(tmp_path))["runners"]["claude"]
    assert (fam["input"], fam["output"], fam["cache_read"], fam["cache_write"]) == (10, 100, 1000, 200)
    assert fam["thinking"] == 7
    assert fam["api_equiv_usd"] == 0.5
    assert fam["source"] == "cost-state"
    assert fam["model"] == "m-1"
    assert fam["partial"] is False


def test_claude_sums_sessions(tmp_path):
    _write(tmp_path, CLAUDE_REL, [_cost("s1", 0.5)])
    _write(tmp_path, "home/runner-b/.claude/projects/-clone/s2.jsonl", [_cost("s2", 0.25)])
    fam = usage.summarize(str(tmp_path))["runners"]["claude"]
    assert fam["output"] == 200
    assert fam["api_equiv_usd"] == 0.75


def test_claude_messages_fallback(tmp_path):
    _write(tmp_path, CLAUDE_REL, [_assistant("a", 1, 2, 3, 4), _assistant("b", 10, 20, 30, 40),
                                  _assistant("b", 10, 20, 30, 40)])
    summary = usage.summarize(str(tmp_path))
    fam = summary["runners"]["claude"]
    assert (fam["input"], fam["output"], fam["cache_read"], fam["cache_write"]) == (11, 22, 33, 44)
    assert fam["source"] == "messages"
    assert fam["api_equiv_usd"] is None
    assert summary["total"]["api_equiv_usd"] is None
    assert summary["total"]["usd_known"] == 0


def test_agy_dedupes_four_file_copies(tmp_path):
    recs = [_planner(0, 100, 10, 0), _planner(1, 50, 5, 100)]
    for rel in ("transcript.jsonl", "transcript_full.jsonl", "chunks/transcript/00000000.jsonl",
                "chunks/transcript_full/00000000.jsonl"):
        _write(tmp_path, f"{AGY_LOGS}/{rel}", recs + [{"type": "GENERIC", "step_index": 2}])
    summary = usage.summarize(str(tmp_path))
    fam = summary["runners"]["agy"]
    assert (fam["input"], fam["output"], fam["cache_read"], fam["cache_write"]) == (150, 15, 100, 0)
    assert fam["records"] == 2
    assert fam["api_equiv_usd"] is None
    assert fam["partial"] is False
    assert summary["partial"] is False


def test_agy_repeated_step_index_counts_once(tmp_path):
    _write(tmp_path, f"{AGY_LOGS}/transcript_full.jsonl", [_planner(0, 100, 10, 0), _planner(0, 100, 10, 0)])
    assert usage.summarize(str(tmp_path))["runners"]["agy"]["input"] == 100


def test_agy_partial_when_first_step_missing(tmp_path):
    _write(tmp_path, f"{AGY_LOGS}/transcript_full.jsonl", [_planner(14, 100, 10, 0), _planner(17, 20, 5, 90)])
    summary = usage.summarize(str(tmp_path))
    assert summary["runners"]["agy"]["partial"] is True
    assert summary["partial"] is True
    assert any("step_index" in n for n in summary["notes"])


def test_malformed_lines_skipped_and_noted(tmp_path):
    _write(tmp_path, CLAUDE_REL, ["{not json", "[1, 2]", _assistant("a", 1, 2, 3, 4), "\xff\xfe"])
    summary = usage.summarize(str(tmp_path))
    assert summary["runners"]["claude"]["output"] == 2
    assert any("malformed" in n for n in summary["notes"])


def test_unknown_files_ignored_and_total_mixes_families(tmp_path):
    _write(tmp_path, CLAUDE_REL, [_cost()])
    _write(tmp_path, f"{AGY_LOGS}/transcript_full.jsonl", [_planner(0, 100, 10, 5)])
    _write(tmp_path, "home/other/notes.jsonl", [{"x": 1}])
    summary = usage.summarize(str(tmp_path))
    assert sorted(summary["runners"]) == ["agy", "claude"]
    assert summary["total"]["input"] == 110
    assert summary["total"]["api_equiv_usd"] is None
    assert summary["total"]["usd_known"] == 0.5
    assert any("ignored" in n for n in summary["notes"])


def test_empty_folder_writes_nothing(tmp_path):
    assert usage.write_usage(str(tmp_path)) is None
    (tmp_path / "home").mkdir()
    assert usage.write_usage(str(tmp_path)) is None
    assert not (tmp_path / "usage.json").exists()
    assert usage.summarize(str(tmp_path))["runners"] == {}


def test_write_usage_file_is_valid_json_and_private(tmp_path):
    _write(tmp_path, CLAUDE_REL, [_cost()])
    path = usage.write_usage(str(tmp_path))
    assert path == os.path.join(str(tmp_path), "usage.json")
    data = json.loads(open(path).read())
    assert data["runners"]["claude"]["output"] == 100
    assert sorted(os.listdir(tmp_path)) == ["home", "usage.json"]
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_write_usage_never_raises(tmp_path):
    _write(tmp_path, CLAUDE_REL, [_cost()])
    (tmp_path / "usage.json").mkdir()
    assert usage.write_usage(str(tmp_path)) is None


def test_cli_single_folder(tmp_path, capsys):
    _write(tmp_path, CLAUDE_REL, [_cost()])
    assert usage.main(["usage.py", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("claude model=m-1 input=10 output=100")
    assert "usd=0.5000" in out


def test_cli_all_table(tmp_path, capsys):
    logs = tmp_path / "logs"
    _write(logs / "RUN1" / "e0", CLAUDE_REL, [_cost()])
    _write(logs / "RUN2" / "e1", f"{AGY_LOGS}/transcript_full.jsonl", [_planner(3, 100, 10, 5)])
    (logs / "RUN3" / "e0").mkdir(parents=True)
    assert usage.main(["usage.py", "--all", str(logs)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == list(usage.TABLE_COLS)
    assert len(lines) == 3
    assert lines[1].split() == ["RUN1", "e0", "claude", "m-1", "10", "100", "1000", "200", "0.5000", "false"]
    assert lines[2].split() == ["RUN2", "e1", "agy", "g-1", "100", "10", "5", "0", "-", "true"]


def test_cli_bad_args(capsys):
    assert usage.main(["usage.py"]) == 2
