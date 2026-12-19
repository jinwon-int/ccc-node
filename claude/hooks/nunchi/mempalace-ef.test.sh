#!/usr/bin/env bash
# Tests for mempalace_ef.py and its use by mempalace-refresh.sh.
# Fully isolated: a fake `mempalace` package records what the tuned client saw, and a
# fake interpreter stands in for the MemPalace tool venv (its `-I` keeps PYTHONPATH out,
# so the fake package is put on sys.path explicitly).
# shellcheck disable=SC2034  # $out/$rc are read inside ok()'s eval strings
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
EF="$HERE/mempalace_ef.py"
REFRESH="$HERE/mempalace-refresh.sh"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../lib/test-stub.sh"
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

LIB="$TMP/lib/mempalace"
mkdir -p "$LIB" "$TMP/bin"
: > "$LIB/__init__.py"
cat > "$LIB/paths.py" <<'PY'
import os
from pathlib import Path
def config_dir():
    return Path(os.environ["MEMPALACE_CONFIG_DIR"])
PY
cat > "$LIB/embedding.py" <<'PY'
_EF_API_TIMEOUT = 120
_EF_API_BATCH = 64
def as_text_batch(input):
    return [input] if isinstance(input, str) else list(input)
class OpenAICompatEmbeddingFunction:
    def __call__(self, input):
        return [len(t) for t in as_text_batch(input)]
PY
cat > "$LIB/cli.py" <<'PY'
import json, os, sys
import mempalace.embedding as e
def main():
    lens = e.OpenAICompatEmbeddingFunction()(["x" * 50, "short"])
    rec = {"argv": sys.argv[1:], "timeout": e._EF_API_TIMEOUT, "batch": e._EF_API_BATCH, "lens": lens}
    with open(os.environ["MP_CALLS"], "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    return int(os.environ.get("MP_RC", "0"))
PY
# Fake venv interpreter: drop -I's isolation only far enough to see the fake package.
cat > "$TMP/bin/mp-python" <<SH
#!/usr/bin/env bash
[ "\${1:-}" = -I ] && shift
exec python3 -I -c 'import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")' "$TMP/lib" "\$@"
SH
chmod +x "$TMP/bin/mp-python"
# A CLI whose shebang names that interpreter (the refresh reads it, never execs it here).
printf '#!%s\nimport sys\nsys.exit(99)\n' "$TMP/bin/mp-python" > "$TMP/bin/mempalace"
chmod +x "$TMP/bin/mempalace"

CFG="$TMP/cfg"; mkdir -p "$CFG"
CALLS="$TMP/calls"
ef() { env MEMPALACE_CONFIG_DIR="$CFG" MP_CALLS="$CALLS" "$@"; }
last() { tail -n 1 "$CALLS"; }
field() { python3 -c "import json,sys;print(json.loads(sys.argv[1])[sys.argv[2]])" "$(last)" "$1"; }

# --- opt-in detection ---------------------------------------------------------------
ef "$TMP/bin/mp-python" -I "$EF" --check-enabled; rc=$?
ok "no config file: tuning off (exit 1)" '[ "$rc" = 1 ]'
echo '{"palace_path": "/x"}' > "$CFG/config.json"
ef "$TMP/bin/mp-python" -I "$EF" --check-enabled; rc=$?
ok "config without ccc_ef_* keys: tuning off" '[ "$rc" = 1 ]'
echo '{"ccc_ef_timeout": 900, "ccc_ef_batch": 8, "ccc_ef_max_chars": 20}' > "$CFG/config.json"
ef "$TMP/bin/mp-python" -I "$EF" --check-enabled; rc=$?
ok "config keys: tuning on (exit 0)" '[ "$rc" = 0 ]'
ef CCC_MEMPALACE_EF_TIMEOUT=300 "$TMP/bin/mp-python" -I "$EF" --check-enabled </dev/null; rc=$?
ok "env alone also turns tuning on" '[ "$rc" = 0 ]'

# --- applied to the CLI process ---------------------------------------------------------
: > "$CALLS"
ef "$TMP/bin/mp-python" -I "$EF" sweep /some/dir; rc=$?
ok "runs the CLI with the original arguments" '[ "$rc" = 0 ] && [ "$(field argv)" = "['"'"'sweep'"'"', '"'"'/some/dir'"'"']" ]'
ok "timeout and batch come from the config" '[ "$(field timeout)" = 900 ] && [ "$(field batch)" = 8 ]'
ok "inputs are cut to max_chars, short ones untouched" '[ "$(field lens)" = "[20, 5]" ]'
ef CCC_MEMPALACE_EF_TIMEOUT=300 "$TMP/bin/mp-python" -I "$EF" sweep /d
ok "environment wins over the config file" '[ "$(field timeout)" = 300 ] && [ "$(field batch)" = 8 ]'
ef MP_RC=3 "$TMP/bin/mp-python" -I "$EF" sweep /d; rc=$?
ok "the CLI exit code passes through" '[ "$rc" = 3 ]'
echo '{"palace_path": "/x"}' > "$CFG/config.json"
ef "$TMP/bin/mp-python" -I "$EF" sweep /d
ok "without opt-in the stock client is untouched" '[ "$(field timeout)" = 120 ] && [ "$(field batch)" = 64 ] && [ "$(field lens)" = "[50, 5]" ]'

# --- bad values are refused, not guessed ---------------------------------------------------
for bad in 0 -5 '"abc"' true; do
  echo "{\"ccc_ef_batch\": $bad}" > "$CFG/config.json"
  : > "$CALLS"
  out="$(ef "$TMP/bin/mp-python" -I "$EF" sweep /d 2>&1)"; rc=$?
  ok "ccc_ef_batch=$bad is refused with exit 2 and no CLI run" '[ "$rc" = 2 ] && [ ! -s "$CALLS" ] && printf "%s" "$out" | qgrep "positive integer"'
done
echo '{not json' > "$CFG/config.json"
ef "$TMP/bin/mp-python" -I "$EF" --check-enabled 2>/dev/null; rc=$?
ok "an unreadable config is exit 2 (not silently off)" '[ "$rc" = 2 ]'

# --- mempalace-refresh.sh picks the tuned path ---------------------------------------------
setup() { # <name>
  H="$TMP/$1"; NH="$H/.nunchi"; SRC="$H/.claude/projects/p"
  mkdir -p "$NH" "$SRC" "$H/.claude/state" "$H/cfg"
  echo on > "$H/.claude/state/nunchi.mode"
  printf '{"a":1}\n' > "$SRC/s1.jsonl"
  : > "$CALLS"
}
run() {
  env HOME="$H" NUNCHI_HOME="$NH" CCC_STATE_DIR="$H/.claude/state" MP_CALLS="$CALLS" PATH="$TMP/bin:/usr/bin:/bin" \
    MEMPALACE_CONFIG_DIR="$H/cfg" CCC_NUNCHI_MEMPALACE_CLI="$TMP/bin/mempalace" \
    bash "$REFRESH" claude "$H/.claude/projects" >/dev/null 2>"$H/stderr"
}
setup tuned
echo '{"ccc_ef_timeout": 900, "ccc_ef_batch": 16, "ccc_ef_max_chars": 16000}' > "$H/cfg/config.json"
run; rc=$?
ok "opted-in node: the sweep runs through mempalace_ef.py" '[ "$rc" = 0 ] && [ "$(field argv)" = "['"'"'sweep'"'"', '"'"'$H/.claude/projects'"'"']" ] && [ "$(field timeout)" = 900 ] && [ "$(field batch)" = 16 ]'

setup stock
echo '{"palace_path": "/x"}' > "$H/cfg/config.json"
run; rc=$?
ok "node without opt-in: the stock CLI runs (fake CLI exits 99)" '[ "$rc" = 99 ] && [ ! -s "$CALLS" ]'

setup badcfg
echo '{"ccc_ef_batch": 0}' > "$H/cfg/config.json"
run; rc=$?
ok "bad tuning: warns and falls back to the stock CLI" '[ "$rc" = 99 ] && grep -q "tuning settings unreadable" "$H/stderr"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
