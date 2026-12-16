"""Compare two task trees by task id. Deterministic, stdlib only.

Usage:
    python export/treediff.py A B [--exclude-private]
Prints one line per difference, then `N differences`. Exit codes: 0 no difference, 1 differences, 2 bad input.

A tree holds task folders named `<26-char ULID>-<slug>`, live or under `_deleted/`. Per task the tool compares
the bytes of task.md, spec.md, plan.md and attachments/*. It ignores run.md, plan-bundle.json and plan-bundle/*
(the exporter writes them; they are not task documents) and every file that is not part of a task folder.
A folder name that differs only in the slug is reported as a difference.
--exclude-private skips every task that is private in either tree: the id is in `_private.txt`,
or its task.md has `private: true`.
"""
import argparse
import re
import sys
from pathlib import Path

ULID_DIR = re.compile(r"^([0-9A-HJKMNP-TV-Z]{26})-")
DOC_FILES = ("task.md", "spec.md", "plan.md")


def _task_files(folder):
    """{relpath: bytes} of the compared files of one task folder."""
    out = {}
    for name in DOC_FILES:
        f = folder / name
        if f.is_file():
            out[name] = f.read_bytes()
    att = folder / "attachments"
    if att.is_dir():
        for f in sorted(att.rglob("*")):
            if f.is_file():
                out["attachments/" + f.relative_to(att).as_posix()] = f.read_bytes()
    return out


def load_tree(root):
    """({key: (folder_name, files)}, private_ids). key is `<id>` or `_deleted/<id>`."""
    root = Path(root)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    tasks = {}
    for base, prefix in ((root, ""), (root / "_deleted", "_deleted/")):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            m = ULID_DIR.match(d.name) if d.is_dir() else None
            if m:
                tasks[prefix + m.group(1)] = (d.name, _task_files(d))
    private = set()
    listing = root / "_private.txt"
    if listing.is_file():
        for line in listing.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if parts:
                private.add(parts[-1])
    for key, (_, files) in tasks.items():
        head = files.get("task.md", b"").split(b"\n---\n", 1)[0]
        if b"\nprivate: true" in head:
            private.add(key.rsplit("/", 1)[-1])
    return tasks, private


def diff_trees(a, b, exclude_private=False):
    """Sorted list of difference lines. Empty list means the trees match."""
    ta, pa = load_tree(a)
    tb, pb = load_tree(b)
    skip = (pa | pb) if exclude_private else set()
    lines = []
    for key in sorted(set(ta) | set(tb)):
        if key.rsplit("/", 1)[-1] in skip:
            continue
        if key not in tb:
            lines.append(f"{key}: only in a")
            continue
        if key not in ta:
            lines.append(f"{key}: only in b")
            continue
        (na, fa), (nb, fb) = ta[key], tb[key]
        if na != nb:
            lines.append(f"{key}: folder name differs ({na} / {nb})")
        for rel in sorted(set(fa) | set(fb)):
            if rel not in fb:
                lines.append(f"{key}: {rel} only in a")
            elif rel not in fa:
                lines.append(f"{key}: {rel} only in b")
            elif fa[rel] != fb[rel]:
                lines.append(f"{key}: {rel} differs")
    return lines


def main(argv=None, out=sys.stdout, err=sys.stderr):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--exclude-private", action="store_true")
    args = ap.parse_args(argv)
    try:
        lines = diff_trees(args.a, args.b, args.exclude_private)
    except OSError as e:
        print(f"cannot read tree: {e}", file=err)
        return 2
    for line in lines:
        print(line, file=out)
    print(f"{len(lines)} differences", file=out)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
