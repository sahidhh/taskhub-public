# taskhub

taskhub is a self-hosted task hub. One Cloudflare Worker and one D1 database hold all your tasks.
You use it from a command line, a terminal board or an Android app.
You can also send a task to a coding agent. A worker daemon on your own Linux host runs the agent and pushes the result to a git branch for your review.

Status: early, single-maintainer, API may change.

## How the parts fit

```mermaid
flowchart LR
  CLI["th CLI"] -->|HTTPS /v1| HUB
  TUI["Terminal board"] -->|HTTPS /v1| HUB
  APP["Android app"] -->|HTTPS /v1| HUB
  HUB[("Hub<br/>Worker + D1")]
  WRK["Worker daemon<br/>(Linux host)"] -->|claim, beat, finish| HUB
  WRK -->|push impl branch| GIT[("Git remote<br/>per project")]
  EXP["Nightly export"] -->|read /v1/export| HUB
  EXP -->|commit and push| XR[("Export git repo")]
```

The hub is the only place that writes data. Clients and workers talk to it over HTTPS.

## Parts

| Folder | What it does | Language |
|---|---|---|
| `hub/` | The HTTP API (`/v1`), the database migrations and the 5-minute cron job | TypeScript |
| `cli/` | The `th` command | Python |
| `worker/` | The daemon that claims runs and runs coding agents in a sandbox | Python |
| `export/` | The nightly export of all tasks, except private ones, to a git repo, and the restore drill | Python |
| `schema/` | One source of truth for enums, limits and test vectors. It generates code for TypeScript, Python and Kotlin | JSON, Python |
| `apps/tui/` | The terminal kanban board | Python |
| `apps/android/` | The Android client (a WebView and Kotlin code) | Kotlin, JavaScript |
| `tools/` | Admin scripts: first owner token, hub mode, test runner | Python |
| `deploy/` | systemd units and an install script for a worker host | systemd, shell |
| `docs/` | Architecture, API, self-hosting and worker host guides | Markdown |
| `scripts/gate.sh` | The release gate: secret scan, identity scan, build and tests | Shell |

## Quick start: a dev hub

You need a Cloudflare account (the free plan works), Node 22, Python 3.10 or newer, and git.

1. Install the hub packages.

   ```bash
   cd hub
   npm ci --ignore-scripts
   ```

2. Copy the config file.

   ```bash
   cp wrangler.example.toml wrangler.toml
   ```

3. Log in and create the dev database. Paste the printed `database_id` into the default `[[d1_databases]]` block of `wrangler.toml`.

   ```bash
   npx wrangler login
   npx wrangler d1 create taskhub-dev
   ```

4. Apply the migrations and deploy.

   ```bash
   npx wrangler d1 migrations apply DB --remote
   npm run deploy:dev
   ```

   To run on your own machine instead, use `npx wrangler d1 migrations apply DB --local` and then `npx wrangler dev`.

5. Make the first owner token. The tool prints it once. Copy it now.

   ```bash
   cd ..
   python tools/bootstrap_owner.py --env dev --remote
   ```

   Use `--local` for a local database.

6. Switch the hub to live mode. A new hub starts in shadow mode and refuses client writes.

   ```bash
   python tools/hubmode.py live --env dev --remote
   ```

7. Tell the CLI where the hub is. Save the token in a file that only you can read. Then write `~/.config/taskhub/config.json`.

   ```json
   {"url": "https://<your-worker>.example.invalid", "token_file": "~/.config/taskhub/token"}
   ```

8. Try the CLI.

   ```bash
   python cli/th.py sync
   python cli/th.py add "My first task"
   python cli/th.py ls
   ```

9. Pair another device (a phone, a laptop or a worker). The command prints a token once. It also prints a QR code when the optional `segno` package is installed.

   ```bash
   python cli/th.py device add my-phone --scope device
   ```

   Use `--scope worker` for a worker daemon. Run `python cli/th.py --help` to see all commands.

> [!WARNING]
> The worker runs coding-agent code on your own host and gives it network access and a model credential.
> Whoever can create runs can run code on that host. Use a dedicated host, set the firewall rules in
> [docs/worker-host-setup.md](docs/worker-host-setup.md), and read [docs/threat-model.md](docs/threat-model.md) first.

For production, secrets and the worker host, read [docs/self-hosting.md](docs/self-hosting.md).

## Documentation

- [docs/architecture.md](docs/architecture.md): layers, data model, tokens, run lifecycle.
- [docs/api.md](docs/api.md): every HTTP route and the token it needs.
- [docs/self-hosting.md](docs/self-hosting.md): deploy a hub, pair devices, start a worker, rotate tokens.
- [docs/worker-host-setup.md](docs/worker-host-setup.md): set up a Linux host for the worker.
- [docs/threat-model.md](docs/threat-model.md): what the design protects and what it does not.
- [SECURITY.md](SECURITY.md): how to report a vulnerability.
- [CONTRIBUTING.md](CONTRIBUTING.md): how to set up and send a change.
- [apps/tui/README.md](apps/tui/README.md): the terminal board.
- [apps/android/README.md](apps/android/README.md): the Android app.

## Tests

```bash
python tools/check.py                              # run all tests except Android, stop on the first failure
cd hub && npm run typecheck && npm test            # hub: type check and unit tests
python -m pytest -q -n auto schema/tests cli/tests export/tests tools/tests tests
python -m pytest -q -n auto worker/tests           # worker tests, about 5 minutes
python -I schema/gen.py --check                    # generated files are current
cd apps/tui && python -m unittest discover         # terminal board
cd apps/android && ./gradlew testDebugUnitTest     # Android unit tests
bash scripts/gate.sh --fast                        # secret and identity scans
```

Install the Python test tools with `pip install -r requirements-dev.txt`. Some worker tests skip when `gitleaks`, `bwrap` or `nft` is missing.

## License

MIT. See [LICENSE](LICENSE).
