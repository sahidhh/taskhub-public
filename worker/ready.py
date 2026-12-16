"""Host readiness checks items 1 to 6. Linux only. Stdlib only.

check() returns a list of failure texts. An empty list means ready.
Item 6 part "tf agent contract runs as taskrun" waits for the runner and the host check.
"""
import os
import re
import shutil
import stat
import subprocess


class HostEnv:
    """Real host probes. Tests pass a fake with the same methods."""

    def user_exists(self, name):
        import pwd  # Unix only

        try:
            pwd.getpwnam(name)
            return True
        except KeyError:
            return False

    def uid(self, name):
        try:
            import pwd  # Unix only
            return str(pwd.getpwnam(name).pw_uid)
        except (ImportError, KeyError):
            return None

    def which(self, program):
        return shutil.which(program)

    def isdir(self, path):
        return os.path.isdir(path)

    def mode(self, path):
        """File permission bits, or None when the file is missing."""
        try:
            return stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            return None

    def owner(self, path):
        """Owner user name on POSIX, or None otherwise. On a non-posix host owner() returns None and the token-owner check fails, so run the ready check on the Debian box."""
        if os.name != "posix":
            return None
        import pwd

        try:
            return pwd.getpwuid(os.stat(path).st_uid).pw_name
        except (KeyError, OSError):
            return None

    def run(self, argv, timeout=20):
        """Return (exit code, stdout). Fixed argv lists only, no shell."""
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return 127, ""
        return done.returncode, done.stdout


def check(allow, token_path, env=None):
    env = env or HostEnv()
    bad = []
    # 1. users
    for user in ("taskworker", "taskrun"):
        if not env.user_exists(user):
            bad.append(f"1: unix user {user} is missing")
    # 2. git, bare repos
    if not env.which("git"):
        bad.append("2: git is not installed")
    for pid, proj in allow.projects.items():
        if not env.isdir(proj["path"]):
            bad.append(f"2: project {pid}: bare repo {proj['path']} is missing")
    # 3. runner CLIs work for taskrun
    for name, entry in allow.runners.items():
        program = entry["argv"][0]
        if not env.which(program):
            bad.append(f"3: runner {name}: {program} is not installed")
            continue
        code, _ = env.run(["sudo", "-n", "-u", "taskrun", "--", "sh", "-c", 'command -v "$1"', "_", program])
        if code != 0:
            bad.append(f"3: runner {name}: {program} does not work for taskrun (sudo -n -u taskrun failed; check the sudoers rule)")
        for plugin_dir in allow.plugins(name):
            if not env.isdir(plugin_dir):
                bad.append(f"3: runner {name}: plugin {plugin_dir} is missing")
    # 4. token file, mode 0600 (allow.json itself was loaded before this check)
    mode = env.mode(token_path)
    if mode is None:
        bad.append("4: worker token file is missing")
    elif mode & 0o077:
        bad.append("4: worker token file is readable by others (need mode 0600)")
    seen = set()
    for name in allow.runners:
        auth = allow.auth(name)
        if auth not in ("oauth-env", "oauth-home"):
            continue
        path = allow.token_file(name)
        if path in seen:
            continue
        seen.add(path)
        label = "claude token file" if auth == "oauth-env" else f"{name} token file"
        tmode = env.mode(path)
        if tmode is None:
            bad.append(f"4: {label} is missing ({path})")
        elif tmode & 0o077:
            bad.append(f"4: {label} is readable by others (need mode 0600: {path})")
        elif env.owner(path) != "taskworker":
            bad.append(f"4: {label} is not owned by taskworker (need owner taskworker: {path})")
    # 5. egress rules for taskrun
    code, out = env.run(["nft", "list", "ruleset"])
    taskrun_uid = env.uid("taskrun") if hasattr(env, "uid") else None
    live = "\n".join(line.split("#", 1)[0] for line in out.splitlines())  # nft comments start with #
    names = ['"?taskrun"?'] + ([re.escape(taskrun_uid)] if taskrun_uid is not None else [])
    # The deployed chain (docs/worker-host-setup.md) has `meta skuid != taskrun accept` (others pass) and a final drop.
    has_exempt = re.search(r"\bmeta\s+skuid\s*!=\s*(?:" + "|".join(names) + r")\s+accept\b", live) is not None
    has_rule = has_exempt and re.search(r"\bdrop\b", live) is not None
    if code != 0 or not has_rule:
        bad.append("5: no nftables egress rule for taskrun")
    # 6. systemd unit
    code, out = env.run(["systemctl", "is-enabled", "taskworker"])
    if code != 0 or out.strip() != "enabled":
        bad.append("6: systemd unit taskworker is not enabled")
    return bad
