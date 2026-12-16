"""Nightly export into a clone of the private repo `tasks-export`.

Usage:
    python export/nightly.py --url HUB --token-file FILE --repo DIR [--remote URL] [--ntfy-url URL --ntfy-token-file FILE]
Steps: export (no private tasks) into DIR, `git add -A`, commit ONLY when `git status --porcelain` is not empty,
then `git push origin HEAD`. If DIR does not exist and --remote is given, the tool clones it first.
--include-private is refused with exit 1: private task text never goes into the repo.
Paths of secret files come from args or env (TASKHUB_EXPORT_TOKEN_FILE, TASKHUB_NTFY_TOKEN_FILE). A token is
never printed and never put on a command line. A failure sends one ntfy to topic `taskhub-ops` when ntfy is set.
Exit codes: 0 done (committed or nothing to commit), 1 refused option, 2 failure.
"""
import argparse
import importlib.util
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
GIT_ID = ["-c", "user.name=taskhub-export", "-c", "user.email=taskhub-export@localhost"]
OPS_TOPIC = "taskhub-ops"
TASKS_TOPIC = "tasks"


def _load_export():
    spec = importlib.util.spec_from_file_location("taskhub_export_export_for_nightly", HERE / "export.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GIT_PROTOCOLS = "ssh:https:file"  # file: a local bare repo remote (tests, a mounted disk); never ext:: or git://


def check_remote(remote):
    """True when the clone URL cannot be read as a git option or a transport helper (ext::, fd::)."""
    return bool(remote) and not remote.startswith("-") and "::" not in remote and not re.search(r"[\x00-\x1f]", remote)


def run_cmd(cmd, cwd=None):
    """Run a command. Returns (exit code, stdout + stderr text). The default command runner."""
    try:
        env = {**os.environ, "GIT_ALLOW_PROTOCOL": GIT_PROTOCOLS}
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=900, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, type(e).__name__
    return p.returncode, (p.stdout or "") + (p.stderr or "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """An ntfy server never redirects a publish. Refuse, so the bearer token never goes to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"server sent a redirect (HTTP {code}); refused")


def http_post(url, token, title, message, priority):
    """POST one ntfy message. Returns the HTTP status. The token goes only in the Authorization header."""
    headers = {"Title": title, "Priority": str(priority), "User-Agent": "taskhub/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=message.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=30) as r:
        return r.status


def notify(post, base_url, token_file, topic, title, message, priority=3, err=sys.stderr):
    """Send one ntfy message. Returns True if sent. Never raises; never prints the token."""
    if not base_url:
        return False
    if not (base_url.startswith("https://") or re.match(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)", base_url)):
        print("ntfy: the URL must be https (or http on loopback); not sending", file=err)
        return False
    token = ""
    if token_file:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip()
        except OSError:
            print("ntfy: cannot read the token file", file=err)
            return False
    try:
        post(base_url.rstrip("/") + "/" + topic, token, title, message, priority)
    except Exception as e:  # a failed alert must not hide the real result
        print(f"ntfy: send failed ({type(e).__name__})", file=err)
        return False
    return True


def commit_and_push(repo, run=run_cmd, message="nightly export"):
    """git add -A; commit only when status --porcelain is not empty; push. Returns (ok, committed, text)."""
    for cmd in (["git", "add", "-A"],):
        code, text = run(cmd, repo)
        if code:
            return False, False, f"git add failed: {text.strip()[-200:]}"
    code, text = run(["git", "status", "--porcelain"], repo)
    if code:
        return False, False, f"git status failed: {text.strip()[-200:]}"
    committed = bool(text.strip())
    if committed:
        code, text = run(["git", *GIT_ID, "commit", "-q", "-m", message], repo)
        if code:
            return False, False, f"git commit failed: {text.strip()[-200:]}"
    code, text = run(["git", "push", "-q", "origin", "HEAD"], repo)
    if code:
        return False, committed, f"git push failed: {text.strip()[-200:]}"
    return True, committed, "committed" if committed else "no change"


def main(argv=None, get=None, run=run_cmd, post=http_post, out=sys.stdout, err=sys.stderr, now=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default=os.environ.get("TASKHUB_URL"))
    ap.add_argument("--token-file", default=os.environ.get("TASKHUB_EXPORT_TOKEN_FILE"))
    ap.add_argument("--repo", required=True, help="clone of tasks-export")
    ap.add_argument("--remote", help="clone URL, used only when --repo does not exist")
    ap.add_argument("--ntfy-url", default=os.environ.get("TASKHUB_NTFY_URL"))
    ap.add_argument("--ntfy-token-file", default=os.environ.get("TASKHUB_NTFY_TOKEN_FILE"))
    ap.add_argument("--include-private", action="store_true", help="refused")
    ap.add_argument("--allow-shrink", action="store_true", help="one manual run after a real bulk delete or archive")
    args = ap.parse_args(argv)
    if args.include_private:
        print("refused: --include-private never goes into the export repo.", file=err)
        return 1
    if not args.url or not args.token_file:
        print("--url and --token-file (or TASKHUB_URL, TASKHUB_EXPORT_TOKEN_FILE) are required.", file=err)
        return 2

    def fail(text):
        print(text, file=err)
        notify(post, args.ntfy_url, args.ntfy_token_file, OPS_TOPIC, "taskhub export failed", text, 3, err)
        return 2

    repo = Path(args.repo)
    if not (repo / ".git").exists():
        if not args.remote:
            return fail(f"no clone at {repo} and no --remote.")
        if not check_remote(args.remote):
            return fail("refused: --remote must not start with '-' or hold '::'.")
        code, text = run(["git", "clone", "-q", "--", args.remote, str(repo)], None)
        if code:
            return fail(f"git clone failed: {text.strip()[-200:]}")
    exp = _load_export()
    exp_argv = ["--url", args.url, "--token-file", args.token_file, "--out", str(repo)]
    if args.allow_shrink:
        exp_argv.append("--allow-shrink")
    for stale in repo.glob(".tmp-export-*"):  # left by a crash between mkstemp and replace: never commit it
        try:
            stale.unlink()
        except OSError:
            pass
    ebuf_out, ebuf_err = _Buf(), _Buf()
    code = exp.main(exp_argv, get=get or exp.http_get, out=ebuf_out, err=ebuf_err)
    if code:
        return fail(f"export failed (exit {code}): {ebuf_err.text.strip()[-200:]}")
    ok, committed, text = commit_and_push(repo, run)
    if not ok:
        return fail(text)
    if ebuf_err.text.strip():
        print(ebuf_err.text.strip(), file=err)  # warnings (token file mode, entry without a private key)
    print(f"{text}; {ebuf_out.text.strip()}", file=out)
    return 0


class _Buf:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s

    def flush(self):
        pass


if __name__ == "__main__":
    sys.exit(main())
