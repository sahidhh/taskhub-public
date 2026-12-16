"""Load and validate /etc/taskworker/allow.json. Stdlib only.

A file that breaks a rule does not load: AllowError names the first problem.
"""
import datetime
import json
import re

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")  # project ids
LISTED_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,63}$")  # agent and model names
HUB_NAME_RE = LISTED_RE  # worker and runner names: same as hub NAME_REGEX (schema/limits.json)
TRANSPORT_HELPER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*::")
PLACEHOLDERS = frozenset({"prompt_file", "plan_file", "model", "agent", "repo"})
MODES = ("step", "commit-watch")
MODE_DEFAULTS = {"step": (30, 10), "commit-watch": (180, 45)}  # (timeout_min, stale_min)
AUTHS = ("forwarder", "oauth-env", "oauth-home")
DEFAULT_TOKEN_FILE = "/etc/taskworker/claude-token"
CEILING_KEYS = ("timeout_min", "runs_per_day", "max_diff_lines", "max_fix_rounds", "max_attempts")
_BRACE = re.compile(r"\{([^{}]*)\}")


class AllowError(ValueError):
    """allow.json is invalid. The worker must not start."""


def check_names(snapshot, hub_checks):
    """Names of the checks a run must pass: the snapshot list, else every hub check (sorted)."""
    names = (snapshot or {}).get("checks")
    if not isinstance(names, list):
        names = sorted(hub_checks or {})
    return list(names)


def check_problem(local, names, hub_checks):
    """Return a release reason, or None. One rule for the claim recheck and the checks resolve ().

    Every name needs a local command equal to the hub copy. A hub that sends no copy for a name is a mismatch
    (fail closed), never a skipped compare.
    """
    hub_checks = hub_checks or {}
    for name in names:
        if name not in local:
            return f"check {name} is not in allow.json"
        if hub_checks.get(name) != local[name]:
            return f"check {name} differs from the local copy"
    return None


def _int(value, where, minimum=1):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise AllowError(f"{where} must be an integer >= {minimum}")
    return value


def _obj(value, where):
    if not isinstance(value, dict):
        raise AllowError(f"{where} must be an object")
    return value


def placeholders_of(argv):
    """Return the set of placeholder names used in an argv list."""
    found = set()
    for element in argv:
        found.update(_BRACE.findall(element))
    return found


def _check_argv(argv, where):
    if not isinstance(argv, list) or not argv:
        raise AllowError(f"{where}.argv must be a non-empty array, never a shell string")
    for i, element in enumerate(argv):
        if not isinstance(element, str) or element == "":
            raise AllowError(f"{where}.argv[{i}] must be a non-empty string")
        rest = _BRACE.sub("", element)
        if "{" in rest or "}" in rest:
            raise AllowError(f"{where}.argv[{i}] has an unmatched brace")
        for name in _BRACE.findall(element):
            if name not in PLACEHOLDERS:
                raise AllowError(f"{where}.argv[{i}] has unknown placeholder {{{name}}}")
    if _BRACE.search(argv[0]):
        raise AllowError(f"{where}.argv[0] (the program) must not hold a placeholder")


def _check_plugins(plugins, where):
    if not isinstance(plugins, list):
        raise AllowError(f"{where}.plugins must be a list of directory paths")
    seen = set()
    for i, item in enumerate(plugins):
        if not isinstance(item, str) or not item.startswith("/") or any(c in item for c in "\r\n\0"):
            raise AllowError(f"{where}.plugins[{i}] must be an absolute path")
        parts = [p for p in item.split("/") if p]
        if not parts or ".." in parts:
            raise AllowError(f"{where}.plugins[{i}] has an invalid path")
        name = parts[-1]
        if name in seen:
            raise AllowError(f"{where}.plugins has duplicate plugin name {name}")
        seen.add(name)


def _check_runner(name, entry):
    where = f"runners.{name}"
    if not HUB_NAME_RE.match(name):
        raise AllowError(f"{where}: bad runner name")
    if ":" in name:  # a runner named a:b makes the runner:model pair ambiguous
        raise AllowError(f"{where}: runner name must not hold ':'")
    entry = _obj(entry, where)
    if entry.get("mode") not in MODES:
        raise AllowError(f"{where}.mode must be one of {', '.join(MODES)}")
    auth = entry.get("auth", "forwarder")
    if not isinstance(auth, str) or auth not in AUTHS:
        raise AllowError(f"{where}.auth must be one of {', '.join(AUTHS)}")
    if auth in ("oauth-env", "oauth-home") and entry.get("mode") == "commit-watch":
        raise AllowError(f"{where}: {auth} with commit-watch is not built")
    if auth == "oauth-home" and "token_file" not in entry:
        raise AllowError(f"{where}.token_file is required for oauth-home")
    if "token_file" in entry:
        tf = entry["token_file"]
        if not isinstance(tf, str) or not tf.strip() or any(c in tf for c in "\r\n\0"):
            raise AllowError(f"{where}.token_file must be a non-empty path")
        if auth not in ("oauth-env", "oauth-home"):
            raise AllowError(f"{where}.token_file requires auth=oauth-env or oauth-home")
    _check_argv(entry.get("argv"), where)
    if "plugins" in entry:
        _check_plugins(entry["plugins"], where)
    if "bwrap" in entry and not isinstance(entry["bwrap"], bool):
        raise AllowError(f"{where}.bwrap must be true or false")
    for key in ("timeout_min", "stale_min"):
        if key in entry:
            _int(entry[key], f"{where}.{key}")
    return entry


def _check_project(name, entry):
    where = f"projects.{name}"
    if not NAME_RE.match(name):
        raise AllowError(f"{where}: bad project id")
    entry = _obj(entry, where)
    for key in ("repo", "path"):
        if not isinstance(entry.get(key), str) or not entry[key]:
            raise AllowError(f"{where}.{key} must be a non-empty string")
    if entry["repo"].startswith("-") or TRANSPORT_HELPER_RE.match(entry["repo"]):
        raise AllowError(f"{where}.repo must not start with '-' or name a git remote helper (ext::, fd::)")
    stamp = entry.get("ci_checked")
    if not isinstance(stamp, str) or not stamp:
        raise AllowError(f"{where}.ci_checked is required (date of the CI review); the project is refused without it")
    try:
        datetime.date.fromisoformat(stamp)
    except ValueError:
        raise AllowError(f"{where}.ci_checked must be a date YYYY-MM-DD") from None
    checks = _obj(entry.get("checks", {}), f"{where}.checks")
    for cname, cmd in checks.items():
        if not isinstance(cname, str) or not cname or not isinstance(cmd, str) or not cmd:
            raise AllowError(f"{where}.checks.{cname}: name and command must be non-empty strings")
    for key in ("protected_paths", "egress_extra"):
        value = entry.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise AllowError(f"{where}.{key} must be a list of strings")
    if "max_bundle_mb" in entry:
        _int(entry["max_bundle_mb"], f"{where}.max_bundle_mb")
    return entry


def _check_listed(table, runners, label):
    table = _obj(table, label)
    for runner, names in table.items():
        if runner not in runners:
            raise AllowError(f"{label}.{runner}: not a runner in `runners`")
        if not isinstance(names, list):
            raise AllowError(f"{label}.{runner} must be a list")
        for item in names:
            if not isinstance(item, str) or not LISTED_RE.match(item):
                raise AllowError(f"{label}.{runner}: bad name")
    return table


class Allow:
    """A validated allow.json. Read-only after load."""

    def __init__(self, data):
        data = _obj(data, "allow.json")
        worker = data.get("worker")
        if not isinstance(worker, str) or not HUB_NAME_RE.match(worker):
            raise AllowError("worker must be a name string")
        self.worker = worker
        runners = _obj(data.get("runners"), "runners")
        if not runners:
            raise AllowError("runners must not be empty")
        self.runners = {n: _check_runner(n, e) for n, e in runners.items()}
        projects = _obj(data.get("projects"), "projects")
        self.projects = {n: _check_project(n, e) for n, e in projects.items()}
        self.agents = _check_listed(data.get("agents", {}), self.runners, "agents")
        self.models = _check_listed(data.get("models", {}), self.runners, "models")
        ceiling = _obj(data.get("ceiling"), "ceiling")
        for key in CEILING_KEYS:
            if key not in ceiling:
                raise AllowError(f"ceiling.{key} is required")
            _int(ceiling[key], f"ceiling.{key}", 0 if key == "max_fix_rounds" else 1)
        self.ceiling = {key: ceiling[key] for key in CEILING_KEYS}
        turns = ceiling.get("plan_repair_turns", 1)
        if isinstance(turns, bool) or not isinstance(turns, int) or not 0 <= turns <= 3:
            raise AllowError("ceiling.plan_repair_turns must be an integer 0-3")
        self.plan_repair_turns = turns

    # claim request pieces
    def agent_pairs(self):
        return [f"{r}:{a}" for r, names in self.agents.items() for a in names]

    def model_pairs(self):
        return [f"{r}:{m}" for r, names in self.models.items() for m in names]

    def runner_cfg(self):
        """Per runner: mode, timeout_min (min of runner entry and ceiling), stale_min."""
        cfg = {}
        for name, entry in self.runners.items():
            d_timeout, d_stale = MODE_DEFAULTS[entry["mode"]]
            cfg[name] = {
                "mode": entry["mode"],
                "timeout_min": min(entry.get("timeout_min", d_timeout), self.ceiling["timeout_min"]),
                "stale_min": entry.get("stale_min", d_stale),
            }
        return cfg

    def takes(self, runner, placeholder):
        """True when the runner template uses {placeholder}."""
        return placeholder in placeholders_of(self.runners[runner]["argv"])

    def auth(self, runner):
        """Return runner auth mode ('forwarder', 'oauth-env', or 'oauth-home')."""
        return self.runners[runner].get("auth", "forwarder")

    def token_file(self, runner):
        """Return token_file for an oauth-env/oauth-home runner, or None for forwarder."""
        if self.auth(runner) not in ("oauth-env", "oauth-home"):
            return None
        return self.runners[runner].get("token_file", DEFAULT_TOKEN_FILE)

    def bwrap(self, runner):
        """True when the runner process starts inside bubblewrap (some runners have no sandbox of their own)."""
        return self.runners[runner].get("bwrap", False) is True

    def plugins(self, runner):
        """Return configured plugin directory paths for `runner`."""
        return list(self.runners[runner].get("plugins", ()))


def load_data(data):
    return Allow(data)


def load(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise AllowError(f"cannot read {path}: {exc}") from None
    return Allow(data)
