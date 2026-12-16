"""Token usage summary of the archived runner transcripts (<folder>/home/**) -> <folder>/usage.json.

Claude: cost-state records win over per-message sums. Other runners: only transcript_full.jsonl, deduped by step_index.
Cost is the API list price equivalent, not subscription spend.
"""
import collections
import json
import logging
import os
import sys
import tempfile

log = logging.getLogger(__name__)

CLAUDE_MARK = ".claude/projects/"
AGY_MARK = ".gemini/antigravity-cli/brain/"
AGY_FILE = ".system_generated/logs/transcript_full.jsonl"
FIELDS = ("input", "output", "cache_read", "cache_write")
TABLE_COLS = ("run", "epoch", "family", "model", "input", "output", "cache_read", "cache_write", "usd", "partial")


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _dig(obj, *keys):
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _records(path, stats):
    try:
        fh = open(path, "rb")
    except OSError:
        stats["unreadable"] += 1
        return
    with fh:
        try:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    stats["bad_lines"] += 1
                    continue
                if isinstance(rec, dict):
                    yield rec
                else:
                    stats["bad_lines"] += 1
        except OSError:
            stats["unreadable"] += 1


def _find_files(folder):
    """Return [(relative '/' path under home, full path)] of regular *.jsonl files."""
    home = os.path.join(folder, "home")
    found = []
    for root, _dirs, files in os.walk(home):
        for name in sorted(files):
            full = os.path.join(root, name)
            if name.endswith(".jsonl") and not os.path.islink(full):
                found.append((os.path.relpath(full, home).replace(os.sep, "/"), full))
    return sorted(found)


def _new_family():
    return {"tokens": dict.fromkeys(FIELDS, 0), "thinking": None, "usd": None, "models": collections.Counter(),
            "sources": set(), "partial": False, "records": 0}


def _add(fam, inp, out, c_read, c_write, thinking=None, usd=None, model=None):
    t = fam["tokens"]
    t["input"] += inp
    t["output"] += out
    t["cache_read"] += c_read
    t["cache_write"] += c_write
    if thinking is not None:
        fam["thinking"] = (fam["thinking"] or 0) + thinking
    if usd is not None:
        fam["usd"] = (fam["usd"] or 0.0) + usd
    if model:
        fam["models"][model] += inp + out + c_read + c_write


def _claude_file(path, fam, stats):
    costs, msgs = {}, {}
    for rec in _records(path, stats):
        kind = rec.get("type")
        if kind == "cost-state":
            costs[str(rec.get("sessionId"))] = rec
        elif kind == "assistant":
            usage = _dig(rec, "message", "usage")
            if isinstance(usage, dict):
                key = _dig(rec, "message", "id") or len(msgs)
                msgs[key] = (_dig(rec, "message", "model"), usage)
    if costs:
        for rec in costs.values():
            _claude_cost(rec, fam)
        fam["sources"].add("cost-state")
    elif msgs:
        for model, usage in msgs.values():
            _claude_message(model, usage, fam)
        fam["sources"].add("messages")


def _claude_cost(rec, fam):
    usage = rec.get("modelUsage")
    for model, mu in (usage.items() if isinstance(usage, dict) else ()):
        if not isinstance(mu, dict):
            continue
        cost = mu.get("costUSD")
        _add(fam, _num(mu.get("inputTokens")), _num(mu.get("outputTokens")),
             _num(mu.get("cacheReadInputTokens")), _num(mu.get("cacheCreationInputTokens")),
             _num(mu.get("thinkingTokens")), float(cost) if isinstance(cost, (int, float)) else None, model)
    fam["records"] += 1


def _claude_message(model, usage, fam):
    thinking = _dig(usage, "output_tokens_details", "thinking_tokens")
    _add(fam, _num(usage.get("input_tokens")), _num(usage.get("output_tokens")),
         _num(usage.get("cache_read_input_tokens")), _num(usage.get("cache_creation_input_tokens")),
         _num(thinking) if thinking is not None else None, None, model if isinstance(model, str) else None)
    fam["records"] += 1


def _agy_file(path, fam, stats, notes, brain):
    steps = {}
    for rec in _records(path, stats):
        step = rec.get("step_index")
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        if isinstance(step, bool) or not isinstance(step, int):
            stats["bad_lines"] += 1
            continue
        steps[step] = rec
    for rec in steps.values():
        model = rec.get("model")
        _add(fam, _num(rec.get("input_tokens")), _num(rec.get("output_tokens")),
             _num(rec.get("cache_read_tokens")), 0, None, None, model if isinstance(model, str) else None)
        fam["records"] += 1
    if steps and min(steps) > 0:
        fam["partial"] = True
        notes.append(f"{brain}: first step_index is {min(steps)}, earlier steps missing")
    if steps:
        fam["sources"].add("transcript_full")


def _classify(rel):
    parts = rel.split("/")
    if len(parts) < 2:
        return None, None
    if CLAUDE_MARK in "/" + rel:
        return "claude", None
    if AGY_MARK in "/" + rel:
        tail = rel.split(AGY_MARK, 1)[1]
        brain, _, rest = tail.partition("/")
        if rest == AGY_FILE:
            return parts[0], brain
    return None, None


def _finish(fam):
    models = [m for m, _n in fam["models"].most_common()]
    sources = sorted(fam["sources"])
    usd = fam["usd"]
    return {"model": models[0] if models else None, "models": models, **fam["tokens"], "thinking": fam["thinking"],
            "api_equiv_usd": None if usd is None else round(usd, 6),
            "source": sources[0] if len(sources) == 1 else ("mixed" if sources else None),
            "partial": fam["partial"], "records": fam["records"]}


def _total(runners):
    total = {k: sum(r[k] for r in runners.values()) for k in FIELDS}
    known = [r["thinking"] for r in runners.values() if r["thinking"] is not None]
    usd = [r["api_equiv_usd"] for r in runners.values()]
    total["thinking"] = sum(known) if known else None
    total["usd_known"] = round(sum(u for u in usd if u is not None), 6)
    total["api_equiv_usd"] = None if any(u is None for u in usd) else total["usd_known"]
    return total


def summarize(folder):
    stats = collections.Counter()
    notes, fams, ignored = [], {}, 0
    try:
        files = _find_files(folder)
    except OSError:
        files = []
        notes.append("transcript scan failed")
    for rel, full in files:
        family, brain = _classify(rel)
        if family is None:
            ignored += 1
            continue
        fam = fams.setdefault(family, _new_family())
        if brain is None:
            _claude_file(full, fam, stats)
        else:
            _agy_file(full, fam, stats, notes, brain)
    for name, label in (("bad_lines", "malformed lines skipped"), ("unreadable", "unreadable files"),
                        (None, "files ignored (unknown format or duplicate copy)")):
        count = ignored if name is None else stats[name]
        if count:
            notes.append(f"{count} {label}")
    runners = {name: _finish(fam) for name, fam in sorted(fams.items())}
    return {"runners": runners, "total": _total(runners),
            "partial": any(r["partial"] for r in runners.values()), "notes": notes}


def write_usage(folder):
    tmp = None
    try:
        if not _find_files(folder):
            return None
        path = os.path.join(folder, "usage.json")
        fd, tmp = tempfile.mkstemp(prefix=".usage.", suffix=".tmp", dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(summarize(folder), fh, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return path
    except (OSError, ValueError) as exc:
        log.warning("usage write failed: %s", type(exc).__name__)
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return None


def _usd(value):
    return "-" if value is None else f"{value:.4f}"


def _rows(folder):
    summary = summarize(folder)
    return [(name, r) for name, r in summary["runners"].items()]


def _line(name, r):
    return (f"{name} model={r['model']} input={r['input']} output={r['output']} cache_read={r['cache_read']} "
            f"cache_write={r['cache_write']} usd={_usd(r['api_equiv_usd'])} partial={str(r['partial']).lower()}")


def _table(rows):
    table = [TABLE_COLS] + rows
    widths = [max(len(str(row[i])) for row in table) for i in range(len(TABLE_COLS))]
    return ["  ".join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip() for row in table]


def _all_rows(log_dir):
    rows = []
    for run in sorted(os.listdir(log_dir)):
        run_dir = os.path.join(log_dir, run)
        if not os.path.isdir(run_dir):
            continue
        for epoch in sorted(os.listdir(run_dir)):
            folder = os.path.join(run_dir, epoch)
            if not (epoch.startswith("e") and os.path.isdir(os.path.join(folder, "home"))):
                continue
            for name, r in _rows(folder):
                rows.append((run, epoch, name, r["model"] or "-", r["input"], r["output"], r["cache_read"],
                             r["cache_write"], _usd(r["api_equiv_usd"]), str(r["partial"]).lower()))
    return rows


def main(argv):
    try:
        if len(argv) == 3 and argv[1] == "--all":
            rows = _all_rows(argv[2])
            print("\n".join(_table(rows)) if rows else "no transcripts")
        elif len(argv) == 2 and argv[1] != "--all":
            rows = _rows(argv[1])
            print("\n".join(_line(n, r) for n, r in rows) if rows else "no transcripts")
        else:
            print("usage: usage.py <archive_folder> | --all <log_dir>", file=sys.stderr)
            return 2
    except OSError as exc:
        print(f"usage failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
