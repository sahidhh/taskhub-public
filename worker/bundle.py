"""Checks on a pinned plan bundle before the worker writes it (spec: Worker, Schema)."""
import hashlib
import importlib.util
import os
import re
import unicodedata
from pathlib import Path


def _schema_consts():
    path = Path(__file__).resolve().parent / "generated" / "schema_consts.py"
    spec = importlib.util.spec_from_file_location("taskhub_worker_schema_consts", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.LIMITS, mod.NAME_REGEX


LIMITS, NAME_REGEX = _schema_consts()
MAX_BYTES = LIMITS["planBundleBytes"]


def sha256_of(files):
    """SHA-256 over the sorted `name NUL size NUL text NUL` list. `size` is the UTF-8 byte length of `text`, as the hub counts it."""
    h = hashlib.sha256()
    for f in sorted(files, key=lambda f: f["name"]):
        raw = f["text"].encode("utf-8", "surrogatepass")
        h.update(f"{f['name']}\u0000{len(raw)}\u0000".encode("utf-8") + raw + b"\x00")
    return h.hexdigest()


_SEG = "[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}"
_NAME = re.compile(f"{_SEG}(/{_SEG}){{0,3}}")
MAX_NAME_CHARS = LIMITS["planPathChars"]
# Windows device names (REQ-F033): the stem before the first dot, any case. COM10 and LPT0 are not reserved.
_RESERVED = re.compile("(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", re.I)


def name_ok(name):
    """Bundle file name rule (spec: Name rule, REQ-F033). Same as hub/src/logic/bundle.ts isBundleName."""
    if not isinstance(name, str) or len(name) > MAX_NAME_CHARS or _NAME.fullmatch(name) is None:
        return False
    return all(not s.endswith(".") and _RESERVED.fullmatch(s.split(".")[0]) is None for s in name.split("/"))


def spec_path_ok(clone, spec_path):
    """True when `spec_path` resolves to a regular file inside `clone` (symlinks that leave the clone fail)."""
    if not isinstance(spec_path, str) or not spec_path or "\u0000" in spec_path:
        return False
    root = os.path.realpath(clone)
    target = os.path.realpath(os.path.join(root, spec_path))
    return (target == root or target.startswith(root + os.sep)) is True and target != root and os.path.isfile(target)


_STEP_RX = re.compile(r"^- S(\d+) - (\S.*)$")
_STEP_START_RX = re.compile(r"^- S\d")
_SUFFIX_RX = re.compile(r"^(.*?)(?: \((T\d+(?:\+T\d+)*)\))?(?: gate: (\S+))?$")
_GATE_RX = re.compile(r"^G[0-4]$")
_LEVEL_RX = re.compile(r"^[0-4]$")
_GATE_ORDER = ("G0", "G1", "G2", "G3", "G4")
_SPEC_RX = re.compile(r"^Spec:\s*(\S+)")
_NAME_RX_ONE = re.compile(NAME_REGEX)
_HEADING_RX = re.compile(r"^# ([0-9]+): ([^\n\r\u2028\u2029]*)$")
_BLOCKED_RX = re.compile(r"^\*\*Blocked by:\*\*[ \t]*([^\n\r\u2028\u2029]*)$")
_ISSUE_RX = re.compile(r"^issues/[^/]+\.md$")
_TRAILING_TIER3_RX = re.compile(r"(?:(?:^| )\(T\d+(?:\+T\d+)*\)|(?:^| )gate: \S+)$")


def parse_plan(text):
    """Parse `- Sn - title` lines matching hub/src/logic/plan.ts."""
    steps, errors, seen, lines = [], set(), set(), 0
    for raw in re.split(r"\r?\n", text):
        line = raw.rstrip()
        if not _STEP_START_RX.match(line):
            continue
        lines += 1
        m = _STEP_RX.match(line)
        if not m:
            errors.add("bad_line")
            continue
        n, title = int(m.group(1)), m.group(2)
        if n < 1 or n > LIMITS["planMaxSteps"]:
            errors.add("bad_number")
        elif n in seen:
            errors.add("duplicate_number")
        elif len(title) > LIMITS["nameChars"]:
            errors.add("title_too_long")
        else:
            seen.add(n)
            steps.append({"n": n, "title": title})
    if lines > LIMITS["planMaxSteps"]:
        errors.add("too_many_steps")
    return {"steps": steps, "errors": sorted(errors)}


def _good_model(v):
    i = v.find(":")
    return i > 0 and bool(_NAME_RX_ONE.fullmatch(v[:i])) and bool(_NAME_RX_ONE.fullmatch(v[i + 1 :]))


def _frontmatter(text):
    lines, out = re.split(r"\r?\n", text), {}
    if not lines or lines[0] != "---":
        return out
    for i in range(1, len(lines)):
        if lines[i] == "---":
            break
        m = re.match(r"^([A-Za-z_]+):\s*(.*)$", lines[i])
        if m:
            out[m.group(1)] = (re.sub(r"\s+#.*$", "", m.group(2)).strip(), i + 1)
    return out


def _list_of(v):
    m = re.fullmatch(r"\[(.*)\]", v) if v is not None else None
    return [x.strip() for x in m.group(1).split(",") if x.strip()] if m else []


def _task_gates(fm, file, gates, problems):
    for key, rx, fmt in (("gate", _GATE_RX, "{}"), ("gate_level", _LEVEL_RX, "G{}")):
        if key in fm:
            val, ln = fm[key]
            gates.append(fmt.format(val)) if rx.fullmatch(val) else problems.append({"file": file, "line": ln, "code": "bad_gate"})


def _top_gate(gates):
    top = max(gates, key=lambda g: _GATE_ORDER.index(g), default="G0")
    return top if top in ("G3", "G4") else None


def _no_zeros(d):
    return re.sub(r"^0+(?=[0-9])", "", d)


def _issue_base(name):
    return name[len("issues/") : -len(".md")]


def _issue_num(name):
    m = re.match(r"^([0-9]+)-", _issue_base(name))
    return m.group(1) if m else None


def _parse_tier2(files, spec_path, known_pairs):
    problems = []
    has_spec_file = any(f["name"] == "spec.md" for f in files)
    has_spec_path = spec_path is not None and spec_path != ""
    if has_spec_file and has_spec_path:
        problems.append({"file": "spec.md", "line": 0, "code": "spec_conflict"})
    elif not has_spec_file and not has_spec_path:
        problems.append({"file": "spec.md", "line": 0, "code": "missing_spec"})
    if has_spec_path and not name_ok(spec_path):
        problems.append({"file": "spec_path", "line": 0, "code": "bad_name"})
    issues = sorted((f for f in files if _ISSUE_RX.fullmatch(f["name"])), key=lambda f: f["name"])
    if not issues:
        problems.append({"file": "issues", "line": 0, "code": "no_steps"})
    elif len(issues) > LIMITS["planMaxSteps"]:
        problems.append({"file": "issues", "line": 0, "code": "too_many_steps"})
    if problems:
        return {"manifest": None, "errors": problems}
    steps = []
    for idx, f in enumerate(issues):
        lines, fm = re.split(r"\r?\n", f["text"]), _frontmatter(f["text"])
        body_start = 0
        if lines and lines[0] == "---":
            end = next((j for j in range(1, len(lines)) if lines[j] == "---"), -1)
            body_start = len(lines) if end < 0 else end + 1
        title, blocked, head_done = _issue_base(f["name"]), None, False
        for i in range(body_start, len(lines)):
            line = lines[i].rstrip()
            if not head_done and line.startswith("# "):
                head_done = True
                hm = _HEADING_RX.fullmatch(line)
                if hm and hm.group(2).strip():
                    title = hm.group(2).strip()
            if blocked is None:
                bm = _BLOCKED_RX.fullmatch(line)
                if bm:
                    blocked = (bm.group(1), i + 1)
        if len(title) > LIMITS["nameChars"]:
            problems.append({"file": f["name"], "line": 1, "code": "title_too_long"})
        gates = []
        _task_gates(fm, f["name"], gates, problems)
        model = None
        if "model" in fm:
            mval, mline = fm["model"]
            if _good_model(mval):
                model = mval
                if known_pairs is not None and model not in known_pairs:
                    problems.append({"file": f["name"], "line": mline, "code": "unknown_model_pair"})
            else:
                problems.append({"file": f["name"], "line": mline, "code": "bad_model"})
        deps, dep_line = [], 0
        if "dependencies" in fm:
            deps, dep_line = _list_of(fm["dependencies"][0]), fm["dependencies"][1]
        elif blocked is not None and not blocked[0].startswith("None"):
            deps, dep_line = re.findall(r"[0-9]+", blocked[0]), blocked[1]
        for dep in deps:
            if re.fullmatch(r"[0-9]+", dep):
                at = next((j for j, o in enumerate(issues) if _issue_num(o["name"]) is not None and _no_zeros(_issue_num(o["name"])) == _no_zeros(dep)), -1)
            else:
                stem = re.sub(r"\.md$", "", dep)
                at = next((j for j, o in enumerate(issues) if _issue_base(o["name"]) == stem), -1)
            if at < 0 or at >= idx:
                problems.append({"file": f["name"], "line": dep_line, "code": "dependency_order"})
                break
        reqs = sorted(set(_list_of(fm["requirements"][0] if "requirements" in fm else None)))
        steps.append({"n": idx + 1, "title": title, "files": [f["name"]], "gate": _top_gate(gates), "model": model, "requirements": reqs})
    if problems:
        return {"manifest": None, "errors": problems}
    return {"manifest": {"layout": "tier2", "spec_path": spec_path if has_spec_path else None, "steps": steps}, "errors": []}


def parse_bundle(layout, files, spec_path=None, known_pairs=None):
    """Parse tier2 or tier3 plan bundle matching hub/src/logic/bundle.ts."""
    if layout == "tier2":
        return _parse_tier2(files, spec_path, known_pairs)
    plan = next((f for f in files if f["name"] == "PLAN.md"), None)
    if not plan:
        return {"manifest": None, "errors": [{"file": "PLAN.md", "line": 0, "code": "no_steps"}]}
    problems = []
    parsed = parse_plan(plan["text"])
    too_many = "too_many_steps" in parsed["errors"]
    for code in parsed["errors"]:
        if not (code == "bad_number" and too_many):
            problems.append({"file": "PLAN.md", "line": 0, "code": code})
    if not parsed["steps"] and not problems:
        problems.append({"file": "PLAN.md", "line": 0, "code": "no_steps"})
    step_line, found_spec = {}, None
    for i, raw in enumerate(re.split(r"\r?\n", plan["text"])):
        line = raw.rstrip()
        sm = re.match(r"^- S(\d+) - ", line)
        if sm and int(sm.group(1)) not in step_line:
            step_line[int(sm.group(1))] = i + 1
        pm = _SPEC_RX.match(line) if found_spec is None else None
        if pm:
            if name_ok(pm.group(1)):
                found_spec = pm.group(1)
            else:
                found_spec = ""
                problems.append({"file": "PLAN.md", "line": i + 1, "code": "bad_name"})
    steps = []
    for s in parsed["steps"]:
        at, m = step_line.get(s["n"], 0), _SUFFIX_RX.fullmatch(s["title"])
        ids = m.group(2).split("+") if m.group(2) else []
        task_files = []
        for tid in ids:
            hit = [f for f in files if f["name"].startswith(f"tasks/{tid}-") and f["name"].endswith(".md")]
            task_files.append(hit[0]) if len(hit) == 1 else problems.append({"file": "PLAN.md", "line": at, "code": "missing_task_file"})
        gates = []
        if m.group(3) is not None:
            gates.append(m.group(3)) if _GATE_RX.fullmatch(m.group(3)) else problems.append({"file": "PLAN.md", "line": at, "code": "bad_gate"})
        model, reqs = None, set()
        for f in task_files:
            fm = _frontmatter(f["text"])
            reqs.update(_list_of(fm["requirements"][0] if "requirements" in fm else None))
            _task_gates(fm, f["name"], gates, problems)
            if "model" in fm:
                mval, mline = fm["model"]
                if not _good_model(mval):
                    problems.append({"file": f["name"], "line": mline, "code": "bad_model"})
                elif model is not None and model != mval:
                    problems.append({"file": f["name"], "line": mline, "code": "model_conflict"})
                else:
                    model = mval
                    if known_pairs is not None and model not in known_pairs:
                        problems.append({"file": f["name"], "line": mline, "code": "unknown_model_pair"})
        steps.append({"n": s["n"], "title": m.group(1), "files": [f["name"] for f in task_files], "gate": _top_gate(gates), "model": model, "requirements": sorted(reqs)})
    if spec_path is not None and spec_path != "":
        if name_ok(spec_path):
            found_spec = spec_path
        else:
            problems.append({"file": "spec_path", "line": 0, "code": "bad_name"})
    if problems:
        return {"manifest": None, "errors": problems}
    return {"manifest": {"layout": layout, "spec_path": found_spec, "steps": steps}, "errors": []}


def _slug(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:40].strip("-") or "untitled"


def _clean_title(title, *, strip_tier3_suffix=False):
    s = re.sub(r"\s+", " ", re.sub(r"[\r\n\u2028\u2029]", " ", str(title))).strip()
    if strip_tier3_suffix:
        while True:
            nxt = _TRAILING_TIER3_RX.sub("", s).strip()
            if nxt == s:
                break
            s = nxt
    elif _TRAILING_TIER3_RX.search(s):
        raise ValueError("title contains trailing tier3 suffix")
    s = s[:200].strip()
    if not s:
        raise ValueError("empty title")
    return s


def _check_bundle_limits(files):
    if len(files) > LIMITS["planBundleFiles"]:
        raise ValueError("too many bundle files")
    total = 0
    for f in files:
        sz = len(f["text"].encode("utf-8"))
        if sz > LIMITS["docBytes"]:
            raise ValueError(f"doc too large: {f['name']}")
        total += sz
    if total > MAX_BYTES:
        raise ValueError("bundle exceeds planBundleBytes")


def _fm_block(entries):
    kept = [f"{k}: {v}" for k, v in entries if v]
    return "---\n" + "\n".join(kept) + "\n---\n" if kept else ""


def rebuild_tier2(files, *, mode, checkpoints=None, step_n=None, parts=None, spec_path=None):
    """Rebuild tier2 issues/*.md for merge_continue or split."""
    parsed = parse_bundle("tier2", files, spec_path=spec_path)
    if parsed["errors"]:
        raise ValueError(f"invalid tier2 bundle: {parsed['errors']}")
    issues = sorted((f for f in files if _ISSUE_RX.fullmatch(f["name"])), key=lambda f: f["name"])
    n_tot = len(issues)
    if mode == "merge_continue":
        cp_by_n = {c["n"]: c for c in (checkpoints or [])}
        kept_idx = [i for i in range(1, n_tot + 1) if cp_by_n.get(i, {}).get("state") != "completed"]
        if not kept_idx:
            raise ValueError("no incomplete steps")
        idx_map = {old: pos + 1 for pos, old in enumerate(kept_idx)}
    elif mode == "split":
        if not parts or len(parts) < 2 or step_n is None or not (1 <= step_n <= n_tot):
            raise ValueError("invalid split args")
        k = len(parts)
        if n_tot - 1 + k > LIMITS["planMaxSteps"]:
            raise ValueError("too_many_steps")
        idx_map = {i: (i if i < step_n else (step_n + k - 1 if i == step_n else i + k - 1)) for i in range(1, n_tot + 1)}
    else:
        raise ValueError(f"unknown mode: {mode}")
    num_map, stem_map = {}, {}
    for i, f in enumerate(issues, 1):
        new_n, onum = idx_map.get(i), _issue_num(f["name"])
        if onum is not None:
            num_map[_no_zeros(onum)] = new_n
        stem_map[_issue_base(f["name"])] = new_n

    def remap_deps(deps):
        mapped = {f"{t:02d}" for d in deps for t in [num_map.get(_no_zeros(d)) if re.fullmatch(r"[0-9]+", d) else stem_map.get(re.sub(r"\.md$", "", d))] if t is not None}
        return sorted(mapped)

    def rewrite_issue(f, new_n):
        nn, base = f"{new_n:02d}", _issue_base(f["name"])
        m_slug = re.match(r"^[0-9]+-(.+)$", base)
        fslug = m_slug.group(1) if m_slug else _slug(base)
        lines, fm = re.split(r"\r?\n", f["text"]), _frontmatter(f["text"])
        out_lines, head_done, dep_done = [], False, False
        in_fm = len(lines) > 0 and lines[0] == "---"
        fm_end = next((j for j in range(1, len(lines)) if lines[j] == "---"), -1) if in_fm else -1
        for idx_l, ln in enumerate(lines):
            if in_fm and 0 < idx_l < fm_end and ln.startswith("dependencies:"):
                out_lines.append(f"dependencies: [{', '.join(remap_deps(_list_of(fm['dependencies'][0])))}]")
                dep_done = True
            elif (not in_fm or idx_l > fm_end) and not head_done and ln.startswith("# "):
                head_done = True
                hm = _HEADING_RX.fullmatch(ln.rstrip())
                out_lines.append(f"# {nn}: {hm.group(2).strip()}" if hm else ln)
            elif (not in_fm or idx_l > fm_end) and not dep_done and "dependencies" not in fm and _BLOCKED_RX.fullmatch(ln.rstrip()):
                bm = _BLOCKED_RX.fullmatch(ln.rstrip())
                dep_done = True
                rd = remap_deps([] if bm.group(1).startswith("None") else re.findall(r"[0-9]+", bm.group(1)))
                out_lines.append(f"**Blocked by:** {', '.join(rd) if rd else 'None'}")
            else:
                out_lines.append(ln)
        return {"name": f"issues/{nn}-{fslug}.md", "text": "\n".join(out_lines)}

    new_files = [f for f in files if f["name"] == "spec.md"]
    for i, f in enumerate(issues, 1):
        if mode == "merge_continue":
            if i in idx_map:
                new_files.append(rewrite_issue(f, idx_map[i]))
        elif i != step_n:
            new_files.append(rewrite_issue(f, idx_map[i]))
        else:
            step_meta, fm = parsed["manifest"]["steps"][i - 1], _frontmatter(f["text"])
            old_deps = _list_of(fm["dependencies"][0]) if "dependencies" in fm else []
            if not old_deps:
                for ln in re.split(r"\r?\n", f["text"]):
                    bm = _BLOCKED_RX.fullmatch(ln.rstrip())
                    if bm:
                        old_deps = [] if bm.group(1).startswith("None") else re.findall(r"[0-9]+", bm.group(1))
                        break
            base_deps = remap_deps(old_deps)
            for j, part in enumerate(parts):
                pn, ct = step_n + j, _clean_title(part["title"])
                nn = f"{pn:02d}"
                deps = base_deps if j == 0 else [f"{pn - 1:02d}"]
                entries = [("gate", step_meta["gate"] if j == 0 else None), ("model", step_meta["model"]), ("requirements", f"[{', '.join(step_meta['requirements'])}]" if step_meta["requirements"] else None), ("dependencies", f"[{', '.join(deps)}]")]
                body = (part.get("body") or "").strip() or f"Split from step {step_n}."
                new_files.append({"name": f"issues/{nn}-{_slug(ct)}.md", "text": f"{_fm_block(entries)}# {nn}: {ct}\n\n{body}\n"})
    _check_bundle_limits(new_files)
    if parse_bundle("tier2", new_files, spec_path=spec_path)["errors"]:
        raise ValueError("rebuilt tier2 bundle failed validation")
    return new_files


def rebuild_tier3(files, *, mode, checkpoints=None, step_n=None, parts=None, spec_path=None, strip_suffix=True):
    """Rebuild tier3 PLAN.md + tasks/T*.md for merge_continue or split."""
    parsed = parse_bundle("tier3", files, spec_path=spec_path)
    if parsed["errors"]:
        raise ValueError(f"invalid tier3 bundle: {parsed['errors']}")
    plan, steps = next(f for f in files if f["name"] == "PLAN.md"), parsed["manifest"]["steps"]
    by_name = {f["name"]: f for f in files}
    max_t = max([int(m.group(1)) for f in files if (m := re.match(r"^tasks/T(\d+)-.*\.md$", f["name"]))] + [int(m.group(1)) for m in re.finditer(r"\bT(\d+)\b", plan["text"])], default=0)
    plan_lines, out_lines = re.split(r"\r?\n", plan["text"]), []
    if mode == "merge_continue":
        cp_by_n = {c["n"]: c for c in (checkpoints or [])}
        kept = {s["n"] for s in steps if cp_by_n.get(s["n"], {}).get("state") != "completed"}
        if not kept:
            raise ValueError("no incomplete steps")
        kept_files = {fn for s in steps if s["n"] in kept for fn in s["files"]}
        nxt = 1
        for raw in plan_lines:
            m = _STEP_RX.match(raw.rstrip())
            if m:
                if int(m.group(1)) in kept:
                    out_lines.append(f"- S{nxt} - {m.group(2)}")
                    nxt += 1
            else:
                out_lines.append(raw)
        new_files = [{"name": "PLAN.md", "text": "\n".join(out_lines)}] + [by_name[fn] for fn in sorted(kept_files) if fn in by_name]
    elif mode == "split":
        target = next((s for s in steps if s["n"] == step_n), None) if parts and len(parts) >= 2 and step_n is not None else None
        if not target:
            raise ValueError("invalid split args")
        k = len(parts)
        if len(steps) - 1 + k > LIMITS["planMaxSteps"]:
            raise ValueError("too_many_steps")
        other_refs = {fn for s in steps if s["n"] != step_n for fn in s["files"]}
        new_task_files, new_step_lines = [], []
        for j, part in enumerate(parts):
            tid, ct = f"T{max_t + 1 + j:03d}", _clean_title(part["title"], strip_tier3_suffix=strip_suffix)
            gate_tok = f" gate: {target['gate']}" if j == 0 and target["gate"] else ""
            new_step_lines.append(f"- S{step_n + j} - {ct} ({tid}){gate_tok}")
            entries = [("id", tid), ("gate", target["gate"] if j == 0 else None), ("model", target["model"]), ("requirements", f"[{', '.join(target['requirements'])}]" if target["requirements"] else None)]
            body = (part.get("body") or "").strip() or f"Split from step {step_n}."
            new_task_files.append({"name": f"tasks/{tid}-{_slug(ct)}.md", "text": f"{_fm_block(entries)}# {tid}: {ct}\n\n{body}\n"})
        for raw in plan_lines:
            m = _STEP_RX.match(raw.rstrip())
            if m:
                sn = int(m.group(1))
                out_lines.extend(new_step_lines) if sn == step_n else out_lines.append(f"- S{sn + k - 1} - {m.group(2)}" if sn > step_n else raw)
            else:
                out_lines.append(raw)
        kept_existing = [f for f in files if f["name"] != "PLAN.md" and (f["name"] not in target["files"] or f["name"] in other_refs)]
        new_files = [{"name": "PLAN.md", "text": "\n".join(out_lines)}] + kept_existing + new_task_files
    else:
        raise ValueError(f"unknown mode: {mode}")
    _check_bundle_limits(new_files)
    if parse_bundle("tier3", new_files, spec_path=spec_path)["errors"]:
        raise ValueError("rebuilt tier3 bundle failed validation")
    return new_files


def rebuild_legacy_plan(plan_text, *, mode, checkpoints=None, step_n=None, parts=None, spec_bytes=0):
    """Rebuild legacy plan doc for merge_continue or split."""
    parsed = parse_plan(plan_text)
    if parsed["errors"] or not parsed["steps"]:
        raise ValueError(f"invalid plan: {parsed['errors']}")
    lines, out = re.split(r"\r?\n", plan_text), []
    if mode == "merge_continue":
        cp_by_n = {c["n"]: c for c in (checkpoints or [])}
        kept = {s["n"] for s in parsed["steps"] if cp_by_n.get(s["n"], {}).get("state") != "completed"}
        if not kept:
            raise ValueError("no incomplete steps")
        nxt = 1
        for raw in lines:
            m = _STEP_RX.match(raw.rstrip())
            if m:
                if int(m.group(1)) in kept:
                    out.append(f"- S{nxt} - {m.group(2)}")
                    nxt += 1
            else:
                out.append(raw)
    elif mode == "split":
        if not parts or len(parts) < 2 or step_n is None or all(s["n"] != step_n for s in parsed["steps"]):
            raise ValueError("invalid split args")
        k = len(parts)
        if len(parsed["steps"]) - 1 + k > LIMITS["planMaxSteps"]:
            raise ValueError("too_many_steps")
        for raw in lines:
            m = _STEP_RX.match(raw.rstrip())
            if m:
                sn = int(m.group(1))
                if sn == step_n:
                    for j, part in enumerate(parts):
                        out.append(f"- S{step_n + j} - {_clean_title(part['title'])}")
                        for bl in (re.split(r"\r?\n", part.get("body") or "") if (part.get("body") or "").strip() else ()):
                            out.append(f"  {bl}" if bl else "")
                else:
                    out.append(f"- S{sn + k - 1} - {m.group(2)}" if sn > step_n else raw)
            else:
                out.append(raw)
    else:
        raise ValueError(f"unknown mode: {mode}")
    res = "\n".join(out)
    check = parse_plan(res)
    if check["errors"] or not (1 <= len(check["steps"]) <= LIMITS["planMaxSteps"]):
        raise ValueError(f"rebuilt plan invalid: {check['errors']}")
    if spec_bytes + len(res.encode("utf-8")) > LIMITS["specPlusPlanBytes"]:
        raise ValueError("specPlusPlanBytes exceeded")
    return res
