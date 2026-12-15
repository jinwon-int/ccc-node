#!/usr/bin/env bash
# Tests for github-item-watch.py (#3102 stage 3) — hermetic, no network.
# A stub `gh` on PATH answers from a fixture file and records its argv. Covers
# the CLI exit codes agent-cron reads (0 quiet, 1 report, 2 usage), the line
# shapes, the owner-only state file, that gh stderr is never echoed, and that
# the only gh call is a read (`api graphql` with a query). Then runs the python
# unit suite.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WATCH="$ROOT/scripts/github-item-watch.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/gh" <<'STUB'
#!/usr/bin/env bash
# Test stub: record argv; answer from $STUB_DIR/answer.json or fail with STUB_RC.
printf '%s\n' "$@" >> "$STUB_DIR/gh-argv"
if [ -n "${STUB_RC:-}" ]; then echo "HTTP 401: Bad credentials STDERR-SENTINEL" >&2; exit "$STUB_RC"; fi
cat "$STUB_DIR/answer.json"
STUB
chmod +x "$BIN/gh"
export STUB_DIR="$TMP" PATH="$BIN:$PATH"

answer() {  # $1 state, $2 comments
  printf '{"data":{"repository":{"issueOrPullRequest":{"__typename":"PullRequest","state":"%s","reviewDecision":null,"labels":{"nodes":[]},"comments":{"totalCount":%s,"nodes":[]},"body":"BODY-SENTINEL"}}}}' "$1" "$2" > "$TMP/answer.json"
}
STATE="$TMP/state/watch.json"
W() { python3 "$WATCH" --target example-org/example-repo#7 --state-file "$STATE" --fail-runs 2; }

answer OPEN 0
out=$(W 2>"$TMP/err"); rc=$?
ok "first run is a quiet baseline" '[ "$rc" = 0 ] && [ "$out" = "BASELINE example-org/example-repo#7 kind=pr state=OPEN labels=0 comments=0 review=-" ]'
ok "state file is owner-only" '[ "$(stat -c %a "$STATE")" = 600 ]'
ok "no body in the state file" '! grep -q BODY-SENTINEL "$STATE"'
ok "the only gh call is a read" '[ "$(sed -n 1,2p "$TMP/gh-argv" | tr "\n" " ")" = "api graphql " ] && ! grep -qx -- "-X" "$TMP/gh-argv" && ! grep -q mutation "$TMP/gh-argv"'

out=$(W); rc=$?
ok "unchanged is quiet" '[ "$rc" = 0 ] && [ "$out" = "UNCHANGED example-org/example-repo#7" ]'

answer MERGED 1
out=$(W); rc=$?
ok "a change exits 1 with one line" '[ "$rc" = 1 ] && [ "$out" = "CHANGED example-org/example-repo#7 state OPEN->MERGED; comments 0->1 last=-" ]'
out=$(W); rc=$?
ok "the same change does not page twice" '[ "$rc" = 0 ]'

out=$(STUB_RC=1 W 2>"$TMP/err"); rc=$?
ok "first failed read is quiet" '[ "$rc" = 0 ] && [ "$out" = "READ-FAILED example-org/example-repo#7 reason=auth runs=1/2" ]'
out=$(STUB_RC=1 W 2>>"$TMP/err"); rc=$?
ok "threshold failed read reports" '[ "$rc" = 1 ]'
ok "gh stderr is never echoed" '! grep -q STDERR-SENTINEL "$TMP/err" && ! printf "%s" "$out" | qgrep STDERR-SENTINEL'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out=$(W); rc=$?
ok "recovery reports once" '[ "$rc" = 1 ] && printf "%s\n" "$out" | qgrep -x "RECOVERED example-org/example-repo#7 after 2 failed reads"'

python3 "$WATCH" --target not-a-target --state-file "$STATE" >/dev/null 2>"$TMP/err"; rc=$?
ok "bad target is a usage error" '[ "$rc" = 2 ] && grep -q "owner/repo#N" "$TMP/err"'
python3 "$WATCH" --target example-org/example-repo#8 --state-file "$STATE" >/dev/null 2>"$TMP/err"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "another target's state file is refused" '[ "$rc" = 2 ] && grep -q "belongs to" "$TMP/err"'

if PYTHONDONTWRITEBYTECODE=1 python3 "$ROOT/scripts/github_item_watch_test.py" >"$TMP/unit.out" 2>&1; then
  pass=$((pass+1))
else
  fail=$((fail+1)); echo "FAIL: python unit suite"; tail -20 "$TMP/unit.out"
fi

echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
