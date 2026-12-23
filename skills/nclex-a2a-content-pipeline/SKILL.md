---
name: nclex-a2a-content-pipeline
description: Drive a jinwon-int/nclex content PR through the full narrow-gate A2A pipeline — terminology lane dispatch, result-preservation rerun on verdict fail, coverage review projection, CI recovery (stale base.sha), content 3-lane dispatch with keyring-trusted worker routing, signed receipt posting, and a2a/receipts verification. Includes the sanctioned task watcher (watch-task.sh, #1389) for polling broker tasks with the correct terminal vocabulary. Use when authoring or shepherding an NCLEX 출제 PR (new_case/rewrite/remediation), when a terminology or content lane must be dispatched, when a lane returns review_verdict_failed, when polling an A2A lane task, or when receipts must be projected to the PR. 확립 2026-08-13 RRP-003(#249)·PA-006(#251) 2회 완주.
---

# nclex A2A content pipeline (좁은 문 규율)

콘텐츠 PR은 **A2A exact-head PASS 전 머지 금지**. 전체 흐름:
출제 PR → ① terminology 레인 → 검토 기록 커밋 → ② CI green(자동 요청서) →
③ content 3레인 → ④ receipt 게시 → `a2a/receipts` green → 비작성자 승인·머지.

머지·A2A 디스패치·크로스계정 승인은 **각각 사용자 승인**을 받는다. 서로 다른 PR의
라운드가 함께 준비됐을 때만, 디스패치 승인을 대상 목록 하나로 묶을 수 있다(§4-2).

## 0. 전제

- 로컬 클론(예: `/root/work/nclex`), 디스패치 작업장 `/root/work/nclex-dispatch/`
  (기존 manifest들이 템플릿 — `manifest-pr249-*.json`, `manifest-pr251-*.json`).
- 디스패치 CLI: `a2a-nexus` 체크아웃의 `scripts/a2a-dispatch-round.mjs`
  (`--manifest F --dry-run` → `--verify`). **edge secret은 브로커가 있는 노드의
  로컬 env에서만 읽는다** — T1(로컬 브로커)=브로커 노드 env의
  `BROKER_EDGE_SECRET`(로컬 터널 `http://127.0.0.1:<port>`), T2(원격 브로커)=브로커
  호스트에서 SSH로 실행한다(값 이동·출력 금지). T2 브로커 호스트는 2026-11 현재
  `/root/.a2a-broker-edge.env`가 정본이다(SECLED/#2086 B1). 이 파일은 값 사본이
  아니라 **source할 때 실행 중인 브로커 컨테이너에서 값을 읽는 셸 식**이다. 그래서
  `(set -a; . /root/.a2a-broker-edge.env; set +a; <명령>)`처럼 source한 서브셸에서
  `A2A_EDGE_SECRET` env로만 넘긴다. 옛 경로 `packages/broker/.env`의 `EDGE_SECRET`은
  그 호스트에 없을 수 있으니, 쓰기 전에 변수 이름만 확인한다(`sed -E 's/=.*/=<redacted>/'`).
- 보낼 때는 `--wait`로 끝까지 기다리고 시간표를 남긴다(§4-3). 체크아웃이 오래돼 `--help`에
  `--wait`가 없거나, 이미 보낸 태스크 하나만 볼 때는 `watch-task.sh`를 쓴다(§2-3).
- 신뢰 워커는 keyring `refs/a2a-public-keyring.json` 등록 노드만 — 레인별 등록
  목록은 키링 파일이 정본이고 저자 노드는 구조적 제척. **미등록 노드의 PASS는
  `a2a/receipts`에서 무효** — 디스패치 전 등록 여부를 확인한다.
- PR 본문에 기계 판독 8필드 필수(값=머지된 claim 레코드와 정확 일치):
  `- TASK_ID/TASK_KIND/AUTHOR_NODE/TARGET_IDS/SOURCE_PACKET/REFS_MANIFEST_SHA256/BASE_SHA/RISK_CLASS`.

## 1. 해시 규약 (자가검증 완료)

- `targetContentHash` = sha256(RFC8785-JCS 정규화한 케이스 객체).
  카탈로그 로드 순서는 **items.js 먼저, cases-* 정렬** (`tools/commercial_readiness.js dataFiles`).
- `diffHash` = sha256(`git diff <baseSha> <headSha>` 바이트).
- `intentHash`(terminology) = sha256(intentContract에서 intentHash 제외,
  json sort_keys+compact, ensure_ascii=False).
- content 레인의 intentHash는 **CI 자동 요청서 값을 그대로 사용**
  (PR 본문 8필드 블록의 sha256 — gate `a2a-dispatch` job이 게시).
- facts 생성기 스크립트 원형: 세션 기록 `/root/work/nclex-dispatch/` 참고
  (facts*.json을 만든 node 스크립트 — fingerprint·diffHash·changedRecords 75쌍 추출).

## 2. terminology 레인 (ko_coverage 신규쌍 해소의 유일 경로)

1. 신규 용어 후보(coverage 레코드 `candidates`)를 terms.json에 KMA 근거로 먼저 등록
   → `node tools/ko_coverage.js --build` → 후보 0 확인 → 커밋.
2. manifest: 스키마 `nclex.terminology-bilingual-review.v1`, lane
   `terminology_bilingual`, reviewer는 저자 아닌 keyring 등록 신뢰 워커,
   `sourceBundle.files[0].content`에 계약+changedRecords(75쌍)+relevantRules+
   machineGate 내장. `terminalBrief.notificationOwnership` 필수.
3. dry-run → 디스패치 → 브로커 감시는 **스킬 동봉 워처 `watch-task.sh`**(같은
   디렉터리)로 한다. 즉석 폴링 스크립트 작성 금지 — #1389 사고(워처가
   `completed|cancelled` 등 존재하지 않는 상태를 기다려 38회 `state=succeeded`
   로그를 남기고도 타임아웃, 결과 파일 미저장)의 재발 방지 계약:
   - 종료 상태는 브로커 TaskStatus 어휘 그대로 `succeeded|failed|canceled`
     (비종료: `blocked|queued|claimed|running`; 원전 a2a-nexus
     `packages/broker/src/core/broker-status-predicates.ts`).
   - 첫 폴링에서 실측 status를 출력해 어휘를 검증한다.
   - 어휘 밖 상태가 3회 연속 관측되면 `unknown_state`로 즉시 종료·결과 저장
     (성공을 놓치는 것보다 오탐 종료가 안전).
   - 모든 종료 경로(타임아웃·네트워크 실패 포함)에 결과 파일을 쓴다 —
     **결과 파일이 없으면 워처는 끝까지 살아 있었던 것이 아니다**.
   - secret은 argv·출력에 노출하지 않는다. 방법은 두 가지다. 값이 글자 그대로
     적힌 파일이면 `--secret-file`(첫 줄, 또는 env 스타일 파일의 `FILE:VAR_NAME`)을
     쓴다. 그렇지 않으면 source한 서브셸의 `A2A_EDGE_SECRET` env로 넘긴다.
     `FILE:VAR_NAME`은 `sed`로 `VAR=` 뒤 **글자를 그대로** 읽는다. 그래서 값이
     `$(…)` 같은 셸 식으로 계산되는 파일(T2 브로커 호스트의 `/root/.a2a-broker-edge.env`)에서는
     식 문자열이 그대로 헤더에 들어가 첫 폴링이 HTTP 401(`http_error`)로 끝난다
     (2026-11-19 nclex#1049 실측).
   예(값이 글자 그대로 있는 워커 노드 env):
     `watch-task.sh --broker "$BROKER_URL" --task-id "$LANE_ID" \
     --requester-id <manifest requester.id> --requester-role <requester.role> \
     --secret-file <env-file>:BROKER_EDGE_SECRET \
     --out /root/nclex-dispatch/watch-<lane>.json`
   예(T2 브로커 호스트 — source한 서브셸에서 env로 넘기고 백그라운드로 띄운다):
     `(set -a; . /root/.a2a-broker-edge.env; set +a; nohup watch-task.sh \
     --broker http://127.0.0.1:8787 --task-id "$LANE_ID" --requester-id <id> \
     --requester-role analyst --out <dir>/watch-<lane>.json > <dir>/watch-<lane>.log 2>&1 &)`
     — 괄호 밖에서 `cd … && nohup … &`로 쓰면 `cd`까지 백그라운드로 묶여 로그
     경로가 어긋난다.
4. **`review_verdict_failed`이면 먼저 GET `/tasks/:id` 와 `/tasks/:id/diagnostics`를 본다.**
   (`review_verdict_failed`는 status가 아니라 result/error의 **코드**다 — 그때
   status는 `failed`로 온다. 상태 어휘와 판정 코드를 혼합하지 않는 것도 #1389 교훈.)
   `sameSourceRedispatch.action=skip` 이거나 `negativeVerdictEvidence`에
   소견(findings/note)이 있으면 **같은 소스 diagnostic/결과보존 재생을 하지 않는다**
   (#1815 item 5, #1878 + redispatch classifier). merge gate는 그대로 fail-closed.
   증거가 비었거나 generic ack일 때만 `review: {required:false}` 재생으로 회수.
   회수 후 수정(수정 세대 1회) → 새 head로 정식 레인 재디스패치.
5. PASS 후 coverage.json에 review 객체 투영(각 레코드 `stage=reviewed` +
   `review{reviewer:"a2a:<node>", reviewed_at, note(태스크 id·resultHash 인용),
   evidence:["kuksiwon-item-writing-2018:…", "kma-terminology-6x:search=<개념>"…]}`)
   → `node tools/ko_coverage.js --check --base origin/main` PASS 확인 → 커밋·푸시.

## 3. CI 함정 2개

- **base.sha 고착**: pull_request 이벤트의 base.sha가 PR 생성 시점에 고정되어
  content_process 경로 검증이 오탐하면 `gh api -X PUT
  repos/<r>/pulls/<n>/update-branch`로 base 갱신(merge 커밋 추가, 콘텐츠 불변).
- `gh run rerun`은 **옛 이벤트를 재생**한다(수정된 PR 본문·base 미반영) —
  본문 수정 후에는 빈 커밋 푸시 또는 update-branch로 새 이벤트를 만든다.

## 4. content 3레인

1. CI green이면 gate가 **자동 요청서**(A2A-EVALUATION-REQUEST 코멘트) 게시 —
   head FROZEN 선언·diffHash·intentHash·레인 목록. 이 값이 정본.
   레인은 `RISK_CLASS`가 standard든 high든 **셋 다** 받는다(`content_clinical` ·
   `evidence_adversarial` · `high_risk_safety`, 서로 다른 리뷰어 3명 — nclex#692, 2026-10-21).
2. packet: 스키마 `nclex.content-pr-review.v1` — contract(요청서 값+reviewerNodeId)
   + intentContract(요청서 intentHash) + currentTargets(전체 케이스 객체) +
   structuredEvidence + evidenceExcerpts(원문 인용) + machineGate +
   terminologyReview(서명 태스크 참조) + exactHeadTextIntegrity(파일 sha256).
   **문항별 `KO-EXPLANATION-V1` 기록을 쓸 자리를 packet에 정확히 적는다.** 검사기는 서명된 검토
   note(`result.validations[kind=review].note`)만 읽는다. 워커는 답에 `review.note`가 있으면 그 글을,
   없으면 `summary`를 그 note로 쓴다(a2a-nexus #2419). 모델이 직접 쓴 `validations`는 쓰지 않는다.
   그래서 `reviewRules`와 `strictJsonInstruction`에 이렇게 적는다: 「`summary`와 `review.note`에 같은
   전문(첫 문단 + 문항별 기록 줄)을 넣는다. 그대로 넣지 못하면 `review` 객체를 아예 뺀다.」
   「`summary`가 서명된다」고 적힌 옛 packet으로는 판정이 PASS여도 영수증이 거절될 수 있다. 예전
   생성 스크립트를 복사했다면 이 문구부터 확인한다.
3. 라우팅: reviewer가 T2면 manifest를 브로커 호스트로 scp → 브로커 호스트에서
   CLI 실행, T1이면 로컬 실행. 레인별 reviewer는 서로 다르고 저자 제척·keyring 등록 필수.
4. 핸들러 크래시(`handler_exit_nonzero`)는 판정이 아니다 — 동일 packet 재시도 1회,
   반복 시 다른 신뢰 워커로 재라우팅. 워커가 클레임을 안 하면 워커 노드에서
   `a2a-hermes-worker` 저널 확인(취소 태스크 zombie heartbeat면 서비스 재시작 —
   fleet-service 자율 범위).

### 4-1. review lineage 부착 (T2, a2a-nexus #2362 · #2274 scorecard)

T2 레인은 **역할마다 lineage 1개**에 묶는다(PR×역할). lineage는 리뷰어 1명의
흐름이라 같은 head의 역할 레인끼리 공유하면 첫 보고만 반영되고 나머지는
`report_out_of_state`로 거부된다. 도구는 a2a-nexus main의
`scripts/lib/nclex-lineage-spec.mjs`(#2363)와 `scripts/lib/review-lineage-client.mjs`.
**브로커 호스트에서 실행**(edge secret은 `A2A_EDGE_SECRET` env로만, 0절 규칙 동일)하고,
그 호스트의 nclex 체크아웃에 base·head 커밋을 fetch해 `--repo`로 준다.
- shallow 사본은 `--repo`로 쓸 수 없다 — `git -C <체크아웃> rev-parse --is-shallow-repository`가 `true`면 full clone 체크아웃을 쓴다.
- PR head는 브랜치명이 아니라 `git -C <체크아웃> fetch origin pull/<n>/head`로 받는다(받은 뒤 `git -C <체크아웃> rev-parse FETCH_HEAD`가 요청서 headSha와 같은지 확인).

1. 첫 head 디스패치 전, 레인 역할마다:
   ```bash
   node scripts/lib/nclex-lineage-spec.mjs --pr <n> --role <content_clinical|evidence_adversarial|high_risk_safety> \
     --base <요청서 baseSha> --head <요청서 headSha> --body-file <PR 본문> --repo <nclex 체크아웃> \
     --broker-url <T2 broker> --requester-id <manifest requester.id> --out spec-pr<n>-<role>.json
   A2A_EDGE_SECRET=... node scripts/lib/review-lineage-client.mjs create --spec spec-pr<n>-<role>.json \
     --out lineage-pr<n>-<role>.json --dry-run   # 확인 후 --dry-run 제거(HTTP 201 applied)
   ```
   lineageId는 `nclex-pr<n>-<role>`로 결정적이다 — 이미 있으면 새로 만들지 않고 기존 record를 쓴다.
2. manifest의 해당 역할 레인에 `"reviewLineageRecord": "lineage-pr<n>-<role>.json"`을
   적는다(상대 경로는 manifest 디렉터리 기준, 레인 1개 = record 1개). `a2a-dispatch-round.mjs --dry-run`이 binding 오류를
   provider 호출 전에 막는다.
3. 저자 수정으로 **새 head**가 오면 lineage를 새로 만들지 않는다. `correct`는 **그 lineage가
   `correction_pending`일 때만** 받아들여진다(브로커 `review-lineage-observation-store.ts` `applyEvent`).
   즉 그 역할 리뷰어가 BLOCK을 보고한 뒤에만 쓴다. 먼저 `GET /review-lineages/<lineageId>`로 `state`를 확인한다.
   - `correction_pending`이면:
     `review-lineage-client.mjs correct --record lineage-pr<n>-<role>.json --generation-ref <수정 sha>:<role>
     --head <new head> --repo <nclex 체크아웃>` 후 재리뷰 레인에 같은 record를 적는다.
     `--generation-ref`는 **역할마다 다르게** 준다. 브로커 source event ID가 `generationRef`로만 정해지고
     lineageId를 포함하지 않아, 같은 ref를 두 lineage에 쓰면 두 번째가 `idempotency_conflict`가 된다
     (`source-carrier.ts` `deriveSourceEventId`, a2a-nexus #2614). 허용 문자 `[A-Za-z0-9._:@/-]`라 `:<role>`을 붙인다.
   - `passed`(PASS 뒤 저자가 minor를 고친 경우)·`reviewing_initial`(보고 없이 실패한 레인)·그 밖의 상태이면
     `correct`는 `transition_rejected`로 거부된다. 그 레인은 **`reviewLineageRecord` 없이** 보낸다.
   - 수정 세대 사이에 main을 merge·update-branch했으면, 상태와 상관없이 정정 diff에 PR 밖 경로가 섞여
     scope drift로 거부된다(#2614 본문). 이때도 lineage 없이 보낸다.
   - 거부·충돌로 record에 `pendingCorrection`이 남으면 `correct --generation-ref <그 ref> --abandon-pending`
     (브로커 호출 없음, `--dry-run` 먼저)으로 정리한다. 남겨 두면 다음 `correct`가 「still unconfirmed」로 막힌다.
   - 2026-12-07 nclex#1331에서 세 역할 모두에 같은 ref로 `correct`했다가 세 건 모두 거부됐다(`passed` 2·`reviewing_initial` 1).
     lineage는 관측 전용이라 `a2a/receipts`·머지에는 영향이 없었다.
4. **bind 금지**: 같은 (PR, head, 역할)에서 review-report가 이미 나간 뒤의 재실행
   (결과 보존 재실행 등). 다시 bind하면 reviewer run이 부풀어 #2274 예산 데이터가
   왜곡된다 — 그 레인은 `reviewLineageRecord` 없이 보낸다. 핸들러 크래시처럼 보고가
   없었던 재시도는 같은 record로 bind해도 된다.
5. 확인: 워커 로그 `"event":"review_lineage_report"`(outcome `reported` 정상,
   `skipped|rejected|failed`는 운영 노드의 일일 lineage 재측정이 알림) · `GET /review-lineages/<lineageId>`.
   lineage는 관측(record mode) 전용이라 `a2a/receipts`·머지 판정에 영향이 없다.

### 4-2. 여러 PR이 함께 준비됐을 때 — 묶어서 승인받고 함께 보내기 (a2a-nexus #2669)

**지금 준비된 것만** 묶는다. 하나만 준비됐으면 바로 보낸다. 묶으려고 기다리면 더 느려진다.

1. 아래를 모두 만족하는 PR만 묶는다.
   - 이 세션이 운영하는 PR이다(`AUTHOR_NODE` 세션이거나 `handoff:` 코멘트로 넘겨받음). 다른
     세션의 PR은 묶지 않는다(nclex `CONTRIBUTING.md` 「세션 소유권」).
   - CI green, 자동 요청서 게시, head 동결, manifest `--dry-run` 통과.
   - content 레인이면 ID 접두사가 서로 다르다. 같은 접두사는 앞 claim이 머지된 뒤에 보낸다(C1).
   - content 레인이면 충돌 점검이 종료코드 0이다. 묶음의 다른 PR도 직접 지정해 본다:
     `node tools/pre_a2a_conflicts.js --head <sha> --pr <n> --gh`, 이어서 `--gh` 대신
     `--others <N>:<sha>,…`.
   - 같은 브로커로 가고, PR마다 라운드가 하나다. 수정 뒤 재검토는 앞 결과에 달려 있으니 섞지 않는다.
2. 리뷰어는 되도록 라운드끼리 겹치지 않게 고른다. 워커는 한 번에 한 건만 처리한다. 저자 제척,
   keyring 등록, 레인별로 다른 리뷰어 규칙은 PR마다 그대로 지킨다.
3. **승인은 목록 하나로 받는다.** 선택지 한 줄에 PR 번호·head·레인별 리뷰어를 모두 적는다.
   - 목록에 없는 라운드는 보내지 않는다. 나중에 준비된 PR을 끼워 넣지 않는다.
   - 승인 뒤 head나 리뷰어가 바뀐 PR은 빼고 다시 승인받는다. 목록의 나머지는 보낸다.
   - 머지와 크로스계정 승인은 묶지 않는다.
4. manifest마다 최상위에 `"subject": "jinwon-int/nclex#<n>"`을 넣고 브로커 호스트에서 보낸다
   (a2a-nexus 체크아웃 `8fc5f328` 이후). 하나라도 잘못되면 아무것도 나가지 않는다.
   ```bash
   node scripts/a2a-dispatch-round.mjs --manifest pr<a>.json --manifest pr<b>.json --dry-run
   ```
   실제 발송은 §4-3의 명령에 `--manifest`를 여러 번 준다.
   `NOT STARTED`는 브로커 문제로 멈춘 라운드다. 원인을 확인하고 같은 명령을 다시 실행한다.
5. 그 뒤는 PR마다 따로 진행한다. 한 PR의 BLOCK이 다른 PR을 막지 않는다. 처음 다섯 묶음은
   전체 시간과 라운드별 시간의 합, 실패한 레인 수를 a2a-nexus #2669에 적는다(노드 이름 제외).

### 4-3. 보내고 끝까지 기다리기 + 시간표 (a2a-nexus #2669)

terminology와 content 라운드 모두 같다. 체크아웃은 a2a-nexus `b1ce03ea` 이후여야 한다.

1. manifest를 브로커 호스트로 옮길 때는 `scp -p`를 쓴다. 파일의 저장 시각이 「보내기 전」
   시간의 시작점이라, `-p` 없이 옮기면 승인 대기가 사라져 보인다. 승인 뒤에 파일을 다시
   저장하지 않는다.
2. 브로커 호스트에서 분리 실행한다(`<w>`는 디스패치 작업장, `<r>`는 라운드 이름):
   ```bash
   (set -a; . /root/.a2a-broker-edge.env; set +a; umask 077; nohup node scripts/a2a-dispatch-round.mjs \
     --manifest <w>/<r>.json --wait --tasks-dir <w>/<r>-out --json > <w>/<r>.result.json 2> <w>/<r>.log &)
   ```
   진행은 `<r>.log`에 상태가 바뀔 때마다 한 줄씩 남는다. `<r>.result.json`이 채워지면 끝난 것이다.
   중간에 끊겼으면 같은 명령을 다시 실행한다. 이미 만든 레인은 새로 만들지 않고 이어서 기다린다.
3. **종료코드 1은 도구 오류가 아닐 수 있다.** BLOCK이나 실패한 레인이 있어도 1이다.
   `jq '.wait.rounds[] | {roundId, ready, missing}' <w>/<r>.result.json`으로 이유를 보고,
   `review_verdict_failed`면 §2-4를 따른다. `wait` 항목이 아예 없으면 발송이 덜 된 것이니
   `results`의 `failed` 레인부터 본다.
4. `<r>-out/`에 레인별 전체 태스크 JSON이 있다. §5의 receipt는 여기서 만든다. 프롬프트와
   결과가 들어 있으니 그 호스트 밖으로 옮기거나 붙여 넣지 않는다.
5. **처음 20개 라운드는 시간표를 모은다.** 아래 출력만 a2a-nexus #2669에 코멘트로 올린다.
   레인 이름, 상태, 초 단위 시간만 나온다. 노드 이름과 PR 번호를 덧붙이지 않는다.
   ```bash
   jq -r '.wait.rounds[].lanes[] | [(.id|split(":")|last), .status, ((.beforeSendMs,.queueMs,.workMs,.modelMs,.detectMs)
     | if . == null then "-" else (./1000|round) end)] | @tsv' <w>/<r>.result.json
   ```
   칸 순서: 레인 · 상태 · 보내기 전 · 줄 서기 · 작업 · 모델 · 알아채기.
   코멘트가 20개 모이면 더 올리지 않는다.

## 5. receipt 게시와 마감

1. 각 PASS 태스크의 전체 JSON에서 receipt 구성:
   `{task_id, head_sha, signed_head_prefix(=head 전체), lane, reviewer_node,
   author_node, result(<브로커 result 원본, provenance 포함>)}`.
   게시하기 전에 서명된 note의 기록 줄 수를 센다. `content_clinical`과 `evidence_adversarial`은 문항
   수와 같아야 한다. `high_risk_safety`에는 이 기록이 필요 없다(nclex `tools/ko_explanation.js`의
   `REVIEW_LANES`).
   ```bash
   jq -r '.[] | [(.id|split(":")|last), .status, ([.result.validations[]? | select(.kind=="review") | .note
     | split("\n")[] | select(startswith("KO-EXPLANATION-V1 "))] | length)] | @tsv' <w>/<r>-out/*.tasks.json
   ```
   모자라면 게시하지 않는다. 서명된 결과는 고칠 수 없다. packet 문구를 고쳐 같은 head에서 **그 레인만**
   다시 받는다. 재발송도 디스패치라서 승인 규칙은 같다. 다시 받은 판정이 BLOCK이면 그 판정을 따른다.
2. PR 코멘트에 ```json 펜스로 게시 → `a2a-receipts` 워크플로가 keyring 검증 후
   commit status `a2a/receipts`를 exact-head에 투영. 확인:
   `gh api repos/<r>/commits/<head>/status`.
3. `success: "signed receipts complete: N lane(s), N reviewer(s), exact-head"`
   확인 후 **머지는 별도 사용자 승인**. main에 머지 큐가 활성돼 있어(ruleset
   merge-queue-main, 2026-09-13) 승인 후 **enqueue로 착지**한다 — `gh pr merge
   --squash`와 relay merge helper는 "The merge strategy for main is set by the
   merge queue"로 거부된다:

   ```bash
   pr_id="$(gh pr view <n> --repo <owner>/<repo> --json id --jq .id)"
   head_sha="<승인받은 40자리 head>"   # 여기서 다시 읽지 않는다 — 리뷰가 본 그 head로 고정
   gh api graphql \
     -f query='mutation($id:ID!,$head:GitObjectID!){enqueuePullRequest(input:{pullRequestId:$id,expectedHeadOid:$head}){mergeQueueEntry{position state}}}' \
     -f id="$pr_id" -f head="$head_sha"
   gh pr view <n> --repo <owner>/<repo> --json state   # MERGED 폴링(실패 시 큐에서 축출)
   ```

   a2a/receipts는 group head에도 재투영된다(a2a-receipts.yml merge_group 분기,
   #535) — 큐가 이를 기다린 뒤 squash 착지. exact-head 원칙 불변: 승인 시점 head ==
   enqueue 시점 head(그 사이 푸시되면 재승인). 인프라 경로(.github 등)는 gate가
   아니라 ruleset이 관리하며 실패 시 ruleset 삭제가 롤백이다.

## 안전 규칙

- edge secret·토큰 값 출력/복사/이동 금지. 원격 브로커 작업은 그 노드에서 실행.
- head 동결 후 sync push 금지(모든 PASS 무효). 리베이스는 디스패치 전에만.
- 충돌·base 어긋남으로 `main`을 병합했다면 3레인을 다시 보내기 **전에** Family Wiki 런북 `pages/runbooks/nclex-content-pr-merge-continuity`(병합 연속성·디스패치 전 충돌 점검)를 확인한다 — main 병합만 있었다면 이전 receipt가 유효할 수 있다.
- 이 파이프라인은 GitHub 머지 승인·면허 RN 검토를 대체하지 않으며
  `source.verified=false`·paid-pool 자격 불변.
