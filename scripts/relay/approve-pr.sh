#!/usr/bin/env bash
# Relay half of approve-via-relay.sh (#3070 P1): runs on the relay node as root,
# reached only through ccc-relay-gate verb `approve-pr`. Positional arguments are
# unchanged from the former `ssh <relay> bash -s -- …` call.
set -euo pipefail

repo="$1"
pr="$2"
expected_head="$3"
review_config="$4"
dry_run="$5"
expected_actor="$6"
expected_author="$7"
promotion_base="${8:-}"
credential_file="$review_config/hosts.yml"

command -v gh >/dev/null 2>&1 \
  || { echo "ERROR: remote gh is unavailable" >&2; exit 69; }
command -v jq >/dev/null 2>&1 \
  || { echo "ERROR: remote jq is unavailable" >&2; exit 69; }
[ -d "$review_config" ] && [ ! -L "$review_config" ] \
  || { echo "ERROR: isolated gh config directory is unsafe" >&2; exit 65; }
[ -f "$credential_file" ] && [ ! -L "$credential_file" ] \
  || { echo "ERROR: isolated gh credential file is unsafe" >&2; exit 65; }
dir_mode="$(stat -c '%a' "$review_config")"
[ "$(stat -c '%U:%G' "$review_config")" = "root:root" ] \
  && (( (8#$dir_mode & 8#022) == 0 )) \
  || { echo "ERROR: isolated gh config directory owner or write mode is unsafe" >&2; exit 65; }
[ "$(stat -c '%a:%U:%G' "$credential_file")" = "600:root:root" ] \
  || { echo "ERROR: isolated gh credential file owner or mode is unsafe" >&2; exit 65; }

review_gh() {
  GH_CONFIG_DIR="$review_config" gh "$@"
}

actor="$(review_gh api user --jq .login)"
[ "$actor" = "$expected_actor" ] \
  || { echo "ERROR: expected review actor $expected_actor" >&2; exit 65; }
[ "$actor" != "$expected_author" ] \
  || { echo "ERROR: refusing self-review" >&2; exit 65; }
[ "$(review_gh api "repos/$repo" --jq .permissions.push)" = "true" ] \
  || { echo "ERROR: review actor lacks repository write permission" >&2; exit 65; }
default_branch="$(review_gh api "repos/$repo" --jq .default_branch)"
[[ "$default_branch" =~ ^[A-Za-z0-9._/-]+$ ]] \
  || { echo "ERROR: repository default branch is invalid" >&2; exit 65; }

# The branch this approval targets. Without --base it is the default branch,
# exactly as before. With --base (#2492) it is a promotion branch (#2292) that
# must really be protected the way repo-hygiene-via-relay.sh sets it up:
# deletion and force-push blocked and a pull request with at least one
# approval required. An unreadable rule set fails closed.
target_base="$default_branch"
if [ -n "$promotion_base" ]; then
  [ "$promotion_base" != "$default_branch" ] \
    || { echo "ERROR: --base names the default branch; omit it" >&2; exit 65; }
  promotion_ok="$(review_gh api "repos/$repo/rules/branches/$promotion_base" \
    --jq '([.[]? | .type] | (index("deletion") != null) and (index("non_fast_forward") != null))
      and (([.[]? | select(.type == "pull_request") | (.parameters.required_approving_review_count // 0)] | max // 0) >= 1)')" \
    || { echo "ERROR: could not read the promotion branch's rules" >&2; exit 65; }
  [ "$promotion_ok" = "true" ] \
    || { echo "ERROR: --base $promotion_base is not a protected promotion branch (needs deletion, non_fast_forward and a pull_request rule requiring an approval)" >&2; exit 65; }
  target_base="$promotion_base"
fi

pr_json="$(review_gh pr view "$pr" --repo "$repo" \
  --json author,baseRefName,state,isDraft,headRefOid,mergeable,reviewRequests,statusCheckRollup)"

[ "$(jq -r '.author.login' <<<"$pr_json")" = "$expected_author" ] \
  || { echo "ERROR: expected PR author $expected_author" >&2; exit 65; }
if [ -z "$promotion_base" ]; then
  [ "$(jq -r '.baseRefName' <<<"$pr_json")" = "$default_branch" ] \
    || { echo "ERROR: review target base is not the repository default branch" >&2; exit 65; }
else
  [ "$(jq -r '.baseRefName' <<<"$pr_json")" = "$target_base" ] \
    || { echo "ERROR: review target base is not the requested promotion branch $target_base" >&2; exit 65; }
fi
[ "$(jq -r '.state' <<<"$pr_json")" = "OPEN" ] \
  || { echo "ERROR: review target is not open" >&2; exit 65; }
[ "$(jq -r '.isDraft' <<<"$pr_json")" = "false" ] \
  || { echo "ERROR: review target is still draft" >&2; exit 65; }
[ "$(jq -r '.headRefOid | ascii_downcase' <<<"$pr_json")" = "$expected_head" ] \
  || { echo "ERROR: PR head changed" >&2; exit 65; }
[ "$(jq -r '.mergeable' <<<"$pr_json")" = "MERGEABLE" ] \
  || { echo "ERROR: PR is not mergeable" >&2; exit 65; }
# A previous run may have recorded this exact approval and then failed its own
# verification (#1714), so detect it up front: the recorded review makes the
# actor's absence from reviewRequests acceptable and the POST below idempotent.
#
# Matching on the commit alone is not enough. After a rebase and force-push,
# GitHub re-attributes an approval submitted against the *old* head to the new
# one, so `.commit.oid == $expected_head` becomes true for a review nobody gave
# to this code. Observed on danso#126 (#1765): approval submitted 09:09:27Z,
# the commit it claimed to approve created 74 minutes later at 10:23:31Z, and
# a re-run reported `already_approved: true` without submitting anything —
# turning "a head change requires re-review" into a no-op.
#
# So the approval must also *postdate* the commit. That keeps #1714's purpose
# (a second run of the same invocation does not double-post) while a
# re-attributed one no longer counts.
head_committed_at="$(review_gh api "repos/$repo/commits/$expected_head" \
  --jq '.commit.committer.date' 2>/dev/null)"
[ -n "$head_committed_at" ] \
  || { echo "ERROR: could not read the head commit's date" >&2; exit 65; }

before="$(review_gh pr view "$pr" --repo "$repo" \
  --json headRefOid,reviews)"
[ "$(jq -r '.headRefOid | ascii_downcase' <<<"$before")" = "$expected_head" ] \
  || { echo "ERROR: PR head changed" >&2; exit 65; }
already="$(jq --arg actor "$actor" --arg head "$expected_head" \
  --arg since "$head_committed_at" \
  '[.reviews[]? | select(
    .author.login == $actor and .state == "APPROVED" and
    (((.commit.oid // "") | ascii_downcase) == $head) and
    (((.submittedAt // "") | fromdateiso8601? // -1)
      >= ($since | fromdateiso8601))
  )] | length' <<<"$before")"
[ "$(jq -r --arg actor "$actor" \
  '([.reviewRequests[].login] | index($actor)) != null' <<<"$pr_json")" = "true" ] \
  || [ "$already" -gt 0 ] \
  || { echo "ERROR: review actor is not a requested reviewer" >&2; exit 65; }

check_count="$(jq '.statusCheckRollup | length' <<<"$pr_json")"
[ "$check_count" -gt 0 ] \
  || { echo "ERROR: GitHub reported no checks for the exact head" >&2; exit 65; }
bad_checks="$(jq '[.statusCheckRollup[]? | select(
  if ((.state? // "") | type) == "string" and (.state? // "") != "" then
    .state != "SUCCESS"
  else
    (.status != "COMPLETED") or
    ((.conclusion // "") as $c |
      ($c != "SUCCESS" and $c != "NEUTRAL" and $c != "SKIPPED"))
  end
)] | length' <<<"$pr_json")"
[ "$bad_checks" -eq 0 ] \
  || { echo "ERROR: pending or unsuccessful checks exist" >&2; exit 65; }
# "Every reported check succeeded" also holds in the short window after a push
# or update-branch when only the first workflows have registered (#2200), so
# every required context of the base branch (classic protection, readable
# without admin through the branch endpoint, plus rulesets) must be present.
# An unreadable required set fails closed.
required_classic="$(review_gh api "repos/$repo/branches/$target_base" \
  --jq '[.protection.required_status_checks.contexts // [] | .[]]')" \
  || { echo "ERROR: could not read the base branch's required checks" >&2; exit 65; }
required_rules="$(review_gh api "repos/$repo/rules/branches/$target_base" \
  --jq '[.[]? | select(.type == "required_status_checks") | .parameters.required_status_checks[]?.context]')" \
  || { echo "ERROR: could not read the base branch's rulesets" >&2; exit 65; }
missing_required="$(jq -r --argjson a "$required_classic" --argjson b "$required_rules" \
  '[.statusCheckRollup[]? | (.name // .context // empty)] as $have
   | ($a + $b | unique) | map(select(. as $c | ($have | index($c)) == null)) | join(",")' \
  <<<"$pr_json")" \
  || { echo "ERROR: could not evaluate required checks" >&2; exit 65; }
[ -z "$missing_required" ] \
  || { echo "ERROR: required checks not yet reported on the exact head: $missing_required" >&2; exit 65; }

if [ "$dry_run" -eq 1 ]; then
  jq -n --arg repo "$repo" --argjson pr "$pr" --arg actor "$actor" \
    --arg author "$expected_author" --arg head "$expected_head" \
    --arg base "$target_base" --argjson checks "$check_count" \
    --argjson promotion "$([ -n "$promotion_base" ] && echo true || echo false)" \
    '{ok:true,dry_run:true,repo:$repo,pr:$pr,actor:$actor,author:$author,head:$head,base:$base,promotion:$promotion,check_count:$checks}'
  exit 0
fi

# Idempotence (#1714): never stack a second approving review for the same
# actor on the same exact head.
if [ "$already" -eq 0 ]; then
  # delegated_gate.py sets the rule in its child's environment (#2137); an ssh caller cannot.
  basis="fresh operator authorization"
  [ -z "${CCC_DELEGATED_RULE:-}" ] \
    || basis="the delegated-approval rule $CCC_DELEGATED_RULE (no per-PR operator authorization)"
  review_gh api --method POST "repos/$repo/pulls/$pr/reviews" \
    -f event=APPROVE \
    -f "commit_id=$expected_head" \
    -f "body=Approved after exact-head validation and $basis using the relay-held $actor credential." \
    >/dev/null
fi

after="$(review_gh pr view "$pr" --repo "$repo" \
  --json headRefOid,reviewDecision,reviews)"
[ "$(jq -r '.headRefOid | ascii_downcase' <<<"$after")" = "$expected_head" ] \
  || { echo "ERROR: PR head changed during review" >&2; exit 65; }
# reviewDecision is null on repos whose branch protection requires zero
# approving reviews (#1714), so only an explicit rejection fails here; the
# recorded exact-head approving review below is the authoritative evidence.
decision="$(jq -r '.reviewDecision' <<<"$after")"
if [ "$decision" = "CHANGES_REQUESTED" ]; then
  echo "ERROR: GitHub reports changes requested on the review target" >&2
  exit 65
fi
recorded="$(jq --arg actor "$actor" --arg head "$expected_head" \
  '[.reviews[]? | select(
    .author.login == $actor and .state == "APPROVED" and
    (((.commit.oid // "") | ascii_downcase) == $head)
  )] | length' <<<"$after")"
[ "$recorded" -gt 0 ] \
  || { echo "ERROR: exact-head approving review was not recorded" >&2; exit 65; }

jq -n --arg repo "$repo" --argjson pr "$pr" --arg actor "$actor" \
  --arg author "$expected_author" --arg head "$expected_head" \
  --arg base "$target_base" --argjson checks "$check_count" \
  --argjson already "$already" \
  --argjson promotion "$([ -n "$promotion_base" ] && echo true || echo false)" \
  '{ok:true,approved:true,already_approved:($already > 0),repo:$repo,pr:$pr,actor:$actor,author:$author,head:$head,base:$base,promotion:$promotion,check_count:$checks}'
