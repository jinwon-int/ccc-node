#!/usr/bin/env bash
# Tests for the nunchi memory shadow hooks (#816).
# Isolated via NUNCHI_DB/NUNCHI_HOME/CCC_STATE_DIR/HOME overrides; the LLM
# backend and MemPalace CLI are PATH stubs — no network, no real palace.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
NP="$HERE/nunchi.py"
# shellcheck source=claude/hooks/lib/test-stub.sh
. "$HERE/../lib/test-stub.sh"
# Inherited CCC_/NUNCHI_ state reaches nunchi.py and costs one assertion (#1023).
ccc_test_reset_hook_env

pass=0; fail=0
TMP="$(ccc_test_tmpdir)" || exit 1
trap 'rm -rf "$TMP"' EXIT

ok() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  cond: $2"; fi; }

mkdir -p "$TMP/nunchi-home" "$TMP/state" "$TMP/bin" "$TMP/home"
export NUNCHI_DB="$TMP/nunchi-home/facts.db"
export NUNCHI_SNAPSHOT="$TMP/nunchi-home/snapshot.md"
export NUNCHI_HOME="$TMP/nunchi-home"
export CCC_STATE_DIR="$TMP/state"

payload() {  # payload <sid> <kind> <subject> <text>
  printf '{"session_id":"%s","distilled_at":"2026-07-31T00:00:00+00:00","honcho":[{"kind":"%s","subject":"%s","text":"%s"}]}' "$1" "$2" "$3" "$4"
}

# ---- 1. init: fresh schema has (fact, observed) FTS ------------------------
out="$(python3 "$NP" init 2>&1)"; rc=$?
ok "init creates db" '[ "$rc" = 0 ] && [ -f "$NUNCHI_DB" ]'
cols="$(python3 -c "import sqlite3;print([r[1] for r in sqlite3.connect('$NUNCHI_DB').execute('PRAGMA table_info(facts_fts)')])")"
ok "fresh FTS indexes observed (B1)" 'grep -q "observed" <<<"$cols"'

# ---- 2. B1 migration: pilot-era single-column FTS upgraded in place --------
OLD="$TMP/old.db"
python3 - "$OLD" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.executescript("""
CREATE TABLE peer_facts (id INTEGER PRIMARY KEY, observer TEXT NOT NULL,
  observed TEXT NOT NULL, kind TEXT NOT NULL, fact TEXT NOT NULL, evidence TEXT,
  confidence REAL DEFAULT 0.7, valid_from TEXT NOT NULL, valid_to TEXT,
  supersedes INTEGER, dedup TEXT UNIQUE, created_at TEXT NOT NULL);
CREATE VIRTUAL TABLE facts_fts USING fts5(fact, content='peer_facts', content_rowid='id');
CREATE TRIGGER facts_ai AFTER INSERT ON peer_facts BEGIN
  INSERT INTO facts_fts(rowid, fact) VALUES (new.id, new.fact); END;
""")
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at)"
          " VALUES('family-assistant','yukson','fact','노드 상태 정상','2026-07-28','d1','2026-07-28')")
c.commit()
PY
out="$(NUNCHI_DB="$OLD" python3 "$NP" init 2>&1)"
# shellcheck disable=SC2034  # mig is read via eval inside ok()
mig="$(NUNCHI_DB="$OLD" python3 -c "import sqlite3;print([r[1] for r in sqlite3.connect('$OLD').execute('PRAGMA table_info(facts_fts)')])")"
ok "old DB migrated to 2-col FTS" 'grep -q "observed" <<<"$mig"'
# shellcheck disable=SC2034  # migc is read via eval inside ok()
migc="$(NUNCHI_DB="$OLD" python3 -c "import sqlite3;print([r[1] for r in sqlite3.connect('$OLD').execute('PRAGMA table_info(peer_facts)')])")"
ok "old DB migrated with gate columns incl. because (G5)" \
  'grep -q "source_rank" <<<"$migc" && grep -q "review" <<<"$migc" && grep -q "because" <<<"$migc"'
out="$(NUNCHI_DB="$OLD" python3 "$NP" recall "yukson" 2>&1)"
ok "migrated DB answers node-name query (B1)" 'grep -q "노드 상태 정상" <<<"$out"'

# ---- 3. ingest: dedup + subject mapping + alias normalization (B3) ---------
payload s1 fact user "사용자는 병렬 실행을 선호한다" | python3 "$NP" ingest - >/dev/null
out="$(payload s1 fact user "사용자는 병렬 실행을 선호한다" | python3 "$NP" ingest - 2>&1)"
ok "duplicate fact deduped" 'grep -q "ingested 0/1" <<<"$out"'
CCC_NODE="육손" payload s2 fact node "이 노드는 코덱스 러너다" | CCC_NODE="육손" python3 "$NP" ingest - >/dev/null
row="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT observed FROM peer_facts WHERE fact LIKE '%코덱스 러너%'\").fetchone()[0])")"
ok "persona node subject canonicalized to slug (B3)" '[ "$row" = "yukson" ]'
# #1472 — the stale 카렐렌→yukson persona alias is removed: karellen is a
# separate external friend node, so its facts must NOT normalize onto yukson.
CCC_NODE="카렐렌" payload sk1 fact node "카렐렌 노드는 외부 친구 노드다" | CCC_NODE="카렐렌" python3 "$NP" ingest - >/dev/null
row="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT observed FROM peer_facts WHERE fact LIKE '%외부 친구 노드%'\").fetchone()[0])")"
ok "stale 카렐렌 alias removed — observed stays literal, never yukson (#1472)" '[ "$row" = "카렐렌" ]'

# ---- 3a. #2541: node identity without CCC_NODE (cron ingest) --------------
# Resolution order CCC_NODE > $CCC_STATE_DIR/node.txt > ~/.claude/state/node.txt
# > canonical short hostname > "unknown". os.uname and NODE_ALIASES are
# patched with placeholders so the result never depends on the machine
# running the suite (and no fleet identifier enters this file).
idres() {  # idres <hostname> [state-dir] [home]
  env -u CCC_NODE CCC_STATE_DIR="${2:-$TMP/id-empty}" HOME="${3:-$TMP/id-home}" \
    python3 - "$HERE" "$1" <<'PY'
import os, sys
sys.path.insert(0, sys.argv[1])
host = sys.argv[2]
class U:  # minimal uname_result stand-in
    nodename = host
os.uname = lambda: U
import nunchi
nunchi.NODE_ALIASES = {"node-alpha": "node-alpha", "알파": "node-alpha"}
print(nunchi._node_name(), nunchi.map_observed("node", "sid"))
PY
}
mkdir -p "$TMP/id-empty" "$TMP/id-state" "$TMP/id-home/.claude/state" "$TMP/id-blank"
printf 'node-beta\n' > "$TMP/id-state/node.txt"
printf 'node-gamma\n' > "$TMP/id-home/.claude/state/node.txt"
: > "$TMP/id-blank/node.txt"
# shellcheck disable=SC2034  # r1..r5 are read via eval inside ok()
r1="$(idres node-alpha "$TMP/id-state")"
ok "CCC_STATE_DIR/node.txt wins over ~/.claude/state and hostname (#2541)" '[ "$r1" = "node-beta node-beta" ]'
# shellcheck disable=SC2034
r2="$(idres node-alpha "$TMP/id-empty" "$TMP/id-home")"
ok "HOME/.claude/state/node.txt used when CCC_STATE_DIR has none (#2541)" '[ "$r2" = "node-gamma node-gamma" ]'
# shellcheck disable=SC2034
r3="$(idres node-alpha.tailnet.example "$TMP/id-blank" "$TMP/id-empty")"
ok "blank node.txt falls through to canonical FQDN short hostname (#2541)" '[ "$r3" = "node-alpha node-alpha" ]'
# shellcheck disable=SC2034
r4="$(idres host-unmapped "$TMP/id-empty" "$TMP/id-empty")"
ok "unmapped hostname stays unknown, never a new peer slug (#2541)" '[ "$r4" = "unknown unknown" ]'
# shellcheck disable=SC2034
r5="$(CCC_NODE=node-delta CCC_STATE_DIR="$TMP/id-state" python3 -c "import sys;sys.path.insert(0,sys.argv[1]);import nunchi;print(nunchi._node_name())" "$HERE")"
ok "CCC_NODE still overrides node.txt (#2541)" '[ "$r5" = "node-delta" ]'

# ---- 3b. ingest: mutable-ops facts filtered (#1010) ------------------------
out="$(payload s6 fact node "카렐렌 ccc-node 커밋 efe088b, Bridge active/enabled, NRestarts=0" | python3 "$NP" ingest - 2>&1)"
ok "mutable-ops state fact skipped at ingest" 'grep -q "ingested 0/1" <<<"$out" && grep -q "skipped_mutable_ops=1" <<<"$out"'
out="$(payload s7 fact node "서서 systemd HOME 교정 후 정상화" | python3 "$NP" ingest - 2>&1)"
ok "'정상화' claim skipped" 'grep -q "ingested 0/1" <<<"$out" && grep -q "skipped_mutable_ops=1" <<<"$out"'
out="$(payload s8 fact user "사용자는 한국어 보고를 선호한다" | python3 "$NP" ingest - 2>&1)"
ok "durable preference fact still ingested" 'grep -q "ingested 1/1" <<<"$out"'
out="$(payload s9 correction node "카렐렌 러너 이미지는 74f11bc9가 아니라 638e5a1 이다" | python3 "$NP" ingest - 2>&1)"
ok "correction carrying SHAs is never filtered" 'grep -q "ingested 1/1" <<<"$out"'
out="$(payload s10 fact node "20260807 롤아웃을 완료했다" | python3 "$NP" ingest - 2>&1)"
ok "bare date stamp not misclassified as SHA" 'grep -q "ingested 1/1" <<<"$out"'
out="$(python3 "$NP" recall "카렐렌" 2>&1)"
ok "skipped state fact absent from recall" '! grep -q "NRestarts" <<<"$out"'

# ---- 3d. source_refs structured provenance (#1264 P1-3) ---------------------
TFILE="$TMP/transcript-s12.jsonl"
printf '{"content":"evidence raw line"}\n' > "$TFILE"
SR_PAYLOAD="$(python3 - "$TFILE" <<'PY'
import json, sys
print(json.dumps({
  "session_id": "s12",
  "distilled_at": "2026-07-31T00:00:00+00:00",
  "transcript_path": sys.argv[1],
  "honcho": [{"kind": "decision", "subject": "user",
              "text": "사용자는 A를 B보다 우선한다",
              "because": "TM-1332 결정 기록에 따른다",
              "evidence": "decisions/memory-system §TM-1332 · CLAUDE.md §FW-03 근거 인용"}],
}, ensure_ascii=False))
PY
)"
printf '%s' "$SR_PAYLOAD" | python3 "$NP" ingest - >/dev/null
# shellcheck disable=SC2034  # sr is read via eval inside ok()
sr="$(python3 - "$NUNCHI_DB" "$TFILE" <<'PY'
import json, sqlite3, sys
row = sqlite3.connect(sys.argv[1]).execute(
    "SELECT source_refs FROM peer_facts WHERE fact LIKE '%A를 B보다%'").fetchone()
refs = json.loads(row[0])
out = ["types=" + ",".join(sorted({r["type"] for r in refs}))]
tr = [r for r in refs if r["type"] == "transcript"][0]
out.append("hashlen=" + str(len(tr["sha256_8"])))
out.append("trpath=" + str(tr["ref"] == sys.argv[2]))
out.append("wiki=" + ",".join(sorted(r["ref"] for r in refs if r["type"] == "wiki")))
q = [r for r in refs if r["type"] == "quote"]
out.append("quote=" + ("yes" if q and "TM-1332" in q[0]["ref"] else "no"))
print(";".join(out))
PY
)"
ok "source_refs carries all four ref types" 'grep -q "types=quote,session,transcript,wiki" <<<"$sr"'
ok "transcript ref pins path + 8-hex byte hash" 'grep -q "hashlen=8" <<<"$sr" && grep -q "trpath=True" <<<"$sr"'
ok "wiki anchors extracted from the citation, deduped" 'grep -q "wiki=FW-03,TM-1332" <<<"$sr"'
ok "model citation preserved as quote ref" 'grep -q "quote=yes" <<<"$sr"'
FID="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT id FROM peer_facts WHERE fact LIKE '%B보다 우선%'\").fetchone()[0])")"
out="$(python3 "$NP" refs "$FID" 2>&1)"; rc=$?
ok "refs command renders the provenance chain" '[ "$rc" = 0 ] && grep -q "session: s12" <<<"$out" && grep -q "sha256_8" <<<"$out" && grep -q "wiki: TM-1332" <<<"$out"'
# orphan payload: no session/transcript/citation → column stays NULL
printf '{"distilled_at":"2026-07-31T00:00:00+00:00","honcho":[{"kind":"fact","subject":"node","text":"고아 세션 사실"}]}' | python3 "$NP" ingest - >/dev/null
# shellcheck disable=SC2034  # nrefs is read via eval inside ok()
nrefs="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT COUNT(*) FROM peer_facts WHERE source_refs IS NOT NULL AND fact='고아 세션 사실'\").fetchone()[0])")"
ok "orphan payload keeps source_refs NULL" '[ "$nrefs" = "0" ]'
# pre-#1264 DB: migration adds the column in place; refs says so
PRE="$TMP/pre1264.db"
python3 - "$PRE" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE TABLE peer_facts (id INTEGER PRIMARY KEY, observer TEXT, observed TEXT, kind TEXT, fact TEXT, evidence TEXT, confidence REAL, valid_from TEXT, valid_to TEXT, supersedes INTEGER, dedup TEXT UNIQUE, created_at TEXT, source_rank INTEGER, review INTEGER, because TEXT)")
c.execute("INSERT INTO peer_facts (observer, observed, kind, fact, evidence, valid_from, created_at) VALUES ('o','p','fact','old pre-gate row','distill:old','2026-01-01','2026-01-01')")
c.commit()
PY
out="$(NUNCHI_DB="$PRE" python3 "$NP" refs 1 2>&1)"; rc=$?
ok "pre-#1264 DB migrated in place, refs renders gracefully" '[ "$rc" = 0 ] && grep -q "none — pre-#1264 row" <<<"$out"'
ok "migrated DB gains source_refs column" 'python3 -c "import sqlite3;cols=[r[1] for r in sqlite3.connect('"'"'$PRE'"'"').execute('"'"'PRAGMA table_info(peer_facts)'"'"')];exit(0 if '"'"'source_refs'"'"' in cols else 1)"'
# ---- 3c. observation TTL class + review-queue alert (#1010 proposals 2/3) ---
out="$(payload s11 observation node "TEMP-OBS-7749" | python3 "$NP" ingest - 2>&1)"
ok "observation kind ingested" 'grep -q "ingested 1/1" <<<"$out"'
python3 "$NP" snapshot --limit 25 >/dev/null
ok "observation excluded from snapshot" '! grep -q "TEMP-OBS-7749" "$NUNCHI_SNAPSHOT"'
out="$(python3 "$NP" recall "TEMP-OBS" 2>&1)"
ok "observation still searchable via recall" 'grep -q "TEMP-OBS-7749" <<<"$out"'
python3 - "$NUNCHI_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review)"
          " VALUES('family-assistant','yukson','observation','OLD-OBS-8861','2020-01-01','obs-old-8861','2020-01-01T00:00:00+00:00',2,0)")
c.commit()
PY
python3 "$NP" snapshot --limit 25 >/dev/null
closed="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT COUNT(*) FROM peer_facts WHERE fact='OLD-OBS-8861' AND valid_to IS NOT NULL\").fetchone()[0])")"
ok "expired observation auto-closed on snapshot sweep" '[ "$closed" = 1 ]'

# ---- 3e. mutability derivation + snapshot live-check group (#1264 P1-4) -----
# shellcheck disable=SC2034  # mut_of is read via eval inside ok()
mut_of="$(python3 - "$NP" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nx", sys.argv[1])
nx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nx)
print(",".join(nx._mutability(k) for k in
      ("preference", "decision", "constraint", "procedure",
       "task-progress", "observation", "context", "measurement")))
PY
)"
ok "mutability derivation: static kinds" 'grep -q "^static,static,static,static," <<<"$mut_of"'
ok "mutability derivation: task-progress volatile; observation/context/unknown live-check" 'grep -q "volatile,live-check,live-check,live-check$" <<<"$mut_of"'
payload m1 decision user "사용자는 근거 있는 결정을 선호한다" | python3 "$NP" ingest - >/dev/null
CCC_NODE=nosuk payload m2 task-progress node "워커 마이그레이션 진행 중" | CCC_NODE=nosuk python3 "$NP" ingest - >/dev/null
mm="$(python3 -c "
import sqlite3
c = sqlite3.connect('$NUNCHI_DB')
d = c.execute(\"SELECT mutability FROM peer_facts WHERE fact LIKE '%근거 있는 결정%'\").fetchone()[0]
v = c.execute(\"SELECT mutability FROM peer_facts WHERE fact LIKE '%마이그레이션 진행 중%'\").fetchone()[0]
print(f'{d},{v}')")"
ok "ingest stores derived mutability (decision=static, task-progress=volatile)" '[ "$mm" = "static,volatile" ]'
# supersede successor inherits the derivation via kind
SFID="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT id FROM peer_facts WHERE fact LIKE '%마이그레이션 진행 중%'\").fetchone()[0])")"
python3 "$NP" supersede "$SFID" "워커 마이그레이션 2단계 진행 중" >/dev/null
# shellcheck disable=SC2034  # sm is read via eval inside ok()
sm="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT mutability FROM peer_facts WHERE fact LIKE '%2단계 진행 중%'\").fetchone()[0])")"
ok "superseded successor derives mutability from inherited kind" '[ "$sm" = "volatile" ]'
# pre-P1-4 DB: backfill classifies legacy rows on first open
PRE4="$TMP/pre-p14.db"
python3 - "$PRE4" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE TABLE peer_facts (id INTEGER PRIMARY KEY, observer TEXT, observed TEXT, kind TEXT, fact TEXT, evidence TEXT, confidence REAL, valid_from TEXT, valid_to TEXT, supersedes INTEGER, dedup TEXT UNIQUE, created_at TEXT, source_rank INTEGER, review INTEGER, because TEXT, source_refs TEXT)")
c.execute("INSERT INTO peer_facts (observer, observed, kind, fact, evidence, valid_from, created_at) VALUES ('o','p','decision','pre p14 decision','d:1','2026-01-01','2026-01-01')")
c.execute("INSERT INTO peer_facts (observer, observed, kind, fact, evidence, valid_from, created_at) VALUES ('o','p','context','pre p14 context','d:2','2026-01-01','2026-01-01')")
c.commit()
PY
NUNCHI_DB="$PRE4" python3 - "$PRE4" "$NP" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nx", sys.argv[2])
nx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nx)
nx.db()  # open triggers migration + backfill
PY
# shellcheck disable=SC2034  # mm4 is read via eval inside ok()
mm4="$(python3 - "$PRE4" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
d = c.execute("SELECT mutability FROM peer_facts WHERE fact='pre p14 decision'").fetchone()[0]
x = c.execute("SELECT mutability FROM peer_facts WHERE fact='pre p14 context'").fetchone()[0]
print(f"{d},{x}")
PY
)"
ok "pre-P1-4 DB backfilled on open (decision=static, context=live-check)" '[ "$mm4" = "static,live-check" ]'
# snapshot: static rows keep their old shape; live-check group carries ⟳ + legend
CCC_NODE=nosuk payload m3 context node "곽가 로컬 게이트는 CI와 커버리지 페리티가 다르다" | CCC_NODE=nosuk python3 "$NP" ingest - >/dev/null
python3 "$NP" snapshot --limit 25 >/dev/null
ok "static row keeps its shape and ends with the record date (#3287)" 'grep -qE "^- \(seo-jin-on/decision\) 사용자는 근거 있는 결정을 선호한다 \([0-9]{2}-[0-9]{2} 기록\)$" "$NUNCHI_SNAPSHOT"'
ok "live-check row grouped with ⟳ marker" 'grep -q "^- ⟳ (nosuk/context) 곽가 로컬 게이트" "$NUNCHI_SNAPSHOT"'
ok "live-check legend line present with count" 'grep -q "⟳ live-check .*단정 전 실측(#1264 P1-4)" "$NUNCHI_SNAPSHOT"'
ok "volatile row also lands in the ⟳ group" 'grep -q "^- ⟳ (nosuk/task-progress) 워커 마이그레이션 2단계" "$NUNCHI_SNAPSHOT"'

# ---- 3g. hallways associative recall expansion (#1264 P2-6) -----------------
HWFILE="$TMP/hallways.json"
python3 - "$HWFILE" <<'PY'
import json, sys
json.dump([
  {"id": "h1", "wing": "ops", "entity_a": "gwakga", "entity_b": "broker-tunnel",
   "co_occurrence_count": 7},
  {"id": "h2", "wing": "ops", "entity_a": "gwakga", "entity_b": "chromadb-build",
   "co_occurrence_count": 3},
  {"id": "h3", "wing": "ops", "entity_a": "seoseo", "entity_b": "broker-tunnel",
   "co_occurrence_count": 5},
  {"id": "h4", "wing": "ops", "entity_a": "termux", "entity_b": "peer-facts-only",
   "co_occurrence_count": 2},
  {"id": "h5", "wing": "ops", "entity_a": "corpus", "entity_b": "corpus", "co_occurrence_count": 9},
  "not-a-dict"
], open(sys.argv[1], "w"))
PY
# shellcheck disable=SC2034  # exp is read via eval inside ok()
exp="$(NUNCHI_HALLWAYS_FILE="$HWFILE" python3 - "$NP" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nx", sys.argv[1])
nx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nx)
print("gwakga-q:" + ",".join(nx._hallway_expansions("곽가 broker-tunnel 상태는?")))
print("bt-q:" + ",".join(nx._hallway_expansions("termux 사실만 확인했다")))
print("nohit-q:" + "|".join(nx._hallway_expansions("완전 다른 주제 질문")))
PY
)"
ok "1-hop expansion fires with co-occurrence ordering (alias-aware)" 'grep -q "gwakga-q:seoseo,chromadb-build" <<<"$exp"'
ok "other-endpoint direction works" 'grep -q "bt-q:peer-facts-only" <<<"$exp"'
ok "no matching hallway expands to nothing" 'grep -q "nohit-q:" <<<"$exp" && ! grep -q "nohit-q:." <<<"$exp"'
# self-entity in query never expands to itself (corpus/corpus edge + containment)
# shellcheck disable=SC2034  # selfr is read via eval inside ok()
selfr="$(NUNCHI_HALLWAYS_FILE="$HWFILE" python3 - "$NP" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nx", sys.argv[1])
nx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nx)
print(",".join(nx._hallway_expansions("corpus 전반 분석")))
PY
)"
ok "self edges and query-contained terms are skipped" '[ -z "$selfr" ]'

# end-to-end: recall of an entity-B-only fact via an entity-A query
payload hw1 observation gwakga "chromadb-build 은 aarch64 빌드 불가로 보류됐다" | python3 "$NP" ingest - >/dev/null
out="$(NUNCHI_HALLWAYS_FILE="$HWFILE" python3 "$NP" recall "gwakga 관련 이슈는?" 2>&1)"
ok "recall finds entity-B fact through hallway expansion" 'grep -q "aarch64 빌드 불가" <<<"$out"'
out="$(NUNCHI_HALLWAYS_FILE=/nonexistent/hallways.json python3 "$NP" recall "gwakga" 2>&1)"; rc=$?
ok "missing hallways file degrades silently" '[ "$rc" = 0 ]'
printf 'not json' > "$TMP/bad-hallways.json"
out="$(NUNCHI_HALLWAYS_FILE="$TMP/bad-hallways.json" python3 "$NP" recall "gwakga" 2>&1)"; rc=$?
ok "malformed hallways file degrades silently" '[ "$rc" = 0 ]'

# ---- 3f. taxonomy gate + retag (#1264 P1-5) ---------------------------------
out="$(payload t1 measurement node "하네스 첫 구동 7/7 통과" | python3 "$NP" ingest - 2>&1)"
ok "off-taxonomy kind kept but flagged (fail-safe, not dropped)" 'grep -q "ingested 1/1" <<<"$out" && grep -q "flagged_unknown_kind=1" <<<"$out"'
# shellcheck disable=SC2034  # trev is read via eval inside ok()
trev="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT review FROM peer_facts WHERE fact='하네스 첫 구동 7/7 통과'\").fetchone()[0])")"
ok "off-taxonomy row enters review queue" '[ "$trev" = "1" ]'
out="$(payload t2 procedure node "배포 전 스냅샷 백업 후 진행" | python3 "$NP" ingest - 2>&1)"
ok "whitelisted procedure unflagged (intent documented)" 'grep -q "ingested 1/1" <<<"$out" && grep -q "flagged_unknown_kind=0" <<<"$out"'
out="$(payload t3 correction node "카렐렌 러너는 실제로 638e5a1이다" | python3 "$NP" ingest - 2>&1)"
ok "internal correction kind unflagged" 'grep -q "ingested 1/1" <<<"$out" && grep -q "flagged_unknown_kind=0" <<<"$out"'
out="$(payload t4 fact node "레거시 fact kind 호환 행" | python3 "$NP" ingest - 2>&1)"
ok "legacy fact kind grandfathered (no mass-flag on rollout)" 'grep -q "ingested 1/1" <<<"$out" && grep -q "flagged_unknown_kind=0" <<<"$out"'
TID="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT id FROM peer_facts WHERE fact='하네스 첫 구동 7/7 통과'\").fetchone()[0])")"
out="$(python3 "$NP" retag "$TID" observation 2>&1)"; rc=$?
ok "retag retypes and recalculates mutability" '[ "$rc" = 0 ] && grep -q "kind → observation (mutability recalculated: live-check)" <<<"$out"'
# shellcheck disable=SC2034  # mm is read via eval inside ok()
mm="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT kind||'/'||mutability FROM peer_facts WHERE id=$TID\").fetchone()[0])")"
ok "retagged row kind+mutability consistent" '[ "$mm" = "observation/live-check" ]'
out="$(python3 "$NP" retag "$TID" philosophy 2>&1)"; rc=$?
ok "retag rejects off-taxonomy target" '[ "$rc" != 0 ] && grep -q "unknown kind" <<<"$out"'
# restore queue state for the later G5-count sections (t1 was flag-only)
python3 "$NP" review "$TID" --clear >/dev/null

# ---- 3g. assemble: ranked, budget-bounded assembly (#1264 P2-7) -------------
# older hint-target first, then newer fillers (recency tail)
payload a1 context user "HINT-TARGET 프록시 대신 직접 연결 채택" | python3 "$NP" ingest - >/dev/null
payload a2 context node "FILLER-ONE 컨텍스트" | python3 "$NP" ingest - >/dev/null
payload a3 context node "FILLER-TWO 컨텍스트" | python3 "$NP" ingest - >/dev/null
python3 - "$NUNCHI_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review,mutability)"
          " VALUES('family-assistant','yukson','constraint','CONSTRAINT-RULE-7749 은 규칙이다','2026-08-07','cons-7749','2026-08-07T00:00:00+00:00',3,0,'static')")
c.commit()
PY
ASM="$(python3 "$NP" assemble --budget 8192 --hint "HINT-TARGET" 2>&1)"
# shellcheck disable=SC2034  # nline is read via eval inside ok()
nline="$(grep -n "HINT-TARGET 프록시" <<<"$ASM" | cut -d: -f1)"
# shellcheck disable=SC2034  # f1line is read via eval inside ok()
f1line="$(grep -n "FILLER-ONE" <<<"$ASM" | cut -d: -f1)"
ok "hint-matched older fact ranks above newer fillers" '[ -n "$nline" ] && [ -n "$f1line" ] && [ "$nline" -lt "$f1line" ]'
ok "constraints always included" 'grep -q "CONSTRAINT-RULE-7749" <<<"$ASM"'
ok "observation kind excluded from assembly" '! grep -q "TEMP-OBS" <<<"$ASM"'
# shellcheck disable=SC2034  # SMALL is read via eval inside ok()
SMALL="$(python3 "$NP" assemble --budget 400 --hint "HINT-TARGET" 2>&1)"
ok "tiny budget: constraints still present" 'grep -q "CONSTRAINT-RULE-7749" <<<"$SMALL"'
ok "tiny budget: top-ranked fact survives the cut" 'grep -q "HINT-TARGET" <<<"$SMALL"'
# shellcheck disable=SC2034  # total is read via eval inside ok()
total="$(python3 "$NP" assemble --budget 8192 --hint "HINT-TARGET" | wc -c)"
ok "output stays within the byte budget" '[ "$total" -le 8192 ]'
NOHINT="$(python3 "$NP" assemble --budget 8192 2>&1)"
# shellcheck disable=SC2034  # ft is read via eval inside ok()
ft="$(grep -n "FILLER-TWO" <<<"$NOHINT" | cut -d: -f1)"
# shellcheck disable=SC2034  # fo is read via eval inside ok()
fo="$(grep -n "FILLER-ONE" <<<"$NOHINT" | cut -d: -f1)"
ok "hint-less assembly falls back to pure recency (newest first)" '[ -n "$ft" ] && [ -n "$fo" ] && [ "$ft" -lt "$fo" ]'
ok "live-check marker renders inline in assembly" 'grep -q "^- ⟳ (.*/context) FILLER-ONE" <<<"$ASM"'
python3 - "$NUNCHI_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review)"
          " VALUES('family-assistant','yukson','fact','REVIEW-PENDING-5591','2026-08-07','rev-5591','2026-08-07T00:00:00+00:00',1,1)")
c.commit()
PY
out="$(NUNCHI_REVIEW_QUEUE_ALERT=1 python3 "$NP" snapshot --limit 25 2>&1)"
ok "review queue at threshold escalates wording" 'grep -q "임계치" <<<"$out"'
out="$(NUNCHI_REVIEW_QUEUE_ALERT=99 python3 "$NP" snapshot --limit 25 2>&1)"
ok "below threshold keeps plain warning" 'grep -q "⚠ 검토대기" <<<"$out" && ! grep -q "⚠⚠" <<<"$out"'

# --- G5 split (#1264): a reasonless decision cannot be cleared by judge-batch
# (#1270) and its reason is usually unrecoverable, so it must not drive the
# alert threshold — otherwise ⚠⚠ latches on permanently and stops meaning
# "act now". It gets its own always-visible line instead of being hidden.
python3 - "$NUNCHI_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
for n in range(4):
    c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review)"
              " VALUES('family-assistant','yukson','decision',?,'2026-08-07',?,'2026-08-07T00:00:00+00:00',1,1)",
              (f"G5-NO-REASON-{n}", f"g5-{n}"))
c.commit()
PY
out="$(NUNCHI_REVIEW_QUEUE_ALERT=3 python3 "$NP" snapshot --limit 25 2>&1)"
ok "G5 reasonless decisions are excluded from the alert threshold" \
  'grep -q "⚠ 검토대기 1건" <<<"$out" && ! grep -q "⚠⚠" <<<"$out"'
ok "G5 reasonless decisions get their own visible line" \
  'grep -q "근거 결측 결정 4건" <<<"$out" && grep -q "annotate" <<<"$out"'
# An inline reason marker satisfies G5, so such a decision stays actionable and
# must still count toward the threshold.
python3 - "$NUNCHI_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review)"
          " VALUES('family-assistant','yukson','decision','B안을 채택한다 — A안이 기존 DB에 도달하지 못하기 때문','2026-08-07','g5-inline','2026-08-07T00:00:00+00:00',1,1)")
c.commit()
PY
out="$(NUNCHI_REVIEW_QUEUE_ALERT=3 python3 "$NP" snapshot --limit 25 2>&1)"
ok "a decision carrying an inline reason still counts as actionable" \
  'grep -q "⚠ 검토대기 2건" <<<"$out" && grep -q "근거 결측 결정 4건" <<<"$out"'

# ---- 4. recall: observed match + Korean alias query expansion (B3) ---------
out="$(python3 "$NP" recall "yukson" 2>&1)"
ok "recall by node slug hits node fact" 'grep -q "코덱스 러너" <<<"$out"'
out="$(python3 "$NP" recall "육손 노드" 2>&1)"
ok "recall by Korean alias expands to slug" 'grep -q "코덱스 러너" <<<"$out"'

# A quote in the query used to build an unbalanced FTS5 string literal
# ('unterminated string'), silently dropping recall to the unranked LIKE
# fallback. Assert the FTS path itself still accepts the query.
# shellcheck disable=SC2034  # fts_rc is read via eval inside ok()
fts_rc="$(python3 - "$NP" <<'PY'
import importlib.util, sqlite3, sys
spec = importlib.util.spec_from_file_location("nunchi", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
c = sqlite3.connect(":memory:"); c.executescript(m.SCHEMA)
c.execute(
    "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,created_at)"
    " VALUES (?,?,?,?,?,?)",
    ("me", "nosuk", "note", 'he said hello to world',
     "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
)
c.commit()
for q in ('said "hello', 'a"b', 'plain'):
    built = " OR ".join(m._fts_phrase(w) for w in m._expand_query(q))
    c.execute("SELECT rowid FROM facts_fts WHERE facts_fts MATCH ?", [built]).fetchall()
print("ok")
PY
)"
ok "a quoted recall query stays on the ranked FTS path" '[ "$fts_rc" = ok ]'

# The LIKE fallback interpolates the query into %…%; an unescaped `_` there
# matched any character, so a literal-underscore query pulled in decoys.
# shellcheck disable=SC2034  # like_rc is read via eval inside ok()
like_rc="$(python3 - "$NP" <<'PY'
import importlib.util, sqlite3, sys
spec = importlib.util.spec_from_file_location("nunchi", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
c = sqlite3.connect(":memory:"); c.executescript(m.SCHEMA)
for fact in ("literal a_b token", "decoy axb token"):
    c.execute(
        "INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,created_at)"
        " VALUES (?,?,?,?,?,?)",
        ("me", "nosuk", "note", fact, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
c.commit()
c.execute("DROP TABLE facts_fts")  # force the fallback branch
print("ok" if [r[3] for r in m.search(c, "a_b")] == ["literal a_b token"] else "wildcard-leak")
PY
)"
ok "LIKE fallback treats _ as a literal, not a wildcard" '[ "$like_rc" = ok ]'

# ---- 5. B2: correction auto-supersede --------------------------------------
payload s3 fact user "메인 모델은 opus-5 이다" | python3 "$NP" ingest - >/dev/null
payload s4 correction user "메인 모델은 opus-5 아니라 fable-5 이다" | python3 "$NP" ingest - >/dev/null
# shellcheck disable=SC2034  # closed is read via eval inside ok()
closed="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT COUNT(*) FROM peer_facts WHERE fact LIKE '%opus-5 이다' AND valid_to IS NOT NULL\").fetchone()[0])")"
# shellcheck disable=SC2034  # link is read via eval inside ok()
link="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT supersedes IS NOT NULL FROM peer_facts WHERE fact LIKE '%fable-5 이다'\").fetchone()[0])")"
ok "correction closes best-overlap fact (B2)" '[ "$closed" = 1 ]'
ok "correction row links supersedes (B2)" '[ "$link" = 1 ]'
# shellcheck disable=SC2034  # before is read via eval inside ok()
before="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute('SELECT COUNT(*) FROM peer_facts WHERE valid_to IS NOT NULL').fetchone()[0])")"
payload s5 correction user "완전히 무관한 주제의 정정 문장" | python3 "$NP" ingest - >/dev/null
# shellcheck disable=SC2034  # after is read via eval inside ok()
after="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute('SELECT COUNT(*) FROM peer_facts WHERE valid_to IS NOT NULL').fetchone()[0])")"
ok "unrelated correction closes nothing (conservative)" '[ "$before" = "$after" ]'
payload s6 fact user "임계 테스트 전용 사실 알파" | python3 "$NP" ingest - >/dev/null
NUNCHI_NO_AUTO_SUPERSEDE=1 payload s7 correction user "임계 테스트 전용 사실 알파 아님" | NUNCHI_NO_AUTO_SUPERSEDE=1 python3 "$NP" ingest - >/dev/null
# shellcheck disable=SC2034  # alpha is read via eval inside ok()
alpha="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT valid_to IS NULL FROM peer_facts WHERE fact LIKE '%사실 알파'\").fetchone()[0])")"
ok "NUNCHI_NO_AUTO_SUPERSEDE=1 disables B2" '[ "$alpha" = 1 ]'

# ---- 6. snapshot + stats ----------------------------------------------------
out="$(python3 "$NP" snapshot --limit 10 2>&1)"
ok "snapshot written with header" '[ -f "$NUNCHI_SNAPSHOT" ] && grep -q "nunchi working memory" "$NUNCHI_SNAPSHOT"'
out="$(python3 "$NP" stats 2>&1)"
ok "stats reports totals" 'grep -qE "facts: [0-9]+ total" <<<"$out"'

# ---- 7. mode gate: shell entries are no-ops unless on -----------------------
printf 'off' > "$CCC_STATE_DIR/nunchi.mode"
out="$(bash "$HERE/sessionstart.sh" 2>&1)"; rc=$?
ok "sessionstart no-op when mode=off" '[ "$rc" = 0 ] && [ -z "$out" ]'
printf 'on' > "$CCC_STATE_DIR/nunchi.mode"
out="$(bash "$HERE/sessionstart.sh" 2>&1)"
ok "sessionstart prints snapshot when mode=on" 'grep -q "nunchi working memory" <<<"$out"'
out="$(CCC_MEMORY_AUDIENCE_SCOPED=1 CCC_MEMORY_AUDIENCE=shared bash "$HERE/sessionstart.sh" 2>&1)"
ok "legacy sessionstart fails closed on scoped shared audiences" '[ -z "$out" ]'
out="$(CCC_MEMORY_AUDIENCE_SCOPED=1 CCC_MEMORY_AUDIENCE=private bash "$HERE/sessionstart.sh" 2>&1)"
ok "legacy sessionstart also fails closed on scoped private audiences" '[ -z "$out" ]'
out="$(CCC_NUNCHI_MODE=off bash "$HERE/sessionstart.sh" 2>&1)"
ok "env CCC_NUNCHI_MODE overrides mode file" '[ -z "$out" ]'

# ---- 8. ingest-cron e2e (mode on, isolated state) ---------------------------
mkdir -p "$CCC_STATE_DIR/distill-history"
payload cron1 fact user "크론 미러 테스트 사실" > "$CCC_STATE_DIR/distill-history/t1.json"
# Pin the journal: the default walks every frontend journal under the real
# $HOME (#2350), which would read live data into this fixture.
CCC_BRIDGE_DISTILL_JOURNAL="$TMP/no-journal" bash "$HERE/ingest-cron.sh"
out="$(python3 "$NP" recall "크론 미러 테스트" 2>&1)"
ok "ingest-cron mirrors distill-history" 'grep -q "크론 미러" <<<"$out"'
ok "ingest-cron marks file seen" 'grep -q "t1.json" "$NUNCHI_HOME/ingested-files"'

# ---- 9. mempalace_verbatim: degrade + stub ----------------------------------
out="$(HOME="$TMP/home" PATH="/usr/bin:/bin" python3 -c "
import sys; sys.path.insert(0, '$HERE')
from nunchi import mempalace_verbatim
print('EMPTY' if mempalace_verbatim('any query') == '' else 'NONEMPTY')")"
ok "verbatim degrades to empty without CLI" '[ "$out" = "EMPTY" ]'
cat > "$TMP/bin/mempalace" <<'EOF'
#!/usr/bin/env bash
echo "  Results for: \"q\""
echo "  [1] wing / technical"
echo "      Source: x.jsonl"
echo "      Match:  cosine_sim=0.9"
echo "      quiz2-api listens on 127.0.0.1:8801"
EOF
chmod +x "$TMP/bin/mempalace"
out="$(PATH="$TMP/bin:/usr/bin:/bin" python3 -c "
import sys; sys.path.insert(0, '$HERE')
from nunchi import mempalace_verbatim
print(mempalace_verbatim('quiz2-api port'))")"
ok "verbatim returns cleaned excerpt via CLI" 'grep -q "8801" <<<"$out" && ! grep -q "cosine" <<<"$out"'

# ---- 10. dialectic e2e with stubbed LLM (no network) -------------------------
cat > "$TMP/bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "STUB-ANSWER"
EOF
chmod +x "$TMP/bin/claude"
out="$(PATH="$TMP/bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "dialectic synthesizes via stub backend" 'grep -q "STUB-ANSWER" <<<"$out"'

# ---- 11. #824 Phase 1: keyword projection + hybrid verbatim -----------------
out="$(python3 -c "
import sys; sys.path.insert(0, '$HERE')
from nunchi import _keywords
print(' '.join(_keywords('퀴즈 API가 어느 주소에서 돌고 있었는지 기억나?')))")"
ok "keywords strip particles and stopwords" 'grep -q "퀴즈" <<<"$out" && grep -q "API" <<<"$out" && grep -q "주소" <<<"$out" && ! grep -q "기억나" <<<"$out"'
cat > "$TMP/bin/mempalace" <<'EOF'
#!/usr/bin/env bash
q="$2"
echo "      SHARED-LINE common excerpt"
case "$q" in
  *기억나*) echo "      NATURAL-ONLY excerpt" ;;
  *)        echo "      KEYWORD-ONLY excerpt" ;;
esac
EOF
chmod +x "$TMP/bin/mempalace"
out="$(PATH="$TMP/bin:/usr/bin:/bin" python3 -c "
import sys; sys.path.insert(0, '$HERE')
from nunchi import mempalace_verbatim
print(mempalace_verbatim('퀴즈 API가 어느 주소에서 돌고 있었는지 기억나?'))")"
ok "hybrid merges natural + keyword search results" 'grep -q "NATURAL-ONLY" <<<"$out" && grep -q "KEYWORD-ONLY" <<<"$out"'
ok "hybrid de-duplicates shared excerpts" '[ "$(grep -c "SHARED-LINE" <<<"$out")" = 1 ]'

# ---- 12. #824 Phase 1: snapshot header promoted + bench runner --------------
python3 "$NP" snapshot --limit 5 >/dev/null 2>&1
ok "snapshot header marks nunchi primary" 'grep -q "nunchi working memory (primary" "$NUNCHI_SNAPSHOT"'
printf 'off' > "$CCC_STATE_DIR/nunchi.mode"
out="$(bash "$HERE/bench.sh" 2>&1)"; rc=$?
ok "bench no-op when mode=off" '[ "$rc" = 0 ] && [ -z "$out" ]'
# TM-2370 P1: the Q-set grew 7 -> 48 (six columns — source/evidence fold into
# expect for the 4-column reader, so bench.sh needs no change). Contract: every
# row has exactly 6 columns, ids are unique, and the original q1-q7 queries are
# preserved verbatim for series continuity.
# shellcheck disable=SC2034  # rows is read via eval inside ok()
rows="$(tail -n +2 "$HERE/bench-qset.tsv" | grep -c .)"
# shellcheck disable=SC2034  # badcols is read via eval inside ok()
badcols="$(awk -F'\t' 'NF!=6' "$HERE/bench-qset.tsv" | grep -c . || true)"
# shellcheck disable=SC2034  # dupids is read via eval inside ok()
dupids="$(tail -n +2 "$HERE/bench-qset.tsv" | cut -f1 | sort | uniq -d | grep -c . || true)"
ok "bench qset has 48 rows of 6 tab-separated columns, unique ids" '[ "$rows" = 48 ] && [ "$badcols" = 0 ] && [ "$dupids" = 0 ]'
printf 'on' > "$CCC_STATE_DIR/nunchi.mode"

# ---- 13. #890 write gate ----------------------------------------------------
GDB="$TMP/nunchi-home/gate.db"
gq() { NUNCHI_DB="$GDB" python3 -c "
import sqlite3, sys
print(sqlite3.connect('$GDB').execute(sys.argv[1]).fetchall())" "$1"; }
gpayload() {  # gpayload <sid> <kind> <subject> <text> [source] [quote] [tpath]
  python3 - "$@" <<'PY'
import json, sys
sid, kind, subject, text = sys.argv[1:5]
item = {"kind": kind, "subject": subject, "text": text}
if len(sys.argv) > 5 and sys.argv[5]: item["source"] = sys.argv[5]
if len(sys.argv) > 6 and sys.argv[6]: item["quote"] = sys.argv[6]
p = {"session_id": sid, "distilled_at": "2026-08-03T00:00:00+00:00", "honcho": [item]}
if len(sys.argv) > 7 and sys.argv[7]: p["transcript_path"] = sys.argv[7]
print(json.dumps(p, ensure_ascii=False))
PY
}

# G1: progress→done update auto-closes the in-flight fact, link preserved
gpayload s90 context session "PR #9 리뷰 진행 중, CI 대기" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s90 observation session "PR #9 머지 완료" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G1 closes the stale in-flight fact" \
  '[ "$(gq "SELECT COUNT(*) FROM peer_facts WHERE valid_to IS NOT NULL" | tr -dc 0-9)" = 1 ]'
ok "G1 keeps the supersedes link on the newcomer" \
  'gq "SELECT supersedes FROM peer_facts WHERE fact LIKE \"%머지 완료%\"" | qgrep "(1,)"'

# G1 cross-session: a later session's completion closes an earlier session's
# in-flight fact (session:* peers are one actor's log split by session id)
gpayload s90b context session "PR #12 배포 승인 대기" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s90c observation session "PR #12 배포 완료" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G1 matches across session peers" \
  'gq "SELECT valid_to IS NOT NULL FROM peer_facts WHERE fact LIKE \"%배포 승인 대기%\"" | qgrep "(1,)"'

# G1 identifier guard (#1890): a completion that names a DIFFERENT PR/issue
# number must not close the in-flight fact even when the shared approval-phrase
# template pushes token overlap past 0.4 (measured: #968 "PR #1941" closed by
# #1010 "PR #1942" on yukson, 2026-09-21).
gpayload s90d context session "PR #1941 CI 결과 대기 중 — 승인 문구 '승인: PR #1941 교차계정 리뷰+머지'" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s90e observation session "PR #1942 머지 완료 — 승인 문구 '승인: PR #1942 교차계정 리뷰+머지'" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G1 does not close a fact that names a different PR number" \
  'gq "SELECT valid_to FROM peer_facts WHERE fact LIKE \"%PR #1941 CI 결과 대기%\"" | qgrep "(None,)"'
ok "G1 leaves no supersedes link when identifiers disagree" \
  'gq "SELECT supersedes FROM peer_facts WHERE fact LIKE \"%PR #1942 머지 완료%\"" | qgrep "(None,)"'
# ...while a matching identifier still closes (the guard only blocks disjoint sets)
gpayload s90f context session "PR #77 리뷰 진행 중, 승인 대기" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s90g observation session "PR #77 머지 완료, 승인 확인" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G1 still closes when the PR numbers match" \
  'gq "SELECT valid_to IS NOT NULL FROM peer_facts WHERE fact LIKE \"%PR #77 리뷰 진행%\"" | qgrep "(1,)"'

# #3285: Korean glues a particle to the number ("#5101에서", "#5102의"). A
# Unicode `\b` sees a letter there, so the number read as absent and the guard
# above was skipped.
ident() { python3 -c "
import sys; sys.dont_write_bytecode = True; sys.path.insert(0, '$HERE')
import nunchi
print(','.join(sorted(nunchi._identifiers(sys.argv[1]), key=int)))" "$1"; }
ok "#3285 numbers are read with a particle attached" \
  '[ "$(ident "#11에 반영, PR#12는 대기, 이슈 # 13으로 이관, repo#14가 정본")" = "11,12,13,14" ]'
ok "#3285 hex colours, long digit runs and Latin suffixes are not numbers" \
  '[ -z "$(ident "#123abc #8A8178 #12345678 #12_3 #7th")" ]'
gpayload s90h context session "배포 #5101에서 이미지 서명 검증 대기 중" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s90i observation session "배포 #5102의 이미지 서명 검증 완료" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "#3285 G1 keeps the in-flight fact of a different number with a particle" \
  'gq "SELECT valid_to FROM peer_facts WHERE fact LIKE \"%#5101에서%\"" | qgrep "(None,)"'
gpayload s90j context session "이슈 #5103의 로그 수집 진행 중" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s90k observation session "이슈 #5103에서 로그 수집 완료" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "#3285 G1 still closes the same number under another particle" \
  'gq "SELECT valid_to IS NOT NULL FROM peer_facts WHERE fact LIKE \"%#5103의 로그 수집%\"" | qgrep "(1,)"'

# G5 connectives (#1892): Korean causal endings that carry the reason inline
# (measured on yukson 2026-09-21: 56 of 511 G5-backlog decisions use "~므로",
# every sampled one a real reason). Sequence markers ("→", "~해서") stay out —
# they mark order, not cause, and a false "has reason" would hide the gap forever.
gpayload s93 decision user "PR #1043은 저자가 seoseo-ai이므로 Direction B로 리뷰한다" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G5 accepts ~므로 as an inline reason" \
  'gq "SELECT review FROM peer_facts WHERE fact LIKE \"%seoseo-ai이므로%\"" | qgrep "(0,)"'
gpayload s93 decision user "H1과 H2는 clock 요구가 전부 달라서 병렬로 진행하기로 한다" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G5 accepts ~라서 as an inline reason" \
  'gq "SELECT review FROM peer_facts WHERE fact LIKE \"%전부 달라서%\"" | qgrep "(0,)"'
gpayload s93 decision user "PR #1044 리뷰 담당은 nosuk로 한다" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G5 still flags a decision with no reason in either channel" \
  'gq "SELECT review FROM peer_facts WHERE fact LIKE \"%리뷰 담당은 nosuk로%\"" | qgrep "(1,)"'
gpayload s93 decision user "설정 파일을 수정해서 배포 순서를 A로 한다" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G5 does not treat the sequence ending ~해서 as a reason" \
  'gq "SELECT review FROM peer_facts WHERE fact LIKE \"%수정해서 배포 순서%\"" | qgrep "(1,)"'

# G2: verified quote earns the claimed rank; unverifiable claim demotes + review
TR="$TMP/gate-transcript.jsonl"
printf '{"type":"user","message":{"content":"등애는 절대 원격 삭제 금지라고 했다"}}\n' > "$TR"
gpayload s91 preference user "원격 삭제 금지 선호" user-stated "절대 원격 삭제 금지" "$TR" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G2 verified user-stated quote earns rank 3, no review" \
  'gq "SELECT source_rank, review FROM peer_facts WHERE fact LIKE \"%삭제 금지 선호%\"" | qgrep "(3, 0)"'
gpayload s91 observation user "사용자가 X를 승인했다고 함" user-stated "이 인용은 원문에 없다" "$TR" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G2 unverifiable claim demotes to rank 1 and flags review" \
  'gq "SELECT source_rank, review FROM peer_facts WHERE fact LIKE \"%승인했다고%\"" | qgrep "(1, 1)"'

# G2 guard: an inferred completion cannot close a verified user-stated fact
printf '{"type":"user","message":{"content":"배포 승인 대기 원칙 유지 진행 중이라고 했다"}}\n' > "$TMP/tr2.jsonl"
gpayload s92 preference user "배포 승인 대기 원칙 유지 진행 중" user-stated "배포 승인 대기 원칙 유지 진행 중" "$TMP/tr2.jsonl" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s92 observation user "배포 승인 대기 원칙 폐기 완료" inferred "" "$TMP/tr2.jsonl" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G2 rank guard: inferred done cannot close user-stated fact" \
  'gq "SELECT valid_to FROM peer_facts WHERE fact LIKE \"%원칙 유지 진행 중%\"" | qgrep "(None,)"'

# G2 quote-gate defects (#1099). Measured on 20 archived payloads, the gate
# demoted 29 of 34 verifiable claims (85%) — burying real user statements as
# agent inferences, the exact inversion G2 exists to prevent. Every case below
# is a quote that IS in the transcript and was rejected anyway.

# (a) transcript located by session id when source_cwd points elsewhere. The
# agent cd'ing mid-session made the cwd-derived path miss 9 of 12 payloads.
PROJ="$TMP/home/.claude/projects/-root-elsewhere"
mkdir -p "$PROJ"
sid_a="aaaaaaaa-1111-2222-3333-444444444444"
printf '{"type":"user","message":{"content":"야간에는 알림을 보내지 마라"}}\n' > "$PROJ/$sid_a.jsonl"
python3 - "$sid_a" <<'PY' | HOME="$TMP/home" NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
import json, sys
print(json.dumps({"session_id": sys.argv[1], "source_cwd": "/root/some/deep/subdir",
  "distilled_at": "2026-08-03T00:00:00+00:00",
  "honcho": [{"kind": "preference", "subject": "user", "text": "야간 알림 비활성화 선호",
              "source": "user-stated", "quote": "야간에는 알림을 보내지 마라"}]}, ensure_ascii=False))
PY
ok "G2 finds the transcript by session id when source_cwd misleads" \
  'gq "SELECT source_rank, review FROM peer_facts WHERE fact LIKE \"%야간 알림 비활성화%\"" | qgrep "(3, 0)"'

# (b) quote spanning a newline. Skeletonizing raw jsonl bytes left the escape
# letter behind (\n -> literal "n"), so these could never match.
TRN="$TMP/g2-newline.jsonl"
printf '{"type":"user","message":{"content":"브로커를 재시작하려면\\n반드시 사전 승인을 받아라"}}\n' > "$TRN"
gpayload s95 preference user "브로커 재시작 사전승인" user-stated "브로커를 재시작하려면 반드시 사전 승인을 받아라" "$TRN" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G2 verifies a quote spanning a transcript newline" \
  'gq "SELECT source_rank, review FROM peer_facts WHERE fact LIKE \"%브로커 재시작 사전승인%\"" | qgrep "(3, 0)"'

# (c) markdown emphasis: the model quotes rendered prose, the transcript holds
# the source. Same words, rejected on formatting alone.
TRM="$TMP/g2-markdown.jsonl"
printf '{"type":"user","message":{"content":"재전환은 **서두르지 않는 게** 좋겠습니다"}}\n' > "$TRM"
gpayload s96 preference user "재전환 신중 진행 선호" user-stated "재전환은 서두르지 않는 게 좋겠습니다" "$TRM" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G2 verifies a quote across markdown emphasis" \
  'gq "SELECT source_rank, review FROM peer_facts WHERE fact LIKE \"%재전환 신중%\"" | qgrep "(3, 0)"'

# (d) the gate must still reject a quote that is genuinely absent — the
# normalization above widens matching, so pin the security property.
gpayload s96 observation user "사용자가 롤백을 승인했다" user-stated "롤백을 승인한다" "$TRM" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G2 still demotes a quote absent from the transcript" \
  'gq "SELECT source_rank, review FROM peer_facts WHERE fact LIKE \"%롤백을 승인했다%\"" | qgrep "(1, 1)"'

# G3: high-overlap non-update conflict flags review, never auto-resolves
gpayload s93 context node "기본 모델 값은 fable-5 이다" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s93 context node "기본 모델 값은 opus 이다" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G3 conflicting sibling stays open and is flagged" \
  'gq "SELECT valid_to, review FROM peer_facts WHERE fact LIKE \"%opus 이다%\"" | qgrep "(None, 1)"'

# G3 cross-session (#1255): the same conclusion re-extracted under a *different*
# session id must still be compared — a plain observed=? match would silently
# stack N near-identical facts (measured 2026-08-22: 40 clusters, 82 facts).
gpayload s97a decision session "게이트 정밀도 50% 손실률 80% 근거로 V2 자동 승격을 차단하기로 결정" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s97b decision session "게이트 정밀도 50% 손실률 80% 근거로 V2 자동 승격을 차단하기로 함" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G3 flags a same-kind near-duplicate landed under a different session id" \
  'gq "SELECT valid_to, review FROM peer_facts WHERE fact LIKE \"%차단하기로 함%\"" | qgrep "(None, 1)"'

# G3 cross-session stays kind-scoped: a different (non-excluded) kind sharing
# tokens must not be flagged just because it lands in the same cross-session
# pool — same words, different kind of statement.
gpayload s97c context session "게이트 정밀도 50% 손실률 80% 근거로 V2 자동 승격을 차단하기로 기록" \
  | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
ok "G3 cross-session match stays scoped to the same kind" \
  'gq "SELECT review FROM peer_facts WHERE fact LIKE \"%차단하기로 기록%\"" | qgrep "(0,)"'

# G4: constraints always injected into the snapshot, ahead of the limit
gpayload s94 constraint user "절대 main 브랜치에 직접 푸시 금지" | NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
snap="$(NUNCHI_DB="$GDB" NUNCHI_SNAPSHOT="$TMP/gate-snap.md" python3 "$NP" snapshot --limit 1)"
ok "G4 constraint survives a limit-1 snapshot" 'grep -q "\[제약/seo-jin-on\] 절대 main" <<<"$snap"'
ok "snapshot surfaces the review queue count" 'grep -q "검토대기" <<<"$snap"'

# review CLI: list + clear
out="$(NUNCHI_DB="$GDB" python3 "$NP" review)"
ok "review lists flagged facts" 'grep -q "opus 이다" <<<"$out"'
rid="$(gq "SELECT id FROM peer_facts WHERE fact LIKE \"%opus 이다%\"" | tr -dc 0-9)"
NUNCHI_DB="$GDB" python3 "$NP" review "$rid" --clear >/dev/null
ok "review --clear drops the flag" \
  'gq "SELECT review FROM peer_facts WHERE id=$rid" | qgrep "(0,)"'

# review-stale: retro G1 lists then closes only on --close
gpayload s95 context session "이슈 #7 분석 실행 중" | NUNCHI_NO_AUTO_SUPERSEDE=1 NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s95 observation session "이슈 #7 분석 종결" | NUNCHI_NO_AUTO_SUPERSEDE=1 NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
out="$(NUNCHI_DB="$GDB" python3 "$NP" review-stale)"
ok "review-stale lists the retro candidate without closing" \
  'grep -q "1 candidates" <<<"$out" && gq "SELECT valid_to FROM peer_facts WHERE fact LIKE \"%분석 실행 중%\"" | qgrep "(None,)"'
NUNCHI_DB="$GDB" python3 "$NP" review-stale --close >/dev/null
ok "review-stale --close closes the stale fact" \
  'gq "SELECT valid_to FROM peer_facts WHERE fact LIKE \"%분석 실행 중%\"" | qgrep -v "(None,)"'
# retro G1 shares the #1890 identifier guard: the earlier PR #1941 in-flight
# fact (left open by the live guard above) must not become a stale candidate
# because of the PR #1942 completion.
out="$(NUNCHI_DB="$GDB" python3 "$NP" review-stale)"
ok "review-stale does not pair facts about different PR numbers" \
  '! grep -q "PR #1941" <<<"$out" && gq "SELECT valid_to FROM peer_facts WHERE fact LIKE \"%PR #1941 CI 결과 대기%\"" | qgrep "(None,)"'
# #3285: same for numbers with a particle attached (live G1 off, so only the
# retro path decides).
gpayload s96 context session "작업 #5104에 대한 백업 검증 실행 중" | NUNCHI_NO_AUTO_SUPERSEDE=1 NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
gpayload s96 observation session "작업 #5105에 대한 백업 검증 종결" | NUNCHI_NO_AUTO_SUPERSEDE=1 NUNCHI_DB="$GDB" python3 "$NP" ingest - >/dev/null
out="$(NUNCHI_DB="$GDB" python3 "$NP" review-stale)"
ok "#3285 review-stale reads a number with a particle attached" \
  '! grep -q "#5104" <<<"$out" && gq "SELECT valid_to FROM peer_facts WHERE fact LIKE \"%#5104에 대한%\"" | qgrep "(None,)"'

# metrics: body-free counters present
out="$(NUNCHI_DB="$GDB" python3 "$NP" metrics)"
ok "metrics emits gate counters" \
  'grep -q "facts_open=" <<<"$out" && grep -q "stale_suspect_ratio=" <<<"$out" && grep -q "review_pending=" <<<"$out" && grep -q "constraints_open=" <<<"$out"'

# migration: a pre-gate DB gains the columns losslessly
MDB="$TMP/pre-gate.db"
python3 - "$MDB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("""CREATE TABLE peer_facts (id INTEGER PRIMARY KEY, observer TEXT NOT NULL,
  observed TEXT NOT NULL, kind TEXT NOT NULL, fact TEXT NOT NULL, evidence TEXT,
  confidence REAL DEFAULT 0.7, valid_from TEXT NOT NULL, valid_to TEXT,
  supersedes INTEGER, dedup TEXT UNIQUE, created_at TEXT NOT NULL)""")
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,created_at)"
          " VALUES ('o','p','context','기존 사실','2026-07-01','2026-07-01')")
c.commit()
PY
NUNCHI_DB="$MDB" python3 "$NP" init >/dev/null
# shellcheck disable=SC2034  # cols is read via eval inside ok()
cols="$(python3 -c "import sqlite3;print([r[1] for r in sqlite3.connect('$MDB').execute('PRAGMA table_info(peer_facts)')])")"
ok "pre-gate DB gains source_rank/review in place" \
  'grep -q "source_rank" <<<"$cols" && grep -q "review" <<<"$cols"'
# shellcheck disable=SC2034  # mrows is read via eval inside ok()
mrows="$(python3 -c "import sqlite3;print(sqlite3.connect('$MDB').execute('SELECT COUNT(*) FROM peer_facts').fetchone()[0])")"
ok "pre-gate rows survive migration" '[ "$mrows" = 1 ]'

# ---- #1082: synthesis backend must be chosen by "can answer", not "exists" ---
# A codex/piri node ships the claude binary without credentials. Presence-only
# selection locked synthesis onto it and returned the login notice as an answer,
# while an authenticated codex sat unused on the same host.
synth_bin="$TMP/bin-synth"; mkdir -p "$synth_bin"
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
cat > "$synth_bin/codex" <<'EOF'
#!/usr/bin/env bash
echo "session log line"
echo "CODEX-ANSWER"
EOF
chmod +x "$synth_bin/claude" "$synth_bin/codex"
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "logged-out claude falls back to an authenticated codex" \
  'grep -q "CODEX-ANSWER" <<<"$out" && ! grep -q "Not logged in" <<<"$out"'
ok "codex fallback still takes the final block, not a session log line" \
  '! grep -q "session log line" <<<"$out"'

# A healthy claude must still win — the fallback must not reorder the default.
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "CLAUDE-ANSWER"
EOF
chmod +x "$synth_bin/claude"
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "a healthy claude is still preferred over codex" \
  'grep -q "CLAUDE-ANSWER" <<<"$out" && ! grep -q "CODEX-ANSWER" <<<"$out"'

# #2824 — the claude synthesis model comes from NUNCHI_SYNTH_CLAUDE_MODEL
# (default: the "haiku" alias); a value that is not a plain model token never
# reaches argv.
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
prev=""
for arg in "$@"; do
  [ "$prev" = "--model" ] && echo "CLAUDE-MODEL:$arg"
  prev="$arg"
done
EOF
chmod +x "$synth_bin/claude"
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "#2824 claude synthesis defaults to the haiku alias" 'grep -q "CLAUDE-MODEL:haiku" <<<"$out"'
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 NUNCHI_SYNTH_CLAUDE_MODEL=claude-haiku-5-5 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "#2824 NUNCHI_SYNTH_CLAUDE_MODEL pins the claude synthesis model" 'grep -q "CLAUDE-MODEL:claude-haiku-5-5" <<<"$out"'
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 NUNCHI_SYNTH_CLAUDE_MODEL="--dangerously-skip-permissions" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "#2824 a non-token model value falls back to the default" \
  'grep -q "CLAUDE-MODEL:haiku" <<<"$out" && ! grep -q "dangerously" <<<"$out"'
out="$(NUNCHI_SYNTH_CLAUDE_MODEL=claude-haiku-5-5 HOME="$TMP/home" python3 "$NP" synth-model 2>&1)"
ok "#2824 synth-model prints the configured model" '[ "$out" = "claude-haiku-5-5" ]'
out="$(NUNCHI_SYNTH_CLAUDE_MODEL="a b" HOME="$TMP/home" python3 "$NP" synth-model 2>&1)"
ok "#2824 synth-model prints the default for an invalid value" '[ "$out" = "haiku" ]'

# A non-zero exit is a distinct failure mode from a login notice.
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "boom"; exit 3
EOF
chmod +x "$synth_bin/claude"
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "a crashing backend also falls through to the next candidate" \
  'grep -q "CODEX-ANSWER" <<<"$out"'

# ---- piri (pi harness) as the last synthesis candidate (#gongyung fallback) --
# pi carries its own provider auth, so a node whose claude is quota-capped and
# whose codex auth is dead still has a working synthesis lane through pi. The
# flags must strip the harness to a bare one-shot call, and NUNCHI_PIRI=0 must
# be able to turn the candidate off entirely.
cat > "$synth_bin/pi" <<'EOF'
#!/usr/bin/env bash
# fail unless the sweep passed the harness-stripping flags
for arg in "$@"; do
  case "$arg" in
    --no-session|--no-tools|--no-extensions|--no-skills|--no-prompt-templates|--no-context-files) ;;
    -p) ;;
    *) printf 'PIRI-GOT:%s\n' "$arg" ;;
  esac
done
echo "PIRI-ANSWER"
EOF
chmod +x "$synth_bin/pi"
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
cat > "$synth_bin/codex" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
chmod +x "$synth_bin/claude" "$synth_bin/codex"
out="$(PATH="$synth_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "expired claude+codex fall through to a working piri" \
  'grep -q "PIRI-ANSWER" <<<"$out"'
ok "pi runs as a bare one-shot call (prompt reaches the model, no harness noise)" \
  'grep -q "PIRI-GOT:" <<<"$out" && grep -q "PIRI-ANSWER" <<<"$out"' 
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI_ARGS="--provider openai-codex --model gpt-5.6-sol" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "NUNCHI_PIRI_ARGS overrides reach the pi invocation" \
  'grep -q "PIRI-GOT:--provider" <<<"$out" && grep -q "PIRI-GOT:gpt-5.6-sol" <<<"$out"'
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "NUNCHI_PIRI=0 turns the candidate off" \
  '! grep -q "PIRI-ANSWER" <<<"$out" && grep -q "합성 백엔드 사용 불가" <<<"$out"'

# ordering: a healthy claude still outranks piri.
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "CLAUDE-ANSWER"
EOF
chmod +x "$synth_bin/claude"
out="$(PATH="$synth_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "a healthy claude still outranks piri" \
  'grep -q "CLAUDE-ANSWER" <<<"$out" && ! grep -q "PIRI-ANSWER" <<<"$out"'

# a crashing piri is named in the final notice instead of masking the outage.
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
cat > "$synth_bin/pi" <<'EOF'
#!/usr/bin/env bash
echo "pi boom"; exit 1
EOF
chmod +x "$synth_bin/claude" "$synth_bin/pi"
out="$(PATH="$synth_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "a crashing piri is named in the all-backends-failed notice" \
  'grep -q "claude:unavailable" <<<"$out" && grep -q "piri:exit-1" <<<"$out"'

# Repo probes: the fleet runs pi from a checkout — built dist (/opt/piri or
# ~/piri) or tsx-from-source. HOME-scoped fakes prove both resolutions wire
# into the same candidate without any real pi on PATH. The probe needs node;
# CI keeps it in /usr/local/bin, outside this suite's constrained PATH, so a
# wrapper pinned to the host's real node goes on PATH instead.
real_node="$(command -v node)"
printf '#!/usr/bin/env bash\nexec "%s" "$@"\n' "$real_node" > "$synth_bin/node"
chmod +x "$synth_bin/node"
rm -f "$synth_bin/pi"
mkdir -p "$TMP/home/piri/packages/coding-agent/dist"
printf 'console.log("PIRI-DIST-ANSWER")\n' > "$TMP/home/piri/packages/coding-agent/dist/cli.js"
out="$(PATH="$synth_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "a ~/piri built dist resolves the piri candidate" \
  'grep -q "PIRI-DIST-ANSWER" <<<"$out"'

rm -rf "$TMP/home/piri/packages/coding-agent/dist"
mkdir -p "$TMP/home/piri/node_modules/tsx/dist" "$TMP/home/piri/packages/coding-agent/src"
printf 'console.log("PIRI-TSX-ANSWER")\n' > "$TMP/home/piri/node_modules/tsx/dist/cli.mjs"
: > "$TMP/home/piri/packages/coding-agent/src/cli.ts"
printf '{}\n' > "$TMP/home/piri/tsconfig.json"
out="$(PATH="$synth_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "a tsx-from-source checkout resolves the piri candidate" \
  'grep -q "PIRI-TSX-ANSWER" <<<"$out"'
rm -rf "$TMP/home/piri"

# When every present backend is unusable, say so instead of passing a notice off
# as an answer — that masking is what corrupted the #827 parity sample.
cat > "$synth_bin/codex" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
chmod +x "$synth_bin/claude" "$synth_bin/codex"
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "all-unusable reports each backend and its reason" \
  'grep -q "합성 백엔드 사용 불가" <<<"$out" && grep -q "claude:unavailable" <<<"$out" && grep -q "codex:unavailable" <<<"$out"'

# #1210 - the provider's own quota text must also count as unusable, not as an
# answer: nosuk/gongyung graded a weekly-limit notice best-in-fabrication.
cat > "$synth_bin/claude" <<'STUBEOF'
#!/usr/bin/env bash
echo "(합성 백엔드 사용 불가: claude:exit-1) You've hit your weekly limit · resets 1am (UTC)"
STUBEOF
chmod +x "$synth_bin/claude"
out="$(PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "a weekly-limit quota text is unavailable, not an answer" \
  'grep -q "claude:unavailable" <<<"$out"'

# Cross-file constant check (#1072 precedent): the Python matcher and bench.sh's
# shell default must not drift — a pattern known to one and not the other
# reintroduces exactly the silent failure both exist to catch.
# shellcheck disable=SC2034  # py_re is read via eval inside ok()
py_re="$(python3 -c "
import sys; sys.path.insert(0, '$HERE')
from nunchi import SYNTH_UNAVAILABLE_RE
print(SYNTH_UNAVAILABLE_RE.pattern)")"
# shellcheck disable=SC2034  # sh_re is read via eval inside ok()
sh_re="$(sed -n 's/^INVALID_RE="\${NUNCHI_BENCH_INVALID_RE:-\(.*\)}"$/\1/p' "$HERE/bench.sh")"
ok "bench.sh and nunchi.py share one unavailable-backend pattern" \
  '[ -n "$sh_re" ] && [ "$py_re" = "$sh_re" ]'

# ---- #2531: the claude synthesis call runs isolated from the node harness ----
# Without isolation `claude -p` inherited CLAUDE.md, SessionStart injection, the
# output style, hooks and tools; the 2026-10-26 bench answers became full
# reports and every node's gate failed. The stub records its argv so the test
# pins the flags and that the prompt stays argv[2] (other stubs read "$2").
cat > "$synth_bin/claude" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$@" > "${ARGV_LOG:?}"
echo "ISOLATED-ANSWER"
EOF
chmod +x "$synth_bin/claude"
argv_log="$TMP/claude-argv.log"
out="$(ARGV_LOG="$argv_log" PATH="$synth_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "isolated claude synthesis still answers" 'grep -q "ISOLATED-ANSWER" <<<"$out"'
for flag in --safe-mode --strict-mcp-config --no-session-persistence; do
  ok "claude synthesis passes $flag (#2531)" 'grep -qxF -- "$flag" "$argv_log"'
done
ok "claude synthesis disables tools and MCP tools (#2531)" \
  'grep -A1 -xF -- "--tools" "$argv_log" | sed -n 2p | qgrep -x "" && grep -A1 -xF -- "--disallowedTools" "$argv_log" | sed -n 2p | qgrep -xF "mcp__*"'
ok "claude synthesis keeps the prompt directly after -p (#2531)" \
  '[ "$(sed -n 1p "$argv_log")" = "-p" ] && sed -n 2p "$argv_log" | qgrep "peer 메모리"'

# #2531 — the partial-gap wording must never read as a refusal to bench.sh, and
# the prompts must not tell the model to write '기록 없음' for an uncited clause.
# shellcheck disable=SC2034  # gap is read via eval inside ok()
gap="$(python3 -c "
import sys; sys.path.insert(0, '$HERE')
from nunchi import PARTIAL_GAP_PHRASE, NO_RECORD_RE
print('MATCH' if NO_RECORD_RE.search(PARTIAL_GAP_PHRASE) else PARTIAL_GAP_PHRASE)")"
ok "partial-gap phrase stays clear of NO_RECORD_RE (#2531)" '[ "$gap" = "근거에 포함되지 않음" ]'
# bench.sh reads the same phrase as a refusal when it is the conclusion line.
# shellcheck disable=SC2034  # gap_re is read via eval inside ok()
gap_re="$(sed -n 's/^PARTIAL_GAP_RE="\${NUNCHI_BENCH_PARTIAL_GAP_RE:-\(.*\)}"$/\1/p' "$HERE/bench.sh")"
ok "bench.sh PARTIAL_GAP_RE matches nunchi.py PARTIAL_GAP_PHRASE (#2531)" \
  '[ -n "$gap_re" ] && grep -qE "$gap_re" <<<"$gap"'
ok "dialectic prompt no longer maps an uncited clause to '기록 없음' (#2531)" \
  '! grep -qF "인용할 근거가 없으면 '"'"'기록 없음'"'"'" "$HERE/nunchi.py"'

# ---- #827 / TM-2339: synthesize reads evidence from stdin -------------------
# The bench Wiki layer needs a synthesis entry point that is NOT dialectic, so
# live recall behaviour stays put while the gate gains the layer TM-2029 made
# responsible for cross-node knowledge. It must reuse llm_synthesize so the
# #1082 backend-selection fix is not duplicated in a second place.
syn_bin="$TMP/bin-syn"; mkdir -p "$syn_bin"
cat > "$syn_bin/claude" <<'EOF'
#!/usr/bin/env bash
# Echo the prompt back so the test can assert the evidence reached the backend.
echo "SYN-OK:$(grep -c . <<<"$2")"
EOF
chmod +x "$syn_bin/claude"
out="$(printf 'pages/decisions/x.md — Termux는 chromadb 빌드 불가\n' \
  | PATH="$syn_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" synthesize "왜 peer_facts-only인가" 2>&1)"
ok "synthesize answers from stdin evidence via the shared backend" \
  'grep -q "SYN-OK" <<<"$out"'

out="$(printf '' | PATH="$syn_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" synthesize "질문" 2>&1)"
ok "synthesize with no evidence reports 기록 없음 without calling a backend" \
  '[ "$out" = "기록 없음" ]'

# dialectic must be untouched — this change is a measurement surface, and a
# session-path regression here would move live recall behaviour.
cat > "$syn_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "DIALECTIC-STUB"
EOF
chmod +x "$syn_bin/claude"
out="$(PATH="$syn_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "모델" 2>&1)"
ok "dialectic still synthesizes from peer facts, unchanged" \
  'grep -q "DIALECTIC-STUB" <<<"$out"'

# ---- #1263: silent fallback degradation must surface, not hide ------------
# nosuk/jingun/bangtong ran on codex for an unknown time because a working
# fallback looks identical to a healthy primary from the outside. Each
# llm_synthesize() call now appends to a small rolling status file; snapshot()
# and `backend-status` must turn "primary keeps losing to the fallback" into
# a visible warning instead of quiet, indefinite substitution.
#
# NUNCHI_DB is `export`-ed near the top of this file (line ~20) for the rest
# of the suite, so every call below pins its own NUNCHI_DB/NUNCHI_SNAPSHOT
# explicitly — relying on HOME-derived defaults here would silently read and
# write the shared suite-wide DB instead of this section's isolated one.
health_home="$TMP/home-backend-health"; mkdir -p "$health_home"
health_bin="$TMP/bin-health"; mkdir -p "$health_bin"
HDB="$health_home/.nunchi/facts.db"
HSNAP="$health_home/.nunchi/snapshot.md"
hdialectic() { NUNCHI_DB="$HDB" NUNCHI_SNAPSHOT="$HSNAP" PATH="$health_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$health_home" python3 "$NP" dialectic "모델" >/dev/null 2>&1; }
hstatus()    { NUNCHI_DB="$HDB" NUNCHI_SNAPSHOT="$HSNAP" PATH="$health_bin:/usr/bin:/bin" NUNCHI_PIRI=0 HOME="$health_home" python3 "$NP" backend-status 2>&1; }
hsnapshot()  { NUNCHI_DB="$HDB" NUNCHI_SNAPSHOT="$HSNAP" python3 "$NP" snapshot --limit 1; }

cat > "$health_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "CLAUDE-ANSWER"
EOF
cat > "$health_bin/codex" <<'EOF'
#!/usr/bin/env bash
echo "session log line"
echo "CODEX-ANSWER"
EOF
chmod +x "$health_bin/claude" "$health_bin/codex"

# One healthy call: primary (claude) wins, state stays ok, no warning line.
hdialectic
snap="$(hsnapshot)"
ok "snapshot stays clean while the primary backend is answering" \
  '! grep -q "합성 백엔드" <<<"$snap"'

# Take claude down: three straight calls fall to codex — #1263's exact pattern.
cat > "$health_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
chmod +x "$health_bin/claude"
for _ in 1 2 3; do hdialectic; done
out="$(hstatus)"
ok "backend-status reports degraded once the fallback carries most calls" \
  'grep -q "^state: degraded" <<<"$out"'
snap="$(hsnapshot)"
ok "snapshot surfaces the degraded-backend warning" \
  'grep -q "강등됨" <<<"$snap"'

# Both backends dead: state escalates to outage, distinct from degraded.
cat > "$health_bin/codex" <<'EOF'
#!/usr/bin/env bash
echo "Not logged in · Please run /login"
EOF
chmod +x "$health_bin/codex"
hdialectic
out="$(hstatus)"
ok "backend-status escalates to outage when every backend fails" \
  'grep -q "^state: outage" <<<"$out"'
# shellcheck disable=SC2034  # snap is read via eval inside ok()
snap="$(hsnapshot)"
ok "snapshot escalates its wording for a full backend outage" \
  'grep -q "전멸" <<<"$snap"'

# Recovery: enough healthy primary calls to flush the bad entries out of the
# rolling window (_BACKEND_DEGRADED_WINDOW=5) must clear the state — a single
# good call should not still read "degraded" off stale window entries.
cat > "$health_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "CLAUDE-ANSWER"
EOF
chmod +x "$health_bin/claude"
for _ in 1 2 3 4 5; do hdialectic; done
out="$(hstatus)"
ok "backend-status clears back to ok once the primary is healthy again" \
  'grep -q "^state: ok" <<<"$out"'

# #2496 — an aged history is `stale`, but the ⟳ recheck line is only for an
# aged *failure* (#2129). The weekly bench is usually the only caller and the
# cutoff is 24h, so an aged healthy history must not warn every session.
HHEALTH="$health_home/.nunchi/backend-health.json"
hwrite() {  # winners for 5 aged entries, primary is claude; "none" = no answer
  python3 - "$HHEALTH" "$@" <<'PY'
import json, sys
path, winners = sys.argv[1], sys.argv[2:]
hist = [{"ts": f"2000-01-01T00:0{i}:00+00:00", "primary": "claude",
         "winner": None if w == "none" else w, "attempts": None if w != "none" else "claude:exit-1"}
        for i, w in enumerate(winners)]
json.dump({"history": hist}, open(path, "w"))
PY
}
hwrite claude claude claude claude claude
out="$(hstatus)"; snap="$(hsnapshot)"
ok "aged healthy history still reads stale in backend-status (#2496)" \
  'grep -q "^state: stale" <<<"$out"'
ok "aged healthy history adds no recheck line to the snapshot (#2496)" \
  '! grep -q "합성 상태 재확인" <<<"$snap"'
hwrite claude claude claude claude codex
snap="$(hsnapshot)"
ok "aged fallback history keeps the recheck line (#2496)" \
  'grep -q "⟳ 합성 상태 재확인 필요" <<<"$snap"'
hwrite claude claude claude claude none
snap="$(hsnapshot)"
ok "aged outage history keeps the recheck line (#2496)" \
  'grep -q "⟳ 합성 상태 재확인 필요" <<<"$snap"'
hwrite codex codex codex claude claude
# shellcheck disable=SC2034  # snap is read via eval inside ok()
snap="$(hsnapshot)"
ok "aged degraded window keeps the recheck line even if the last call recovered (#2496)" \
  'grep -q "⟳ 합성 상태 재확인 필요" <<<"$snap"'
rm -f "$HHEALTH"

# Cross-file constant check, same precedent as SYNTH_UNAVAILABLE_RE (#1072):
# a no-record phrasing known to one file and not the other silently rescores
# retrieval quality — that is exactly how gwakga's q6 paraphrase was counted
# as a success.
# shellcheck disable=SC2034  # py_nr is read via eval inside ok()
py_nr="$(python3 -c "
import sys; sys.path.insert(0, '$HERE')
from nunchi import NO_RECORD_RE
print(NO_RECORD_RE.pattern)")"
# shellcheck disable=SC2034  # sh_nr is read via eval inside ok()
sh_nr="$(sed -n 's/^NO_RECORD_RE="\${NUNCHI_BENCH_NO_RECORD_RE:-\(.*\)}"$/\1/p' "$HERE/bench.sh")"
ok "bench.sh and nunchi.py share one no-record pattern" \
  '[ -n "$sh_nr" ] && [ "$py_nr" = "$sh_nr" ]'
ok "the no-record pattern covers the paraphrase that was scored as success" \
  'python3 -c "
import sys; sys.path.insert(0, \"$HERE\")
from nunchi import NO_RECORD_RE
import sys as s
s.exit(0 if NO_RECORD_RE.search(\"질문한 내용에 대한 근거 기록이 없습니다.\") else 1)"'

# ---- 4. G5: decision must carry a reason (#1264) --------------------------
# A decision without its why gets blindly re-litigated or blindly obeyed.
# G5 flags (never rejects) reasonless legacy decisions. New extractor payloads
# declare required-v1 and reject a decision before storage unless structured
# `because` is present; inline markers remain a compatibility path only.
payloadb() {  # payloadb <sid> <kind> <subject> <text> [because]
  if [ -n "${5:-}" ]; then
    printf '{"session_id":"%s","distilled_at":"2026-08-24T00:00:00+00:00","honcho":[{"kind":"%s","subject":"%s","text":"%s","because":"%s"}]}' "$1" "$2" "$3" "$4" "$5"
  else
    printf '{"session_id":"%s","distilled_at":"2026-08-24T00:00:00+00:00","honcho":[{"kind":"%s","subject":"%s","text":"%s"}]}' "$1" "$2" "$3" "$4"
  fi
}
# isolated observed peer so G3/G1 cannot interfere with the G5 assertions
out="$(CCC_NODE=nosuk payloadb sg5a decision node "노드 백업 정책을 주간 수동으로 확정" | CCC_NODE=nosuk python3 "$NP" ingest - 2>&1)"
ok "G5: reasonless decision still ingested (flag, never reject)" 'grep -q "ingested 1/1" <<<"$out"'
row="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT review FROM peer_facts WHERE fact LIKE '%백업 정책%'\").fetchone()[0])")"
ok "G5: reasonless decision flagged review=1" '[ "$row" = "1" ]'

CCC_NODE=nosuk payloadb sg5b decision node "측정 비용 때문에 백업 자동화를 보류했다" | CCC_NODE=nosuk python3 "$NP" ingest - >/dev/null
row="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT review FROM peer_facts WHERE fact LIKE '%백업 자동화%'\").fetchone()[0])")"
ok "G5: inline-reason decision not flagged" '[ "$row" = "0" ]'

CCC_NODE=nosuk payloadb sg5c decision node "로그 보관을 30일로 결정" "디스크 상한 80% 정책 때문" | CCC_NODE=nosuk python3 "$NP" ingest - >/dev/null
row="$(python3 -c "import sqlite3;print(*sqlite3.connect('$NUNCHI_DB').execute(\"SELECT review, because FROM peer_facts WHERE fact LIKE '%로그 보관%'\").fetchone())")"
ok "G5: structured because stored, not flagged" '[ "$row" = "0 디스크 상한 80% 정책 때문" ]'

out="$(printf '%s' '{"session_id":"sg5-live","distilled_at":"2026-08-25T00:00:00+00:00","decision_reason_contract":"required-v1","honcho":[{"kind":"decision","subject":"node","text":"위험 때문에 라이브 전환을 보류했다"},{"kind":"decision","subject":"node","text":"파일럿을 이틀 유지하기로 결정","because":"유입률 표본이 아직 둘뿐이기 때문"}]}' | CCC_NODE=nosuk python3 "$NP" ingest - 2>&1)"
# shellcheck disable=SC2034  # stored_inline is read via eval inside ok()
stored_inline="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT count(*) FROM peer_facts WHERE fact LIKE '%라이브 전환%'\").fetchone()[0])")"
ok "live reason contract rejects inline-only decision before storage" \
  'grep -q "ingested 1/2" <<<"$out" && grep -q "skipped_reasonless_decisions=1" <<<"$out" && [ "$stored_inline" = 0 ]'
row="$(python3 -c "import sqlite3;print(*sqlite3.connect('$NUNCHI_DB').execute(\"SELECT review, because FROM peer_facts WHERE fact LIKE '%파일럿을 이틀%'\").fetchone())")"
ok "live reason contract stores a structured reason without G5 review" \
  '[ "$row" = "0 유입률 표본이 아직 둘뿐이기 때문" ]'

out="$(python3 "$NP" recall "로그 보관" 2>&1)"
ok "recall prints the because rationale" 'grep -q "근거: 디스크 상한 80%" <<<"$out"'

# annotate — owner backfill for pre-G5 decisions; review stays owner-cleared
out="$(python3 "$NP" annotate 99999 --because "없는 id" 2>&1)"; rc=$?
ok "annotate rejects unknown fact id" '[ "$rc" != 0 ]'
fid="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute(\"SELECT id FROM peer_facts WHERE fact LIKE '%백업 정책%'\").fetchone()[0])")"
python3 "$NP" annotate "$fid" --because "자동화 실패 이력(2026-06) 때문" >/dev/null
row="$(python3 -c "import sqlite3;print(*sqlite3.connect('$NUNCHI_DB').execute(\"SELECT because, review FROM peer_facts WHERE id=$fid\").fetchone())")"
ok "annotate backfills because; review flag stays explicit-clear-only" \
  '[ "$row" = "자동화 실패 이력(2026-06) 때문 1" ]'

# dialectic evidence must carry the structured because so q7-class reason
# questions can be answered from peer facts instead of failing to wiki-only.
cat > "$syn_bin/claude" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" > "${DIALECTIC_PROMPT_CAPTURE:?}"
echo "STUB-OK"
EOF
chmod +x "$syn_bin/claude"
out="$(DIALECTIC_PROMPT_CAPTURE="$TMP/dcap" PATH="$syn_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" dialectic "로그 보관" 2>&1)"
ok "dialectic evidence carries the structured because" \
  'grep -q "근거: 디스크 상한 80% 정책 때문" "$TMP/dcap" && grep -q "STUB-OK" <<<"$out"'

# ---- 5. stdin decode hardening (#1264 follow-up) ----------------------------
# A byte-capped producer (head -c) can truncate stdin mid-multibyte. The bench
# measured a raw UnicodeDecodeError traceback leaking into the q9 wiki-lane
# report on 2026-08-24; stdin reads must decode tolerantly instead.
cat > "$syn_bin/claude" <<'EOF'
#!/usr/bin/env bash
echo "SYN-OK"
EOF
chmod +x "$syn_bin/claude"
out="$(python3 -c "
import sys
sys.stdout.buffer.write('질문 근거 텍스트 — 페이지 경로'.encode('utf-8')[:16])" \
  | PATH="$syn_bin:/usr/bin:/bin" HOME="$TMP/home" python3 "$NP" synthesize "질문" 2>&1)"
ok "synthesize survives truncated multibyte stdin (no traceback)" \
  '! grep -q "Traceback\|UnicodeDecodeError" <<<"$out"'
out="$(python3 -c "
import sys
sys.stdout.buffer.write('{\"session_id\":\"strunc\",\"honcho\":[{\"kind\":\"fact\",\"subject\":\"node\",\"text\":\"짤린 텍스트'.encode('utf-8'))" \
  | CCC_NODE=nosuk python3 "$NP" ingest - 2>&1)"; rc=$?
ok "ingest rejects truncated stdin cleanly (no traceback, nonzero exit)" \
  '[ "$rc" != 0 ] && ! grep -q "Traceback\|UnicodeDecodeError" <<<"$out"'

# ---- #1336: merge folds a duplicate into its survivor (no new text) --------
# Earlier sections already filled ids 1..N, so capture the freshly inserted pair.
read -r M_A M_B <<<"$(python3 - "$NUNCHI_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
a = c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,evidence,valid_from,created_at)"
              " VALUES('s1','user','fact','same fact A','ev-a','2026-08-30T00:00:00+00:00','2026-08-30T00:00:00+00:00')").lastrowid
b = c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,evidence,valid_from,created_at)"
              " VALUES('s1','user','fact','same fact B','ev-b','2026-08-30T01:00:00+00:00','2026-08-30T01:00:00+00:00')").lastrowid
c.commit()
print(a, b)
PY
)"
out="$(python3 "$NP" merge "$M_B" --into "$M_A" 2>&1)"; rc=$?
ok "#1336 merge closes the duplicate" '[ "$rc" = 0 ] && grep -q "merged into" <<<"$out"'
row="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute('SELECT valid_to IS NOT NULL FROM peer_facts WHERE id=$M_B').fetchone()[0])")"
# shellcheck disable=SC2034  # evdup is read via eval inside ok()
evdup="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute('SELECT evidence FROM peer_facts WHERE id=$M_B').fetchone()[0])")"
ok "#1336 dup row closed, history intact, merged-away marker kept" \
  '[ "$row" = 1 ] && [[ "$evdup" == *"ev-b"* ]] && [[ "$evdup" == *"merged-away:#$M_A"* ]]'
# shellcheck disable=SC2034  # row is read via eval inside ok()
row="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute('SELECT valid_to IS NOT NULL FROM peer_facts WHERE id=$M_A').fetchone()[0])")"
ok "#1336 survivor stays open" '[ "$row" = 0 ]'
# shellcheck disable=SC2034  # sur is read via eval inside ok()
sur="$(python3 -c "import sqlite3;print(sqlite3.connect('$NUNCHI_DB').execute('SELECT evidence FROM peer_facts WHERE id=$M_A').fetchone()[0])")"
ok "#1336 survivor evidence carries the merged marker" '[[ "$sur" == *"merged:#$M_B"* ]]'
out="$(python3 "$NP" merge "$M_B" --into "$M_A" 2>&1)"; rc=$?
ok "#1336 re-merge of a closed duplicate fails closed" '[ "$rc" != 0 ] && grep -q "already closed" <<<"$out"'
out="$(python3 "$NP" merge "$M_A" --into "$M_A" 2>&1)"; rc=$?
ok "#1336 self-merge rejected" '[ "$rc" != 0 ]'
out="$(python3 "$NP" merge 999999 --into "$M_A" 2>&1)"; rc=$?
ok "#1336 unknown fact rejected" '[ "$rc" != 0 ]'

# ---- N. NUNCHI_SYNTH_ORDER: per-node synthesis ordering (2026-09-01) -----
order_out="$(NUNCHI_SYNTH_ORDER="piri,claude,codex" python3 -c "
import sys; sys.path.insert(0, '$HERE')
import nunchi
cands = [('claude', ['claude']), ('codex', ['codex']), ('piri', ['piri'])]
print(' '.join(n for n, _ in nunchi._apply_synth_order(cands)))
")"
ok "NUNCHI_SYNTH_ORDER reorders candidates" '[ "$order_out" = "piri claude codex" ]'
order_out="$(python3 -c "
import sys; sys.path.insert(0, '$HERE')
import nunchi
cands = [('claude', ['claude']), ('codex', ['codex']), ('piri', ['piri'])]
print(' '.join(n for n, _ in nunchi._apply_synth_order(cands)))
")"
ok "unset NUNCHI_SYNTH_ORDER keeps default order" '[ "$order_out" = "claude codex piri" ]'
# shellcheck disable=SC2034  # order_out is read via eval inside ok()
order_out="$(NUNCHI_SYNTH_ORDER="ghost,p,PirI" python3 -c "
import sys; sys.path.insert(0, '$HERE')
import nunchi
cands = [('claude', ['claude']), ('codex', ['codex']), ('piri', ['piri'])]
print(' '.join(n for n, _ in nunchi._apply_synth_order(cands)))
")"
ok "unknown names ignored, match is case-insensitive" '[ "$order_out" = "piri claude codex" ]'

# ---- O. #1478 sqlite concurrency + atomic writes ---------------------------
# Every case pins its own NUNCHI_DB/NUNCHI_SNAPSHOT: the shared suite DB is
# left alone so earlier sections' state cannot leak into these assertions.
cc_home="$TMP/cc-home"; mkdir -p "$cc_home"
CDB="$cc_home/facts.db"; CSNAP="$cc_home/snapshot.md"
cc() { NUNCHI_DB="$CDB" NUNCHI_SNAPSHOT="$CSNAP" "$@"; }
payload c1 constraint user "CC-CONSTRAINT 잠금 중에도 스냅샷" | cc python3 "$NP" ingest - >/dev/null
jm="$(python3 -c "import sqlite3;print(sqlite3.connect('$CDB').execute('PRAGMA journal_mode').fetchone()[0])")"
ok "#1478 DB runs in WAL by default" '[ "$jm" = "wal" ]'
# hold_lock <db> <seconds>: BEGIN IMMEDIATE + a pending UPDATE, held open so
# any other writer sees "database is locked" until the holder exits. stdout/
# stderr go to /dev/null: a background child sharing the $(...) pipe would
# make the command substitution wait for the holder instead of the lock.
hold_lock() {
  python3 - "$1" "$2" <<'PY' >/dev/null 2>&1 &
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], timeout=5)
c.execute("BEGIN IMMEDIATE")
c.execute("UPDATE peer_facts SET confidence=confidence WHERE id=1")
time.sleep(float(sys.argv[2]))
c.commit()
PY
  echo $!
}
# (a) snapshot degrades to read-only while ingest-side lock is held: exit 0,
#     snapshot.md produced, one stderr line, no 10 s stall.
holder="$(hold_lock "$CDB" 4)"; sleep 0.5
rm -f "$CSNAP"
start_ns="$(date +%s%N)"
out="$(NUNCHI_SQLITE_SWEEP_TIMEOUT_MS=200 cc python3 "$NP" snapshot --limit 5 2>"$TMP/cc-snap.err")"; rc=$?
elapsed_ms=$(( ($(date +%s%N) - start_ns) / 1000000 ))
ok "#1478 snapshot exits 0 while another process holds the write lock" '[ "$rc" = 0 ]'
ok "#1478 snapshot.md produced under lock, non-empty, constraint present" \
  '[ -s "$CSNAP" ] && grep -q "CC-CONSTRAINT" "$CSNAP" && grep -q "CC-CONSTRAINT" <<<"$out"'
ok "#1478 sweep skip logged once to stderr" '[ "$(grep -c "observation sweep skipped" "$TMP/cc-snap.err")" = 1 ]'
ok "#1478 snapshot did not stall for the full busy timeout (${elapsed_ms}ms)" '[ "$elapsed_ms" -lt 3000 ]'
# assemble is the synchronous SessionStart path — same degradation contract.
out="$(NUNCHI_SQLITE_SWEEP_TIMEOUT_MS=200 cc python3 "$NP" assemble --budget 4096 --hint "" 2>/dev/null)"; rc=$?
ok "#1478 assemble exits 0 under lock and still emits the constraint" \
  '[ "$rc" = 0 ] && grep -q "CC-CONSTRAINT" <<<"$out"'
wait "$holder" 2>/dev/null
# busy timeout: a writer blocked by a short-lived holder waits and succeeds
# instead of dying with "database is locked" (the pre-#1478 failure mode).
holder="$(hold_lock "$CDB" 1)"; sleep 0.3
out="$(NUNCHI_SQLITE_TIMEOUT=5 payload c2 fact user "CC-AFTER-LOCK 대기 후 저장" | NUNCHI_SQLITE_TIMEOUT=5 cc python3 "$NP" ingest - 2>&1)"; rc=$?
wait "$holder" 2>/dev/null
ok "#1478 ingest waits out a short lock holder (busy timeout) and stores the fact" \
  '[ "$rc" = 0 ] && grep -q "ingested 1/1" <<<"$out"'
# (b) snapshot.md atomicity: temp file replaced, no leftovers, content == stdout.
out="$(cc python3 "$NP" snapshot --limit 5 2>/dev/null)"
# shellcheck disable=SC2034  # leftovers is read via eval inside ok()
leftovers="$(find "$cc_home" -name '*snapshot.md*' ! -name snapshot.md | wc -l)"
ok "#1478 snapshot.md written atomically: no temp leftovers, non-empty" \
  '[ "$leftovers" = 0 ] && [ -s "$CSNAP" ]'
ok "#1478 snapshot.md content equals printed snapshot (utf-8)" '[ "$(cat "$CSNAP")" = "$out" ]'
# WAL opt-out: NUNCHI_SQLITE_JOURNAL=delete reverts the DB on an uncontended open.
NUNCHI_SQLITE_JOURNAL=delete cc python3 "$NP" init >/dev/null
# shellcheck disable=SC2034  # jm is read via eval inside ok()
jm="$(python3 -c "import sqlite3;print(sqlite3.connect('$CDB').execute('PRAGMA journal_mode').fetchone()[0])")"
ok "#1478 NUNCHI_SQLITE_JOURNAL=delete opts out of WAL" '[ "$jm" = "delete" ]'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(NUNCHI_SQLITE_JOURNAL=delete cc python3 "$NP" snapshot --limit 5 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#1478 snapshot still works in rollback-journal mode" '[ "$rc" = 0 ] && grep -q "CC-CONSTRAINT" <<<"$out"'
# (c) the session-scope predicate is served by idx_observed (EXPLAIN QUERY PLAN).
# shellcheck disable=SC2034  # plan is read via eval inside ok()
plan="$(cc python3 - "$HERE" "$CDB" <<'PY'
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
import nunchi
c = sqlite3.connect(sys.argv[2])
for observed in ("session:abc", "yukson"):
    where, params = nunchi._scope_where(observed)
    rows = c.execute("EXPLAIN QUERY PLAN SELECT id FROM peer_facts WHERE " + where
                     + " AND valid_to IS NULL", params).fetchall()
    print(observed + ": " + " | ".join(r[3] for r in rows))
PY
)"
ok "#1478 session-scope predicate uses idx_observed (no full scan)" \
  'grep -q "^session:abc: .*idx_observed" <<<"$plan" && ! grep -q "^session:abc: .*SCAN peer_facts" <<<"$plan"'
ok "#1478 plain observed=? scope uses idx_observed" 'grep -q "^yukson: .*idx_observed" <<<"$plan"'
# (d) backend-health.json: concurrent appenders serialize on the flock sidecar
#     and the file is replaced atomically — no entry lost, no partial JSON.
bh="$cc_home/backend-health.json"; rm -f "$bh"
for i in 1 2 3 4 5 6 7 8; do
  NUNCHI_BACKEND_HEALTH="$bh" python3 - "$HERE" "$i" <<'PY' &
import sys; sys.path.insert(0, sys.argv[1])
import nunchi
nunchi._record_backend_outcome("claude", "codex" if int(sys.argv[2]) % 2 else "claude", None)
PY
done
wait
# shellcheck disable=SC2034  # bh_n is read via eval inside ok()
bh_n="$(python3 -c "import json;print(len(json.load(open('$bh', encoding='utf-8'))['history']))")"
# shellcheck disable=SC2034  # bh_left is read via eval inside ok()
bh_left="$(find "$cc_home" -name '*backend-health.json.*' ! -name 'backend-health.json.lock' | wc -l)"
ok "#1478 8 concurrent health appends all land (flock RMW)" '[ "$bh_n" = 8 ]'
ok "#1478 health file replaced atomically: no temp leftovers" '[ "$bh_left" = 0 ]'

# --- #2222 constraints-triage: fold cross-session near-duplicates, retire
# phase-scoped rules; dry-run by default, reversible, never DELETE.
TRI_DB="$TMP/triage.db"
NUNCHI_DB="$TRI_DB" python3 "$NP" init >/dev/null 2>&1
python3 - "$TRI_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
old, new = "2026-08-10T00:00:00+00:00", "2099-01-01T00:00:00+00:00"
rows = [
    # 1-3: one rule re-extracted by three sessions (particle drift); 3 is rank 3 -> survivor
    (1, "session:a", "H2 구현 시 create()는 무인자 — H1 코드 복사 금지", old, 1),
    (2, "session:b", "H2 구현 시 create()은 무인자, H1 코드를 복사 금지", old, 2),
    (3, "session:c", "H2 구현 시 create()는 무인자이며 H1 코드 복사 금지", old, 3),
    # 4-5: same template, different PRs -> #1890 guard keeps them apart
    (4, "session:d", "PR #1941 머지는 교차계정 신선 승인 필수", new, 2),
    (5, "session:e", "PR #1942 머지는 교차계정 신선 승인 필수", new, 2),
    # 6: phase-scoped (§), old, rank 1 -> retire candidate
    (6, "session:f", "§2.5 타깃은 level-trigger 구조여야 함", old, 1),
    # 7: phase-scoped but user-stated -> kept unless --include-user-stated
    (7, "owner-peer", "#1504 W11 검토자는 W1~W10 미참여자만", old, 3),
    # 8: anchored but young -> kept
    (8, "session:g", "#2222 적용은 노드 1대 먼저", new, 1),
    # 9: durable, no anchor -> kept
    (9, "node-a", "토큰 값은 위키에 기록 금지 — 위치만 기록", old, 2),
]
for fid, obs, fact, at, rank in rows:
    c.execute("INSERT INTO peer_facts(id,observer,observed,kind,fact,evidence,valid_from,dedup,created_at,"
              "source_rank,mutability) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (fid, "family-assistant", obs, "constraint", fact, f"distill:{obs}", at, f"d{fid}", at, rank, "static"))
c.commit()
PY
tri_open() { python3 -c "import sqlite3;print(sqlite3.connect('$TRI_DB').execute(\"SELECT GROUP_CONCAT(id) FROM (SELECT id FROM peer_facts WHERE valid_to IS NULL AND kind='constraint' ORDER BY id)\").fetchone()[0])"; }
out="$(NUNCHI_DB="$TRI_DB" python3 "$NP" constraints-triage 2>&1)"; rc=$?
ok "#2222 triage dry-run reports fold/retire counts" '[ "$rc" = 0 ] && grep -q "open=9 clusters=1 fold=2 retire=1 open_after=6" <<<"$out"'
ok "#2222 dry-run changes nothing" '[ "$(tri_open)" = "1,2,3,4,5,6,7,8,9" ]'
ok "#2222 rank-3 row survives its cluster (G2)" 'grep -q "fold #1 -> #3" <<<"$out" && grep -q "fold #2 -> #3" <<<"$out"'
ok "#2222 different PR numbers never fold (#1890 guard)" '! grep -qE "fold #(4|5) " <<<"$out"'
ok "#2222 user-stated phase rule kept by default" '! grep -q "retire #7 " <<<"$out" && grep -q "retire #6 rank=1 \[§2.5\]" <<<"$out"'
ok "#2222 young anchored rule not retired" '! grep -q "retire #8 " <<<"$out"'
out="$(NUNCHI_DB="$TRI_DB" python3 "$NP" constraints-triage --include-user-stated --json 2>&1)"
ok "#2222 --include-user-stated adds the rank-3 phase rule" 'grep -q "\"retire\": 2" <<<"$out" && grep -q "\"3\": 1" <<<"$out"'
out="$(NUNCHI_DB="$TRI_DB" python3 "$NP" constraints-triage --threshold 2 2>&1)"; rc=$?
ok "#2222 out-of-range threshold rejected" '[ "$rc" != 0 ] && grep -q "threshold" <<<"$out"'
# shellcheck disable=SC2034  # before_rows is read via eval inside ok()
before_rows="$(python3 -c "import sqlite3;print(sqlite3.connect('$TRI_DB').execute('SELECT COUNT(*) FROM peer_facts').fetchone()[0])")"
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(NUNCHI_DB="$TRI_DB" python3 "$NP" constraints-triage --apply 2>&1)"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#2222 apply closes folded + retired rows" '[ "$rc" = 0 ] && [ "$(tri_open)" = "3,4,5,7,8,9" ] && grep -q "open constraints now 6" <<<"$out"'
# shellcheck disable=SC2034  # after_rows is read via eval inside ok()
after_rows="$(python3 -c "import sqlite3;print(sqlite3.connect('$TRI_DB').execute('SELECT COUNT(*) FROM peer_facts').fetchone()[0])")"
ok "#2222 apply never deletes rows" '[ "$before_rows" = "$after_rows" ]'
# shellcheck disable=SC2034  # lineage is read via eval inside ok()
lineage="$(python3 -c "import sqlite3;c=sqlite3.connect('$TRI_DB');print(c.execute('SELECT evidence FROM peer_facts WHERE id=3').fetchone()[0], '|', c.execute('SELECT evidence FROM peer_facts WHERE id=1').fetchone()[0], '|', c.execute('SELECT because FROM peer_facts WHERE id=6').fetchone()[0])")"
ok "#2222 lineage: merge markers on both sides, retire reason in because" \
  'grep -q "merged:#1" <<<"$lineage" && grep -q "merged:#2" <<<"$lineage" && grep -q "merged-away:#3" <<<"$lineage" && grep -q "phase-scoped: §2.5" <<<"$lineage"'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(NUNCHI_DB="$TRI_DB" python3 "$NP" constraints-triage --apply 2>&1)"
ok "#2222 second apply is a no-op" 'grep -q "fold=0 retire=0 open_after=6" <<<"$out" && [ "$(tri_open)" = "3,4,5,7,8,9" ]'

# #3285: a number with a particle attached reaches the same fold guard (1-2)
# and is a phase anchor (3).
TRIP_DB="$TMP/triage-particle.db"
NUNCHI_DB="$TRIP_DB" python3 "$NP" init >/dev/null 2>&1
python3 - "$TRIP_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
old, new = "2026-08-10T00:00:00+00:00", "2099-01-01T00:00:00+00:00"
rows = [
    (1, "session:a", "#6101에 대한 머지는 교차계정 신선 승인 필수", new, 2),
    (2, "session:b", "#6102에 대한 머지는 교차계정 신선 승인 필수", new, 2),
    (3, "session:c", "#6103의 검토자는 앞 단계 미참여자만 맡는다", old, 1),
]
for fid, obs, fact, at, rank in rows:
    c.execute("INSERT INTO peer_facts(id,observer,observed,kind,fact,evidence,valid_from,dedup,created_at,"
              "source_rank,mutability) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (fid, "family-assistant", obs, "constraint", fact, f"distill:{obs}", at, f"p{fid}", at, rank, "static"))
c.commit()
PY
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(NUNCHI_DB="$TRIP_DB" python3 "$NP" constraints-triage 2>&1)"
ok "#3285 triage never folds different numbers with a particle attached" \
  'grep -q "open=3 clusters=0 fold=0 " <<<"$out"'
ok "#3285 triage anchors a phase rule on a number with a particle attached" \
  'grep -q "retire #3 rank=1 \[#6103\]" <<<"$out"'

# --- #2221 Tier C g5-legacy-close: deterministic, LLM-free cleanup of the
# 2026-08 legacy G5 backlog; retag log-shaped rows, policy reason for the rest.
G5_DB="$TMP/g5legacy.db"
NUNCHI_DB="$G5_DB" python3 "$NP" init >/dev/null 2>&1
python3 - "$G5_DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
aug, sep = "2026-08-20T03:00:00+00:00", "2026-09-15T03:00:00+00:00"
refs = '[{"type":"session","ref":"s-new"}]'
rows = [
    # id, observer, kind, fact, evidence, created, rank, review, because, refs, valid_to
    (1, "family-assistant", "decision", "캐시 계층은 SQLite 단일 파일로 간다", "distill:s1", aug, 1, 1, None, None, None),
    (2, "family-assistant", "decision", "H2 구현을 작업 노드에 인계 — 작업지시서 작성 완료", "distill:s1", aug, 2, 0, None, None, None),
    (3, "family-assistant", "decision", "배포는 주말에만 한다", "distill:s2", aug, 3, 1, None, None, None),
    (4, "family-assistant", "decision", "로그 보존 기간은 30일로 둔다", "distill:s-new", sep, 1, 1, None, refs, None),
    (5, "family-assistant", "decision", "큐 백엔드는 SQLite로 둔다", "distill:s3", aug, 1, 0, "cost", None, None),
    (6, "family-assistant", "decision", "비용 때문에 캐시 TTL을 줄인다", "distill:s3", aug, 1, 0, None, None, None),
    (7, "family-assistant", "decision", "PR #12는 squash로 하기로 결정 — 머지 완료", "auto:update:s4", aug, 2, 1, None, None, None),
    (8, "family-assistant", "decision", "임시 디렉터리는 /tmp에 둔다", "distill:s4", aug, 1, 1, None, None, "2026-08-30T00:00:00+00:00"),
    (9, "family-assistant", "decision", "모니터링은 주 1회 본다", "manual:supersede", aug, 1, 0, None, None, None),
    (10, "family-assistant", "constraint", "토큰 값은 위키에 기록 금지", "distill:s5", aug, 1, 0, None, None, None),
]
for r in rows:
    c.execute("INSERT INTO peer_facts(id,observer,observed,kind,fact,evidence,valid_from,dedup,created_at,"
              "source_rank,review,because,source_refs,valid_to,mutability) VALUES"
              " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (r[0], r[1], "session:x", r[2], r[3], r[4], r[5], f"g{r[0]}", r[5], r[6], r[7], r[8], r[9], r[10],
               "static"))
c.commit()
PY
g5_dump() { python3 -c "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);print('\n'.join(repr(r) for r in c.execute('SELECT id,kind,fact,because,review,valid_to,mutability,evidence,source_rank FROM peer_facts WHERE id IN ('+sys.argv[2]+') ORDER BY id')))" "$G5_DB" "$1"; }
# shellcheck disable=SC2034  # read via eval inside ok()
g5_all_before="$(g5_dump 1,2,3,4,5,6,7,8,9,10)"
out="$(NUNCHI_DB="$G5_DB" python3 "$NP" g5-legacy-close 2>&1)"; rc=$?
ok "#2221 dry-run reports per-action counts" \
  '[ "$rc" = 0 ] && grep -q "g5_open=6 retag=1 close=2 kept_user_stated=1 kept_not_legacy=2" <<<"$out"'
ok "#2221 dry-run reports per-rank and queue counts" \
  "grep -qF \"retag_by_rank={'1': 0, '2': 1}, close_by_rank={'1': 1, '2': 1}, review_flagged retag=0 close=2\" <<<\"\$out\""
ok "#2221 dry-run samples ids with truncated text" \
  'grep -q "retag #2 rank=2 -> task-progress: H2 구현을" <<<"$out" && grep -q "close #1 rank=1:" <<<"$out" && grep -q "close #7 rank=2:" <<<"$out"'
ok "#2221 decision verb vetoes the retag (#7 closes instead)" '! grep -q "retag #7 " <<<"$out"'
ok "#2221 dry-run changes nothing" '[ "$(g5_dump 1,2,3,4,5,6,7,8,9,10)" = "$g5_all_before" ]'
ok "#2221 dry-run creates no ledger" \
  '[ "$(python3 -c "import sqlite3,sys;print(sqlite3.connect(sys.argv[1]).execute(\"SELECT COUNT(*) FROM sqlite_master WHERE name=\x27g5_legacy_close\x27\").fetchone()[0])" "$G5_DB")" = 0 ]'
out="$(NUNCHI_DB="$G5_DB" python3 "$NP" g5-legacy-close --close-only --json --sample 1 2>&1)"
ok "#2221 --close-only folds the log row into the policy close" \
  'grep -q "\"retag\": 0" <<<"$out" && grep -q "\"close\": 3" <<<"$out" && [ "$(grep -c "\"id\":" <<<"$out")" = 1 ]'
out="$(NUNCHI_DB="$G5_DB" python3 "$NP" g5-legacy-close --close-only --retag-only 2>&1)"; rc=$?
ok "#2221 --close-only/--retag-only are exclusive" '[ "$rc" != 0 ] && grep -q "exclusive" <<<"$out"'
# shellcheck disable=SC2034  # read via eval inside ok()
g5_untouched_before="$(g5_dump 3,4,5,6,8,9,10)"
# shellcheck disable=SC2034  # read via eval inside ok()
g5_rows_before="$(python3 -c "import sqlite3,sys;print(sqlite3.connect(sys.argv[1]).execute('SELECT COUNT(*) FROM peer_facts').fetchone()[0])" "$G5_DB")"
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(NUNCHI_DB="$G5_DB" python3 "$NP" g5-legacy-close --apply 2>&1)"
# shellcheck disable=SC2034  # read via eval inside ok()
rc=$?
ok "#2221 apply reports changes and the remaining G5 count" \
  '[ "$rc" = 0 ] && grep -q "applied: retagged 1, closed 2; G5 open decisions now 3" <<<"$out"'
g5_q() { python3 -c "import sqlite3,sys;r=sqlite3.connect(sys.argv[1]).execute(sys.argv[2]).fetchone();print('|'.join(str(x) for x in r))" "$G5_DB" "$1"; }
ok "#2221 legacy reasonless decision closed with the policy reason, review flag kept" \
  '[ "$(g5_q "SELECT kind,because,review,valid_to FROM peer_facts WHERE id=1")" = "decision|legacy backfill 2026-08: original reasoning not recoverable (no transcript); closed by #2221 Tier C|1|None" ]'
ok "#2221 log-shaped row retagged to task-progress (mutability recalculated)" \
  '[ "$(g5_q "SELECT kind,mutability,because,valid_to FROM peer_facts WHERE id=2")" = "task-progress|volatile|None|None" ]'
ok "#2221 vetoed log row gets the policy reason" \
  '[ "$(g5_q "SELECT kind,because IS NOT NULL FROM peer_facts WHERE id=7")" = "decision|1" ]'
ok "#2221 user-stated / non-legacy / reasoned / closed / manual / constraint rows untouched" \
  '[ "$(g5_dump 3,4,5,6,8,9,10)" = "$g5_untouched_before" ]'
ok "#2221 apply never deletes or closes rows" \
  '[ "$(g5_q "SELECT COUNT(*) FROM peer_facts")" = "$g5_rows_before" ] && [ "$(g5_q "SELECT COUNT(*) FROM peer_facts WHERE id IN (1,2,7) AND valid_to IS NOT NULL")" = 0 ]'
ok "#2221 ledger records each change" \
  '[ "$(g5_q "SELECT GROUP_CONCAT(fact_id||\":\"||action||\":\"||new_kind||\":\"||source_rank||\":\"||review, \",\") FROM (SELECT * FROM g5_legacy_close ORDER BY fact_id)")" = "1:policy-close:decision:1:1,2:retag:task-progress:2:0,7:policy-close:decision:2:1" ]'
# shellcheck disable=SC2034  # read via eval inside ok()
g5_after_first="$(g5_dump 1,2,3,4,5,6,7,8,9,10)"
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(NUNCHI_DB="$G5_DB" python3 "$NP" g5-legacy-close --apply 2>&1)"
ok "#2221 second apply is a no-op" \
  'grep -q "g5_open=3 retag=0 close=0 kept_user_stated=1 kept_not_legacy=2" <<<"$out" && [ "$(g5_dump 1,2,3,4,5,6,7,8,9,10)" = "$g5_after_first" ] && [ "$(g5_q "SELECT COUNT(*) FROM g5_legacy_close")" = 3 ]'

# ---- #2739: a re-fed conversation item never closes anything -----------------
# The dedup check used to run only for tagged machine feeds (#2186 P1-a), so a
# conversation item that was already stored still ran G1/B2 first: the close
# was committed, the INSERT failed on the dedup UNIQUE, and an open fact
# disappeared with no successor row. ingest-cron re-feeds a payload on every
# tick until one run exits 0, so one stuck payload closed a fact per tick.
RDB="$TMP/nunchi-home/refeed.db"
rq() { python3 -c "
import sqlite3, sys
print(sqlite3.connect('$RDB').execute(sys.argv[1]).fetchall())" "$1"; }
rin() { NUNCHI_DB="$RDB" python3 "$NP" ingest - 2>&1; }
# B2: fact -> correction (closes it) -> a newer overlapping fact -> same correction again
gpayload r1 fact user "배포 채널은 알파 릴리스 채널 이다" | rin >/dev/null
gpayload r2 correction user "배포 채널은 알파 아니라 베타 릴리스 채널 이다" | rin >/dev/null
gpayload r3 fact user "배포 채널은 베타 릴리스 채널 이다 확정" | rin >/dev/null
ok "#2739 setup: the correction closed exactly the fact it replaced" \
  '[ "$(rq "SELECT COUNT(*) FROM peer_facts WHERE valid_to IS NOT NULL" | tr -dc 0-9)" = 1 ]'
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(gpayload r2 correction user "배포 채널은 알파 아니라 베타 릴리스 채널 이다" | rin)"
ok "#2739 re-fed correction stores nothing" 'grep -q "ingested 0/1" <<<"$out"'
ok "#2739 re-fed correction closes nothing (B2)" \
  '[ "$(rq "SELECT COUNT(*) FROM peer_facts WHERE valid_to IS NOT NULL" | tr -dc 0-9)" = 1 ]'
ok "#2739 the stored correction and the newer fact stay open" \
  '[ "$(rq "SELECT COUNT(*) FROM peer_facts WHERE valid_to IS NULL AND (kind = \"correction\" OR fact LIKE \"%확정\")" | tr -dc 0-9)" = 2 ]'
# a third and fourth feed of the same payload (the cron retry loop) stay no-ops
gpayload r2 correction user "배포 채널은 알파 아니라 베타 릴리스 채널 이다" | rin >/dev/null
gpayload r2 correction user "배포 채널은 알파 아니라 베타 릴리스 채널 이다" | rin >/dev/null
ok "#2739 repeated retries never drain the open set" \
  '[ "$(rq "SELECT COUNT(*) FROM peer_facts WHERE valid_to IS NULL" | tr -dc 0-9)" = 2 ]'
# G1: in-flight -> completion (closes it) -> a NEW in-flight fact -> same completion again
gpayload r4 context session "PR #31 리뷰 진행 중, CI 대기" | rin >/dev/null
gpayload r4 observation session "PR #31 머지 완료" | rin >/dev/null
gpayload r5 context session "PR #31 후속 배포 진행 중, CI 대기" | rin >/dev/null
# shellcheck disable=SC2034  # read via eval inside ok()
out="$(gpayload r4 observation session "PR #31 머지 완료" | rin)"
ok "#2739 re-fed completion stores nothing" 'grep -q "ingested 0/1" <<<"$out"'
ok "#2739 re-fed completion does not close the newer in-flight fact (G1)" \
  'rq "SELECT valid_to IS NULL FROM peer_facts WHERE fact LIKE \"%후속 배포 진행 중%\"" | qgrep "(1,)"'
# one payload carrying the same item twice: the second copy is a no-op too
python3 - <<'PY' | rin >/dev/null
import json
it = {"kind": "correction", "subject": "user", "text": "기본 브랜치는 master 아니라 main 이다"}
print(json.dumps({"session_id": "r6", "distilled_at": "2026-08-03T00:00:00+00:00",
                  "honcho": [{"kind": "fact", "subject": "user", "text": "기본 브랜치는 master 이다"}, it, it]},
                 ensure_ascii=False))
PY
ok "#2739 a duplicate inside one payload closes only the intended fact" \
  'rq "SELECT valid_to IS NULL FROM peer_facts WHERE fact LIKE \"%master 아니라 main%\"" | qgrep "(1,)" && rq "SELECT valid_to IS NOT NULL FROM peer_facts WHERE fact = \"기본 브랜치는 master 이다\"" | qgrep "(1,)"'

# ---- #2739: B2 rank/kind guard --------------------------------------------
# _auto_supersede had no G2 guard (G1 always had one): an inferred (rank 1)
# correction closed a verified user statement (rank 3) or a constraint by
# token overlap alone. A protected best match now blocks the close outright
# instead of redirecting it to the runner-up.
BDB="$TMP/nunchi-home/b2guard.db"
bq() { python3 -c "
import sqlite3, sys
print(sqlite3.connect('$BDB').execute(sys.argv[1]).fetchall())" "$1"; }
bin() { NUNCHI_DB="$BDB" python3 "$NP" ingest - 2>&1; }
BTR="$TMP/b2guard-transcript.jsonl"
printf '{"type":"user","message":{"content":"배포 채널은 알파 릴리스 채널 이다 그리고 로그 보존은 삼십일 보존 정책 이다"}}\n' > "$BTR"
gpayload b1 preference user "배포 채널은 알파 릴리스 채널 이다" user-stated "배포 채널은 알파 릴리스 채널 이다" "$BTR" | bin >/dev/null
ok "#2739 B2 setup: the user statement is verified rank 3" \
  'bq "SELECT source_rank FROM peer_facts WHERE fact = \"배포 채널은 알파 릴리스 채널 이다\"" | qgrep "(3,)"'
# a rank-1 runner-up that also clears the 0.5 overlap bar (4 of the 8
# correction tokens; the user statement shares 6)
gpayload b1 context user "배포 채널은 알파 릴리스 운영 노트" | bin >/dev/null
gpayload b2 correction user "배포 채널은 알파 아니라 베타 릴리스 채널 이다" | bin >/dev/null
ok "#2739 B2 an inferred correction cannot close a user-stated fact" \
  'bq "SELECT valid_to IS NULL FROM peer_facts WHERE fact = \"배포 채널은 알파 릴리스 채널 이다\"" | qgrep "(1,)"'
ok "#2739 B2 a protected best match blocks the close (runner-up stays open, no supersedes link)" \
  'bq "SELECT valid_to IS NULL FROM peer_facts WHERE fact = \"배포 채널은 알파 릴리스 운영 노트\"" | qgrep "(1,)" && bq "SELECT supersedes IS NULL, evidence FROM peer_facts WHERE kind = \"correction\"" | qgrep "(1, .distill:b2.)"'
gpayload b3 constraint user "로그 보존 기간 변경 시 사전 승인 필수" | bin >/dev/null
gpayload b4 correction user "로그 보존 기간 변경 시 사전 승인 필수 아님" | bin >/dev/null
ok "#2739 B2 a correction never closes a constraint" \
  'bq "SELECT valid_to IS NULL FROM peer_facts WHERE kind = \"constraint\"" | qgrep "(1,)"'
# not over-blocked: equal rank (user-stated vs user-stated) and lower-rank
# targets still close exactly like before
gpayload b5 preference user "로그 보존은 삼십일 보존 정책 이다" user-stated "로그 보존은 삼십일 보존 정책 이다" "$BTR" | bin >/dev/null
printf '{"type":"user","message":{"content":"로그 보존은 삼십일 아니라 구십일 보존 정책 이다"}}\n' > "$TMP/b2guard-tr2.jsonl"
gpayload b6 correction user "로그 보존은 삼십일 아니라 구십일 보존 정책 이다" user-stated "로그 보존은 삼십일 아니라 구십일 보존 정책 이다" "$TMP/b2guard-tr2.jsonl" | bin >/dev/null
ok "#2739 B2 an equal-rank (user-stated) correction still closes a user-stated fact" \
  'bq "SELECT valid_to IS NOT NULL FROM peer_facts WHERE fact = \"로그 보존은 삼십일 보존 정책 이다\"" | qgrep "(1,)"'
gpayload b7 fact user "알림 채널은 메일 채널 이다" | bin >/dev/null
gpayload b8 correction user "알림 채널은 메일 아니라 메신저 채널 이다" | bin >/dev/null
ok "#2739 B2 an inferred correction still closes an inferred fact" \
  'bq "SELECT valid_to IS NOT NULL FROM peer_facts WHERE fact = \"알림 채널은 메일 채널 이다\"" | qgrep "(1,)"'

# ---- #2739: snapshot() constraint block is budget-bounded -----------------
# snapshot wrote every open constraint ahead of the facts with no bound (the
# #2216 budget only reached `assemble`): one node's snapshot.md was ~119 KB
# with 503 open constraints, so the byte-capped readers (sessionstart
# `head -c 3000` fallback, codex-loader 3,072 B) never saw a fact.
SDB="$TMP/nunchi-home/snapbudget.db"
SSNAP="$TMP/nunchi-home/snapbudget.md"
NUNCHI_DB="$SDB" python3 "$NP" init >/dev/null 2>&1
python3 - "$SDB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
ins = ("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,"
       "source_rank,review,mutability) VALUES(?,?,?,?,?,?,?,?,?,?)")
for i in range(400):  # distinct issue numbers: never folded (#1890 guard)
    c.execute(ins, ("family-assistant", "node-a", "constraint",
                    f"#{5000 + i} 작업 전에는 반드시 담당자 승인과 변경 기록 확인 절차를 거친다 RULE-{i:04d}",
                    "2026-08-07", f"snapcons-{i}", "2026-08-07T00:00:00+00:00", 1, 0, "static"))
c.execute(ins, ("family-assistant", "node-a", "context", "SNAP-FACT-2739 사실 줄은 제약 뒤에 남는다",
                "2026-08-07", "snapfact", "2026-08-07T00:00:00+00:00", 1, 0, "static"))
c.commit()
PY
# shellcheck disable=SC2034  # read via eval inside ok()
snapb="$(NUNCHI_DB="$SDB" NUNCHI_SNAPSHOT="$SSNAP" python3 "$NP" snapshot --limit 25 2>&1)"
ok "#2739 snapshot constraint lines stay inside the 12000 B constraint budget" \
  '[ "$(grep "^- \[제약/" <<<"$snapb" | wc -c)" -le 12000 ] && [ "$(wc -c < "$SSNAP")" -lt 16000 ]'
ok "#2739 snapshot counts the omitted constraints in a tail line" \
  'grep -qE "^- \[제약\] [0-9]+건 생략\(예산 12000B, 열린 제약 400건\) — 전체: nunchi.py constraints$" "$SSNAP"'
ok "#2739 snapshot keeps the newest constraints and drops the oldest" \
  'grep -q "RULE-0399" "$SSNAP" && ! grep -q "RULE-0000" "$SSNAP"'
ok "#2739 snapshot still carries the fact block after the bounded constraints" \
  'grep -q "SNAP-FACT-2739" "$SSNAP"'
cp "$SSNAP" "$SSNAP.first"
NUNCHI_DB="$SDB" NUNCHI_SNAPSHOT="$SSNAP" python3 "$NP" snapshot --limit 25 >/dev/null 2>&1
ok "#2739 snapshot output is deterministic across runs" 'cmp -s "$SSNAP" "$SSNAP.first"'
CCC_NUNCHI_CONSTRAINT_BUDGET=0 NUNCHI_DB="$SDB" NUNCHI_SNAPSHOT="$SSNAP" python3 "$NP" snapshot --limit 25 >/dev/null 2>&1
ok "#2739 CCC_NUNCHI_CONSTRAINT_BUDGET=0 keeps the legacy unbounded snapshot" \
  '[ "$(grep -c "^- \[제약/" "$SSNAP")" = 400 ] && ! grep -q "건 생략" "$SSNAP"'

# ---- #2759: optional task-progress TTL (default OFF) ------------------------
# Private DB per case group (same convention as the #1478 block above). Rows
# are inserted directly so created_at can be put in the past.
tp_home="$TMP/tp-home"; mkdir -p "$tp_home"
TPDB="$tp_home/facts.db"; TPSNAP="$tp_home/snapshot.md"
tp() { NUNCHI_DB="$TPDB" NUNCHI_SNAPSHOT="$TPSNAP" "$@"; }
tpq() { python3 -c "import sqlite3,sys;print(sqlite3.connect(sys.argv[1]).execute(sys.argv[2]).fetchone()[0])" "$TPDB" "$1"; }
tp_open() { tpq "SELECT COUNT(*) FROM peer_facts WHERE fact='$1' AND valid_to IS NULL"; }
tp_row() {  # tp_row <fact> <kind> <created_at> <source_rank> <review>
  python3 - "$TPDB" "$@" <<'PY'
import sqlite3, sys
db, fact, kind, created, rank, review = sys.argv[1:7]
c = sqlite3.connect(db)
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review)"
          " VALUES('family-assistant','peer-a',?,?,?,?,?,?,?)",
          (kind, fact, created, "tp-" + fact, created, int(rank), int(review)))
c.commit()
PY
}
tp python3 "$NP" init >/dev/null 2>&1
young="$(python3 -c "from datetime import datetime,timezone;print(datetime.now(timezone.utc).isoformat(timespec='seconds'))")"
tp_row TP-OLD-INFERRED task-progress 2020-01-01T00:00:00+00:00 1 0
tp_row TP-OLD-MEASURED task-progress 2020-01-01T00:00:00+00:00 2 0
tp_row TP-OLD-USER     task-progress 2020-01-01T00:00:00+00:00 3 0
tp_row TP-OLD-REVIEW   task-progress 2020-01-01T00:00:00+00:00 1 1
tp_row TP-YOUNG        task-progress "$young" 1 0
tp_row TP-OLD-DECISION decision      2020-01-01T00:00:00+00:00 1 0
# default OFF: unset, 0, negative, unparsable and non-finite all mean no sweep
tp python3 "$NP" snapshot --limit 5 >/dev/null 2>&1; rc=$?
ok "#2759 default (unset): old task-progress stays open" \
  '[ "$rc" = 0 ] && [ "$(tp_open TP-OLD-INFERRED)" = 1 ] && [ "$(tp_open TP-OLD-MEASURED)" = 1 ]'
ok "#2759 default (unset): no ttl_close ledger table is created" \
  '[ "$(tpq "SELECT COUNT(*) FROM sqlite_master WHERE name=\"ttl_close\"")" = 0 ]'
tp_bad_rc=0
# shellcheck disable=SC2034  # tp_bad_rc is read via eval inside ok()
for v in 0 -30 abc "" nan inf -inf 1e12; do
  NUNCHI_TASK_PROGRESS_TTL_DAYS="$v" tp python3 "$NP" snapshot --limit 5 >/dev/null 2>&1 || tp_bad_rc=1
  NUNCHI_TASK_PROGRESS_TTL_DAYS="$v" tp python3 "$NP" assemble --budget 4096 --hint "" >/dev/null 2>&1 || tp_bad_rc=1
done
ok "#2759 off/invalid values (0, negative, text, empty, nan, inf, out-of-range) never close and never fail" \
  '[ "$tp_bad_rc" = 0 ] && [ "$(tp_open TP-OLD-INFERRED)" = 1 ] && [ "$(tp_open TP-OLD-MEASURED)" = 1 ]'
# same parser as the observation TTL: a malformed value falls back to each
# knob's own default (7 for observations, 0 = off here) instead of a traceback
# shellcheck disable=SC2034  # tp_parse is read via eval inside ok()
tp_parse="$(NUNCHI_TASK_PROGRESS_TTL_DAYS=abc NUNCHI_OBSERVATION_TTL_DAYS=abc python3 - "$NP" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nx", sys.argv[1])
nx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nx)
print(nx._OBSERVATION_TTL_DAYS, nx._TASK_PROGRESS_TTL_DAYS, nx._task_progress_ttl_days())
PY
)"
ok "#2759 malformed env parses like the observation TTL (own default, no traceback)" \
  '[ "$tp_parse" = "7.0 0.0 0.0" ]'
out="$(tp python3 "$NP" metrics)"
ok "#2759 metrics (TTL off): open/over-30d counts reported, ttl off, nothing closed" \
  'grep -qx "task_progress_open=5" <<<"$out" && grep -qx "task_progress_open_over_30d=4" <<<"$out" && grep -qx "task_progress_ttl_days=0" <<<"$out" && grep -qx "task_progress_ttl_closed=0" <<<"$out"'
# enabled: closes old inferred/measured rows only
NUNCHI_TASK_PROGRESS_TTL_DAYS=30 tp python3 "$NP" snapshot --limit 5 >/dev/null 2>&1; rc=$?
ok "#2759 enabled: old rank-1/rank-2 task-progress closed" \
  '[ "$rc" = 0 ] && [ "$(tp_open TP-OLD-INFERRED)" = 0 ] && [ "$(tp_open TP-OLD-MEASURED)" = 0 ]'
ok "#2759 enabled: user-stated (rank 3) task-progress stays open (G2)" '[ "$(tp_open TP-OLD-USER)" = 1 ]'
ok "#2759 enabled: review-flagged task-progress stays open" '[ "$(tp_open TP-OLD-REVIEW)" = 1 ]'
ok "#2759 enabled: young task-progress stays open" '[ "$(tp_open TP-YOUNG)" = 1 ]'
ok "#2759 enabled: other kinds are not aged by this TTL" '[ "$(tp_open TP-OLD-DECISION)" = 1 ]'
ok "#2759 nothing is deleted (close = valid_to only)" '[ "$(tpq "SELECT COUNT(*) FROM peer_facts")" = 6 ]'
ok "#2759 ledger records the closes body-free (ids/kind/ttl/time only)" \
  '[ "$(tpq "SELECT COUNT(*) FROM ttl_close WHERE kind=\"task-progress\" AND ttl_days=30")" = 2 ] && [ "$(tpq "SELECT GROUP_CONCAT(name) FROM pragma_table_info(\"ttl_close\")")" = "fact_id,kind,ttl_days,closed_at" ]'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(NUNCHI_TASK_PROGRESS_TTL_DAYS=30 tp python3 "$NP" metrics)"
ok "#2759 metrics (TTL on): closed count and remaining exempt old rows visible" \
  'grep -qx "task_progress_open=3" <<<"$out" && grep -qx "task_progress_open_over_30d=2" <<<"$out" && grep -qx "task_progress_ttl_days=30" <<<"$out" && grep -qx "task_progress_ttl_closed=2" <<<"$out"'
# reversible: clearing valid_to reopens the fact, and the sweep closes a fact
# by age at most once, so the owner's reopen survives the next tick
python3 -c "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);c.execute(\"UPDATE peer_facts SET valid_to=NULL WHERE fact='TP-OLD-INFERRED'\");c.commit()" "$TPDB"
ok "#2759 close is reversible: valid_to cleared -> open again" '[ "$(tp_open TP-OLD-INFERRED)" = 1 ]'
NUNCHI_TASK_PROGRESS_TTL_DAYS=30 tp python3 "$NP" snapshot --limit 5 >/dev/null 2>&1
ok "#2759 a reopened fact is not closed again by the next sweep" \
  '[ "$(tp_open TP-OLD-INFERRED)" = 1 ] && [ "$(tp_open TP-OLD-MEASURED)" = 0 ]'
# assemble (SessionStart path) runs the same sweep
tp_row TP-OLD-ASSEMBLE task-progress 2020-01-01T00:00:00+00:00 1 0
NUNCHI_TASK_PROGRESS_TTL_DAYS=30 tp python3 "$NP" assemble --budget 4096 --hint "" >/dev/null 2>&1; rc=$?
ok "#2759 assemble runs the task-progress sweep too" '[ "$rc" = 0 ] && [ "$(tp_open TP-OLD-ASSEMBLE)" = 0 ]'
# failure posture: a busy write lock skips the sweep (one stderr line, exit 0,
# snapshot still written). Fresh DB with the observation sweep off, so the
# first write the sweep attempts is this TTL's own ledger DDL.
tp_home="$TMP/tp-lock-home"; mkdir -p "$tp_home"
TPDB="$tp_home/facts.db"; TPSNAP="$tp_home/snapshot.md"
tp python3 "$NP" init >/dev/null 2>&1
tp_row TP-LOCK-OLD task-progress 2020-01-01T00:00:00+00:00 1 0
# the hand-inserted row has no derived `mutability` yet; let the open-time
# backfill write it now, or snapshot would queue behind the holder for that
# unrelated write (full busy timeout) before it ever reaches the sweep
tp python3 "$NP" init >/dev/null 2>&1
holder="$(hold_lock "$TPDB" 4)"; sleep 0.5
NUNCHI_TASK_PROGRESS_TTL_DAYS=30 NUNCHI_OBSERVATION_TTL_DAYS=0 NUNCHI_SQLITE_SWEEP_TIMEOUT_MS=200 \
  tp python3 "$NP" snapshot --limit 5 >/dev/null 2>"$TMP/tp-lock.err"
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#2759 snapshot exits 0 and still writes snapshot.md when the sweep cannot take the lock" \
  '[ "$rc" = 0 ] && [ -s "$TPSNAP" ] && [ "$(grep -c "sweep skipped" "$TMP/tp-lock.err")" = 1 ]'
ok "#2759 a skipped sweep closes nothing" '[ "$(tp_open TP-LOCK-OLD)" = 1 ]'
# the holder was started inside $(...), so it is not this shell's child and
# `wait` cannot block on it — poll until it has released the lock
while kill -0 "$holder" 2>/dev/null; do sleep 0.2; done
NUNCHI_TASK_PROGRESS_TTL_DAYS=30 NUNCHI_OBSERVATION_TTL_DAYS=0 tp python3 "$NP" snapshot --limit 5 >/dev/null 2>&1
ok "#2759 the next uncontended tick performs the sweep" '[ "$(tp_open TP-LOCK-OLD)" = 0 ]'

# ---- #2838: optional idle TTL for session:* constraints (default OFF) -------
# Private DB. A session is idle when the newest fact of ANY kind it produced is
# older than the TTL; node/person constraints are never aged.
sc_home="$TMP/sc-home"; mkdir -p "$sc_home"
SCDB="$sc_home/facts.db"; SCSNAP="$sc_home/snapshot.md"
sc() { NUNCHI_DB="$SCDB" NUNCHI_SNAPSHOT="$SCSNAP" NUNCHI_OBSERVATION_TTL_DAYS=0 "$@"; }
scq() { python3 -c "import sqlite3,sys;print(sqlite3.connect(sys.argv[1]).execute(sys.argv[2]).fetchone()[0])" "$SCDB" "$1"; }
sc_open() { scq "SELECT COUNT(*) FROM peer_facts WHERE fact='$1' AND valid_to IS NULL"; }
sc_row() {  # sc_row <fact> <observed> <kind> <created_at> <source_rank> <review>
  python3 - "$SCDB" "$@" <<'PY'
import sqlite3, sys
db, fact, observed, kind, created, rank, review = sys.argv[1:8]
c = sqlite3.connect(db)
c.execute("INSERT INTO peer_facts(observer,observed,kind,fact,valid_from,dedup,created_at,source_rank,review)"
          " VALUES('family-assistant',?,?,?,?,?,?,?,?)",
          (observed, kind, fact, created, "sc-" + fact, created, int(rank), int(review)))
c.commit()
PY
}
sc python3 "$NP" init >/dev/null 2>&1
old=2020-01-01T00:00:00+00:00
sc_row SC-IDLE-INFERRED  session:idle-1   constraint "$old" 1 0
sc_row SC-IDLE-MEASURED  session:idle-1   constraint "$old" 2 0
sc_row SC-IDLE-USER      session:idle-1   constraint "$old" 3 0
sc_row SC-IDLE-REVIEW    session:idle-1   constraint "$old" 1 1
sc_row SC-IDLE-DECISION  session:idle-1   decision   "$old" 1 0
sc_row SC-ACTIVE-OLD     session:active-1 constraint "$old" 1 0
sc_row SC-ACTIVE-NEW     session:active-1 context    "$young" 1 0
sc_row SC-NODE-OLD       peer-node        constraint "$old" 1 0
sc python3 "$NP" init >/dev/null 2>&1  # backfill derived columns before the lock-free reads below
sc python3 "$NP" snapshot --limit 5 >/dev/null 2>&1; rc=$?
ok "#2838 default (unset): idle-session constraints stay open" \
  '[ "$rc" = 0 ] && [ "$(sc_open SC-IDLE-INFERRED)" = 1 ] && [ "$(sc_open SC-IDLE-MEASURED)" = 1 ]'
ok "#2838 default (unset): no ttl_close ledger table is created" \
  '[ "$(scq "SELECT COUNT(*) FROM sqlite_master WHERE name=\"ttl_close\"")" = 0 ]'
ok "#2838 default (unset): the idle-session constraint is in the snapshot" \
  'grep -qF "SC-IDLE-INFERRED" "$SCSNAP"'
sc_bad_rc=0
# shellcheck disable=SC2034  # sc_bad_rc is read via eval inside ok()
for v in 0 -7 abc "" nan inf -inf 1e12; do
  NUNCHI_SESSION_CONSTRAINT_TTL_DAYS="$v" sc python3 "$NP" snapshot --limit 5 >/dev/null 2>&1 || sc_bad_rc=1
  NUNCHI_SESSION_CONSTRAINT_TTL_DAYS="$v" sc python3 "$NP" assemble --budget 4096 --hint "" >/dev/null 2>&1 || sc_bad_rc=1
done
ok "#2838 off/invalid values (0, negative, text, empty, nan, inf, out-of-range) never close and never fail" \
  '[ "$sc_bad_rc" = 0 ] && [ "$(sc_open SC-IDLE-INFERRED)" = 1 ] && [ "$(sc_open SC-IDLE-MEASURED)" = 1 ]'
# shellcheck disable=SC2034  # sc_parse is read via eval inside ok()
sc_parse="$(NUNCHI_SESSION_CONSTRAINT_TTL_DAYS=abc python3 - "$NP" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("nx", sys.argv[1])
nx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nx)
print(nx._SESSION_CONSTRAINT_TTL_DAYS, nx._session_constraint_ttl_days())
PY
)"
ok "#2838 malformed env falls back to the knob's default (0 = off), no traceback" '[ "$sc_parse" = "0.0 0.0" ]'
out="$(sc python3 "$NP" metrics)"
ok "#2838 metrics (TTL off): session constraints open/idle reported, ttl off, nothing closed" \
  'grep -qx "session_constraint_open=5" <<<"$out" && grep -qx "session_constraint_open_idle_over_7d=4" <<<"$out" && grep -qx "session_constraint_ttl_days=0" <<<"$out" && grep -qx "session_constraint_ttl_closed=0" <<<"$out"'
# enabled: closes only rank-1/rank-2 unflagged constraints of the idle session
NUNCHI_SESSION_CONSTRAINT_TTL_DAYS=7 sc python3 "$NP" snapshot --limit 5 >/dev/null 2>&1; rc=$?
ok "#2838 enabled: idle-session rank-1/rank-2 constraints closed" \
  '[ "$rc" = 0 ] && [ "$(sc_open SC-IDLE-INFERRED)" = 0 ] && [ "$(sc_open SC-IDLE-MEASURED)" = 0 ]'
ok "#2838 enabled: user-stated (rank 3) constraint stays open (G2)" '[ "$(sc_open SC-IDLE-USER)" = 1 ]'
ok "#2838 enabled: review-flagged constraint stays open" '[ "$(sc_open SC-IDLE-REVIEW)" = 1 ]'
ok "#2838 enabled: an old constraint of a session that is still writing facts stays open" \
  '[ "$(sc_open SC-ACTIVE-OLD)" = 1 ]'
ok "#2838 enabled: a node/person constraint is never aged" '[ "$(sc_open SC-NODE-OLD)" = 1 ]'
ok "#2838 enabled: other kinds of the idle session are not aged by this TTL" '[ "$(sc_open SC-IDLE-DECISION)" = 1 ]'
ok "#2838 enabled: the closed constraint left the snapshot, the kept ones did not" \
  '! grep -qF "SC-IDLE-INFERRED" "$SCSNAP" && grep -qF "SC-NODE-OLD" "$SCSNAP"'
ok "#2838 nothing is deleted (close = valid_to only)" '[ "$(scq "SELECT COUNT(*) FROM peer_facts")" = 8 ]'
ok "#2838 ledger records the closes body-free under kind=constraint" \
  '[ "$(scq "SELECT COUNT(*) FROM ttl_close WHERE kind=\"constraint\" AND ttl_days=7")" = 2 ]'
# shellcheck disable=SC2034  # out is read via eval inside ok()
out="$(NUNCHI_SESSION_CONSTRAINT_TTL_DAYS=7 sc python3 "$NP" metrics)"
ok "#2838 metrics (TTL on): closed count and remaining exempt idle rows visible" \
  'grep -qx "session_constraint_open=3" <<<"$out" && grep -qx "session_constraint_open_idle_over_7d=2" <<<"$out" && grep -qx "session_constraint_ttl_days=7" <<<"$out" && grep -qx "session_constraint_ttl_closed=2" <<<"$out"'
ok "#2838 metrics keep the task-progress counters separate" \
  'grep -qx "task_progress_ttl_closed=0" <<<"$out"'
python3 -c "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);c.execute(\"UPDATE peer_facts SET valid_to=NULL WHERE fact='SC-IDLE-INFERRED'\");c.commit()" "$SCDB"
NUNCHI_SESSION_CONSTRAINT_TTL_DAYS=7 sc python3 "$NP" snapshot --limit 5 >/dev/null 2>&1
ok "#2838 a reopened constraint is not closed again by the next sweep" \
  '[ "$(sc_open SC-IDLE-INFERRED)" = 1 ] && [ "$(sc_open SC-IDLE-MEASURED)" = 0 ]'
sc_row SC-IDLE2-ASSEMBLE session:idle-2 constraint "$old" 1 0
NUNCHI_SESSION_CONSTRAINT_TTL_DAYS=7 sc python3 "$NP" assemble --budget 4096 --hint "" >/dev/null 2>&1
# shellcheck disable=SC2034  # rc is read via eval inside ok()
rc=$?
ok "#2838 assemble runs the session-constraint sweep too" '[ "$rc" = 0 ] && [ "$(sc_open SC-IDLE2-ASSEMBLE)" = 0 ]'

echo "----"; echo "PASS=$pass FAIL=$fail"
[ "$fail" = 0 ]
