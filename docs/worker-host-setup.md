# Worker host setup (manual)

The owner does these steps by hand on each worker host. Nothing in the hub or a run changes the host. After the steps, run `sh worker/tests/sandbox_test.sh <hub-url>` on the host. The worker also checks items 1 to 6 at start (`worker/ready.py`).

Paths below are defaults. Where the code reads another path, the text says so.

## 1. Users

```sh
sudo useradd --system --create-home --home-dir /home/taskworker --shell /usr/sbin/nologin taskworker
sudo useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin taskrun
sudo install -d -o taskworker -g taskworker -m 0755 /var/lib/taskhub /var/lib/taskhub/clones
sudo install -d -o taskworker -g taskworker -m 1733 /var/lib/taskhub/bundles
sudo install -d -o taskworker -g taskworker -m 0755 /var/lib/taskrun
sudo install -d -o taskworker -g taskworker -m 0700 /var/lib/taskhub/logs
```

- `taskrun` is in no group of `taskworker`. Its home folder `/home/taskworker` must have mode 0750 or stricter.
- `/var/lib/taskrun/<run>` is the per-run `HOME`. The wrapper makes it with mode 0700, gives it to `taskrun`, and removes it after the run.
- The wrapper puts each clone in `/var/lib/taskhub/clones/<run>`. Mode 0755 on the parents (`bwrap` needs it) lets any user list the run names. Each `<run>` directory stays 0700 for its owner, so the clone content stays private.
- `/var/lib/taskhub/bundles` holds step bundles. `taskrun` writes bundles there, and `taskworker` reads them. Set owner `taskworker:taskworker` and mode `1733` (`0733` plus the sticky bit). The worker makes each bundle mode 0644 after creating it, so the unit's umask does not matter. The worker copies each bundle into a temp file under the bare repo before the fetch, so the bare repo's disk needs room for up to `max_bundle_mb` megabytes.
- `/var/lib/taskhub/logs` holds private local run logs (`<run>.log`, runner output, kept 14 days by `rotate_logs`). Set owner `taskworker:taskworker` and mode `0700`. Change it with `TASKWORKER_LOG_DIR` in `/etc/taskworker/worker.env` or `--log-dir`. Do not use a folder under `/var/log` on a host where `/var/log` is a small RAM disk. Some distributions mount it as tmpfs and empty it on a timer.
- `<log_dir>/<run>/e<epoch>/` holds the run archive. `steps.jsonl` has one line per runner process: `n`, `title`, `runner`, `model`, `started`, `duration_s`, `exit`, `timed_out`. `home/<runner>/...` holds every `*.jsonl` from the run `HOME` (Claude session transcripts, `agy` `transcript.jsonl`, `status.jsonl`), with tool calls and token usage inside. The wrapper reads the `HOME` as `taskrun` (`tar` through `sudo`) before cleanup, and writes dirs 0700 and files 0600.
- Archive retention: the worker removes `<log_dir>/<run>/e<N>/` folders whose newest file is older than 30 days, at start and after each run. Set `TASKWORKER_ARCHIVE_DAYS=<days>` in `/etc/taskworker/worker.env` (or `--archive-days`); `0` keeps every archive. Only `e<N>` folders below a run-id folder are removed. `<run>.log` files and other entries stay.
- Leftover sweep: at start, before the first claim, the worker removes the run folders of runs that are not active: `/var/lib/taskrun/<run>`, `/var/lib/taskhub/clones/<run>`, `/var/lib/taskhub/snaps/<run>`, and `/var/lib/taskrun/checks/<run>`. It first archives the `*.jsonl` of each leftover `HOME` to `<log_dir>/<run>/e0/` (epoch unknown). `/var/lib/taskrun/checks` itself stays: it is the parent of the check folders. Only one `taskworker` may run per host, because the sweep treats every run folder as inactive except the run of this process.

WARNING: do not put `taskrun` in the `taskworker` group and do not widen these modes. Any readable file of `taskworker` can leak the worker token or a key.

## 2. Files and modes

| Path | Owner | Mode | Content |
| --- | --- | --- | --- |
| `/etc/taskworker/` | root | 0755 | folder |
| `/etc/taskworker/allow.json` | root | 0644 | allowlist, no secret (start from `deploy/allow.claude.example.json`) |
| `/etc/taskworker/token` | taskworker | 0600 | worker token from `th device add <name> --scope worker` |
| `/etc/taskworker/ops-token` | taskworker | 0600 | optional ntfy token for `taskhub-ops` |
| `/etc/taskworker/llm-key` | taskworker | 0600 | LLM API key, only for the forwarder |
| `/etc/taskworker/claude-token` | taskworker | 0600 | Claude subscription OAuth token, only for `oauth-env` runners |
| `/etc/taskworker/oauth-home-token` | taskworker | 0600 | OAuth JSON file of a CLI that keeps its login in `$HOME`, only for `oauth-home` runners |
| `/etc/taskworker/keys/<project>` | taskworker | 0600 | deploy key of that project |
| `/etc/taskworker/known_hosts` | taskworker | 0644 | git host key |

Set the modes:

```sh
sudo chown -R taskworker:taskworker /etc/taskworker/token /etc/taskworker/ops-token /etc/taskworker/llm-key /etc/taskworker/claude-token /etc/taskworker/keys
sudo chmod 0700 /etc/taskworker/keys
sudo chmod 0600 /etc/taskworker/token /etc/taskworker/ops-token /etc/taskworker/llm-key /etc/taskworker/claude-token /etc/taskworker/keys/*
```

- The forwarder refuses to start when the LLM key file has a mode with group or other bits.
- An `oauth-env` runner refuses to become ready when its `token_file` (`/etc/taskworker/claude-token` by default) is missing or has group/other bits.
- `taskrun` must read none of `token`, `llm-key`, `claude-token`, `keys/*`. Folder mode 0755 on `/etc/taskworker` is safe only because every secret file is 0600.
- Deploy key location: the code reads `deploy_key` from the project entry in `allow.json`, else `/etc/taskworker/keys/<project>`. One key per repo, write access to that repo only.
- Add the git host to the `taskworker` `~/.ssh/known_hosts` (the fetch uses `StrictHostKeyChecking=yes`).

## 3. Bare repo per project

```sh
sudo -u taskworker git init --bare /srv/taskhub/<project>.git
```

Set the same path as `path` in the `allow.json` project entry. The wrapper fetches with `+refs/heads/*:refs/heads/*` from the `repo` URL of the entry, so the owner does not set a remote. The owner of the folder is `taskworker`, mode 0700.

Or run `th project onboard <project>` from the laptop to generate the deploy key, add it to GitHub, initialize the bare repo, update `allow.json`, and restart `taskworker.service`.

## 4. Sudoers rule and capabilities

The wrapper starts the runner as `taskrun` with `sudo -n -u taskrun`. Make `/etc/sudoers.d/taskworker` with `visudo -f /etc/sudoers.d/taskworker` (mode 0440):

```
Defaults:taskworker !requiretty, env_reset
taskworker ALL=(taskrun) NOPASSWD: ALL
```

- The rule gives `taskworker` the right to run any command only as `taskrun`, never as root. This is the launch, the scoped stop (`sandbox._KILL_TREE_SCRIPT`: signals only this run's process groups, sessions and tagged descendants) and the cleanup `rm -rf`.
- The wrapper gives each clone and each per-run `HOME` to `taskrun` with `chown` (`gitflow.chown_tree`). That needs `CAP_CHOWN`. A sudoers rule for `chown` cannot name a run-specific path safely, so grant the capability to the unit instead. Make `/etc/systemd/system/taskworker.service.d/caps.conf`:

```
[Service]
AmbientCapabilities=CAP_CHOWN CAP_NET_ADMIN
CapabilityBoundingSet=CAP_CHOWN CAP_NET_ADMIN
```

  `CAP_NET_ADMIN` is only for the `nft list ruleset` readiness check (section 5). Run `systemctl daemon-reload` after the file change. Check that the unit file in `deploy/taskworker.service` has no `CapabilityBoundingSet` or `NoNewPrivileges` line that blocks `sudo` (the launch needs `sudo`, so do not set `NoNewPrivileges=yes`).
- The launcher passes the environment as `env -i HOME=... PATH=... TASKHUB_*=...`, so the runner gets those names only. For `oauth-env` runners, the launcher omits `TASKHUB_RUN_TOKEN`, `TASKHUB_TOKEN`, `TASKHUB_URL`, and `TASKHUB_LLM_URL`, sets `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, and pipes `CLAUDE_CODE_OAUTH_TOKEN` through standard input into `/bin/sh -c` (`read -r S; export ...`) instead of placing it on the `sudo` command line.
- CAUTION: for forwarder runners, the run token is on the `sudo` command line for a short time. Mount `/proc` with `hidepid=2` so other users cannot see it: `proc /proc proc defaults,hidepid=2 0 0` in `/etc/fstab`.

## 4a. Optional bwrap per runner

- Set `"bwrap": true` on a runner in `/etc/taskworker/allow.json` to start it inside bubblewrap (`sandbox.confine_argv`). `bwrap` must be installed and unprivileged user namespaces must work for `taskrun` (check: `sudo -u taskrun bwrap --ro-bind / / --dev /dev --proc /proc echo ok`).
- Effect: root read-only; writes only in the run HOME, the clone and `/tmp`; `/etc/taskworker`, `/var/lib/taskrun`, `/var/lib/taskhub/clones` and `/var/lib/taskhub/logs` are masked except the run's own paths; own pid, IPC, UTS and cgroup namespaces with a fresh `/proc`; all capabilities dropped; `/srv/taskhub`, `/var/lib/taskhub` and `/var/tmp` are masked with empty tmpfs mounts. The network stays shared, so the nft egress rules and the loopback forwarder still apply.
- Use it for runners that have no sandbox of their own (any third-party agent CLI that you do not trust to confine itself). Claude runners already get a sandbox from `claude-managed-settings.json`.
- Rollback: set the flag to `false` and restart `taskworker`.

## 5. nftables egress for `taskrun`

The runner may reach only the LLM forwarder on loopback, the hub, DNS, and (for `oauth-env` runners) `api.anthropic.com`. Extra hosts (for example a package registry) come from `egress_extra` in the project entry. nftables matches IP addresses, so the owner adds the addresses of those hosts to the `extra_v4` set by hand.

Save as `/etc/nftables.d/taskhub.nft` and include it from `/etc/nftables.conf`:

```
table inet taskhub {
  set resolver_v4  { type ipv4_addr; }                # fill with the DNS resolver address
  set hub_v4       { type ipv4_addr; flags interval; } # fill with the hub addresses
  set anthropic_v4 { type ipv4_addr; flags interval; } # filled by deploy/taskhub-egress-refresh.sh
  set google_v4    { type ipv4_addr; flags interval; } # filled by deploy/taskhub-egress-refresh.sh (if present)
  set extra_v4     { type ipv4_addr; flags interval; } # fill from egress_extra of the allowed projects
  chain egress {
    type filter hook output priority 0; policy accept;
    meta skuid != "taskrun" accept
    ct state established,related accept
    oifname "lo" ip daddr 127.0.0.1 tcp dport 18080 accept
    ip daddr @resolver_v4 udp dport 53 accept
    ip daddr @hub_v4 tcp dport 443 accept
    ip daddr @extra_v4 tcp dport 443 accept
    ip daddr @anthropic_v4 tcp dport 443 accept
    ip daddr @google_v4 tcp dport 443 accept
    counter drop
  }
}
```

- Refresh `@anthropic_v4` with `deploy/taskhub-egress-refresh.sh` (runs `getent ahostsv4 api.anthropic.com`, checks each IPv4 address, flushes `@anthropic_v4`, and adds the elements). Pass `--print` to preview the `nft` commands without changes, and validate the file with `sudo nft -c -f /etc/nftables.d/taskhub.nft`.
- `18080` is the default forwarder port (`worker/forwarder.py` `DEFAULT_PORT`). Change both together.
- The git host is not on the list: the clone has no remote.
- IPv6: the rule table is `inet`, so the default drop covers IPv6 too. Add `ip6 daddr` rules only when the hub uses IPv6 only.
- The worker check (`ready.py` item 5) reads `nft list ruleset` and looks for `taskrun`. That command needs root or `CAP_NET_ADMIN`. If it fails for `taskworker`, make sure the drop-in of section 4 is active (open item for T066).

## 6. Forwarder and runner CLIs

- `oauth-env` runners do not use the forwarder. The launcher omits `TASKHUB_LLM_URL` from their environment, and they connect to `api.anthropic.com:443` via `@anthropic_v4` with `CLAUDE_CODE_OAUTH_TOKEN` read from stdin.
- Production status: `main()` does not wire or start the forwarder, so only `oauth-env` runs work in production today. For forwarder runners, the run token stays on the `sudo` command line, and the `hidepid=2` caution applies.
- For forwarder runners, the wrapper runs the forwarder on 127.0.0.1 (`worker/forwarder.py`): upstream base URL, key header (`x-api-key` or `Authorization`) and key file `/etc/taskworker/llm-key`. If it cannot start, the worker must not claim.
- Configure each forwarder runner CLI (`claude`, `pi`) to use `TASKHUB_LLM_URL` as its API base URL and a dummy key. No real LLM key is readable by `taskrun`.
- Install each runner CLI where `taskrun` can run it (`/usr/local/bin` or `/usr/bin`; the runner `PATH` is `/usr/local/bin:/usr/bin:/bin`). A runner that needs more is added to its adapter, not granted by widening the sandbox.

## 7. Claude token

- Generate the subscription token as the owner with `claude setup-token`. It prints the token to terminal stdout only and writes no file to disk.
- Install it on the worker host (paste the token, press Enter, then Ctrl+D):

```sh
sudo bash -c 'umask 077; cat > /etc/taskworker/claude-token && chown taskworker:taskworker /etc/taskworker/claude-token'
```

- Rotate the token once a year, or right after any `Run blocked` alert.
- Revoke test: steps are not documented by Anthropic. Test revocation before live use and record what works.
- Managed settings file: `deploy/claude-managed-settings.json` turns the `claude` sandbox on and fails closed. Do NOT copy it to `/etc/claude-code/managed-settings.json` until all of these are true (otherwise every `claude` run on the host fails):
  1. `bubblewrap` and `socat` are installed.
  2. `/var/lib/taskhub`, `/var/lib/taskhub/clones` and `/var/lib/taskrun` are mode 0755, so the sandboxed `claude` user can traverse them. Run and clone folders stay 0700. Confirm with `stat`.
  3. Know the limit: the sandbox can leave junk files (`.env*`, `.npmrc`, `package.json`, `node_modules`, `.claude`, `.gitmodules`) in the clone, and `worker/stepmode.py` stages with `git add -A`. The push gate and the scrubber are the controls. See the open items in `docs/threat-model.md`.
  4. `worker/tests/sandbox_test.sh` passes on your host layout.
  5. No other `claude` user on the host (for example your own login) needs `claude` without a sandbox. `failIfUnavailable` makes `claude` refuse to start if a dependency is missing.
- CAUTION: `/etc/claude-code/managed-settings.json` applies to every user of `claude` on the host. `Read(...)` deny rules do not block `Bash`, so UNIX modes `0600` on `/etc/taskworker/*` stay the boundary for files. `hidepid=2` on `/proc` hides the processes of OTHER users only. It is not a boundary against a read by the same uid: a `Bash` child of `claude` that runs as `taskrun` can read `/proc/<ppid>/environ` of its parent. The box test of 2026-11-16 confirmed the read without the scrub. In a scratch layout with 0755 parents, the sandbox hides the parent environ (own PID namespace, 0 environs hold the token). The sandbox is the guard; `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` alone is not enough.
- Known limit: the wrapper pushes the run branch with its own deploy key, outside the `taskrun` egress firewall. The push path (commits, `log_tail`, stdout tail, status events) is therefore an exfiltration channel. The scrub matches registered tokens and fragments only. A token that an agent encodes (base64, hex, reversed, or split) is NOT detected.

### Push gate (`worker/pushgate.py`, called from `worker/push.py`)

The gate runs after the quarantine fetch and before the push. It reads every new object: blobs (also in merge diffs), trees, commit objects with all headers, tag objects, paths, commit messages, and the bundle ref and branch names.

| Verdict | Cause | Result |
|---|---|---|
| hard hit | A registered secret in any known form, or a token shaped string | The run is rejected, the bundle is deleted, the leak alert is sent |
| hold | High entropy added text, binary over 4 MiB, unreadable or encrypted archive, decode limit, odd commit header, gate error | The run finishes `failed` with a fixed reason, ntfy sends `push held for review`, nothing is pushed |

- Known-secret forms: raw, upper, lower, reversed, rot13, hex (both cases), base64 at 3 alignments (standard and urlsafe), and any 16 character window after separators are stripped.
- Decode and rescan to depth 3: base64, hex, percent escapes, backslash-x escapes, gzip, zlib, bz2, xz, zip, tar. A deeper level is a hold.
- After a leak or hold the wrapper runs `git gc --prune=now` on the bare repo, so the quarantined objects do not stay on disk.
- Entropy hold: a run of 64 or more base64 characters, mixed case and digits, entropy of 4.5 bits or more, few separators. Only lines ADDED by the new commits count. Lockfiles are exempt from the entropy rule only. Empty files never hold.
- Optional: if `gitleaks` is on `PATH`, the wrapper runs it over the new blobs. It is skipped without error when absent.
- A hold needs a human: read the diff in the bare repo, then re-run or push by hand.

The gate cannot catch:

- A secret that the agent encrypts or XORs with a key the agent picks.
- Steganography, or a secret written as words.
- A fragment shorter than 16 characters, or a secret split over many pushes.
- A high entropy blob that stays under the entropy threshold (short runs, or text with many separators).
- A leak through any other channel (`log_tail`, stdout tail, status events): the scrub matches registered tokens and fragments only.

## 8. Check the host

1. Start the worker once with `systemctl start taskworker` and read `journalctl -u taskworker`.
2. Run `sh worker/tests/sandbox_test.sh <hub-url> 18080` as `taskworker` while the forwarder runs. It must print `0 failed`.
3. Confirm `th agent contract` runs as `taskrun`.
