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
    def __init__(self, url="", model="", key=None):
        self.url = url
    def __call__(self, input):
        if not self.url:
            return [len(t) for t in as_text_batch(input)]
        # Probe calls carry a URL; the port picks the fake server's behaviour.
        vectors = {"1": [1.0, 0.0], "2": [2.0, 0.001], "3": [0.0, 1.0], "4": [1.0, 0.0, 0.0]}
        port = self.url.split(":")[2].split("/")[0]
        if port not in vectors:
            raise OSError("connection refused")
        return [vectors[port]]
PY
cat > "$LIB/config.py" <<'PY'
import json, os
class MempalaceConfig:
    def __init__(self):
        with open(os.path.join(os.environ["MEMPALACE_CONFIG_DIR"], "config.json")) as fh:
            data = json.load(fh)
        self.embedding_model = data.get("embedding_model", "minilm")
        self.embedding_api_url = data.get("embedding_api_url")
        self.embedding_api_model = data.get("embedding_api_model")
        self.embedding_api_key = None
PY
# A palace that logs every document it embeds, and the parts of MemPalace 3.12's sweeper
# that matter here: one timestamp cursor per session id, batches, a lookup before each upsert.
cat > "$LIB/palace.py" <<'PY'
import json, os
class Collection:
    def __init__(self, path):
        self.path = path
        self.rows = json.load(open(path)) if os.path.exists(path) else {}
    def get(self, *, ids=None, where=None, include=None):
        if ids is not None:
            flaky = os.environ.get("MP_LOOKUP_FAILS_ONCE")
            if flaky and not os.path.exists(flaky):
                open(flaky, "w").close()
                raise RuntimeError("lookup failed")
            return {"ids": [i for i in ids if i in self.rows]}
        return {"metadatas": [m for m in self.rows.values() if m["session_id"] == where["session_id"]]}
    def upsert(self, *, ids, documents, metadatas):
        with open(self.path + ".embedded", "a") as fh:
            fh.writelines(i + "\n" for i in ids)
        limit = os.environ.get("MP_DIE_AFTER_ROWS")
        if limit and len(self.rows) >= int(limit):
            raise SystemExit(124)
        self.rows.update(zip(ids, metadatas))
        json.dump(self.rows, open(self.path, "w"))
def get_collection(palace_path, create=True):
    return Collection(palace_path)
PY
cat > "$LIB/sweeper.py" <<'PY'
import json
from pathlib import Path
from mempalace.palace import get_collection
def get_palace_cursor(collection, session_id):
    rows = collection.get(where={"session_id": session_id}, include=["metadatas"])["metadatas"]
    return max((m["timestamp"] for m in rows), default=None)
def sweep(jsonl_path, palace_path, source_label=None):
    collection = get_collection(palace_path, create=True)
    cursors, batch, count = {}, {}, {"new": 0, "present": 0, "skipped": 0}
    def _flush():
        if not batch:
            return
        ids = list(batch)
        try:
            present = set(collection.get(ids=ids, include=[]).get("ids") or [])
        except RuntimeError:
            present = set()
        count["new"] += sum(i not in present for i in ids)
        count["present"] += sum(i in present for i in ids)
        collection.upsert(ids=ids, documents=["d"] * len(ids), metadatas=list(batch.values()))
        batch.clear()
    for line in open(jsonl_path):
        rec = json.loads(line)
        sid = rec["sessionId"]
        if sid not in cursors:
            cursors[sid] = get_palace_cursor(collection, sid)
        if cursors[sid] is not None and rec["timestamp"] < cursors[sid]:
            count["skipped"] += 1
            continue
        batch["sweep_%s_%s" % (sid, rec["uuid"])] = {"session_id": sid, "timestamp": rec["timestamp"]}
        if len(batch) >= 4:
            _flush()
    _flush()
    return count
def sweep_directory(dir_path, palace_path):
    total = {"new": 0, "present": 0, "skipped": 0}
    for path in sorted(Path(dir_path).rglob("*.jsonl")):
        for key, value in sweep(str(path), palace_path).items():
            total[key] += value
    return total
PY
cat > "$LIB/cli.py" <<'PY'
import json, os, sys
import mempalace.embedding as e
def main():
    if sys.argv[1] == "sweep" and os.environ.get("MP_PALACE"):
        from mempalace.sweeper import sweep_directory
        print(json.dumps(sweep_directory(sys.argv[2], os.environ["MP_PALACE"])))
    lens = e.OpenAICompatEmbeddingFunction()(["x" * 50, "short"])
    rec = {"argv": sys.argv[1:], "timeout": e._EF_API_TIMEOUT, "batch": e._EF_API_BATCH, "lens": lens,
           "url": os.environ.get("MEMPALACE_EMBEDDING_API_URL", ""), "nice": os.nice(0)}
    with open(os.environ["MP_CALLS"], "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    return int(os.environ.get("MP_RC", "0"))
PY
# Fake venv interpreter: drop -I's isolation only far enough to see the fake package.
cat > "$TMP/bin/mp-python" <<SH
#!/usr/bin/env bash
[ "\${1:-}" = -I ] && shift
exec python3 -I -c 'import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")' "\${MP_LIB:-$TMP/lib}" "\$@"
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

# --- a separate embedding server for sweep/mine ------------------------------------------------
sweep_cfg() { # <sweep port> [home port] [embedding model]
  printf '{"embedding_model": "%s", "embedding_api_url": "http://127.0.0.1:%s/v1", "embedding_api_model": "m", "ccc_ef_sweep_url": "http://127.0.0.1:%s/v1"}' \
    "${3:-openai-compat}" "${2:-1}" "$1" > "$CFG/config.json"
}
run_ef() { : > "$CALLS"; out="$(ef "$TMP/bin/mp-python" -I "$EF" "$@" 2>&1)"; rc=$?; }
sweep_cfg 2
run_ef sweep /d
ok "sweep moves to the sweep server when the probe vectors agree" '[ "$rc" = 0 ] && [ "$(field url)" = "http://127.0.0.1:2/v1" ] && qgrep "sweep URL in use" <<<"$out"'
ok "the probe timeout does not leak into the sweep" '[ "$(field timeout)" = 120 ]'
run_ef mine /d --mode convos
ok "mine uses the sweep server too" '[ "$(field url)" = "http://127.0.0.1:2/v1" ]'
run_ef search hello
ok "search stays on the palace server" '[ "$rc" = 0 ] && [ -z "$(field url)" ] && [ -z "$out" ]'
run_ef repair-status
ok "repair-status stays on the palace server" '[ -z "$(field url)" ]'
sweep_cfg 3; run_ef sweep /d
ok "a different vector space is refused and the sweep still runs" '[ "$rc" = 0 ] && [ -z "$(field url)" ] && qgrep "probe cosine 0.0000" <<<"$out"'
sweep_cfg 4; run_ef sweep /d
ok "a different vector size is refused" '[ "$rc" = 0 ] && [ -z "$(field url)" ] && qgrep "vector sizes differ" <<<"$out"'
sweep_cfg 9; run_ef sweep /d
ok "an unreachable sweep server falls back to the palace server" '[ "$rc" = 0 ] && [ -z "$(field url)" ] && qgrep "not used (OSError)" <<<"$out"'
sweep_cfg 2 9; run_ef sweep /d
ok "no comparison possible (palace server down): no switch" '[ "$rc" = 0 ] && [ -z "$(field url)" ]'
sweep_cfg 2 1 minilm; run_ef sweep /d
ok "a palace with another embedding model never switches" '[ "$rc" = 0 ] && [ -z "$(field url)" ] && qgrep "not an openai-compat palace" <<<"$out"'
for bad in 'http://10.0.0.5:2/v1' 'https://api.example.com/v1' 'http://127.0.0.1.example.com:2/v1' 'http://127.0.0.1@example.com/v1' 'http://u@127.0.0.1:2/v1' 'ftp://127.0.0.1/v1' 'http://127.0.0.1:x/v1' '127.0.0.1:2'; do
  printf '{"ccc_ef_sweep_url": "%s"}' "$bad" > "$CFG/config.json"
  run_ef sweep /d
  ok "sweep URL $bad is refused (loopback only), no CLI run" '[ "$rc" = 2 ] && [ ! -s "$CALLS" ] && qgrep "loopback URL" <<<"$out"'
done

# --- the per-node refresh bound ------------------------------------------------------------
echo '{"ccc_ef_batch": 8}' > "$CFG/config.json"; run_ef --refresh-timeout
ok "no refresh bound configured: prints nothing" '[ "$rc" = 0 ] && [ -z "$out" ]'
echo '{"ccc_ef_refresh_timeout": 10800}' > "$CFG/config.json"; run_ef --refresh-timeout
ok "a configured refresh bound is printed" '[ "$rc" = 0 ] && [ "$out" = 10800 ]'
for bad in 0 28801 '"x"'; do
  echo "{\"ccc_ef_refresh_timeout\": $bad}" > "$CFG/config.json"; run_ef --check-enabled
  ok "refresh bound $bad is refused" '[ "$rc" = 2 ]'
done

# --- sweep stores what the palace lacks (#3273) -----------------------------------------------
echo '{"palace_path": "/x"}' > "$CFG/config.json"
SRC3="$TMP/src3/p"; mkdir -p "$SRC3/S1/subagents"
say() { # <file> <session> <tag> <from minute> <to minute>
  local m
  for m in $(seq "$4" "$5"); do
    printf '{"sessionId":"%s","uuid":"%s-%s","timestamp":"2026-01-01T00:%02d:00Z"}\n' "$2" "$3" "$m" "$m"
  done >> "$1"
}
say "$SRC3/S1.jsonl" S1 main 0 19                       # the main conversation
say "$SRC3/S1/subagents/agent-a.jsonl" S1 sub 10 14     # same session id, read first
say "$SRC3/S2.jsonl" S2 solo 0 5                        # no subagent
cat > "$TMP/stock.py" <<'PY'
import sys
from mempalace.cli import main
sys.argv = ["mempalace", *sys.argv[1:]]
main()
PY
swept() { # <palace> <script> [env...] — one sweep; prints its counts
  local palace="$1" script="$2"; shift 2
  ef MP_PALACE="$palace" "$@" "$TMP/bin/mp-python" -I "$script" sweep "$TMP/src3" 2>"$TMP/sweep.err"
}
embedded() { [ -f "$1.embedded" ] && wc -l < "$1.embedded" | tr -d ' ' || echo 0; }
twice() { sort "$1.embedded" | uniq -d | wc -l | tr -d ' '; }
A="$TMP/palaceA"
out="$(swept "$A" "$TMP/stock.py")"
ok "the stock sweep skips the start of a conversation that used a subagent" '[ "$out" = "{\"new\": 17, \"present\": 0, \"skipped\": 14}" ]'
: > "$A.embedded"
out="$(swept "$A" "$EF")"; rc=$?
ok "the corrected sweep stores exactly the skipped messages" '[ "$rc" = 0 ] && [ "$out" = "{\"new\": 14, \"present\": 17, \"skipped\": 0}" ] && [ "$(embedded "$A")" = 14 ]'
out="$(swept "$A" "$EF")"
ok "a second run stores nothing and embeds nothing" '[ "$out" = "{\"new\": 0, \"present\": 31, \"skipped\": 0}" ] && [ "$(embedded "$A")" = 14 ]'
say "$SRC3/S1.jsonl" S1 main 20 22; say "$SRC3/S1/subagents/agent-a.jsonl" S1 sub 21 22
out="$(swept "$A" "$EF")"
ok "the next day only the new messages are embedded" '[ "$out" = "{\"new\": 5, \"present\": 31, \"skipped\": 0}" ] && [ "$(embedded "$A")" = 19 ] && [ "$(twice "$A")" = 0 ]'
B="$TMP/palaceB"
swept "$B" "$EF" MP_DIE_AFTER_ROWS=10 >/dev/null; rc=$?
ok "a sweep cut off in the middle fails" '[ "$rc" = 124 ]'
before="$(embedded "$B")"; out="$(swept "$B" "$EF")"
ok "the next sweep resumes: only the batch in flight is embedded again" '[ "$out" = "{\"new\": 25, \"present\": 11, \"skipped\": 0}" ] && [ "$(( $(embedded "$B") - before ))" = 25 ] && [ "$(twice "$B")" = 4 ]'
swept "$B" "$EF" MP_LOOKUP_FAILS_ONCE="$TMP/flaky" >/dev/null
ok "a failed lookup is asked again instead of embedding what is held" '[ -e "$TMP/flaky" ] && [ "$(embedded "$B")" = "$(( before + 25 ))" ]'
: > "$CALLS"; swept "$B" "$EF" >/dev/null; n_sweep="$(field nice)"; run_ef search hello; n_search="$(field nice)"
ok "only the sweep lowers its CPU priority" '[ "$n_sweep" -gt "$n_search" ]'
cp -R "$TMP/lib" "$TMP/lib-new"
sed -i 's/get_palace_cursor/newest_stored/g' "$TMP/lib-new/mempalace/sweeper.py"
ef "$TMP/bin/mp-python" -I "$EF" --check-sweep; rc=$?
ok "--check-sweep: the known sweeper fits" '[ "$rc" = 0 ]'
ef MP_LIB="$TMP/lib-new" "$TMP/bin/mp-python" -I "$EF" --check-sweep; rc=$?
ok "--check-sweep: a changed sweeper does not" '[ "$rc" = 1 ]'
C="$TMP/palaceC"; out="$(swept "$C" "$EF" MP_LIB="$TMP/lib-new")"; rc=$?
ok "a changed sweeper runs as it is, and says so" '[ "$rc" = 0 ] && qgrep "\"skipped\": 22" <<<"$out" && grep -q "unknown sweeper layout" "$TMP/sweep.err"'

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

cat > "$TMP/bin/timeout-rec" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$3" > "$TIMEOUT_SEEN"
shift 3
exec "$@"
SH
chmod +x "$TMP/bin/timeout-rec"
bound() { # runs a sweep refresh with the cron's explicit 3300 and prints the bound it used
  : > "$H/bound"
  env HOME="$H" NUNCHI_HOME="$NH" CCC_STATE_DIR="$H/.claude/state" MP_CALLS="$CALLS" PATH="$TMP/bin:/usr/bin:/bin" \
    MEMPALACE_CONFIG_DIR="$H/cfg" CCC_NUNCHI_MEMPALACE_CLI="$TMP/bin/mempalace" TIMEOUT_SEEN="$H/bound" \
    CCC_NUNCHI_TIMEOUT_CLI="$TMP/bin/timeout-rec" CCC_NUNCHI_MEMPALACE_REFRESH_TIMEOUT_SEC=3300 \
    CCC_MEMORY_PROBE_PATH=/nonexistent bash "$REFRESH" claude "$H/.claude/projects" >/dev/null 2>&1
  cat "$H/bound"
}
setup bound
echo '{"ccc_ef_batch": 16, "ccc_ef_refresh_timeout": 10800}' > "$H/cfg/config.json"
ok "the configured bound replaces the cron line's 3300 s" '[ "$(bound)" = 10800 ]'
echo '{"ccc_ef_batch": 16, "ccc_ef_refresh_timeout": 28800}' > "$H/cfg/config.json"
ok "the longest accepted bound (8 h) reaches the timeout command" '[ "$(bound)" = 28800 ]'
echo '{"ccc_ef_batch": 16}' > "$H/cfg/config.json"
ok "without it the 3300 s bound stays" '[ "$(bound)" = 3300 ]'

setup stock
echo '{"palace_path": "/x"}' > "$H/cfg/config.json"
run; rc=$?
ok "node without opt-in: the sweep is corrected but not tuned" '[ "$rc" = 0 ] && [ "$(field argv)" = "['"'"'sweep'"'"', '"'"'$H/.claude/projects'"'"']" ] && [ "$(field timeout)" = 120 ] && [ "$(field batch)" = 64 ]'
: > "$CALLS"
MP_LIB="$TMP/lib-new" run; rc=$?
ok "a sweeper the correction does not fit: the stock CLI runs, and the log says so" '[ "$rc" = 99 ] && [ ! -s "$CALLS" ] && grep -q "sweep correction unavailable" "$H/stderr"'
env HOME="$H" NUNCHI_HOME="$NH" CCC_STATE_DIR="$H/.claude/state" MP_CALLS="$CALLS" PATH="$TMP/bin:/usr/bin:/bin" \
  MEMPALACE_CONFIG_DIR="$H/cfg" CCC_NUNCHI_MEMPALACE_CLI="$TMP/bin/mempalace" \
  bash "$REFRESH" codex "$H/.claude/projects" >/dev/null 2>"$H/stderr"; rc=$?
ok "codex (mine) keeps the stock CLI" '[ "$rc" = 99 ] && [ ! -s "$CALLS" ] && ! grep -q "sweep correction" "$H/stderr"'

setup badcfg
echo '{"ccc_ef_batch": 0}' > "$H/cfg/config.json"
run; rc=$?
ok "bad tuning: warns and falls back to the stock CLI" '[ "$rc" = 99 ] && grep -q "tuning settings unreadable" "$H/stderr"'

# --- a phone: the managed wrapper, corrected inside its container (#3282) --------------------
# The real wrapper runs against a fake proot-distro. It logs how the container was started and
# what ran in it, then plays the guest: `python` is the fake interpreter, `mempalace` exits 99.
SCRIPTS="$HERE/../../../scripts"
cat > "$TMP/bin/proot-distro" <<'SH'
#!/usr/bin/env bash
start=()
while [[ "$1" != /opt/ccc-mempalace/venv/bin/* ]]; do start+=("$1"); shift; done
printf '%s\n' "$(printf '%q ' "${start[@]}")" >> "$GUEST_LOG.start"
printf '%s\n' "$(printf '%q ' "$@")" >> "$GUEST_LOG"
[ "${1##*/}" = python ] || exit 99
[ -z "${GUEST_DOWN:-}" ] || exit 1
shift
exec "${0%/*}/mp-python" "$@"
SH
cat > "$TMP/bin/timeout-cut" <<'SH'
#!/usr/bin/env bash
shift 3
case " $* " in *" --check-sweep "*) exit 124 ;; esac
exec "$@"
SH
chmod +x "$TMP/bin/proot-distro" "$TMP/bin/timeout-cut"
phone_setup() { # <name> — like setup, with the managed wrapper and an awkward transcript path
  setup "$1"
  SRC="$H/.claude/pro jects;\$(no-exec)'\""; mkdir -p "$SRC"; printf '{"a":1}\n' > "$SRC/s1.jsonl"
  echo '{"palace_path": "/x"}' > "$H/cfg/config.json"
  cp "$SCRIPTS/termux-mempalace-wrapper.sh" "$H/mempalace"; chmod +x "$H/mempalace"
}
on_phone() { # [env...] <command...>
  env HOME="$H" NUNCHI_HOME="$NH" CCC_STATE_DIR="$H/.claude/state" MP_CALLS="$CALLS" PATH="$TMP/bin:/usr/bin:/bin" \
    MEMPALACE_CONFIG_DIR="$H/cfg" CCC_NUNCHI_MEMPALACE_CLI="$H/mempalace" GUEST_LOG="$H/guest" \
    CCC_TERMUX_MEMPALACE_PROOT_CLI="$TMP/bin/proot-distro" CCC_MEMORY_PROBE_PATH="$SCRIPTS/ccc_memory_probe.py" "$@"
}
phone() { # <provider> [env...] — one refresh; $guest is what ran in the container, in order
  local provider="$1"; shift
  : > "$CALLS"; : > "$H/guest"; : > "$H/guest.start"
  on_phone "$@" bash "$REFRESH" "$provider" "$SRC" >/dev/null 2>"$H/stderr"; rc=$?
  guest="$(cat "$H/guest")"
}
guest_line() { printf '%q ' "/opt/ccc-mempalace/venv/bin/$1" "${@:2}"; }
no_correction() { grep -q "sweep correction unavailable" "$H/stderr"; }

phone_setup phone
check="$(guest_line python -I "$EF" --check-sweep)"
stock="$(guest_line mempalace sweep "$SRC")"
phone claude
ok "phone: check and sweep use the container's python, repair-status the stock CLI" \
  '[ "$rc" = 0 ] && [ "$guest" = "$check"$'"'\n'"'"$(guest_line python -I "$EF" sweep "$SRC")"$'"'\n'"'"$(guest_line mempalace repair-status)" ] && ! no_correction'
ok "phone: the sweep gets the transcript path unchanged" \
  '[ "$(python3 -c "import json,sys;print(json.loads(sys.argv[1])[\"argv\"] == [\"sweep\", sys.argv[2]])" "$(last)" "$SRC")" = True ]'
on_phone "$H/mempalace" status >/dev/null 2>&1
ok "phone: every start equals the wrapper's own (container, bind, environment)" \
  '[ "$(wc -l < "$H/guest.start")" = 4 ] && [ "$(sort -u "$H/guest.start" | wc -l)" = 1 ] && grep -qF "login --isolated --bind $H:$H ccc-mempalace -- env -i " "$H/guest.start" && grep -qF " MEMPALACE_BACKEND=sqlite_exact " "$H/guest.start"'
phone codex
ok "phone: codex (mine) never asks and keeps the stock CLI" \
  '[ "$rc" = 99 ] && [ "$guest" = "$(guest_line mempalace mine "$SRC" --mode convos --wing codex)" ] && ! no_correction'
phone claude GUEST_DOWN=1
ok "phone: a failing container check falls back to the stock sweep, and the log says so" \
  '[ "$rc" = 99 ] && [ "$guest" = "$check"$'"'\n'"'"$stock" ] && no_correction'
phone claude MP_LIB="$TMP/lib-new"
ok "phone: so does a MemPalace whose sweeper has changed" \
  '[ "$rc" = 99 ] && [ "$guest" = "$check"$'"'\n'"'"$stock" ] && no_correction'
phone claude CCC_NUNCHI_TIMEOUT_CLI="$TMP/bin/timeout-cut"
ok "phone: the container check is bounded; a cut-off check falls back too" \
  '[ "$rc" = 99 ] && [ "$guest" = "$stock" ] && no_correction'
phone claude CCC_NUNCHI_MEMPALACE_SKIP_UNCHANGED=1; first="$rc"
phone claude CCC_NUNCHI_MEMPALACE_SKIP_UNCHANGED=1
ok "phone: a run skipped as unchanged does not start the container" \
  '[ "$first" = 0 ] && [ "$rc" = 0 ] && [ -z "$guest" ] && ! no_correction && grep -q sweep-skipped-unchanged "$NH/mempalace-refresh.status.json"'
sed -i '/termux-mempalace-wrapper:v1/d' "$H/mempalace"; phone claude
ok "phone: a wrapper without the managed marker runs as it is, and the log says so" \
  '[ "$rc" = 99 ] && [ "$guest" = "$stock" ] && no_correction'
sed 's|/bin/mempalace "\$@"|/bin/mempalace --quiet "$@"|' "$SCRIPTS/termux-mempalace-wrapper.sh" > "$H/mempalace"; phone claude
ok "phone: a managed wrapper with another last line runs as it is" \
  '[ "$rc" = 99 ] && [ "$guest" = "$(guest_line mempalace --quiet sweep "$SRC")" ] && no_correction'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
