# Architecture

This page explains how taskhub works. It is for people who run, change or review the system.
Each claim comes from the code. A claim that the code does not show carries the word "unverified".

## 1. The three layers

| Layer | What it is | Holds | If it is down |
|---|---|---|---|
| Clients | The `th` CLI, the terminal board, the Android app | A read cache and an outbox of offline changes | Only that client stops |
| Hub | One Cloudflare Worker (HTTP API `/v1`) and one D1 database | All data: tasks, docs, runs, events, change log, devices | Clients work from their cache. Runs wait. Nothing is lost |
| Workers | The `taskworker` daemon on a Linux host | Nothing that lasts. Run state lives in the hub. Code lives in git | The lease ends and another worker resumes the run |

Side systems:

- A git remote for each project. The worker pushes one branch per run.
- Two ntfy topics. `tasks` is for you (needs input, review ready, failed). `taskhub-ops` is quiet (worker lost, budget, errors).
- An export git repo. A nightly job writes one folder per task.

Rule: only the hub writes data. A client never changes data that another client reads, except through the hub API.

```mermaid
flowchart TB
  subgraph Clients
    CLI["th CLI<br/>cache + outbox"]
    TUI["Terminal board"]
    APP["Android app<br/>cache + outbox"]
  end
  subgraph Hub["Hub: Cloudflare Worker + D1"]
    API["/v1 API"]
    CRON["5-minute cron"]
    DB[("D1")]
    API --- DB
    CRON --- DB
  end
  subgraph Host["Worker host"]
    W["taskworker"]
    SB["sandbox user taskrun"]
    W --> SB
  end
  CLI --> API
  TUI --> API
  APP --> API
  W -->|claim, beat, checkpoint, finish| API
  SB -->|run token: say, ask| API
  W -->|push impl/* branch| GIT[("Git remote")]
  EXP["Nightly export"] -->|GET /v1/export| API
  EXP --> XR[("Export repo")]
```

## 2. Data model

The migrations in `hub/migrations/` create these tables.

| Table | What it holds |
|---|---|
| `tasks` | One row per task. Name, status, section, priority, due, project, body, and the fields for delegation (runner, agent, model, column, `run_at`, `blocked_by`, `checks`, `spec_branch`, `spec_path`) |
| `code_counter` | The next task number. The hub assigns the number (shown as `#NNN`) |
| `task_docs` | Docs of a task: `spec`, `plan`, `attach:<name>`, and the files of a plan bundle. Each has its own `rev` |
| `plan_bundles` | The header row of a plan bundle |
| `sections` | Groups for plain tasks. Label, icon, color, order |
| `projects` | A project: git `repo`, default runner, per-runner defaults, named `checks`, `limits`, `auto_accept` |
| `columns` | The pipeline stages (idea, spec, plan, ready, run, review, done) |
| `runs` | One row per run: state, epoch, lease, worker, branch, snapshot of the inputs |
| `checkpoints` | The steps of a run. One row per step, key `(run_id, n)` |
| `run_events` | Progress lines, questions, answers, errors, state changes |
| `changes` | The change log. One row per changed field, with old and new value and the actor |
| `outbox_receipts` | The answer to each operation id, so a resend gets the same answer |
| `devices` | Tokens. The hub stores only a SHA-256 hash, with scope, last use and revoke time |
| `errors` | The error feed. Cron removes rows after 30 days |
| `counters` | Per-day counts: requests, unauthorized calls, runs |
| `meta` | Schema version, hub mode (`shadow` or `live`), export markers |

The `suggestions` routes exist in `hub/src/scopes.ts`, but no migration creates a suggestions table. This is unverified: read `hub/src/routes/` before you rely on them.

### Task fields and who may write them

- `section`, `priority` and `due` change through a `set` operation. They also work offline.
- `name`, `status`, `project`, `delegate`, `runner`, `agent` and other fields change through `set` operations. They need the network.
- `model` is owner-only in the design notes. This is unverified in code.
- The body changes through `PUT /v1/tasks/:id/body` with the current `base_rev`. A stale `base_rev` gets `409` and the current text. The hub never merges text.
- A note appends through `POST /v1/tasks/:id/notes`. Notes never conflict.
- Docs change through `PUT /v1/tasks/:id/docs/:kind` with the current doc `rev`.
- The hub alone sets `code`, `rev`, `updated`, `body_rev` and `completed_on`.
- A `set` on a field that is not writable gets `rejected:invalid_field`.

Limits (from `schema/limits.json`): a body or doc is at most 65,536 bytes. A note is at most 8,192 bytes. One request carries at most 40 operations.

### The change log

Every change writes rows to `changes`. A row has the entity, the field, the old and new value and the actor.
The actor is the device id when a device caused the change. The actor is `hub:<event>` when the hub did it alone.
Clients read the log with `GET /v1/changes?since=<seq>`. This is how the clients stay in step.

### Delete and restore

- `DELETE /v1/tasks/:id` is a soft delete. Only the owner scope may call it.
- A restore (`POST /v1/tasks/:id/restore`) is open to owner, device and web scopes.
- The cron job removes a task 30 days after the delete. It also clears the old and new values in that task's change rows.

## 3. Auth: tokens and scopes

A token is 32 random bytes in base64url. The hub shows it once. The hub stores only the SHA-256 hash.
A request sends `Authorization: Bearer <token>`.

| Scope | Who uses it | What it can do |
|---|---|---|
| `owner` | You | Everything. Only this scope manages devices, projects, sections, columns, plan bundles and deletes |
| `device` | Phone, CLI, board | Read tasks. Write tasks, notes, docs. Start, cancel, accept and reject runs |
| `web` | A web client | The same routes as `device` |
| `worker` | A worker daemon | Claim runs. Beat, checkpoint, finish. Add notes |
| `run` | One agent process | Post events for its own run. Nothing else |
| `service:<name>` | Helper jobs | Fixed routes per name (see below) |

Service tokens:

- `service:export` reads `GET /v1/export`.
- `service:import` calls `POST /v1/import`.
- `service:freeze` sends `set` operations and posts `freeze_*` errors.
- `service:enrich` posts suggestions.
- Any other name can list tasks and read the change feed.
- A service token other than `freeze`, `import` and `export` never sees private tasks, task bodies or doc text.

The full route table is in [api.md](api.md).

### The run token

At each claim the hub makes a new `run` token for that run and that epoch.
The token is valid only while the run is `running` and holds that token hash.
The token stops working when the run finishes, asks a question, is released, or starts a new epoch.
The worker passes only this token into the sandbox.

### Rotate and revoke

- `POST /v1/devices/:id/rotate` makes a new token. The old token works for 24 more hours.
- The body `{"immediate": true}` ends the old token at once.
- `DELETE /v1/devices/:id` revokes a device. The next call from it gets `401`.
- A device can revoke itself with `DELETE /v1/devices/self`.
- The hub writes `last_seen` at most once an hour.
- `th device ls` marks a device "unused" after 60 days without use.

### Hub mode

A hub is in `shadow` or `live` mode. The value sits in `meta`. A missing value counts as `shadow`.
In `shadow` mode every write route returns `403 read_only`, except `POST /v1/import`.
In `live` mode `POST /v1/import` returns `403 read_only`.
Shadow mode lets you fill a new hub from another source and compare it before you switch. Use `tools/hubmode.py` to switch.

## 4. The pipeline and the run lifecycle

A delegated task moves through columns:

`idea` -> `spec` -> `plan` -> `ready` -> `run` -> `review` -> `done`

- You move a task among idea, spec, plan and ready with `POST /v1/tasks/:id/column`.
- Starting a run moves the task to `run`. The ready check runs first.
- A run result moves the task on: to `review`, `done`, or back to `plan`.
- If you moved the task by hand while the run was active, your move wins.

### The ready check

`th ready <task>` and the run start both run the check. A failed check returns `422 not_ready` with every reason.
The reason codes in `hub/src/logic/ready.ts` are:

`not_delegated`, `no_project`, `project_missing`, `no_repo`, `bad_runner`, `bad_agent`, `bad_model`, `no_done_when`, `no_spec`, `no_plan`, `plan_invalid`, `plan_conflict`, `too_many_steps`, `too_large`, `unknown_check`, `unknown_blocker`, `key_like`, `private`.

In plain words: the task must be delegated, in a project with a repo, with a done-when line, a spec and a plan of at most 12 steps.
The text must not look like a key. A private task never runs. A task never holds a shell command. It names checks that its project defines.

### Run states

| State | Meaning |
|---|---|
| `queued` | Waits for `run_at`, a blocker, a cap or a free worker |
| `running` | A worker holds the lease |
| `needs-input` | The agent asked a question. No lease, no token. Only you can continue |
| `review` | The output waits for you |
| `done` | Accepted |
| `rejected` | You said no in review |
| `failed` | The system gave up (error, timeout, lease lost three times) |
| `cancelled` | Cancelled by you or by a task delete |

```mermaid
stateDiagram-v2
  [*] --> queued: start (ready check passes)
  queued --> running: claim (epoch + 1)
  running --> running: beat (lease + 5 min)
  running --> queued: release
  running --> queued: lease expired (lost + 1)
  running --> failed: lease expired at max attempts
  running --> failed: timeout
  running --> needs_input: agent asks
  needs_input --> queued: you answer
  running --> review: finish (review)
  running --> failed: finish (failed)
  running --> done: auto accept (project setting)
  review --> done: accept
  review --> rejected: reject (reason needed)
  review --> queued: resume or merge or split
  failed --> queued: resume or merge or split
  queued --> cancelled: cancel
  running --> cancelled: cancel
  needs_input --> cancelled: cancel
  review --> cancelled: cancel
```

The state table is in `hub/src/logic/states.ts`.

### Sequence: one run

```mermaid
sequenceDiagram
  participant U as You
  participant H as Hub
  participant W as Worker
  participant G as Git remote
  U->>H: POST /v1/tasks/:id/runs
  H-->>U: run queued
  W->>H: POST /v1/claim
  H-->>W: run, epoch, run token
  W->>G: clone, then work in the sandbox
  loop every 60 s
    W->>H: POST /v1/runs/:id/beat {epoch}
    H-->>W: {state}
  end
  W->>H: POST /v1/runs/:id/checkpoint {epoch, n, state, commit}
  W->>G: push impl/ branch
  W->>H: POST /v1/runs/:id/finish {epoch, result}
  H-->>U: run in review
  U->>H: POST /v1/runs/:id/accept
```

### Claim

- The worker sends the projects, runners, agents and models that its local allowlist permits.
- The hub requeues expired leases first. Then one conditional `UPDATE` takes the oldest queued run that fits.
- With no run to give, the hub answers `200 {run: null, reason}`. The reason is `none` or `cap_reached`.
- The claim adds 1 to `epoch` and 1 to `attempt`. It makes a new run token.
- A run is claimable only when `run_at` has passed and every `blocked_by` task is `done`.
- A worker that released a run cannot claim it again until you call `POST /v1/runs/:id/retry`.
- Daily cap: at most 10 first claims per UTC day in total (`GLOBAL_DAILY_CAP` in `hub/src/sql/claim.ts`). A project may set a lower `runs_per_day`. A resume does not count.

### Lease and beat

- The lease lasts 5 minutes (300,000 ms) from the last good beat.
- A worker beats every 60 seconds (`BEAT_S` in `worker/taskworker.py`).
- A beat for a run that is not `running` returns the state. The worker stops the runner when the state is not `running`.
- The cron job (every 5 minutes) requeues runs with an expired lease and adds 1 to `lost`.
- At `max_attempts` (default 3) the run fails with "lease expired".
- The hub checks the timeout before it requeues. A run past `timeout_min` goes to `failed`, not back to the queue.

### Epoch fence

The epoch goes up on every claim. Every worker write carries the epoch.
The write is one conditional statement that matches the run id, the epoch and the state `running`.
A write that matches no row gets an error:

- `404 not_found`: no such run.
- `409 stale_epoch`: another epoch or another worker holds the run.
- `409 not_running`: the run is in another state.

A worker that lost its lease can therefore not change the run. It also stops pushing on its own.
The worker kills its runner and stops all pushes when 240 seconds pass after the last good beat (`FENCE_S` in `worker/taskworker.py`). It measures this on its own monotonic clock.
That is 60 seconds before the lease ends.

### Checkpoints and finish

- A plan of up to 12 steps becomes up to 12 checkpoint rows (`n` from 1 to 12). A checkpoint state is `pending`, `working`, `completed` or `failed`.
- The worker posts the commit of each step with `POST /v1/runs/:id/checkpoint`.
- After a lease loss or an answer, the next claim resumes from the last checkpoint commit. The hub list is the truth, not a branch tip.
- `POST /v1/runs/:id/finish` ends the attempt with `review` or `failed`, plus branch, PR link and the log tail.
- The worker posts the base commit of the branch once with `POST /v1/runs/:id/base`.
- A project with `auto_accept` moves a good finish straight to `done`. The default is off.

### Questions and answers

An agent runs `th run ask "<question>"` and exits with code 0. The run goes to `needs-input`. The lease and run token end.
You answer with `th answer <run> <text>`. The run goes back to `queued` with your answer. The next claim resumes from the last checkpoint.
`th run say "<text>"` adds a progress line. The contract for agents is in [cli/contract.md](../cli/contract.md).

### Accept, reject, retry

- Accept: the run is `done`. The task becomes `done` and the hub sets `completed_on`.
- Reject needs a reason. The run is `rejected`. The hub adds the reason as a note and moves the task back to `plan`.
- A failed run adds the reason as a note and moves the task back to `plan`.
- Cancel from `run` moves the task to `ready`. This follows the design notes. It is unverified in code.

### Run phases

A run has a `phase`. The values are `run`, `plan`, `merge_close`, `merge_continue` and `split` (`hub/src/logic/states.ts`).
Phase `run` does the work. Phase `plan` generates a plan bundle (see section 5).
The other phases handle recovery: merge a branch back, or split a run that is too big. The routes are `merge`, `resume`, `split`, `merged` and `apply-split`.
How the recovery phases work in detail is unverified. Read `hub/src/routes/run-recovery.ts`.

### Safety caps

| Cap | Default | Where |
|---|---|---|
| Ready check | Always | Hub at start |
| Daily runs | 10 first claims per UTC day | Hub claim |
| Fix rounds after failed checks | 2, then hand over in `review` | Worker |
| Timeout per attempt | 30 min (`step` mode), 180 min (`commit-watch` mode). A runner entry may set its own | Worker, and the cron job if the worker is gone |
| Lease losses | 3 | Hub |
| Diff size | 800 lines | Worker |
| Branch name | `impl/<code>-<slug>` only | Worker |

The worker may lower a limit but never raise it. The local `allow.json` sets a ceiling.

## 5. Plan bundles and the spec branch

A plan is a text doc with lines `- S<n> - <title>`. A plan has at most 12 steps.
A plan bundle holds a whole plan folder instead.

### Plan bundles

- Layout `tier2`: a spec plus `issues/*.md`. Each issue is one step, in file name order.
- Layout `tier3`: a `PLAN.md` with `- S<n> - <title>` lines, and `tasks/T*.md` files for the steps.
- Limits: 12 steps, 64 files, 262,144 bytes in total.
- `th plan push <task>` checks the folder and uploads it. `th plan pull <task>` downloads it. `th plan rm <task>` deletes it.
- `th plan push --dry-run` checks without uploading. `--force` overwrites the current revision.
- A bundle upload uses `PUT /v1/tasks/:id/plan-bundle`. Only the owner scope may upload or delete.
- A task has a plan doc or a bundle, never both. Both give the reason `plan_conflict`.
- A run pins the bundle revision when it starts. A later push does not change a run in flight.
- The worker unpacks the pinned bundle into a read-only folder for the run. Each step prompt names the files of that step.
- The cron job removes a bundle 14 days after the task is done.
- A step may carry a gate or a model. The design notes say the worker asks you before a gated step. This is unverified in code.

### The spec branch

Sometimes the spec lives on a feature branch that is not merged. A task can then link to that branch.

- `th spec link <task>` sets the task fields `spec_branch` and `spec_path`. It checks that the branch is pushed.
- `POST /v1/tasks/:id/plan-gen` asks a worker to generate a plan bundle from the spec on that branch. The run `phase` is `plan`.
- The worker applies the result through `POST /v1/runs/:id/apply-plan`.
- An implementation run on such a task uses the spec branch as the base branch. Its `impl/*` branch comes from that branch.
- Names such as `main`, `master`, `HEAD` and `impl/*` are not valid spec branches.

## 6. The worker

The worker is the `taskworker` daemon (`worker/taskworker.py`).

1. At start it loads `/etc/taskworker/allow.json`. A file that breaks a rule does not load, and the worker does not start.
2. It claims a run. It checks the spec, the plan and the checks again against its own allowlist.
3. It clones the project from a local bare repo. It resumes at the last checkpoint commit.
4. It runs the agent as a separate user (`taskrun`), in a folder outside the clone. It can wrap the agent in `bwrap`.
5. It runs the named checks. A check command runs only when the hub command equals the local command in `allow.json`.
6. It scans the diff and pushes the `impl/<code>-<slug>` branch. The wrapper is the only party that pushes.
7. It posts the checkpoint and finish calls.

The allowlist has these parts:

- `runners`: a name, a mode (`step` or `commit-watch`) and an argv template. The hub only checks the name format.
- `projects`: repo, bare repo path, base branch, protected paths, checks.
- `models`: which models each runner may use.
- `ceiling`: the limits that no project may exceed.

The agent never gets the worker token or a deploy key. The host setup is in [worker-host-setup.md](worker-host-setup.md). A sample file is `deploy/allow.claude.example.json`.

## 7. Offline outbox

A client that cannot reach the hub keeps changes in an outbox. This works for:

- Create a task.
- Change `section`, `priority` or `due` of a task.

All other changes need the network. The CLI says "needs network" for them.

How it works (`cli/outbox_logic.py`):

- Each operation has an `op_id` (a ULID made on the client).
- A `set` operation carries the old value. The hub applies it only when the current value equals the old value. This is compare-and-set.
- The hub answers each operation with `ok`, `conflict` (with the current value) or `rejected:<reason>`.
- The hub stores the answer in `outbox_receipts` for 90 days. A resend gets the same answer.
- A client sends at most 40 operations per request, in order.
- A conflict is parked. It blocks later operations on the same task and field. It blocks nothing else. You pick: keep hub, keep mine, retry or discard.
- A rejected create blocks later operations on that task.
- An operation without an answer (network error, server error) stays queued.
- A client drops an operation older than 60 days and asks you first.
- A `create` with an id that already exists returns `ok` with the current task.

`th sync` sends the outbox and then polls the hub. When the hub is down, `th ls` and `th show` read the cache and print a "stale since" line first.

The Android app has its own outbox. The rules for it are in `apps/android/`. Its details are unverified here.

## 8. Cron and cleanup

A cron trigger runs every 5 minutes (`hub/wrangler.example.toml`). Each job is safe to run twice. A failing job is logged and the next job still runs.

| Job | What it does |
|---|---|
| `purge_receipts` | Deletes operation receipts older than 90 days |
| `purge_errors` | Deletes error rows older than 30 days |
| `purge_deleted_tasks` | Deletes tasks 30 days after a soft delete, with their docs and bundles |
| `purge_plan_bundles` | Deletes a bundle 14 days after its task is done |
| requeue | Requeues runs with an expired lease. Fails runs past the timeout |
| `sweep_failed_runs` | Repeats the task move and the alert for failed runs of the last day |
| `alert_unclaimed` | Warns when a queued run stays unclaimed for 30 minutes |

Run history is kept for 90 days (`RUN_RETENTION_DAYS`).

## 9. Nightly export

The export writes the whole hub as plain folders in a git repo. You can read it without the hub.

- `export/nightly.py` calls `export/export.py`, commits only when something changed, and pushes.
- The job uses a `service:export` token read from a file. It never prints the token.
- Layout: `<id>-<slug>/task.md`, `spec.md`, `plan.md`, `attachments/`, `plan-bundle/` and `run.md`. Deleted tasks go under `_deleted/`.
- Private tasks get no folder. `_private.txt` lists them by code and id, with no text.
- The tool fetches every page first and writes after. A failed fetch leaves the folder unchanged.
- It sends one alert to the `taskhub-ops` topic when it fails, if ntfy is set.
- `deploy/taskhub-export.service` and `deploy/taskhub-export.timer` run it every day at 03:00 UTC.
- `export/sqldump.py` and `export/restore_drill.py` make an SQL dump and test a restore into a drill database. Their exact behavior is unverified here. The units are `deploy/taskhub-sqldump.*` and `deploy/taskhub-drill.*`.

D1 Time Travel gives point-in-time restore. The free plan keeps 7 days. This comes from Cloudflare docs, not from this repo.

## 10. Budget and the poll hint

The free Cloudflare plan allows 100,000 Worker requests per day. The hub guards this.

- Each Worker isolate counts requests in memory. Once a minute it adds the count to `counters` in one upsert.
- At 60,000 requests in one UTC day (`DAILY_LIMIT` in `hub/src/budget.ts`), the hub sends one alert to the ops topic.
- From then on, replies to `worker` tokens and to the terminal board carry `X-Poll-Seconds: 120`. A client must slow its polling to that interval.
- More than 50 unauthorized calls in a day sends one alert to the ops topic.
- The count can be too low when Cloudflare removes an isolate before it flushes. The gap is at most one minute of that isolate.

Normal polling intervals are in the clients. The design notes say 30 seconds for the phone in the foreground, 20 seconds for the board and 30 seconds for an idle worker. This is unverified here.

## 11. Schema as the single source

`schema/` holds the enums, limits, the write table and the test vectors. `python -I schema/gen.py` generates the TypeScript, Python and Kotlin code from it. `python -I schema/gen.py --check` fails when a generated file is old.
The hub, the CLI and the Android app run the same vectors. A change to a format must keep every reader working or fail with a clear error.

Schema changes after go-live must be additive: a new nullable column, a new table or a new index.
A client sends a schema number with each operation. A number newer than the hub gets `426 upgrade_required`.
