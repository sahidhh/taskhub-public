"""Set the hub mode (`meta.mode`) to shadow or live through `wrangler d1 execute`.

Usage:
    python tools/hubmode.py shadow --env dev --local
    python tools/hubmode.py live --env production --remote     # remote needs owner approval
Prints the mode that is stored after the change. Exit codes: 0 done, 2 wrangler failed.
`--remote` changes a real database. Run it only after the owner approves the step.
"""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

HUB = Path(__file__).resolve().parent.parent / "hub"
# Database names as in hub/wrangler.toml. dev is the default env; production needs --env production.
TARGETS = {"dev": ("taskhub-dev", []), "production": ("taskhub", ["--env", "production"])}
MODES = ("shadow", "live")


def wrangler_cmd(env, where, sql):
    db, extra = TARGETS[env]
    npx = shutil.which("npx") or "npx"
    return [npx, "wrangler", "d1", "execute", db, *extra, where, "--json", "--command", sql]


def stored_mode(output):
    """Read `SELECT value AS mode` from `wrangler d1 execute --json` output."""
    data = json.loads(output[output.find("["):])
    return data[0]["results"][0]["mode"]


def main(argv=None, run=subprocess.run, out=sys.stdout, err=sys.stderr):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=MODES)
    ap.add_argument("--env", choices=sorted(TARGETS), required=True)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--local", action="store_true")
    where.add_argument("--remote", action="store_true")
    args = ap.parse_args(argv)
    flag = "--local" if args.local else "--remote"

    # The mode comes from the closed MODES list, so the SQL text has no outside input.
    sql = f"UPDATE meta SET value = '{args.mode}' WHERE \"key\" = 'mode'"
    upd = run(wrangler_cmd(args.env, flag, sql), cwd=HUB, capture_output=True, text=True)
    if upd.returncode != 0:
        print("wrangler failed while setting the mode. The mode is unchanged.", file=err)
        return 2
    chk = run(
        wrangler_cmd(args.env, flag, "SELECT value AS mode FROM meta WHERE \"key\" = 'mode'"),
        cwd=HUB, capture_output=True, text=True,
    )
    if chk.returncode != 0:
        print("wrangler failed while reading the mode back.", file=err)
        return 2
    try:
        mode = stored_mode(chk.stdout)
    except (ValueError, KeyError, IndexError):
        print("Could not read the mode from wrangler output.", file=err)
        return 2
    if mode != args.mode:
        print(f"The stored mode is {mode!r}, not {args.mode!r}.", file=err)
        return 2
    print(f"mode = {mode} ({args.env}, {flag[2:]})", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
