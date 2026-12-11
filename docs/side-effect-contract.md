# 외부 부수효과와 복구 계약

`architecture/side-effect-contract-v1.json`이 외부 효과의 canonical inventory다.
각 operation은 코드의 `ccc-side-effect` marker 및 구현 symbol과 결합되고,
idempotency·retry·ambiguous outcome·reconcile·compensation·audit·approval 경계를
typed enum과 bounded metadata로 선언한다. 계약은 token, credential, raw payload,
runtime state를 저장하지 않는다.

`scripts/ccc_side_effect_contract.py`는 Git-tracked regular Python/shell source만
검사한다. 코드 marker와 inventory가 어느 방향으로든 어긋나거나, non-idempotent
효과가 safe retry를 주장하거나, policy에서 계산한 recovery action과 표가 다르면
operation과 규칙만 출력하고 fail closed한다.

```bash
python3 scripts/ccc_side_effect_contract.py --repo-root .
```

recovery drill은 외부 네트워크 대신 in-memory fake sink를 사용한다. native key는
같은 key의 두 번째 attempt를 한 effect로 축약하고, local-ledger 또는 무키 효과의
ambiguous window는 계약대로 reconcile/manual/compensation에서 멈춘다. 이 검사는
exactly-once를 주장하지 않으며 실제 Telegram, self-update를 실행하지 않는다.

아래 두 표는 JSON에서 생성된다. 직접 수정하지 않고 contract를 변경한 뒤
`--render-document` 출력으로 함께 갱신한다.

<!-- ccc-side-effect-contract:begin -->
### External-effect inventory

| Operation | Owner | Idempotency / key | Retry | Ambiguous window | Reconcile | Compensation | Audit | Approval boundary | Implementation |
|---|---|---|---|---|---|---|---|---|---|
| `telegram.send_text` | bridge delivery | none: `none` | conditional | request accepted before response or process exit before caller ACK | manual | delete | body-free bridge diagnostics and Telegram receipt when returned | authorized bridge delivery path | `bridge/utils/tg_robust.py::send_with_retry` |
| `self_update.apply` | pre-approved node maintenance | local-ledger: `old and new commit SHA plus installer generation stamps` | conditional | repository or installed artifacts changed before terminal audit | query | restore-snapshot | body-free self-update audit record and notification result | reviewed procedure plus operator-owned service allowlist | `scripts/ccc-self-update.sh::<top-level>` |
| `agent_cron.spool_notify` | agent-cron owner notification | local-ledger: `agent-cron:<task-id>:<run-id>:<status>` | conditional | spool file created before lastRunAt/runHistory ACK | receipt | delete | body-free spool path and redacted owner text envelope | notify=owner (alias telegram-owner) or allowlisted telegram-chat | `scripts/agent_cron.py::write_owner_spool` |
| `agent_cron.failure_alarm` | agent-cron consecutive-failure owner alarm | local-ledger: `agent-cron-alarm:<task-id>:<run-id>:<counter>=<reason>` | conditional | failure-alarm.json already marks the alert sent when the spool file is created, so a spool failure loses that one alert instead of repeating it | receipt | delete | body-free spool path plus failure-alarm.json counters (counts, enum class, task ids, timestamps) | owner-only recipient; on by default for every task, opt out with failureAlertAfter=0 or CCC_AGENT_CRON_FAILURE_ALERT_AFTER=0 | `scripts/agent_cron.py::record_failure_alarm` |
| `agent_cron.dead_lock_alarm` | agent-cron dead-holder lock skip owner alarm | local-ledger: `agent-cron-alarm:<task-id>:dead-lock-<holder-run-id>:dead-lock=<reason>` | conditional | failure-alarm.json deadLocks already marks the alert sent when the spool file is created, so a spool failure loses that one alert instead of repeating it | receipt | delete | body-free spool path plus failure-alarm.json deadLocks counters (skipped-run count, holder run id, timestamps) | owner-only recipient; on by default after 3 skipped due runs, opt out node-wide with CCC_AGENT_CRON_DEAD_LOCK_ALERT_AFTER=0; never releases the lock | `scripts/agent_cron.py::record_dead_lock_skips` |
| `agent_cron.end_report` | agent-cron deadline end-report issue comment | local-ledger: `agent-cron:end-report task=<task-id> origin=<node-name-digest> deadline=<deadline-utc> (hidden marker line in the comment)` | conditional | comment accepted by GitHub before endReportedAt is written to tasks.json (gh timeout or non-zero exit after the request arrived, or a crash before the stamp) | query | delete | tasks.json endedAt/endReportedAt/endReportAttempts plus the tick's deadlineEnd.reports rows; the comment body is counts, ids and timestamps only (no prompt, argv, run output or node name) | opt-in per task: onEnd=report with deadline and trackingIssue (schema fail-closed); one comment on that issue through the scheduler account's gh login; at most 8 attempts; refused when the canonical redactor is unavailable or flags the body | `scripts/agent_cron.py::post_end_report` |
| `agent_cron.end_report_alarm` | agent-cron end-report posting failure owner alarm | local-ledger: `agent-cron-alarm:<task-id>:end-report-<attempt>:end-report=<reason>` | conditional | tasks.json endReportAttempts already counts the attempt when the spool file is created, so a spool failure loses that one alert instead of repeating it | receipt | delete | body-free spool path plus tasks.json endReportAttempts; alarm text is task id, issue reference, attempt, bounded error class and owner-redacted gh stderr | owner-only recipient; only for tasks that opted in with onEnd=report; fires on the 3rd failed posting attempt, on giving up after the 8th, and once as an info notice when it clears; ignores the task notify setting | `scripts/agent_cron.py::record_end_report_alarm` |
| `agent_cron.reservation_comment` | agent-cron deadline reservation issue comment | local-ledger: `agent-cron:reservation task=<task-id> origin=<node-name-digest> until=<deadline-utc> (hidden marker line in the comment)` | conditional | comment accepted by GitHub before reservationPostedAt is written to tasks.json (gh timeout or non-zero exit after the request arrived, a crash before the stamp, or the task removed and added again) | query | delete | tasks.json reservationDeadline/reservationRequestedAt/reservationPostedAt/reservationAttempts plus the tick's reservation.comments rows; the comment body is the task id, the deadline and fixed text (no prompt, argv, schedule, run output or node name) | opt-in per task: add/edit with a deadline still ahead and a trackingIssue record the request (no gh call); one comment on that issue through the scheduler account's gh login; at most 8 attempts, none past the deadline; refused when the canonical redactor is unavailable or flags the body | `scripts/agent_cron.py::post_reservation` |
| `agent_cron.reservation_alarm` | agent-cron reservation posting failure owner alarm | local-ledger: `agent-cron-alarm:<task-id>:reservation-<attempt>:reservation=<reason>` | conditional | tasks.json reservationAttempts already counts the attempt when the spool file is created, so a spool failure loses that one alert instead of repeating it | receipt | delete | body-free spool path plus tasks.json reservationAttempts; alarm text is task id, issue reference, declared deadline, attempt, bounded error class and owner-redacted gh stderr | owner-only recipient; only for tasks that requested a reservation comment; fires on the 3rd failed posting attempt, on giving up after the 8th, and once as an info notice when it clears; ignores the task notify setting | `scripts/agent_cron.py::record_reservation_alarm` |
| `external_wait.wake_resume` | bridge external-wait monitor | local-ledger: `registry pending-wake journal keyed by wait_id; terminal finish is journaled before any delivery` | safe | owner notice accepted by the push spool or continuation admitted before mark_wake persists, so a later drain may repeat it | query | none | external-wait registry wake record (delivered/resumed/skip_reason) plus body-free bridge diagnostics | auto-resume gate: resume_enabled flag, daily cap, and exact-head terminal pinning; gh transport stays read-only | `bridge/core/external_wait_monitor.py::ExternalWaitMonitor._deliver_wake` |
| `skill_autosave.sweep` | skill autosave cron sweep | local-ledger: `skill-autosave.seen and .notified ledgers keyed by transcript identity and growth snapshot` | conditional | auto-mode installer moved a passing draft before its post-hoc notice was queued or logged, leaving install state verifiable only via the installed-by ledger | manual | restore-snapshot | pending-skills queue, installed-by=autosave ownership ledger, rollback archive, and skill-autosave.log | approve mode by default installs nothing; auto install requires explicit mode opt-in plus the machine gate and daily cap in autoinstall.sh | `scripts/ccc-skill-autosave.sh::<top-level>` |
| `service_control.restart` | root-installed service restart wrapper | none: `none` | manual-only | systemctl accepted the restart before the unit reached its target state or the wrapper exited while the stop/start cycle was still in flight | query | none | wrapper stderr naming only the unit plus systemd journal records for the restarted unit | root-owned regular wrapper plus exact-unit allowlist /etc/ccc-node/service-control.allow (per-unit verbs; a bare entry allows restart and status) with no group/world writable paths | `scripts/ccc-service-control.sh::<top-level>` |
| `service_control.lifecycle` | root-installed service start/stop wrapper (#2892 B1) | none: `none` | manual-only | systemctl accepted the start or stop before the unit reached its target state or the wrapper exited while the job was still queued | query | none | wrapper stderr naming only the unit plus systemd journal records for the started or stopped unit | root-owned regular wrapper plus exact-unit allowlist /etc/ccc-node/service-control.allow where the unit line names start or stop explicitly, with no group/world writable paths | `scripts/ccc-service-control.sh::<top-level>` |
| `telegram.terminal_cleanup` | bridge lifecycle terminal-outbox drain | local-ledger: `task ledger terminal_op records keyed by task_id and journaled before the first Telegram call, with an attempts cap of 20` | safe | Telegram accepted the edit or delete before resolve_terminal_op could purge the outbox entry, so a later drain repeats it until BadRequest confirms an already-gone or unmodified state | receipt | none | body-free task ledger terminal_op attempts counter plus bridge debug diagnostics naming task ids only | automatic housekeeping limited to bot-authored status messages recorded in the task ledger; user content is never deleted | `bridge/core/bot_lifecycle.py::BotLifecycleMixin._drain_terminal_ops` |
| `telegram.external_wait_status` | bridge external-wait status projection | local-ledger: `status-messages.json entry keyed by user_id:chat_id holding the one live message id and a text hash; a matching hash is a no-op and edits or deletes only ever address the stored id` | safe | Telegram accepted the send before the message id was stored, so the next sync may post a second status message for the route; an edit or delete that landed before the store update is repeated until not-modified or not-found confirms the state | receipt | delete | body-free bridge debug logs naming the route and action kind only; status-messages.json holds message ids and a text hash, never wait summaries | automatic housekeeping limited to one bot-authored silent status message per conversation; user content is never edited or deleted | `bridge/core/bot_wait_status.py::BotWaitStatusMixin._sync_external_wait_status` |
| `matrix.external_wait_status` | bridge external-wait status projection (Matrix) | local-ledger: `status-messages.json entry keyed by user_id:chat_id holding the outbox row id until delivery, then the Matrix event id, plus a text hash; a matching hash is a no-op and edits or redactions only ever address the stored event` | safe | a crash between queuing the outbox notice and storing its row id leaves an untracked status message, so the next sync may queue a second one; an edit or redaction that landed before the store update is repeated harmlessly | receipt | delete | body-free bridge debug logs naming the route and action kind only; status-messages.json holds row or event ids and a text hash, never wait summaries | automatic housekeeping limited to one bot-authored status notice per conversation; user content is never edited or redacted | `bridge/core/matrix/wait_status.py::MatrixWaitStatusMixin._sync_external_wait_status` |

### Deterministic recovery matrix

| Operation | Before intent | Intent → call | Success → ACK | ACK → terminal | Duplicate/restart |
|---|---|---|---|---|---|
| `telegram.send_text` | safe-replay | safe-replay | manual-review | safe-replay | manual-review |
| `self_update.apply` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `agent_cron.spool_notify` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `agent_cron.failure_alarm` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `agent_cron.dead_lock_alarm` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `agent_cron.end_report` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `agent_cron.end_report_alarm` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `agent_cron.reservation_comment` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `agent_cron.reservation_alarm` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `external_wait.wake_resume` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `skill_autosave.sweep` | safe-replay | safe-replay | manual-review | safe-replay | manual-review |
| `service_control.restart` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `service_control.lifecycle` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `telegram.terminal_cleanup` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `telegram.external_wait_status` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
| `matrix.external_wait_status` | safe-replay | safe-replay | reconcile | safe-replay | reconcile |
<!-- ccc-side-effect-contract:end -->


초기 범위는 이슈 #872의 제안 순서에 따라 Telegram text delivery, Honcho distill
delivery, self-update apply였고, 이후 슬라이스가 agent-cron owner spool,
external-wait wake, skill-autosave sweep, lifecycle terminal-outbox cleanup,
service-control restart를 같은 marker와 policy gate로 추가했다. Honcho distill
delivery는 2026-09-01 Honcho 퇴역(#1436)으로 sink와 함께 inventory에서 제거됐다.
실제 Telegram 전송·드래프트 편집 중 전송 경로는 계속 `telegram.send_text`가
담당한다. callback query 직접 편집(단일 소유 symbol 부재), skill
install/rollback/archive 하위연산, GitHub write는 후속 inventory 확장 때 같은
방식으로 추가한다.
