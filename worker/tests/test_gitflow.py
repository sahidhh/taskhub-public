import http.server
import io
import json
import os
import subprocess
import sys
import threading
import types
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import allow as allow_mod  # noqa: E402
import forwarder  # noqa: E402
import gitflow  # noqa: E402
import hubapi  # noqa: E402
import sandbox  # noqa: E402
from test_allow import GOOD  # noqa: E402

AUTHOR = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
          "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
THROWAWAY_KEY = "sk-" + "test-throwaway-0000-not-real"


def git(cwd, *args):
    env = dict(os.environ, **AUTHOR)
    done = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def commit(repo, name, text):
    with open(os.path.join(repo, name), "w", newline="\n") as fh:
        fh.write(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"add {name}")
    return git(repo, "rev-parse", "HEAD")


class World:
    """An upstream repo (the git host), the wrapper's bare repo, and an allow.json pointing at both."""

    def __init__(self, tmp_path):
        self.up = str(tmp_path / "upstream")
        os.makedirs(self.up)
        git(self.up, "init", "-q", "-b", "main")
        self.c1 = commit(self.up, "a.txt", "one\n")
        self.bare = str(tmp_path / "bare.git")
        git(str(tmp_path), "init", "-q", "--bare", self.bare)
        self.dest_root = str(tmp_path / "clones")
        os.makedirs(self.dest_root)
        data = json.loads(json.dumps(GOOD))
        data["projects"]["proj"].update({"repo": self.up, "path": self.bare})
        self.allow = allow_mod.load_data(data)
        self.chowned = []

    def chown(self, path, user):
        self.chowned.append((path, user))

    def advance(self, name="b.txt", text="two\n"):
        return commit(self.up, name, text)

    def ctx(self, run_id="01RUN000001", attempt=1, base_sha=None, checkpoints=None):
        run = {"id": run_id, "project": "proj", "attempt": attempt, "base_sha": base_sha}
        return {"run_id": run_id, "epoch": attempt, "run": run, "checkpoints": checkpoints or []}


@pytest.fixture()
def world(tmp_path):
    return World(tmp_path)


class FakeHub:
    def __init__(self):
        self.stored = None
        self.posts = []

    def post_base(self, run_id, epoch, worker, sha):
        self.posts.append((run_id, epoch, worker, sha))
        if self.stored is None:
            self.stored = sha
        return self.stored


def attempt(world, hub, ctx, **kw):
    return gitflow.prepare_attempt(world.allow, ctx, hub, world.dest_root, chown=world.chown, **kw)


# -------------------------------------------------------------------------------------------------------

def test_clone_has_no_remote_and_starts_at_commit(world):
    c2 = world.advance()
    world.chowned.clear()
    gitflow.refresh(world.allow, "proj")
    clone = gitflow.make_clone(world.bare, world.c1, os.path.join(world.dest_root, "r1"), chown=world.chown)
    assert git(clone, "rev-parse", "HEAD") == world.c1
    assert git(clone, "remote") == ""
    cfg = subprocess.run(["git", "config", "--local", "--get-regexp", r"^remote\."], cwd=clone,
                         capture_output=True, text=True)
    assert cfg.stdout.strip() == ""
    assert os.path.exists(os.path.join(clone, "a.txt"))
    assert not os.path.exists(os.path.join(clone, "b.txt"))  # c2 is not in the tree
    assert world.chowned == [(clone, "taskrun")]
    assert c2 != world.c1


def test_clone_at_missing_commit_is_refused(world):
    gitflow.refresh(world.allow, "proj")
    with pytest.raises(gitflow.GitflowError):
        gitflow.make_clone(world.bare, "0" * 40, os.path.join(world.dest_root, "r1"), chown=world.chown)
    assert not os.path.exists(os.path.join(world.dest_root, "r1"))


def test_lfs_attribute_is_refused(world):
    sha = commit(world.up, ".gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n")
    gitflow.refresh(world.allow, "proj")
    dest = os.path.join(world.dest_root, "r1")
    with pytest.raises(gitflow.GitflowError, match="LFS"):
        gitflow.make_clone(world.bare, sha, dest, chown=world.chown)
    assert not os.path.exists(dest)
    assert world.chowned == []


def test_nested_lfs_attribute_is_refused_and_plain_attributes_pass(world):
    os.makedirs(os.path.join(world.up, "sub"))
    ok = commit(world.up, ".gitattributes", "*.txt text eol=lf\n")
    gitflow.refresh(world.allow, "proj")
    gitflow.make_clone(world.bare, ok, os.path.join(world.dest_root, "ok"), chown=world.chown)  # negative control
    bad = commit(world.up, os.path.join("sub", ".gitattributes"), "big.dat  filter = LFS\n")
    gitflow.refresh(world.allow, "proj")
    with pytest.raises(gitflow.GitflowError, match="LFS"):
        gitflow.make_clone(world.bare, bad, os.path.join(world.dest_root, "bad"), chown=world.chown)


def test_refresh_uses_fixed_config_env_and_pulls(world):
    c2 = world.advance()
    calls = []

    def spy(argv, env, cwd=None, timeout=0):
        calls.append((argv, env))
        return gitflow.default_run(argv, env, cwd)

    os.environ["GIT_DIR"] = "/should/not/leak"
    os.environ["SSH_AUTH_SOCK"] = "/should/not/leak"
    try:
        gitflow.refresh(world.allow, "proj", run=spy)
    finally:
        del os.environ["GIT_DIR"], os.environ["SSH_AUTH_SOCK"]
    assert len(calls) == 1
    argv, env = calls[0]
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert not any(k in env for k in ("GIT_DIR", "SSH_AUTH_SOCK"))
    assert argv[:3] == ["git", "-c", "core.hooksPath=" + os.devnull]
    assert "fetch" in argv and world.up in argv
    assert git(world.bare, "rev-parse", "refs/heads/main") == c2


def test_every_git_call_of_a_clone_uses_fixed_config(world):
    calls = []

    def spy(argv, env, cwd=None, timeout=0):
        calls.append((argv, env))
        return gitflow.default_run(argv, env, cwd)

    gitflow.refresh(world.allow, "proj", run=spy)
    gitflow.make_clone(world.bare, world.c1, os.path.join(world.dest_root, "r1"), chown=world.chown, run=spy)
    assert len(calls) >= 6
    for argv, env in calls:
        assert argv[1:3] == ["-c", "core.hooksPath=" + os.devnull]
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"


def test_deploy_key_goes_into_ssh_command_only(world, tmp_path):
    key = tmp_path / "k"
    key.write_text("x")
    seen = []

    def spy(argv, env, cwd=None, timeout=0):
        seen.append(env)
        return 0, b"", ""

    gitflow.refresh(world.allow, "proj", run=spy, key_file=str(key))
    assert str(key) in seen[0]["GIT_SSH_COMMAND"]
    assert "IdentitiesOnly=yes" in seen[0]["GIT_SSH_COMMAND"]


def test_missing_bare_repo_is_refused(world):
    world.allow.projects["proj"]["path"] = os.path.join(world.dest_root, "nope.git")
    with pytest.raises(gitflow.GitflowError):
        gitflow.refresh(world.allow, "proj")


# -------------------------------------------------------------------------------------------------------

def test_first_attempt_posts_base_and_second_clones_at_same_base(world):
    hub = FakeHub()
    first = attempt(world, hub, world.ctx(attempt=1))
    assert first["source"] == "branch_tip" and first["sha"] == world.c1
    assert hub.posts == [("01RUN000001", 1, "box", world.c1)]
    world.advance()  # the branch moves on before the second attempt
    second = attempt(world, hub, world.ctx(attempt=2, base_sha=hub.stored))
    assert second["source"] == "base_sha" and second["sha"] == world.c1
    assert git(second["clone"], "rev-parse", "HEAD") == world.c1
    assert len(hub.posts) == 1  # base is posted once


def test_checkpoint_commit_beats_base_sha(world):
    c2 = world.advance()
    cps = [{"n": 1, "state": "completed", "commit": world.c1},
           {"n": 2, "state": "completed", "commit": c2},
           {"n": 3, "state": "pending", "commit": None}]
    got = attempt(world, FakeHub(), world.ctx(attempt=2, base_sha=world.c1, checkpoints=cps))
    assert got["source"] == "checkpoint" and got["sha"] == c2
    assert git(got["clone"], "rev-parse", "HEAD") == c2


def test_base_branch_setting_and_conflict_uses_hub_value(world):
    git(world.up, "checkout", "-q", "-b", "dev")
    dev_tip = commit(world.up, "d.txt", "dev\n")
    world.allow.projects["proj"]["base_branch"] = "dev"

    class Racing(FakeHub):
        def post_base(self, run_id, epoch, worker, sha):
            raise hubapi.HubError(409, json.dumps({"error": {"code": "conflict"}, "base_sha": world.c1}))

    got = attempt(world, Racing(), world.ctx())
    assert got["sha"] == world.c1  # the hub value wins over the branch tip
    assert dev_tip != world.c1


def test_base_post_failure_stops_the_attempt(world):
    class Down(FakeHub):
        def post_base(self, *a):
            raise hubapi.HubError(0, "URLError")

    with pytest.raises(gitflow.GitflowError):
        attempt(world, Down(), world.ctx())
    assert os.listdir(world.dest_root) == []


def test_bad_run_id_is_refused(world):
    with pytest.raises(gitflow.GitflowError):
        attempt(world, FakeHub(), world.ctx(run_id="../x"))


def test_missing_spec_path_does_not_post_base(world):
    hub = FakeHub()
    ctx = world.ctx()
    ctx["snapshot"] = {"plan": {"bundle": {"spec_path": "docs/missing-spec.md"}}}
    got = attempt(world, hub, ctx)
    assert got["source"] == "branch_tip"
    assert hub.stored is None


def test_json_string_snapshot_is_parsed_and_garbage_snapshot_fails_closed(world):
    assert gitflow.snapshot_of({"snapshot": json.dumps({"spec_branch": "feat/x"})}, {}) == {"spec_branch": "feat/x"}
    assert gitflow.snapshot_of({"snapshot": "null"}, {}) == {}
    assert gitflow.snapshot_of({}, {"snapshot": json.dumps({"base_branch": "feat/x"})}) == {"base_branch": "feat/x"}
    assert gitflow.snapshot_of({}, {}) == {} and gitflow.snapshot_of({"snapshot": None}, {"snapshot": None}) == {}
    for bad in ("not-json", "[1]", "12", ["x"], 7):
        with pytest.raises(gitflow.GitflowError, match="snapshot"):
            gitflow.snapshot_of({"snapshot": bad}, {})
    ctx = world.ctx()
    ctx["snapshot"] = "not-a-dict"
    with pytest.raises(gitflow.GitflowError):
        attempt(world, FakeHub(), ctx)


def test_run_row_snapshot_and_broken_base_sha(world):
    hub1 = FakeHub()
    ctx1 = world.ctx()
    ctx1["snapshot"] = json.dumps({"base_branch": None})
    got1 = attempt(world, hub1, ctx1)
    assert got1["source"] == "branch_tip" and hub1.stored == world.c1

    # snapshot on run_row (not ctx) with missing spec_path skips post_base.
    hub2 = FakeHub()
    ctx2 = world.ctx()
    ctx2["run"]["snapshot"] = {"plan": {"bundle": {"spec_path": "docs/missing-spec.md"}}}
    got2 = attempt(world, hub2, ctx2)
    assert got2["source"] == "branch_tip" and hub2.stored is None

    # Pre-set base_sha that lacks spec_path falls back to branch_tip without calling post_base.
    hub3 = FakeHub()
    ctx3 = world.ctx(attempt=2, base_sha=world.c1)
    ctx3["snapshot"] = {"plan": {"bundle": {"spec_path": "docs/missing-spec.md"}}}
    got3 = attempt(world, hub3, ctx3)
    assert got3["source"] == "branch_tip" and hub3.stored is None


def test_base_api_posts_epoch_worker_sha():
    seen = []

    def opener(req, timeout):
        seen.append((req.full_url, json.loads(req.data)))

        class R:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"base_sha": "' + b"a" * 40 + b'"}'

        return R()

    api = gitflow.BaseApi("https://hub.example/", "tok", opener=opener)
    assert api.post_base("R1", 3, "box", "a" * 40) == "a" * 40
    assert seen == [("https://hub.example/v1/runs/R1/base", {"epoch": 3, "worker": "box", "sha": "a" * 40})]


# -------------------------------------------------------------------------------------------------------

class Upstream:
    def __init__(self):
        self.seen = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.seen.append((self.path, dict(self.headers), body))
                data = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def up():
    u = Upstream()
    yield u
    u.close()


def key_file(tmp_path):
    p = tmp_path / "llm-key"
    p.write_text(THROWAWAY_KEY + "\n")
    return str(p)


def test_forwarder_adds_key_header_and_relays(up, tmp_path):
    fw = forwarder.Forwarder(up.url, key_file(tmp_path), check_mode=False).start()
    try:
        req = urllib.request.Request(fw.url + "/v1/messages?x=1", data=b'{"q": 1}', method="POST")
        req.add_header("x-api-key", "client-chosen")  # the client key is replaced
        req.add_header("Authorization", "Bearer client-chosen")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200 and json.loads(resp.read()) == {"ok": True}
    finally:
        fw.stop()
    path, headers, body = up.seen[0]
    assert path == "/api/v1/messages?x=1" and body == b'{"q": 1}'
    low = {k.lower(): v for k, v in headers.items()}
    assert low["x-api-key"] == THROWAWAY_KEY
    assert "authorization" not in low


def test_forwarder_bearer_header_and_healthz(up, tmp_path):
    fw = forwarder.Forwarder(up.url, key_file(tmp_path), key_header="Authorization", check_mode=False).start()
    try:
        assert fw.check()
        urllib.request.urlopen(urllib.request.Request(fw.url + "/x", data=b"{}", method="POST"), timeout=10).read()
    finally:
        fw.stop()
    low = {k.lower(): v for k, v in up.seen[0][1].items()}
    assert low["authorization"] == "Bearer " + THROWAWAY_KEY


def test_forwarder_start_failures(tmp_path, up):
    with pytest.raises(forwarder.ForwarderError):  # missing key file
        forwarder.Forwarder(up.url, str(tmp_path / "none"), check_mode=False).start()
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(forwarder.ForwarderError):
        forwarder.Forwarder(up.url, str(empty), check_mode=False).start()
    with pytest.raises(forwarder.ForwarderError):  # bad upstream
        forwarder.Forwarder("ftp://x", key_file(tmp_path), check_mode=False).start()
    first = forwarder.Forwarder(up.url, key_file(tmp_path), check_mode=False).start()
    try:
        with pytest.raises(forwarder.ForwarderError):  # port taken
            forwarder.Forwarder(up.url, key_file(tmp_path), port=first.port, check_mode=False).start()
    finally:
        first.stop()


def test_forwarder_refuses_group_readable_key(tmp_path):
    p = tmp_path / "k"
    p.write_text("x")
    if os.name == "posix":
        os.chmod(p, 0o640)
        with pytest.raises(forwarder.ForwarderError, match="0600"):
            forwarder.read_key(str(p))
    # the mode check itself is switchable: with it forced on a mode with other bits fails
    assert forwarder.read_key(str(p), check_mode=False) == "x"


def test_forwarder_upstream_down_gives_502(tmp_path):
    fw = forwarder.Forwarder("http://127.0.0.1:1", key_file(tmp_path), check_mode=False).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(urllib.request.Request(fw.url + "/x", data=b"{}", method="POST"), timeout=10)
        assert err.value.code == 502
    finally:
        fw.stop()


def make_sandbox(tmp_path, **kw):
    kw.setdefault("chown", lambda p, u: None)
    return sandbox.Sandbox(home_root=str(tmp_path / "homes"), **kw)


def test_key_never_in_child_env_or_argv(up, tmp_path):
    fw = forwarder.Forwarder(up.url, key_file(tmp_path), check_mode=False).start()
    popens = []

    def fake_popen(argv, **kw):
        popens.append((argv, kw))
        return types.SimpleNamespace(stdin=io.BytesIO())

    try:
        sb = make_sandbox(tmp_path, popen=fake_popen)
        home = sb.prepare_home("01RUN000001")
        env = sb.child_env("01RUN000001", home, "run-token-throwaway", "https://hub.example", "/clone", "/snap",
                           fw.url)
        sb.start(env, "/clone", ["runner", "--flag"])
    finally:
        fw.stop()
    argv, kw = popens[0]
    blob = json.dumps([argv, kw.get("env", {}), env])
    assert THROWAWAY_KEY not in blob
    assert set(env) <= {"HOME", "PATH"} | {k for k in env if k.startswith("TASKHUB_")}
    assert env["TASKHUB_LLM_URL"] == fw.url
    assert argv[:7] == ["sudo", "-n", "-u", "taskrun", "--", "env", "-i"]
    assert argv[-3:] == ["/clone", "runner", "--flag"]
    assert kw["env"] == {"PATH": sandbox.RUN_PATH}  # the wrapper env is not handed to sudo


def test_real_child_sees_only_the_given_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKHUB_WORKER_TOKEN", "worker-token-throwaway")
    monkeypatch.setenv("LLM_API_KEY", THROWAWAY_KEY)
    sb = make_sandbox(tmp_path)
    env = sb.child_env("01RUN000001", str(tmp_path), "run-token-throwaway", "https://hub.example", "/c", "/s",
                       "http://127.0.0.1:1")
    probe = "import os, json; print(json.dumps(sorted(os.environ)))"
    keep = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}  # Windows needs it to start Python
    out = subprocess.run([sys.executable, "-c", probe], env={**env, **keep}, capture_output=True, text=True)
    names = json.loads(out.stdout)
    assert "LLM_API_KEY" not in names and "TASKHUB_WORKER_TOKEN" not in names
    # LC_CTYPE is added by Python's own locale coercion (PEP 538), not passed by the wrapper.
    assert all(n in ("HOME", "PATH", "SYSTEMROOT", "LC_CTYPE") or n.startswith("TASKHUB_") for n in names)


def test_child_env_rejects_foreign_names_and_bad_ids(tmp_path):
    sb = make_sandbox(tmp_path)
    args = ("01RUN000001", "/h", "t", "u", "/c", "/s", "l")
    with pytest.raises(sandbox.SandboxError):
        sb.child_env(*args, extra={"LLM_API_KEY": "x"})
    with pytest.raises(sandbox.SandboxError):
        sb.child_env("../x", *args[1:])
    assert sb.child_env(*args, extra={"TASKHUB_STEP": "1"})["TASKHUB_STEP"] == "1"


def test_home_prepare_mode_chown_and_cleanup(tmp_path):
    owned, cmds = [], []
    sb = make_sandbox(tmp_path, chown=lambda p, u: owned.append((p, u)),
                      run=lambda argv, **kw: cmds.append(argv))
    home = sb.prepare_home("01RUN000001")
    assert os.path.isdir(home) and home.endswith("01RUN000001")
    if os.name == "posix":
        assert oct(os.stat(home).st_mode & 0o777) == "0o700"
    assert owned == [(home, "taskrun")]
    clone = tmp_path / "clone"
    clone.mkdir()
    sb.cleanup("01RUN000001", str(clone))
    assert ["sudo", "-n", "-u", "taskrun", "--", "rm", "-rf", "--", home] in cmds
    assert not os.path.exists(home) and not clone.exists()  # leftovers go too


def test_prepare_home_mounts_plugins_and_disables_agy_fast_updater(tmp_path):
    owned = []
    plugin_dir = tmp_path / "opt" / "agy-fast"
    plugin_dir.mkdir(parents=True)
    sb = make_sandbox(tmp_path, chown=lambda p, u: owned.append((p, u)), run=lambda *a, **k: None)
    home = sb.prepare_home("01RUN000001", "agy-fast", plugins=[str(plugin_dir)])
    link_path = os.path.join(home, ".gemini", "config", "plugins", "agy-fast")
    assert os.path.islink(link_path)
    assert os.path.realpath(link_path) == os.path.realpath(str(plugin_dir))
    cfg_path = os.path.join(home, ".gemini", "cache", "agy-fast", "config.json")
    assert json.loads(open(cfg_path, encoding="utf-8").read()) == {"autoUpdate": "off"}
    assert owned == [(home, "taskrun")]


def test_chown_tree_walks_bottom_up_before_root(tmp_path, monkeypatch):
    import types

    tree = tmp_path / "home"
    sub = tree / ".gemini" / "config" / "plugins"
    sub.mkdir(parents=True)
    cfg = tree / ".gemini" / "config.json"
    cfg.write_text("{}", encoding="utf-8")

    order = []
    monkeypatch.setitem(sys.modules, "pwd", types.SimpleNamespace(getpwnam=lambda u: types.SimpleNamespace(pw_uid=101, pw_gid=101)))
    monkeypatch.setattr(os, "lchown", lambda p, u, g: order.append(os.path.relpath(p, tmp_path)), raising=False)

    gitflow.chown_tree(str(tree), "taskrun")
    assert order[-1] == "home"
    assert order.index(os.path.join("home", ".gemini", "config", "plugins")) < order.index(os.path.join("home", ".gemini", "config"))
    assert order.index(os.path.join("home", ".gemini", "config.json")) < order.index(os.path.join("home", ".gemini"))


def test_kill_and_terminate_run_as_taskrun(tmp_path):
    cmds = []
    sb = make_sandbox(tmp_path, run=lambda argv, **kw: cmds.append(argv))
    sb.terminate()
    sb.kill()
    # No started process: never broadcast kill -1 across the shared taskrun UID.
    assert cmds == []

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid
            self.rc = None
            self.stdin = io.BytesIO()

        def poll(self):
            return self.rc

    proc = FakeProc(4242)
    sb2 = make_sandbox(
        tmp_path,
        popen=lambda argv, **kw: proc,
        run=lambda argv, **kw: cmds.append(argv) or type("R", (), {"stdout": b'{"pgids": [4243], "sids": [4243]}\n'})(),
    )
    env = sb2.child_env("01RUN000001", "/h", "t", "https://hub.example", "/c", "/s", "http://127.0.0.1:1")
    sb2.start(env, "/c", ["runner"])
    sb2.terminate()
    sb2.kill()
    assert len(cmds) == 2
    for argv, sig in zip(cmds, ("TERM", "KILL")):
        assert argv[:6] == ["sudo", "-n", "-u", "taskrun", "--", "python3"]
        assert argv[6] == "-c"
        assert argv[8] == sig
        assert "-1" not in argv
    assert json.loads(cmds[0][9]) == [4242]
    assert json.loads(cmds[1][9]) == [4242, 4243]
    # Second call includes cached PGID/SID discovered by terminate(), and once proc exits only cached PGID/SID + tag remain.
    proc.rc = 0
    cmds.clear()
    sb2.kill()
    assert json.loads(cmds[0][9]) == [4243]
    assert len(json.loads(cmds[0][10])) == 1
    sb2.cleanup("01RUN000001")
    cmds.clear()
    sb2.kill()
    assert cmds == []


def test_kill_tree_script_scopes_to_run_pgid_and_skips_other_runs(monkeypatch):
    import io as io_mod
    import signal

    tag_a = "aaaa1111bbbb2222"
    tag_b = "cccc3333dddd4444"
    fake_procs = {
        # Run A (XGSEDQ): sudo(1000, uid 0) -> use_pty sh(1001) -> bash(1002) -> sub-pgid(1003, env scrubbed) + orphan(1004, tagged)
        1000: (0, 1, 1000, 1000, b""),
        1001: (1000, 1000, 1001, 1001, f"HOME=/h\0TASKHUB_SANDBOX_ID={tag_a}\0".encode()),
        1002: (1000, 1001, 1001, 1001, b"HOME=/h\0"),
        1003: (1000, 1002, 1003, 1001, b""),
        1004: (1000, 1, 1004, 1004, f"TASKHUB_SANDBOX_ID={tag_a}\0".encode()),
        # Run B (DVDC2T) on same taskrun UID (1000): must NEVER be touched
        2000: (0, 1, 2000, 2000, b""),
        2001: (1000, 2000, 2001, 2001, f"HOME=/h2\0TASKHUB_SANDBOX_ID={tag_b}\0".encode()),
        2002: (1000, 2001, 2001, 2001, f"TASKHUB_SANDBOX_ID={tag_b}\0".encode()),
        # Self killer process
        9999: (1000, 9000, 9999, 9999, b""),
    }
    killed_pgids, killed_pids = [], []
    real_open = open

    def fake_open(path, mode="r", *a, **kw):
        if isinstance(path, str) and path.startswith("/proc/"):
            parts = path.split("/")
            pid = int(parts[2])
            uid, ppid, pgid, sid, env_bytes = fake_procs[pid]
            if parts[3] == "stat":
                return io_mod.BytesIO(f"{pid} (run ) helper) S {ppid} {pgid} {sid} 0 -1 0\n".encode())
            if parts[3] == "environ":
                return io_mod.BytesIO(env_bytes)
        return real_open(path, mode, *a, **kw)

    monkeypatch.setattr(os, "listdir", lambda p: [str(k) for k in fake_procs] if p == "/proc" else [])
    monkeypatch.setattr(os, "stat", lambda p: type("S", (), {"st_uid": fake_procs[int(p.split("/")[2])][0]})())
    monkeypatch.setattr(os, "getpid", lambda: 9999)
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: 9999, raising=False)
    monkeypatch.setattr(os, "getsid", lambda pid: 9999, raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killed_pgids.append((pgid, sig)), raising=False)
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed_pids.append((pid, sig)))
    monkeypatch.setattr(signal, "SIGKILL", getattr(signal, "SIGKILL", 9), raising=False)
    monkeypatch.setattr(sys, "argv", ["_kill", "KILL", "[1000]", json.dumps([tag_a])])
    monkeypatch.setattr("builtins.open", fake_open)

    ns = {}
    exec(compile(sandbox._KILL_TREE_SCRIPT, "<kill_tree>", "exec"), ns)
    assert killed_pgids == [(1001, signal.SIGKILL), (1003, signal.SIGKILL), (1004, signal.SIGKILL)]
    assert killed_pids == [(1001, signal.SIGKILL), (1002, signal.SIGKILL), (1003, signal.SIGKILL), (1004, signal.SIGKILL)]
    assert all(p not in (2000, 2001, 2002, -1, 1, 9999) for p, _ in killed_pids)
    assert all(g not in (2000, 2001, -1, 1, 9999) for g, _ in killed_pgids)


def test_make_clone_cleans_leftover_dir_and_file_via_remove_tree(world, tmp_path):
    gitflow.refresh(world.allow, "proj")
    dest = os.path.join(world.dest_root, "X4W3S7")
    os.makedirs(os.path.join(dest, "nested"))
    ro = os.path.join(dest, "nested", "stale.txt")
    with open(ro, "w", encoding="utf-8") as fh:
        fh.write("leftover")
    os.chmod(ro, 0o444)

    removed = []

    def spy_rm(path):
        removed.append(path)
        gitflow.rmtree(path)

    clone = gitflow.make_clone(world.bare, world.c1, dest, chown=world.chown, remove_tree=spy_rm)
    assert removed == [dest]
    assert git(clone, "rev-parse", "HEAD") == world.c1
    assert not os.path.exists(ro)

    # Also cleans a leftover regular file at dest.
    dest_file = os.path.join(world.dest_root, "X4W3S7-file")
    with open(dest_file, "w", encoding="utf-8") as fh:
        fh.write("stale-file")
    sb = make_sandbox(tmp_path, run=lambda argv, **kw: None)
    clone2 = gitflow.make_clone(world.bare, world.c1, dest_file, chown=world.chown, remove_tree=sb.remove_tree)
    assert git(clone2, "rev-parse", "HEAD") == world.c1

    # Unremovable leftover fails cleanly before git clone runs.
    dest_stuck = os.path.join(world.dest_root, "X4W3S7-stuck")
    os.makedirs(dest_stuck)
    with pytest.raises(gitflow.GitflowError, match="cannot remove existing clone"):
        gitflow.make_clone(world.bare, world.c1, dest_stuck, chown=world.chown, remove_tree=lambda p: None)


def test_sandbox_remove_tree_handles_empty_dir_symlink_and_chmod_fallback(tmp_path, monkeypatch):
    cmds = []
    sb = make_sandbox(tmp_path, run=lambda argv, **kw: cmds.append(argv))

    # Regular file at path is unlinked cleanly.
    f = tmp_path / "stale-file"
    f.write_text("x", encoding="utf-8")
    sb.remove_tree(str(f))
    assert not f.exists()

    # If path remains after first _rm_local pass (e.g. 0555 subdir owned by taskrun), chmod+rm fallback runs.
    d = tmp_path / "locked"
    d.mkdir()
    calls = {"n": 0}
    orig_rm = sandbox._rm_local

    def stub_rm(p):
        calls["n"] += 1
        if calls["n"] >= 2:
            orig_rm(p)

    monkeypatch.setattr(sandbox, "_rm_local", stub_rm)
    cmds.clear()
    sb.remove_tree(str(d))
    assert not d.exists()
    assert len(cmds) == 2
    assert cmds[0][:6] == ["sudo", "-n", "-u", "taskrun", "--", "rm"]
    assert cmds[1][:6] == ["sudo", "-n", "-u", "taskrun", "--", "sh"] and "chmod u+rwx" in cmds[1][7]


def test_snapshot_dir_files(tmp_path):
    sb = make_sandbox(tmp_path)
    d = sb.make_snapshot_dir(str(tmp_path / "snap"), {"prompt.md": "hi\n"})
    assert open(os.path.join(d, "prompt.md")).read() == "hi\n"
    with pytest.raises(sandbox.SandboxError):
        sb.make_snapshot_dir(d, {"../evil": "x"})


def test_sandbox_child_env_oauth_env_omits_hub_and_llm():
    import sandbox as sandbox_mod

    sb = sandbox_mod.Sandbox()
    env = sb.child_env(
        "r-1", "/var/lib/taskrun/r-1", None, None, "/clone", "/snap", None,
        epoch=3, runner_env=sandbox_mod.OAUTH_ENV,
    )
    assert "TASKHUB_RUN_TOKEN" not in env
    assert "TASKHUB_TOKEN" not in env
    assert "TASKHUB_URL" not in env
    assert "TASKHUB_LLM_URL" not in env
    assert env["TASKHUB_EPOCH"] == "3"
    assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    with pytest.raises(sandbox_mod.SandboxError):
        sb.child_env("r-1", "/h", None, None, "/c", "/s", None, runner_env={"BAD_KEY": "1"})


def test_sandbox_start_passes_secret_on_stdin_only():
    import io
    import subprocess
    import sandbox as sandbox_mod

    captured = {}

    class FakeStdin:
        def __init__(self):
            self.buf = bytearray()
            self.flushed = False
            self.closed = False

        def write(self, data):
            self.buf.extend(data)

        def flush(self):
            self.flushed = True

        def close(self):
            self.closed = True

    class FakeProc:
        def __init__(self):
            self.stdin = FakeStdin()
            self.stdout = io.BytesIO(b"")

    def fake_popen(argv, **kw):
        captured["argv"] = argv
        captured["kw"] = kw
        proc = FakeProc()
        captured["proc"] = proc
        return proc

    sb = sandbox_mod.Sandbox()
    sb._popen = fake_popen
    env = sb.child_env("r-2", "/h", None, None, "/c", "/s", None, runner_env=sandbox_mod.OAUTH_ENV)
    secret = "sk-" + "test-unit-secret-value-xyz"
    sb.start(env, "/c", ["claude", "-p", "p.md"], secret=secret)

    assert secret not in repr(captured["argv"])
    assert secret not in repr(captured["kw"])
    assert captured["kw"]["stdin"] == subprocess.PIPE
    assert sandbox_mod.SECRET_CD_EXEC in captured["argv"]
    assert bytes(captured["proc"].stdin.buf) == (secret + "\n").encode("utf-8")
    assert captured["proc"].stdin.flushed and captured["proc"].stdin.closed

    for bad in ("", "   ", "a\nb", "a\rb", "a\0b"):
        with pytest.raises(sandbox_mod.SandboxError) as err:
            sb.start(env, "/c", ["claude"], secret=bad)
        assert bad.strip() not in str(err.value) or not bad.strip()
    with pytest.raises(sandbox_mod.SandboxError):
        sb.argv(env, "/c", ["claude"], secret_name="OTHER_KEY")


def test_sandbox_secret_cd_exec_real_sh(tmp_path):
    import shutil
    import subprocess
    import sys
    import sandbox as sandbox_mod

    sh = shutil.which("sh")
    if not sh and os.path.exists(r"C:\Program Files\Git\bin\sh.exe"):
        sh = r"C:\Program Files\Git\bin\sh.exe"
    if not sh:
        pytest.skip("no POSIX sh available")

    target = tmp_path / "work"
    target.mkdir()
    py_code = (
        "import os, sys, pathlib; "
        "pathlib.Path('landed.txt').write_text(os.environ['CLAUDE_CODE_OAUTH_TOKEN']); "
        "print(os.environ['CLAUDE_CODE_OAUTH_TOKEN']); "
        "print('S' in os.environ); "
        "print(repr(sys.stdin.read()))"
    )
    proc = subprocess.run(
        [sh, "-c", sandbox_mod.SECRET_CD_EXEC, str(target), sys.executable, "-c", py_code],
        input=b"tok-real-sh-999\n",
        capture_output=True,
        cwd=str(tmp_path),
    )
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, stderr
    lines = proc.stdout.decode("utf-8").strip().splitlines()
    assert lines == ["tok-real-sh-999", "False", "''"]
    assert (target / "landed.txt").read_text() == "tok-real-sh-999"


@pytest.mark.parametrize("name", ["feat/x", "spec-branch", "a.b/c_d", "impl", "my.lock/x", "x" * 128])
def test_is_valid_spec_branch_accepts(name):
    assert gitflow.is_valid_spec_branch(name)


@pytest.mark.parametrize("name", [
    "main", "master", "HEAD", "impl/x", "impl/", "a..b", "a//b", "a/.b", "a@{b", "a.", "a/", "x.lock",
    "", "/a", ".a", "a b", "a\n", "x" * 129, None, 5,
])
def test_is_valid_spec_branch_rejects(name):
    assert not gitflow.is_valid_spec_branch(name)


def test_is_valid_spec_branch_rejects_project_base_branch():
    assert gitflow.is_valid_spec_branch("develop")
    assert not gitflow.is_valid_spec_branch("develop", base_branch="develop")
    assert gitflow.is_valid_spec_branch("feat/x", base_branch="develop")


def test_snapshot_base_branch_clones_that_branch_tip(world):
    git(world.up, "checkout", "-q", "-b", "feat/x")
    feat_tip = commit(world.up, "f.txt", "feat\n")
    git(world.up, "checkout", "-q", "main")
    main_tip = world.advance()
    ctx = world.ctx()
    ctx["snapshot"] = {"base_branch": "feat/x", "spec_path": None}
    got = attempt(world, FakeHub(), ctx)
    assert got["sha"] == feat_tip and got["source"] == "branch_tip"
    assert main_tip != feat_tip


def test_snapshot_without_base_branch_keeps_the_project_branch(world):
    ctx = world.ctx()
    ctx["snapshot"] = {"base_branch": None}
    got = attempt(world, FakeHub(), ctx)
    assert got["sha"] == world.c1


@pytest.fixture
def spec_repo(tmp_path):
    repo = str(tmp_path / "specrepo")
    os.makedirs(repo)
    git(repo, "init", "-q", "-b", "main")
    os.makedirs(os.path.join(repo, "docs"))
    for name in ("docs/spec.md", "docs/other.md", "plain.md"):
        with open(os.path.join(repo, name), "w", newline="\n") as fh:
            fh.write("x\n")
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input="plain.md", capture_output=True, text=True,
                          check=True).stdout.strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    return os.path.join(repo, ".git"), git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("spec_path,ok", [
    ("docs/spec.md", True), ("plain.md", True), (".", False), ("docs", False), ("docs/", False),
    ("link.md", False), ("missing.md", False), ("docs/missing.md", False),
])
def test_spec_blob_ok_accepts_only_one_regular_blob_at_the_exact_path(spec_repo, spec_path, ok):
    bare, sha = spec_repo
    assert gitflow._spec_blob_ok(bare, sha, spec_path, gitflow.default_run) is ok


def test_confine_argv_wraps_in_bwrap_with_scoped_binds(tmp_path):
    sb = make_sandbox(tmp_path)
    env = {"HOME": "/var/lib/taskrun/R1/agy", "TASKHUB_SNAPSHOT": "/var/lib/taskhub/snap/R1"}
    argv = sb.confine_argv(env, "/var/lib/taskhub/clones/R1", ["agy", "-p", "x"])
    assert argv[0] == "bwrap" and argv[-3:] == ["agy", "-p", "x"] and argv[-4] == "--"
    pairs = [tuple(argv[i:i + 3]) for i, a in enumerate(argv) if a in ("--bind", "--ro-bind")]
    assert ("--ro-bind", "/", "/") in pairs
    assert ("--bind", env["HOME"], env["HOME"]) in pairs
    assert ("--bind", "/var/lib/taskhub/clones/R1", "/var/lib/taskhub/clones/R1") in pairs
    assert ("--ro-bind", env["TASKHUB_SNAPSHOT"], env["TASKHUB_SNAPSHOT"]) in pairs
    # worker secrets and the other runs' folders are masked before the own paths are bound back
    for hidden in ("/etc/taskworker", sandbox.HOME_ROOT, sandbox.CLONE_ROOT, sandbox.LOG_ROOT):
        i = argv.index(hidden)
        assert argv[i - 1] == "--tmpfs"
    assert argv.index(sandbox.HOME_ROOT) < argv.index(env["HOME"])
    for hidden in ("/srv/taskhub", "/var/lib/taskhub", "/var/tmp"):
        assert argv[argv.index(hidden) - 1] == "--tmpfs"
    assert argv.index("/var/lib/taskhub") < argv.index(sandbox.CLONE_ROOT)
    for flag in ("--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try"):
        assert flag in argv
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--unshare-pid" in argv and "--die-with-parent" in argv and "--unshare-net" not in argv
    with pytest.raises(sandbox.SandboxError):
        sb.confine_argv({"HOME": "/h"}, "/c", ["x"])
    with pytest.raises(sandbox.SandboxError):
        sb.confine_argv(env, "/c", [])


def test_git_env_limits_transport_protocols():
    env = gitflow.git_env()
    assert env["GIT_ALLOW_PROTOCOL"] == "ssh:https:file"


def test_refresh_puts_double_dash_before_the_remote(world):
    seen = []

    def run(argv, env, cwd=None, timeout=None, input=None):
        seen.append(argv)
        return 0, b"", ""
    gitflow.refresh(world.allow, "proj", run=run)
    argv = seen[-1]
    assert argv[argv.index("fetch"):][-3:-1] == ["--", world.up]


def test_run_token_goes_through_stdin_not_argv(tmp_path):
    calls, written = [], []

    class Stdin:
        def write(self, data):
            written.append(data)

        def flush(self):
            pass

        def close(self):
            pass

    def fake_popen(argv, **kw):
        calls.append((argv, kw))
        return types.SimpleNamespace(stdin=Stdin(), stdout=None, pid=1)

    sb = make_sandbox(tmp_path, popen=fake_popen)
    env = sb.child_env("R1", "/var/lib/taskrun/R1/h", "tok-throwaway-0001", "https://hub.example", "/c", "/s", None)
    sb.start(env, "/c", ["/bin/true"])
    argv, kw = calls[0]
    assert not any(a.startswith(("TASKHUB_RUN_TOKEN=", "TASKHUB_TOKEN=")) or "tok-throwaway-0001" in a for a in argv)
    assert any(a.startswith("TASKHUB_RUN_ID=") for a in argv)
    assert written == [b"tok-throwaway-0001\n"]
    assert kw["stdin"] == subprocess.PIPE


def test_start_refuses_different_run_and_hub_tokens(tmp_path):
    import sandbox as sandbox_mod

    calls = []
    sb = make_sandbox(tmp_path, popen=lambda argv, **kw: calls.append(argv))
    env = sb.child_env("R1", "/var/lib/taskrun/R1/h", "tok-throwaway-0001", "https://hub.example", "/c", "/s", None)
    env["TASKHUB_TOKEN"] = "tok-other-0002"
    with pytest.raises(sandbox_mod.SandboxError, match="TASKHUB_TOKEN differs from TASKHUB_RUN_TOKEN"):
        sb.start(env, "/c", ["/bin/true"])
    assert calls == []
