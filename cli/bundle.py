"""Plan bundle parser, local scan and size check. Port of hub/src/logic/bundle.ts and the scan order of
hub/src/routes/plan-bundle.ts (plan bundles). Tier2 and tier3.
Python-vs-JS notes: use fullmatch (never `$`), [0-9] not \\d, explicit JS whitespace, ASCII character classes."""
import importlib.util
import re
from pathlib import Path


def _consts():
    path = Path(__file__).resolve().parent / "generated" / "schema_consts.py"
    spec = importlib.util.spec_from_file_location("taskhub_bundle_schema_consts", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_C = _consts()
LIMITS = _C.LIMITS
KEY_RX = re.compile(_C.KEY_LIKE_REGEX)
NAME_KEY_RX = re.compile(_C.KEY_LIKE_NAME_REGEX)
NAME_RX_ONE = re.compile(_C.NAME_REGEX)

# JS \s and trim() whitespace; Python's differs (it has \x1c-\x1f, lacks ﻿).
WS = "\t\n\v\f\r    -     　﻿"
# WS is a regex class body (it holds the range  - ), so str.strip needs the plain characters: strip(WS) also cut "-".
WS_CHARS = "".join(chr(c) for c in [*range(9, 14), 32, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF])
LT = "\n\r  "
CHAIN_ADVICE = "A bundle has at most 12 steps. Split the work into chained tasks with blocked_by."

SUFFIX_RX = re.compile("(.*?)(?: \\((T[0-9]+(?:\\+T[0-9]+)*)\\))?(?: gate: ([^" + WS + "]+))?")
GATE_RX = re.compile("G[0-4]")
SPEC_RX = re.compile("Spec:[" + WS + "]*([^" + WS + "]+)")
STEP_RX = re.compile("- S([0-9]+) - ([^" + WS + "][^" + LT + "]*)")
STEP_START_RX = re.compile("- S[0-9]")
STEP_AT_RX = re.compile("- S([0-9]+) - ")
FRONT_RX = re.compile("([A-Za-z_]+):[" + WS + "]*([^" + LT + "]*)")
COMMENT_RX = re.compile("[" + WS + "]+#[^" + LT + "]*")
GATE_ORDER = ["G0", "G1", "G2", "G3", "G4"]
# Windows device names (REQ-F033): the stem before the first dot, any case. COM10 and LPT0 are not reserved.
RESERVED_RX = re.compile("(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", re.I)
SEG = "[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}"
NAME_RX = re.compile(SEG + "(?:/" + SEG + "){0,3}")


def _lines(text):
    return re.split("\r?\n", text)


def _utf16_key(s):
    return s.encode("utf-16-be", "surrogatepass")


def is_bundle_name(name):
    if len(name) > LIMITS["planPathChars"] or NAME_RX.fullmatch(name) is None:
        return False
    return all(not s.endswith(".") and RESERVED_RX.fullmatch(s.split(".")[0]) is None for s in name.split("/"))


def parse_plan(text):
    steps, errors, seen, count = [], set(), set(), 0
    for raw in _lines(text):
        line = raw.rstrip(WS_CHARS)
        if not STEP_START_RX.match(line):
            continue
        count += 1
        m = STEP_RX.fullmatch(line)
        if not m:
            errors.add("bad_line")
            continue
        n, title = int(m.group(1)), m.group(2)
        if n < 1 or n > LIMITS["planMaxSteps"]:
            errors.add("bad_number")
            continue
        if n in seen:
            errors.add("duplicate_number")
            continue
        if len(title) > LIMITS["nameChars"]:
            errors.add("title_too_long")
            continue
        seen.add(n)
        steps.append((n, title))
    if count > LIMITS["planMaxSteps"]:
        errors.add("too_many_steps")
    return steps, sorted(errors)


def _frontmatter(text):
    lines = _lines(text)
    out = {}
    if lines[0] != "---":
        return out
    i = 1
    while i < len(lines) and lines[i] != "---":
        m = FRONT_RX.fullmatch(lines[i])
        if m:
            out[m.group(1)] = (COMMENT_RX.sub("", m.group(2), count=1).strip(WS_CHARS), i + 1)
        i += 1
    return out


LEVEL_RX = re.compile("[0-4]")


def _task_gates(fm, file, gates, problems):
    """Frontmatter `gate: G<N>` and the old `gate_level: N` (REQ-F034). Both count; the caller takes the highest. A bad value is bad_gate, never ignored."""
    if "gate" in fm:
        if GATE_RX.fullmatch(fm["gate"][0]):
            gates.append(fm["gate"][0])
        else:
            problems.append({"file": file, "line": fm["gate"][1], "code": "bad_gate"})
    if "gate_level" in fm:
        if LEVEL_RX.fullmatch(fm["gate_level"][0]):
            gates.append("G" + fm["gate_level"][0])
        else:
            problems.append({"file": file, "line": fm["gate_level"][1], "code": "bad_gate"})


def _list_of(v):
    m = re.fullmatch(r"\[(.*)\]", v, re.S) if v is not None else None
    return [x for x in (p.strip(WS_CHARS) for p in m.group(1).split(",")) if x] if m else []


def _good_model(v):
    i = v.find(":")
    return i > 0 and NAME_RX_ONE.fullmatch(v[:i]) is not None and NAME_RX_ONE.fullmatch(v[i + 1:]) is not None


HEADING_RX = re.compile("# ([0-9]+): ([^" + LT + "]*)")
BLOCKED_RX = re.compile("\\*\\*Blocked by:\\*\\*[ \t]*([^" + LT + "]*)")
ISSUE_RX = re.compile("issues/[^/]+\\.md")


def _no_zeros(d):
    return re.sub("^0+(?=[0-9])", "", d)


def _parse_tier2(files, spec_path):
    """Tier2 (spec: Bundle layouts). Same order of problems as the hub. spec_path comes from the push, not a file."""
    problems = []
    has_file = any(f["name"] == "spec.md" for f in files)
    has_path = spec_path is not None and spec_path != ""
    if has_file and has_path:
        problems.append({"file": "spec.md", "line": 0, "code": "spec_conflict"})
    elif not has_file and not has_path:
        problems.append({"file": "spec.md", "line": 0, "code": "missing_spec"})
    if has_path and not is_bundle_name(spec_path):
        problems.append({"file": "spec_path", "line": 0, "code": "bad_name"})
    issues = sorted((f for f in files if ISSUE_RX.fullmatch(f["name"])), key=lambda f: _utf16_key(f["name"]))
    if not issues:
        problems.append({"file": "issues", "line": 0, "code": "no_steps"})
    elif len(issues) > LIMITS["planMaxSteps"]:
        problems.append({"file": "issues", "line": 0, "code": "too_many_steps"})
    if problems:
        return None, problems

    def base(n):
        return n[len("issues/"):-len(".md")]

    def num_of(n):
        m = re.match("([0-9]+)-", base(n))
        return _no_zeros(m.group(1)) if m else None

    steps = []
    for idx, f in enumerate(issues):
        lines = _lines(f["text"])
        fm = _frontmatter(f["text"])
        body_start = 0
        if lines[0] == "---":
            body_start = lines.index("---", 1) + 1 if "---" in lines[1:] else len(lines)
        title, blocked, head_done = base(f["name"]), None, False
        for i in range(body_start, len(lines)):
            line = lines[i].rstrip(WS_CHARS)
            if not head_done and line.startswith("# "):
                head_done = True
                hm = HEADING_RX.fullmatch(line)
                if hm and hm.group(2).strip(WS_CHARS) != "":
                    title = hm.group(2).strip(WS_CHARS)
            if blocked is None:
                bm = BLOCKED_RX.match(line)
                if bm and bm.end() == len(line):
                    blocked = (bm.group(1), i + 1)
        if len(title) > LIMITS["nameChars"]:
            problems.append({"file": f["name"], "line": 1, "code": "title_too_long"})
        gates = []
        reqs = set(_list_of(fm["requirements"][0] if "requirements" in fm else None))
        _task_gates(fm, f["name"], gates, problems)
        model = None
        if "model" in fm:
            if _good_model(fm["model"][0]):
                model = fm["model"][0]
            else:
                problems.append({"file": f["name"], "line": fm["model"][1], "code": "bad_model"})
        deps, dep_line = [], 0
        if "dependencies" in fm:
            deps, dep_line = _list_of(fm["dependencies"][0]), fm["dependencies"][1]
        elif blocked is not None and not blocked[0].startswith("None"):
            deps, dep_line = re.findall("[0-9]+", blocked[0]), blocked[1]
        for dep in deps:
            if re.fullmatch("[0-9]+", dep):
                at = next((k for k, o in enumerate(issues) if num_of(o["name"]) is not None and num_of(o["name"]) == _no_zeros(dep)), -1)
            else:
                want = dep[:-3] if dep.endswith(".md") else dep
                at = next((k for k, o in enumerate(issues) if base(o["name"]) == want), -1)
            if at < 0 or at >= idx:
                problems.append({"file": f["name"], "line": dep_line, "code": "dependency_order"})
                break
        top = "G0"
        for g in gates:
            if GATE_ORDER.index(g) > GATE_ORDER.index(top):
                top = g
        steps.append({"n": idx + 1, "title": title, "files": [f["name"]], "gate": top if top in ("G3", "G4") else None,
                      "model": model, "requirements": sorted(reqs, key=_utf16_key)})
    if problems:
        return None, problems
    return {"layout": "tier2", "spec_path": spec_path if has_path else None, "steps": steps}, []


def parse_bundle(layout, files, spec_path=None):
    """Return (manifest | None, problems). Problems are {file, line, code}. A given spec_path is the spec path for either layout."""
    if layout == "tier2":
        return _parse_tier2(files, spec_path)
    plan = next((f for f in files if f["name"] == "PLAN.md"), None)
    if plan is None:
        return None, [{"file": "PLAN.md", "line": 0, "code": "no_steps"}]
    problems = []
    steps_in, errs = parse_plan(plan["text"])
    too_many = "too_many_steps" in errs
    for code in errs:
        if code == "bad_number" and too_many:
            continue
        problems.append({"file": "PLAN.md", "line": 0, "code": code})
    if not steps_in and not problems:
        problems.append({"file": "PLAN.md", "line": 0, "code": "no_steps"})
    spec_path_given = spec_path  # a given spec_path (--spec-path) wins over the PLAN.md Spec line
    step_line, spec_path = {}, None
    for i, raw in enumerate(_lines(plan["text"])):
        line = raw.rstrip(WS_CHARS)
        sm = STEP_AT_RX.match(line)
        if sm and int(sm.group(1)) not in step_line:
            step_line[int(sm.group(1))] = i + 1
        pm = SPEC_RX.match(line) if spec_path is None else None
        if pm:
            if is_bundle_name(pm.group(1)):
                spec_path = pm.group(1)
            else:
                spec_path = ""
                problems.append({"file": "PLAN.md", "line": i + 1, "code": "bad_name"})
    steps = []
    for n, title in steps_in:
        at = step_line.get(n, 0)
        m = SUFFIX_RX.fullmatch(title)
        ids = m.group(2).split("+") if m.group(2) else []
        task_files = []
        for tid in ids:
            hit = [f for f in files if f["name"].startswith(f"tasks/{tid}-") and f["name"].endswith(".md")]
            if len(hit) == 1:
                task_files.append(hit[0])
            else:
                problems.append({"file": "PLAN.md", "line": at, "code": "missing_task_file"})
        gates = []
        if m.group(3) is not None:
            if GATE_RX.fullmatch(m.group(3)):
                gates.append(m.group(3))
            else:
                problems.append({"file": "PLAN.md", "line": at, "code": "bad_gate"})
        model, reqs = None, set()
        for f in task_files:
            fm = _frontmatter(f["text"])
            reqs.update(_list_of(fm["requirements"][0] if "requirements" in fm else None))
            _task_gates(fm, f["name"], gates, problems)
            if "model" in fm:
                val, ln = fm["model"]
                if not _good_model(val):
                    problems.append({"file": f["name"], "line": ln, "code": "bad_model"})
                elif model is not None and model != val:
                    problems.append({"file": f["name"], "line": ln, "code": "model_conflict"})
                else:
                    model = val
        top = "G0"
        for g in gates:
            if GATE_ORDER.index(g) > GATE_ORDER.index(top):
                top = g
        steps.append({"n": n, "title": m.group(1), "files": [f["name"] for f in task_files],
                      "gate": top if top in ("G3", "G4") else None, "model": model,
                      "requirements": sorted(reqs, key=_utf16_key)})
    if spec_path_given:
        if is_bundle_name(spec_path_given):
            spec_path = spec_path_given
        else:
            problems.append({"file": "spec_path", "line": 0, "code": "bad_name"})
    if problems:
        return None, problems
    return {"layout": layout, "spec_path": spec_path, "steps": steps}, []


def scan_bundle(layout, files, spec_path=None):
    """Hub check order (routes/plan-bundle.ts). Return (manifest | None, problems, total_bytes). Never holds key text."""
    if len(files) > LIMITS["planBundleFiles"]:
        return None, [{"file": "", "line": 0, "code": "too_many_files"}], 0
    name_keys = [{"file": f"#{i}", "line": 0, "code": "key_like"} for i, f in enumerate(files)
                 if len(f["name"]) <= LIMITS["planPathChars"] and NAME_KEY_RX.search(f["name"])]
    if name_keys:
        return None, name_keys, 0
    seen, bad = set(), []
    keys = [f["name"].lower() for f in files]
    for i, f in enumerate(files):
        k = keys[i]
        if not is_bundle_name(f["name"]) or k in seen or any(o.startswith(k + "/") for o in keys):
            bad.append({"file": f["name"], "line": 0, "code": "bad_name"})
        seen.add(k)
    if bad:
        return None, bad, 0
    total, big = 0, []
    for f in files:
        size = len(f["text"].encode("utf-8"))
        if size > LIMITS["docBytes"]:
            big.append({"file": f["name"], "line": 0, "code": "too_large"})
        total += size
    if big or total > LIMITS["planBundleBytes"]:
        return None, big or [{"file": "", "line": 0, "code": "too_large"}], total
    keyed = [{"file": f["name"], "line": i + 1, "code": "key_like"}
             for f in files for i, ln in enumerate(f["text"].split("\n")) if KEY_RX.search(ln)]
    if keyed:
        return None, keyed, total
    manifest, problems = parse_bundle(layout, files, spec_path)
    return manifest, problems, total
