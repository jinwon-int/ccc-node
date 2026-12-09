#!/usr/bin/env bash
# claude/headless.test.sh — fake-claude tests for ccc-headless failure diagnostics.
#
# 회귀 방지 대상: 실패 경로에서 stdout 을 버려 진단 근거가 사라지는 것.
# `claude --output-format json` 은 오류 본문을 stdout 으로 내므로, stderr 만
# 보존하면 "claude exited 1" 한 줄만 남는다 (agent-cron prompt 태스크 4건 실측).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
RUNNER="$HERE/headless.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
pass=0; fail=0
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; fi; }

# stdout 으로만 오류를 내고 종료코드 1 로 죽는 가짜 claude — 실제 실패 모양이다.
FAKE_FAIL="$TMP/claude-fail"
cat > "$FAKE_FAIL" <<'SH'
#!/usr/bin/env bash
printf '%s\n' '{"type":"result","is_error":true,"error":"OAuth token expired"}'
exit 1
SH
chmod +x "$FAKE_FAIL"

# shellcheck disable=SC2034 # consumed through eval in ok()
err="$(CCC_CLAUDE_BIN="$FAKE_FAIL" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
# shellcheck disable=SC2034 # consumed through eval in ok()
rc=$?
ok "failed run mirrors the claude exit code" '[ "$rc" = 1 ]'
ok "failed run names the binary and exit code" 'grep -q "exited 1" <<<"$err"'
ok "failed run surfaces the stdout error body" 'grep -q "OAuth token expired" <<<"$err"'
ok "failed run labels the stdout capture" 'grep -q "ccc-headless: stdout (first" <<<"$err"'
ok "failed run keeps the error body off stdout" '[ -z "$(CCC_CLAUDE_BIN="$FAKE_FAIL" bash "$RUNNER" "probe" 2>/dev/null)" ]'

# 캡 적용: 큰 stdout 은 잘려야 한다(스풀/런히스토리 범람 방지).
#
# 길이는 **표식 문자를 세지 말고** 라벨 줄 뒤의 본문을 잘라서 잰다. 전체 stderr
# 에서 글자를 세면 러너 자신의 메시지와 경로가 같이 잡혀 틀린다 — 'x' 는
# "exited" 에 들어 있고(이 테스트가 처음 그렇게 틀렸다), 'Z' 는 mktemp 경로에
# 섞여 들어온다(실측 200회 중 28회). 후자는 로컬에서는 통과하고 CI 에서만
# 깨지는 flaky 로 나타났다.
FAKE_BIG="$TMP/claude-big"
cat > "$FAKE_BIG" <<'SH'
#!/usr/bin/env bash
head -c 5000 /dev/zero | tr '\0' 'Z'
exit 1
SH
chmod +x "$FAKE_BIG"
# shellcheck disable=SC2034 # consumed through eval in ok()
errbig="$(CCC_HEADLESS_FAIL_STDOUT_BYTES=64 CCC_CLAUDE_BIN="$FAKE_BIG" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
# 라벨 줄 다음부터가 캡처 본문이다.
# shellcheck disable=SC2034 # consumed through eval in ok()
bigbody="$(printf '%s' "$errbig" | sed -n '/^ccc-headless: stdout (first/,$p' | tail -n +2)"
ok "stdout capture honours the byte cap" '[ "${#bigbody}" = 64 ]'
ok "stdout capture body is exactly the payload head" '[ "$bigbody" = "$(head -c 64 /dev/zero | tr "\0" "Z")" ]'
ok "stdout capture reports the full size" 'grep -q "of 5000B" <<<"$errbig"'

# 0 은 캡처를 끈다 — 민감 출력이 우려되는 호출자용 탈출구.
# shellcheck disable=SC2034 # consumed through eval in ok()
erroff="$(CCC_HEADLESS_FAIL_STDOUT_BYTES=0 CCC_CLAUDE_BIN="$FAKE_FAIL" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
ok "zero cap disables the stdout capture" '! grep -q "OAuth token expired" <<<"$erroff"'
ok "zero cap still reports the failure" 'grep -q "exited 1" <<<"$erroff"'

# 비정상 캡 값은 기본값으로 안전하게 되돌아간다.
# shellcheck disable=SC2034 # consumed through eval in ok()
errbad="$(CCC_HEADLESS_FAIL_STDOUT_BYTES=abc CCC_CLAUDE_BIN="$FAKE_FAIL" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
ok "invalid cap falls back to the default" 'grep -q "OAuth token expired" <<<"$errbad"'

# stderr 보존은 기존 계약이다 — 함께 지킨다.
FAKE_ERR="$TMP/claude-stderr"
cat > "$FAKE_ERR" <<'SH'
#!/usr/bin/env bash
echo "boom on stderr" >&2
exit 3
SH
chmod +x "$FAKE_ERR"
# shellcheck disable=SC2034 # consumed through eval in ok()
err3="$(CCC_CLAUDE_BIN="$FAKE_ERR" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
# shellcheck disable=SC2034 # consumed through eval in ok()
rc3=$?
ok "stderr is still preserved" 'grep -q "boom on stderr" <<<"$err3"'
ok "empty stdout is reported as such" 'grep -q "stdout was empty" <<<"$err3"'
ok "non-one exit codes are mirrored" '[ "$rc3" = 3 ]'

# 성공 경로는 바뀌지 않는다.
FAKE_OK="$TMP/claude-ok"
cat > "$FAKE_OK" <<'SH'
#!/usr/bin/env bash
printf '%s\n' '{"type":"result","session_id":"s1","total_cost_usd":0.01,"result":"done"}'
SH
chmod +x "$FAKE_OK"
# shellcheck disable=SC2034 # consumed through eval in ok()
out="$(CCC_CLAUDE_BIN="$FAKE_OK" bash "$RUNNER" 'probe' 2>/dev/null)"
# shellcheck disable=SC2034 # consumed through eval in ok()
rcok=$?
ok "successful run still prints the result text" '[ "$rcok" = 0 ] && [ "$out" = "done" ]'

# Per-run settings, setting sources and strict MCP are passed through only when asked (#2955).
FAKE_ARGS="$TMP/claude-args"
cat > "$FAKE_ARGS" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$ARGS_OUT"
printf '%s\n' '{"type":"result","session_id":"s1","total_cost_usd":0.01,"result":"done"}'
SH
chmod +x "$FAKE_ARGS"
export ARGS_OUT="$TMP/args.txt"
CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "by default no settings, setting-sources or strict-mcp flag is added" \
  '! grep -qx -- "--settings" "$ARGS_OUT" && ! grep -qx -- "--setting-sources" "$ARGS_OUT" && ! grep -qx -- "--strict-mcp-config" "$ARGS_OUT"'
CCC_HEADLESS_SETTINGS="$TMP/s.json" CCC_HEADLESS_SETTING_SOURCES="" CCC_HEADLESS_STRICT_MCP=1 \
  CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "an empty CCC_HEADLESS_SETTING_SOURCES passes an empty --setting-sources value" \
  '[ "$(grep -x -A1 -- "--setting-sources" "$ARGS_OUT" | tail -1)" = "" ] && grep -qx -- "--setting-sources" "$ARGS_OUT"'
ok "settings file and strict MCP are passed through" \
  '[ "$(grep -x -A1 -- "--settings" "$ARGS_OUT" | tail -1)" = "$TMP/s.json" ] && grep -qx -- "--strict-mcp-config" "$ARGS_OUT"'
CCC_HEADLESS_SETTING_SOURCES="user" CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "a named source list is passed as given" '[ "$(grep -x -A1 -- "--setting-sources" "$ARGS_OUT" | tail -1)" = "user" ]'

# #3076: 결과는 이미 나왔는데 프로세스가 끝나지 않아 시간 제한에 걸린 실행.
# 일은 끝난 것이므로 "일을 못 끝낸 시간 초과"와 첫 줄에서 구분돼야 한다.
# `exec sleep` 으로 자식이 표준 출력을 쥔 채 남지 않게 한다 — 남으면 러너의
# 명령 치환이 자식이 끝날 때까지 돌아오지 않는다.
FAKE_LINGER="$TMP/claude-linger"
cat > "$FAKE_LINGER" <<'SH'
#!/usr/bin/env bash
printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"session_id":"s1","result":"posted"}'
exec sleep 30
SH
chmod +x "$FAKE_LINGER"
# shellcheck disable=SC2034 # consumed through eval in ok()
errlinger="$(CCC_HEADLESS_TIMEOUT=1 CCC_CLAUDE_BIN="$FAKE_LINGER" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
# shellcheck disable=SC2034 # consumed through eval in ok()
rclinger=$?
# shellcheck disable=SC2034 # consumed through eval in ok()
firstlinger="$(printf '%s\n' "$errlinger" | head -n 1)"
ok "a finished run that never exited still exits 124" '[ "$rclinger" = 124 ]'
ok "its first stderr line says the result was complete" \
  '[ "${firstlinger#ccc-headless: result was complete (is_error=false) but }" != "$firstlinger" ]'
ok "that line carries the cap as a readable number" 'grep -q "killed at the 1s limit (CCC_HEADLESS_TIMEOUT)" <<<"$firstlinger"'
ok "the captured result is still echoed for diagnosis" 'grep -q "\"result\":\"posted\"" <<<"$errlinger"'
ok "a finished run that never exited prints nothing on stdout" \
  '[ -z "$(CCC_HEADLESS_TIMEOUT=1 CCC_CLAUDE_BIN="$FAKE_LINGER" bash "$RUNNER" "probe" 2>/dev/null)" ]'

# 결과가 없거나 오류 결과면 그대로 시간 초과다.
FAKE_HANG="$TMP/claude-hang"
cat > "$FAKE_HANG" <<'SH'
#!/usr/bin/env bash
exec sleep 30
SH
chmod +x "$FAKE_HANG"
# shellcheck disable=SC2034 # consumed through eval in ok()
errhang="$(CCC_HEADLESS_TIMEOUT=1 CCC_CLAUDE_BIN="$FAKE_HANG" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
# shellcheck disable=SC2034 # consumed through eval in ok()
rchang=$?
ok "a run with no result is a plain timeout" \
  '[ "$rchang" = 124 ] && grep -q "exceeded the 1s limit (CCC_HEADLESS_TIMEOUT) and was killed" <<<"$errhang"'
ok "a plain timeout does not claim a complete result" '! grep -q "result was complete" <<<"$errhang"'
# 오너 알림의 가림 규칙은 긴 NAME=value 를 자격 증명으로 가린다 — 숫자가 사라진다.
ok "no timeout line spells the cap as NAME=value" \
  '! grep -q "CCC_HEADLESS_TIMEOUT=" <<<"$errhang" && ! grep -q "CCC_HEADLESS_TIMEOUT=" <<<"$firstlinger"'

FAKE_LINGER_ERR="$TMP/claude-linger-err"
cat > "$FAKE_LINGER_ERR" <<'SH'
#!/usr/bin/env bash
printf '%s\n' '{"type":"result","subtype":"error_during_execution","is_error":true,"result":"half done"}'
exec sleep 30
SH
chmod +x "$FAKE_LINGER_ERR"
# shellcheck disable=SC2034 # consumed through eval in ok()
errlingerr="$(CCC_HEADLESS_TIMEOUT=1 CCC_CLAUDE_BIN="$FAKE_LINGER_ERR" bash "$RUNNER" 'probe' 2>&1 >/dev/null)"
ok "an error result that never exited is a plain timeout" \
  'grep -q "exceeded the 1s limit" <<<"$errlingerr" && ! grep -q "result was complete" <<<"$errlingerr"'

# 종료 전 백그라운드 작업 정리 지침은 Bash 를 쓸 수 있는 실행에만 붙는다.
CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "a read-only run gets no system-prompt note" '! grep -qx -- "--append-system-prompt" "$ARGS_OUT"'
CCC_ALLOWED_TOOLS="Read,Bash" CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "a run that may use Bash gets the background-task note" \
  'grep -qx -- "--append-system-prompt" "$ARGS_OUT" && grep -q "stop or wait for every background task" "$ARGS_OUT"'
ok "the note warns about a self-matching wait loop" 'grep -q "pgrep -f PATTERN" "$ARGS_OUT"'
CCC_ALLOWED_TOOLS="Read,Bash(git status:*)" CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "a scoped Bash allowance gets the note too" 'grep -qx -- "--append-system-prompt" "$ARGS_OUT"'
CCC_PERMISSION_MODE=bypassPermissions CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "bypassPermissions gets the note without Bash being listed" 'grep -qx -- "--append-system-prompt" "$ARGS_OUT"'
CCC_PERMISSION_MODE=dontAsk CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "another permission mode alone does not add the note" '! grep -qx -- "--append-system-prompt" "$ARGS_OUT"'
CCC_HEADLESS_EXIT_NOTE=0 CCC_ALLOWED_TOOLS="Read,Bash" CCC_CLAUDE_BIN="$FAKE_ARGS" bash "$RUNNER" 'probe' >/dev/null 2>&1 </dev/null
ok "CCC_HEADLESS_EXIT_NOTE=0 turns the note off" '! grep -qx -- "--append-system-prompt" "$ARGS_OUT"'

# validate-harness.sh 는 이 형식의 요약 줄을 스위트 성공의 증거로 읽는다.
# 소문자로 내면 테스트가 전부 통과해도 "no 'PASS=<n> FAIL=<n>' summary line"
# 으로 실패한다.
echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
