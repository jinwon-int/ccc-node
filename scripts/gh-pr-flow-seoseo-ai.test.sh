#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HELPER="$ROOT/codex/skills/gh-pr-flow/scripts/approve-via-seoseo-ai.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
# Fixtures supply every CCC_* input this suite needs; ambient harness variables
# from a live node must not reach them (#1023).
ccc_test_reset_hook_env
# The Phase 1 shadow recorder (#2137) would call the local gh after an approval;
# this suite tests the relay contract only, so keep it off (its own suite is
# scripts/delegated-approval-shadow.test.sh).
export CCC_DELEGATED_SHADOW=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
PASS=0
FAIL=0

ok() { PASS=$((PASS + 1)); }
bad() { printf 'FAIL: %s\n' "$1" >&2; FAIL=$((FAIL + 1)); }

mkdir -p "$TMP/bin" "$TMP/review-config"
printf 'test fixture; not a credential\n' >"$TMP/review-config/hosts.yml"
chmod 700 "$TMP/review-config"
chmod 600 "$TMP/review-config/hosts.yml"

cat >"$TMP/bin/ssh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
while [ "${1:-}" = "-o" ]; do shift 2; done
[ "${1:-}" = "seoseo" ] || { echo "unexpected SSH target" >&2; exit 90; }
shift
: >"$MOCK_SSH_MARKER"
exec "$@"
EOF

cat >"$TMP/bin/gh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
[ "${GH_CONFIG_DIR:-}" = "$MOCK_EXPECTED_CONFIG" ] || {
  echo "review gh did not use the isolated config directory" >&2
  exit 91
}
printf '%s\n' "$*" >>"$MOCK_GH_LOG"
if [ "$1 $2" = "api user" ]; then
  printf '%s\n' "${MOCK_ACTOR:-seoseo-ai}"
elif [ "$1" = "api" ] && [[ "$2" == repos/* ]] && [[ " $* " == *" .permissions.push "* ]]; then
  printf '%s\n' "${MOCK_PUSH:-true}"
elif [ "$1" = "api" ] && [[ "$2" == repos/* ]] && [[ " $* " == *" .default_branch "* ]]; then
  printf '%s\n' "${MOCK_DEFAULT_BRANCH:-main}"
elif [ "$1" = "api" ] && [[ "$2" == repos/*/commits/* ]]; then
  # When the head commit was created; an approval must postdate it (#1765).
  printf '%s\n' "${MOCK_HEAD_COMMITTED_AT-2026-09-16T10:23:31Z}"
elif [ "$1" = "api" ] && [[ "$2" == repos/*/rules/branches/* ]]; then
  # Ruleset-required contexts (#2200); "FAIL" simulates an unreadable answer.
  [ "${MOCK_REQUIRED_RULES-[]}" != FAIL ] || exit 1
  printf '%s\n' "${MOCK_REQUIRED_RULES-[]}"
elif [ "$1" = "api" ] && [[ "$2" == repos/*/branches/* ]]; then
  # Classic-protection required contexts via the non-admin branch endpoint (#2200).
  [ "${MOCK_REQUIRED_CLASSIC-[]}" != FAIL ] || exit 1
  printf '%s\n' "${MOCK_REQUIRED_CLASSIC-[]}"
elif [ "$1 $2" = "pr view" ] && [[ " $* " == *" author,baseRefName,state,isDraft,headRefOid,mergeable,reviewRequests,statusCheckRollup "* ]]; then
  jq -n \
    --arg author "${MOCK_AUTHOR:-jinon86}" \
    --arg base "${MOCK_BASE:-main}" \
    --arg head "${MOCK_HEAD:-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}" \
    --arg reviewer "${MOCK_REVIEWER:-seoseo-ai}" \
    '{author:{login:$author},baseRefName:$base,state:"OPEN",isDraft:false,
      headRefOid:$head,mergeable:"MERGEABLE",
      reviewRequests:[{login:$reviewer}],
      statusCheckRollup:[{status:"COMPLETED",conclusion:"SUCCESS",name:"validate-harness"}]}'
elif [ "$1 $2" = "pr view" ] && [[ " $* " == *" headRefOid,reviews "* ]]; then
  jq -n --arg head "${MOCK_HEAD:-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}" \
    --argjson reviews "${MOCK_BEFORE_REVIEWS:-[]}" \
    '{headRefOid:$head,reviews:$reviews}'
elif [ "$1" = "api" ] && [ "$2" = "--method" ]; then
  printf '%s\n' "$*" >>"$MOCK_REVIEW_MARKER"
elif [ "$1 $2" = "pr view" ] && [[ " $* " == *" headRefOid,reviewDecision,reviews "* ]]; then
  jq -n --arg head "${MOCK_HEAD:-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}" \
    --arg decision "${MOCK_AFTER_DECISION-APPROVED}" \
    --argjson reviews "${MOCK_AFTER_REVIEWS:-null}" \
    '{headRefOid:$head,
      reviewDecision:(if $decision == "" then null else $decision end),
      reviews:($reviews // [{author:{login:"seoseo-ai"},state:"APPROVED",commit:{oid:$head}}])}'
else
  printf 'unexpected gh call: %s\n' "$*" >&2
  exit 92
fi
EOF

cat >"$TMP/bin/stat" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
[ "${1:-}" = "-c" ] || { echo "unexpected stat invocation" >&2; exit 93; }
case "${2:-}:${3:-}" in
  "%a:$MOCK_EXPECTED_CONFIG")
    printf '%s\n' '700'
    ;;
  "%U:%G:$MOCK_EXPECTED_CONFIG")
    printf '%s\n' 'root:root'
    ;;
  "%a:%U:%G:$MOCK_EXPECTED_CONFIG/hosts.yml")
    printf '%s\n' "${MOCK_CREDENTIAL_STAT:-600:root:root}"
    ;;
  *)
    echo "unexpected stat target" >&2
    exit 93
    ;;
esac
EOF
# Relay gate (#3070 P1): the fake ssh runs `ccc-relay-gate …` locally, so the
# helper goes through the real gate and the real relay half in scripts/relay/.
printf '#!/usr/bin/env bash\nexec env -u SSH_CONNECTION -u SSH_ORIGINAL_COMMAND CCC_RELAY_GATE_SCRIPTS_DIR=%q CCC_RELAY_GATE_LOG=/dev/null bash %q "$@"\n' \
  "$ROOT/scripts/relay" "$ROOT/scripts/relay/ccc-relay-gate.sh" >"$TMP/bin/ccc-relay-gate"
chmod +x "$TMP/bin/ccc-relay-gate"
chmod +x "$TMP/bin/ssh" "$TMP/bin/gh" "$TMP/bin/stat"

export PATH="$TMP/bin:$PATH"
export MOCK_SSH_MARKER="$TMP/ssh.called"
export MOCK_REVIEW_MARKER="$TMP/review.called"
export MOCK_GH_LOG="$TMP/gh.calls"
export MOCK_EXPECTED_CONFIG="$TMP/review-config"
HEAD_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa

run_helper() {
  CCC_EXPLICIT_USER_APPROVAL=1 \
  CCC_SEOSEO_AI_GH_CONFIG_DIR="$TMP/review-config" \
    bash "$HELPER" --repo jinwon-int/ccc-node --pr 658 \
      --expected-head "$HEAD_SHA" --ssh-target seoseo \
      --operator-approved "$@"
}

if CCC_SEOSEO_AI_GH_CONFIG_DIR="$TMP/review-config" \
   bash "$HELPER" --repo jinwon-int/ccc-node --pr 658 \
     --expected-head "$HEAD_SHA" --ssh-target seoseo \
     --operator-approved >"$TMP/no-approval.out" 2>&1; then
  bad "helper accepted a call without fresh explicit approval"
elif [ -e "$MOCK_SSH_MARKER" ]; then
  bad "helper contacted Seoseo before checking approval"
else
  ok
fi

if CCC_EXPLICIT_USER_APPROVAL=1 \
   CCC_SEOSEO_AI_GH_CONFIG_DIR="$TMP/review-config" \
   bash "$HELPER" --repo other-owner/repo --pr 658 \
     --expected-head "$HEAD_SHA" --ssh-target seoseo \
     --operator-approved >"$TMP/bad-repo.out" 2>&1; then
  bad "helper accepted a repository outside jinwon-int"
elif [ -e "$MOCK_SSH_MARKER" ]; then
  bad "helper contacted Seoseo before validating repository scope"
else
  ok
fi

rm -f "$MOCK_SSH_MARKER" "$MOCK_REVIEW_MARKER"
if run_helper --dry-run >"$TMP/dry-run.out" \
   && jq -e '.ok == true and .dry_run == true and .actor == "seoseo-ai"' \
     "$TMP/dry-run.out" >/dev/null \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "valid dry-run failed or submitted a review"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_DEFAULT_BRANCH=master MOCK_BASE=master \
   run_helper --dry-run >"$TMP/master-default.out" \
   && jq -e '.ok == true and .dry_run == true and .base == "master"' \
     "$TMP/master-default.out" >/dev/null \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "helper rejected a PR against the repository default branch master"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_DEFAULT_BRANCH=master MOCK_BASE=main \
   run_helper --dry-run >"$TMP/non-default-base.out" 2>&1; then
  bad "helper accepted a PR against a non-default base branch"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review before refusing a non-default base branch"
else
  ok
fi

rm -f "$MOCK_REVIEW_MARKER"
if run_helper >"$TMP/success.out" \
   && jq -e '.ok == true and .approved == true and .actor == "seoseo-ai"' \
     "$TMP/success.out" >/dev/null \
   && [ -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "approved review path failed"
fi

#2137: the review text says which kind of authorization it was; only the gate's own child sets the rule.
rm -f "$MOCK_REVIEW_MARKER"
if run_helper >/dev/null && grep -Fq "fresh operator authorization" "$MOCK_REVIEW_MARKER" \
   && rm -f "$MOCK_REVIEW_MARKER" && CCC_DELEGATED_RULE=matrix-10.3.stage1 run_helper >/dev/null \
   && grep -Fq "delegated-approval rule matrix-10.3.stage1 (no per-PR operator authorization)" "$MOCK_REVIEW_MARKER"; then
  ok
else
  bad "review text does not name its authorization"
fi

#1714 regression: GitHub reports reviewDecision null when branch protection
# requires zero approving reviews, yet the recorded exact-head review is real.
rm -f "$MOCK_REVIEW_MARKER"
if MOCK_AFTER_DECISION="" run_helper >"$TMP/null-decision.out" \
   && jq -e '.ok == true and .approved == true and .already_approved == false' \
     "$TMP/null-decision.out" >/dev/null \
   && [ "$(wc -l <"$MOCK_REVIEW_MARKER")" -eq 1 ]; then
  ok
else
  bad "approval with reviewDecision null and a recorded exact-head review failed"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_AFTER_DECISION="" MOCK_AFTER_REVIEWS='[]' \
   run_helper >"$TMP/null-no-reviews.out" 2>&1; then
  bad "helper passed without a recorded exact-head approving review"
elif grep -Fq "exact-head approving review was not recorded" "$TMP/null-no-reviews.out" \
   && [ "$(wc -l <"$MOCK_REVIEW_MARKER")" -eq 1 ]; then
  ok
else
  bad "helper failed for the wrong reason without a recorded exact-head review"
fi

#1714 regression: a re-run must reuse the already-recorded exact-head approval
# instead of stacking a duplicate approving review.
rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BEFORE_REVIEWS="[{\"author\":{\"login\":\"seoseo-ai\"},\"state\":\"APPROVED\",\"commit\":{\"oid\":\"$HEAD_SHA\"},\"submittedAt\":\"2026-09-16T10:30:00Z\"}]" \
   run_helper >"$TMP/idempotent.out" \
   && jq -e '.ok == true and .approved == true and .already_approved == true' \
     "$TMP/idempotent.out" >/dev/null \
   && [ ! -s "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "re-run posted a duplicate approval for an already-approved exact head"
fi

# An explicit CHANGES_REQUESTED on the target still fails the verification.
rm -f "$MOCK_REVIEW_MARKER"
if MOCK_AFTER_DECISION="CHANGES_REQUESTED" \
   run_helper >"$TMP/changes-requested.out" 2>&1; then
  bad "helper ignored CHANGES_REQUESTED on the review target"
elif grep -Fq "changes requested on the review target" "$TMP/changes-requested.out"; then
  ok
else
  bad "helper failed for the wrong reason on CHANGES_REQUESTED"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_ACTOR=jinon86 run_helper >"$TMP/wrong-actor.out" 2>&1; then
  bad "helper accepted a remote actor other than seoseo-ai"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review before refusing the wrong actor"
else
  ok
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_HEAD=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
   run_helper >"$TMP/changed-head.out" 2>&1; then
  bad "helper accepted a changed PR head"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review before refusing changed head"
else
  ok
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_CREDENTIAL_STAT=644:root:root \
   run_helper >"$TMP/unsafe-mode.out" 2>&1; then
  bad "helper accepted a non-owner-only credential file"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review with an unsafe credential file"
else
  ok
fi

#2200 regression: right after a push only the first workflows have reported,
# so "every reported check succeeded" holds while required checks are missing.
rm -f "$MOCK_REVIEW_MARKER"
if MOCK_REQUIRED_CLASSIC='["validate-harness","bridge-tests (3.11)"]' \
   run_helper >"$TMP/missing-required.out" 2>&1; then
  bad "helper approved while a required check had not reported"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review before refusing missing required checks"
elif grep -Fq "required checks not yet reported on the exact head: bridge-tests (3.11)" "$TMP/missing-required.out"; then
  ok
else
  bad "helper failed for the wrong reason with a missing required check"
fi

if grep -Fq 'auth token' "$MOCK_GH_LOG"; then
  bad "helper extracted the remote credential"
else
  ok
fi

printf 'PASS=%d FAIL=%d\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
