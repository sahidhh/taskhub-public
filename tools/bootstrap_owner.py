"""Make the first owner token.

No endpoint can create an owner without an owner. This tool makes a token, prints it once on stdout,
and inserts only its SHA-256 hash into `devices` through `wrangler d1 execute`.
The token is never written to disk and never passed to wrangler.

Usage:
    python tools/bootstrap_owner.py --env dev --local
    python tools/bootstrap_owner.py --env production --remote [--force]
Exit codes: 0 done, 1 an owner already exists (use --force), 2 wrangler failed.
"""
import argparse
import hashlib
import json
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

HUB = Path(__file__).resolve().parent.parent / "hub"
# Database names as in hub/wrangler.toml. dev is the default env; production needs --env production.
TARGETS = {"dev": ("taskhub-dev", []), "production": ("taskhub", ["--env", "production"])}


def new_token():
    """32 random bytes as base64url (43 chars), the same shape the hub makes."""
    return secrets.token_urlsafe(32)


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def wrangler_cmd(env, where, sql):
    db, extra = TARGETS[env]
    npx = shutil.which("npx") or "npx"
    return [npx, "wrangler", "d1", "execute", db, *extra, where, "--json", "--command", sql]


def owner_count(output):
    """Read `SELECT COUNT(*) AS n` from `wrangler d1 execute --json` output."""
    start = output.find("[")
    data = json.loads(output[start:])
    return int(data[0]["results"][0]["n"])


def main(argv=None, run=subprocess.run, out=sys.stdout, err=sys.stderr):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--env", choices=sorted(TARGETS), required=True)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--local", action="store_true")
    where.add_argument("--remote", action="store_true")
    ap.add_argument("--force", action="store_true", help="add an owner although one exists")
    args = ap.parse_args(argv)
    flag = "--local" if args.local else "--remote"

    check = run(
        wrangler_cmd(args.env, flag, "SELECT COUNT(*) AS n FROM devices WHERE scope = 'owner' AND revoked_at IS NULL"),
        cwd=HUB, capture_output=True, text=True,
    )
    if check.returncode != 0:
        print("wrangler failed while checking for an owner. Is the migration applied?", file=err)
        return 2
    try:
        existing = owner_count(check.stdout)
    except (ValueError, KeyError, IndexError):
        print("Could not read the owner count from wrangler output.", file=err)
        return 2
    if existing > 0 and not args.force:
        print(f"{existing} active owner device(s) already exist. Use --force to add another.", file=err)
        return 1

    token = new_token()
    device_id = "owner-" + secrets.token_hex(4)
    sql = (
        "INSERT INTO devices(id, name, scope, token_hash, created) VALUES("
        f"'{device_id}', 'owner', 'owner', '{token_hash(token)}', {int(time.time() * 1000)})"
    )
    ins = run(wrangler_cmd(args.env, flag, sql), cwd=HUB, capture_output=True, text=True)
    if ins.returncode != 0:
        print("wrangler failed while inserting the owner. No token was issued.", file=err)
        return 2
    print(f"Owner device {device_id} created. Token (shown once, store it now):", file=out)
    print(token, file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
