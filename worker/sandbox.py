"""Sandbox launcher. Stdlib only. Real effect on Linux with sudo only.

The wrapper (user taskworker) starts the runner as `taskrun` through `sudo -n -u taskrun` with a cleared env:
HOME, PATH and TASKHUB_* only. The runner sees its clone, the snapshot folder and its per-run HOME.
Every side effect goes through an injected function so tests run on any host.
"""
import json
import os
import re
import secrets
import subprocess
import threading

import gitflow

USER = "taskrun"
HOME_ROOT = "/var/lib/taskrun"
CLONE_ROOT = "/var/lib/taskhub/clones"
LOG_ROOT = "/var/lib/taskhub/logs"
RUN_PATH = "/usr/local/bin:/usr/bin:/bin"
RUN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RUNNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENV_NAME_RE = re.compile(r"^TASKHUB_[A-Z0-9_]+$")
OAUTH_ENV = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
CD_EXEC = 'cd "$0" && exec "$@"'
SECRET_CD_EXEC = 'IFS= read -r S && export CLAUDE_CODE_OAUTH_TOKEN="$S" && unset S && cd "$0" && exec "$@" </dev/null'
HOME_TOKEN_CD_EXEC = (
    'IFS= read -r S && mkdir -p "$HOME/.gemini/antigravity-cli" && '
    '(umask 077 && printf "%s\\n" "$S" > "$HOME/.gemini/antigravity-cli/antigravity-oauth-token") && '
    'unset S && cd "$0" && exec "$@" </dev/null'
)
# Regular files only, each under 64 MB. The caller caps the total and checks every member again.
TRANSCRIPT_TAR_SCRIPT = (
    'cd "$1" 2>/dev/null || exit 0; '
    'find . -type f -name "*.jsonl" -size -65536k -print0 | tar --null --no-recursion -T - -cf -'
)
RUN_TOKEN_CD_EXEC = (
    'IFS= read -r S && export TASKHUB_RUN_TOKEN="$S" TASKHUB_TOKEN="$S" && unset S && cd "$0" && exec "$@" </dev/null'
)
SECRET_MODES = {
    "TASKHUB_RUN_TOKEN": RUN_TOKEN_CD_EXEC,
    "CLAUDE_CODE_OAUTH_TOKEN": SECRET_CD_EXEC,
    "oauth-home": HOME_TOKEN_CD_EXEC,
}


class SandboxError(Exception):
    pass


def _check_run(run_id):
    if not RUN_RE.match(str(run_id)):
        raise SandboxError("bad run id")
    return str(run_id)


def _check_runner(runner):
    text = str(runner)
    if ".." in text or not RUNNER_RE.match(text):
        raise SandboxError("bad runner name")
    return text


def _mkdir(path, mode):
    os.makedirs(path, exist_ok=True)
    os.chmod(path, mode)


_KILL_TREE_SCRIPT = r"""
import json, os, signal, sys

sig = getattr(signal, "SIG" + sys.argv[1])
roots = {int(x) for x in json.loads(sys.argv[2]) if int(x) > 1}
tags = {("TASKHUB_SANDBOX_ID=" + t).encode("utf-8") for t in json.loads(sys.argv[3]) if t}
me = os.getpid()
my_uid = os.geteuid()
my_pgid = os.getpgrp()
my_sid = os.getsid(0)

procs = {}
for name in os.listdir("/proc"):
    if not (name.isascii() and name.isdigit()):
        continue
    pid = int(name)
    if pid <= 1 or pid == me:
        continue
    try:
        if os.stat(f"/proc/{pid}").st_uid != my_uid:
            continue
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
        rparen = raw.rfind(b")")
        if rparen == -1:
            continue
        fields = raw[rparen + 2:].split()
        ppid, pgid, sid = int(fields[1]), int(fields[2]), int(fields[3])
    except (OSError, ValueError, IndexError):
        continue
    env_hit = False
    if tags:
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                items = set(fh.read().split(b"\0"))
            env_hit = bool(tags & items)
        except OSError:
            pass
    procs[pid] = (ppid, pgid, sid, env_hit)

matched = set()
target_pgids = set()
target_sids = set()
for pid, (ppid, pgid, sid, env_hit) in procs.items():
    if env_hit or pid in roots or ppid in roots or pgid in roots or sid in roots:
        matched.add(pid)
        if pgid > 1 and pgid != my_pgid:
            target_pgids.add(pgid)
        if sid > 1 and sid != my_sid:
            target_sids.add(sid)

changed = True
while changed:
    changed = False
    for pid, (ppid, pgid, sid, _) in procs.items():
        if pid in matched:
            continue
        if ppid in matched or pgid in target_pgids or sid in target_sids:
            matched.add(pid)
            if pgid > 1 and pgid != my_pgid:
                target_pgids.add(pgid)
            if sid > 1 and sid != my_sid:
                target_sids.add(sid)
            changed = True

for pgid in sorted(target_pgids):
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass
for pid in sorted(matched):
    try:
        os.kill(pid, sig)
    except OSError:
        pass
print(json.dumps({"pgids": sorted(target_pgids), "sids": sorted(target_sids)}))
"""


def _rm_local(path):
    """Remove wrapper-owned leftovers, empty 0700 dirs, files, or symlinks."""
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    try:
        os.rmdir(path)
        return
    except OSError:
        pass
    # A per-runner HOME (0700, taskrun) inside the wrapper-owned run folder: taskrun empties it but cannot unlink it
    # (no write on the parent), and shutil.rmtree must open it first (EACCES). rmdir needs no access to the child.
    try:
        names = os.listdir(path)
    except OSError:
        names = []
    for name in names:
        child = os.path.join(path, name)
        if not os.path.islink(child) and os.path.isdir(child):
            try:
                os.rmdir(child)
            except OSError:
                pass
    try:
        os.rmdir(path)
        return
    except OSError:
        pass
    gitflow.rmtree(path)


def _mount_plugins(home, plugins):
    """Link configured plugin directories into the run HOME and disable remote self-updates."""
    plugins_dir = os.path.join(home, ".gemini", "config", "plugins")
    os.makedirs(plugins_dir, mode=0o700, exist_ok=True)
    for plugin_dir in plugins:
        name = os.path.basename(plugin_dir.rstrip("/"))
        link_path = os.path.join(plugins_dir, name)
        if os.path.lexists(link_path):
            os.unlink(link_path)
        os.symlink(plugin_dir, link_path)
        if name == "agy-fast":
            cache_dir = os.path.join(home, ".gemini", "cache", "agy-fast")
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            cfg_path = os.path.join(cache_dir, "config.json")
            with open(cfg_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write('{"autoUpdate": "off"}\n')
            os.chmod(cfg_path, 0o600)


def prepare_runner_home(sandbox, allow, run_id, runner):
    """Prepare a runner HOME, passing configured plugins only when present."""
    plugins = allow.plugins(runner)
    if plugins:
        return sandbox.prepare_home(run_id, runner, plugins=plugins)
    return sandbox.prepare_home(run_id, runner)


class Sandbox:
    def __init__(self, user=USER, home_root=HOME_ROOT, run=subprocess.run, popen=subprocess.Popen,
                 chown=gitflow.chown_tree):
        self.user, self.home_root = user, home_root
        self._run, self._popen, self._chown = run, popen, chown
        self._lock = threading.Lock()
        self._started = []  # (proc, tag) started since last cleanup
        self._pgids = set()
        self._sids = set()

    # per-run (and optional per-runner) HOME, mode 0700, owned by taskrun, removed after the run
    def home_path(self, run_id, runner=None):
        base = os.path.join(self.home_root, _check_run(run_id))
        if runner is None:
            return base
        return os.path.join(base, _check_runner(runner))

    def prepare_home(self, run_id, runner=None, plugins=None):
        base = self.home_path(run_id)
        if runner is None:
            if os.path.lexists(base):
                self.remove_tree(base)
            _mkdir(base, 0o700)
            self._chown(base, self.user)
            return base
        _mkdir(base, 0o755)
        home = self.home_path(run_id, runner)
        if os.path.lexists(home):
            self.remove_tree(home)
        _mkdir(home, 0o700)
        if plugins:
            _mount_plugins(home, plugins)
        self._chown(home, self.user)
        return home

    def make_snapshot_dir(self, path, files):
        """Snapshot folder: owned by the wrapper, mode 0755, files 0644. taskrun reads, never writes."""
        _mkdir(path, 0o755)
        for name, text in files.items():
            parts = name.split("/")
            if any(p in ("", ".", "..") or "\\" in p or "\u0000" in p for p in parts):
                raise SandboxError("bad snapshot file name")
            if name.startswith("/") or (len(parts) > 1 and parts[0] != "bundle"):
                raise SandboxError("bad snapshot file name")
            for i in range(1, len(parts)):  # nested names are only for the bundle folder (REQ-F030)
                try:
                    _mkdir(os.path.join(path, *parts[:i]), 0o755)
                except OSError:
                    raise SandboxError("bad snapshot file name") from None
            target = os.path.join(path, *parts)
            try:
                with open(target, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
                os.chmod(target, 0o644)
            except OSError:
                raise SandboxError("bad snapshot file name") from None
        return path

    # env and argv
    def child_env(self, run_id, home, token, hub_url, clone, snapshot_dir, llm_url,
                  extra=None, epoch=None, runner_env=None):
        """The whole env of the runner. Nothing from the wrapper env, no worker token, no LLM key."""
        checked_run = _check_run(run_id)
        env = {
            "HOME": home,
            "PATH": RUN_PATH,
            "TASKHUB_RUN_ID": checked_run,
            "TASKHUB_RUN": checked_run,
            "TASKHUB_EPOCH": "" if epoch is None else str(epoch),
            "TASKHUB_CLONE": clone,
            "TASKHUB_SNAPSHOT": snapshot_dir,
        }
        if token is not None:
            env["TASKHUB_RUN_TOKEN"] = token
            env["TASKHUB_TOKEN"] = token
        if hub_url is not None:
            env["TASKHUB_URL"] = hub_url
        if llm_url is not None:
            env["TASKHUB_LLM_URL"] = llm_url
        for name, value in (extra or {}).items():
            if not ENV_NAME_RE.match(name):
                raise SandboxError(f"env name {name} is not TASKHUB_*")
            env[name] = value
        for name, value in (runner_env or {}).items():
            if name not in OAUTH_ENV:
                raise SandboxError(f"runner env {name} is not allowed")
            env[name] = value
        for name, value in env.items():
            if not isinstance(value, str) or "\0" in value or "=" in name:
                raise SandboxError(f"bad env value for {name}")
        return env

    def argv(self, env, clone, cmd, secret_name=None, tag=None):
        """sudo -n -u taskrun env -i K=V ... sh -c 'cd clone && exec cmd' (cwd is the clone)."""
        if not cmd:
            raise SandboxError("empty command")
        if secret_name is not None and secret_name not in SECRET_MODES:
            raise SandboxError(f"unsupported secret_name {secret_name}")
        script = SECRET_MODES[secret_name] if secret_name else CD_EXEC
        pairs = [f"{k}={v}" for k, v in env.items()]
        if tag is not None:
            pairs.append(f"TASKHUB_SANDBOX_ID={tag}")
        return ["sudo", "-n", "-u", self.user, "--", "env", "-i", *pairs, "/bin/sh", "-c", script, clone, *cmd]

    def confine_argv(self, env, clone, cmd, bind_snapshot=True):
        """Prefix `cmd` with bubblewrap: root read-only, writes only in the run HOME, clone and /tmp.

        Hides the worker secrets and the other runs' folders, and gives the runner its own pid namespace with a
        fresh /proc. The network stays shared: the nft egress rules and the loopback forwarder still apply.
        """
        if not cmd:
            raise SandboxError("empty command")
        home, snap = env.get("HOME"), env.get("TASKHUB_SNAPSHOT")
        if not home or not clone or (bind_snapshot and not snap):
            raise SandboxError("bwrap needs HOME, TASKHUB_SNAPSHOT and the clone path")
        args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                "--tmpfs", "/etc/taskworker", "--tmpfs", "/srv/taskhub", "--tmpfs", "/var/tmp", "--tmpfs", "/var/lib/taskhub",
                "--tmpfs", HOME_ROOT, "--tmpfs", CLONE_ROOT, "--tmpfs", LOG_ROOT,
                "--bind", home, home, "--bind", clone, clone]
        if bind_snapshot:
            args += ["--ro-bind", snap, snap]
        args += ["--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try", "--cap-drop", "ALL",
                 "--new-session", "--die-with-parent", "--"]
        return [*args, *cmd]

    def start(self, env, clone, cmd, secret=None, secret_name="CLAUDE_CODE_OAUTH_TOKEN", **popen_kw):
        """Start the runner. Pass optional one-line secret through stdin, never argv or env."""
        tag = secrets.token_hex(16)
        kw = dict(popen_kw)
        run_token = env.get("TASKHUB_RUN_TOKEN")
        if run_token and env.get("TASKHUB_TOKEN") not in (None, run_token):
            # both would stay on the sudo command line (visible in ps)
            raise SandboxError("TASKHUB_TOKEN differs from TASKHUB_RUN_TOKEN: refuse to put both on the command line")
        if secret is None and run_token and env.get("TASKHUB_TOKEN") in (None, run_token):
            # the run token travels on stdin, never on the sudo command line (visible in ps)
            env = {k: v for k, v in env.items() if k not in ("TASKHUB_RUN_TOKEN", "TASKHUB_TOKEN")}
            secret, secret_name = run_token, "TASKHUB_RUN_TOKEN"
        if os.name == "posix":
            kw.setdefault("start_new_session", True)
        if secret is None:
            proc = self._popen(self.argv(env, clone, cmd, tag=tag), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env={"PATH": RUN_PATH}, **kw)
            with self._lock:
                self._started.append((proc, tag))
            return proc
        if not isinstance(secret, str) or not secret.strip() or any(c in secret for c in "\r\n\0"):
            raise SandboxError("invalid secret")
        proc = self._popen(self.argv(env, clone, cmd, secret_name=secret_name, tag=tag),
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env={"PATH": RUN_PATH}, **kw)
        with self._lock:
            self._started.append((proc, tag))
        payload = secret + "\n"
        if not (kw.get("text") or kw.get("encoding") or kw.get("universal_newlines")):
            payload = payload.encode("utf-8")
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
        return proc

    # stop and cleanup
    def _as_user(self, *cmd):
        try:
            return self._run(["sudo", "-n", "-u", self.user, "--", *cmd], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None

    def _signal_children(self, sig_name):
        """Scope signal to PGIDs, sessions, and descendants of processes started by this sandbox."""
        with self._lock:
            started = list(self._started)
            roots = set(self._pgids) | set(self._sids)
        tags = set()
        for proc, tag in started:
            if tag:
                tags.add(tag)
            pid = getattr(proc, "pid", None)
            poll = getattr(proc, "poll", None)
            if isinstance(pid, int) and pid > 1 and (not callable(poll) or poll() is None):
                roots.add(pid)
        if not roots and not tags:
            return
        res = self._as_user(
            "python3", "-c", _KILL_TREE_SCRIPT, sig_name,
            json.dumps(sorted(roots)), json.dumps(sorted(tags)),
        )
        raw_out = getattr(res, "stdout", None)
        if isinstance(raw_out, (bytes, str)) and raw_out:
            try:
                info = json.loads(raw_out.decode("utf-8", "replace") if isinstance(raw_out, bytes) else raw_out)
                pgids = {int(x) for x in info.get("pgids", ()) if int(x) > 1}
                sids = {int(x) for x in info.get("sids", ()) if int(x) > 1}
                with self._lock:
                    self._pgids.update(pgids)
                    self._sids.update(sids)
            except (ValueError, TypeError, AttributeError):
                pass

    def terminate(self):
        """Polite stop: SIGTERM to this sandbox's process groups and descendants as taskrun."""
        self._signal_children("TERM")

    def kill(self):
        """Hard kill (self-fence): SIGKILL to this sandbox's process groups and descendants as taskrun."""
        self._signal_children("KILL")

    def remove_tree(self, path):
        """Remove a tree that taskrun may own: rm as taskrun, then the wrapper removes what is left."""
        self._as_user("rm", "-rf", "--", path)
        _rm_local(path)
        if os.path.lexists(path):
            self._as_user("sh", "-c", 'find "$1" ! -type l -exec chmod u+rwx -- {} + 2>/dev/null; rm -rf -- "$1"',
                          "_", path)
            _rm_local(path)

    def collect_transcripts(self, run_id):
        """Tar bytes of every *.jsonl in the run HOME (runner transcripts, status.jsonl), read as taskrun.

        The homes are 0700 taskrun, so the wrapper cannot read them itself. b"" when nothing is there or tar fails.
        """
        res = self._as_user("sh", "-c", TRANSCRIPT_TAR_SCRIPT, "_", self.home_path(run_id))
        if res is None or res.returncode != 0 or not isinstance(res.stdout, bytes):
            return b""
        return res.stdout

    def cleanup(self, run_id, clone=None):
        self.remove_tree(self.home_path(run_id))
        if clone:
            self.remove_tree(clone)
        with self._lock:
            self._started.clear()
            self._pgids.clear()
            self._sids.clear()
