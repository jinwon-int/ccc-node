#!/usr/bin/env bash
# No-network tests for pipefail-grep-q-scan.sh (#3020): new or growing piped
# `grep -q` lines in pipefail test suites fail; progress is locked in.
#
# Fixture lines are assembled at run time (G=grep) so this file never carries
# the pattern it tests, and the repo-wide scan stays clean for it.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

SCAN="$ROOT/scripts/pipefail-grep-q-scan.sh"
G='grep'
PIPED="printf '%s' \"\$out\" | $G -q 'needle'"
PIPED_X="jq -r .id f | $G -qx id1"

new_repo() { # $1 = dir
  mkdir -p "$1/scripts" "$1/t"
  git -C "$1" init -q
  git -C "$1" config user.email t@example.invalid
  git -C "$1" config user.name t
}
commit_all() { git -C "$1" add -A && git -C "$1" commit -qm fixture; }

# --- fixture: one pipefail suite with two hits, one comment, one exempt,
# one qgrep; a non-pipefail suite with a hit; a non-test file with a hit.
R="$TMP/repo"
new_repo "$R"
cat > "$R/t/a.test.sh" <<EOF
#!/usr/bin/env bash
set -uo pipefail
$PIPED
$PIPED_X
# $PIPED
$PIPED  # qgrep-exempt: runs inside a stub
printf '%s' "\$out" | qgrep 'needle'
EOF
cat > "$R/t/nopf.test.sh" <<EOF
#!/usr/bin/env bash
set -u
$PIPED
EOF
cat > "$R/t/helper.sh" <<EOF
#!/usr/bin/env bash
set -o pipefail
$PIPED
EOF
commit_all "$R"

bash "$SCAN" --root "$R" --update-baseline >"$TMP/out" 2>&1
ok "update-baseline exits 0 and reports totals" \
  "qgrep -F '1 files, 2 lines' <'$TMP/out'"
ok "baseline counts only pipefail *.test.sh, non-comment, non-exempt lines" \
  "[ \"\$(grep -vE '^#' '$R/scripts/pipefail-grep-q-baseline.txt')\" = '2 t/a.test.sh' ]"
ok "unchanged tree matches the baseline" \
  "bash '$SCAN' --root '$R' >'$TMP/out' 2>&1 && qgrep 'ok — matches baseline (1 files, 2 lines)' <'$TMP/out'"

# --- GREW: one more piped grep -q in the baselined file fails.
printf '%s\n' "$PIPED" >> "$R/t/a.test.sh"
bash "$SCAN" --root "$R" >"$TMP/out" 2>"$TMP/err"; rc=$?
ok "GREW fails with exit 1" "[ $rc = 1 ]"
ok "GREW is reported with old and new counts" "qgrep -E 'GREW +2 -> +3  t/a.test.sh' <'$TMP/err'"
ok "GREW points at qgrep and the exempt marker" \
  "qgrep -F 'qgrep [flags] PAT' <'$TMP/err' && qgrep -F 'qgrep-exempt' <'$TMP/err'"
git -C "$R" checkout -q -- t/a.test.sh

# --- NEW: a new pipefail suite with a hit fails. The scan reads git-tracked
# files, so the fixture is added to the index (no commit needed).
cat > "$R/t/b.test.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
$PIPED
EOF
git -C "$R" add t/b.test.sh
bash "$SCAN" --root "$R" >"$TMP/out" 2>"$TMP/err"; rc=$?
ok "NEW file fails with exit 1" "[ $rc = 1 ] && qgrep -E 'NEW +1  t/b.test.sh' <'$TMP/err'"
git -C "$R" rm -q --cached t/b.test.sh && rm -f "$R/t/b.test.sh"

# --- the same line marked qgrep-exempt does not count.
cat > "$R/t/c.test.sh" <<EOF
#!/usr/bin/env bash
set -o errexit -o pipefail
$PIPED # qgrep-exempt: bash -c string
EOF
git -C "$R" add t/c.test.sh
ok "qgrep-exempt line in a new file passes" "bash '$SCAN' --root '$R' >'$TMP/out' 2>&1"
git -C "$R" rm -q --cached t/c.test.sh && rm -f "$R/t/c.test.sh"

# --- SHRANK: converting a line to qgrep fails until the baseline is updated.
sed -i "0,/| $G -q 'needle'/s//| qgrep 'needle'/" "$R/t/a.test.sh"
bash "$SCAN" --root "$R" >"$TMP/out" 2>"$TMP/err"; rc=$?
ok "SHRANK fails with exit 1 and asks for --update-baseline" \
  "[ $rc = 1 ] && qgrep -E 'SHRANK +2 -> +1  t/a.test.sh' <'$TMP/err' && qgrep -F -- '--update-baseline' <'$TMP/err'"
bash "$SCAN" --root "$R" --update-baseline >/dev/null 2>&1
ok "after --update-baseline the shrunken tree passes" "bash '$SCAN' --root '$R' >'$TMP/out' 2>&1"

# --- a file converted to zero leaves the baseline (SHRANK to 0, then gone).
sed -i "s/| $G -qx id1/| qgrep -x id1/" "$R/t/a.test.sh"
bash "$SCAN" --root "$R" >"$TMP/out" 2>"$TMP/err"; rc=$?
ok "SHRANK to zero is reported" "[ $rc = 1 ] && qgrep -E 'SHRANK +1 -> +0  t/a.test.sh' <'$TMP/err'"
bash "$SCAN" --root "$R" --update-baseline >"$TMP/out" 2>&1
ok "empty baseline has no entries" "! grep -vE '^#' '$R/scripts/pipefail-grep-q-baseline.txt' | qgrep ."
ok "empty tree passes against the empty baseline" \
  "bash '$SCAN' --root '$R' >'$TMP/out' 2>&1 && qgrep -F '(0 files, 0 lines)' <'$TMP/out'"

# --- guards: missing baseline and non-git root exit 2.
rm -f "$R/scripts/pipefail-grep-q-baseline.txt"
bash "$SCAN" --root "$R" >"$TMP/out" 2>&1; rc=$?
ok "missing baseline exits 2" "[ $rc = 2 ]"
mkdir -p "$TMP/nogit"
bash "$SCAN" --root "$TMP/nogit" >"$TMP/out" 2>&1; rc=$?
ok "non-git root exits 2" "[ $rc = 2 ]"
bash "$SCAN" --bogus >"$TMP/out" 2>&1; rc=$?
ok "unknown option exits 2" "[ $rc = 2 ]"

# --- the real repository matches its committed baseline.
ok "repository matches scripts/pipefail-grep-q-baseline.txt" \
  "bash '$SCAN' --root '$ROOT' >'$TMP/out' 2>&1"

echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
