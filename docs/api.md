# HTTP API

The hub serves a JSON API under `/v1`. Every route is in `hub/src/scopes.ts`.
This page lists each route and the token it needs.
Request and response bodies: read `hub/src/routes/` and `schema/`. This page does not list them.

## Request basics

- Base URL: the URL of your Worker, for example `https://<your-worker>.example.invalid`.
- Auth header: `Authorization: Bearer <token>`. Only `GET /v1/health` works without a token.
- Optional header: `X-Client: <name>/<version>`. The hub stores it as the client version of the device.
- Bodies are JSON. Send `Content-Type: application/json`.
- The hub stores only the SHA-256 hash of a token. A token is shown once, when you make or rotate it.

## Token types

| Scope | Used by | Notes |
|---|---|---|
| `owner` | You, on a trusted machine | Full control. Only this scope manages devices, projects, sections, columns and deletes. |
| `device` | Phone, CLI, terminal board | Read and write tasks. Cannot edit projects or manage other devices. |
| `web` | A web client | Same task access as `device`. |
| `worker` | The worker daemon | Claims runs and writes run progress. |
| `run` | One agent process | Made by the hub at each claim. Valid for one run and one epoch. Can post events only. |
| `service:<name>` | Helper jobs | `service:export`, `service:import`, `service:freeze` and `service:enrich` have fixed routes. Other service names can list tasks and read the change feed. |

A service token other than `freeze`, `import` and `export` never sees private tasks, task bodies or doc text.
A `run` token stops working when the run ends, asks a question, or starts a new epoch.

## Errors

Every error has this shape:

```json
{"error": "<code>", "message": "text for a human", "current": "optional current value"}
```

| Code | HTTP status | Meaning |
|---|---|---|
| `unauthorized` | 401 | The token is missing, unknown or revoked. |
| `forbidden` | 403 | The token scope may not use this route. |
| `read_only` | 403 | The hub mode blocks this write. See "Hub mode". |
| `not_found` | 404 | No such record. |
| `conflict` | 409 | The record changed first. `current` holds the new value. |
| `stale_epoch` | 409 | A worker call carried an old epoch. Stop work on that run. |
| `not_running` | 409 | The run is not in the `running` state. |
| `too_large` | 413 | The body or doc is over the size limit. |
| `rejected` | 422 | The request is not valid. The message says why. |
| `not_ready` | 422 | The ready check failed. The message lists every reason. |
| `upgrade_required` | 426 | The client schema is newer than the hub. Update the hub. |

`POST /v1/ops` answers 200 with one answer per operation: `ok`, `conflict`, or `rejected:<reason>`.
A rejected reason is one of `deleted`, `parent_failed`, `invalid`, `invalid_field`, `forbidden`, `too_large`, `delegated`.

## Hub mode

The hub has two modes. The mode is stored in the `meta` table.
A new hub with no stored value is in `shadow` mode.

- `shadow`: every write route returns `read_only`, except `POST /v1/import`.
- `live`: all write routes work, and `POST /v1/import` returns `read_only`.

Set the mode with `python tools/hubmode.py live --env dev --remote`. See `docs/self-hosting.md`.

## Polling and `X-Poll-Seconds`

Clients poll `GET /v1/changes?since=<seq>&limit=<n>`. The hub returns the rows after that sequence number.
Each hub counts requests per day. After 60,000 requests in one UTC day, the hub adds `X-Poll-Seconds: 120` to replies for `worker` tokens and for the terminal board client.
The client must wait that many seconds between polls.
The hub also sends one alert to the ops topic when the limit is reached.

## Worker fence

Every worker write to a run carries the run `epoch` in the body.
The epoch goes up on each claim.
A call with an old epoch returns `409 stale_epoch`.
A call for a run that is not `running` returns `409 not_running`.

## Routes

The "Writes data" column is yes when shadow mode blocks the route.

| Method | Path | Token needed | Writes data | Purpose |
|---|---|---|---|---|
| GET | `/v1/health` | none (no token) | no | Health check. Returns ok, schema version and hub mode. |
| GET | `/v1/schema` | any valid token | no | Enums, limits and field lists that clients must share. |
| GET | `/v1/tasks` | owner, device, any `service:<name>`, web | no | List tasks (without bodies). |
| GET | `/v1/tasks/:id` | owner, device, web | no | Read one task. |
| POST | `/v1/ops` | owner, device, web, service:freeze | yes | Send a batch of create and set operations. Each gets its own answer. |
| PUT | `/v1/tasks/:id/body` | owner, device, web | yes | Replace the task body. Needs the current `base_rev`. |
| POST | `/v1/tasks/:id/notes` | owner, device, web, worker | yes | Append a note to the task. |
| POST | `/v1/tasks/:id/column` | owner, device, web | yes | Move the task between pipeline columns by hand. |
| DELETE | `/v1/tasks/:id` | owner | yes | Soft-delete a task. |
| POST | `/v1/tasks/:id/restore` | owner, device, web | yes | Undo a soft delete. |
| GET | `/v1/changes` | owner, device, any `service:<name>`, web | no | Read the change feed after a cursor (`since`). |
| GET | `/v1/tasks/:id/docs/:kind` | owner, device, web | no | Read a task doc (spec, plan or attachment). |
| PUT | `/v1/tasks/:id/docs/:kind` | owner, device, web | yes | Write a task doc. Needs the current doc `rev`. |
| PUT | `/v1/tasks/:id/plan-bundle` | owner | yes | Upload a plan bundle (many plan files). |
| GET | `/v1/tasks/:id/plan-bundle` | owner, device, web | no | Read the plan bundle. |
| DELETE | `/v1/tasks/:id/plan-bundle` | owner | yes | Delete the plan bundle. |
| GET | `/v1/inbox` | owner, device, web | no | List raw captures that wait for review. |
| POST | `/v1/suggestions/:id/accept` | owner, device, web | yes | Accept a suggested field value. |
| POST | `/v1/suggestions/:id/reject` | owner, device, web | yes | Reject a suggested field value. |
| POST | `/v1/suggestions` | service:enrich | yes | Add a suggestion (enrichment service only). |
| GET | `/v1/sections` | any token except run | no | List sections. |
| GET | `/v1/projects` | any token except run | no | List projects. |
| GET | `/v1/columns` | any token except run | no | List pipeline columns. |
| POST | `/v1/sections` | owner | yes | Create a section. |
| PATCH | `/v1/sections/:id` | owner | yes | Change a section. |
| POST | `/v1/projects` | owner | yes | Create a project. |
| PATCH | `/v1/projects/:id` | owner | yes | Change a project. |
| POST | `/v1/columns` | owner | yes | Create a column. |
| PATCH | `/v1/columns/:id` | owner | yes | Change a column. |
| POST | `/v1/tasks/:id/runs` | owner, device, web | yes | Start a run. Runs the ready check first. |
| POST | `/v1/tasks/:id/plan-gen` | owner, device, web | yes | Ask a worker to generate a plan bundle from the spec branch. |
| GET | `/v1/runs` | owner, device, web | no | List runs. |
| GET | `/v1/runs/:id` | owner, device, web | no | Read one run with checkpoints and events. |
| POST | `/v1/runs/:id/cancel` | owner, device, web | yes | Cancel a run. |
| POST | `/v1/runs/:id/accept` | owner, device, web | yes | Accept a run in review. The task becomes done. |
| POST | `/v1/runs/:id/reject` | owner, device, web | yes | Reject a run in review. A reason is required. |
| POST | `/v1/runs/:id/answer` | owner, device, web | yes | Answer a run in `needs-input`. |
| POST | `/v1/claim` | worker | yes | Claim the next run that this worker may run. |
| POST | `/v1/runs/:id/beat` | worker | yes | Renew the lease of a running run. |
| POST | `/v1/runs/:id/release` | worker | yes | Give a run back to the queue. |
| POST | `/v1/runs/:id/retry` | owner, device, web | yes | Clear the refusal list and requeue a run. |
| POST | `/v1/runs/:id/plan` | worker | yes | Post the list of plan steps once. |
| POST | `/v1/runs/:id/checkpoint` | worker | yes | Record the state and commit of one step. |
| POST | `/v1/runs/:id/events` | worker, run | yes | Add a progress event (say, ask, error). |
| POST | `/v1/runs/:id/finish` | worker | yes | End the attempt with `review` or `failed`. |
| POST | `/v1/runs/:id/base` | worker | yes | Record the base commit of the branch, once. |
| GET | `/v1/runs/:id/bundle` | worker | no | Download the plan bundle that this run pinned. |
| POST | `/v1/runs/:id/merge` | owner, device, web | yes | Queue a merge phase for a run. |
| POST | `/v1/runs/:id/resume` | owner, device, web | yes | Queue a run in review or failed again. |
| POST | `/v1/runs/:id/split` | owner, device, web | yes | Queue a split phase for a run that is too big. |
| POST | `/v1/runs/:id/merged` | worker | yes | Report that the merge is done. |
| POST | `/v1/runs/:id/apply-split` | worker | yes | Apply the result of a split phase. |
| POST | `/v1/runs/:id/apply-plan` | worker | yes | Apply the generated plan bundle. |
| GET | `/v1/errors` | owner | no | Read the error feed. |
| POST | `/v1/errors` | service:freeze | no | Add a freeze-watcher error row. |
| POST | `/v1/errors/ack` | owner | no | Hide error rows up to a sequence number. |
| GET | `/v1/devices` | owner, device | no | List devices. |
| POST | `/v1/devices` | owner | no | Create a device and return its token once. |
| POST | `/v1/devices/:id/rotate` | owner | no | Issue a new token. Body `{"immediate": true}` ends the old token now. |
| DELETE | `/v1/devices/:id` | owner | no | Revoke a device. |
| DELETE | `/v1/devices/self` | device | no | Revoke the calling device. |
| GET | `/v1/export` | service:export | no | Read all data for the nightly export. |
| POST | `/v1/import` | service:import | yes | Load data into a hub in shadow mode. |

