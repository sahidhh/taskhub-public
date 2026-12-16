"""Weekly SQL dump of the hub D1 database, 8 kept. The dump includes private tasks and stays on the box.

Usage:
    python export/sqldump.py --dir DIR [--db taskhub] [--keep 8] [--ntfy-url URL --ntfy-token-file FILE]
Runs `wrangler d1 export DB --remote --output FILE` through an injectable runner. The dump is written to a
`.part` file, renamed after success, and set to mode 600. After a good dump the tool deletes the oldest
`taskhub-*.sql` files so exactly --keep remain. A failed dump deletes the partial file and keeps all old dumps.
Exit codes: 0 done, 2 failure.
"""
import argparse
import importlib.util
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREFIX = "taskhub-"
SUFFIX = ".sql"


def _load_nightly():
    spec = importlib.util.spec_from_file_location("taskhub_export_nightly_for_sqldump", HERE / "nightly.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nightly = _load_nightly()


def dump_name(now):
    return f"{PREFIX}{now.strftime('%Y%m%dT%H%M%SZ')}{SUFFIX}"


def list_dumps(folder):
    """Dump files, oldest first (the UTC stamp in the name sorts by time)."""
    return sorted(p for p in Path(folder).glob(f"{PREFIX}*{SUFFIX}") if p.is_file())


def rotate(folder, keep=8):
    """Delete the oldest dumps so at most `keep` remain. Returns the deleted paths."""
    dumps = list_dumps(folder)
    gone = dumps[: max(0, len(dumps) - keep)]
    for p in gone:
        p.unlink()
    return gone


def wrangler_cmd(db, target):
    return ["wrangler", "d1", "export", db, "--remote", "--output", str(target)]


def main(argv=None, run=None, now=None, post=None, out=sys.stdout, err=sys.stderr):
    run = run or (lambda cmd: nightly.run_cmd(cmd))
    post = post or nightly.http_post
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", required=True)
    ap.add_argument("--db", default="taskhub")
    ap.add_argument("--keep", type=int, default=8)
    ap.add_argument("--ntfy-url", default=os.environ.get("TASKHUB_NTFY_URL"))
    ap.add_argument("--ntfy-token-file", default=os.environ.get("TASKHUB_NTFY_TOKEN_FILE"))
    args = ap.parse_args(argv)
    if args.keep < 1:
        print("--keep must be 1 or more.", file=err)
        return 2
    now = now or datetime.now(timezone.utc)
    folder = Path(args.dir)
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / dump_name(now)
    part = final.with_name(final.name + ".part")

    def fail(text):
        part.unlink(missing_ok=True)
        print(text, file=err)
        nightly.notify(post, args.ntfy_url, args.ntfy_token_file, nightly.OPS_TOPIC, "taskhub sql dump failed", text, 3, err)
        return 2

    old_umask = os.umask(0o077)  # the .part file holds private tasks: never group or world readable
    try:
        code, text = run(wrangler_cmd(args.db, part))
    finally:
        os.umask(old_umask)
    if code:
        return fail(f"wrangler d1 export failed (exit {code}): {text.strip()[-200:]}")
    if not part.is_file() or part.stat().st_size == 0:
        return fail("wrangler wrote no dump file.")
    part.replace(final)
    try:
        os.chmod(final, 0o600)
    except OSError:
        pass
    gone = rotate(folder, args.keep)
    print(f"dumped {final.name}; kept {len(list_dumps(folder))}, removed {len(gone)}", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
