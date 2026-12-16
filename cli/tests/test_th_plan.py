import json
"""Tests for `th plan push`. Fake hub over HTTP, tmp folders."""
import importlib.util
import io
from pathlib import Path

import pytest

from fakehub import FakeHub, IdSource, seq_id

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location("taskhub_th_plan_under_test", ROOT / "cli" / "th.py")
th = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(th)
hc = th.hc

TOKEN = "test-token-not-real"
T1 = seq_id(1)
PLAN = "# Plan: x\n\n- S1 - hello (T001)\n"
TASK = "---\nid: T001\ntitle: hello\nrequirements: [REQ-F001]\n---\n# Objective\nsay hello\n"


@pytest.fixture
def hub():
    h = FakeHub(TOKEN)
    h.add_task(T1, "Plan bundles", status="active", section="todo", priority="high", due=None, body="")
    yield h
    h.close()


def make_client(tmp_path, url):
    return hc.HubClient(url, TOKEN, state_dir=tmp_path / "state", now=lambda: 1_800_000_000.0, id_factory=IdSource(9000), timeout=5)


def run(client, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = th.main(list(argv), client=client, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def puts(hub):
    return [r for r in hub.requests if r[0] == "PUT" and r[1].endswith("/plan-bundle")]


def test_push_tier3_dir_prints_rev_and_steps_and_sends_one_put(tmp_path, hub):
    d = tmp_path / ".agent"
    (d / "tasks").mkdir(parents=True)
    (d / "PLAN.md").write_text(PLAN, encoding="utf-8")
    (d / "tasks" / "T001-x.md").write_text(TASK, encoding="utf-8")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code == 0, err
    assert "rev 1" in out and "S1 hello" in out
    sent = puts(hub)
    assert len(sent) == 1
    body = sent[0][2]
    assert body["base_rev"] == 0 and body["layout"] == "tier3"
    assert {f["name"]: f["text"] for f in body["files"]} == {"PLAN.md": PLAN, "tasks/T001-x.md": TASK}


def test_push_folder_without_plan_or_issues_fails_naming_the_folder_and_sends_nothing(tmp_path, hub):
    d = tmp_path / "empty-folder"
    d.mkdir()
    (d / "notes.md").write_text("x\n", encoding="utf-8")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0
    assert "empty-folder" in err
    assert puts(hub) == []


def test_push_sends_only_layout_files_and_lists_the_rest_as_ignored(tmp_path, hub):
    d = tmp_path / ".agent"
    (d / "tasks").mkdir(parents=True)
    (d / "PLAN.md").write_text(PLAN, encoding="utf-8")
    (d / "tasks" / "T001-x.md").write_text(TASK, encoding="utf-8")
    (d / "notes.md").write_text("private\n", encoding="utf-8")
    (d / "tasks" / "README.md").write_text("x\n", encoding="utf-8")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code == 0, err
    assert sorted(f["name"] for f in puts(hub)[0][2]["files"]) == ["PLAN.md", "tasks/T001-x.md"]
    assert "ignored: notes.md" in out and "ignored: tasks/README.md" in out


def _make_dir(tmp_path, task=TASK, extra=None):
    d = tmp_path / ".agent"
    (d / "tasks").mkdir(parents=True)
    (d / "PLAN.md").write_text(PLAN, encoding="utf-8")
    (d / "tasks" / "T001-x.md").write_text(task, encoding="utf-8")
    for name, text in (extra or {}).items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def _fake_key():
    return "sk-" + "a1b2" * 6  # built at runtime, never a literal key


def test_push_with_key_on_line_4_fails_locally_without_echoing_the_key(tmp_path, hub):
    key = _fake_key()
    task = "---\nid: T001\ntitle: hello\nnote: " + key + "\n---\n# Objective\nsay hello\n"
    d = _make_dir(tmp_path, task=task)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0
    assert "tasks/T001-x.md:4 key_like" in err
    assert key not in out and key not in err and "a1b2a1b2" not in out + err
    assert puts(hub) == []


def test_key_like_file_name_is_reported_by_index_not_name(tmp_path, hub):
    d = _make_dir(tmp_path, extra={"tasks/T002-" + _fake_key() + ".md": "x\n"})
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0
    assert "#" in err and "key_like" in err
    assert "a1b2a1b2" not in out + err
    assert puts(hub) == []


def test_dry_run_prints_steps_gates_models_sizes_and_sends_nothing(tmp_path, hub):
    task = "---\nid: T001\ntitle: hello\ngate: G3\nmodel: claude:sonnet\n---\n# Objective\nsay hello\n"
    d = _make_dir(tmp_path, task=task)
    before = len(hub.requests)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--dry-run")
    assert code == 0, err
    assert "S1 hello" in out and "G3" in out and "claude:sonnet" in out
    assert str(len((PLAN).encode())) in out and str(len(task.encode())) in out
    assert len(hub.requests) == before


def test_dry_run_reports_problems_and_exits_nonzero(tmp_path, hub):
    d = _make_dir(tmp_path)
    (d / "PLAN.md").write_text("- S1 - hello (T009)\n", encoding="utf-8")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--dry-run")
    assert code != 0
    assert "PLAN.md:1 missing_task_file" in err
    assert puts(hub) == []


def test_non_layout_file_is_listed_ignored_and_not_sent(tmp_path, hub):
    d = _make_dir(tmp_path, extra={"notes.md": "scratch\n"})
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code == 0, err
    assert "ignored: notes.md" in out
    assert [f["name"] for f in puts(hub)[0][2]["files"]] == ["PLAN.md", "tasks/T001-x.md"]


def test_dry_run_lists_ignored_files(tmp_path, hub):
    d = _make_dir(tmp_path, extra={"notes.md": "scratch\n"})
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--dry-run")
    assert code == 0, err
    assert "ignored: notes.md" in out


def test_hub_rejected_problems_print_as_file_line_code_and_exit_nonzero(tmp_path, hub):
    hub.bundle_reject = [{"file": "tasks/T001-x.md", "line": 3, "code": "bad_gate"}, {"file": "PLAN.md", "line": 0, "code": "no_steps"}]
    d = _make_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0
    assert "tasks/T001-x.md:3 bad_gate" in err and "PLAN.md:0 no_steps" in err


ISSUE1 = "# 01: First slice\n\n**Blocked by:** None (can start immediately)\n\n**Status:** ready-for-agent\n"
ISSUE2 = "# 02: Second slice\n\n**Blocked by:** 01 - First slice\n"


def _tier2_dir(tmp_path):
    d = tmp_path / ".scratch" / "f"
    (d / "issues").mkdir(parents=True)
    (d / "spec.md").write_text("# Spec\n", encoding="utf-8")
    (d / "issues" / "01-first.md").write_text(ISSUE1, encoding="utf-8")
    (d / "issues" / "02-second.md").write_text(ISSUE2, encoding="utf-8")
    return d


def test_push_issues_dir_is_tier2(tmp_path, hub):
    d = _tier2_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code == 0, err
    body = puts(hub)[0][2]
    assert body["layout"] == "tier2"
    assert sorted(f["name"] for f in body["files"]) == ["issues/01-first.md", "issues/02-second.md", "spec.md"]


def test_push_issues_dry_run_lists_steps_with_titles(tmp_path, hub):
    d = _tier2_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--dry-run")
    assert code == 0, err
    assert "S1 First slice" in out and "S2 Second slice" in out and puts(hub) == []


def test_push_issues_with_a_later_dependency_fails_locally(tmp_path, hub):
    d = _tier2_dir(tmp_path)
    (d / "issues" / "01-first.md").write_text("# 01: First slice\n\n**Blocked by:** 02\n", encoding="utf-8")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0 and "issues/01-first.md:3 dependency_order" in err and puts(hub) == []


def test_push_issues_and_plan_md_is_refused_unless_layout(tmp_path, hub):
    d = _tier2_dir(tmp_path)
    (d / "PLAN.md").write_text(PLAN, encoding="utf-8")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0 and "both" in err and puts(hub) == []
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--layout", "tier2")
    assert code == 0, err
    assert puts(hub)[0][2]["layout"] == "tier2"


def _spec_path_dir(tmp_path):
    d = _tier2_dir(tmp_path)
    (d / "spec.md").unlink()
    return d


def test_push_sends_spec_path_in_the_put(tmp_path, hub):
    d = _spec_path_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--spec-path", "docs/spec.md")
    assert code == 0, err
    body = puts(hub)[0][2]
    assert body["spec_path"] == "docs/spec.md" and body["layout"] == "tier2"


def test_push_without_spec_path_and_spec_md_fails_locally(tmp_path, hub):
    d = _spec_path_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0 and "missing_spec" in err and puts(hub) == []


def test_dry_run_shows_spec_path(tmp_path, hub):
    d = _spec_path_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--spec-path", "docs/spec.md", "--dry-run")
    assert code == 0, err
    assert "spec_path: docs/spec.md" in out and puts(hub) == []


def test_bad_spec_path_fails_locally_without_a_put(tmp_path, hub):
    d = _spec_path_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--spec-path", "../x")
    assert code != 0 and "spec_path" in err and "bad_name" in err and puts(hub) == []


# ---------------- folder choice, plan_dir, --cancel, tracked files ----------------
import os
import subprocess


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "user.email", "t@example.invalid")
    monkeypatch.chdir(r)
    return r


def _tier3(d, stamp=None):
    (d / "tasks").mkdir(parents=True, exist_ok=True)
    (d / "PLAN.md").write_text(PLAN, encoding="utf-8")
    (d / "tasks" / "T001-x.md").write_text(TASK, encoding="utf-8")
    if stamp is not None:
        for f in (d / "PLAN.md", d / "tasks" / "T001-x.md"):
            os.utime(f, (stamp, stamp))


def _dry(tmp_path, hub, *extra):
    return run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dry-run", *extra)


def test_dir_beats_plan_dir_beats_scratch_beats_agent(tmp_path, hub, repo):
    _tier3(repo / ".agent", 1_700_000_000)
    _tier3(repo / ".scratch" / "f", 1_700_000_100)
    _tier3(repo / "pd", 1_700_000_050)
    _tier3(repo / "explicit", 1_700_000_001)
    hub.tasks[T1]["project"] = "proj"
    hub.projects["proj"] = {"id": "proj", "label": "KB", "order": 1, "archived": False, "plan_dir": "pd", "rev": 1}
    code, out, err = _dry(tmp_path, hub, "--dir", "explicit")
    assert code == 0 and "folder: explicit" in out, err
    code, out, err = _dry(tmp_path, hub)
    assert code == 0 and "folder: pd" in out, err
    hub.projects["proj"]["plan_dir"] = None
    code, out, err = _dry(tmp_path, hub)
    assert code == 0 and "folder: .scratch/f" in out, err
    import shutil
    shutil.rmtree(repo / ".scratch")
    code, out, err = _dry(tmp_path, hub)
    assert code == 0 and "folder: .agent" in out, err


def test_newest_scratch_folder_wins(tmp_path, hub, repo):
    _tier3(repo / ".scratch" / "old", 1_700_000_000)
    _tier3(repo / ".scratch" / "new", 1_700_000_500)
    code, out, err = _dry(tmp_path, hub)
    assert code == 0 and "folder: .scratch/new" in out, err


def test_scratch_tie_on_newest_mtime_fails_listing_both(tmp_path, hub, repo):
    _tier3(repo / ".scratch" / "a", 1_700_000_000)
    _tier3(repo / ".scratch" / "b", 1_700_000_000)
    code, out, err = _dry(tmp_path, hub)
    assert code != 0 and ".scratch/a" in err and ".scratch/b" in err
    assert not puts(hub)


def test_tracked_file_in_folder_fails_naming_it_and_sends_no_put(tmp_path, hub, repo):
    _tier3(repo / ".agent")
    _git(repo, "add", "-f", ".agent/PLAN.md")
    _git(repo, "commit", "-q", "-m", "x")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1")
    assert code != 0 and ".agent/PLAN.md" in err
    assert not puts(hub)


def test_cancel_posts_cancel_before_the_put(tmp_path, hub, repo):
    _tier3(repo / ".agent")
    r = hub.add_run(T1, state="running")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--cancel")
    assert code == 0, err
    order = [(m, p) for m, p, *_ in hub.requests if p.endswith("/cancel") or p.endswith("/plan-bundle") and m == "PUT"]
    assert [m for m, _ in order] == ["POST", "PUT"] and order[0][1].endswith(f"/runs/{r['id']}/cancel")


def _push(tmp_path, hub):
    d = _make_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code == 0, err


def test_push_without_a_bundle_sends_base_rev_0(tmp_path, hub):
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(_make_dir(tmp_path)))
    assert code == 0, err
    assert puts(hub)[0][2]["base_rev"] == 0 and "rev 1" in out


def _rev_file(d):
    return json.loads((d / ".th-rev").read_text(encoding="utf-8"))


def test_push_saves_the_rev_and_the_next_push_sends_it(tmp_path, hub):
    """Push saves the new rev in D/.th-rev; the next push sends it as base_rev (no 409)."""
    d = _make_dir(tmp_path)
    client = make_client(tmp_path, hub.url)
    assert run(client, "plan", "push", "1", "--dir", str(d))[0] == 0
    assert _rev_file(d) == {"task": T1, "rev": 1}
    code, out, err = run(client, "plan", "push", "1", "--dir", str(d))
    assert code == 0, err
    assert puts(hub)[1][2]["base_rev"] == 1 and "rev 2" in out and _rev_file(d)["rev"] == 2


def test_push_refuses_an_existing_bundle_without_a_saved_rev(tmp_path, hub):
    """No .th-rev and the hub has rev 3: th cannot tell whether the hub plan changed, so it sends nothing."""
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "old\n"}], rev=3)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(_make_dir(tmp_path)))
    assert code != 0
    assert "rev 3" in err and "th plan pull" in err and "--force" in err
    assert puts(hub) == [] and hub.bundles[T1]["rev"] == 3


def test_push_force_overwrites_the_current_rev(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "old\n"}], rev=3)
    d = _make_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d), "--force")
    assert code == 0, err
    assert puts(hub)[0][2]["base_rev"] == 3 and hub.bundles[T1]["rev"] == 4 and _rev_file(d)["rev"] == 4


def test_pull_saves_the_rev_so_push_updates_the_bundle(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": PLAN}, {"name": "tasks/T001-x.md", "text": TASK}], rev=3)
    client = make_client(tmp_path, hub.url)
    d = tmp_path / "pulled"
    assert run(client, "plan", "pull", "1", "--out", str(d))[0] == 0
    assert _rev_file(d) == {"task": T1, "rev": 3}
    code, out, err = run(client, "plan", "push", "1", "--dir", str(d))
    assert code == 0, err
    assert puts(hub)[0][2]["base_rev"] == 3 and hub.bundles[T1]["rev"] == 4


def test_push_after_another_writer_gets_409_and_overwrites_nothing(tmp_path, hub):
    """The phone (Generate plan) bumps the hub rev after our push; our next push is refused, not silently applied."""
    d = _make_dir(tmp_path)
    client = make_client(tmp_path, hub.url)
    assert run(client, "plan", "push", "1", "--dir", str(d))[0] == 0
    hub.bundles[T1] = {"rev": 2, "layout": "tier3", "files": [{"name": "PLAN.md", "text": "phone plan\n"}]}
    code, out, err = run(client, "plan", "push", "1", "--dir", str(d))
    assert code == 1
    assert "conflict" in err and "base_rev 1" in err and "hub rev 2" in err and "nothing was overwritten" in err
    assert hub.bundles[T1]["files"] == [{"name": "PLAN.md", "text": "phone plan\n"}] and _rev_file(d)["rev"] == 1


def test_push_ignores_a_rev_file_of_another_task(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "old\n"}], rev=2)
    d = _make_dir(tmp_path, extra={".th-rev": json.dumps({"task": "other", "rev": 2})})
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0 and "no saved rev" in err and puts(hub) == []


def test_push_refuses_a_broken_rev_file_with_a_clear_error(tmp_path, hub):
    d = _make_dir(tmp_path, extra={".th-rev": "not json"})
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "push", "1", "--dir", str(d))
    assert code != 0 and ".th-rev is not valid" in err and puts(hub) == []


def test_rm_deletes_the_bundle_and_exits_zero(tmp_path, hub):
    _push(tmp_path, hub)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "rm", "1")
    assert code == 0, err
    assert T1 not in hub.bundles
    assert any(m == "DELETE" and p == f"/v1/tasks/{T1}/plan-bundle" for m, p, *_ in hub.requests)


def test_rm_with_no_bundle_fails_not_found(tmp_path, hub):
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "rm", "1")
    assert code != 0
    assert "not_found" in err


@pytest.mark.parametrize("state", ["queued", "running", "needs-input", "review"])
def test_rm_on_409_prints_active_run_id_and_hint_and_exits_nonzero(tmp_path, hub, state):
    _push(tmp_path, hub)
    r = hub.add_run(T1, state=state)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "rm", "1")
    assert code != 0
    assert r["id"][-6:] in err
    assert "cancel" in err and "accept" in err and "reject" in err
    assert T1 in hub.bundles


def _seed_bundle(hub, files, rev=1):
    hub.bundles[T1] = {"rev": rev, "layout": "tier3", "files": files}


def _tree(root):
    return sorted(str(p.relative_to(root)).replace(chr(92), "/") for p in root.rglob("*"))


def test_pull_writes_files_byte_equal(tmp_path, hub):
    files = [{"name": "PLAN.md", "text": "# Plan\n\n- S1 - caf" + chr(233) + "\n"}, {"name": "tasks/T001-x.md", "text": "a\nb\n"}]
    _seed_bundle(hub, files)
    out_dir = tmp_path / "pulled"
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(out_dir))
    assert code == 0, err
    for f in files:
        assert (out_dir / f["name"]).read_bytes() == f["text"].encode("utf-8")
    assert b"\r" not in (out_dir / "PLAN.md").read_bytes()


def test_pull_refuses_an_existing_dir_without_force_and_writes_nothing(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "x\n"}])
    d = tmp_path / "pulled"
    d.mkdir()
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d))
    assert code != 0 and "--force" in err
    assert _tree(d) == []


def test_pull_force_overwrites_listed_files_and_keeps_other_files(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "new\n"}])
    d = tmp_path / "pulled"
    d.mkdir()
    (d / "PLAN.md").write_text("old", encoding="utf-8")
    (d / "mine.txt").write_text("keep", encoding="utf-8")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d), "--force")
    assert code == 0, err
    assert (d / "PLAN.md").read_bytes() == b"new\n" and (d / "mine.txt").read_text() == "keep"


def test_pull_run_pinned_rev_is_current_ok_and_after_a_later_push_not_found(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "x\n"}], rev=1)
    r = hub.add_run(T1, state="done", snapshot={"plan": {"bundle": {"rev": 1}}})
    client = make_client(tmp_path, hub.url)
    code, out, err = run(client, "plan", "pull", "1", "--run", r["id"][-6:], "--out", str(tmp_path / "a"))
    assert code == 0, err
    assert (tmp_path / "a" / "PLAN.md").read_bytes() == b"x\n"
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "y\n"}], rev=2)
    code, out, err = run(client, "plan", "pull", "1", "--run", r["id"][-6:], "--out", str(tmp_path / "b"))
    assert code != 0 and "not_found" in err and "rev 1" in err
    assert not (tmp_path / "b").exists()


def test_pull_run_without_a_bundle_fails(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "x\n"}])
    r = hub.add_run(T1, state="done", snapshot=None)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--run", r["id"][-6:], "--out", str(tmp_path / "a"))
    assert code != 0 and "no plan bundle" in err and not (tmp_path / "a").exists()


BAD_NAMES = ["../x", "/abs", "a" + chr(92) + "b", "a" + chr(0) + "b", "C:/x", "C:x", "a//b", ".hidden", "a/../b", "a/./b", ""]


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_pull_refuses_a_bad_name_and_writes_nothing(tmp_path, hub, bad):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "ok\n"}, {"name": bad, "text": "evil\n"}])
    base = tmp_path / "base"
    base.mkdir()
    d = base / "pulled"
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d))
    assert code != 0
    assert _tree(base) == [] and not (tmp_path / "x").exists()
    assert [p.name for p in tmp_path.iterdir() if p.name not in ("base", "state")] == []


@pytest.mark.parametrize("names", [["A.md", "a.md"], ["a", "a/b"], ["A/b", "a"], ["PLAN.md", "PLAN.md"]])
def test_pull_refuses_case_duplicates_and_file_dir_clashes(tmp_path, hub, names):
    _seed_bundle(hub, [{"name": n, "text": "x\n"} for n in names])
    d = tmp_path / "pulled"
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d))
    assert code != 0 and not d.exists()


def test_pull_force_refuses_a_symlink_in_the_target_and_writes_nothing(tmp_path, hub):
    _seed_bundle(hub, [{"name": "ok.md", "text": "x\n"}, {"name": "sub/PLAN.md", "text": "evil\n"}])
    outside = tmp_path / "outside"
    outside.mkdir()
    d = tmp_path / "pulled"
    d.mkdir()
    try:
        (d / "sub").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d), "--force")
    assert code != 0
    assert _tree(outside) == [] and not (d / "ok.md").exists()


def test_pull_force_refuses_a_directory_where_a_file_goes(tmp_path, hub):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "x\n"}])
    d = tmp_path / "pulled"
    (d / "PLAN.md").mkdir(parents=True)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d), "--force")
    assert code != 0 and (d / "PLAN.md").is_dir()


def test_pull_error_never_prints_a_key_like_name_or_text(tmp_path, hub):
    key = _fake_key()
    _seed_bundle(hub, [{"name": "../" + key, "text": key}])
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(tmp_path / "d"))
    assert code != 0 and key not in out + err


def _pull_default(tmp_path, hub, ref="1"):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "# Plan " + chr(233) + "\n"}, {"name": "tasks/T001-x.md", "text": "a\nb\n"}])
    return run(make_client(tmp_path, hub.url), "plan", "pull", ref)


def test_pull_default_out_is_scratch_task_under_the_git_toplevel_without_warning(tmp_path, hub, repo):
    (repo / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
    sub = repo / "deep" / "er"
    sub.mkdir(parents=True)
    os.chdir(sub)
    code, out, err = _pull_default(tmp_path, hub, "#1")
    assert code == 0, err
    d = repo / ".scratch" / "1"
    assert (d / "PLAN.md").read_bytes() == ("# Plan " + chr(233) + "\n").encode("utf-8")
    assert (d / "tasks/T001-x.md").read_bytes() == b"a\nb\n"
    assert not (sub / ".scratch").exists() and not (repo / "plan-bundle").exists()
    assert "not gitignored" not in err


def test_pull_default_out_warns_when_not_gitignored_and_still_writes(tmp_path, hub, repo):
    code, out, err = _pull_default(tmp_path, hub)
    assert code == 0, err
    assert (repo / ".scratch" / "1" / "PLAN.md").exists()
    assert "th: warning: " in err and "is not gitignored; add it to .gitignore" in err


def test_pull_default_out_outside_git_uses_cwd_without_warning(tmp_path, hub, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    code, out, err = _pull_default(tmp_path, hub)
    assert code == 0, err
    assert (plain / ".scratch" / "1" / "PLAN.md").exists()
    assert "not gitignored" not in err


@pytest.mark.parametrize("bad", ["../x", "a/b", chr(92) + "x", "..", "C:x", "1/../2", "a" + chr(0)])
def test_pull_default_out_refuses_a_bad_task_ref_and_writes_nothing(tmp_path, hub, repo, bad):
    code, out, err = _pull_default(tmp_path, hub, bad)
    assert code != 0
    assert not (repo / ".scratch").exists() and not (tmp_path / "x").exists()


def test_pull_explicit_out_has_no_warning_and_ignores_scratch(tmp_path, hub, repo):
    _seed_bundle(hub, [{"name": "PLAN.md", "text": "x\n"}])
    d = repo / "explicit"
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d))
    assert code == 0, err
    assert (d / "PLAN.md").read_bytes() == b"x\n" and "not gitignored" not in err
    assert not (repo / ".scratch").exists()


def _hashes(root):
    import hashlib
    return {str(p.relative_to(root)).replace(chr(92), "/"): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def _force_dir(tmp_path):
    d = tmp_path / "pulled"
    (d / "tasks").mkdir(parents=True)
    (d / "PLAN.md").write_text("old plan", encoding="utf-8")
    (d / "tasks" / "T001-x.md").write_text("old task", encoding="utf-8")
    (d / "mine.txt").write_text("keep", encoding="utf-8")
    return d


FORCE_FILES = [{"name": "PLAN.md", "text": "new plan\n"}, {"name": "tasks/T001-x.md", "text": "new task\n"}, {"name": "fresh.md", "text": "f\n"}]


def test_pull_force_replaces_all_listed_files_and_keeps_unlisted(tmp_path, hub):
    _seed_bundle(hub, FORCE_FILES)
    d = _force_dir(tmp_path)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d), "--force")
    assert code == 0, err
    assert (d / "PLAN.md").read_bytes() == b"new plan\n" and (d / "tasks" / "T001-x.md").read_bytes() == b"new task\n"
    assert (d / "fresh.md").read_bytes() == b"f\n" and (d / "mine.txt").read_text() == "keep"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".th-pull-")]


@pytest.mark.parametrize("fail_at", [2, 3, 4, 5])
def test_pull_force_is_all_or_nothing_when_a_move_fails(tmp_path, hub, monkeypatch, fail_at):
    _seed_bundle(hub, FORCE_FILES)
    d = _force_dir(tmp_path)
    before = _hashes(d)
    real, calls = th.os.replace, []

    def flaky(src, dst):
        if str(d) not in str(src) + str(dst):
            return real(src, dst)
        calls.append(1)
        if len(calls) == fail_at:
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(th.os, "replace", flaky)
    code, out, err = run(make_client(tmp_path, hub.url), "plan", "pull", "1", "--out", str(d), "--force")
    assert len(calls) >= fail_at
    assert code != 0 and "restored" in err
    assert _hashes(d) == before
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".th-pull-")]


def test_warn_if_project_not_onboarded_and_spec_not_on_main(tmp_path, monkeypatch):
    import io
    err = io.StringIO()
    # Zero workers reporting projects -> warns
    monkeypatch.setattr(th, "_call", lambda _c, _m, _p: (200, {"devices": [{"scope": "worker", "revoked_at": None, "projects": None}]}))
    th._warn_if_project_not_onboarded(None, {"project": "demo-project"}, err)
    assert "no active worker reports" in err.getvalue()

    # Worker has project -> silent
    err2 = io.StringIO()
    monkeypatch.setattr(th, "_call", lambda _c, _m, _p: (200, {"devices": [{"scope": "worker", "revoked_at": None, "projects": ["demo-project"]}]}))
    th._warn_if_project_not_onboarded(None, {"project": "demo-project"}, err2)
    assert err2.getvalue() == ""

    # spec_path check: no origin/main ref -> warns (no fallback to local main)
    err3 = io.StringIO()
    class R:
        returncode = 1
    monkeypatch.setattr(th.subprocess, "run", lambda *a, **k: R())
    th._warn_if_spec_not_on_main(tmp_path, "docs/spec.md", err3)
    assert "no origin/main ref" in err3.getvalue()
