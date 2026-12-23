#!/usr/bin/env bash
# Tests for gotgan_vectors.py — gotgan's optional vector score (#3326).
# Isolated: temp stores and a stub embedding server on a free loopback port. The
# stub gives words of one meaning the same dimension, so a question can match a
# message it shares no word with.
# shellcheck disable=SC2034  # $out/$st are read inside ok()'s eval strings
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
GG="$HERE/gotgan.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../lib/test-stub.sh"
ccc_test_reset_hook_env
unset GOTGAN_VECTOR_URL CLAUDE_CODE_SESSION_ID CODEX_THREAD_ID

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
stub_pid=""
trap '[ -z "$stub_pid" ] || kill "$stub_pid" 2>/dev/null; rm -rf "$TMP"' EXIT
ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

export NUNCHI_HOME="$TMP/nunchi-home" GOTGAN_DB="$TMP/nunchi-home/gotgan.db"
export HOME="$TMP/home" STUB_MODE="$TMP/mode" STUB_LOG="$TMP/asked"
mkdir -p "$TMP/claude/p" "$NUNCHI_HOME" "$HOME"; : > "$STUB_LOG"; echo ok > "$STUB_MODE"

cat > "$TMP/stub.py" <<'PY'
import hashlib, http.server, json, os, sys, time
SAME = (("재부팅", "껐다"), ("냉장고", "음식 보관"), ("승인", "허락"))
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        text = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
        mode = open(os.environ["STUB_MODE"]).read().strip()
        with open(os.environ["STUB_LOG"], "a") as log:
            log.write(json.dumps([self.path, text[:10], len(text)]) + "\n")
        if mode == "slow":
            time.sleep(4)
        if mode == "broken" or (mode == "short" and len(text) > 700):
            self.send_response(500); self.end_headers(); return
        vec = [0.01 * (1 + b % 7) for b in hashlib.sha256(text.encode()).digest()] * 2
        for i, words in enumerate(SAME):
            if any(w in text for w in words):
                vec[i] = 3.0
        if mode == "other-model":
            vec = [-x for x in vec]
        if mode == "junk":
            vec = []
        body = json.dumps({"data": [{"embedding": vec}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
print(srv.server_port, flush=True)
srv.serve_forever()
PY
python3 "$TMP/stub.py" > "$TMP/port" 2>/dev/null & stub_pid=$!
for _ in $(seq 1 100); do [ -s "$TMP/port" ] && break; sleep 0.05; done
URL="http://127.0.0.1:$(cat "$TMP/port")"
setting="$NUNCHI_HOME/gotgan-vector-url"

python3 - "$TMP" <<'PY'
import json, sys
T = sys.argv[1]
def w(name, *rows):
    with open(f"{T}/claude/p/{name}.jsonl", "w", encoding="utf-8") as f:
        for i, (kind, text) in enumerate(rows):
            content = text if kind == "user" else [{"type": "text", "text": text}]
            f.write(json.dumps({"type": kind, "sessionId": name, "timestamp": f"2026-10-14T0{i}:00:00Z",
                                "message": {"role": kind, "content": content}}, ensure_ascii=False) + "\n")
w("boot", ("user", "서버 재부팅 일정 정리"), ("assistant", "새벽에 재부팅 완료"))
w("cold", ("user", "냉장고 필터 주문"))
w("long", ("user", "승인 절차 설명. " + "가나다라마 " * 200))
PY
index() { python3 "$GG" index claude "$TMP/claude"; }
s() { python3 "$GG" search "$@" 2>/dev/null; }
count() { python3 -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute(sys.argv[2]).fetchone()[0])" "$GOTGAN_DB" "$1"; }
paired() { [ "$(count "SELECT (SELECT group_concat(id) FROM (SELECT id FROM chunks ORDER BY id)) IS (SELECT group_concat(id) FROM (SELECT id FROM signs ORDER BY id)) AND (SELECT COUNT(*) FROM vectors)=(SELECT COUNT(*) FROM signs)")" = 1 ]; }

# ---- 1. off by default ----------------------------------------------------------
out="$(index)"
ok "off: an index run says and stores nothing about vectors" '! grep -q vector <<<"$out" && [ "$(count "SELECT COUNT(*) FROM sqlite_master WHERE name IN (\"signs\",\"vectors\")")" = 0 ]'
ok "off: other words find nothing, and no server is asked" '[ -z "$(s "음식 보관 기계")" ] && [ ! -s "$STUB_LOG" ]'
ok "off: status says so" 'python3 "$GG" status | qgrep "\"vectors\": {\"setting\": \"off\", \"stored\": 0"'

# ---- 2. on ----------------------------------------------------------------------
printf '%s\n' "$URL" > "$setting"
out="$(CCC_NUNCHI_GOTGAN_REFRESH_TIMEOUT_SEC=0 index)"
ok "a run whose time is used up leaves the messages for the next one" 'grep -q "\"vectors_added\": 0, \"vectors_pending\": 4, \"vectors_state\": \"ok\"" <<<"$out"'
out="$(index)"
ok "messages stored before are embedded" 'grep -q "\"vectors_added\": 4, \"vectors_pending\": 0, \"vectors_state\": \"ok\"" <<<"$out" && paired'
ok "a second run embeds nothing" 'index | qgrep "\"vectors_added\": 0"'
ok "a question in other words finds the message" 's "음식 보관 기계" -n 1 | qgrep "냉장고 필터"'
ok "a word match still comes first" 's "재부팅" -n 1 | qgrep "재부팅"'
ok "documents and questions get their own prefix" 'grep -q "\"Document: " <<<"$(python3 -c "print(open(\"$STUB_LOG\").read().encode().decode(\"unicode_escape\",\"ignore\"))")" && grep -q "\"Query: " "$STUB_LOG" && ! grep -qvE "/v1/embeddings\", \"(Document: |Query: )" "$STUB_LOG"'
ok "status counts the vectors" 'python3 "$GG" status | qgrep "\"vectors\": {\"setting\": \"on\", \"stored\": 4, \"missing\": 0}"'
ok "the environment switches it off" '[ -z "$(GOTGAN_VECTOR_URL=off s "음식 보관 기계")" ]'
ok "a proxy setting is not used for the local server" 'http_proxy=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 s "음식 보관 기계" -n 1 | qgrep 냉장고'

# ---- 3. filters hold for vector matches too ----------------------------------------
ok "--role" '! s "컴퓨터 껐다 켠" -n 9 --role agent | qgrep "USER:" && s "컴퓨터 껐다 켠" -n 1 --role agent | qgrep "새벽에"'
ok "--until" '[ -z "$(s "음식 보관 기계" --until 2026-10-01)" ]'
ok "what the caller still has in context is left out" '! CLAUDE_CODE_SESSION_ID=cold-0001 s "음식 보관 기계" -n 9 | qgrep "없는말" && python3 - <<PY
import os, sys; sys.path.insert(0, "$HERE"); import gotgan
gotgan._OWN_ID = gotgan.re.compile("[a-z]+"); os.environ["CLAUDE_CODE_SESSION_ID"] = "cold"
hits = gotgan.search("음식 보관 기계", 9)
sys.exit(0 if hits and all(h["session"] != "cold" for h in hits) else 1)
PY'

# ---- 4. a vector goes with its message ----------------------------------------------
printf '%s\n' '{"type":"user","sessionId":"cold","timestamp":"2026-10-15T00:00:00Z","message":{"content":"다른 글"}}' > "$TMP/new.jsonl"
mv "$TMP/new.jsonl" "$TMP/claude/p/cold.jsonl"
GOTGAN_VECTOR_URL=off index >/dev/null
ok "a rewritten transcript takes its vectors along, also while switched off" '[ "$(count "SELECT COUNT(*) FROM signs WHERE id NOT IN (SELECT id FROM chunks)")" = 0 ] && [ "$(count "SELECT COUNT(*) FROM vectors")" = 3 ]'
index >/dev/null
ok "... and the new text gets its own" paired
ok "a message removed while it was embedded leaves no vector behind" 'python3 - <<PY && paired
import sys, time; sys.path.insert(0, "$HERE"); import gotgan, gotgan_vectors as v
c = gotgan.connect(); real = v._message_vector
c.execute("INSERT INTO chunks(session,path,seq,role,body,hash) VALUES(\"x\",\"x\",0,\"USER\",\"곧 사라질 글\",\"h1\")"); c.commit()
def gone(at, body):
    vec = real(at, body)
    rid = c.execute("SELECT id FROM chunks WHERE hash=\"h1\"").fetchone()[0]
    c.execute("DELETE FROM chunks WHERE hash=\"h1\"")
    c.execute("INSERT INTO chunks(id,session,path,seq,role,body,hash) VALUES(?,\"x\",\"x\",0,\"USER\",\"번호를 물려받은 글\",\"h2\")", (rid,))
    return vec
v._message_vector = gone; v.index(c, time.monotonic())
left = c.execute("SELECT COUNT(*) FROM signs JOIN chunks USING(id) WHERE hash=\"h2\"").fetchone()[0]
c.execute("DELETE FROM chunks WHERE hash=\"h2\""); c.commit(); sys.exit(left)
PY'

# ---- 5. trouble with the server never breaks gotgan -----------------------------------
echo slow > "$STUB_MODE"
ok "a slow server costs a search two seconds, then words answer" 'SECONDS=0; s "재부팅" -n 1 | qgrep "재부팅" && [ "$SECONDS" -le 3 ]'
for mode in broken junk; do
  echo "$mode" > "$STUB_MODE"
  ok "$mode answers: words still answer" 's "재부팅" -n 1 | qgrep "재부팅" && [ -z "$(s "음식 보관 기계")" ]'
  ok "$mode answers: the index run succeeds and says so" 'out="$(index)" && grep -q "\"vectors_state\": \"no-answer\"" <<<"$out" && paired'
done
echo ok > "$STUB_MODE"
export GOTGAN_VECTOR_URL=http://127.0.0.1:9
ok "no server: words still answer, and the index run succeeds" 's "재부팅" -n 1 | qgrep "재부팅" && index | qgrep "\"vectors_state\": \"no-answer\""'
for bad in "http://192.0.2.1:80" "https://127.0.0.1:80" "http://a@127.0.0.1:80" "http://127.0.0.1.example.com" "http://127.0.0.1:port" "http://[::1" "file:///etc/hosts"; do
  export GOTGAN_VECTOR_URL="$bad"
  ok "refused as a server: $bad" 'index | qgrep "\"vectors_state\": \"bad-setting\"" && s "재부팅" -n 1 | qgrep "재부팅" && python3 "$GG" status | qgrep "\"setting\": \"bad-setting\""'
done
unset GOTGAN_VECTOR_URL

# ---- 6. another model, a text too long -------------------------------------------------
old="$(count "SELECT hex(bits) FROM signs ORDER BY id LIMIT 1")"
echo other-model > "$STUB_MODE"
ok "vectors of another model are replaced, not mixed" 'index | qgrep "\"vectors_added\": 4, \"vectors_pending\": 0" && paired && [ "$(count "SELECT hex(bits) FROM signs ORDER BY id LIMIT 1")" != "$old" ]'
echo short > "$STUB_MODE"
python3 - <<PY
import sqlite3; c = sqlite3.connect("$GOTGAN_DB"); c.execute("DELETE FROM meta WHERE k='vector_probe'"); c.commit()
PY
: > "$STUB_LOG"
ok "a text the server finds too long is cut until it fits" 'index | qgrep "\"vectors_added\": 4, \"vectors_pending\": 0, \"vectors_state\": \"ok\"" && paired && [ "$(python3 -c "import json; print(sorted(json.loads(l)[2] for l in open(\"$STUB_LOG\"))[-2:])")" != "[]" ]'
echo ok > "$STUB_MODE"

# ---- 7. the arithmetic -------------------------------------------------------------------
ok "stored bytes keep the cosine, and older Pythons compute the same" 'python3 - <<PY
import math, operator, random, sys; sys.path.insert(0, "$HERE"); import gotgan_vectors as v
rng = random.Random(1); unit = lambda x: [a / math.sqrt(sum(b * b for b in x)) for a in x]
plain = lambda a, b: sum(map(operator.mul, a, b))
for _ in range(50):
    a, b = (unit([rng.gauss(0, 1) for _ in range(1024)]) for _ in "ab")
    length, raw, bits = v._packed(b)
    assert abs(v._cosine(a, length, raw) - plain(a, b)) < 0.002 and len(raw) == 1024 and len(bits) == 128
    assert abs(plain(a, v.array.array("b", raw)) / length - v._cosine(a, length, raw)) < 1e-9
    n = int.from_bytes(bits, "big"); assert v._ones(n) == bin(n).count("1")
PY'

# ---- 8. the refresh wrapper ---------------------------------------------------------------
mkdir -p "$TMP/state"; echo on > "$TMP/state/nunchi.mode"
CCC_STATE_DIR="$TMP/state" bash "$HERE/gotgan-refresh.sh" claude "$TMP/claude" >/dev/null 2>&1; rc=$?
st="$(cat "$NUNCHI_HOME/gotgan-refresh.status.json")"
ok "the refresh status carries the vector counters" '[ "$rc" = 0 ] && grep -q "\"vectors_added\": [0-9]*, \"vectors_pending\": 0, \"vectors_state\": \"ok\"" <<<"$st"'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
