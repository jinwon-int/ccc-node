# 도구/명령 치트시트 (auto-injected each session)
# 노드별 특화 항목은 <PLACEHOLDER>를 채우거나, 불필요하면 줄을 삭제하세요.
# 이 파일은 setup.sh가 ~/.claude/hooks/tools-cheatsheet.md 로 seed(미존재 시에만)합니다.

운영 사실은 mutable — 단정/변경 전 노드 live-check + Wiki 원문 검증.

## MCP 도구 (등록 시 — `claude/mcp-setup.sh`)
- **웹검색**: `mcp__searxng__searxng_web_search` (1차, 서서 SearXNG — #3202). `mcp__firecrawl__firecrawl_search` 는 명시적 폴백(SearXNG 실패·결과 없음·잡음일 때만 — 플릿 공유 크레딧).
- **개발 자료**: GitHub 이슈·PR·README는 `gh`, 라이브러리 문서는 Context7, 그 밖은 SearXNG 검색 + Firecrawl scrape. `firecrawl_developer_search` 는 명시적 폴백.
- **웹 fetch/scrape**: `mcp__firecrawl__firecrawl_scrape` (URL→markdown/추출). 동적 페이지/추출에.
- **라이브러리 문서**: `mcp__context7__*` (SDK/라이브러리 최신 문서 주입).
- 등록/점검: `claude mcp list` · 재등록(멱등) `./claude/mcp-setup.sh`.

## A2A 워커 서브에이전트 roster (`~/.claude/agents/`) — 워커 역할 노드 전용
**워커 역할 노드에만 설치됨** (`CCC_A2A_ROLE=worker` 옵트인; setup.sh가 마커로 영속). 브로커/미설정 노드에는 이 roster가 **없음** — A2A는 넥서스/브로커 플로우로만 진입하고, 로컬 서브에이전트를 정문으로 쓰지 않는다.
A2A 태스크를 claim하면 업무량에 맞춰 소환(예산 0–3, 하드캡 4; 호스트 부하 시 축소). 워커=단일 finalizer.
- `a2a-explorer` — 읽기전용 조사(코드/이슈/로그). 편집·finalize 불가.
- `a2a-researcher` — explorer 변종: 외부 웹리서치(SearXNG/Firecrawl/Context7 MCP), 읽기전용·출처 인용.
- `a2a-implementer` — **분리된 write-set 내** 구현(최대 2개 병렬, 파일 비충돌).
- `a2a-verifier` — 테스트/CI/리스크/증거 검토(소스 미편집).
- 정책: a2a-nexus `worker-subagent-orchestration-policy.md` (Finalizer/Write-Set Rule, redaction, evidence-only).

## 커스텀 스킬 (`~/.claude/skills/`)
반복 절차 = 스킬. 설명 매칭 시 자동, 또는 `/<name>`으로 직접 호출.
- `wiki-record` — Wiki PR-first 기록(write-path→편집→pr) + ID 규칙(TM/ND/LOG).
- `mcp-add` — MCP 서버 등록(키는 `~/.hermes/.env`에서, secret 비노출) + allowlist.
- `skillsuggest` — 트랜스크립트 스캔→반복 절차 후보 제안(휴먼 승인 후 저작). 후보: `~/.claude/state/skill-candidates.md`.

## Family Wiki (가장 먼저 참조)
- 검색: `wiki-agent find "<query>"`
- 검증(운영 단정 전): `wiki-agent load --lines A:B <path>`
- 빠른 맥락: `wiki-agent prefetch "<query>"`
- 영속 업데이트(PR-first): `wiki-agent write-path` → 반환된 워크트리에서 편집 → `wiki-agent pr`
  - 워크트리: `$HOME/.wiki-agent/wiki-pr-work/seoyoon-family-wiki`
  - ID 규칙: 새 섹션 ID = `max(TM-/ND-)+1`; 새 로그 = `[LOG-YYYYMMDD-<node>-<same-day-seq>]`(노드별 1부터), `## [LOG-…]` 레벨2 헤딩으로 `pages/log.md` 최상단(다이제스트 블록 아래·가장 최근 항목 바로 위, H1 바로 아래 금지)에 prepend, `[LOG-00]` 블록은 수정 금지; 신규 `LOG-NNNN` 금지; **raw secret 금지**(위치/취급만)

## nunchi (관계/working memory — 노드 로컬)
- recall: `python3 ~/.claude/hooks/nunchi/nunchi.py recall "<query>" [--target <peer>] [--limit N]`
- 합성 답변: `nunchi.py dialectic "<query>"` · 검토대기: `nunchi.py review`
- Honcho는 2026-09-01 fleet 전체 퇴역(TM-2029, #1436) — 조회하지 말 것

## 한데 브리지 (주 채널 — Telegram은 2026-10-16, Matrix는 2026-11-07 은퇴)
- 배포: `<ccc-node 체크아웃>/bridge` (repo `jinwon-int/ccc-node`), 유닛 `ccc-hande-bridge.service`(일부 노드는 사용자 유닛, Termux는 runit)
- 상태: `systemctl status ccc-hande-bridge` · 유휴 판정 `python3 <ccc-node 체크아웃>/scripts/bridge-idle-gate.py --unit ccc-hande-bridge.service`
- 재시작은 신선한 승인 게이트. 이 세션이 그 브리지 안에서 돌면 `bridge-detached-self-restart` 스킬로만. 운영 절차는 노드 Wiki RUNBOOK 참조

## 폰 ADB (Android/Termux 노드)
- `~/.claude/hooks/phone-adb.sh <ssh-host> <adb 인자…>` — 폰 자체 adb 서버로 ssh 터널(폰에 노드별 키 허용 불필요). 예: `phone-adb.sh <host> shell getprop ro.product.model`
- 로컬 adb 없으면 ssh 모드(shell류만, push/pull/install 거부). `--status` · `--close` · `--serial S`
- 직접 `adb connect <폰>:5555` 금지 — 미허용 키가 폰 화면에 허용 요청을 남김
- 안드로이드 Chrome MCP: `claude mcp add -s user android-browser -- ~/.claude/hooks/phone-browser-mcp.sh <ssh-host>` (폰 USB 디버깅 ON 필요, 화면 꺼지면 스크린샷 멈춤). 로그인 불필요 작업은 `new_page` `isolatedContext` 사용

## GitHub (PR-first)
- 생성: `gh pr create --repo <owner/repo> --base main --head <branch> --title .. --body ..`
- 머지가능 확인: `gh pr view <n> --repo <r> --json state,mergeable,mergeStateStatus,statusCheckRollup`
- green & mergeable → `gh pr merge <n> --repo <r> --squash --delete-branch`
  - 머지 큐 레포(ccc-node·fleet-skills·family-messenger·nclex 등)에서는 `gh pr merge`를 어떤 플래그로도 쓰지 않는다(`--delete-branch`는 gh 버전에 따라 거부되거나, 큐에 넣은 직후 브랜치를 지워 PR을 닫는다) → GraphQL `enqueuePullRequest`에 `expectedHeadOid`로 승인받은 head를 고정해 넣고, MERGED 뒤 브랜치를 따로 지운다(`gh-pr-flow` 스킬 6단계)
- main 직접 푸시 금지(브랜치 먼저); 커밋에 `Co-Authored-By` trailer

## 문서 렌더 미리보기 (#2262 — 렌더 PNG Read가 대형 도구출력의 주원인, 절감폭은 측정 중)
- 레이아웃 확인은 폭 ≤600px·JPEG q70(`pdftoppm -scale-to-x 600 -scale-to-y -1 -jpeg -jpegopt quality=70`), 수정 후엔 바뀐 페이지만, 버전 비교는 diff 이미지 1장(`compare`), 텍스트 확인은 `pdftotext`.
- 측정: `python3 ~/.claude/hooks/ccc-context-stats.py --one-line`

## 진행상태 체크포인트 (멀티세션/장기 작업)
- `$HOME/.claude/state/working-state.md`를 **목표 / 진행 / 다음 단계**로 갱신 유지
- 이 파일은 PreCompact에서 스냅샷되고 PostCompact에서 자동 재주입됨
- **작업 종결 시 '유휴 + 다음 후보' 상태로 클리어** — 스테일 목표가 컴팩션 후 재주입되면 다음 세션을 오도함 (14일 경과 시 재주입에 STALE 경고 배너, `CCC_CKPT_STALE_DAYS`로 조정/0=비활성)
