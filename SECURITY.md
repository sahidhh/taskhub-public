# Security policy

## Report a vulnerability

Do not open a public issue for a security problem.

1. Open the **Security** tab of this repository.
2. Select **Report a vulnerability** (GitHub private vulnerability reporting).
3. Describe the problem, the steps to reproduce it, and the version or commit.

I try to give a first answer within 7 days. This is a small project with one maintainer. There is no bug bounty.

## Supported versions

Only the latest commit on `main` and the latest tagged release get security fixes.

## What is in scope

- `hub/`: token handling, scope checks, SQL, rate and budget logic.
- `worker/`: sandbox, secret scrubber, push gate, egress rules.
- `cli/`: token storage, requests to the hub.
- `apps/android/`: WebView and token bridge, pairing, signing.
- `apps/tui/`: token handling and requests to the hub.

## What is out of scope

- A hub you deploy with a weak token or with the default settings left open on purpose.
- A worker host without the firewall rules in `docs/worker-host-setup.md`.
  The worker runs agent code. The firewall is part of the trust boundary.
- Denial of service by a client that holds a valid token.

Read `docs/threat-model.md` for the trust boundaries, the known limits, and the open items.

## If you find a secret in this repository

Tell us through the private report above. Do not post the value anywhere.
The test vectors that look like keys are fake. They are listed in `.gitleaks.toml`.
