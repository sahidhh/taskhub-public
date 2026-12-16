# Self-hosting

This guide takes you from nothing to a running hub, a paired device, a worker host and a nightly export.
For how the parts work, read [architecture.md](architecture.md).

Run every command from the repo root unless the step says `cd hub`.

## Prerequisites

- A Cloudflare account. The free plan is enough to start.
- Node 22 and npm.
- `wrangler` (the hub installs it with `npm ci`; run it as `npx wrangler`).
- Python 3.10 or newer, and git.
- For a worker: a Linux host with root access, and a git remote for each project.
- Optional: an ntfy server for alerts.

Log in once: `cd hub && npx wrangler login`.

## 1. Create the databases

The example config has three environments. Each has its own D1 database.

| Environment | Worker name | Database | Command suffix |
|---|---|---|---|
| dev (default) | `taskhub-dev` | `taskhub-dev` | none |
| production | `taskhub` | `taskhub` | `--env production` |
| drill | `taskhub-drill` | `taskhub-drill` | `--env drill` |

1. Copy the config.

   ```bash
   cd hub
   cp wrangler.example.toml wrangler.toml
   ```

2. Create one database per environment you need.

   ```bash
   npx wrangler d1 create taskhub-dev
   npx wrangler d1 create taskhub
   ```

3. Paste each printed `database_id` into the matching block of `wrangler.toml`. The file is git-ignored.

The `drill` database is for restore tests. You can skip it at first.

## 2. Apply the migrations

```bash
npx wrangler d1 migrations apply DB --remote                  # dev
npx wrangler d1 migrations apply DB --remote --env production # production
```

For a local database, use `--local` and no `--remote`.

Migrations only add things. Before you migrate production, test on the dev or drill database first.

## 3. Set the secrets

The hub needs no secret to run. The alert feature uses three. The names are in `hub/.dev.vars.example`.

| Name | What it is |
|---|---|
| `NTFY_URL` | The URL of your ntfy server |
| `NTFY_TOKEN_TASKS` | The ntfy token for the `tasks` topic (alerts for you) |
| `NTFY_TOKEN_OPS` | The ntfy token for the `taskhub-ops` topic (quiet ops alerts) |

Without `NTFY_URL`, the hub sends no alerts.

```bash
npx wrangler secret put NTFY_URL
npx wrangler secret put NTFY_TOKEN_TASKS
npx wrangler secret put NTFY_TOKEN_OPS
```

Add `--env production` for production. Wrangler asks for each value. Never put a value in a file that git tracks.

For local runs, copy `hub/.dev.vars.example` to `hub/.dev.vars` (git-ignored) and edit it.

## 4. Deploy

```bash
npm run deploy:dev     # dev
npm run deploy:prod    # production
```

Wrangler prints the URL of the Worker. This guide calls it `https://<your-worker>.example.invalid`.

The Worker has a cron trigger every 5 minutes. It requeues runs and removes old data.

## 5. Check health

```bash
curl https://<your-worker>.example.invalid/v1/health
```

The reply looks like `{"ok":true,"schema_version":1,"mode":"shadow"}`.
A new hub reports `shadow`. Shadow mode refuses client writes.

## 6. Make the first owner token

No route can make the first owner. Use the tool. Run it from the repo root.

```bash
python tools/bootstrap_owner.py --env dev --remote
python tools/bootstrap_owner.py --env production --remote
```

- The tool prints the token once. Copy it at once.
- It sends only the hash to the database. It never writes the token to disk.
- Use `--local` for a local database.
- Exit code 1 means an owner already exists. `--force` adds another owner.

## 7. Switch to live mode

```bash
python tools/hubmode.py live --env dev --remote
```

The tool prints the stored mode. Now clients can write.

## 8. Set up the CLI and pair devices

1. Save the owner token to a file only you can read, for example `~/.config/taskhub/token`.
2. Write `~/.config/taskhub/config.json`:

   ```json
   {"url": "https://<your-worker>.example.invalid", "token_file": "~/.config/taskhub/token"}
   ```

   `TH_CONFIG` sets another config path.

3. Check the link.

   ```bash
   python cli/th.py sync
   python cli/th.py ls
   ```

4. Make a token for each other device. The scope sets what it can do.

   ```bash
   python cli/th.py device add my-phone --scope device
   python cli/th.py device add my-worker --scope worker
   ```

   The command prints the token once. It also prints a QR code when you install `segno`. The Android app can scan that code.

5. List devices with `python cli/th.py device ls`.

Use the scope `device` for a phone or laptop. Use `worker` for a worker daemon. Keep `owner` for yourself.

## 9. Start a worker host

A worker runs agents on a Linux host. Set it up by hand. The host steps are in [worker-host-setup.md](worker-host-setup.md).

1. Follow `docs/worker-host-setup.md`: users, file modes, a bare repo per project, the sudo rule, the firewall.
2. Copy `deploy/allow.claude.example.json` to `/etc/taskworker/allow.json`. Edit the projects, runners and ceiling.
3. Save the `worker` token to `/etc/taskworker/token` (mode 0600, owner `taskworker`).
4. Make `/etc/taskworker/worker.env` with `TASKHUB_URL=https://<your-worker>.example.invalid`.
5. Install the units without enabling them.

   ```bash
   bash deploy/box-install.sh --dry-run
   bash deploy/box-install.sh
   ```

6. Start the worker and read its log.

   ```bash
   sudo systemctl start taskworker
   journalctl -u taskworker
   ```

7. Run the sandbox test: `sh worker/tests/sandbox_test.sh <hub-url> 18080`. It must print `0 failed`.

The worker does not start when `allow.json` breaks a rule. The log names the first problem.

## 10. Send a task to an agent

Do these steps after a worker runs.

1. Add a project. The project needs a git repo and a default runner. Names must match a runner in `allow.json`.

   ```bash
   python cli/th.py project add myproj "My project" --set repo='"git@example.invalid:<owner>/<repo>.git"' --set default_runner='"claude-step"'
   ```

   `th project onboard` can prepare the repo on the worker host. Run `python cli/th.py project --help` for the options.

2. Add a task and set its project and done-when line.

   ```bash
   python cli/th.py add "Short task title" --body "Goal and context."
   python cli/th.py set <task> project=myproj "done_when=What must be true when it is done"
   ```

   `<task>` is the code (for example `12`) or the start of the ULID.

3. Write the spec and the plan. Each command opens your `$EDITOR`.

   ```bash
   python cli/th.py doc <task> spec --edit
   python cli/th.py doc <task> plan --edit
   ```

   Plan steps must use the format `- S<n> - <Title>`. A numbered list such as `1. ...` fails with `plan_invalid`. A plan has at most 12 steps.

   ```markdown
   # Implementation Plan

   - S1 - First step title
     What to build in step 1.
   - S2 - Second step title
     What to build in step 2.
   ```

   For a plan folder with many files, use `th plan push <task>`. See [architecture.md](architecture.md), section 5.

4. Delegate the task, check it and start the run.

   ```bash
   python cli/th.py delegate <task> --runner claude-step --model sonnet
   python cli/th.py ready <task>
   python cli/th.py run <task>
   ```

   `th ready` prints every reason when the check fails. The runner, agent and model must appear in the worker `allow.json`.

5. Watch and review.

   ```bash
   python cli/th.py runs
   python cli/th.py accept <run>
   python cli/th.py reject <run> --reason "Why it failed review"
   python cli/th.py answer <run> "Reply to the agent question"
   ```

   `<run>` is the last 6 characters of the run id. The terminal board in `apps/tui/` shows runs too.

To start a run later, use `th run <task> --at <time>`. The time uses the timezone in `TH_TZ`. The default is UTC.

## 11. Set up the nightly export

The export copies all non-private tasks into a git repo, once a day.

Before you start, make the service user and put this repository at `/opt/taskhub` on the export host. The units in `deploy/` expect both:

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin taskbox
sudo git clone <url-of-this-repository> /opt/taskhub
```

1. Make a private git repo for the export. Make a deploy key that can write to it.
2. Make a token: `python cli/th.py device add export --scope service:export`. Save it to a file on the host, for example `/etc/taskhub/export-token` (mode 0600).
3. Make `/etc/taskhub/box.env`. It holds settings and file paths. It never holds a token.

   ```
   TASKHUB_URL=https://<your-worker>.example.invalid
   TASKHUB_EXPORT_TOKEN_FILE=/etc/taskhub/export-token
   EXPORT_REMOTE=git@example.invalid:<owner>/<export-repo>.git
   ```

   Optional: `TASKHUB_NTFY_URL` and `TASKHUB_NTFY_TOKEN_FILE` send an alert when the export fails.

4. Edit the user and paths in `deploy/taskhub-export.service`. Edit the time zone in `deploy/taskhub-export.timer`. The default time is 03:00 UTC.
5. Install and enable the timer.

   ```bash
   bash deploy/box-install.sh
   sudo systemctl enable --now taskhub-export.timer
   ```

6. Test it once: `sudo systemctl start taskhub-export.service`. Then read `journalctl -u taskhub-export`.

Private tasks never go into the export repo.

## What to rotate if a token leaks

Do these steps in order. The first step ends the access.

1. Find the device: `python cli/th.py device ls`.
2. Revoke it. The next call from that token gets `401`.

   ```bash
   python cli/th.py device revoke <name>
   ```

3. Make a new token for the same machine.

   ```bash
   python cli/th.py device add <name> --scope <scope>
   ```

   Revoke the old device name first, or choose a new name.

4. Put the new token where the old one was (the config token file, `/etc/taskworker/token`, the export token file, the phone).
5. Read the change log for the time of the leak: `GET /v1/changes?since=<seq>`. The `actor` field shows the device id.

Rotate without a revoke when you only want a fresh token:

```bash
python cli/th.py device rotate <name>
```

To end the old token at once, add `--now`:

```bash
python cli/th.py device rotate <name> --now
```

Without `--now`, the old token stays valid for 24 hours. The reply holds the new token once.

If the owner token leaks:

1. Make a second owner token: `python tools/bootstrap_owner.py --env production --remote --force`.
2. Switch the CLI to the new token.
3. Revoke the old owner device with `th device revoke <name>`.
4. Rotate every other token. An owner can read every task, so treat all data as seen.

If you lose the CLI and every owner token, you can change the `devices` table through `npx wrangler d1 execute`. You need your Cloudflare login. Treat this as a last resort.

Other secrets live outside the hub: the LLM keys, the OAuth tokens and the deploy keys on the worker host. Rotate them at their own provider. The files are listed in [worker-host-setup.md](worker-host-setup.md).

## Cost and limits

The hub counts requests. At 60,000 requests in one UTC day it sends an alert and asks workers and the board to poll more slowly. The free Cloudflare plan allows 100,000 requests a day. Check current limits at Cloudflare before you rely on these numbers.
