# End-to-end run path

Run the whole agent run path on `wrangler dev --local`: two workers, a fake runner, local bare git repos, the `th` CLI.

```bash
python -I tests/e2e/run_e2e.py            # all scenarios, about 2 to 3 minutes
python -I tests/e2e/run_e2e.py --check-config              # case 3 only, no wrangler
python -I tests/e2e/run_e2e.py --keep                      # keep the temp dir and the logs
```

Exit code: 0 pass, 1 a scenario or the config check failed, 2 the environment is not usable.
`run_e2e.py` and `scenarios.py` have no `test_` prefix, so `tools/check.py` (pytest) does not collect them.

## Needs

- Node and `hub/node_modules` (`npm ci` in `hub/`), git, a POSIX `sh` on PATH (Git for Windows has one in `usr/bin`).
- Python 3.10 or newer. No other package.
- Works on Windows 11 (Git Bash or PowerShell) and Linux. The run never touches a remote D1, Cloudflare, or any live task folder.

## What the runner does

1. Makes a temp dir with a local bare `origin.git` (one commit on `main`).
2. Writes `entry.ts` and `wrangler.toml` in the temp dir. The entry file wraps `hub/src/index.ts` and adds
   `POST /__clock {ms}`, which calls the hub dev clock (`setClock`). `DEV_CLOCK = "1"` is set only in this temp config.
3. Applies the migrations to a local D1 in a temp persist dir, sets `meta.mode = live`, and makes the owner token with
   `tools/bootstrap_owner.py` (pointed at the temp database). Then `wrangler dev --local` starts on a free port.
4. Makes the project with `th project add`, and each task with `th add`, `th set`, docs (HTTP), `th delegate`, `th ready`, `th run`.
5. Starts worker `e2e-a` (a second process of `run_e2e.py --worker`). It is the real `Worker`, `StepMode`, `Pusher` and `Checks`,
   with a launcher that runs commands directly (no sudo, no `taskrun`) and no chown.
6. Runs the scenarios in order. Each one asserts hub rows (`GET /v1/runs/:id`, `GET /v1/tasks/:id`) and git refs in `origin.git`.
7. Kills every child process tree at the end, also on failure or Ctrl-C, and removes the temp dir.

Tokens are made for the run, kept in temp files, and never printed.

## Scenarios

| # | Name | Proves |
|---|---|---|
| 1 | happy path | 3 steps, 3 commits on `impl/...`, check `unit` passes (`[checks] 1/1 passed`), run `review`, `th accept` gives run `done`, task column `done` |
| 2 | ask | S2 asks (`th run ask` with the run token), run `needs-input`, only S1 pushed, `th answer`, new claim (epoch 2) resumes from the S1 commit, S1 is not redone, review |
| 3 | fail | S2 exits 3, run `failed` with the output tail, S2 checkpoint `failed`, task back in `plan` with a note |
| 4 | drill | worker A is frozen in S3 (process suspend), the hub dev clock moves 10 min, worker B starts, claim requeues (lost 1, attempt 2, epoch 2), B redoes S3 only; branch tip has S1, S2 (epoch 1, A) and S3 (epoch 2, B, content "from B"); a beat as A with epoch 1 gets `409 stale_epoch`; A wakes, its own beat gets `stale_epoch`, and it writes no checkpoint and pushes nothing |
| 5 | no_leak | `fake-oauth` runner with `leakout`, `leakfile`, `leaksay`, and `clean`: every leak attempt fails with the fixed reason and puts no token in the hub JSON, origin git history, or worker bare refs; `clean` reaches `review` with one status-file `thought` event |

Acceptance criteria: case 1 = scenarios 1 to 4 in one run. case 2 = scenario 4. case 3 = `check_production_config()` in
`run_e2e.py`: `DEV_CLOCK` and `ENABLE_PROBE` are absent from every `[env.production*]` table and from the top level of
`hub/wrangler.toml`. It runs first in every run, and alone with `--check-config`. `selftest_config_check()` proves it fails on bad files.

## Fake runner

`scenarios.RUNNER_SRC` is written to the temp dir as `runner.py`. The first word of the step title picks the mode:
`ok` (write `s<n>.txt`), `fail` (exit 3), `ask` (call `th run ask`, or work when the answer is in the prompt), `dies` (first run sleeps 8 s, later runs work), `leakout` (print the OAuth token, exit 1), `leakfile` (write the OAuth token to `s<n>.txt`), `leaksay` (call `th run say` with the OAuth token), `clean` (call `th run say` in status-file mode and write `s<n>.txt` and `s3.txt`).

## Known shims (see the handoff)

- `worker/sandbox.py` now sets `TASKHUB_RUN`, `TASKHUB_EPOCH`, and `TASKHUB_TOKEN` in `child_env` directly (`E2EStepMode` shim removed in Plan A+).
- The hub has no HTTP route for the dev clock, so the temp entry file adds one. No hub file changes.
- `th set` cannot set `checks` (list field), so the runner sends a `set` op to `POST /v1/ops`.
- Worker beat and tick are lowered to 2 s and 1 s (module constants in `taskworker.py`), and the poll sleep is capped at 1 s.
- `DevSandbox.start` injects `CLAUDE_CODE_OAUTH_TOKEN` directly into the child env when `secret` is given (no `sudo` or `/bin/sh` stdin pipe on Windows).
- Not covered here (left to a run on the Linux host): real sudo launch, `taskrun`, chown, nft egress, the LLM forwarder, deploy keys.
