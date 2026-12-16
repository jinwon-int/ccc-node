#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HELPER="$ROOT/codex/skills/gh-pr-flow/scripts/approve-via-relay.sh"
WRAPPER="$ROOT/codex/skills/gh-pr-flow/scripts/approve-via-jinon86.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$ROOT/claude/hooks/lib/test-stub.sh"
# Fixtures supply every CCC_* input this suite needs; ambient harness variables
# from a live node must not reach them (#1023).
ccc_test_reset_hook_env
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
  echo "review gh did not use the allowlisted config directory" >&2
  exit 91
}
printf '%s\n' "$*" >>"$MOCK_GH_LOG"
if [ "$1 $2" = "api user" ]; then
  printf '%s\n' "${MOCK_ACTOR:-jinon86}"
elif [ "$1" = "api" ] && [[ "$2" == repos/* ]] && [[ " $* " == *" .permissions.push "* ]]; then
  printf '%s\n' "${MOCK_PUSH:-true}"
elif [ "$1" = "api" ] && [[ "$2" == repos/* ]] && [[ " $* " == *" .default_branch "* ]]; then
  printf '%s\n' "${MOCK_DEFAULT_BRANCH:-main}"
elif [ "$1" = "api" ] && [[ "$2" == repos/*/commits/* ]]; then
  # When the head commit was created. An approval that predates it was given
  # to different code and re-attributed by a force-push (#1765).
  # `-`, not `:-`: an explicitly empty value must stay empty, or the case that
  # sets it to "" silently gets the default and tests nothing.
  printf '%s\n' "${MOCK_HEAD_COMMITTED_AT-2026-09-16T10:23:31Z}"
elif [ "$1" = "api" ] && [[ "$2" == repos/*/rules/branches/* ]] && [[ " $* " == *required_approving_review_count* ]]; then
  # Promotion-branch protection shape (#2492): the helper's jq yields true/false.
  [ "${MOCK_PROMOTION_RULES-true}" != FAIL ] || exit 1
  printf '%s\n' "${MOCK_PROMOTION_RULES-true}"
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
    --arg author "${MOCK_AUTHOR:-seoseo-ai}" \
    --arg base "${MOCK_BASE:-main}" \
    --arg head "${MOCK_HEAD:-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}" \
    --arg reviewer "${MOCK_REVIEWER:-jinon86}" \
    --arg conclusion "${MOCK_CONCLUSION:-SUCCESS}" \
    '{author:{login:$author},baseRefName:$base,state:"OPEN",isDraft:false,
      headRefOid:$head,mergeable:"MERGEABLE",
      reviewRequests:[{login:$reviewer}],
      statusCheckRollup:[{status:"COMPLETED",conclusion:$conclusion,name:"validate-harness"}]}'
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
      reviews:($reviews // [{author:{login:"jinon86"},state:"APPROVED",commit:{oid:$head}}])}'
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
  CCC_JINON86_GH_CONFIG_DIR="$TMP/review-config" \
    bash "$HELPER" --review-profile jinon86 \
      --repo jinwon-int/ccc-node --pr 948 --expected-head "$HEAD_SHA" \
      --ssh-target seoseo --operator-approved "$@"
}

run_wrapper() {
  CCC_EXPLICIT_USER_APPROVAL=1 \
  CCC_JINON86_GH_CONFIG_DIR="$TMP/review-config" \
    bash "$WRAPPER" --repo jinwon-int/ccc-node --pr 948 \
      --expected-head "$HEAD_SHA" --ssh-target seoseo \
      --operator-approved
}

if CCC_JINON86_GH_CONFIG_DIR="$TMP/review-config" \
   bash "$HELPER" --review-profile jinon86 --repo jinwon-int/ccc-node \
     --pr 948 --expected-head "$HEAD_SHA" --ssh-target seoseo \
     --operator-approved >"$TMP/no-approval.out" 2>&1; then
  bad "helper accepted a call without fresh explicit approval"
elif [ -e "$MOCK_SSH_MARKER" ]; then
  bad "helper contacted Seoseo before checking approval"
else
  ok
fi

if CCC_EXPLICIT_USER_APPROVAL=1 \
   CCC_JINON86_GH_CONFIG_DIR="$TMP/review-config" \
   bash "$HELPER" --review-profile jinon86 --repo other-owner/repo \
     --pr 948 --expected-head "$HEAD_SHA" --ssh-target seoseo \
     --operator-approved >"$TMP/bad-repo.out" 2>&1; then
  bad "helper accepted a repository outside jinwon-int"
elif [ -e "$MOCK_SSH_MARKER" ]; then
  bad "helper contacted Seoseo before validating repository scope"
else
  ok
fi

rm -f "$MOCK_SSH_MARKER" "$MOCK_REVIEW_MARKER"
if run_helper --dry-run >"$TMP/dry-run.out" \
   && jq -e '.ok == true and .dry_run == true and .actor == "jinon86" and .author == "seoseo-ai"' \
     "$TMP/dry-run.out" >/dev/null \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "valid jinon86 profile dry-run failed or submitted a review"
fi

rm -f "$MOCK_REVIEW_MARKER"
if run_wrapper >"$TMP/success.out" \
   && jq -e '.ok == true and .approved == true and .actor == "jinon86"' \
     "$TMP/success.out" >/dev/null \
   && [ -e "$MOCK_REVIEW_MARKER" ] \
   && grep -Fq "commit_id=$HEAD_SHA" "$MOCK_GH_LOG"; then
  ok
else
  bad "jinon86 compatibility wrapper failed exact-head approval"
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
# instead of stacking a duplicate approving review. A real review carries a
# submission time, and this one postdates the commit it approved.
AFTER_COMMIT="2026-09-16T10:30:00Z"
BEFORE_COMMIT="2026-09-16T09:09:27Z"
recorded_review() { # <submittedAt>
  printf '[{"author":{"login":"jinon86"},"state":"APPROVED","commit":{"oid":"%s"},"submittedAt":"%s"}]' \
    "$HEAD_SHA" "$1"
}

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BEFORE_REVIEWS="$(recorded_review "$AFTER_COMMIT")" \
   run_helper >"$TMP/idempotent.out" \
   && jq -e '.ok == true and .approved == true and .already_approved == true' \
     "$TMP/idempotent.out" >/dev/null \
   && [ ! -s "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "re-run posted a duplicate approval for an already-approved exact head"
fi

#1765 regression: after a rebase and force-push GitHub re-attributes an
# approval submitted against the *old* head to the new one. Matching on the
# commit alone then reports `already_approved: true` and submits nothing,
# turning "a head change requires re-review" into a no-op. Observed on
# danso#126: approval at 09:09:27Z, the commit it claimed to approve created
# 74 minutes later.
rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BEFORE_REVIEWS="$(recorded_review "$BEFORE_COMMIT")" \
   run_helper >"$TMP/reattributed.out" \
   && jq -e '.ok == true and .approved == true and .already_approved == false' \
     "$TMP/reattributed.out" >/dev/null \
   && [ "$(wc -l <"$MOCK_REVIEW_MARKER")" -eq 1 ]; then
  ok
else
  bad "an approval that predates the head commit was accepted as already given"
fi

# A review with no submission time cannot be shown to postdate the commit, so
# it is not evidence either.
rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BEFORE_REVIEWS="[{\"author\":{\"login\":\"jinon86\"},\"state\":\"APPROVED\",\"commit\":{\"oid\":\"$HEAD_SHA\"}}]" \
   run_helper >"$TMP/no-timestamp.out" \
   && jq -e '.already_approved == false' "$TMP/no-timestamp.out" >/dev/null \
   && [ "$(wc -l <"$MOCK_REVIEW_MARKER")" -eq 1 ]; then
  ok
else
  bad "a review without a submission time was accepted as already given"
fi

# The head commit's date has to be readable; guessing would defeat the check.
rm -f "$MOCK_REVIEW_MARKER"
if MOCK_HEAD_COMMITTED_AT="" MOCK_BEFORE_REVIEWS="$(recorded_review "$AFTER_COMMIT")" \
   run_helper >"$TMP/no-commit-date.out" 2>&1; then
  bad "helper passed without being able to read the head commit date"
elif grep -Fq "could not read the head commit's date" "$TMP/no-commit-date.out"; then
  ok
else
  bad "helper failed for the wrong reason with no head commit date"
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

rm -f "$MOCK_SSH_MARKER" "$MOCK_REVIEW_MARKER"
if CCC_EXPLICIT_USER_APPROVAL=1 \
   CCC_JINON86_GH_CONFIG_DIR="$TMP/review-config" \
   bash "$WRAPPER" --review-profile seoseo-ai --repo jinwon-int/ccc-node \
     --pr 948 --expected-head "$HEAD_SHA" --ssh-target seoseo \
     --operator-approved >"$TMP/profile-override.out" 2>&1; then
  bad "jinon86 wrapper allowed its review profile to be overridden"
elif [ -e "$MOCK_SSH_MARKER" ]; then
  bad "wrapper contacted Seoseo before refusing a profile override"
else
  ok
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_ACTOR=seoseo-ai run_helper >"$TMP/wrong-actor.out" 2>&1; then
  bad "helper accepted a remote actor other than jinon86"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review before refusing the wrong actor"
else
  ok
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_AUTHOR=jinon86 run_helper >"$TMP/wrong-author.out" 2>&1; then
  bad "helper accepted a jinon86-authored PR for the jinon86 profile"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a self-review before refusing the wrong author"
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
if MOCK_REVIEWER=seoseo-ai run_helper >"$TMP/not-requested.out" 2>&1; then
  bad "helper approved without a jinon86 review request"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted an unrequested review before refusing"
else
  ok
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_CONCLUSION=FAILURE run_helper >"$TMP/failed-check.out" 2>&1; then
  bad "helper accepted a failed exact-head check"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review before refusing failed checks"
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

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_REQUIRED_RULES='["bridge-tests (3.12)"]' \
   run_helper >"$TMP/missing-ruleset.out" 2>&1; then
  bad "helper approved while a ruleset-required check had not reported"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review before refusing a missing ruleset check"
else
  ok
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_REQUIRED_CLASSIC=FAIL run_helper >"$TMP/unreadable-required.out" 2>&1; then
  bad "helper approved without being able to read the required checks"
elif [ -e "$MOCK_REVIEW_MARKER" ]; then
  bad "helper submitted a review with an unreadable required set"
elif grep -Fq "could not read the base branch's required checks" "$TMP/unreadable-required.out"; then
  ok
else
  bad "helper failed for the wrong reason with an unreadable required set"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_REQUIRED_CLASSIC='["validate-harness"]' MOCK_REQUIRED_RULES='["validate-harness"]' \
   run_helper --dry-run >"$TMP/required-present.out" \
   && jq -e '.ok == true and .dry_run == true' "$TMP/required-present.out" >/dev/null; then
  ok
else
  bad "helper refused although every required check was present and successful"
fi

if grep -Fq 'auth token' "$MOCK_GH_LOG"; then
  bad "helper extracted the remote credential"
else
  ok
fi

#2492: a promotion-branch PR (e.g. wiki-agent -> stable, #2292) is reviewable
# only with an explicit --base whose branch really carries the protected-branch
# rule shape; everything else keeps the default-branch behaviour.
rm -f "$MOCK_REVIEW_MARKER"; : >"$MOCK_GH_LOG"
if MOCK_BASE=stable run_helper --base stable --dry-run >"$TMP/promo-ok.out" \
   && jq -e '.ok == true and .dry_run == true and .base == "stable" and .promotion == true' \
     "$TMP/promo-ok.out" >/dev/null \
   && grep -Fq 'repos/jinwon-int/ccc-node/branches/stable' "$MOCK_GH_LOG" \
   && grep -q 'repos/jinwon-int/ccc-node/rules/branches/stable .*required_status_checks' "$MOCK_GH_LOG" \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "protected promotion branch PR was refused or required checks were read from the wrong base"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BASE=stable run_helper --base stable >"$TMP/promo-approve.out" \
   && jq -e '.ok == true and .approved == true and .base == "stable" and .promotion == true' \
     "$TMP/promo-approve.out" >/dev/null \
   && [ -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "protected promotion branch PR was not approved"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BASE=stable run_helper >"$TMP/promo-no-flag.out" 2>&1; then
  bad "a non-default base was accepted without --base"
elif grep -Fq "review target base is not the repository default branch" "$TMP/promo-no-flag.out" \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "non-default base without --base failed for the wrong reason"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BASE=stable MOCK_PROMOTION_RULES=false run_helper --base stable >"$TMP/promo-unprotected.out" 2>&1; then
  bad "an unprotected --base branch was accepted"
elif grep -Fq "is not a protected promotion branch" "$TMP/promo-unprotected.out" \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "unprotected --base failed for the wrong reason"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BASE=stable MOCK_PROMOTION_RULES=FAIL run_helper --base stable >"$TMP/promo-unreadable.out" 2>&1; then
  bad "an unreadable promotion rule set was accepted"
elif grep -Fq "could not read the promotion branch's rules" "$TMP/promo-unreadable.out" \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "unreadable promotion rules failed for the wrong reason"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_BASE=main run_helper --base stable >"$TMP/promo-mismatch.out" 2>&1; then
  bad "--base stable approved a PR whose base is main"
elif grep -Fq "is not the requested promotion branch stable" "$TMP/promo-mismatch.out" \
   && [ ! -e "$MOCK_REVIEW_MARKER" ]; then
  ok
else
  bad "base mismatch failed for the wrong reason"
fi

rm -f "$MOCK_REVIEW_MARKER"
if MOCK_DEFAULT_BRANCH=stable MOCK_BASE=stable run_helper --base stable >"$TMP/promo-default.out" 2>&1; then
  bad "--base naming the default branch was accepted"
elif grep -Fq "names the default branch" "$TMP/promo-default.out"; then
  ok
else
  bad "--base equal to the default branch failed for the wrong reason"
fi

for bad_base in master MAIN 'refs/heads/stable' 'origin/stable'; do
  rm -f "$MOCK_SSH_MARKER"
  if run_helper --base "$bad_base" >"$TMP/promo-local.out" 2>&1; then
    bad "--base $bad_base was accepted"
  elif [ -e "$MOCK_SSH_MARKER" ]; then
    bad "--base $bad_base reached the relay before local validation"
  else
    ok
  fi
done

printf 'PASS=%d FAIL=%d\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
