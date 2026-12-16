import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import allow  # noqa: E402

GOOD = {
    "worker": "box",
    "runners": {
        "runner-a": {"mode": "step", "argv": ["pi", "-p", "Read {prompt_file} and follow it.", "--model", "{model}"]},
        "runner-b": {"mode": "commit-watch", "argv": ["claude", "-p", "Read {prompt_file}", "--model", "{model}"],
                     "timeout_min": 180},
        "plain": {"mode": "step", "argv": ["tool", "{prompt_file}"], "timeout_min": 500},
    },
    "projects": {
        "proj": {"repo": "git@example.com:o/proj.git", "path": "/srv/work/proj.git", "ci_checked": "2026-01-01",
               "protected_paths": [".github/"], "max_bundle_mb": 20,
               "checks": {"unit": "pytest -q", "lint": "ruff check ."}, "egress_extra": ["pypi.org"]},
    },
    "agents": {"runner-a": ["crew-builder"]},
    "models": {"runner-a": ["sonnet", "haiku"], "runner-b": ["opus"]},
    "ceiling": {"timeout_min": 120, "runs_per_day": 6, "max_diff_lines": 800, "max_fix_rounds": 2, "max_attempts": 3},
}


def make(mutate):
    data = copy.deepcopy(GOOD)
    mutate(data)
    return data


def test_good_file_loads_and_builds_claim_lists():
    a = allow.load_data(GOOD)
    assert a.worker == "box"
    assert a.agent_pairs() == ["runner-a:crew-builder"]
    assert a.model_pairs() == ["runner-a:sonnet", "runner-a:haiku", "runner-b:opus"]
    assert a.takes("runner-a", "model") and not a.takes("plain", "model")


def test_runner_cfg_is_min_of_entry_and_ceiling():
    cfg = allow.load_data(GOOD).runner_cfg()
    assert cfg["runner-a"] == {"mode": "step", "timeout_min": 30, "stale_min": 10}
    assert cfg["runner-b"]["timeout_min"] == 120  # entry 180, ceiling 120
    assert cfg["plain"]["timeout_min"] == 120
    assert cfg["runner-b"]["stale_min"] == 45


def test_load_from_file(tmp_path):
    path = tmp_path / "allow.json"
    path.write_text(json.dumps(GOOD), encoding="utf-8")
    assert allow.load(str(path)).worker == "box"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(allow.AllowError):
        allow.load(str(path))
    with pytest.raises(allow.AllowError):
        allow.load(str(tmp_path / "missing.json"))


@pytest.mark.parametrize("bad", ["{unknown}", "{model", "x}", "{}", "{Prompt_file}"])
def test_unknown_placeholder_refuses(bad):
    data = make(lambda d: d["runners"]["runner-a"]["argv"].append("--x=" + bad))
    with pytest.raises(allow.AllowError):
        allow.load_data(data)


def test_placeholder_in_program_refuses():
    data = make(lambda d: d["runners"]["runner-a"].update(argv=["{model}", "x"]))
    with pytest.raises(allow.AllowError):
        allow.load_data(data)


@pytest.mark.parametrize("argv", ["pi -p {prompt_file}", [], None, ["pi", 3], ["pi", ""], {"a": 1}])
def test_shell_string_or_bad_argv_refuses(argv):
    data = make(lambda d: d["runners"]["runner-a"].update(argv=argv))
    with pytest.raises(allow.AllowError):
        allow.load_data(data)


def test_missing_or_bad_ci_checked_refuses():
    def drop(d):
        del d["projects"]["proj"]["ci_checked"]

    with pytest.raises(allow.AllowError, match="ci_checked"):
        allow.load_data(make(drop))
    for value in ("", "yesterday", "2026-13-40", 20260101, None):
        with pytest.raises(allow.AllowError):
            allow.load_data(make(lambda d, v=value: d["projects"]["proj"].update(ci_checked=v)))


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("ceiling"),
    lambda d: d["ceiling"].pop("runs_per_day"),
    lambda d: d["ceiling"].update(timeout_min=0),
    lambda d: d["ceiling"].update(timeout_min=True),
    lambda d: d["runners"]["runner-a"].update(mode="loop"),
    lambda d: d["models"].update(ghost=["x"]),
    lambda d: d["models"]["runner-a"].append("bad name"),
    lambda d: d["projects"]["proj"].update(checks={"unit": ["pytest"]}),
    lambda d: d.update(worker="bad worker"),
    lambda d: d.update(runners={}),
])
def test_other_invalid_cases_refuse(mutate):
    with pytest.raises(allow.AllowError):
        allow.load_data(make(mutate))


def test_oauth_env_allow_valid():
    import copy

    cfg = copy.deepcopy(GOOD)
    cfg["runners"]["claude"] = {
        "mode": "step",
        "auth": "oauth-env",
        "argv": ["claude", "-p", "{prompt_file}"],
    }
    cfg["runners"]["claude-custom"] = {
        "mode": "step",
        "auth": "oauth-env",
        "token_file": "/etc/taskworker/custom-claude",
        "argv": ["claude", "-p", "{prompt_file}"],
    }
    existing = next(iter(GOOD["runners"]))
    a = allow.load_data(cfg)
    assert a.auth(existing) == "forwarder"
    assert a.token_file(existing) is None
    assert a.auth("claude") == "oauth-env"
    assert a.token_file("claude") == allow.DEFAULT_TOKEN_FILE
    assert a.auth("claude-custom") == "oauth-env"
    assert a.token_file("claude-custom") == "/etc/taskworker/custom-claude"


def test_oauth_env_allow_rejects_bad_configs():
    import copy

    bad_cases = [
        {"mode": "step", "auth": "bearer", "argv": ["claude"]},
        {"mode": "step", "auth": 123, "argv": ["claude"]},
        {"mode": "commit-watch", "auth": "oauth-env", "argv": ["claude"]},
        {"mode": "step", "auth": "oauth-env", "token_file": "", "argv": ["claude"]},
        {"mode": "step", "auth": "oauth-env", "token_file": 99, "argv": ["claude"]},
        {"mode": "step", "auth": "oauth-env", "token_file": "/etc/a\nb", "argv": ["claude"]},
        {"mode": "step", "auth": "forwarder", "token_file": "/etc/tok", "argv": ["claude"]},
    ]
    for entry in bad_cases:
        cfg = copy.deepcopy(GOOD)
        cfg["runners"]["claude"] = entry
        with pytest.raises(allow.AllowError):
            allow.load_data(cfg)


def test_example_allow_claude_json_keeps_default_protected_paths():
    example = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "deploy", "allow.claude.example.json")
    loaded = allow.load(example)
    protected = loaded.projects["taskhub"]["protected_paths"]
    assert ".github/" in protected
    assert ".gitlab-ci.yml" in protected


def test_runner_name_with_colon_is_refused():
    def rename(d):
        d["runners"]["a:b"] = d["runners"].pop("plain")
    with pytest.raises(allow.AllowError, match="runner name must not hold ':'"):
        allow.load_data(make(rename))


def test_worker_and_runner_names_use_hub_regex():
    # hub NAME_REGEX is [A-Za-z0-9][A-Za-z0-9.:-]{0,63}: ':' ok for a worker, '_' not ok
    ok = make(lambda d: (d.update(worker="box:1.a-b"),
                         d["runners"].__setitem__("r.1", d["runners"].pop("plain")),
                         d["agents"].clear(), d["models"].clear()))
    assert allow.load_data(ok).worker == "box:1.a-b"
    for bad in ("box_1", "-box", "a" * 65):
        with pytest.raises(allow.AllowError):
            allow.load_data(make(lambda d, b=bad: d.update(worker=b)))
    def rename(d):
        d["runners"]["bad_name"] = d["runners"].pop("plain")
    with pytest.raises(allow.AllowError):
        allow.load_data(make(rename))


def test_oauth_home_allow_valid_and_rejects_bad():
    cfg = make(lambda d: d["runners"].__setitem__("runner-c", {
        "mode": "step",
        "auth": "oauth-home",
        "token_file": "/etc/taskworker/runner-c-token",
        "argv": ["runner-c", "-p", "{prompt_file}", "--model", "{model}"],
    }))
    a = allow.load_data(cfg)
    assert a.auth("runner-c") == "oauth-home"
    assert a.token_file("runner-c") == "/etc/taskworker/runner-c-token"

    for bad in (
        {"mode": "step", "auth": "oauth-home", "argv": ["runner-c"]},
        {"mode": "commit-watch", "auth": "oauth-home", "token_file": "/etc/taskworker/runner-c-token", "argv": ["runner-c"]},
    ):
        with pytest.raises(allow.AllowError):
            allow.load_data(make(lambda d, b=bad: d["runners"].__setitem__("runner-c", b)))


def test_plan_repair_turns_defaults_to_one():
    assert allow.load_data(GOOD).plan_repair_turns == 1


@pytest.mark.parametrize("value", [0, 1, 3])
def test_plan_repair_turns_accepts_0_to_3(value):
    data = make(lambda d: d["ceiling"].update(plan_repair_turns=value))
    assert allow.load_data(data).plan_repair_turns == value


@pytest.mark.parametrize("value", [-1, 4, True, False, "1", 1.0, None])
def test_plan_repair_turns_rejects_bad_values(value):
    data = make(lambda d: d["ceiling"].update(plan_repair_turns=value))
    with pytest.raises(allow.AllowError):
        allow.load_data(data)


def test_plugins_allow_valid_and_rejects_bad():
    cfg = make(lambda d: d["runners"].__setitem__("runner-d", {
        "mode": "step",
        "auth": "oauth-home",
        "token_file": "/etc/taskworker/runner-c-token",
        "plugins": ["/opt/runner-d"],
        "argv": ["runner-c", "-p", "{prompt_file}", "--model", "{model}"],
    }))
    a = allow.load_data(cfg)
    assert a.plugins("runner-d") == ["/opt/runner-d"]
    assert a.plugins("runner-a") == []

    for bad in ("/opt/runner-d", 123, ["relative/path"], ["/opt/../runner-d"], ["/opt/a\nb"],
                ["/"], ["/opt/runner-d", "/srv/runner-d"]):
        with pytest.raises(allow.AllowError):
            allow.load_data(make(lambda d, b=bad: d["runners"]["runner-a"].__setitem__("plugins", b)))


def test_bwrap_flag_defaults_off_and_rejects_non_bool():
    a = allow.load_data(make(lambda d: d["runners"]["runner-a"].__setitem__("bwrap", True)))
    assert a.bwrap("runner-a") is True
    assert allow.load_data(make(lambda d: None)).bwrap("runner-a") is False
    for bad in ("true", 1, None, []):
        with pytest.raises(allow.AllowError):
            allow.load_data(make(lambda d, b=bad: d["runners"]["runner-a"].__setitem__("bwrap", b)))


def test_repo_value_that_git_could_read_as_option_or_helper_is_refused():
    for bad in ("ext::sh -c id", "-oProxyCommand=x", "--upload-pack=x", "fd::17", "foo::bar"):
        with pytest.raises(allow.AllowError):
            allow.load_data(make(lambda d, b=bad: d["projects"]["proj"].__setitem__("repo", b)))
    ok = allow.load_data(make(lambda d: d["projects"]["proj"].__setitem__("repo", "ssh://git@example.com/o/p.git")))
    assert ok.projects["proj"]["repo"].startswith("ssh://")
