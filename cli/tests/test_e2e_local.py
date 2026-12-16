"""E2E case 1 against `wrangler dev --local` (temp persist dir, local D1 only).

Runs only when TASKHUB_E2E=1. Otherwise the module skips (the one allowed skip).
Owner token: made by tools/bootstrap_owner.py helpers, stored as a hash in the temp local D1, never printed.
"""
import importlib.util
import io
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get("TASKHUB_E2E") != "1", reason="set TASKHUB_E2E=1 to run against wrangler dev --local"),
]

ROOT = Path(__file__).resolve().parent.parent.parent
HUB = ROOT / "hub"
START_LIMIT = 90  # seconds to wait for wrangler dev to answer
CMD_LIMIT = 120   # seconds for one wrangler command


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


th = _load("taskhub_th_e2e_under_test", ROOT / "cli" / "th.py")
boot = _load("taskhub_bootstrap_e2e", ROOT / "tools" / "bootstrap_owner.py")
hc = th.hc


def _npx():
    return shutil.which("npx") or "npx"


def _wrangler(*args, persist):
    return subprocess.run([_npx(), "wrangler", *args, "--persist-to", str(persist)], cwd=HUB,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=CMD_LIMIT)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _kill(proc):
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=30)
        else:
            proc.kill()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        pass


@pytest.fixture(scope="module")
def local_hub(tmp_path_factory):
    persist = tmp_path_factory.mktemp("wrangler-state")
    mig = _wrangler("d1", "migrations", "apply", "taskhub-dev", "--local", persist=persist)
    assert mig.returncode == 0, "local D1 migrations failed"
    token = boot.new_token()
    sql = ("INSERT INTO devices(id, name, scope, token_hash, created) VALUES("
           f"'owner-e2e', 'owner', 'owner', '{boot.token_hash(token)}', 1800000000000)")
    ins = _wrangler("d1", "execute", "taskhub-dev", "--local", "--command", sql, persist=persist)
    assert ins.returncode == 0, "local owner insert failed"
    live = _wrangler("d1", "execute", "taskhub-dev", "--local", "--command",
                     "UPDATE meta SET value = 'live' WHERE \"key\" = 'mode'", persist=persist)  # as tools/hubmode.py
    assert live.returncode == 0, "local mode change failed"
    port = _free_port()
    log = open(persist / "dev.log", "w")
    proc = subprocess.Popen([_npx(), "wrangler", "dev", "--local", "--port", str(port), "--persist-to", str(persist)],
                            cwd=HUB, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + START_LIMIT
        while True:
            if proc.poll() is not None:
                pytest.fail("wrangler dev exited early")
            try:
                req = urllib.request.Request(url + "/v1/tasks?limit=1", headers={"Authorization": "Bearer " + token})
                with urllib.request.urlopen(req, timeout=5) as r:
                    if r.status == 200:
                        break
            except Exception:
                pass
            if time.monotonic() > deadline:
                pytest.fail("wrangler dev did not answer in time")
            time.sleep(1)
        yield url, token
    finally:
        _kill(proc)
        log.close()


def test_offline_add_then_sync_gives_code_and_ls_shows_it(tmp_path, local_hub):
    url, token = local_hub
    ids = iter(f"01E2E{n:021d}" for n in range(1, 1000))
    state = tmp_path / "state"

    def client(base):
        return hc.HubClient(base, token, state_dir=state, now=time.time, id_factory=lambda: next(ids), timeout=10)

    def run(c, *argv):
        out, err = io.StringIO(), io.StringIO()
        return th.main(list(argv), client=c, out=out, err=err), out.getvalue(), err.getvalue()

    assert client(url).sync()["status"] == "ok"  # a cache exists
    offline = client("http://127.0.0.1:1")
    code, out, _ = run(offline, "add", "e2e offline task")
    assert code == 0 and "pending code" in out
    code, out, _ = run(client(url), "sync")
    assert code == 0, out
    code, out, _ = run(client(url), "ls")
    assert code == 0
    line = next((l for l in out.splitlines() if "e2e offline task" in l), None)
    assert line is not None, "ls output: " + repr(out) + " tasks: " + repr(client(url).tasks())
    assert "#" in line and "pending" not in line
