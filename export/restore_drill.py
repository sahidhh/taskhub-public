"""Monthly restore drill: latest SQL dump -> `taskhub-drill` -> exporter -> diff with the export repo.

Usage:
    python export/restore_drill.py --dump-dir DIR --repo DIR --work DIR --drill-url URL --token-file FILE
        [--ntfy-url URL --ntfy-token-file FILE] [--dry-run]
Steps, in order:
    1. reset the drill database: list its tables from sqlite_master at run time (not `sqlite_%`, not `_cf_%`),
       then drop each one. An empty database is a no-op. (Not delete+create: that changes the database_id
       and breaks the drill Worker binding.)
    2. wrangler d1 execute taskhub-drill --remote --file <latest dump> --yes
    3. export/export.py against the drill Worker into --work (no private tasks)
    4. export/treediff.py <repo> <work> --exclude-private   (exit 0 = pass)
    5. ntfy the result to `taskhub-ops`; on failure also to `tasks`
--dry-run prints every command and ntfy call in that order and runs nothing (no file or token is read).
The drill token file and the ntfy token file are paths from args or env (TASKHUB_DRILL_TOKEN_FILE,
TASKHUB_NTFY_TOKEN_FILE); their content is never printed.
Exit codes: 0 pass, 1 diff found, 2 failure of a step.
"""
import argparse
import importlib.util
import json
import os
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DRILL_DB = "taskhub-drill"


def _load_nightly():
    spec = importlib.util.spec_from_file_location("taskhub_export_nightly_for_drill", HERE / "nightly.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nightly = _load_nightly()


def latest_dump(folder):
    dumps = sorted(p for p in Path(folder).glob("taskhub-*.sql") if p.is_file())
    return dumps[-1] if dumps else None


LIST_SQL = ("SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%'")
RESET_PLACEHOLDER = "drop each table listed above (names from sqlite_master at run time)"


def list_tables_cmd():
    return ["wrangler", "d1", "execute", DRILL_DB, "--remote", "--json", "--command", LIST_SQL]


def parse_table_names(text):
    """Table names from `wrangler d1 execute --json` output, or None if the text has no usable result.

    Wrangler prints a JSON array of statement results: [{"results": [{"name": "t"}], "success": true, ...}].
    Output may carry extra lines (warnings), so try each '[' or '{' as the start of the JSON value.
    A single object instead of an array is accepted too. An empty `results` list is a valid empty database.
    """
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch not in "[{":
            continue
        try:
            val, _ = dec.raw_decode(text, i)
        except ValueError:
            continue
        blocks = val if isinstance(val, list) else [val]
        names, seen = [], False
        for b in blocks:
            if not isinstance(b, dict) or not isinstance(b.get("results"), list):
                continue
            seen = True
            for row in b["results"]:
                if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                    return None
                names.append(row["name"])
        if seen:
            return names
    return None


def quote_ident(name):
    return '"' + name.replace('"', '""') + '"'


def drop_cmd(names):
    """One wrangler command that drops every table in `names`, or None if there is nothing to drop.

    FK handling: `PRAGMA defer_foreign_keys = on` in the same batch defers FK checks to the end of the batch,
    so the listed order does not matter. No retry by dependency order. Names are filtered again here:
    internal `sqlite_*` and `_cf_*` tables are never dropped, even if the list result contains them.
    """
    safe = [n for n in names if not n.startswith(("sqlite_", "_cf_"))]
    if not safe:
        return None
    sql = "PRAGMA defer_foreign_keys = on; " + "; ".join(f"DROP TABLE IF EXISTS {quote_ident(n)}" for n in safe) + ";"
    return ["wrangler", "d1", "execute", DRILL_DB, "--remote", "--command", sql]


def build_steps(python, dump, repo, work, drill_url, token_file):
    """The three commands after the reset, in run order. `dump` may be a placeholder string in a dry run."""
    return [
        ("load dump into taskhub-drill", ["wrangler", "d1", "execute", DRILL_DB, "--remote", "--file", str(dump), "--yes"]),
        ("export from the drill Worker", [python, str(HERE / "export.py"), "--url", drill_url, "--token-file", str(token_file),
                                          "--out", str(work)]),
        ("diff repo and drill export, private excluded", [python, str(HERE / "treediff.py"), str(repo), str(work),
                                                          "--exclude-private"]),
    ]


def main(argv=None, run=None, post=None, out=sys.stdout, err=sys.stderr):
    run = run or (lambda cmd: nightly.run_cmd(cmd))
    post = post or nightly.http_post
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dump-dir", required=True)
    ap.add_argument("--repo", required=True, help="clone of tasks-export")
    ap.add_argument("--work", required=True, help="folder for the drill export")
    ap.add_argument("--drill-url", default=os.environ.get("TASKHUB_DRILL_URL"))
    ap.add_argument("--token-file", default=os.environ.get("TASKHUB_DRILL_TOKEN_FILE"))
    ap.add_argument("--ntfy-url", default=os.environ.get("TASKHUB_NTFY_URL"))
    ap.add_argument("--ntfy-token-file", default=os.environ.get("TASKHUB_NTFY_TOKEN_FILE"))
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not args.drill_url or not args.token_file:
        print("--drill-url and --token-file (or TASKHUB_DRILL_URL, TASKHUB_DRILL_TOKEN_FILE) are required.", file=err)
        return 2
    dump = latest_dump(args.dump_dir)
    ntfy_base = (args.ntfy_url or "<ntfy-url>").rstrip("/")

    if args.dry_run:
        steps = build_steps(args.python, dump or f"<latest taskhub-*.sql in {args.dump_dir}>", args.repo, args.work,
                            args.drill_url, args.token_file)
        print(f"1. list tables in taskhub-drill: {shlex.join(list_tables_cmd())}", file=out)
        print(f"2. {RESET_PLACEHOLDER}", file=out)
        for i, (label, cmd) in enumerate(steps, 3):
            print(f"{i}. {label}: {shlex.join(cmd)}", file=out)
        print(f"6. ntfy result: POST {ntfy_base}/{nightly.OPS_TOPIC} (token file {args.ntfy_token_file or '<ntfy-token-file>'})", file=out)
        print(f"7. on failure also: POST {ntfy_base}/{nightly.TASKS_TOPIC}", file=out)
        return 0

    def send(topic, title, text, priority):
        nightly.notify(post, args.ntfy_url, args.ntfy_token_file, topic, title, text, priority, err)

    def report(code, text):
        ok = code == 0
        title = "taskhub restore drill " + ("passed" if ok else "FAILED")
        send(nightly.OPS_TOPIC, title, text, 2 if ok else 3)
        if not ok:
            send(nightly.TASKS_TOPIC, title, text, 3)
        print(f"{title}: {text}", file=out if ok else err)
        return code

    if dump is None:
        return report(2, f"no dump in {args.dump_dir}")
    code, text = run(list_tables_cmd())
    if code:
        return report(2, f"list drill tables failed (exit {code}): {text.strip()[-200:]}")
    names = parse_table_names(text)
    if names is None:
        return report(2, "reset: cannot parse the table list from wrangler --json output")
    drop = drop_cmd(names)
    if drop:
        code, text = run(drop)
        if code:
            return report(2, f"drop drill tables failed (exit {code}): {text.strip()[-200:]}")
    for label, cmd in build_steps(args.python, dump, args.repo, args.work, args.drill_url, args.token_file):
        code, text = run(cmd)
        if code:
            tail = text.strip()[-200:]
            return report(1 if cmd[-1] == "--exclude-private" and code == 1 else 2,
                          f"{label} failed (exit {code}): {tail}")
    return report(0, f"zero diff for {dump.name}")


if __name__ == "__main__":
    sys.exit(main())
