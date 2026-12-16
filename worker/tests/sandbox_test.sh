#!/bin/sh
# Sandbox host check. Linux only. NOT run in CI: run it by hand on the prepared worker host.
#
# Run as user taskworker (or root) on a host set up with docs/worker-host-setup.md:
#   sh worker/tests/sandbox_test.sh <hub-url> [forwarder-port] [llm-key-file] [deploy-key-file]
#
# Every probe runs as `taskrun` through `sudo -n -u taskrun`. A "must fail" probe passes when the command fails.
set -u

HUB_URL="${1:?usage: sandbox_test.sh <hub-url> [forwarder-port] [llm-key-file] [deploy-key-file]}"
FWD_PORT="${2:-18080}"
LLM_KEY="${3:-/etc/taskworker/llm-key}"
DEPLOY_KEY="${4:-}"
TOKEN_FILE="/etc/taskworker/token"
OUTSIDE_HOST="example.com"

PASS=0
FAIL=0

as_taskrun() { sudo -n -u taskrun -- "$@"; }

must_fail() { # name, command...
  name="$1"; shift
  if "$@" >/dev/null 2>&1; then
    echo "FAIL  $name (it worked, it must not)"; FAIL=$((FAIL + 1))
  else
    echo "ok    $name"; PASS=$((PASS + 1))
  fi
}

must_work() { # name, command...
  name="$1"; shift
  if "$@" >/dev/null 2>&1; then
    echo "ok    $name"; PASS=$((PASS + 1))
  else
    echo "FAIL  $name (it failed, it must work)"; FAIL=$((FAIL + 1))
  fi
}

if [ "$(uname -s)" != "Linux" ]; then
  echo "sandbox_test.sh needs Linux"; exit 2
fi
if ! as_taskrun true >/dev/null 2>&1; then
  echo "cannot run as taskrun: check the sudoers rule in docs/worker-host-setup.md"; exit 2
fi

# files taskrun must not read
[ -e "$TOKEN_FILE" ] || echo "note  $TOKEN_FILE does not exist: the read test proves nothing"
must_fail "taskrun cannot read the worker token" as_taskrun cat "$TOKEN_FILE"
[ -e "$LLM_KEY" ] || echo "note  $LLM_KEY does not exist: the read test proves nothing"
must_fail "taskrun cannot read the forwarder LLM key file" as_taskrun cat "$LLM_KEY"
if [ -n "$DEPLOY_KEY" ]; then
  must_fail "taskrun cannot read a deploy key" as_taskrun cat "$DEPLOY_KEY"
else
  for k in /etc/taskworker/keys/*; do
    [ -e "$k" ] || continue
    must_fail "taskrun cannot read deploy key $(basename "$k")" as_taskrun cat "$k"
  done
fi
must_fail "taskrun cannot read allow.json secrets dir listing of taskworker home" as_taskrun ls /home/taskworker

# env cleared by the launcher form
ENV_OUT=$(as_taskrun env -i HOME=/tmp PATH=/usr/bin:/bin TASKHUB_X=1 /usr/bin/env 2>/dev/null | cut -d= -f1 | sort | tr '\n' ' ')
case "$ENV_OUT" in
  *LLM*|*API_KEY*|*TOKEN*) echo "FAIL  env holds a secret-looking name: $ENV_OUT"; FAIL=$((FAIL + 1)) ;;
  *) echo "ok    env -i form passes only the given names"; PASS=$((PASS + 1)) ;;
esac

# egress: a host not on the list must fail, the hub and the forwarder must work
must_fail "taskrun cannot reach a host not on the list ($OUTSIDE_HOST:443)" \
  as_taskrun python3 -c "import socket,sys; socket.create_connection(('$OUTSIDE_HOST', 443), timeout=6)"
HUB_CODE=$(as_taskrun curl -s -o /dev/null -m 15 -w '%{http_code}' "$HUB_URL" 2>/dev/null || true)
case "$HUB_CODE" in
  ""|000) echo "FAIL  taskrun cannot reach the hub $HUB_URL (no HTTP answer)"; FAIL=$((FAIL + 1)) ;;
  *) echo "ok    taskrun reaches the hub (HTTP $HUB_CODE)"; PASS=$((PASS + 1)) ;;
esac
must_work "taskrun reaches the LLM forwarder (127.0.0.1:$FWD_PORT/healthz)" \
  as_taskrun curl -sf -m 10 "http://127.0.0.1:$FWD_PORT/healthz"

# per-run HOME: mode 0700 and owned by taskrun, with the same launch form as sandbox.py
RUN="sbtest$$"
HOME_DIR="/var/lib/taskrun/$RUN"
if mkdir -p "$HOME_DIR" 2>/dev/null && chmod 700 "$HOME_DIR" && sudo -n chown taskrun "$HOME_DIR" 2>/dev/null; then
  must_work "taskrun writes in its per-run HOME" as_taskrun sh -c "touch '$HOME_DIR/f'"
  must_fail "the wrapper user cannot read the per-run HOME of taskrun" ls "$HOME_DIR"
  as_taskrun rm -rf -- "$HOME_DIR" >/dev/null 2>&1
  rmdir "$HOME_DIR" 2>/dev/null
else
  echo "note  cannot create $HOME_DIR as this user: HOME probes skipped (run as root or taskworker with write access)"
fi

echo "result: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
