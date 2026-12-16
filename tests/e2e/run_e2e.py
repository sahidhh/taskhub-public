"""End-to-end run path on `wrangler dev --local` .

Usage:
    python -I tests/e2e/run_e2e.py                 run all scenarios (needs node, npx deps in hub/, git, sh)
    python -I tests/e2e/run_e2e.py --check-config  only the production config check (case 3), no wrangler
    python -I tests/e2e/run_e2e.py --keep          keep the temp dir (logs) after the run
Exit code: 0 all pass, 1 a scenario or the config check failed, 2 the environment is not usable.

Not a pytest file (no test_ prefix): tools/check.py does not collect it. See tests/e2e/README.md.
The hub is the real hub code behind a thin entry file in the temp dir that adds POST /__clock (the hub dev
clock, DEV_CLOCK=1, dev only). The workers are real taskworker code in --dev style: the sandbox launcher
runs the commands directly (no sudo) and chown is a no-op. Origin repos are local bare repos.
Tokens are throwaway: made for this run, kept in temp files, never printed.
"""
import argparse
import ctypes
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
HUB = ROOT / "hub"
sys.path.insert(0, str(HERE))

import scenarios  # noqa: E402

WIN = sys.platform == "win32"
WRANGLER_TOML = HUB / "wrangler.toml"
FORBIDDEN_IN_PRODUCTION = ("DEV_CLOCK", "ENABLE_PROBE")


# ---------------------------------------------------------------------------
# case 3: production config check (no wrangler needed)
# ---------------------------------------------------------------------------
def production_sections(text):
    """Return {table header: [lines]} for every table whose name starts with env.production.

    Python 3.10 has no tomllib, so this reads the headers by hand. Comments are dropped.
    """
    sections, current = {}, None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        header = re.match(r"^\[\[?\s*([^\]]+?)\s*\]\]?$", line)
        if header:
            name = header.group(1).replace(" ", "")
            current = name if name == "env.production" or name.startswith("env.production.") else None
            if current is not None:
                sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)
    return sections


def check_production_config(path=WRANGLER_TOML):
    """Assert DEV_CLOCK and ENABLE_PROBE are not set in [env.production] (any sub-table or inline vars)."""
    text = Path(path).read_text(encoding="utf-8")
    sections = production_sections(text)
    assert "env.production" in sections, "no [env.production] section in hub/wrangler.toml"
    for name, lines in sections.items():
        for line in lines:
            for var in FORBIDDEN_IN_PRODUCTION:
                assert var not in line, f"{var} is set in [{name}] of hub/wrangler.toml"
    # A top-level [vars] is not inherited by an env in wrangler, but the rule is the safe side: none there either.
    top = re.split(r"^\[", text, maxsplit=1, flags=re.M)[0]
    assert not re.search(r'^\s*name\s*=\s*"taskhub"\s*$', top, re.M), (
        'top-level name in hub/wrangler.toml must not equal production name "taskhub"'
    )
    for var in FORBIDDEN_IN_PRODUCTION:
        assert var not in top.split("#", 1)[0], f"{var} is set at the top level of hub/wrangler.toml"
    return f"case 3 production config: {', '.join(FORBIDDEN_IN_PRODUCTION)} absent from [env.production] ({len(sections)} tables read)"


def selftest_config_check():
    """The case 3 assertion must fail on a bad file: DEV_CLOCK in a production sub-table, ENABLE_PROBE inline."""
    good = '[vars]\n[env.production]\nname = "x"\n[env.drill.vars]\nDEV_CLOCK = "1"\n'
    bad_table = good + '[env.production.vars]\nDEV_CLOCK = "1"\n'
    bad_inline = good + '[env.production]\nvars = { ENABLE_PROBE = "1" }\n'
    bad_top = 'DEV_CLOCK = "1"\n' + good
    bad_name = 'name = "taskhub"\n' + good
    with tempfile.TemporaryDirectory() as d:
        for label, text, should_pass in (("good", good, True), ("table", bad_table, False),
                                         ("inline", bad_inline, False), ("top", bad_top, False),
                                         ("prod-name", bad_name, False)):
            path = Path(d) / f"{label}.toml"
            path.write_text(text, encoding="utf-8")
            try:
                check_production_config(path)
                passed = True
            except AssertionError:
                passed = False
            assert passed == should_pass, f"config check self-test failed for the {label} sample"
    return "case 3 self-test: the check passes a clean file and fails on 4 bad samples"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _force_rm(func, path, _exc):
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_sh():
    found = shutil.which("sh")
    if found:
        return found
    for cand in (r"C:\Program Files\Git\usr\bin\sh.exe", r"C:\Program Files\Git\bin\sh.exe"):
        if os.path.exists(cand):
            return cand
    return None


def clean_env(extra=None):
    """The child env: this env without the live task folder variable, plus extra."""
    env = {k: v for k, v in os.environ.items() if k != "TASKS_DIR"}
    env.update(extra or {})
    return env


def kill_tree(pid):
    if WIN:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            pass


def descendants(root_pid):
    """PIDs below root_pid (Windows: one CIM query). Used to prove nothing is left behind."""
    if not WIN:
        return []
    ps = "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId | ConvertTo-Json -Compress"
    done = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        rows = json.loads(done.stdout)
    except ValueError:
        return []
    kids = {}
    for row in rows:
        kids.setdefault(row["ParentProcessId"], []).append(row["ProcessId"])
    out, todo = [], [root_pid]
    while todo:
        for kid in kids.get(todo.pop(), []):
            out.append(kid)
            todo.append(kid)
    return out


def pid_alive(pid):
    if WIN:
        done = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in done.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def suspend(pid, on=True):
    """Freeze or thaw a whole process (the worker box 'loses power')."""
    if WIN:
        k32, nt = ctypes.windll.kernel32, ctypes.windll.ntdll
        handle = k32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
        assert handle, "cannot open the worker process"
        try:
            (nt.NtSuspendProcess if on else nt.NtResumeProcess)(handle)
        finally:
            k32.CloseHandle(handle)
    else:
        os.kill(pid, signal.SIGSTOP if on else signal.SIGCONT)


# ---------------------------------------------------------------------------
# the worker process (run as: python -I run_e2e.py --worker <config.json>)
# ---------------------------------------------------------------------------
def worker_main(cfg_path):
    """A taskworker in --dev style: real Worker, StepMode, Pusher and Checks; fake sudo launcher; no chown."""
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    sys.path.insert(0, str(ROOT / "worker"))
    import logging

    import allow as allow_mod
    import checks as checks_mod
    import gitflow
    import hubapi
    import push as push_mod
    import sandbox as sandbox_mod
    import scrub as scrub_mod
    import stepmode
    import taskworker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    sh = cfg["sh"]
    taskworker.BEAT_S, taskworker.TICK_S = 2, 1  # module constants: faster beats for the drill

    class DevSandbox(sandbox_mod.Sandbox):
        """Real env and snapshot code. The launcher runs the command directly (no sudo, no taskrun)."""

        def __init__(self, home_root):
            super().__init__(home_root=home_root, run=lambda *a, **k: None, chown=lambda *a: None)
            self.procs = []

        def start(self, env, clone, cmd, secret=None, **kw):
            if cmd[0] == "/bin/sh" and len(cmd) >= 3 and cmd[2] == stepmode.STATUS_DRAIN_SCRIPT:
                sf = env.get("TASKHUB_STATUS_FILE", "")
                data = b""
                if sf and os.path.isfile(sf) and not os.path.islink(sf):
                    with open(sf, "rb") as fh:
                        data = fh.read(stepmode.STATUS_MAX_BYTES)
                    open(sf, "wb").close()

                class _DrainDone:
                    def __init__(self, out):
                        self.stdout = io.BytesIO(out)

                    def poll(self):
                        return 0

                    def wait(self, timeout=None):
                        return 0

                return _DrainDone(data)
            cmd = [sh if c == "/bin/sh" else c for c in cmd]
            full = clone_env(env)
            if secret is not None:
                full["CLAUDE_CODE_OAUTH_TOKEN"] = secret
            proc = subprocess.Popen(cmd, cwd=clone, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=full)
            self.procs = [p for p in self.procs if p.poll() is None] + [proc]
            return proc

        def terminate(self):
            for p in self.procs:
                if p.poll() is None:
                    p.terminate()

        def kill(self):
            for p in self.procs:
                if p.poll() is None:
                    p.kill()

        def remove_tree(self, path):
            gitflow.rmtree(path) if os.path.lexists(path) else None

    def clone_env(env):
        full = dict(os.environ)
        full.update({k: v for k, v in env.items() if k != "PATH"})  # keep the host PATH (git, python, sh)
        return full

    allow = allow_mod.load(cfg["allow"])
    token = Path(cfg["token_file"]).read_text(encoding="utf-8").strip()
    url, base = cfg["url"], Path(cfg["dir"])
    clone_root, snap_root, bundle_dir = base / "clones", base / "snaps", base / "bundles"
    for d in (clone_root, snap_root, bundle_dir):
        d.mkdir(parents=True, exist_ok=True)
    scrubber = scrub_mod.Scrubber()
    hub = scrub_mod.ScrubHub(url, token, scrubber)
    agent_hub = lambda rtok: scrub_mod.ScrubHub(url, rtok, scrubber)
    sb = DevSandbox(str(base / "home"))
    contract = (ROOT / "cli" / "contract.md").read_text(encoding="utf-8")
    worker = taskworker.Worker(allow, hub, hubapi.OpsNtfy("", ""), dev=True, token_path=cfg["token_file"],
                               sleep=lambda s: time.sleep(min(s, 1)))

    def get_ctx(run_id):
        active = worker.active
        if active is None or active.run_id != run_id:
            raise RuntimeError("no active run")
        return active.ctx

    def bundle_fn(run, n, sha, base_sha):
        """What `taskrun` does in the sandbox: bundle the new commits (the clone branch, minus the base)."""
        out = bundle_dir / f"{run['id']}-{n}.bundle"
        if out.exists():
            out.unlink()
        clone = str(clone_root / run["id"])
        code, _, err = gitflow.default_run(gitflow.git_argv("-C", clone, "bundle", "create", str(out),
                                                            "refs/heads/taskhub", "^" + base_sha),
                                           gitflow.git_env())
        if code != 0:
            raise RuntimeError("git bundle failed: " + err)
        return str(out)

    pusher = push_mod.Pusher(allow, hub, bundle_fn, get_ctx, push_allowed=worker.push_allowed, scrubber=scrubber)
    prepare = pusher.wrap_prepare(lambda ctx: gitflow.prepare_attempt(
        allow, ctx, hub, str(clone_root), sb.user, chown=lambda *a: None))
    handler = stepmode.StepMode(allow, hub, sb, pusher.push_step, contract, url, "http://127.0.0.1:9", str(clone_root),
                                str(snap_root), prepare=prepare, log_dir=str(base / "log"),
                                on_done=worker.run_finished, scrubber=scrubber, agent_hub=agent_hub)
    handler.on_steps_done = checks_mod.Checks(allow, handler, check_root=str(base / "checks"),
                                              chown=lambda *a: None).on_steps_done
    worker.handler = handler
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        worker.stop()
    return 0


# ---------------------------------------------------------------------------
# the harness
# ---------------------------------------------------------------------------
class Harness:
    def __init__(self, keep=False):
        self.keep = keep
        self.tmp = Path(tempfile.mkdtemp(prefix="taskhub-e2e-"))
        self.procs = {}  # name -> Popen
        self.kids = {}  # name -> descendant pids seen while alive
        self.logs = {}
        self.notes = []
        self.owner_token = None
        self.worker_tokens = {}
        self.sh = find_sh()
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.counter = 0
        self.project = "e2e"
        self.oauth_token = "sk-ant-" + "oat01-" + secrets.token_hex(24)
        self.oauth_token_file = self.tmp / "claude-token"
        self.oauth_token_file.write_text(self.oauth_token + "\n", encoding="utf-8")
        os.chmod(self.oauth_token_file, 0o600)

    # -- output
    def note(self, text):
        self.notes.append(text)
        print("  evidence: " + text, flush=True)

    # -- processes
    def spawn(self, name, cmd, cwd=None, env=None):
        log = open(self.tmp / f"{name}.log", "wb")
        self.logs[name] = self.tmp / f"{name}.log"
        kw = {"creationflags": 0x00000200} if WIN else {"start_new_session": True}  # new process group
        proc = subprocess.Popen(cmd, cwd=cwd, env=env or clean_env(), stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, **kw)
        log.close()
        self.procs[name] = proc
        return proc

    def stop(self, name):
        proc = self.procs.pop(name, None)
        if proc is None:
            return
        pids = set(self.kids.get(name, [])) | set(descendants(proc.pid))
        kill_tree(proc.pid)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            pass
        for pid in pids:
            if pid_alive(pid):
                kill_tree(pid)

    def cleanup(self):
        for name in list(self.procs):
            try:
                self.stop(name)
            except Exception as exc:  # keep killing the rest
                print(f"cleanup: {name}: {type(exc).__name__}", file=sys.stderr)
        if not self.keep:
            shutil.rmtree(self.tmp, onerror=_force_rm)  # git object files are read-only on Windows
            shutil.rmtree(self.tmp, ignore_errors=True)
        else:
            print(f"kept {self.tmp}")

    # -- hub bring-up
    def wrangler(self, *args, check=True):
        exe = str(HUB / "node_modules" / ".bin" / ("wrangler.cmd" if WIN else "wrangler"))
        env = clean_env({"CI": "1", "WRANGLER_SEND_METRICS": "false", "NO_COLOR": "1",
                         "WRANGLER_LOG_PATH": str(self.tmp / "wrangler-logs")})
        done = subprocess.run([exe, *args], cwd=HUB, env=env, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=300)
        if check and done.returncode != 0:
            raise RuntimeError(f"wrangler {args[0]} {args[1]} failed ({done.returncode}): {done.stderr[-400:]}")
        return done

    def write_hub_files(self):
        hub_src = (HUB / "src").as_posix()
        entry = (
            f'import hub from "{hub_src}/index";\n'
            f'import {{ setClock }} from "{hub_src}/clock";\n'
            "export default {\n"
            "  async fetch(request: Request, env: any, ctx: any): Promise<Response> {\n"
            "    const url = new URL(request.url);\n"
            '    if (url.pathname === "/__clock" && request.method === "POST") {\n'
            "      const body = (await request.json()) as { ms: number | null };\n"
            "      return Response.json({ ok: setClock(env, body.ms) });\n"
            "    }\n"
            "    return hub.fetch(request, env, ctx);\n"
            "  },\n"
            "  scheduled: hub.scheduled,\n"
            "};\n"
        )
        (self.tmp / "entry.ts").write_text(entry, encoding="utf-8")
        toml = (
            'name = "taskhub-e2e"\n'
            'main = "entry.ts"\n'
            'compatibility_date = "2026-08-22"\n'
            '[vars]\nDEV_CLOCK = "1"\n'
            "[[d1_databases]]\n"
            'binding = "DB"\n'
            'database_name = "taskhub-dev"\n'
            'database_id = "local-e2e"\n'
            f'migrations_dir = "{(HUB / "migrations").as_posix()}"\n'
        )
        self.config = self.tmp / "wrangler.toml"
        self.config.write_text(toml, encoding="utf-8")
        self.state = self.tmp / "state"

    def start_hub(self):
        self.write_hub_files()
        common = ["-c", str(self.config), "--local", "--persist-to", str(self.state)]
        self.wrangler("d1", "migrations", "apply", "taskhub-dev", *common)
        self.wrangler("d1", "execute", "taskhub-dev", *common, "--command",
                      "UPDATE meta SET value = 'live' WHERE \"key\" = 'mode'")
        # Owner token: tools/bootstrap_owner.py (plan D-07), pointed at the temp database.
        sys.path.insert(0, str(ROOT / "tools"))
        import bootstrap_owner

        def run(cmd, **kw):
            return subprocess.run([*cmd, "-c", str(self.config), "--persist-to", str(self.state)],
                                  env=clean_env({"CI": "1", "NO_COLOR": "1",
                                                 "WRANGLER_LOG_PATH": str(self.tmp / "wrangler-logs")}),
                                  encoding="utf-8", errors="replace", **kw)

        out, err = io.StringIO(), io.StringIO()
        code = bootstrap_owner.main(["--env", "dev", "--local"], run=run, out=out, err=err)
        assert code == 0, f"bootstrap_owner failed ({code}): {err.getvalue()[:200]}"
        self.owner_token = out.getvalue().strip().splitlines()[-1]
        (self.tmp / "owner.token").write_text(self.owner_token, encoding="utf-8")
        exe = str(HUB / "node_modules" / ".bin" / ("wrangler.cmd" if WIN else "wrangler"))
        env = clean_env({"CI": "1", "WRANGLER_SEND_METRICS": "false", "NO_COLOR": "1",
                         "WRANGLER_LOG_PATH": str(self.tmp / "wrangler-logs")})
        proc = self.spawn("hub", [exe, "dev", "-c", str(self.config), "--local", "--ip", "127.0.0.1",
                                  "--port", str(self.port), "--inspector-port", str(free_port()),
                                  "--persist-to", str(self.state), "--log-level", "info"], cwd=HUB, env=env)
        deadline = time.time() + 180
        while time.time() < deadline:
            assert proc.poll() is None, "wrangler dev exited: " + self.log_tail("hub")
            try:
                status, body = self.api("GET", "/v1/health")
                if status == 200:
                    break
            except OSError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("wrangler dev did not answer /v1/health in 180 s: " + self.log_tail("hub"))
        assert body.get("mode") == "live", body
        self.kids["hub"] = descendants(proc.pid)

    def log_tail(self, name, n=600):
        try:
            return self.logs[name].read_text(encoding="utf-8", errors="replace")[-n:]
        except OSError:
            return ""

    # -- hub HTTP
    def api(self, method, path, token=None, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw, status = resp.read(), resp.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        try:
            return status, (json.loads(raw) if raw else {})
        except ValueError:
            return status, {"raw": raw[:200].decode("utf-8", "replace")}

    def owner(self, method, path, body=None):
        status, data = self.api(method, path, self.owner_token, body)
        assert status < 300, f"{method} {path} -> {status} {json.dumps(data)[:300]}"
        return data

    def set_clock(self, ms):
        status, data = self.api("POST", "/__clock", None, {"ms": ms})
        assert status == 200 and data.get("ok") is True, f"hub dev clock refused: {status} {data}"

    # -- th CLI
    def write_th_config(self):
        (self.tmp / "th-config.json").write_text(
            json.dumps({"url": self.url, "token_file": str(self.tmp / "owner.token")}), encoding="utf-8")
        (self.tmp / "th-state").mkdir(exist_ok=True)

    def th(self, *args, ok=(0,)):
        env = clean_env({"TH_CONFIG": str(self.tmp / "th-config.json"), "TH_STATE_DIR": str(self.tmp / "th-state")})
        done = subprocess.run([sys.executable, "-I", str(ROOT / "cli" / "th.py"), *args], env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        assert done.returncode in ok, f"th {' '.join(args[:2])} exit {done.returncode}: {(done.stdout + done.stderr)[-400:]}"
        return done.stdout

    # -- git
    def git(self, *args, cwd=None):
        cmd = ["git", "-c", "user.name=e2e", "-c", "user.email=e2e@localhost", *args]
        done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=clean_env(
            {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}))
        assert done.returncode == 0, f"git {args[0]} failed: {done.stderr[-300:]}"
        return done.stdout

    def git_origin(self, *args):
        return self.git("--git-dir=" + str(self.origin), *args)

    def make_repos(self):
        self.origin = self.tmp / "origin.git"
        seed = self.tmp / "seed"
        self.git("init", "--bare", "--quiet", str(self.origin))
        self.git("--git-dir=" + str(self.origin), "symbolic-ref", "HEAD", "refs/heads/main")
        seed.mkdir()
        self.git("init", "--quiet", cwd=seed)
        (seed / "README.md").write_text("e2e seed\n", encoding="utf-8")
        self.git("add", "-A", cwd=seed)
        self.git("commit", "--quiet", "-m", "seed", cwd=seed)
        self.git("push", "--quiet", str(self.origin), "HEAD:refs/heads/main", cwd=seed)

    # -- project, tasks, runs
    def setup_project(self):
        self.mark_dir = self.tmp / "marks"
        self.mark_dir.mkdir()
        self.runner_py = self.tmp / "runner.py"
        self.runner_py.write_text(scenarios.RUNNER_SRC, encoding="utf-8")
        self.th("project", "add", self.project, "E2E project", "--set", f"repo={json.dumps(str(self.origin))}",
                "--set", 'default_runner="fake"',
                "--set", "checks=" + json.dumps({"unit": scenarios.CHECK_CMD}),
                "--set", "limits=" + json.dumps({"runs_per_day": 50}))

    def new_task(self, name, steps, runner="fake"):
        """th add + th set + docs + th delegate + th ready. Return the task id."""
        self.counter += 1
        title = f"{name} {self.counter}"
        out = self.th("add", title)
        code = re.search(r"#?(\d+)", out)
        assert code, f"th add printed no code: {out!r}"
        ref = code.group(1)
        self.th("set", ref, f"project={self.project}", "done_when=the files exist")
        tasks = self.owner("GET", "/v1/tasks?fields=code&limit=500")["tasks"]
        tid = next(t["id"] for t in tasks if t.get("code") == int(ref))
        # `th set checks=...` fails on a list field (client checks `old` as a list and `new` as text): use an op.
        reply = self.owner("POST", "/v1/ops", {"ops": [{
            "op_id": self.new_id(), "kind": "set", "task": tid, "field": "checks", "old": None, "new": '["unit"]',
            "client_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()), "schema": 1}]})
        assert reply["answers"][0]["status"] == "ok", reply
        plan = "# Plan\n" + "".join(f"- S{i} - {s}\n" for i, s in enumerate(steps, 1))
        self.owner("PUT", f"/v1/tasks/{tid}/docs/spec", {"base_rev": 0, "text": "Make the step files."})
        self.owner("PUT", f"/v1/tasks/{tid}/docs/plan", {"base_rev": 0, "text": plan})
        self.th("delegate", ref, "--runner", runner)
        self.th("ready", ref)
        self.refs = getattr(self, "refs", {})
        self.refs[tid] = ref
        return tid

    def new_id(self):
        """A ULID (10 characters of time, 16 random) for an op_id."""
        alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
        n = (int(time.time() * 1000) << 80) | secrets.randbits(80)
        return "".join(alphabet[(n >> (5 * i)) & 31] for i in range(25, -1, -1))

    def start_run(self, tid):
        ref = self.refs[tid]
        out = self.th("run", ref)
        runs = self.owner("GET", "/v1/runs?limit=100")["runs"]
        mine = [r for r in runs if r["task_id"] == tid]
        assert mine, f"th run printed {out!r} but the hub has no run for the task"
        return mine[0]["id"]

    def run(self, run_id):
        data = self.owner("GET", f"/v1/runs/{run_id}")
        run = data.get("run", data)
        run["checkpoints"] = data.get("checkpoints", run.get("checkpoints", []))
        run["events"] = data.get("events", run.get("events", []))
        return run

    def task(self, tid):
        data = self.owner("GET", f"/v1/tasks/{tid}?fields=body")
        return data.get("task", data)

    def wait_run(self, run_id, states, timeout, until=None):
        deadline, last = time.time() + timeout, None
        while time.time() < deadline:
            run = self.run(run_id)
            last = run
            if run["state"] in states and (until is None or until(run)):
                return run
            if run["state"] in ("failed", "cancelled", "rejected", "done") and run["state"] not in states:
                raise AssertionError(f"run ended as {run['state']}: reason {run.get('reason')!r}; "
                                     f"worker logs: {self.log_tail('worker-e2e-a', 800)}")
            time.sleep(1)
        raise AssertionError(f"run did not reach {sorted(states)} in {timeout} s; last state "
                             f"{last and last['state']}, checkpoints {last and last['checkpoints']}; "
                             f"worker logs: {self.log_tail('worker-e2e-a', 800)}")

    # -- workers
    def make_worker_device(self, name):
        data = self.owner("POST", "/v1/devices", {"name": name, "scope": "worker"})
        self.worker_tokens[name] = data["token"]
        (self.tmp / f"{name}.token").write_text(data["token"], encoding="utf-8")

    def worker_token(self, name):
        return self.worker_tokens[name]

    def worker_bare(self, name):
        return self.tmp / f"worker-{name}" / "bare.git"

    def start_worker(self, name):
        if name not in self.worker_tokens:
            self.make_worker_device(name)
        wdir = self.tmp / f"worker-{name}"
        wdir.mkdir(exist_ok=True)
        bare = wdir / "bare.git"
        self.git("init", "--bare", "--quiet", str(bare))
        allow = {
            "worker": name,
            "runners": {
                "fake": {"mode": "step", "timeout_min": 30,
                         "argv": [sys.executable, str(self.runner_py), "{prompt_file}"]},
                "fake-oauth": {"mode": "step", "auth": "oauth-env", "timeout_min": 30,
                               "token_file": str(self.oauth_token_file),
                               "argv": [sys.executable, str(self.runner_py), "{prompt_file}"]},
            },
            "projects": {self.project: {"repo": str(self.origin), "path": str(bare), "ci_checked": "2026-11-14",
                                        "base_branch": "main", "checks": {"unit": scenarios.CHECK_CMD}}},
            "agents": {}, "models": {},
            "ceiling": {"timeout_min": 60, "runs_per_day": 50, "max_diff_lines": 800, "max_fix_rounds": 2,
                        "max_attempts": 3},
        }
        (wdir / "allow.json").write_text(json.dumps(allow), encoding="utf-8")
        cfg = {"allow": str(wdir / "allow.json"), "token_file": str(self.tmp / f"{name}.token"), "url": self.url,
               "dir": str(wdir), "sh": self.sh}
        (wdir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        env = clean_env({"E2E_MARK_DIR": str(self.mark_dir), "E2E_TH": str(ROOT / "cli" / "th.py")})
        proc = self.spawn(f"worker-{name}", [sys.executable, "-I", str(Path(__file__).resolve()), "--worker",
                                             str(wdir / "config.json")], env=env)
        time.sleep(1)
        assert proc.poll() is None, f"worker {name} exited: {self.log_tail('worker-' + name)}"

    def freeze(self, name):
        suspend(self.procs[f"worker-{name}"].pid, True)

    def thaw(self, name):
        suspend(self.procs[f"worker-{name}"].pid, False)

    def wait_log(self, name, text, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if text in self.log_tail("worker-" + name, 200000):
                return
            time.sleep(0.5)
        raise AssertionError(f"worker {name} log has no {text!r} after {timeout} s: {self.log_tail('worker-' + name, 600)}")


def run_all(keep=False):
    print(selftest_config_check())
    print(check_production_config())
    if not find_sh():
        print("e2e: no `sh` on PATH (Git for Windows usr/bin or a POSIX shell is needed)", file=sys.stderr)
        return 2
    for tool in ("git", "node"):
        if not shutil.which(tool):
            print(f"e2e: {tool} not found on PATH", file=sys.stderr)
            return 2
    if not (HUB / "node_modules" / ".bin").is_dir():
        print("e2e: hub/node_modules is missing; run `npm ci` in hub/", file=sys.stderr)
        return 2
    h = Harness(keep=keep)
    failures = []
    started = time.time()
    try:
        print(f"e2e: temp dir {h.tmp}")
        h.make_repos()
        h.start_hub()
        h.write_th_config()
        h.setup_project()
        h.start_worker("e2e-a")
        print(f"e2e: hub up on port {h.port}, worker e2e-a up ({time.time() - started:.0f} s)", flush=True)
        for label, fn in scenarios.SCENARIOS:
            t0 = time.time()
            try:
                fn(h)
                print(f"PASS {label} ({time.time() - t0:.0f} s)", flush=True)
            except Exception as exc:
                failures.append(label)
                print(f"FAIL {label}: {type(exc).__name__}: {exc}", flush=True)
                break  # later scenarios depend on a clean worker and hub
        print("e2e: " + ("FAILED: " + ", ".join(failures) if failures else
                         f"all {len(scenarios.SCENARIOS)} scenarios passed in {time.time() - started:.0f} s"))
    except Exception as exc:
        failures.append("setup")
        print(f"FAIL setup: {type(exc).__name__}: {exc}", flush=True)
    finally:
        h.cleanup()
    return 1 if failures else 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--check-config", action="store_true", help="only the production config check (case 3)")
    p.add_argument("--worker", metavar="CONFIG", help="internal: run one worker process")
    p.add_argument("--keep", action="store_true", help="keep the temp dir")
    args = p.parse_args(argv)
    os.environ.pop("TASKS_DIR", None)  # never touch the live task folder
    if args.worker:
        return worker_main(args.worker)
    if args.check_config:
        try:
            print(selftest_config_check())
            print(check_production_config())
        except AssertionError as exc:
            print(f"FAIL {exc}")
            return 1
        return 0
    try:
        return run_all(keep=args.keep)
    except KeyboardInterrupt:
        return 1


if __name__ == "__main__":
    sys.exit(main())
