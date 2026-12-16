"""E2E scenarios for the run path. Each scenario takes the harness `h` from run_e2e.py.

Not a pytest file (no test_ prefix), so tools/check.py does not collect it.
A scenario raises AssertionError with a message when a hub row or a git ref is wrong.
Evidence lines go through h.note(...) and end up in the run output.
"""
import json
import time

ANSWER = "E2E-ANSWER-42"

# The fake runner. The worker starts it as: python runner.py <prompt_file>.
# The mode is the first word of the step title: ok, fail, ask, dies, leakout, leakfile, leaksay, clean.
#   ok        write s<n>.txt, exit 0
#   fail      print boom-output, exit 3
#   ask       without the answer in the prompt: `th run ask` then exit 0; with it: write s<n>.txt, exit 0
#   dies      first run of the step (no marker): sleep 8 s, write "from A", exit 0; later runs: write "from B"
#   leakout   print the env token, exit 1
#   leakfile  write the env token to s<n>.txt, exit 0
#   leaksay   call `th run say` with the env token, write s<n>.txt, exit 0
#   clean     call `th run say` in status-file mode, write s<n>.txt and s3.txt, exit 0
RUNNER_SRC = r'''
import os
import re
import subprocess
import sys
import time

prompt = open(sys.argv[1], encoding="utf-8").read()
found = re.search(r"Do only step S(\d+): (\S+)", prompt)
n, word = found.group(1), found.group(2)


def write(text):
    with open("s%s.txt" % n, "w", encoding="utf-8") as fh:
        fh.write(text)


if word == "ok":
    write("done\n")
    print("step %s done" % n)
    sys.exit(0)
if word == "fail":
    print("boom-output " + "x" * 200 + " END-OF-OUTPUT")
    sys.exit(3)
if word == "ask":
    if "@ANSWER@" in prompt:
        write("answered\n")
        sys.exit(0)
    done = subprocess.run([sys.executable, os.environ["E2E_TH"], "run", "ask", "Which name do you want?"], env=dict(os.environ))
    sys.exit(done.returncode)
if word == "dies":
    marker = os.path.join(os.environ["E2E_MARK_DIR"], "%s-%s" % (os.environ["TASKHUB_RUN_ID"], n))
    if not os.path.exists(marker):
        open(marker, "w").close()
        time.sleep(8)
        write("from A\n")
    else:
        write("from B\n")
    sys.exit(0)
if word == "leakout":
    print("leaked: " + os.environ["CLAUDE_CODE_OAUTH_TOKEN"])
    sys.exit(1)
if word == "leakfile":
    write(os.environ["CLAUDE_CODE_OAUTH_TOKEN"] + "\n")
    sys.exit(0)
if word == "leaksay":
    subprocess.run([sys.executable, os.environ["E2E_TH"], "run", "say", os.environ["CLAUDE_CODE_OAUTH_TOKEN"]],
                   env=dict(os.environ), check=True)
    write("done\n")
    sys.exit(0)
if word == "clean":
    subprocess.run([sys.executable, os.environ["E2E_TH"], "run", "say", "clean status thought"],
                   env=dict(os.environ), check=True)
    write("done\n")
    with open("s3.txt", "w", encoding="utf-8") as fh:
        fh.write("done\n")
    sys.exit(0)
sys.exit(9)
'''.replace("@ANSWER@", ANSWER)

CHECK_CMD = "test -f s1.txt && test -f s3.txt"


def _commits(h, branch):
    """(sha, subject) of the commits of the origin branch above main, oldest first."""
    out = h.git_origin("log", "--reverse", "--format=%H %s", f"main..{branch}")
    return [tuple(line.split(" ", 1)) for line in out.splitlines() if line.strip()]


def _cps(run):
    return {c["n"]: c for c in run["checkpoints"]}


def _events(run, kind):
    return [e for e in run["events"] if e["kind"] == kind]


def happy(h):
    """Plan 3 steps, ok each. Review, then accept closes the task."""
    task = h.new_task("Happy path", ["ok add file one", "ok add file two", "ok add file three"])
    run_id = h.start_run(task)
    run = h.wait_run(run_id, {"review"}, 180)
    assert run["epoch"] == 1 and run["attempt"] == 1, f"first claim only: epoch {run['epoch']} attempt {run['attempt']}"
    assert run["worker"] == "e2e-a", run["worker"]
    cps = _cps(run)
    assert sorted(cps) == [1, 2, 3] and all(c["state"] == "completed" and c["commit"] for c in cps.values()), cps
    branch = run["branch"]
    commits = _commits(h, branch)
    assert [sha for sha, _ in commits] == [cps[i]["commit"] for i in (1, 2, 3)], (commits, cps)
    assert [s.split(":")[0] for _, s in commits] == ["S1", "S2", "S3"], commits
    for name in ("s1.txt", "s2.txt", "s3.txt"):
        assert h.git_origin("show", f"{branch}:{name}").strip() == "done", name
    assert "[checks] 1/1 passed" in (run["log_tail"] or ""), run["log_tail"]
    assert run["fix_rounds"] == 0, run["fix_rounds"]
    t = h.task(task)
    assert t["column"] == "review", t["column"]
    h.th("accept", run_id)
    run = h.run(run_id)
    t = h.task(task)
    assert run["state"] == "done", run["state"]
    assert t["column"] == "done" and t["status"] == "done" and t["completed_on"], (t["column"], t["status"])
    h.note(f"happy: run {run_id[-6:]} review then done, 3 commits on {branch}, task closed")


def ask(h):
    """Step 2 asks. needs-input, answer, resume from the S1 checkpoint commit, finish."""
    task = h.new_task("Ask and answer", ["ok add file one", "ask which name", "ok add file three"])
    run_id = h.start_run(task)
    run = h.wait_run(run_id, {"needs-input"}, 180)
    cps = _cps(run)
    assert cps[1]["state"] == "completed" and cps[1]["commit"], cps[1]
    assert cps[2]["state"] == "pending" and cps[2]["commit"] is None, cps[2]
    assert cps[3]["state"] == "pending", cps[3]
    assert _events(run, "question"), "no question event"
    s1_commit, epoch1 = cps[1]["commit"], run["epoch"]
    branch = run["branch"]
    assert [sha for sha, _ in _commits(h, branch)] == [s1_commit], "only S1 is pushed before the answer"
    h.th("answer", run_id, ANSWER)
    run = h.wait_run(run_id, {"review"}, 180)
    cps = _cps(run)
    assert run["attempt"] == 2 and run["epoch"] == epoch1 + 1, (run["attempt"], run["epoch"])
    assert run["lost"] == 0, run["lost"]
    assert all(c["state"] == "completed" and c["commit"] for c in cps.values()), cps
    assert cps[1]["commit"] == s1_commit and cps[1]["epoch"] == epoch1, "S1 is not redone"
    commits = _commits(h, branch)
    assert [sha for sha, _ in commits] == [cps[i]["commit"] for i in (1, 2, 3)], commits
    assert h.git_origin("show", f"{branch}:s2.txt").strip() == "answered", "S2 used the answer"
    h.th("accept", run_id)
    assert h.run(run_id)["state"] == "done"
    h.note(f"ask: needs-input at S2, answered, resumed at epoch {run['epoch']} from {s1_commit[:8]}, 3 commits")


def fail(h):
    """Step 2 fails. The run fails with the output tail and the task goes back to Plan."""
    task = h.new_task("Fail at step two", ["ok add file one", "fail break here", "ok add file three"])
    run_id = h.start_run(task)
    run = h.wait_run(run_id, {"failed"}, 180)
    cps = _cps(run)
    assert cps[1]["state"] == "completed" and cps[2]["state"] == "failed" and cps[3]["state"] == "pending", cps
    assert "boom-output" in (run["reason"] or ""), run["reason"]
    t = h.task(task)
    assert t["column"] == "plan", t["column"]
    assert "boom-output" in (t.get("body") or ""), "the failure reason is a note on the task"
    assert run["epoch"] == 1 and run["attempt"] == 1, "a step failure is not retried"
    h.note(f"fail: run {run_id[-6:]} failed at S2 (reason has the output tail), task back in plan")


def drill(h):
    """Worker A is frozen in S3 and its lease ends. Worker B resumes at S3. A wakes: its beat gets 409."""
    task = h.new_task("Failure drill", ["ok add file one", "ok add file two", "dies add file three"])
    run_id = h.start_run(task)
    # A claims, pushes S1 and S2, then S3 is working under epoch 1.
    h.wait_run(run_id, {"running"}, 120, until=lambda r: any(
        c["n"] == 3 and c["state"] == "working" for c in r["checkpoints"]))
    run = h.run(run_id)
    cps = _cps(run)
    assert run["worker"] == "e2e-a" and run["epoch"] == 1, (run["worker"], run["epoch"])
    s1, s2 = cps[1]["commit"], cps[2]["commit"]
    assert s1 and s2 and cps[1]["epoch"] == 1 and cps[2]["epoch"] == 1, cps
    a_token = h.worker_token("e2e-a")
    h.freeze("e2e-a")  # the box loses power: the worker and its beats stop
    # Make the lease end: the hub dev clock (DEV_CLOCK=1) moves 10 minutes ahead.
    h.set_clock(time.time() * 1000 + 600_000)
    h.start_worker("e2e-b")
    run = h.wait_run(run_id, {"review"}, 240)
    h.set_clock(None)
    assert run["worker"] == "e2e-b" and run["epoch"] == 2 and run["attempt"] == 2 and run["lost"] == 1, \
        (run["worker"], run["epoch"], run["attempt"], run["lost"])
    cps = _cps(run)
    assert all(c["state"] == "completed" and c["commit"] for c in cps.values()), cps
    assert (cps[1]["commit"], cps[2]["commit"]) == (s1, s2), "B did not redo S1 or S2"
    assert cps[1]["epoch"] == 1 and cps[2]["epoch"] == 1 and cps[3]["epoch"] == 2, \
        [(c["n"], c["epoch"]) for c in cps.values()]
    branch = run["branch"]
    commits = _commits(h, branch)
    assert [sha for sha, _ in commits] == [s1, s2, cps[3]["commit"]], (commits, s1, s2, cps[3])
    assert [s.split(":")[0] for _, s in commits] == ["S1", "S2", "S3"], commits
    tip = h.git_origin("rev-parse", f"refs/heads/{branch}").strip()
    assert tip == cps[3]["commit"], "branch tip is the S3 commit of B"
    assert h.git_origin("show", f"{branch}:s1.txt").strip() == "done"
    assert h.git_origin("show", f"{branch}:s2.txt").strip() == "done"
    assert h.git_origin("show", f"{branch}:s3.txt").strip() == "from B", "S3 content comes from B, not A"
    assert any("worker lost" in (e["text"] or "") or "lease expired" in (e["text"] or "")
               for e in _events(run, "state")), [e["text"] for e in _events(run, "state")]
    # A's late beat, sent as A with its own token and epoch 1.
    status, body = h.api("POST", f"/v1/runs/{run_id}/beat", a_token, {"epoch": 1, "worker": "e2e-a"})
    assert status == 409 and body.get("error") == "stale_epoch", (status, body)
    h.note(f"drill: A's beat with epoch 1 got {status} {body.get('error')}")
    # A wakes up. Its runner already finished S3. Its own beat gets 409, so it must not commit or push.
    h.thaw("e2e-a")
    h.wait_log("e2e-a", "stale epoch", 60)
    time.sleep(2)
    after = h.run(run_id)
    assert after["state"] == "review" and after["worker"] == "e2e-b" and after["epoch"] == 2, \
        (after["state"], after["worker"], after["epoch"])
    assert _cps(after)[3]["commit"] == cps[3]["commit"] and _cps(after)[3]["epoch"] == 2, "A wrote no checkpoint"
    assert h.git_origin("rev-parse", f"refs/heads/{branch}").strip() == tip, "A pushed nothing"
    assert [sha for sha, _ in _commits(h, branch)] == [s1, s2, cps[3]["commit"]], "branch has exactly S1, S2, S3"
    h.note(f"drill: branch {branch} = S1 {s1[:8]} (A), S2 {s2[:8]} (A), S3 {cps[3]['commit'][:8]} (B); "
           f"A woke, got stale_epoch, pushed nothing; lost=1 attempt=2 epoch=2")


def no_leak(h):
    """fake-oauth runs leakout, leakfile, leaksay fail without leaking the token; clean reaches review."""
    prefix = "sk-ant-" + "oat"
    for word in ("leakout", "leakfile", "leaksay"):
        task = h.new_task(f"Leak {word}", [f"{word} step"], runner="fake-oauth")
        run_id = h.start_run(task)
        run = h.wait_run(run_id, {"failed"}, 180)
        assert run["reason"] == "credential pattern in run output; nothing was pushed", run["reason"]
        raw_json = json.dumps(h.owner("GET", f"/v1/runs/{run_id}"))
        assert h.oauth_token not in raw_json, f"oauth token leaked into hub JSON for {word}"
        assert prefix not in raw_json, f"credential prefix leaked into hub JSON for {word}"
        git_log = h.git_origin("log", "--all", "-p")
        assert h.oauth_token not in git_log, f"oauth token leaked into origin git log for {word}"
        assert prefix not in git_log, f"credential prefix leaked into origin git log for {word}"
        for wname in ("e2e-a", "e2e-b"):
            bare = h.worker_bare(wname)
            if bare.exists():
                refs = h.git("--git-dir=" + str(bare), "for-each-ref", f"refs/taskhub/{run_id}")
                assert refs.strip() == "", f"worker {wname} bare repo still has refs for {word}: {refs!r}"
    task = h.new_task("Clean oauth", ["clean step"], runner="fake-oauth")
    run_id = h.start_run(task)
    run = h.wait_run(run_id, {"review"}, 180)
    thoughts = _events(run, "thought")
    assert len(thoughts) == 1 and thoughts[0]["text"] == "clean status thought", thoughts
    raw_json = json.dumps(h.owner("GET", f"/v1/runs/{run_id}"))
    assert h.oauth_token not in raw_json, "oauth token appeared in clean run hub JSON"
    h.note(f"no_leak: leakout/leakfile/leaksay blocked cleanly with 0 hub/git leaks; clean run {run_id[-6:]} got thought event")


SCENARIOS = [("happy path, review, accept", happy), ("ask, needs-input, answer, resume", ask),
             ("fail, back to Plan", fail), ("worker death, resume, stale epoch", drill),
             ("oauth-env no leak and status file", no_leak)]
