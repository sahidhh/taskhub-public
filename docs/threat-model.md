# Threat model

This page is for a person who decides whether to trust and deploy this project.
It lists what the project protects, where the trust boundaries are, and what is still weak.
Section 6 is the honest part. Read it before you deploy.

Each claim cites the file that implements it.
A claim marked **unverified** is one the author could not confirm in code.

## 1. Scope and assets

The project has four parts:

- `hub/`: a Cloudflare Worker with a D1 database. It stores tasks and runs.
- `worker/`: a daemon on a Linux host. It claims runs and starts coding agents.
- `cli/`, `apps/tui/`, `apps/android/`: clients that talk to the hub.
- Git remotes: where the agent output is pushed.

| Asset | Where it lives | Why it matters |
|---|---|---|
| Task data (names, bodies, docs, plan bundles) | Hub D1 database, client caches | Can be private or sensitive. The hub operator and Cloudflare can read it. |
| Device tokens | Client devices, hub (as hash only) | A token gives the access of its scope. |
| Worker token | A 0600 file on the worker host | Lets a host claim runs and post results. |
| Run token | Hub (hash), runner process | Lets one agent post events for one run. |
| Model credential | A 0600 file on the worker host, then the runner process | Pays for model use. A leak costs money and quota. |
| Git repositories | Bare repos and a deploy key on the worker host, the git remote | An agent could push bad or secret-bearing commits. |

Out of scope (see `SECURITY.md`): a hub you left open on purpose, a worker host without the firewall,
and denial of service by a client that holds a valid token.

## 2. Trust boundaries

```mermaid
flowchart LR
  subgraph Clients["Client devices (user-owned)"]
    A[Android app]
    C[th CLI / TUI]
    X[export job]
  end
  subgraph CF["Cloudflare"]
    H[Hub Worker + D1]
  end
  subgraph Host["Worker host (one trust domain)"]
    W[taskworker<br/>user taskworker]
    subgraph SB["Agent sandbox"]
      R[runner<br/>user taskrun<br/>optional bwrap]
    end
    N[nft egress rules]
  end
  G[(Git remote)]
  M[Model API]
  T[ntfy]

  A -- "device token" --> H
  C -- "device / owner token" --> H
  X -- "service:export token" --> H
  W -- "worker token (poll, claim)" --> H
  R -- "run token (events only)" --> H
  R -- "model credential" --> M
  W -- "deploy key, push gate" --> G
  H -- "ops alerts" --> T
  W -- "ops alerts" --> T
  N -. "filters taskrun traffic" .- R
```

Boundaries that matter most:

1. Client to hub: a bearer token on every request.
2. Hub to worker: the worker pulls work. The hub never connects into the host.
3. `taskworker` to `taskrun`: the runner is a separate Unix user with a cleared environment.
4. `taskrun` to the network: only nft rules decide where the runner can connect.
5. Worker to git remote: the worker pushes with its own key, outside the runner firewall.

## 3. Token types

All tokens are 32 random bytes in base64url (`hub/src/routes/devices.ts`).
The hub shows a token once and stores only its SHA-256 hash (`hub/src/auth.ts`).

| Kind | Stored as | Lifetime | Scope | Rotation | What a leak allows |
|---|---|---|---|---|---|
| `owner` | Hash in `devices` | Until revoked | Everything, including device admin and delete | `th device rotate` | Full control of the hub data. Can mint more tokens. |
| `device` | Hash in `devices` | Until revoked | Read and write tasks, start runs, list devices. No delete, no plan-bundle upload, no device admin | `th device rotate` | Read all tasks (private too), edit tasks, start runs (see 6k). |
| `web` | Hash in `devices` | Until revoked | Same routes as `device`, but no `GET /v1/devices` and no self-revoke | `th device rotate` | Same as `device`, minus the device list. |
| `worker` | Hash in `devices`. Plain file on the host | Until revoked | Claim, beat, finish and release runs, post notes and events, fetch bundles | `th device rotate` on the host | Claim and finish runs (see 6e). Cannot list tasks. |
| `run` | Hash on the `runs` row | One run, one epoch. Ends when the run stops running | Post events for that one run | Automatic: new token at each claim | Post fake events for one live run, until it ends. |
| `service:export` | Hash in `devices` | Until revoked | `GET /v1/export` | `th device rotate` | Read every task body, private ones too (see 6h). |
| `service:import`, `service:freeze` | Hash in `devices` | Until revoked | Import data; set operations and the freeze error log | `th device rotate` | Write task data through import. |
| `service:calendar`, `service:enrich` | Hash in `devices` | Until revoked | Read tasks and changes without private tasks, bodies or docs. `enrich` can add suggestions | `th device rotate` | Read non-private task metadata. |
| Model credential | Plain 0600 file on the host | Set by the model vendor | Model API use | Rotate with the vendor | Model use at your cost. |

Scope rules are in `hub/src/scopes.ts` (one table, one row per route).
An unknown scope string is denied. A run token is denied on every route except events.

## 4. Controls in place

| Control | What it does | Implemented in |
|---|---|---|
| Hashed tokens | The hub holds only SHA-256 hashes. Nothing logs a token or a hash. | `hub/src/auth.ts` |
| Route scopes | Each route lists the scopes that may call it. A new route has no access until listed. | `hub/src/scopes.ts` |
| Restricted services | Service tokens other than freeze, import and export never see private tasks, bodies or docs. | `hub/src/scopes.ts`, `hub/src/routes/changes.ts` |
| Run token bound to one run and epoch | The run token matches only a run in state `running`. A run token for another run id gets 403. | `hub/src/auth.ts`, `hub/src/routes/run-agent.ts` |
| Epoch fence | Worker writes carry the epoch. A stale epoch is refused. Each claim adds 1 to the epoch and makes a new run token. | `hub/src/routes/run-worker.ts`, `hub/src/routes/run-progress.ts` |
| Revocation | Revoke ends the current and the previous token at once. | `hub/src/auth.ts`, `hub/src/routes/devices.ts` |
| Rotation | Rotate makes a new token. The old one lives 24 h, or ends at once with `immediate`. | `hub/src/routes/devices.ts` |
| Abuse alerts | The hub counts requests and failed auth. It sends an ops alert over 60,000 requests or 50 unauthorized calls a day. | `hub/src/budget.ts` |
| Credential by stdin | The model credential and the run token go to the runner on stdin, not on the command line. See 6d for a gap. | `worker/sandbox.py` |
| Cleared runner environment | The runner starts with `env -i`. It gets `HOME`, `PATH` and `TASKHUB_*` only. No worker token. | `worker/sandbox.py` |
| Sandbox user | The runner is user `taskrun`, with a 0700 per-run `HOME` and a read-only snapshot. | `worker/sandbox.py` |
| bwrap per runner | Optional. Read-only root, tmpfs over worker paths, own pid namespace, all capabilities dropped. | `worker/sandbox.py` (`confine_argv`), `docs/worker-host-setup.md` |
| Egress allow list | nft drops all `taskrun` traffic except the hub, the model API, DNS and listed extras. | `docs/worker-host-setup.md` (section 5) |
| Allow file | `allow.json` lists projects, agents and models. Commands are argv arrays, never shell strings. An invalid file stops the worker. | `worker/allow.py` |
| Check commands pinned | A check must equal the local `allow.json` copy. A hub that sends a different command makes the run release. | `worker/allow.py` (`check_problem`) |
| Scrubber before hub | Every hub POST body is checked for the registered secrets, the token shape and 12-character fragments. A hit stops the post. | `worker/scrub.py` |
| Scrubber before git | The wrapper scans new commits, diffs and paths for the same patterns before it pushes. | `worker/push.py` |
| Push gate | Decodes base64, hex, percent, reversed, rot13 and archives to depth 3. Holds high-entropy or unscannable data for a human. | `worker/pushgate.py` |
| gitleaks second scan | Runs `gitleaks detect` over new blobs when the binary is on `PATH`. A skip is logged. | `worker/pushgate.py` (`gitleaks_scan`) |
| Safe push | The wrapper fetches the expected sha into its own ref (`refs/taskhub/<run>/<epoch>`). It never pushes an agent-chosen ref. It uses `--force-with-lease` and refuses a new root commit. | `worker/push.py` |
| Safe archive extract | Refuses absolute paths, `..`, links that leave the folder, devices and fifos. | `worker/checks.py` (`safe_extract`) |
| Safe snapshot names | Plan bundle file names with `..`, a leading `/`, a backslash or NUL are refused. | `worker/sandbox.py` (`make_snapshot_dir`) |
| Readiness check | The worker checks users, file modes, tools and nft rules before it claims. | `worker/ready.py` |
| WebView lock | File and content access off. Debugging only in a debug build. Links open only for `https`. Page loaded from app assets only. | `apps/android/.../MainActivity.kt` |
| Escaped task text | Hub text is HTML-escaped before it reaches `innerHTML`. | `apps/android/app/src/main/assets/app.js` |
| Keystore token storage | The device token is AES-256-GCM encrypted with a non-exportable Android Keystore key. Backup is off. | `apps/android/.../TokenStore.kt`, `AndroidManifest.xml` |
| Service hardening (minimal) | `PrivateTmp=true`. Secrets read from 0600 files, not from the unit. | `deploy/taskworker.service` |

## 5. Attack scenarios

### Stolen phone token

- Revoke it: `th device revoke NAME`. It stops at once, including a rotated-out token.
- Until then, the thief can read and edit all tasks and start runs. A run starts code on your worker host.
- The thief cannot delete tasks, upload plan bundles, or manage devices. Those need `owner`.
- The token is encrypted at rest with a Keystore key (`TokenStore.kt`). **Unverified:** how a rooted device changes this.

### Stolen worker token

- The thief can claim queued runs and read their bundles. The claim returns task data for that run.
- The thief cannot list tasks, read docs, or delete anything (`hub/src/scopes.ts`).
- Revoke the token, then rotate with `--now`. See 6e for why one token per host matters.

### Prompt-injected repo or agent leaks the model credential

This is the most serious case. The agent process holds the model credential. An injected prompt can try to send it out.

- The hub path: the scrubber blocks literal tokens and fragments (`worker/scrub.py`). It misses encoded forms.
- The git path: the push gate decodes many encodings and holds what it cannot clear (`worker/pushgate.py`).
- The network path: nft drops traffic to other hosts. DNS and shared edge IPs stay open. See 6a.
- The file path: the host file is mode 0600 and not visible to `taskrun`. The runner still gets the credential through stdin.
- The `/proc` path: a child of the agent can read its parent environment. The setup guide says bwrap hides it
  in a test. **Unverified here.** See `docs/worker-host-setup.md`.
- Net effect: a careless or encoded leak is caught. A patient attacker can use the DNS path. Treat the credential as at risk.

### Hostile task markdown in the Android WebView

- Task text is escaped before it enters `innerHTML` (`app.js`). The page loads from `file:///android_asset/`.
- File access and content access are off. External links open in the system browser, `https` only.
- The page has a JavaScript bridge (`TaskBridge.kt`). Script in the page can create tasks, start runs and unpair.
  No bridge method that I read returns the token. **Unverified:** I did not read every bridge method body.
- There is no CSP meta tag. See 6j.

### Malicious plan bundle (tar or path traversal)

- Only an `owner` token can upload a bundle (`hub/src/scopes.ts`).
- The worker writes bundle files into a snapshot folder. Names with `..`, absolute paths, backslashes or NUL are refused
  (`worker/sandbox.py`).
- Archives of project code are extracted with `safe_extract` (`worker/checks.py`).
- **Unverified:** a limit on total extracted size inside `safe_extract`. A cap exists for the archive as a whole (512 MB).

### Compromised hub talks to the worker or the export client

- A hub cannot connect to the worker host. The worker polls.
- A hacked hub can queue runs and send prompts. The agent then runs inside the sandbox and the allow file limits
  which projects, agents and models it can use (`worker/allow.py`).
- A hub cannot change a check command. The worker compares it with the local copy and releases the run on a mismatch.
- The worker never sends its token or the model credential to the hub. The scrubber guards every post.
- **Unverified:** the export client. I did not review how it writes files from hub data, for example against
  path traversal in task names. Run it as a low-privilege user in a dedicated folder.

### Rogue device reading private tasks

- A `device`, `web` or `owner` token reads private tasks by design. A paired device is fully trusted.
- Calendar and enrich tokens do not see private tasks, bodies or docs (`hub/src/routes/changes.ts`).
- If you need a less trusted reader, use a restricted service scope, not `device`.
- A `device` token can list other devices by name and scope (6f). It cannot see their tokens or hashes.

### Flood of unauthenticated requests

- Failed auth is counted. At more than 50 a day the hub sends one ops alert (`hub/src/budget.ts`).
- Nothing in the hub rate limits by caller. **Unverified:** whether Cloudflare rules are set in your account.
- See 6g. Add a Cloudflare rate-limit rule.

## 6. Known limits and open items

Ranked by impact. Fix the first items first.

### a. Egress allow list leaves an exfiltration path (high)

- **Impact:** a prompt-injected agent can send the model credential out through DNS (UDP 53 to the allowed resolver)
  or through the shared Cloudflare edge IPs. The hub sits on those IPs. Other sites on the same IPs share them, and
  nft matches IP addresses, not names. The scrubber cannot see this traffic.
- **Evidence:** the rules in `docs/worker-host-setup.md` section 5 accept `udp dport 53` to the resolver set and
  `tcp dport 443` to IP sets that hold shared addresses.
- **Mitigation:** run a local resolver stub that answers only the allowed names. Give the hub a dedicated IP, or force
  outbound traffic through an SNI-filtering proxy.

### b. The bwrap profile mounts the root read-only, not hidden (medium)

- **Impact:** `--ro-bind / /` means the agent can read any world-readable file on the host. Masks cover only some
  paths: `/etc/taskworker`, `/srv/taskhub`, `/var/tmp`, `/var/lib/taskhub`, and the run, clone and log folders
  (`worker/sandbox.py`, `confine_argv`). The network is shared (no `--unshare-net`).
- **Mitigation:** run the worker on a dedicated host with nothing else on it. Keep other users' data off that host.

### c. `taskworker.service` has minimal hardening (medium)

- **Impact:** the unit sets only `PrivateTmp=true` (`deploy/taskworker.service`). `sudo` needs to work, so
  `NoNewPrivileges` is off. A drop-in adds `CAP_NET_ADMIN` only so the service can run `nft list ruleset`
  (`docs/worker-host-setup.md`, section 4). A bug in the worker has a large reach.
- **Mitigation:** run `systemd-analyze security taskworker.service` and add the directives that do not break the
  `sudo` launch. Candidates, **untested here**: `ProtectKernelTunables`, `ProtectKernelModules`,
  `ProtectControlGroups`, `ProtectClock`, `ProtectHostname`, `LockPersonality`, `RestrictRealtime`,
  `SystemCallArchitectures=native`, and `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`.
  Do not set `CapabilityBoundingSet` so low that `sudo` fails. Drop `CAP_NET_ADMIN` if you skip the nft readiness check.

### d. The run token can show in the process list (medium)

- **Impact:** `ps` shows command lines to every user unless `/proc` is mounted with `hidepid=2`.
- **What changed:** `worker/sandbox.py` (`start`) now sends the run token on stdin and removes it from the
  command line. That fix is only partial. The code does so only when no other secret travels on stdin. When the
  model credential uses stdin (the `oauth-env` path), the run token stays in the `sudo ... env -i` arguments.
  **Unverified:** that the caller passes both in production. I did not read the caller.
- **Docs gap:** `docs/worker-host-setup.md` still says the token is on the command line for forwarder runners only.
- **Mitigation:** mount `/proc` with `hidepid=2`. A run token reaches only one run and ends with it.
  The model credential is not in the command line.

### e. The worker fence is not bound to the claiming device (medium)

- **Impact:** worker routes check the run id, the epoch and a `worker` name from the request body
  (`hub/src/routes/run-worker.ts`). They do not check which token claimed the run. Any `worker`-scope token that
  learns a run id and epoch can beat or finish another worker's run.
- **Mitigation:** use one worker token per host. Treat all worker tokens as one trust domain. Do not give a
  worker token to a less trusted host.

### f. A phone token can list other devices (low)

- **Impact:** `GET /v1/devices` allows `device` scope (`hub/src/scopes.ts`). It returns name, scope, creation
  time, last use, client version, revoke time and project list. It never returns tokens or hashes.
- **Mitigation:** use meaningful but not sensitive device names. Use `web` scope where the list is not needed.

### g. `/v1/health` is open and not rate limited (low to medium)

- **Impact:** the route needs no token (`hub/src/scopes.ts`) and the hub has no rate limit
  (no limiter in `hub/src`). Load from outside can add to the daily request count in `hub/src/budget.ts`.
  Past 60,000 requests, workers and the terminal board get `X-Poll-Seconds: 120` and poll slowly.
  **Unverified:** that the health route is counted. I did not read `hub/src/index.ts`.
- **Mitigation:** add a Cloudflare rate-limit rule on `/v1/*`. Alert on the "Many unauthorized requests" notice.

### h. Export returns private task bodies (medium)

- **Impact:** `GET /v1/export` returns private tasks and their bodies to `service:export` tokens. The export
  client decides what to write (`hub/src/routes/export.ts`). The hub does leave private plan bundles out.
- **Mitigation:** keep export tokens only on the host that runs the export. Use a 0600 token file. Never
  print the token in logs.

### i. Rotation keeps the old token valid for 24 h (low)

- **Impact:** a default rotate leaves the old token working for 24 hours (`hub/src/routes/devices.ts`).
  A stolen token stays useful during that time.
- **Mitigation:** after a suspected leak, run `th device rotate NAME --now`. Or revoke with `th device revoke NAME`.
  Revoke ends both tokens at once.

### j. Android WebView hardening gaps (low)

- **Impact:** the page `apps/android/app/src/main/assets/index.html` has no CSP meta tag. The only protection
  against script injection is the escaping in `app.js`. `AndroidManifest.xml` sets
  `PairActivity` to `android:exported="true"`, so another app on the device can start the pairing screen.
  I found no handling of intent extras in that screen. **Unverified:** the full screen code.
  Another change may fix this later. Check the current manifest.
- **Mitigation:** add a CSP meta tag (`default-src 'self'`, no inline script). Set `PairActivity` to
  `exported="false"` and start it from `MainActivity` only. Install the app from a source you trust.

### k. The sandbox runs agent code with network access (by design)

- **Impact:** the runner executes agent-authored code, and the network is not fully closed. The trust boundary
  of this project is: whoever may create runs may run code on the worker host. The sandbox and nft rules
  reduce the damage. They do not turn untrusted users into safe ones. A `device` token can start runs.
- **Mitigation:** give run-starting tokens only to people you trust with that host. Keep the project list in
  `allow.json` short. Do not run the worker next to other workloads.

## 7. Operator checklist

1. Run the worker on a dedicated host. Put nothing else on it.
2. Install the nft rules from `docs/worker-host-setup.md` section 5 before the first run. Confirm with the readiness check.
3. Close the DNS gap (6a): local resolver stub, or an SNI-filtering proxy.
4. Mount `/proc` with `hidepid=2`. Turn on `"bwrap": true` for every runner that supports it.
5. Run `systemd-analyze security taskworker.service` and add the safe directives.
6. Give each device and host its own token with the smallest scope. Use one worker token per host.
7. Rotate tokens on a schedule. Use `th device rotate NAME --now` after any leak. Revoke devices unused for 60 days (`th device ls`).
8. Decide who may create runs. That person can run code on the worker host. Keep `allow.json` short.
9. Add a Cloudflare rate-limit rule. Subscribe to the ops ntfy topic.
10. Scan your repos for secrets (`gitleaks`, see `.gitleaks.toml`). Install `gitleaks` on the worker host. Back up the D1 database.

## 8. Reporting

Report a vulnerability in private. Do not open a public issue. See [SECURITY.md](../SECURITY.md).
