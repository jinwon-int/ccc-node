#!/usr/bin/env bash
# Tests for skill-router.sh / lib/skill_router.py (ccc-node #2645) — the
# UserPromptSubmit routing hook, the routability gate and the measurement
# report. Hermetic: a synthetic skills root under a private CCC_CLAUDE_DIR,
# private state, no network. The hook's fail-open contract (always exit 0,
# silent when unsure) is asserted directly.
# shellcheck disable=SC2034  # out / rc / before are read via eval inside ok()
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
HOOK="$HERE/skill-router.sh"
MOD="$HERE/lib/skill_router.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/lib/test-stub.sh"
ccc_test_reset_hook_env
pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

export HOME="$TMP/home"
export CCC_CLAUDE_DIR="$HOME/.claude"
export CODEX_HOME="$HOME/.codex"
export CCC_STATE_DIR="$CCC_CLAUDE_DIR/state"
export CCC_SKILL_LISTING_CORE="$TMP/core.txt"
unset CCC_SKILL_ROUTER
# Hermetic against the runner: a test started from inside an agent session (or a
# print-mode pipeline) inherits its entrypoint marker.
unset CLAUDE_CODE_ENTRYPOINT CCC_SKILL_ROUTER_UNATTENDED CCC_SKILL_ROUTER_SKIP_ENTRYPOINTS
SKILLS="$CCC_CLAUDE_DIR/skills"; mkdir -p "$SKILLS" "$CODEX_HOME/skills" "$CCC_STATE_DIR"
chmod 700 "$CCC_CLAUDE_DIR"

skill() { # <root> <name> <description>
  mkdir -p "$1/$2"
  printf -- '---\nname: %s\ndescription: %s\n---\n\n# %s\n\nbody\n' "$2" "$3" "$2" > "$1/$2/SKILL.md"
}
skill "$SKILLS" bridge-restart-detached "Use when restarting the telegram bridge or gateway service from inside its own session: detach restart and verification into a systemd transient unit first."
skill "$SKILLS" wiki-operating-log "Use when a durable operating log entry, decision or runbook must be recorded in the family wiki through the PR-first write-path flow."
skill "$SKILLS" hwpx-report-build "Use when producing a Korean hwpx report document that must inherit an institutional form template without Hangul Office installed."
skill "$SKILLS" merge-queue-landing "Use when a reviewed pull request must be enqueued into the GitHub merge queue and its landing confirmed after CI checks pass."
skill "$SKILLS" firewall-port-audit "Use when auditing ufw firewall allow rules and listening ports on a node after a CVE advisory or before exposing a service."
skill "$SKILLS" core-pr-flow "Use when committing, pushing, opening or merging a pull request in fleet repositories: exact-head checks, cross-account review, squash merge."
skill "$CODEX_HOME/skills" codex-only-probe "Use when probing codex runtime skill roots for the router index test: unique zebra quokka tokens."
printf '# core set\ncore-pr-flow\n' > "$CCC_SKILL_LISTING_CORE"
# Not a skill: no frontmatter name match / status off / symlink / oversize.
mkdir -p "$SKILLS/mismatch"; printf -- '---\nname: other\ndescription: Use when x.\n---\n' > "$SKILLS/mismatch/SKILL.md"
mkdir -p "$SKILLS/retired"; printf -- '---\nname: retired\ndescription: Use when retired skill tokens appear in a prompt about retired things.\nstatus: deprecated\n---\n' > "$SKILLS/retired/SKILL.md"
ln -s "$SKILLS/wiki-operating-log" "$SKILLS/linked"
# Not a skill name under the one rule (#3137): a doubled hyphen, 65 characters.
skill "$SKILLS" double--hyphen "Use when a doubled hyphen name must stay out of the router index: walrus tokens."
skill "$SKILLS" "$(printf 'a%.0s' {1..65})" "Use when an over-long name must stay out of the router index: narwhal tokens."

# shellcheck disable=SC2034  # out/rc are read via eval inside ok()
run_hook() { # run_hook <prompt> [session] -> $out $rc
  local payload
  payload="$(jq -nc --arg p "$1" --arg s "${2:-}" '{prompt:$p} + (if $s != "" then {session_id:$s} else {} end)')"
  out="$(printf '%s' "$payload" | bash "$HOOK" 2>/dev/null)"; rc=$?
}
ctx() { jq -r '.hookSpecificOutput.additionalContext' <<<"$out"; }
names() { ctx | grep -oE '^[0-9]+\. `[a-z0-9-]+`' | sed -E 's/.*`([a-z0-9-]+)`/\1/'; }

# ---- index ------------------------------------------------------------------
out="$(python3 "$MOD" index --rebuild --json)"
ok "index scans claude + codex roots and skips mismatched/deprecated/symlinked/misnamed entries" \
  'jq -e ".skills == 7 and .by_runtime.claude == 6 and .by_runtime.codex == 1 and .core_excluded == 1" <<<"$out" >/dev/null'
ok "index cache is owner-only" '[ "$(stat -c %a "$CCC_STATE_DIR/skill-router/index.json")" = 600 ]'
# shellcheck disable=SC2034  # before is read via eval inside ok()
before="$(jq -r .built_at "$CCC_STATE_DIR/skill-router/index.json")"
python3 "$MOD" index --json >/dev/null
ok "unchanged roots reuse the cached index" '[ "$(jq -r .built_at "$CCC_STATE_DIR/skill-router/index.json")" = "$before" ]'
skill "$SKILLS" late-arrival "Use when a skill installed after the index was built must still be routable without a manual rebuild: pelican tokens."
sleep 1; touch "$SKILLS"
out="$(python3 "$MOD" index --json)"
ok "a changed root listing rebuilds the index" 'jq -e ".skills == 8" <<<"$out" >/dev/null'

# ---- hook: suggestions ----------------------------------------------------------
run_hook "브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘" sess-1
ok "a Korean ops prompt routes through the synonym map to the matching skill" \
  '[ "$rc" = 0 ] && [ "$(names | head -1)" = bridge-restart-detached ]'
ok "output is a UserPromptSubmit additionalContext record" \
  'jq -e ".hookSpecificOutput.hookEventName == \"UserPromptSubmit\"" <<<"$out" >/dev/null'
ok "the injected text never echoes the prompt" '! grep -q "돌려서" <<<"$out"'
ok "the injected text stays within budget" '[ "$(ctx | wc -c)" -le 760 ]'
ok "suggestion ledger row is body-free (names + scores + session only)" \
  'jq -e ".session == \"sess-1\" and (.candidates[0].name == \"bridge-restart-detached\") and (keys == [\"candidates\",\"session\",\"ts\"])" "$CCC_STATE_DIR/skill-router/suggestions.jsonl" >/dev/null'
ok "last-<session> file lists the candidate names" \
  'jq -e ".candidates | index(\"bridge-restart-detached\") != null" "$CCC_STATE_DIR/skill-router/last-sess-1.json" >/dev/null'
ok "ledger files are owner-only" '[ "$(stat -c %a "$CCC_STATE_DIR/skill-router/suggestions.jsonl")" = 600 ] && [ "$(stat -c %a "$CCC_STATE_DIR/skill-router/last-sess-1.json")" = 600 ]'

run_hook "hwpx 한글 보고서를 기관 양식 그대로 만들어줘" sess-2
ok "English identifiers inside a Korean prompt route too" '[ "$(names | head -1)" = hwpx-report-build ]'

run_hook "please commit and push, open the pull request and squash merge it after the cross-account review" sess-3
ok "a prompt best served by a core skill yields no suggestion (its description is already listed)" '[ -z "$out" ]'
run_hook "enqueue the reviewed pull request into the merge queue and confirm the landing after the checks pass" sess-4
ok "a non-core skill comparable to the core winner is still suggested" 'grep -q merge-queue-landing <<<"$(names)"'
ok "the core skill itself is never suggested" '! grep -q core-pr-flow <<<"$(names)"'

# ---- hook: silence ------------------------------------------------------------------
for p in "1" "2637 승인" "1. 승인" "1 2 3" "2637 2638 approve" "ok" "000000000000000000000000000000!" "/skillsuggest" "고마워 잘했다" "응 그렇게 해"; do
  run_hook "$p" sess-5
  ok "no suggestion for '$p' (short / approval / slash / no signal)" '[ "$rc" = 0 ] && [ -z "$out" ]'
done
# #2652: copied option replies — approvals with an explanation tail, and any
# reply that starts with an option marker — never get candidates (the words
# are the assistant's own option text, routing on them is an echo).
for p in "1. 2651 승인 (권장)" "2637 2638 승인 — 두 PR 모두 리뷰" "2651 승인 (recommended option)" \
         "1. 브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 — 권장안" "2) 브리지 재시작 전에 분리 유닛으로 돌려서 검증" "3 . 지금 상태로 브리지 재시작 분리 유닛 검증"; do
  run_hook "$p" sess-5
  ok "#2652: no suggestion for copied option reply '$p'" '[ "$rc" = 0 ] && [ -z "$out" ]'
done
# Recommended options are marked up front now ("1. (권장) …", several allowed).
# A pasted option in that form, with or without its number, never routes; a
# real request behind the note still does. (Guards the new convention: the
# numbered form is a choice echo, the bare form carries no skill words.)
for p in "1. (권장) 2651 승인" "(권장) 2651 승인 — 두 PR 모두 리뷰" "(권장) 2637 2638 승인" "2. (권장) 2652 승인 (recommended option)"; do
  run_hook "$p" sess-5
  ok "prefix (권장): no suggestion for copied option reply '$p'" '[ "$rc" = 0 ] && [ -z "$out" ]'
done
run_hook "(권장) 브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘" sess-11
ok "prefix (권장): a real request behind the note still routes" '[ "$(names | head -1)" = bridge-restart-detached ]'
run_hook "2026 브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘" sess-9
ok "#2652: a request that merely starts with a number still routes" '[ "$(names | head -1)" = bridge-restart-detached ]'
ok "silent prompts leave no last-session file" '[ ! -e "$CCC_STATE_DIR/skill-router/last-sess-5.json" ]'
# #2658: the hook only offers skills the calling runtime can invoke. It is
# registered in Claude Code's hooks, so the default runtime is claude.
run_hook "tell me about zebra quokka probing in the codex runtime roots" sess-6
ok "#2658: a codex-only skill is never offered to the claude runtime (default)" '[ "$rc" = 0 ] && [ -z "$out" ]'
CCC_SKILL_ROUTER_RUNTIME=codex run_hook "tell me about zebra quokka probing in the codex runtime roots" sess-6
ok "#2658: CCC_SKILL_ROUTER_RUNTIME=codex routes to codex-root skills" '[ "$(names | head -1)" = codex-only-probe ]'
CCC_SKILL_ROUTER_RUNTIME=codex run_hook "브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘" sess-6
ok "#2658: a claude-only skill is never offered to the codex runtime" '! grep -q bridge-restart-detached <<<"$(names)"'
CCC_SKILL_ROUTER_RUNTIME=piri run_hook "브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘" sess-6
ok "#2658: an unknown runtime is silent rather than wrong" '[ "$rc" = 0 ] && [ -z "$out" ]'
skill "$CODEX_HOME/skills" hwpx-report-build "Use when producing a Korean hwpx report document that must inherit an institutional form template without Hangul Office installed."
sleep 1; touch "$CODEX_HOME/skills"
out="$(python3 "$MOD" index --json)"
ok "#2658: a name in both roots stays one index document listing both runtimes" \
  'jq -e ".skills == 8 and .by_runtime.claude == 7 and .by_runtime.codex == 1" <<<"$out" >/dev/null && jq -e "[.docs[] | select(.name == \"hwpx-report-build\") | .runtimes] == [[\"claude\",\"codex\"]]" "$CCC_STATE_DIR/skill-router/index.json" >/dev/null'
run_hook "hwpx 한글 보고서를 기관 양식 그대로 만들어줘" sess-6
ok "#2658: a skill in both roots routes for claude" '[ "$(names | head -1)" = hwpx-report-build ]'
CCC_SKILL_ROUTER_RUNTIME=codex run_hook "hwpx 한글 보고서를 기관 양식 그대로 만들어줘" sess-6
ok "#2658: … and for codex" '[ "$(names | head -1)" = hwpx-report-build ]'
EXTRA="$TMP/extra-skills"; skill "$EXTRA" osprey-ledger-audit "Use when auditing the osprey ledger rollups for drift between nightly snapshots and the live heron counters."
CCC_SKILL_ROUTER_EXTRA_ROOTS="$EXTRA" run_hook "audit the osprey ledger rollups for drift against the heron counters" sess-6
ok "#2658: operator extra roots are offered to the claude runtime" '[ "$(names | head -1)" = osprey-ledger-audit ]'

CCC_SKILL_ROUTER=0 run_hook "브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘" sess-7
ok "CCC_SKILL_ROUTER=0 silences the hook" '[ "$rc" = 0 ] && [ -z "$out" ]'
: > "$CCC_STATE_DIR/skill-router.off"
run_hook "브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘" sess-8
ok "state/skill-router.off silences the hook" '[ -z "$out" ]'
rm -f "$CCC_STATE_DIR/skill-router.off"

out="$(printf 'not json' | bash "$HOOK" 2>/dev/null)"; rc=$?
ok "malformed hook input fails open" '[ "$rc" = 0 ] && [ -z "$out" ]'
out="$(printf '' | bash "$HOOK" 2>/dev/null)"; rc=$?
ok "empty input fails open" '[ "$rc" = 0 ] && [ -z "$out" ]'
# Here-string, not a pipe: the hook exits before reading stdin when python3 is
# missing, and a producer process would die of SIGPIPE (rc 141 under pipefail).
payload="$(jq -nc '{prompt:"브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘"}')"
out="$(PATH="$TMP/nopy" /bin/bash "$HOOK" <<<"$payload" 2>/dev/null)"; rc=$?
ok "missing python3 fails open" '[ "$rc" = 0 ] && [ -z "$out" ]'

# ---- check-description (autoinstall gate) ----------------------------------------------
out="$(python3 "$MOD" check-description --name copycat --description "Use when a durable operating log entry, decision or runbook must be recorded in the family wiki through the PR-first write-path flow." --json)"; rc=$?
ok "a description copied from an installed skill is shadowed (rc 1)" \
  '[ "$rc" = 1 ] && jq -e ".ok == false and .reason == \"shadowed-by-installed-skill\" and .best_other.name == \"wiki-operating-log\"" <<<"$out" >/dev/null'
out="$(python3 "$MOD" check-description --name matrix-room-mode-switch --description "Use when a Matrix room must move between alert and agent modes and the sender bots need a coordinated restart afterwards." --json)"; rc=$?
ok "a distinctive description passes (rc 0)" '[ "$rc" = 0 ] && jq -e ".ok == true and .distinct_tokens >= 6" <<<"$out" >/dev/null'
out="$(python3 "$MOD" check-description --name tiny --description "Use when deploying." 2>&1)"; rc=$?
ok "a description with too few content tokens fails" '[ "$rc" = 1 ] && grep -q "too-few-content-tokens" <<<"$out"'
out="$(python3 "$MOD" check-description --name x 2>&1)"; rc=$?
ok "check-description without a description is a usage error (rc 2)" '[ "$rc" = 2 ]'
# shellcheck disable=SC2034  # rc is read via eval inside ok()
out="$(python3 "$MOD" check-description --name wiki-operating-log --description "Use when a durable operating log entry, decision or runbook must be recorded in the family wiki through the PR-first write-path flow." --json)"; rc=$?
ok "re-checking an installed skill against itself is not a self-shadow" '[ "$rc" = 0 ]'

# ---- report -------------------------------------------------------------------------------
USAGE="$CCC_STATE_DIR/skill-usage"; mkdir -p "$USAGE"
now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
printf '{"ts":"%s","skill":"bridge-restart-detached","tool":"Skill","runtime":"claude","suggested":true}\n{"ts":"%s","skill":"hwpx-report-build","tool":"Skill","runtime":"claude","suggested":false}\n{"ts":"%s","skill":"core-pr-flow","tool":"Skill","runtime":"claude"}\n{"ts":"%s","skill":"wiki-operating-log","tool":"Read","runtime":"claude","suggested":true}\n{"ts":"2020-01-01T00:00:00Z","skill":"ancient","tool":"Skill","runtime":"claude","suggested":true}\n' "$now" "$now" "$now" "$now" > "$USAGE/usage.jsonl"
out="$(python3 "$MOD" report --days 7 --json)"
ok "report counts prompts with suggestions in the window" 'jq -e ".prompts_with_suggestions >= 3" <<<"$out" >/dev/null'
ok "report hit rate uses tagged Skill invocations only (1 of 2 tagged → 0.5), Read rows and untagged rows excluded" \
  'jq -e ".skill_invocations == 3 and .invocations_tagged == 2 and .invocations_following_a_suggestion == 1 and .hit_rate == 0.5" <<<"$out" >/dev/null'
ok "report lists suggested-never-used and used-never-suggested" \
  'jq -e "(.suggested_never_used | map(.[0]) | index(\"merge-queue-landing\") != null) and (.used_never_suggested | map(.[0]) | index(\"core-pr-flow\") != null)" <<<"$out" >/dev/null'
out="$(python3 "$MOD" report --days 7)"
ok "text report renders the headline lines" 'grep -q "followed a suggestion" <<<"$out" && grep -q "prompts with suggestions" <<<"$out"'

# ---- #2748: match precision ------------------------------------------------------------
# Synthetic fixtures only. A four-member family (relay/sync/mirror are generic:
# in more than GENERIC_DF_FLOOR skills) and one skill that a single Korean
# word used to reach through four synonym targets.
skill "$SKILLS" relay-sync-kestrel-rotate "Use when the relay sync mirror for the kestrel shard needs a rotate pass before the nightly window."
skill "$SKILLS" relay-sync-puffin-prune "Use when the relay sync mirror for the puffin shard needs a prune pass before the nightly window."
skill "$SKILLS" relay-sync-gannet-replay "Use when the relay sync mirror for the gannet shard needs a replay pass before the nightly window."
skill "$SKILLS" relay-sync-curlew-export "Use when the relay sync mirror for the curlew shard needs an export pass before the nightly window."
skill "$SKILLS" counter-audit-check "Use when somebody must check and verify the tally counters, audit the totals and diagnose any gap."
sleep 1; touch "$SKILLS"
python3 "$MOD" index --json >/dev/null
filler() { # filler <n> -> n distinct letter-only words no skill mentions
  python3 -c 'import sys; print(" ".join("zq" + chr(97 + i // 26) + chr(97 + i % 26) + "x" for i in range(int(sys.argv[1]))))' "$1"
}

run_hook "그거 한번 점검 좀 해줘 부탁해" sess-p1
ok "#2748: one prompt word is one concept — a synonym line with four targets cannot match alone" '[ "$rc" = 0 ] && [ -z "$out" ]'
run_hook "relay sync mirror 쪽 좀 봐줘 지금" sess-p1
ok "#2748: family (generic) tokens alone are not evidence" '[ -z "$out" ]'
run_hook "kestrel 쪽 relay sync rotate 한번 돌려줘" sess-p2
ok "#2748: two distinctive name words pick the one family member, not its siblings" '[ "$(names | tr "\n" " ")" = "relay-sync-kestrel-rotate " ]'
run_hook "kestrel 쪽 relay sync 좀 봐줘 지금" sess-p1
ok "#2748: one distinctive name word plus family words is not enough" '[ -z "$out" ]'

run_hook "cve advisory 나온 뒤에 ufw allow rules 정리해줘" sess-p3
ok "#2748: a focused prompt in the description's own words still routes without name words" '[ "$(names | head -1)" = firewall-port-audit ]'
run_hook "cve advisory 나온 뒤에 ufw allow rules 정리해줘 $(filler 60)" sess-p1
ok "#2748: the same few description words inside a pasted block do not" '[ -z "$out" ]'
run_hook "텔레그램 브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘 $(filler 60)" sess-p4
ok "#2748: a name-anchored request is still found in a long prompt (coverage window)" '[ "$(names | head -1)" = bridge-restart-detached ]'
run_hook "텔레그램 브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘 $(filler 600)" sess-p1
ok "#2748: a prompt over MAX_PROMPT_CHARS is a pasted document — skipped" '[ "$rc" = 0 ] && [ -z "$out" ]'

run_hook "브리지 재시작 지금 바로 해줘" sess-p5
ok "#2748: a two-word request routes" '[ "$(names | head -1)" = bridge-restart-detached ]'
run_hook "브리지 재시작은 누가 하는 거야?" sess-p1
ok "#2748: the same two words in a pure question do not" '[ -z "$out" ]'
run_hook "브리지 재시작 지금 할 수 있을까?" sess-p6
ok "#2748: a request in question form (…할 수 있을까?) still routes" '[ "$(names | head -1)" = bridge-restart-detached ]'
run_hook "브리지 재시작은 분리 유닛으로 하는 거야?" sess-p7
ok "#2748: a pure question with one more shared concept routes" '[ "$(names | head -1)" = bridge-restart-detached ]'

for p in "Reply with the single word PONG." "Name two tools you can call." "Answer in one line: which bridge restart unit are you?" "respond with exactly: bridge restart detached"; do
  run_hook "$p" sess-p1
  ok "#2748: no suggestion for probe '$p'" '[ "$rc" = 0 ] && [ -z "$out" ]'
done
ok "#2748: silent precision cases leave no last-session file" '[ ! -e "$CCC_STATE_DIR/skill-router/last-sess-p1.json" ]'

# Unit level: surface matching, concepts, the pruned synonym lines, skip reasons.
out="$(python3 - "$MOD" <<'PY' 2>&1
import importlib.util, sys
spec = importlib.util.spec_from_file_location("skill_router", sys.argv[1])
R = importlib.util.module_from_spec(spec); spec.loader.exec_module(R)
syn = R.load_synonyms()
bad = []
def check(label, cond):
    if not cond:
        bad.append(label)
def toks(text):
    return set(R.prompt_concepts(text, syn)[0])
# ASCII surfaces are whole tokens.
check("pr inside provider", not R.surface_matches("the provider approval probe", "pr"))
check("ci inside decision", not R.surface_matches("an explicit decision", "ci"))
check("pr as a token", R.surface_matches("open a pr now", "pr") and R.surface_matches("pr-first flow", "pr"))
check("no pull/request from english prose", not {"pull", "request"} & toks("the provider procedure is explicit about approval"))
# Short Korean surfaces start a word; longer ones match anywhere.
check("머지 inside 나머지", not R.surface_matches("나머지는 내일 하자", "머지"))
check("워드 inside 키워드", not R.surface_matches("검색 키워드 목록", "워드"))
check("머지 with an ending", R.surface_matches("바로 머지해줘", "머지") and R.surface_matches("검토·머지", "머지"))
check("long surface inside a compound", R.surface_matches("팀파일보관함에 올려줘", "파일보관함"))
# One surface is one concept; a phrase still counts per word.
tokens, concept_of = R.prompt_concepts("테스트 다시 돌려줘", syn)
check("테스트 is one concept", {"test", "tests"} <= set(tokens) and concept_of["test"] == concept_of["tests"])
tokens, concept_of = R.prompt_concepts("머지 큐에 넣어줘", syn)
check("머지 큐 is two concepts", concept_of["merge"] != concept_of["queue"])
# Pruned lines: a common word no longer reaches a domain it does not name.
check("문제 is not a quiz item", not {"question", "nclex", "item"} & toks("빌드가 느려지는 문제 좀 봐줘"))
check("감사합니다 is not an audit", "audit" not in toks("감사합니다 덕분에 잘 끝났어요"))
check("체크박스 is not ci checks", not {"checks", "ci"} & toks("설정 화면에 체크박스 하나 추가해줘"))
check("키우다/키워드 is not a credential", not {"key", "credential"} & toks("아이콘을 키우고 검색 키워드 칸도 넣어줘"))
check("승인 is not review", "review" not in toks("이번 변경은 승인해도 돼"))
check("브리지 is not telegram", "telegram" not in toks("브리지 로그 좀 보여줘"))
check("한글 alone is not hwp", not {"hwp", "hwpx"} & toks("한글로 답해줘") and {"hwp", "hwpx"} <= toks("한글 파일로 만들어줘"))
# Numbers and ids are not content words; generic needs a real family.
ranker = R.Ranker(R.load_index().get("docs") or [])
check("numbers are noise", ranker.is_noise("2026") and ranker.is_noise("10.14") and ranker.is_noise("913e077e"))
check("words are not noise", not ranker.is_noise("ufw") and not ranker.is_noise("unknownword"))
check("family tokens are generic", ranker.is_generic("relay") and ranker.is_generic("sync"))
check("member tokens are not", not ranker.is_generic("kestrel") and not ranker.is_generic("bridge"))
# Questions and probes.
check("pure question (ko)", R.is_pure_question("백업은 매일 밤에 도는 거야? 아니면 주말에만 돌아?"))
check("pure question (en)", R.is_pure_question("Does the nightly backup run on every node?"))
check("question + request", not R.is_pure_question("로그가 제일 큰 노드가 어디야? 거기부터 정리하자"))
check("proposal question", not R.is_pure_question("다음부터 자동으로 알려줄 방법 없을까?"))
check("can-you question", not R.is_pure_question("Can you restart the bridge detached?"))
check("statement", not R.is_pure_question("run.py 를 v1.2 로 올려줘"))
check("probe", R._skip_reason("Reply with exactly: pong") == "probe" and R._skip_reason("List two tools you can call.") == "probe")
check("korean request is not a probe", R._skip_reason("브리지 재시작 지금 바로 해줘") is None)
check("long", R._skip_reason("브리지 재시작 " + "가" * R.MAX_PROMPT_CHARS) == "long")
print("bad: " + "; ".join(bad) if bad else "unit-ok")
PY
)"
ok "#2748: surface matching, concept grouping, pruned synonyms, noise/generic, question and probe rules ($out)" '[ "$out" = unit-ok ]'

# ---- #2748: unattended runs are skipped, every silent prompt leaves a reason ----------------
# Measured on the fleet: 95 % of all suggestions went to print-mode runs (timers,
# pipelines) where nobody picks a skill. The hook stays silent there and counts why.
SKIPS="$CCC_STATE_DIR/skill-router/skips.jsonl"
REQ="텔레그램 브리지 재시작 안전하게 돌려서 확인까지 해줘"
sug_rows() { wc -l < "$CCC_STATE_DIR/skill-router/suggestions.jsonl"; }
reason_count() { jq -c --arg r "$1" 'select(.reason == $r)' "$SKIPS" 2>/dev/null | wc -l; }
run_hook "$REQ" sess-u0
ok "#2748: baseline — the request routes when no entrypoint marker is set" '[ "$(names | head -1)" = bridge-restart-detached ]'
rm -f "$SKIPS"; before="$(sug_rows)"
export CLAUDE_CODE_ENTRYPOINT=sdk-cli
run_hook "$REQ" sess-u1
ok "#2748: a print-mode run (sdk-cli) gets no suggestion" '[ "$rc" = 0 ] && [ -z "$out" ]'
ok "#2748: … writes no suggestion row and no last-session file" \
  '[ "$(sug_rows)" = "$before" ] && [ ! -e "$CCC_STATE_DIR/skill-router/last-sess-u1.json" ]'
ok "#2748: … and leaves one skip row with reason unattended" '[ "$(reason_count unattended)" = 1 ]'
ok "#2748: the skip ledger is body-free (reason + ts only) and owner-only" \
  'jq -e "keys == [\"reason\",\"ts\"]" "$SKIPS" >/dev/null && ! grep -q "브리지" "$SKIPS" && [ "$(stat -c %a "$SKIPS")" = 600 ]'
CCC_SKILL_ROUTER_UNATTENDED=allow run_hook "$REQ" sess-u2
ok "#2748: CCC_SKILL_ROUTER_UNATTENDED=allow lets a pipeline opt in" '[ "$(names | head -1)" = bridge-restart-detached ]'
CCC_SKILL_ROUTER_SKIP_ENTRYPOINTS="" run_hook "$REQ" sess-u3
ok "#2748: an empty skip list turns the rule off" '[ "$(names | head -1)" = bridge-restart-detached ]'
for ep in cli sdk-py sdk-ts SDK-PY; do
  CLAUDE_CODE_ENTRYPOINT="$ep" run_hook "$REQ" "sess-u-$ep"
  ok "#2748: entrypoint $ep keeps routing (attended CLI, bridges, SDK agents)" '[ "$(names | head -1)" = bridge-restart-detached ]'
done
CLAUDE_CODE_ENTRYPOINT=sdk-py CCC_SKILL_ROUTER_SKIP_ENTRYPOINTS="sdk-cli, SDK-PY" run_hook "$REQ" sess-u4
ok "#2748: the skip list is configurable (comma/space separated, case-insensitive)" '[ -z "$out" ] && [ "$(reason_count unattended)" = 2 ]'
CLAUDE_CODE_ENTRYPOINT=sdk-cli CCC_SKILL_ROUTER=0 run_hook "$REQ" sess-u5
ok "#2748: the kill switch still wins and counts nothing" '[ -z "$out" ] && [ "$(reason_count unattended)" = 2 ]'
unset CLAUDE_CODE_ENTRYPOINT
# the other silent paths are counted too — the report needs the denominator
# (ledger timestamps are whole seconds: start this window on a fresh one)
rm -f "$SKIPS"; sleep 1
run_hook "네" sess-s1
run_hook "2637 2638 2639 승인" sess-s2
run_hook "/doctor --fix now please" sess-s3
run_hook "Reply with exactly: pong" sess-s4
run_hook "zqaax zqabx zqacx zqadx zqaex zqafx zqagx 처리해줘" sess-s5
run_hook "$REQ" sess-s6
ok "#2748: short / approval / slash-command / probe / no-candidates each leave their reason" \
  '[ "$(jq -r .reason "$SKIPS" | sort | tr "\n" " ")" = "approval no-candidates probe short slash-command " ]'
ok "#2748: a prompt that got a suggestion leaves no skip row" '[ "$(wc -l < "$SKIPS")" = 5 ]'
out="$(python3 "$MOD" report --days 7 --json)"
ok "#2748: report carries skip counts and a suggestion rate over scored prompts (1 of 2)" \
  'jq -e ".skipped[\"no-candidates\"] == 1 and .skipped.short == 1 and .prompts_scored == 2 and .suggestion_rate == 0.5" <<<"$out" >/dev/null'
out="$(python3 "$MOD" report --days 7)"
ok "#2748: text report prints scored prompts and the reasons" 'grep -q "prompts scored" <<<"$out" && grep -q "no suggestion, by reason" <<<"$out" && grep -q "short×1" <<<"$out"'
rm -f "$SKIPS"
out="$(python3 "$MOD" report --days 7 --json)"
ok "#2748: without a skip ledger the report gives no rate instead of a wrong one" \
  'jq -e ".prompts_scored == null and .suggestion_rate == null and .skipped == {}" <<<"$out" >/dev/null'
# the ledger is a counter: past the cap the older half goes, the hook stays silent and fast
python3 - "$SKIPS" <<'PY'
import sys
row = '{"reason": "short", "ts": "2026-01-01T00:00:00Z"}\n'
open(sys.argv[1], "w").write(row * (600 * 1024 // len(row)))
PY
big="$(wc -l < "$SKIPS")"
run_hook "네" sess-s7
ok "#2748: an oversized skip ledger is halved, the new row appended, the file stays owner-only" \
  '[ "$(wc -l < "$SKIPS")" -lt "$big" ] && [ "$(wc -l < "$SKIPS")" -gt $((big / 2 - 2)) ] && [ "$(tail -1 "$SKIPS" | jq -r .reason)" = short ] && [ "$(stat -c %a "$SKIPS")" = 600 ]'
chmod 500 "$CCC_STATE_DIR/skill-router"
CLAUDE_CODE_ENTRYPOINT=sdk-cli run_hook "$REQ" sess-s8
ok "#2748: an unwritable state dir never fails the hook" '[ "$rc" = 0 ] && [ -z "$out" ]'
chmod 700 "$CCC_STATE_DIR/skill-router"

# ---- #3362: a chat reply is judged by the operator's own words ---------------------------
# Since numbered questions (#3120) a reply arrives as "[답장 대상 #seq · name]" + the
# assistant's message + a blank line + the answer. The quoted message is full of
# skill words, so scoring it suggested skills for the previous turn and hid the
# option marker the choice-echo rule (#2652) looks for.
ASKED=$'## 브리지 재시작 준비 끝\n\n텔레그램 브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 마쳤습니다.\n\n> 인용한 줄\n\n**[답변 필요]** 하나만 선택\n1. (권장) 브리지 재시작 분리 유닛으로 실행\n2. 지금은 보류'
HEAD3362='[답장 대상 #87288 · agent-a]'
run_hook "$ASKED" sess-r0
ok "#3362: baseline — the quoted message alone would route" '[ "$(names | head -1)" = bridge-restart-detached ]'
rm -f "$SKIPS"; before="$(sug_rows)"
run_hook "$HEAD3362"$'\n'"$ASKED"$'\n\n1. (권장) 브리지 재시작 분리 유닛으로 실행' sess-r1
ok "#3362: an option sent back in a reply gets no suggestion" '[ "$rc" = 0 ] && [ -z "$out" ]'
ok "#3362: … counts as a choice echo again" '[ "$(reason_count choice-echo)" = 1 ]'
run_hook "$HEAD3362"$'\r\n'"${ASKED//$'\n'/$'\r\n'}"$'\r\n\r\n1. (권장) 브리지 재시작 분리 유닛으로 실행\r\n' sess-r1
ok "#3362: … also with CRLF line ends" '[ -z "$out" ] && [ "$(reason_count choice-echo)" = 2 ]'
run_hook $'> agent-a #87288: 브리지 재시작 분리 유닛으로 검증 · [답변 필요] 하나만 선택 · 2개\n\n1. (권장) 브리지 재시작 분리 유닛으로 실행' sess-r1
ok "#3362: … and behind a raw '>' quote head" '[ -z "$out" ] && [ "$(reason_count choice-echo)" = 3 ]'
run_hook "$HEAD3362"$'\n'"$ASKED"$'\n\n답변 안 함' sess-r1
ok "#3362: a dismissed question gets none" '[ -z "$out" ] && [ "$(reason_count short)" = 1 ]'
run_hook "$HEAD3362"$'\n'"$ASKED"$'\n\n좋습니다. 그 순서대로 진행해 주세요' sess-r1
ok "#3362: a free-text answer that names no skill gets none from the quoted message" '[ -z "$out" ] && [ "$(reason_count no-candidates)" = 1 ]'
run_hook "$HEAD3362"$'\n브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘' sess-r1
ok "#3362: a reply whose answer cannot be told apart gets none" '[ "$rc" = 0 ] && [ -z "$out" ] && [ "$(reason_count short)" = 2 ]'
ok "#3362: none of these replies left a suggestion row" '[ "$(sug_rows)" = "$before" ] && [ ! -e "$CCC_STATE_DIR/skill-router/last-sess-r1.json" ]'
run_hook "$HEAD3362"$'\n'"$ASKED"$'\n\nhwpx 한글 보고서를 기관 양식 그대로 만들어줘' sess-r2
ok "#3362: a request in a reply routes on its own words only" '[ "$(names | tr "\n" " ")" = "hwpx-report-build " ]'
run_hook "$HEAD3362"$'\n'"$ASKED $(filler 600)"$'\n\nhwpx 한글 보고서를 기관 양식 그대로 만들어줘' sess-r3
ok "#3362: … however long the quoted message is" '[ "$(names | tr "\n" " ")" = "hwpx-report-build " ]'
# Not a reply: the whole prompt is still scored, paragraphs and all.
run_hook $'텔레그램 브리지 재시작 전에 분리 유닛으로 돌려줘\n\n끝나면 알려줘' sess-r4
ok "#3362: a request of several paragraphs is still read whole" '[ "$(names | head -1)" = bridge-restart-detached ]'
run_hook $'[external_event: github_merge_queue]\nThe reviewed pull request was enqueued into the merge queue; confirm the landing.\n\nContinue.' sess-r5
ok "#3362: a machine notice is still read whole" 'grep -q merge-queue-landing <<<"$(names)"'
run_hook $'브리지 재시작 전에 분리 유닛으로 돌려서 검증해줘\n[답장 대상 #1 · agent-a]\n표식이 글 중간에 있는 경우\n\n확인 부탁' sess-r6
ok "#3362: the reply header counts only at the very start" '[ "$(names | head -1)" = bridge-restart-detached ]'

# The router keeps its own copy of the split (why: see owner_text). It must agree
# with delegated_reply.answer_body and the bridge's parse_reply.
out="$(python3 - "$MOD" "$HERE/lib/delegated_reply.py" "$HERE/../../bridge/core/hande/question_ledger.py" <<'PY' 2>&1
import importlib.util, sys
def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec); sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
sys.dont_write_bytecode = True
R, D, Q = (load(path, name) for path, name in zip(sys.argv[1:], ("skill_router", "delegated_reply", "question_ledger")))
head = "[답장 대상 #87288 · agent-a]\n"
asked = "제목\n\n본문 한 줄\n\n**[답변 필요]** 하나만 선택\n1. (권장) 41 승인\n2. 41 보류"
same = {
    "option": head + asked + "\n\n1. (권장) 41 승인",
    "two options": head + asked + "\n\n1. 하나\n2. 둘",
    "free text": head + asked + "\n\n브리지 로그 좀 보여줘",
    "crlf": (head + asked + "\n\n41 승인").replace("\n", "\r\n"),
    "name with brackets": "[답장 대상 #1 · agent [a] · b]\n" + asked + "\n\n네",
    "raw quote": "> agent-a #87288: [답변 필요] 하나만 선택 · 2개\n\n2. 41 보류",
    "old quote, no gap": "> [답변 필요] 하나만 선택 · 2개\n답변 안 함",
    "plain": "브리지 재시작해줘",
    "plain paragraphs": "첫 문단\n\n둘째 문단",
    "header without a number": "[답장 대상 #x · agent-a]\n원문\n\n답",
    "header not first": "앞 글\n[답장 대상 #1 · agent-a]\n원문\n\n답",
    "event": "[external_event: github_pr_ci]\n\nContinue.",
}
bad = []
for label, prompt in same.items():
    got = [R.owner_text(prompt).strip(), D.answer_body(prompt).strip(), Q.parse_reply(prompt)["body"].strip()]
    if len(set(got)) != 1 or not got[0]:
        bad.append(f"{label}: {got}")
for label in ("plain", "plain paragraphs", "header without a number", "header not first", "event"):
    if R.owner_text(same[label]) != same[label]:
        bad.append(f"{label}: changed")
if R.owner_text(head + "원문뿐") != "" or D.answer_body(head + "원문뿐") != "":
    bad.append("no gap: must be empty")
if R.owner_text(head + asked + "\n\n답\n\n") != "답":
    bad.append("trailing blank lines hide the answer")
print("bad: " + "; ".join(bad) if bad else "split-ok")
PY
)"
ok "#3362: the router, the approval hook and the bridge split a reply alike ($out)" '[ "$out" = split-ok ]'

# ---- #2960: cached-bytecode launcher -------------------------------------------
LAUNCHER="$HERE/lib/skill_router_run.py"
ok "#2960: launcher ships beside the module" '[ -f "$LAUNCHER" ]'
REQ2960="브리지 재시작 전에 분리 유닛으로 돌려서 검증까지 해줘"
p1="$(jq -nc --arg p "$REQ2960" '{prompt:$p, session_id:"sess-2960-a"}')"
p2="$(jq -nc --arg p "$REQ2960" '{prompt:$p, session_id:"sess-2960-b"}')"
out_mod="$(printf '%s' "$p1" | python3 "$MOD" suggest 2>/dev/null)"
out_run="$(printf '%s' "$p2" | python3 "$LAUNCHER" suggest 2>/dev/null)"
ok "#2960: launcher output matches the module run (fresh sessions)" \
  '[ -n "$out_mod" ] && [ "$out_mod" = "$out_run" ]'
rc=0; out_run="$(python3 "$LAUNCHER" no-such-command 2>/dev/null)" || rc=$?
ok "#2960: launcher passes the module exit status through" '[ "$rc" = 2 ] && [ -z "$out_run" ]'
# A launcher whose sibling module cannot import still exits 0, silently.
mkdir -p "$TMP/broken-lib"
cp "$LAUNCHER" "$TMP/broken-lib/skill_router_run.py"
printf 'raise RuntimeError("broken")\n' > "$TMP/broken-lib/skill_router.py"
rc=0; out_run="$(printf '%s' "$p1" | python3 "$TMP/broken-lib/skill_router_run.py" suggest 2>&1)" || rc=$?
ok "#2960: a failing import is fail-open (exit 0, no output)" '[ "$rc" = 0 ] && [ -z "$out_run" ]'
# A tree that predates the launcher still routes through the module.
mkdir -p "$TMP/old-tree/lib"
cp "$HOOK" "$TMP/old-tree/skill-router.sh"
cp "$MOD" "$TMP/old-tree/lib/skill_router.py"
cp "$HERE"/lib/skill-router-synonyms.txt "$TMP/old-tree/lib/" 2>/dev/null || true
p3="$(jq -nc --arg p "$REQ2960" '{prompt:$p, session_id:"sess-2960-c"}')"
out_old="$(printf '%s' "$p3" | bash "$TMP/old-tree/skill-router.sh" 2>/dev/null)"
ok "#2960: without the launcher the hook falls back to the module" '[ -n "$out_old" ] && [ "$out_old" = "$out_mod" ]'

# ---- #3403: a skill suggested again and again, never opened, is held back ---------------
SUG="$CCC_STATE_DIR/skill-router/suggestions.jsonl"
USE="$CCC_STATE_DIR/skill-usage/usage.jsonl"; mkdir -p "${USE%/*}"
cp "$SUG" "$TMP/sug.bak"
BRIDGE_MD="$SKILLS/bridge-restart-detached/SKILL.md"
ago() { date -u -d "-$1" +%Y-%m-%dT%H:%M:%SZ; }
offered() { # offered <count> <age> — replace the ledger with that many bridge suggestions
  local ts i; ts="$(ago "$2")"; : > "$SUG"
  for ((i = 0; i < $1; i++)); do
    printf '{"candidates": [{"name": "bridge-restart-detached", "score": 9.1}], "session": "h", "ts": "%s"}\n' "$ts" >> "$SUG"
  done
}
used() { printf '{"ts":"%s","skill":"%s","tool":"%s","runtime":"claude"}\n' "$(ago "$3")" "$1" "$2"; }
top() { names | head -1; }
touch -d '60 days ago' "$BRIDGE_MD"
used wiki-operating-log Skill '2 days' > "$USE"
offered 9 '3 days'; run_hook "$REQ" sess-h1
ok "#3403: nine ignored suggestions are not enough" '[ "$(top)" = bridge-restart-detached ]'
offered 10 '3 days'; rm -f "$SKIPS"; run_hook "$REQ" sess-h2
ok "#3403: ten ignored suggestions hold the skill back" '[ "$rc" = 0 ] && [ -z "$out" ]'
ok "#3403: … counted as history, with no suggestion row and no last-session file" \
  '[ "$(reason_count history)" = 1 ] && [ "$(sug_rows)" = 10 ] && [ ! -e "$CCC_STATE_DIR/skill-router/last-sess-h2.json" ]'
out="$(python3 "$MOD" report --days 7 --json)"
ok "#3403: a held-back prompt stays in the scored denominator" 'jq -e ".skipped.history == 1 and .prompts_scored == 1" <<<"$out" >/dev/null'
run_hook "hwpx 한글 보고서를 기관 양식 그대로 만들어줘" sess-h3
ok "#3403: other skills are still suggested" '[ "$(top)" = hwpx-report-build ]'
offered 10 '3 days'
CCC_SKILL_ROUTER_HISTORY=0 run_hook "$REQ" sess-h4
ok "#3403: CCC_SKILL_ROUTER_HISTORY=0 turns the gate off" '[ "$(top)" = bridge-restart-detached ]'
offered 10 '29 days'; run_hook "$REQ" sess-h5
ok "#3403: suggestions older than the window are forgotten" '[ "$(top)" = bridge-restart-detached ]'
offered 10 '3 days'
for tool in Skill Read Bash; do
  { used wiki-operating-log Skill '2 days'; used bridge-restart-detached "$tool" '20 days'; } > "$USE"
  offered 10 '3 days'; run_hook "$REQ" "sess-h6-$tool"
  ok "#3403: one use through $tool in the window keeps the skill" '[ "$(top)" = bridge-restart-detached ]'
done
{ used wiki-operating-log Skill '2 days'; used bridge-restart-detached Skill '40 days'; } > "$USE"
offered 10 '3 days'; run_hook "$REQ" sess-h7
ok "#3403: a use before the window does not" '[ -z "$out" ]'
touch -d '1 day ago' "$BRIDGE_MD"; run_hook "$REQ" sess-h8
ok "#3403: a skill file changed since then starts afresh" '[ "$(top)" = bridge-restart-detached ]'
touch -d '60 days ago' "$BRIDGE_MD"
# A silent usage ledger looks the same as an unused skill: hold nothing back.
for case in missing empty stale garbage; do
  case "$case" in
    missing) rm -f "$USE" ;;
    empty) : > "$USE" ;;
    stale) used wiki-operating-log Skill '40 days' > "$USE" ;;
    garbage) printf 'not json\n[1]\n' > "$USE" ;;
  esac
  offered 10 '3 days'; run_hook "$REQ" "sess-h9-$case"
  ok "#3403: a $case usage ledger holds nothing back" '[ "$rc" = 0 ] && [ "$(top)" = bridge-restart-detached ]'
done
rm -f "$USE"; cp "$TMP/sug.bak" "$SUG"

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
