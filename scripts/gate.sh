#!/usr/bin/env bash
# Release gate. Prints PASS or FAIL with a count of failed checks.
#
# Usage:  bash scripts/gate.sh [--fast] [--no-android]
#   --fast        skip the clean-clone build and tests (secret and identity scans only)
#   --no-android  skip the Gradle build even when a toolchain exists
#
# Environment:
#   GITLEAKS         path to the gitleaks binary (default: gitleaks on PATH)
#   GATE_DENYLIST    file of extra fixed strings that must never appear (one per line,
#                    case-insensitive). Keep that file OUTSIDE this repository.
#   GATE_REQUIRE_DENYLIST=1  fail when GATE_DENYLIST is unset (release runs set this)
#
# Exit code: 0 on PASS, 1 on FAIL.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 2

FAST=0
ANDROID=1
for a in "$@"; do
  case "$a" in
    --fast) FAST=1 ;;
    --no-android) ANDROID=0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

FAILS=0
fail() { echo "  FAIL: $*"; FAILS=$((FAILS + 1)); }
ok() { echo "  ok:   $*"; }
section() { echo; echo "== $*"; }

# Files the scans read: tracked files plus untracked files that are not ignored.
list_files() { git ls-files -co --exclude-standard -z; }

GITLEAKS="${GITLEAKS:-gitleaks}"

# ---------------------------------------------------------------- 1. secrets
section "1. gitleaks"
if ! command -v "$GITLEAKS" >/dev/null 2>&1; then
  fail "gitleaks not found (set GITLEAKS)"
else
  CFG=()
  [ -f .gitleaks.toml ] && CFG=(--config "$ROOT/.gitleaks.toml")
  # Scan only the files that would be committed (not caches or other ignored files).
  GL_DIR="$(mktemp -d)"
  list_files | xargs -0 tar -cf - 2>/dev/null | tar -xf - -C "$GL_DIR"
  if "$GITLEAKS" detect --no-git --source "$GL_DIR" --redact --no-banner "${CFG[@]}" >/dev/null 2>&1; then
    ok "working tree clean (--no-git)"
  else
    fail "gitleaks found something in the working tree (run it by hand with --redact)"
  fi
  rm -rf "$GL_DIR"
  if git rev-parse --verify HEAD >/dev/null 2>&1; then
    if "$GITLEAKS" detect --source . --redact --no-banner "${CFG[@]}" >/dev/null 2>&1; then
      ok "git history clean"
    else
      fail "gitleaks found something in git history"
    fi
  else
    ok "no commit yet, history scan skipped"
  fi
fi

# ----------------------------------------------------- 2. identity and PII grep
section "2. identity, PII and deployment strings"
SCAN_LIST="$(mktemp)"
# NUL-separated list of files to scan (this script is skipped by the regex scans: it holds the regexes).
list_files | tr '\0' '\n' | grep -v -x 'scripts/gate.sh' | tr '\n' '\0' > "$SCAN_LIST"
n_files=$(tr -cd '\0' < "$SCAN_LIST" | wc -c)
if [ "$n_files" -lt 100 ]; then fail "file list has only $n_files entries (wrong directory, or git failed)"; else ok "scanning $n_files files"; fi

# scan_pattern LABEL ERE [EXCLUDE_ERE]
# The regex must match the whole suspicious token. EXCLUDE_ERE is tested against the matched
# text only, never against the rest of the line, so one harmless word cannot hide a real hit.
scan_pattern() {
  local label="$1" re="$2" excl="${3:-}" out hits
  out="$(xargs -0 -a "$SCAN_LIST" grep -I -n -o -E -- "$re" 2>/dev/null || true)"
  if [ -n "$excl" ] && [ -n "$out" ]; then
    out="$(printf '%s\n' "$out" | grep -v -E -- "^[^:]+:[0-9]+:($excl)$" || true)"
  fi
  if [ -n "$out" ]; then
    hits=$(printf '%s\n' "$out" | wc -l)
    # Print location only, never the matched text.
    printf '%s\n' "$out" | cut -d: -f1,2 | sort -u | head -8 | sed 's/^/    /'
    fail "$label: $hits hit(s) (file:line above, text hidden)"
  else
    ok "$label"
  fi
}

scan_pattern "Windows user paths" 'C:[\\/]+Users[\\/][^\\/"'"'"' ]*' '[\\/](<[^>]*>|%[A-Za-z]+%|\$[A-Za-z{(]*|Public|you|example|user|name|USERNAME)$'
scan_pattern "home-dir paths of a person" '/(home|Users)/[A-Za-z][A-Za-z0-9_.-]*' '/(home|Users)/(you|user|example|runner|taskrun|taskworker|name|me|USER|\.\.\.)'
scan_pattern "workers.dev hostnames" '[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev' '.*(example|your-|subdomain).*'
scan_pattern "D1 database ids" 'database_id[[:space:]]*=[[:space:]]*"[0-9a-fA-F-]{32,36}"'
scan_pattern "tailnet names" '[a-z0-9-]+\.ts\.net'
scan_pattern "ntfy.sh topics" 'ntfy\.sh/[A-Za-z0-9_-]{4,}' 'ntfy\.sh/(your|example|topic).*'
scan_pattern "email addresses" '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' '.*(noreply|no-reply|@evil|\.example|example\.(com|org)|\.invalid|\.test|@x\.iam|\.iam\.gserviceaccount|group\.calendar|git@github\.com)|you@.*'
scan_pattern "private and LAN IP addresses" '(192\.168|10\.[0-9]+|172\.(1[6-9]|2[0-9]|3[01])|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7]))\.[0-9]+\.[0-9]+' '(192\.168\.(0|1)\.(1|0|100|2)|10\.0\.0\.[0-9]+)'
scan_pattern "claude.ai session urls" 'claude\.ai/code/session'
scan_pattern "named time zones" '(Asia|Europe|America|Africa|Australia|Pacific|Atlantic|Indian)/[A-Z][A-Za-z_]+' 'Europe/Berlin'
scan_pattern "github accounts in urls" 'github\.com[:/][A-Za-z0-9-]+/[A-Za-z0-9._?=-]+' '.*(OWNER|<|your|gradle|gitleaks|actions/|example|YOU|sponsor|ImranR98/Obtainium).*'
scan_pattern "private spec section refs" '(spec|SPEC) ?.{0,2}[0-9]+\.[0-9]+' 'spec-[0-9].*'

if [ -n "${GATE_DENYLIST:-}" ] && [ -f "$GATE_DENYLIST" ]; then
  DL="$(mktemp)"; tr -d '\r' < "$GATE_DENYLIST" | grep -v '^$' > "$DL"
  # Binary files are scanned too (-a). The gate script itself is scanned here.
  { cat "$SCAN_LIST"; printf 'scripts/gate.sh\0'; } > "$SCAN_LIST.all"
  out="$(xargs -0 -a "$SCAN_LIST.all" grep -a -n -i -F -f "$DL" 2>/dev/null | cut -d: -f1,2 || true)"
  if [ -n "$out" ]; then
    printf '%s\n' "$out" | sort -u | head -8 | sed 's/^/    /'
    fail "private denylist (content): $(printf '%s\n' "$out" | wc -l) hit(s) (file:line above, text hidden)"
  else
    ok "private denylist content ($(grep -c . "$DL") entries, binary files included)"
  fi
  names="$(tr '\0' '\n' < "$SCAN_LIST.all" | grep -i -F -f "$DL" || true)"
  if [ -n "$names" ]; then
    printf '%s\n' "$names" | head -8 | sed 's/^/    name: /'
    fail "private denylist (file names): $(printf '%s\n' "$names" | wc -l) hit(s)"
  else
    ok "private denylist file names"
  fi
  if python "$ROOT/scripts/gate_decode.py" "$DL" < "$SCAN_LIST.all"; then
    ok "private denylist (decoded: \\u, \\x, %XX, base64)"
  else
    fail "private denylist found after decoding"
  fi
  rm -f "$DL" "$SCAN_LIST.all"
elif [ "${GATE_REQUIRE_DENYLIST:-1}" = "1" ] && [ "${CI:-}" != "true" ]; then
  fail "GATE_DENYLIST is not set (private strings were not checked). In CI this check is skipped."
else
  echo "  note: GATE_DENYLIST not set, private strings not checked"
fi
rm -f "$SCAN_LIST"

# ------------------------------------------------------ 3. forbidden files
section "3. forbidden files"
bad=0
while IFS= read -r -d '' f; do
  case "$f" in
    apps/android/gradle/wrapper/gradle-wrapper.jar) ;;
    *box-observed-config*|*baseline.json|*.tgz|*.tar|*.tar.gz|*.zip|*.jks|*.keystore|*.p12|*.pem|*.pfx|*.apk|*.aab|*.class|*.jar|*.db|*.sqlite|*.log|*.har|*.bundle|*.key|*id_rsa*|*id_ed25519*|.npmrc|*/.npmrc|.netrc|*.DS_Store|\
    *keystore.properties|*local.properties|*.env|*.dev.vars|.dev.vars|*/.dev.vars|\
    *ntkanban-cache.json|*ntkanban-state.json|*ntkanban-error.log|HANDOFF.md|*/HANDOFF.md|\
    .agent/*|.scratch/*|*/.scratch/*|*review-2026-11-16*|*.pyc|*/build/*|*/.gradle/*|*/.kotlin/*)
      echo "    $f"; bad=$((bad + 1)) ;;
  esac
done < <(list_files)
if [ "$bad" -gt 0 ]; then fail "forbidden files: $bad"; else ok "no forbidden file"; fi

links=0
while IFS= read -r -d '' f; do
  [ -L "$f" ] && { echo "    symlink: $f"; links=$((links + 1)); }
done < <(list_files)
if [ "$links" -gt 0 ]; then fail "symbolic links: $links"; else ok "no symbolic link"; fi

big=0
while IFS= read -r -d '' f; do
  [ -f "$f" ] || continue
  sz=$(wc -c < "$f")
  if [ "$sz" -gt 1500000 ]; then echo "    $f ($sz bytes)"; big=$((big + 1)); fi
done < <(list_files)
if [ "$big" -gt 0 ]; then fail "files over 1.5 MB: $big (check each is intended)"; else ok "no oversized file"; fi

draft=0
while IFS= read -r -d '' f; do
  case "$f" in */fixtures/*) ;; *) continue ;; esac
  [ -f "$f" ] || continue
  if grep -a -q -i -E 'owner review|LOCKED \(final|Decided 20[0-9][0-9]-' "$f"; then echo "    $f"; draft=$((draft + 1)); fi
done < <(list_files)
if [ "$draft" -gt 0 ]; then fail "large fixture looks like a real internal document: $draft"; else ok "no internal document in fixtures"; fi

section "3a. workflows and deploy files"
wf=0
for f in .github/workflows/*.yml; do
  [ -f "$f" ] || continue
  if grep -n -E '^[[:space:]]*run:.*\$\{\{' "$f" >/dev/null; then echo "    expression inside run: in $f"; wf=$((wf + 1)); fi
  if grep -n -E 'pull_request_target|workflow_run' "$f" >/dev/null; then echo "    privileged trigger in $f"; wf=$((wf + 1)); fi
  if grep -n -E 'uses: *[^@ ]+@' "$f" | grep -v -E '@[0-9a-f]{40}( |$)' >/dev/null; then echo "    action not pinned to a commit SHA in $f"; wf=$((wf + 1)); fi
done
if [ "$wf" -gt 0 ]; then fail "workflow problems: $wf"; else ok "workflows: no expression in run:, no privileged trigger, actions pinned"; fi
miss_user=0
for u in $(grep -h '^User=' deploy/*.service 2>/dev/null | cut -d= -f2 | sort -u); do
  grep -q -E "useradd.*[[:space:]]$u([[:space:]]|$)" docs/*.md || { echo "    unit user $u has no useradd step in docs/"; miss_user=$((miss_user + 1)); }
done
if [ "$miss_user" -gt 0 ]; then fail "systemd unit users not documented: $miss_user"; else ok "every systemd unit user has a documented useradd step"; fi

section "3b. required files"
miss=0
for f in LICENSE README.md SECURITY.md CONTRIBUTING.md .github/workflows/ci.yml docs/threat-model.md; do
  if [ -e "$f" ]; then ok "$f"; else echo "    missing $f"; miss=$((miss + 1)); fi
done
[ "$miss" -gt 0 ] && fail "required files missing: $miss"

section "3c. git state"
# Two groups. Before the first push (no remote): the export must be one clean commit.
# On the machine that publishes (GATE_DENYLIST set): every commit in the history must be free of
# private identity. CI and contributor clones skip both: a pull request may come from any author.
PUBLISHER=0
[ -n "${GATE_DENYLIST:-}" ] && [ -f "$GATE_DENYLIST" ] && [ "${CI:-}" != "true" ] && PUBLISHER=1
UNPUBLISHED=0
[ -z "$(git remote)" ] && [ "${CI:-}" != "true" ] && UNPUBLISHED=1
if [ "$PUBLISHER" -eq 1 ] || [ "$UNPUBLISHED" -eq 1 ]; then
cfg_email="$(git config user.email || true)"
case "$cfg_email" in
  *@users.noreply.github.com) ok "git config user.email is a GitHub noreply address" ;;
  *) fail "git config user.email is not a GitHub noreply address" ;;
esac
[ -n "$(git config user.name || true)" ] && ok "git config user.name is set" || fail "git config user.name is empty"
else
  echo "  note: publisher checks skipped (CI or contributor clone)"
fi
if git rev-parse --verify HEAD >/dev/null 2>&1; then
  if [ "$PUBLISHER" -eq 1 ]; then
    bad_id=$(git log --format='%ae%n%ce' | sort -u | grep -c -v -E '(@users\.noreply\.github\.com|^noreply@github\.com)$' || true)
    [ "$bad_id" -eq 0 ] && ok "history: every author and committer is a noreply address" || fail "history: $bad_id address(es) that are not GitHub noreply"
    if git log --format=%B | grep -q -i -E 'claude\.ai|session_'; then fail "history: a commit message holds a session URL or id"; else ok "history: no session URL or id in commit messages"; fi
  fi
  if [ "$UNPUBLISHED" -eq 1 ]; then
  n=$(git rev-list --count HEAD)
  [ "$n" -eq 1 ] && ok "single commit" || fail "expected 1 commit, found $n"
  [ -z "$(git tag)" ] && ok "no tags" || fail "tags exist"
  [ -z "$(git branch --list | grep -v -E '^\* main$|^  main$' || true)" ] && ok "only branch main" || fail "extra branches exist"
  em=$(git log -1 --format=%ae); cm=$(git log -1 --format=%ce)
  case "$em" in *@users.noreply.github.com) ok "noreply author" ;; *) fail "author is not a GitHub noreply address" ;; esac
  case "$cm" in *@users.noreply.github.com) ok "noreply committer" ;; *) fail "committer is not a GitHub noreply address" ;; esac
  [ "$(git log -1 --format='%an <%ae>')" = "$(git log -1 --format='%cn <%ce>')" ] && ok "author equals committer" || fail "author differs from committer"
  if git log -1 --format=%B | grep -q -i -E 'co-authored-by|claude|session_|https?://'; then
    fail "commit message holds a trailer or URL (review it by hand: git log -1)"
  else ok "commit message has no trailer or URL"; fi
  else
    echo "  note: first-export checks skipped (a remote is configured, or CI)"
  fi
  # Scan the COMMITTED tree, not the working tree (catches files added with git add -f).
  if [ -n "${GATE_DENYLIST:-}" ] && [ -f "$GATE_DENYLIST" ]; then
    DL="$(mktemp)"; tr -d '\r' < "$GATE_DENYLIST" | grep -v '^$' > "$DL"
    if git grep -a -q -i -F -f "$DL" HEAD -- . 2>/dev/null; then fail "committed tree matches the private denylist"; else ok "committed tree: denylist clean"; fi
    if git ls-tree -r --name-only HEAD | grep -q -i -F -f "$DL"; then fail "a committed file name matches the denylist"; else ok "committed file names: denylist clean"; fi
    if git log -1 --format='%an%n%ae%n%cn%n%ce%n%B' | grep -q -i -F -f "$DL"; then
      echo "  note: commit metadata matches the denylist (expected only when you commit under your own GitHub handle)"
    fi
    rm -f "$DL"
  fi
  if git ls-tree -r HEAD | awk '$1=="120000"{f=1} END{exit !f}'; then fail "a committed symlink exists"; else ok "no committed symlink"; fi
else
  echo "  note: no commit yet (post-commit checks run after the final commit)"
fi

# ----------------------------------------------------------- 4. clean clone
if [ "$FAST" -eq 1 ]; then
  section "4. build and tests: SKIPPED (--fast)"
else
  section "4. clean copy: install, lint, build, test"
  # A fresh folder under the system temp dir: no sibling repos exist next to it.
  CLEAN="$(mktemp -d)"
  trap 'rm -rf "$CLEAN"' EXIT
  list_files | xargs -0 tar -cf - 2>/dev/null | tar -xf - -C "$CLEAN"
  cd "$CLEAN" || exit 2

  run() { # run LABEL CMD...
    local label="$1"; shift
    if "$@" > "$CLEAN/.gate-step.log" 2>&1; then ok "$label"; else
      fail "$label (last lines below)"; tail -15 "$CLEAN/.gate-step.log" | sed 's/^/      /'
    fi
  }
  unset TASKS_DIR

  run "hub: npm ci" bash -c 'cd hub && npm ci --ignore-scripts'
  run "hub: typecheck" bash -c 'cd hub && npm run typecheck'
  run "hub: vitest" bash -c 'cd hub && npm test'
  run "schema: generated files up to date" python -I schema/gen.py --check
  # Lint: fail on errors only (syntax errors, undefined names). Style warnings do not fail the gate.
  if python -m ruff --version >/dev/null 2>&1; then
    run "python: ruff (errors only)" python -m ruff check --select E9,F63,F7,F82 .
  elif python -m pyflakes --version >/dev/null 2>&1; then
    run "python: pyflakes (undefined names and syntax errors only)" bash -c 'python -m pyflakes cli worker schema export tools tests apps/tui apps/android/tools 2>&1 | grep -E "undefined name|syntax error|invalid syntax|unable to detect" && exit 1 || exit 0'
  else
    fail "no linter installed (pip install ruff or pyflakes)"
  fi
  # pytest exit 5 = nothing collected (tests/ holds only the opt-in e2e run): not a failure.
  # A failing run is repeated once for the failed tests only, one process at a time. Tests that
  # start many git processes are sensitive to load; a retry that passes is reported, not hidden.
  pytest_pkg() {
    local pkg="$1" code
    python -m pytest -q -n 4 "$pkg" > "$CLEAN/.gate-step.log" 2>&1; code=$?
    if [ $code -eq 0 ] || [ $code -eq 5 ]; then ok "python: pytest $pkg"; return; fi
    if python -m pytest -q --lf -p no:xdist "$pkg" > "$CLEAN/.gate-retry.log" 2>&1; then
      ok "python: pytest $pkg (passed on serial retry of the failed tests; see note)"
      echo "      note: first run failed: $(grep -E '^FAILED' "$CLEAN/.gate-step.log" | head -3 | tr '
' ' ')"
    else
      fail "python: pytest $pkg (last lines below)"; tail -15 "$CLEAN/.gate-retry.log" | sed 's/^/      /'
    fi
  }
  for pkg in schema cli worker export tools tests; do
    [ -d "$pkg" ] || continue
    pytest_pkg "$pkg"
  done
  if [ -d apps/tui ]; then
    run "tui: unittest" bash -c 'cd apps/tui && python -m unittest discover -q'
    run "tui: starts (--help)" bash -c 'cd apps/tui && python -m ntkanban --help'
  fi
  if [ -d apps/android ]; then
    if [ "$ANDROID" -eq 1 ] && { [ -n "${ANDROID_HOME:-}" ] || [ -n "${ANDROID_SDK_ROOT:-}" ]; }; then
      run "android: node tests" bash -c 'cd apps/android && node --test test/*.test.js'
      run "android: unit tests + debug build" bash -c 'cd apps/android && ./gradlew --no-daemon testDebugUnitTest assembleDebug'
    else
      echo "  note: Android SDK not found or --no-android: Gradle build NOT proven by this run"
      [ -d apps/android/test ] && run "android: node tests" bash -c 'cd apps/android && node --test test/*.test.js'
    fi
  fi
  cd "$ROOT" || exit 2
fi

# ------------------------------------------------------------------- result
echo
if [ "$FAILS" -eq 0 ]; then
  echo "GATE: PASS (0 failed checks)"
  exit 0
fi
echo "GATE: FAIL ($FAILS failed check(s))"
exit 1
