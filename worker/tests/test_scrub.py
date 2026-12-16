import io
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import allow as allow_mod  # noqa: E402
import push as push_mod  # noqa: E402
import sandbox as sandbox_mod  # noqa: E402
import scrub  # noqa: E402
import stepmode  # noqa: E402
from test_allow import GOOD  # noqa: E402

AUTHOR = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@e",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@e",
}


def _git(cwd, *args, env=None, ok=True):
    full = dict(os.environ, **AUTHOR)
    if env:
        full.update(env)
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        cwd=cwd,
        env=full,
        capture_output=True,
    )
    if ok:
        assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    return done


def _commit_file(repo, name, content, msg="step", env=None):
    path = os.path.join(repo, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    _git(repo, "add", "--", name)
    _git(repo, "commit", "-q", "-m", msg, env=env)
    return _git(repo, "rev-parse", "HEAD").stdout.decode("ascii").strip()


def test_scrubber_detects_prefix_and_registered_secrets():
    prefix_tok = "sk-ant-" + "oat01-" + "A" * 40
    reg_secret = "registered-token-value-0123456789"
    sc = scrub.Scrubber([reg_secret, "short-15-chars!", "   "])

    assert sc.hit(prefix_tok) is True
    assert sc.hit(("before " + prefix_tok + " after").encode("utf-8")) is True
    assert sc.hit(reg_secret) is True
    assert sc.hit(reg_secret.encode("utf-8")) is True
    assert sc.hit("short-15-chars!") is False
    assert sc.hit("   ") is False
    assert sc.hit(None) is False
    assert sc.hit("clean text") is False

    sc.add("late-registered-secret-value-99")
    assert sc.hit("found late-registered-secret-value-99 here") is True

    err = scrub.Leak(reg_secret)
    assert str(err) == "credential pattern found"
    assert reg_secret not in str(err)


def test_scrub_hub_blocks_secret_in_post_bodies(monkeypatch):
    reg_secret = "hub-body-secret-token-0123456789"
    sc = scrub.Scrubber([reg_secret])
    sent = []

    def fake_post(self, path, body):
        sent.append((path, body))
        return {"ok": True}, 200

    monkeypatch.setattr(stepmode.StepHub, "_post", fake_post)
    hub = scrub.ScrubHub("https://hub.example", "worker-tok", sc)

    hub.finish("R1", 1, "box", "done", reason="all green")
    assert len(sent) == 1

    bad_calls = [
        lambda: hub.finish("R1", 1, "box", "failed", reason="oops " + reg_secret),
        lambda: hub.finish("R1", 1, "box", "failed", reason="fail", log_tail=reg_secret),
        lambda: hub.finish("R1", 1, "box", "done", branch="impl/" + ("sk-ant-" + "oat01-" + "A" * 40)),
    ]
    for fn in bad_calls:
        with pytest.raises(scrub.Leak) as exc_info:
            fn()
        assert reg_secret not in str(exc_info.value)

    with pytest.raises(scrub.Leak):
        hub._post("/v1/runs/R1/events", {"kind": "thought", "text": reg_secret})
    with pytest.raises(scrub.Leak):
        hub._post("/v1/runs/R1/review", {"reason": "bad " + ("sk-ant-" + "oat01-" + "A" * 40)})
    assert len(sent) == 1


def _make_git_world(tmp_path, scrubber):
    origin = str(tmp_path / "origin.git")
    bare = str(tmp_path / "bare.git")
    seed = str(tmp_path / "seed")
    work = str(tmp_path / "work")
    bundle_dir = str(tmp_path / "bundles")
    os.makedirs(bundle_dir)

    _git(str(tmp_path), "init", "-q", "--bare", "-b", "main", origin)
    _git(str(tmp_path), "clone", "-q", origin, seed)
    _commit_file(seed, "README.md", "hi\n", msg="init")
    _git(seed, "push", "-q", origin, "main")
    _git(str(tmp_path), "clone", "-q", "--bare", origin, bare)
    _git(str(tmp_path), "clone", "-q", bare, work)
    base = _git(work, "rev-parse", "HEAD").stdout.decode("ascii").strip()

    cfg = json.loads(json.dumps(GOOD))
    cfg["projects"]["proj"]["path"] = bare
    cfg["projects"]["proj"]["repo"] = origin
    a = allow_mod.load_data(cfg)

    class FakePushHub:
        def __init__(self):
            self.cps = []
            self.reviews = []
            self.releases = []

        def beat(self, run_id, epoch, worker):
            return "running"

        def checkpoint(self, run_id, epoch, worker, n, state, commit=None):
            self.cps.append((n, state, commit))

        def review(self, run_id, epoch, worker, reason):
            self.reviews.append(reason)

        def release(self, run_id, epoch, worker, reason):
            self.releases.append(reason)

    hub = FakePushHub()
    run_row = {"id": "01SCRUB01", "project": "proj", "runner": "codex", "branch": "impl/T9-scrub", "base_sha": base}
    ctx = {"run_id": "01SCRUB01", "epoch": 1, "run": run_row, "base_sha": base, "checkpoints": []}

    def bundle_fn(run, n, sha, base_sha):
        bpath = os.path.join(bundle_dir, f"{run['id']}-{n}.bundle")
        _git(work, "bundle", "create", bpath, f"HEAD", f"^{base_sha}")
        return bpath

    pusher = push_mod.Pusher(a, hub, bundle_fn, lambda rid: ctx, push_allowed=lambda rid: True, scrubber=scrubber)
    return origin, bare, work, base, run_row, hub, pusher


@pytest.mark.parametrize("case", ["diff", "message", "author", "filename"])
def test_pusher_scrub_blocks_secret_and_deletes_fetched_ref(tmp_path, case):
    reg_secret = "bundle-registered-secret-0123456789"
    sc = scrub.Scrubber([reg_secret])
    origin, bare, work, base, run_row, hub, pusher = _make_git_world(tmp_path, sc)

    if case == "diff":
        sha = _commit_file(work, "a.txt", f"token={reg_secret}\n", msg="clean")
    elif case == "message":
        sha = _commit_file(work, "a.txt", "clean\n", msg=f"commit with {reg_secret}")
    elif case == "author":
        sha = _commit_file(work, "a.txt", "clean\n", msg="clean", env={"GIT_AUTHOR_NAME": reg_secret})
    else:
        sha = _commit_file(work, f"dir/{reg_secret}.txt", "clean\n", msg="clean")

    with pytest.raises(scrub.Leak):
        pusher.push_step(run_row, 1, sha)

    assert _git(origin, "show-ref", ok=False).stdout.decode() == "" or (
        "refs/heads/impl/T9-scrub" not in _git(origin, "show-ref").stdout.decode()
    )
    assert hub.cps == []
    assert _git(bare, "rev-parse", "--verify", "refs/taskhub/01SCRUB01/1", ok=False).returncode != 0


def test_pusher_scrub_allows_clean_bundle(tmp_path):
    sc = scrub.Scrubber(["bundle-registered-secret-0123456789"])
    origin, _, work, _, run_row, hub, pusher = _make_git_world(tmp_path, sc)
    sha = _commit_file(work, "clean.txt", "ok\n", msg="clean step")
    pusher.push_step(run_row, 1, sha)
    assert "refs/heads/impl/T9-scrub" in _git(origin, "show-ref").stdout.decode()
    assert len(hub.cps) == 1


def test_stepmode_handles_leak_without_exposing_secret(tmp_path, monkeypatch):
    secret = "sk-ant-" + "oat01-stepmode-leak-unit-test-1234"
    tok_file = tmp_path / "claude-token"
    tok_file.write_text(secret + "\n", encoding="utf-8")
    os.chmod(tok_file, 0o600)

    leaker = tmp_path / "leaker.py"
    leaker.write_text(
        "import os, sys\n"
        "print('leaking:', os.environ['CLAUDE_CODE_OAUTH_TOKEN'])\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )

    cfg = json.loads(json.dumps(GOOD))
    cfg["runners"]["claude"] = {
        "mode": "step",
        "auth": "oauth-env",
        "token_file": str(tok_file),
        "argv": [sys.executable, str(leaker), "{prompt_file}"],
    }
    a = allow_mod.load_data(cfg)
    sc = scrub.Scrubber()

    sent = []

    def fake_post(self, path, body):
        sent.append((path, body))
        return {"ok": True}, 200

    monkeypatch.setattr(stepmode.StepHub, "_post", fake_post)
    hub = scrub.ScrubHub("https://hub.example", "worker-tok", sc)

    class LeakSandbox(sandbox_mod.Sandbox):
        def __init__(self, root):
            super().__init__(home_root=str(root / "homes"), run=lambda *a, **k: None, chown=lambda *a: None)
            self.kills = 0

        def kill(self):
            self.kills += 1

        def start(self, env, clone, cmd, secret=None, **kw):
            if cmd[0] == "/bin/sh" and len(cmd) >= 3 and cmd[2] == stepmode.STATUS_DRAIN_SCRIPT:
                sf = env.get("TASKHUB_STATUS_FILE", "")
                data = b""
                if sf and os.path.isfile(sf) and not os.path.islink(sf):
                    data = open(sf, "rb").read(stepmode.STATUS_MAX_BYTES)
                    open(sf, "wb").close()

                class _DrainDone:
                    def __init__(self, out):
                        self.stdout = io.BytesIO(out)

                    def wait(self, timeout=None):
                        return 0

                return _DrainDone(data)
            run_env = dict(os.environ)
            run_env.update(env)
            if secret is not None:
                run_env["CLAUDE_CODE_OAUTH_TOKEN"] = secret
            return subprocess.Popen(cmd, cwd=clone, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=run_env)

    class SpyNtfy:
        def __init__(self):
            self.msgs = []

        def send(self, title, body):
            self.msgs.append((title, body))
            return True

    def prepare(ctx):
        clone = str(tmp_path / "clones" / ctx["run_id"])
        os.makedirs(clone, exist_ok=True)
        return {"clone": clone, "sha": "a" * 40, "source": "branch_tip"}

    sb = LeakSandbox(tmp_path)
    ntfy = SpyNtfy()
    done = []
    sm = stepmode.StepMode(
        a, hub, sb, lambda r, n, s: None, "# Contract", "https://hub.example", "http://127.0.0.1:18080",
        str(tmp_path / "clones"), str(tmp_path / "snaps"), prepare=prepare, log_dir=str(tmp_path / "logs"),
        on_done=done.append, sleep=lambda s: None, ntfy=ntfy, scrubber=sc,
    )
    ctx = {
        "run_id": "01LEAK001",
        "epoch": 1,
        "token": "tok-run-1",
        "run": {"id": "01LEAK001", "project": "proj", "runner": "claude", "agent": None, "model": None,
                "attempt": 1, "branch": "impl/T-leak", "answer": None},
        "checkpoints": [{"n": 1, "title": "S1", "state": "pending", "commit": None}],
        "snapshot": {"spec": {"rev": 1, "updated_by": "phone", "text": "do"}, "plan": {"repo_plan": True}},
    }
    sm.start(ctx)
    sm.join(30)

    assert sb.kills >= 1
    assert ntfy.msgs == [("Run blocked", "01LEAK001: credential pattern")]
    finishes = [body for path, body in sent if path.endswith("/finish")]
    assert len(finishes) == 1
    assert finishes[0]["result"] == "failed"
    assert finishes[0]["reason"] == "credential pattern in run output; nothing was pushed"
    assert "log_tail" not in finishes[0]
    assert secret not in json.dumps(sent)


class _SplitStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read1(self, size=-1):
        return self._chunks.pop(0) if self._chunks else b""


def test_hit_fragment_detects_12_char_slices_only():
    tok = "faketok-alpha-bravo-charlie-987654"
    sc = scrub.Scrubber([tok])

    assert sc.hit_fragment(tok) is True
    assert sc.hit_fragment(tok[5:]) is True
    assert sc.hit_fragment(tok[:-5]) is True
    assert sc.hit_fragment(tok[4:16]) is True
    assert sc.hit_fragment(tok[4:16].encode("utf-8")) is True
    assert sc.hit_fragment("prefix " + tok[5:] + " suffix") is True

    assert sc.hit_fragment(tok[4:15]) is False
    assert sc.hit_fragment(tok[4:15].encode("utf-8")) is False
    assert sc.hit_fragment("clean log output with no credentials") is False
    assert sc.hit_fragment(None) is False


def test_hit_fragment_ignores_fixed_oauth_prefix_but_not_real_fragment():
    prefix = scrub.PREFIX + "01"
    tok = prefix + "-AbCdEfGhIjKlMnOpQrStUvWx"
    sc = scrub.Scrubber([tok])

    assert len(prefix) == 12
    assert sc.hit_fragment("the token starts with " + prefix) is False
    assert sc.hit_fragment(("see " + prefix).encode("utf-8")) is False
    assert sc.hit(prefix) is False
    assert sc.hit_fragment(prefix + "-") is False  # the dash after the digits is public too
    assert sc.hit_fragment(tok[1:13]) is False  # still inside "sk-ant-oatNN-"
    assert sc.hit_fragment(tok[2:14]) is True  # first window that holds a secret character
    assert sc.hit_fragment(tok[10:22]) is True
    assert sc.hit_fragment(tok[-12:].encode("utf-8")) is True
    assert sc.hit_fragment(tok) is True


def test_output_detects_token_split_across_reads_and_past_tail(tmp_path):
    tok = "faketok-split-across-reads-01234567"
    sc = scrub.Scrubber([tok])
    stream = _SplitStream([b"start ", tok[:12].encode("utf-8"), tok[12:].encode("utf-8"), b"x" * 4096])
    log_path = str(tmp_path / "run.log")

    out = stepmode.Output(stream, log_path, scrubber=sc)
    out.finish()
    out.close()

    assert out.leaked is True
    assert out.tail() == "x" * stepmode.TAIL_BYTES
    assert tok[:12] not in out.tail()
    assert tok[12:] not in out.tail()
    assert tok in open(log_path, encoding="utf-8").read()


def test_scrub_hub_catches_non_ascii_and_escaped_secret(monkeypatch):
    secret = "secret-with-\u00e9-nonascii-012345"
    dense = "ab\u00e9cd\u00e9ef\u00e9gh\u00e9ij\u00e9kl"
    sc = scrub.Scrubber([secret, dense])
    sent = []

    def fake_post(self, path, body):
        sent.append((path, body))
        return {"ok": True}, 200

    monkeypatch.setattr(stepmode.StepHub, "_post", fake_post)
    hub = scrub.ScrubHub("https://hub.example", "worker-tok", sc)

    hub._post("/v1/runs/R1/events", {"kind": "thought", "text": "café clean"})
    assert len(sent) == 1

    escaped_json_body = json.dumps({"kind": "thought", "text": dense}, ensure_ascii=True)
    assert "\\u00e9" in escaped_json_body
    escaped_text_fragment = json.dumps(dense, ensure_ascii=True)[1:-1][:14]

    bad_bodies = [
        {"kind": "thought", "text": secret},
        {"kind": "thought", "text": "secret-with-\\u00e9-nonascii-012345"},
        {"kind": "thought", "text": secret[5:]},
        escaped_json_body,
        {"kind": "thought", "text": escaped_text_fragment},
    ]
    for body in bad_bodies:
        with pytest.raises(scrub.Leak):
            hub._post("/v1/runs/R1/events", body)
    assert len(sent) == 1


def test_scrubber_requires_full_oauth_token_shape():
    reg_secret = "registered-oauth-secret-value-0123456789"
    sc = scrub.Scrubber([reg_secret])

    bare = "sk-ant-" + "oat"
    short = "sk-ant-" + "oat01-short"
    full = "sk-ant-" + "oat01-" + "B" * 20

    assert sc.hit(bare) is False
    assert sc.hit(bare.encode("utf-8")) is False
    assert sc.hit(short) is False
    assert sc.hit(short.encode("utf-8")) is False
    assert sc.hit(full) is True
    assert sc.hit(("wrap " + full + " end").encode("utf-8")) is True
    assert sc.hit(reg_secret) is True
    assert sc.hit_fragment(reg_secret[5:]) is True


def test_pusher_and_stepmode_require_a_scrubber():
    with pytest.raises(TypeError):
        push_mod.Pusher(None, None, None, None)
    with pytest.raises(ValueError):
        push_mod.Pusher(None, None, None, None, scrubber=None)
    with pytest.raises(TypeError):
        stepmode.StepMode(None, None, None, None, "c", "h", "l", "cr", "sr")
    with pytest.raises(ValueError):
        stepmode.StepMode(None, None, None, None, "c", "h", "l", "cr", "sr", scrubber=None)


def test_scrub_hub_blocks_secret_in_apply_split():
    reg_secret = "apply-split-secret-token-0123456789"
    sc = scrub.Scrubber([reg_secret])
    called = []

    class _Resp:
        headers = {}

        def read(self):
            return b'{"state": "queued", "phase": "run"}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(req, timeout):
        called.append(req.full_url)
        return _Resp()

    hub = scrub.ScrubHub("https://hub.example", "worker-tok", sc, opener=opener)

    hub.apply_split("R1", 1, "box", files=[{"name": "PLAN.md", "text": "clean plan"}])
    assert len(called) == 1

    bad_calls = [
        lambda: hub.apply_split("R1", 1, "box", files=[{"name": "PLAN.md", "text": f"leak {reg_secret}"}]),
        lambda: hub.apply_split("R1", 1, "box", files=[{"name": "PLAN.md", "text": f"frag {reg_secret[4:16]}"}]),
        lambda: hub.apply_split("R1", 1, "box", plan_text=f"plan with {reg_secret}"),
        lambda: hub.apply_split("R1", 1, "box", plan_text=f"plan with {reg_secret[4:16]}"),
    ]
    for fn in bad_calls:
        with pytest.raises(scrub.Leak) as exc_info:
            fn()
        assert reg_secret not in str(exc_info.value)

    assert len(called) == 1


def test_scrub_hub_blocks_secret_in_apply_plan_name_and_spec_path():
    reg_secret = "apply-plan-secret-token-0123456789"
    sc = scrub.Scrubber([reg_secret])
    called = []

    class _Resp:
        headers = {}

        def read(self):
            return b'{"state": "done"}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(req, timeout):
        called.append(req.full_url)
        return _Resp()

    hub = scrub.ScrubHub("https://hub.example", "worker-tok", sc, opener=opener)
    hub.apply_plan("R1", 1, "box", "tier3", "docs/spec.md", [{"name": "PLAN.md", "text": "clean"}])
    assert len(called) == 1

    bad_calls = [
        lambda: hub.apply_plan("R1", 1, "box", "tier3", "docs/spec.md", [{"name": f"{reg_secret}.md", "text": "x"}]),
        lambda: hub.apply_plan("R1", 1, "box", "tier3", f"docs/{reg_secret}.md", [{"name": "PLAN.md", "text": "x"}]),
        lambda: hub.apply_plan("R1", 1, "box", "tier3", "docs/spec.md", [{"name": "PLAN.md", "text": f"leak {reg_secret}"}]),
    ]
    for fn in bad_calls:
        with pytest.raises(scrub.Leak) as exc_info:
            fn()
        assert reg_secret not in str(exc_info.value)
    assert len(called) == 1
