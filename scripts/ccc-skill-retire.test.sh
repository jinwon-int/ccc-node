#!/usr/bin/env bash
# shellcheck disable=SC2034  # fixture variables are read via eval inside ok()
# Hermetic tests for scripts/ccc-skill-retire.py (#2239 L1): a local bare
# repository stands in for jinwon-int/fleet-skills and a `gh` stub on PATH
# records the PR call. Nothing reaches the network.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
TOOL="$HERE/ccc-skill-retire.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../claude/hooks/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0
fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() {
  if eval "$2"; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL: $1"
  fi
}

BIN="$TMP/bin"
GH_STATE="$TMP/gh-state"
mkdir -p "$BIN" "$GH_STATE"
chmod 700 "$BIN" "$GH_STATE"
write_exec_stub "$BIN/gh" <<'SH'
set -eu
printf '%s\n' "$*" >> "$GH_TEST_STATE/calls"
case "${1:-} ${2:-}" in
  "api user") printf '12345\ntestuser\n' ;;
  "pr create")
    if [ "${GH_TEST_FAIL_PR:-}" = "1" ]; then
      printf 'gh: HTTP 422 boom token=ghp_abcdefghijklmnopqrstuvwxyz0123456789 Authorization: Bearer ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ tail-marker\n' >&2
      exit 3
    fi
    prev=""
    for arg in "$@"; do
      [ "$prev" = "--body-file" ] && cp "$arg" "$GH_TEST_STATE/last-body.md"
      [ "$prev" = "--title" ] && printf '%s\n' "$arg" > "$GH_TEST_STATE/last-title"
      prev="$arg"
    done
    printf 'https://github.com/test/fleet-skills/pull/77\n' ;;
  *) exit 9 ;;
esac
SH
export PATH="$BIN:$PATH" GH_TEST_STATE="$GH_STATE"

# --- canon repository fixture: approved/{shared,claude} with approval.json ----
SEED="$TMP/seed"
BARE="$TMP/fleet-skills.git"
mkdir -p "$SEED"
git -C "$SEED" init -q
git -C "$SEED" config user.name fixture
git -C "$SEED" config user.email fixture@example.invalid
add_skill() { # <audience> <name> <approved_at>
  local dir="$SEED/approved/$1/$2"
  mkdir -p "$dir"
  printf -- '---\nname: %s\ndescription: Use when testing %s.\n---\n# %s\n' "$2" "$2" "$2" > "$dir/SKILL.md"
  printf '{"schema_version":1,"source_candidate_id":"%s-abc","source_tree_sha256":"%s","approved_at":"%s"}\n' \
    "$2" "$(printf '%064d' 1)" "$3" > "$dir/approval.json"
}
add_skill shared alpha 2026-01-01T00:00:00Z
add_skill shared beta 2026-02-01T00:00:00Z
add_skill claude gamma 2026-03-01T00:00:00Z
add_skill shared recent "$(date -u -d '10 days ago' +%Y-%m-%dT%H:%M:%SZ)"
add_skill shared epsilon 2026-01-15T00:00:00Z
mkdir -p "$SEED/retired/shared/old-one"
printf '{"schema_version":1}\n' > "$SEED/retired/shared/old-one/retirement.json"
git -C "$SEED" add -A
git -C "$SEED" commit -qm "seed"
git -C "$SEED" branch -M main
git clone -q --bare "$SEED" "$BARE"
seed_head="$(git -C "$SEED" rev-parse HEAD)"

AGG="$TMP/aggregate.json"
cat > "$AGG" <<'JSON'
{"schema_version":1,"kind":"ccc-skill-usage-aggregate","generated_at":"2026-10-22T00:00:00Z",
 "nodes":{"a":"2026-10-22T00:00:00Z","b":"2026-10-22T00:00:00Z","c":"2026-10-22T00:00:00Z"},
 "thresholds":{"retire_min_nodes":3},
 "superseded_reports":{},"empty_reports":[],
 "retire_candidates":[
   {"name":"gamma","nodes":["a","b","c"],"holder_count":3},
   {"name":"alpha","nodes":["a","b","c"],"holder_count":3},
   {"name":"delta","nodes":["a","b","c"],"holder_count":3},
   {"name":"beta","nodes":["a","b","c"],"holder_count":4},
   {"name":"recent","nodes":["a","b","c"],"holder_count":3},
   {"name":"old-one","nodes":["a","b","c"],"holder_count":3}
 ]}
JSON
agg_sha="$(sha256sum "$AGG" | awk '{print $1}')"

run_tool() { env CCC_SKILL_RETIRE_REPO=test/fleet-skills CCC_SKILL_RETIRE_REMOTE="$BARE" python3 -I "$TOOL" "$@"; }

# --- plan ---------------------------------------------------------------------
out="$(run_tool plan --aggregate "$AGG")"; rc=$?
ok "plan succeeds read-only" '[ "$rc" = 0 ] && jq -e ".ok and .mode == \"plan\" and .aggregate_sha256 == \"$agg_sha\"" >/dev/null <<<"$out"'
ok "plan selects approved, old-enough candidates sorted by name" \
  'jq -e "[.selected[].name] == [\"alpha\",\"beta\",\"gamma\"]" >/dev/null <<<"$out"'
ok "plan resolves audience and approved_at age from approval.json" \
  'jq -e ".selected[0].audience == \"shared\" and .selected[0].approved_at == \"2026-01-01T00:00:00Z\" and .selected[0].idle_days >= 290 and .selected[2].audience == \"claude\" and .selected[1].holders == 4" >/dev/null <<<"$out"'
ok "plan skips not_in_approved, approved_too_recent and already_retired" \
  'jq -e "([.skipped[] | select(.name == \"delta\") | .reason] == [\"not_in_approved\"]) and ([.skipped[] | select(.name == \"recent\") | .reason] == [\"approved_too_recent\"]) and ([.skipped[] | select(.name == \"old-one\") | .reason] == [\"already_retired\"])" >/dev/null <<<"$out"'
ok "plan output carries no SKILL.md body or description" '! grep -q "Use when testing" <<<"$out"'
out="$(run_tool plan --aggregate "$AGG" --max 2)"
ok "--max caps the selection and reports over_max" \
  'jq -e "[.selected[].name] == [\"alpha\",\"beta\"] and ([.skipped[] | select(.reason == \"over_max\") | .name] == [\"gamma\"])" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$AGG" --exclude beta)"
ok "--exclude leaves a name out" \
  'jq -e "[.selected[].name] == [\"alpha\",\"gamma\"] and ([.skipped[] | select(.name == \"beta\") | .reason] == [\"excluded\"])" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$AGG" --min-idle-days 5)"
ok "--min-idle-days admits the recent approval" 'jq -e "[.selected[].name] | index(\"recent\") != null" >/dev/null <<<"$out"'
CLONE="$TMP/clone"
git clone -q "$BARE" "$CLONE"
out="$(run_tool plan --aggregate "$AGG" --fleet-skills-dir "$CLONE")"; rc=$?
ok "--fleet-skills-dir plans from an existing clone" '[ "$rc" = 0 ] && jq -e "[.selected[].name] == [\"alpha\",\"beta\",\"gamma\"]" >/dev/null <<<"$out"'
ok "plan never touches gh" '[ ! -e "$GH_STATE/calls" ]'

# --- pr dry run ---------------------------------------------------------------
out="$(run_tool pr --aggregate "$AGG")"; rc=$?
ok "pr without --yes is a dry run" '[ "$rc" = 0 ] && jq -e ".ok and .mode == \"pr-dry-run\" and ([.selected[].name] == [\"alpha\",\"beta\",\"gamma\"])" >/dev/null <<<"$out"'
ok "dry run pushes nothing and calls no gh" \
  '[ "$(git -C "$BARE" branch --list "retire/*" | wc -l)" = 0 ] && [ ! -e "$GH_STATE/calls" ]'
out="$(run_tool pr --aggregate "$AGG" --yes --expect-nodes 3 --fleet-skills-dir "$CLONE")"; rc=$?
ok "pr --yes refuses to mutate an operator clone" '[ "$rc" = 2 ] && jq -e ".code == \"pr_requires_fresh_clone\"" >/dev/null <<<"$out"'

# --- pr --yes -----------------------------------------------------------------
out="$(run_tool pr --aggregate "$AGG" --yes --expect-nodes 3 --max 2)"; rc=$?
ok "pr --yes opens the PR" '[ "$rc" = 0 ] && jq -e ".ok and .mode == \"pr\" and .pr_url == \"https://github.com/test/fleet-skills/pull/77\"" >/dev/null <<<"$out"'
branch="$(jq -r .branch <<<"$out")"
head="$(jq -r .head <<<"$out")"
ok "branch name is retire/auto-<date>-<8hex of aggregate sha>" \
  '[ "$branch" = "retire/auto-$(date -u +%Y%m%d)-${agg_sha:0:8}" ]'
ok "branch was pushed to the remote at the reported head" \
  '[ "$(git -C "$BARE" rev-parse "refs/heads/$branch")" = "$head" ]'
ok "gh pr create was called once with the branch and base" \
  '[ "$(grep -c "^pr create" "$GH_STATE/calls")" = 1 ] && grep -q -- "--head $branch" "$GH_STATE/calls" && grep -q -- "--base main" "$GH_STATE/calls" && grep -q -- "--repo test/fleet-skills" "$GH_STATE/calls"'
ok "gh never approved, merged or enqueued" '! grep -qE "pr (merge|review)|graphql" "$GH_STATE/calls"'
tree="$(git -C "$BARE" ls-tree -r --name-only "$branch")"
ok "selected skills moved approved -> retired with history" \
  'grep -q "^retired/shared/alpha/SKILL.md$" <<<"$tree" && grep -q "^retired/shared/alpha/approval.json$" <<<"$tree" && grep -q "^retired/shared/beta/SKILL.md$" <<<"$tree" && ! grep -q "^approved/shared/alpha/" <<<"$tree" && ! grep -q "^approved/shared/beta/" <<<"$tree"'
ok "over_max skill stays in approved" 'grep -q "^approved/claude/gamma/SKILL.md$" <<<"$tree" && ! grep -q "^retired/claude/gamma/" <<<"$tree"'
rec="$(git -C "$BARE" show "$branch:retired/shared/alpha/retirement.json")"
ok "retirement.json matches the lane B schema" \
  'jq -e ".schema_version == 1 and .reason == \"unused\" and .source_commit == \"$seed_head\" and (.retired_at | test(\"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$\")) and .evidence.report_generated_at == \"2026-10-22T00:00:00Z\" and .evidence.nodes_measured == 3 and (.evidence.min_idle_days | type) == \"number\" and .evidence.min_idle_days >= 290 and .evidence.aggregate_sha256 == \"$agg_sha\"" >/dev/null <<<"$rec"'
ok "retirement.json carries nothing but the contract keys" \
  'jq -e "keys == [\"evidence\",\"reason\",\"retired_at\",\"schema_version\",\"source_commit\"] and (.evidence | keys) == [\"aggregate_sha256\",\"min_idle_days\",\"nodes_measured\",\"report_generated_at\"]" >/dev/null <<<"$rec"'
msg="$(git -C "$BARE" log -1 --format=%B "$branch")"
ok "commit is authored as the gh account with the trailer" \
  '[ "$(git -C "$BARE" log -1 --format=%an "$branch")" = testuser ] && grep -q "^Co-Authored-By: Claude Fable 5.1" <<<"$msg" && grep -q "^retire: 2 unused fleet skills" <<<"$msg"'
ok "delta is reported as not_in_approved in the pr result" \
  'jq -e "[.skipped[] | select(.name == \"delta\") | .reason] == [\"not_in_approved\"]" >/dev/null <<<"$out"'

# --- fail-closed inputs -------------------------------------------------------
printf '{"kind":"other"}\n' > "$TMP/bad.json"
out="$(run_tool plan --aggregate "$TMP/bad.json")"; rc=$?
ok "a foreign aggregate fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"aggregate_invalid\"" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$TMP/missing.json")"; rc=$?
ok "a missing aggregate fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"aggregate_unreadable\"" >/dev/null <<<"$out"'
: > "$TMP/empty-list.json"
jq '.retire_candidates = []' "$AGG" > "$TMP/empty-list.json"
out="$(run_tool pr --aggregate "$TMP/empty-list.json" --yes --expect-nodes 3)"; rc=$?
ok "pr --yes with nothing selected opens no PR" '[ "$rc" = 0 ] && jq -e ".ok and .code == \"nothing_to_retire\" and .selected == []" >/dev/null <<<"$out" && [ "$(grep -c "^pr create" "$GH_STATE/calls")" = 1 ]'

# --- command failures carry a redacted, body-free detail block ---------------
jq '.generated_at = "2026-10-23T00:00:00Z"' "$AGG" > "$TMP/agg-fail.json"
out="$(GH_TEST_FAIL_PR=1 run_tool pr --aggregate "$TMP/agg-fail.json" --yes --expect-nodes 3 --max 1)"; rc=$?
ok "a failing step keeps the exit code and code" '[ "$rc" = 2 ] && jq -e ".ok == false and .code == \"command_failed\"" >/dev/null <<<"$out"'
ok "detail names the step (2 argv tokens), rc and a stderr tail" \
  'jq -e ".detail.argv == [\"gh\",\"pr\"] and .detail.rc == 3 and (.detail.stderr_tail | type) == \"string\" and (.detail.stderr_tail | length) <= 400 and (.detail.stderr_tail | test(\"tail-marker\")) and (.detail.stderr_tail | test(\"HTTP 422\"))" >/dev/null <<<"$out"'
ok "detail redacts token-like and credential-like substrings" \
  '! grep -q "ghp_abcdefghijklmnopqrstuvwxyz0123456789" <<<"$out" && ! grep -q "ZZZZZZZZZZZZ" <<<"$out" && jq -e ".detail.stderr_tail | test(\"REDACTED\")" >/dev/null <<<"$out"'
ok "detail carries no paths, refs or repository names" '! grep -qE "retire/auto|/tmp/|fleet-skills" <<<"$(jq -c .detail <<<"$out")"'
out="$(run_tool plan --aggregate "$AGG" --fleet-skills-dir "$CLONE")"
ok "a successful run has no detail block" 'jq -e "has(\"detail\") | not" >/dev/null <<<"$out"'

# --- rule post-publish-idle (#3084) -------------------------------------------
# alpha: last use before approved_at. beta: 20h after (inside the 1-day grace).
# gamma: 4 days after. recent: old use, young approval. epsilon: a count with
# no timestamp. delta: not in approved/. retire_candidates stays as above so
# the default rule can be shown to ignore fleet_use_facts.
IDLE="$TMP/aggregate-idle.json"
jq '.fleet_use_facts = [
  {"name":"gamma","nodes":["a","b","c"],"holder_count":3,"used_nodes":["a"],"use_count":2,"last_used_at":"2026-03-05T00:00:00Z"},
  {"name":"alpha","nodes":["a","b","c"],"holder_count":3,"used_nodes":["a"],"use_count":1,"last_used_at":"2025-12-31T12:00:00Z"},
  {"name":"beta","nodes":["a","b","c"],"holder_count":4,"used_nodes":["a","b"],"use_count":3,"last_used_at":"2026-02-01T20:00:00Z"},
  {"name":"recent","nodes":["a","b","c"],"holder_count":3,"used_nodes":["a"],"use_count":1,"last_used_at":"2026-01-01T00:00:00Z"},
  {"name":"epsilon","nodes":["a","b","c"],"holder_count":3,"used_nodes":["b"],"use_count":1,"last_used_at":null},
  {"name":"delta","nodes":["a","b","c"],"holder_count":3,"used_nodes":["a"],"use_count":1,"last_used_at":"2026-01-01T00:00:00Z"}
] | .retire_candidates = [{"name":"gamma","nodes":["a","b","c"],"holder_count":3}]' "$AGG" > "$IDLE"
idle_sha="$(sha256sum "$IDLE" | awk '{print $1}')"
reason_of() { jq -r --arg n "$1" '[.skipped[] | select(.name == $n) | .reason] | join(",")' <<<"$out"; }

out="$(run_tool plan --aggregate "$IDLE" --rule post-publish-idle)"; rc=$?
ok "post-publish-idle plan succeeds and names its rule" \
  '[ "$rc" = 0 ] && jq -e ".ok and .mode == \"plan\" and .rule == \"post-publish-idle\" and .thresholds.publish_grace_days == 1" >/dev/null <<<"$out"'
ok "selects skills whose newest use is not after approved_at + grace" \
  'jq -e "[.selected[].name] == [\"alpha\",\"beta\"]" >/dev/null <<<"$out"'
ok "selected rows carry the pre-publication use facts as counts" \
  'jq -e ".selected[1] | .use_count == 3 and .used_nodes == 2 and .last_used_at == \"2026-02-01T20:00:00Z\" and .holders == 4 and .audience == \"shared\" and .idle_days >= 290" >/dev/null <<<"$out"'
ok "a use after publication keeps the skill" '[ "$(reason_of gamma)" = used_after_publish ]'
ok "a use count without a timestamp is never read as an old use" '[ "$(reason_of epsilon)" = last_use_unknown ]'
ok "the age rule still applies" '[ "$(reason_of recent)" = approved_too_recent ]'
ok "a name outside approved/ is skipped as before" '[ "$(reason_of delta)" = not_in_approved ]'
ok "post-publish-idle plan output carries no SKILL.md body" '! grep -q "Use when testing" <<<"$out"'
out="$(run_tool plan --aggregate "$IDLE" --rule post-publish-idle --publish-grace-days 0)"
ok "--publish-grace-days 0 drops the use made 20h after approval" \
  'jq -e "[.selected[].name] == [\"alpha\"]" >/dev/null <<<"$out" && [ "$(reason_of beta)" = used_after_publish ]'
out="$(run_tool plan --aggregate "$IDLE" --rule post-publish-idle --publish-grace-days 5)"
ok "--publish-grace-days 5 admits the use made 4 days after approval" \
  'jq -e "[.selected[].name] == [\"alpha\",\"beta\",\"gamma\"] and .thresholds.publish_grace_days == 5" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$IDLE" --rule post-publish-idle --min-idle-days 5)"
ok "--min-idle-days admits the recent approval under the new rule too" \
  'jq -e "[.selected[].name] | index(\"recent\") != null" >/dev/null <<<"$out"'

out="$(run_tool plan --aggregate "$IDLE")"; rc=$?
ok "the default rule is never-used and ignores fleet_use_facts" \
  '[ "$rc" = 0 ] && jq -e ".rule == \"never-used\" and ([.selected[].name] == [\"gamma\"]) and (.thresholds | has(\"publish_grace_days\") | not)" >/dev/null <<<"$out"'
ok "default-rule rows keep their shape (no use fields)" \
  'jq -e ".selected[0] | keys == [\"approved_at\",\"audience\",\"holders\",\"idle_days\",\"name\"]" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$IDLE" --publish-grace-days 3)"; rc=$?
ok "--publish-grace-days without the new rule fails closed" \
  '[ "$rc" = 2 ] && jq -e ".code == \"publish_grace_days_needs_post_publish_idle\"" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$AGG" --rule post-publish-idle)"; rc=$?
ok "an aggregate from before #3084 is not an empty result" \
  '[ "$rc" = 2 ] && jq -e ".code == \"aggregate_missing_fleet_use_facts\"" >/dev/null <<<"$out"'
jq '.fleet_use_facts[0].last_used_at = "yesterday"' "$IDLE" > "$TMP/idle-bad-ts.json"
out="$(run_tool plan --aggregate "$TMP/idle-bad-ts.json" --rule post-publish-idle)"; rc=$?
ok "an unparseable last_used_at fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"aggregate_invalid\"" >/dev/null <<<"$out"'
jq '.fleet_use_facts[0].used_nodes = []' "$IDLE" > "$TMP/idle-bad-nodes.json"
out="$(run_tool plan --aggregate "$TMP/idle-bad-nodes.json" --rule post-publish-idle)"; rc=$?
ok "a use fact with no used node fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"aggregate_invalid\"" >/dev/null <<<"$out"'

calls_before="$(grep -c "^pr create" "$GH_STATE/calls")"
out="$(run_tool pr --aggregate "$IDLE" --rule post-publish-idle)"; rc=$?
ok "post-publish-idle pr without --yes is a dry run" \
  '[ "$rc" = 0 ] && jq -e ".mode == \"pr-dry-run\" and ([.selected[].name] == [\"alpha\",\"beta\"])" >/dev/null <<<"$out" && [ "$(grep -c "^pr create" "$GH_STATE/calls")" = "$calls_before" ] && [ "$(git -C "$BARE" branch --list "retire/idle-*" | wc -l)" = 0 ]'
out="$(run_tool pr --aggregate "$IDLE" --rule post-publish-idle --yes --expect-nodes 3)"; rc=$?
ok "post-publish-idle pr --yes opens the PR" '[ "$rc" = 0 ] && jq -e ".ok and .mode == \"pr\" and .rule == \"post-publish-idle\"" >/dev/null <<<"$out"'
branch="$(jq -r .branch <<<"$out")"
ok "its branch is retire/idle-<date>-<8hex>, apart from the default rule's" \
  '[ "$branch" = "retire/idle-$(date -u +%Y%m%d)-${idle_sha:0:8}" ] && [ "$(git -C "$BARE" rev-parse "refs/heads/$branch")" = "$(jq -r .head <<<"$out")" ]'
tree="$(git -C "$BARE" ls-tree -r --name-only "$branch")"
ok "only the selected skills moved" \
  'grep -q "^retired/shared/alpha/SKILL.md$" <<<"$tree" && grep -q "^retired/shared/beta/approval.json$" <<<"$tree" && grep -q "^approved/claude/gamma/SKILL.md$" <<<"$tree" && grep -q "^approved/shared/epsilon/SKILL.md$" <<<"$tree" && ! grep -q "^approved/shared/alpha/" <<<"$tree"'
rec="$(git -C "$BARE" show "$branch:retired/shared/beta/retirement.json")"
ok "retirement.json keeps the validator's exact keys under the new rule" \
  'jq -e "keys == [\"evidence\",\"reason\",\"retired_at\",\"schema_version\",\"source_commit\"] and (.evidence | keys) == [\"aggregate_sha256\",\"min_idle_days\",\"nodes_measured\",\"report_generated_at\"] and .reason == \"unused\" and .evidence.aggregate_sha256 == \"$idle_sha\"" >/dev/null <<<"$rec"'
msg="$(git -C "$BARE" log -1 --format=%B "$branch")"
ok "title and commit name the rule" \
  'grep -q "^retire: 2 fleet skills unused since publication" "$GH_STATE/last-title" && grep -q "^retire: 2 fleet skills unused since publication" <<<"$msg" && grep -q "Rule post-publish-idle (ccc-node#3084), publish grace 1d" <<<"$msg"'
ok "PR body shows the rule, the use facts and the thresholds" \
  'grep -q "unused since publication" "$GH_STATE/last-body.md" && grep -qF "| name | holders | approved_at | idle_days | uses | used nodes | last_used_at | audience |" "$GH_STATE/last-body.md" && grep -qE "^\| beta \| 4 \| 2026-02-01T00:00:00Z \| [0-9]+ \| 3 \| 2 \| 2026-02-01T20:00:00Z \| shared \|$" "$GH_STATE/last-body.md" && grep -q "rule=post-publish-idle · min_idle_days=60 · publish_grace_days=1" "$GH_STATE/last-body.md"'
ok "PR body carries no SKILL.md body" '! grep -q "Use when testing" "$GH_STATE/last-body.md"'
ok "gh still never approved, merged or enqueued" '! grep -qE "pr (merge|review)|graphql" "$GH_STATE/calls"'

# --- measurement check: --expect-nodes (#3086) --------------------------------
# A node that drops out of the collection takes its uses with it. The fixture
# aggregate counts 3 nodes (a, b, c).
calls_before="$(grep -c "^pr create" "$GH_STATE/calls")"
branches_before="$(git -C "$BARE" branch --list "retire/*" | wc -l)"
jq '.generated_at = "2026-10-24T00:00:00Z"' "$AGG" > "$TMP/agg-m.json"
out="$(run_tool plan --aggregate "$TMP/agg-m.json")"; rc=$?
ok "plan reports what it measured without the flag" \
  '[ "$rc" = 0 ] && jq -e ".measurement == {nodes: 3, empty_reports: [], superseded_reports: []}" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$TMP/agg-m.json" --expect-nodes 3)"; rc=$?
ok "--expect-nodes passes when the count matches and no report is empty" \
  '[ "$rc" = 0 ] && jq -e ".measurement.expected == 3 and ([.selected[].name] == [\"alpha\",\"beta\",\"gamma\"])" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$TMP/agg-m.json" --expect-nodes 4)"; rc=$?
ok "a node missing from the aggregate fails closed" \
  '[ "$rc" = 2 ] && jq -e ".ok == false and .code == \"nodes_measured_mismatch\" and .detail == {expected: 4, measured: 3}" >/dev/null <<<"$out"'
jq '.superseded_reports = {"b": 1}' "$TMP/agg-m.json" > "$TMP/agg-m-dup.json"
out="$(run_tool plan --aggregate "$TMP/agg-m-dup.json" --expect-nodes 4)"; rc=$?
ok "the mismatch names a node name that was reported twice" \
  '[ "$rc" = 2 ] && jq -e ".code == \"nodes_measured_mismatch\" and .detail.superseded_reports == [\"b\"]" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$TMP/agg-m-dup.json" --expect-nodes 3)"; rc=$?
ok "a re-collected node is fine when the count still matches" '[ "$rc" = 0 ] && jq -e ".measurement.superseded_reports == [\"b\"]" >/dev/null <<<"$out"'
jq '.empty_reports = ["c"]' "$TMP/agg-m.json" > "$TMP/agg-m-empty.json"
out="$(run_tool plan --aggregate "$TMP/agg-m-empty.json" --expect-nodes 3)"; rc=$?
ok "a report with no skills fails closed even when the count matches" \
  '[ "$rc" = 2 ] && jq -e ".code == \"empty_node_reports\" and .detail.nodes == [\"c\"]" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$TMP/agg-m-empty.json")"; rc=$?
ok "without the flag plan still runs and shows the empty report" \
  '[ "$rc" = 0 ] && jq -e ".measurement.empty_reports == [\"c\"]" >/dev/null <<<"$out"'
jq 'del(.empty_reports, .superseded_reports)' "$TMP/agg-m.json" > "$TMP/agg-m-old.json"
out="$(run_tool plan --aggregate "$TMP/agg-m-old.json")"; rc=$?
ok "an aggregate from before #3086 still plans without the flag" '[ "$rc" = 0 ] && jq -e ".measurement == {nodes: 3}" >/dev/null <<<"$out"'
out="$(run_tool plan --aggregate "$TMP/agg-m-old.json" --expect-nodes 3)"; rc=$?
ok "but cannot prove that no report was empty" '[ "$rc" = 2 ] && jq -e ".code == \"aggregate_missing_empty_reports\"" >/dev/null <<<"$out"'
jq '.empty_reports = "none"' "$TMP/agg-m.json" > "$TMP/agg-m-bad.json"
out="$(run_tool plan --aggregate "$TMP/agg-m-bad.json")"; rc=$?
ok "a malformed empty_reports fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"aggregate_invalid\"" >/dev/null <<<"$out"'
out="$(run_tool pr --aggregate "$TMP/agg-m.json")"; rc=$?
ok "the dry run does not need the flag" '[ "$rc" = 0 ] && jq -e ".mode == \"pr-dry-run\"" >/dev/null <<<"$out"'
out="$(run_tool pr --aggregate "$TMP/agg-m.json" --yes)"; rc=$?
ok "pr --yes refuses to run without --expect-nodes" '[ "$rc" = 2 ] && jq -e ".code == \"expect_nodes_required\"" >/dev/null <<<"$out"'
out="$(run_tool pr --aggregate "$IDLE" --yes --rule post-publish-idle)"; rc=$?
ok "under either rule" '[ "$rc" = 2 ] && jq -e ".code == \"expect_nodes_required\"" >/dev/null <<<"$out"'
out="$(run_tool pr --aggregate "$TMP/agg-m.json" --yes --expect-nodes 12)"; rc=$?
ok "pr --yes with a wrong count fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"nodes_measured_mismatch\"" >/dev/null <<<"$out"'
out="$(run_tool pr --aggregate "$TMP/agg-m-empty.json" --yes --expect-nodes 3)"; rc=$?
ok "pr --yes with an empty report fails closed" '[ "$rc" = 2 ] && jq -e ".code == \"empty_node_reports\"" >/dev/null <<<"$out"'
ok "none of the refused runs pushed a branch or called gh" \
  '[ "$(grep -c "^pr create" "$GH_STATE/calls")" = "$calls_before" ] && [ "$(git -C "$BARE" branch --list "retire/*" | wc -l)" = "$branches_before" ]'

echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
