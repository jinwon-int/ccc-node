# Fleet alert bot (`@fleet-alerts`) — relay host side (#2182)

Every node's Matrix frontend used to post its push spool (self-update,
agent-cron, fleet-watch, health alerts) into the owner's direct room **as the
agent**, between the agent's own progress bubbles. With the bridge's relay
mode (`CCC_PUSH_FLEET_RELAY_URL`, see `docs/matrix-frontend.md`) each node
sends those records here instead, and one dedicated bot posts them into a
single **🔔 플릿 알림** room. Agent rooms stay quiet.

```
node bridge (matrix unit, relay mode)
  └─ signed POST /v1/alerts ──▶ fleet_alerts_receiver.py  ──▶ owner-only SQLite queue
                                 (Tailscale bind, HMAC,          /var/lib/fleet-alerts/queue
                                  per-node secret = allowlist)         │
                                                              fleet_alerts_sender.py
                                                                (@fleet-alerts, E2EE, send-only)
                                                                        ▼
                                                              owner room "🔔 플릿 알림"
```

Telegram delivery is unchanged (stage 2).

**「한데」 lane (#2413 / family-messenger#460).** The owner is moving the fleet
alert room from Matrix to 「한데」. `fleet_alerts_sender_hande.py` is a second,
independent drain of the same queue: an `AFTER INSERT` trigger mirrors every
enqueued alert into `hande_alerts`, and the lane hands each row to a dedicated
relay bot (`native-mls-bot … steward <device> --responder-unix <sock>`) as a
FLEET-WORKER `notice` frame over a Unix socket. During the transition both
senders run (every alert in both rooms); afterwards the Matrix sender is
retired — the 「한데」 lane's opt-in `--close-source` takes over closing queue
rows and running the tier policy. See "「한데」 lane" and "Retiring the Matrix
sender" below.

## Files

| File | Role |
|---|---|
| `fleet_alerts_receiver.py` | HTTP receiver: verifies `X-Fleet-Node` / `X-Fleet-Timestamp` / `X-Fleet-Signature`, enforces the per-node secret allowlist, replay skew and body cap, queues the formatted text in the report layout below (#3064). stdlib only. |
| `fleet_alerts_sender.py` | Matrix transport (ccc-node `MatrixTransport`) draining the queue into the one configured room with a stable txn id; inbound is read only for exact `ok/hold <id>` replies, nothing is ever executed. Needs the bridge venv's matrix extra. |
| `fleet_alerts_sender_hande.py` | 「한데」 lane: mirror table + trigger on the queue (`--install-only` / `--uninstall` / `--status`), Unix-socket FLEET-WORKER port for the relay bot (answers `turn` with an empty result, pushes paced `notice` frames with an `id` and drops a row only on the bot's `notice_ack`, family-messenger#703; `--no-notice-ack` = old write-then-delete). stdlib only. |
| `fleet_alerts_reply.py` | Stage 3: deterministic `ok/hold <id>` parser, reply receipt + `ack` row; used by the Matrix sender (admitted owner text) and the 「한데」 lane (owner-device `turn` frames). |
| `fleet_alerts_policy.py` | Tier policy (stage 2): info digest at 09:00 KST, action/critical re-notify at 15 min / 1 h / 4 h (2nd/3rd not 00–07 KST, #2674) until a reply or a `resolved` receipt; derived `digest`/`renotify` rows, `meta` table for the digest day. Pure queue operations, no network. |
| `fleet_alerts_receipt.py` | Operator read of one alert's receipts by alert id or txn (local, metadata only, exit 3 when unknown). |
| `fleet_alerts_outbox.py` | Shared owner-only queue (0700 dir, 0600 files, flock, dedup fingerprint window, bodies wiped on delivery; v2: `alert_id`, `tier`, `receipts` — migrated in place on first open). |
| `*.service.example` | systemd units for both processes. |
| `fleet_alerts_test.py` / `fleet-alerts.test.sh` | Hermetic tests (bridge client ↔ receiver round trip included). |

## Stored text: report layout (#3064)

A ccc-node spool notice (first line `🔔 ccc-node [Event] · node`) is stored as a
small report, so an alert the owner forwards to a node's room says how urgent
it is and when it happened before the output:

```
[<label>] #<id> 🔔 ccc-node [AgentCronRun] · node-a     ← unchanged, byte for byte
등급: notice · 시각: 2026-12-07 09:00:00 KST            ← item line: tier · record ts in KST

agent-cron task … finished with execution status=failed
exitCode=127
```

- The first line and the trailing ok/hold block do not move: alert-refs-v1
  (「한데」), the digest header rule and the reply card read them.
- The notice's trailing timestamp line is removed only when it is the same
  instant as the record's `ts` (it moved into the item line). Without a
  timezone-aware `ts` the item line is `등급: <tier>` alone and the text's own
  last line stays.
- Any other text (no notice header) is stored as sent. If the item line would
  push the stored body over `MAX_BODY_BYTES` + slack, the node's own text is
  kept — the layout never costs an alert.
- The digest treats the item line as bookkeeping (`fleet_alerts_policy._NOISE_RE`),
  so digest lines read as before.
- Rows queued before the change keep their old text; nothing is migrated.

## Contract (`ccc.fleet-alert.v2`, v1 accepted)

`POST /v1/alerts`, JSON body built by `bridge/core/fleet_alert_relay.build_payload`;
signature `sha256=HMAC-SHA256(secret, "<unix-ts>." + body)`.

**v2 (#2413, field-additive).** The body carries `tier` — `info` (default) /
`notice` (#2628: an owner-personal notice that should arrive now, nobody needs
to act) / `action` (a person should look) / `critical` — and the receiver accepts both
`ccc.fleet-alert.v1` and `.v2` (an old node simply sends no tier → `info`).
Every queued alert gets a 6-char **alert id** (base36, derived from the txn,
unique in the queue) that the owner can quote back (`ok <id>` / `hold <id>`,
later stage); the queued text starts with `[<name>] #<id> …`. Each channel
records a **delivery receipt** in the queue: the Matrix sender's event id
(`matrix-event`, strong) and the 「한데」 lane's hand-off (`socket-write`, weak),
replaced by `hande-ack` (strong, ref = relay seq) once the relay bot acks the
notice (family-messenger#703) or by `hande-dropped` (ref = nack reason) when
the bot refuses it for good. `notified` = at least one strong receipt;
an `action` alert without one must be treated as *not* notified (fail-closed
for L2 pre-notification, a2a-nexus#2317). Read receipts on the relay host:

```bash
python3 fleet_alerts_receipt.py --queue /var/lib/fleet-alerts/queue <alertId|txn>
# → {"alert_id":…,"tier":…,"node":…,"event":…,"receipts":[{"channel","kind","ref","at"}…],"notified":bool}
```

Producers set the tier in the spool record (`tier` key): agent-cron marks a
non-success run and the failure alarm `action`, a success notice `info`;
a task with `failureTier: info` (ccc-node #2559, edge-triggered watches whose
non-zero exit is the notice) marks its non-success runs `info` too, and
`failureTier: notice` (ccc-node #2654) marks them `notice` (at once, no digest,
no re-notify); the alarm stays `action` either way. Records without the key are
`info`.

### Receipt read-back (`ccc.fleet-alert-receipt.v1`, #2137)

The receiver also serves **`GET /v1/receipts/<alertId|txn>`** on the same
bind, for the delegated-approval flow (a2a-nexus#2317 Q1: an `action` alert
that was *notified* and answered `ok <id>` is the owner's lightweight
approval; anything else is "not approved"). Same three headers; the signed
bytes are the request line **`"GET <path>"`** (`fleet_alert_relay.canonical_get`),
so a POST body signature never opens a read. Rules:

- A node reads **only alerts it posted itself** (`alerts.node` = signed node).
  Another node's alert and an unknown id are both `404 {"error":"unknown"}`.
  Read access = post access: a secret file under `--secrets-dir`, nothing else
  to configure. A broker that should read its own alerts gets its own node
  name and secret through the normal provisioning step below.
- `200` body = `fleet_alerts_outbox.receipt_view`: `schema`, `alert_id`, `txn`,
  `tier`, `node`, `event`, `created`, `notified` (strong receipt exists),
  `notified_at`, `reply` (`{"decision":"ok"|"hold","channel":…,"at":…}` or
  `null`), `renotified`, `digested`. **Never** the alert text, Matrix event
  ids, owner device ids or the per-channel receipt list — the local
  `--queue` read keeps those for the operator.
- `400 bad-key` (not a 6-char id / `fleet-…` txn), `401`/`403` as for POST,
  `503` when the queue is unreadable.

Client: `FleetAlertRelay.get_receipt(key)` (`None` on 404, `RelayRejected` for
a final refusal or a malformed answer, `RelayError` when unreachable — for an
approval decision both mean *not notified*). From a node's shell:

```bash
python3 fleet_alerts_receipt.py --relay-url "$CCC_PUSH_FLEET_RELAY_URL" --node <node> \
    --secret-file "$CCC_PUSH_FLEET_RELAY_SECRET_FILE" <alertId>
# exit 0 found · 3 unknown/not yours · 4 refused · 5 unreachable
```

**Delivery policy per tier (stage 2, `fleet_alerts_policy.py`, run before every
round by the Matrix sender — and by the 「한데」 lane under `--close-source`;
`tick` holds a non-blocking `policy.lock` in the queue directory, so two lanes
never run it at once):**

| tier | leaves the queue | re-notify |
|---|---|---|
| `info` | held; one **digest** row per day at **09:00 KST** (`📋 플릿 알림 다이제스트 <date> — info N건 · K종`; grouped by event as `■ <event> N건 (node counts)`, groups with a problem signal first; each item `• HH:MM #id <label> <first content line>` plus up to 2 `└` detail lines, problem lines first — the ccc-node `🔔` header line and run-id/timestamp/URL bookkeeping are dropped; a group shows its 3 most relevant items then `… 외 N건`; the whole text stays ≤ 7000 bytes (「한데」 cap 8000) by dropping detail lines, then items, then trailing groups); held rows get a `digested` receipt pointing at the digest id | — |
| `notice` | at once (both rooms — the 「한데」 mirror copies every non-`info` insert) | **never**; not an `ok/hold` target (#2628) |
| `action` | at once | up to **3 times** (#2674): 15 min, 1 h and 4 h after delivery, once the row has a strong receipt (`matrix-event` or 「한데」 `hande-ack`) — a derived `⏰ 재통지 k/3 #id …` row each. The chain stops on a `reply` receipt (`ok/hold <id>`) or a `resolved` receipt (below). The 2nd/3rd one never goes out 00:00–07:00 KST: it waits for 07:00, and the 3rd keeps its 3 h gap after the 2nd's due time (15 min / 1 h / 4 h by day; e.g. 23:30 → 23:45, 07:00, 10:00). |
| `critical` | at once | like `action`, `🚨` |

**Resolving an alert (#2674).** A sender can say, inside its own alert text,
which condition an alert opens and which earlier condition it clears:

```
@fleet-alert opens=fw:<node>:<channel>:<since>
@fleet-alert resolves=fw:<node>:<channel>:<since>
```

The receiver strips these lines from the text the rooms show and stores the
keys (`conditions` table). A `resolves` key gives every still-open alert **of
the same sending node** that `opens` the same key a `resolved` receipt, which
ends its re-notify chain; an alert that only resolves (no `opens`) is never
re-notified itself. Nothing is inferred from free text — no marker, no link,
and the alert keeps re-notifying. Emitters today: `fleet_watch_state.py`
(fleet-watch NEW/STILL open `fw:<node>:<channel>:<abnormalSince>`, the
matching RECOVERED resolves it) and agent-cron alarms (`ac:task|node|dead:<id
digest>:<alertedAt>`, the "cleared" notice resolves it). Keys are split with
`:` because the owner spool masks any 24+ char run of `[A-Za-z0-9_./+=-]`.

When a non-info alert resolves action/critical alerts the owner has not
answered yet, its text gets one more line, `해결된 알림: #<id>, #<id>`
(above its own ok/hold block). 「한데」 reads that line and closes those cards
(family-messenger#1269). An info alert reaches the room only inside the daily
digest, so it does not carry the line and those cards stay open until answered.

**Replies (stage 3).** The owner answers an alert by writing exactly
`ok <id>` or `hold <id>` in either room. Action/critical alerts and their
re-notify rows end with a `[답변 필요] 하나만 선택` block (`1. ok <id>` /
`2. hold <id>`, #2700): 「한데」 draws it as a single-choice card whose
[보내기] sends the one line `1. ok <id>`, which the parser accepts like the
typed form (Matrix shows a plain numbered list). One `(권장)`/`(recommended)`
tag right after the number is also accepted (`1. (권장) ok <id>`), because
agents relaying the card mark their recommended option that way (#2782) and the
owner echoes it back verbatim; anywhere else the tag still rejects the line.
The Matrix sender reads it through
the transport's normal admission (owner sender, decrypted text, verified
pinned device); the 「한데」 lane reads it from the relay bot's `turn` frame
(`sender` = `@<device>:hande`, MLS-authenticated — devices of the owner actor
only, peer-bot turns ignored). Parsing is a regular expression, never a
model, so text inside an alert body cannot pass as a reply, and a reply only
writes a `reply` receipt (which stops the re-notify chain) and queues a short
`ack` row (`✅ #id ok 접수 HH:MM — <who> (<channel>)`, `⏸` for hold) that both
rooms show. Unknown ids and non-actionable rows (info/digest/derived) get an
`ℹ️`/`❓` ack instead. The first reply stands; later ones are acknowledged as
`already`. For the 「한데」 room the bot must run that room in **`agent` mode**
(alert mode never turns room messages into frames; the mode is the bot's
local `<room>.mode`, other bots are unaffected).

Derived rows carry internal tiers `digest` / `renotify` / `ack` that a node payload
can never set (`normalize_tier` maps unknown values to `info`). The 「한데」
mirror copies every non-`info` insert, so both rooms show the same thing: the
digest and the re-notify rows, never a held info alert. The daily digest is
made from the relay host's clock (`Asia/Seoul`); a day with nothing held is
recorded so the check stays cheap. Policy errors are logged and never block
`action`/`critical` delivery.

| Response | Meaning | Node side |
|---|---|---|
| `202 {"accepted":true,"txn":…,"duplicate":bool,"alertId":…,"tier":…}` | queued (or already queued inside the dedup window — same alertId) | archive record |
| `401` missing headers / bad timestamp / stale (> `--skew`, default 300 s) / bad signature | final | archive record |
| `403` node not in `--secrets-dir` (or its secret file unsafe) | final | archive record |
| `400` bad JSON / schema / `node` ≠ header / empty or oversize `text` | final | archive record |
| `413` body > `--max-body` (default 64 KiB) | final | archive record |
| `503` queue unwritable | transient | keep record, retry |

`GET /healthz` → `200 {"ok":true}` (no auth, body-free). Logs never contain
alert text — only node, event, txn and refusal reason.

**Sender prefix.** Every queued alert starts with `[<name>] ` so the owner sees
which agent it came from in the first line. `<name>` comes from the optional
`--labels` JSON file (`{"<node>": "<agent display name>"}`, kept on the relay
host — fleet names stay out of the repo); unknown nodes show their node id.
The file is re-read when it changes (no restart).

## Provisioning (one-time, owner approval; never record secrets in docs)

1. **Secrets.** On the relay host: `install -d -m 0700 /etc/fleet-alerts/nodes`.
   For each node generate a random secret (`openssl rand -hex 32`) and store it
   **twice**: `/etc/fleet-alerts/nodes/<node>` (0600) on the relay host and
   `~/.config/ccc-node/fleet-alert-relay.secret` (0600) on the node. The file
   name on the relay host is the node name the bridge sends
   (`CCC_PUSH_FLEET_NODE`, default `CCC_NODE` or the short hostname). A node
   without a file is refused (403); removing the file revokes it; replacing
   both files rotates it — no restart needed on the relay host.
2. **Receiver.** `install -d -m 0700 /var/lib/fleet-alerts`; copy
   `fleet-alerts-receiver.service.example` to `/etc/systemd/system/`, set the
   Tailscale bind, `systemctl enable --now fleet-alerts-receiver`; check
   `curl -s http://<bind>/healthz` from a node.
3. **Bot account.** Create a non-admin account `fleet-alerts` on the family
   homeserver (admin room `users create-user fleet-alerts`; password file
   0600, not printed), display name **🔔 플릿 알림**. Log in from the relay
   host to obtain `access_token` / `device_id`.
4. **Config.** `/etc/fleet-alerts/matrix.json` (0600): the usual Matrix
   config (`docs/matrix-frontend.md`) with `state_directory` =
   `/var/lib/fleet-alerts/matrix`, the owner's pinned devices (same set as
   the other bots), **exactly one** room in `rooms`, no family section.
5. **Room.** Run the sender once with `--initialize`, create the encrypted
   private room **🔔 플릿 알림** (bot + owner only), put its id in `rooms`,
   `systemctl enable --now fleet-alerts-sender`.
6. **Canary, then rollout.** Enable relay mode on one node first
   (`CCC_PUSH_FLEET_RELAY_URL=http://<bind>/v1/alerts`,
   `CCC_PUSH_FLEET_RELAY_SECRET_FILE=…` in the matrix unit's drop-in, idle
   restart), confirm one alert arrives in the room as the bot and nothing in
   the agent room, then repeat per node.

Owner-personal notices (important mail, schedule brief) can stay in the
node's own agent room: set `CCC_PUSH_FLEET_RELAY_DIRECT_EVENTS` to their
record `event` values on that node (#2227, see `docs/matrix-frontend.md`).
Its default is `SelfUpdate` (#2242): self-update notices go to each node's
own room, not this room. An explicit list replaces the default, so include
`SelfUpdate` in it to keep that.

Rollback per node = unset `CCC_PUSH_FLEET_RELAY_URL` and restart the matrix
unit (records go back to the owner room as before). The queue and the
bot's encryption state are never deleted or auto-reinitialised.

## 「한데」 lane

Prerequisites live in family-messenger#460 and are installed separately
(each step is an operator decision): a relay bot device enrolled for actor
`fleet-alerts`, the 「한데」 fleet alert room (bot-to-bot allowed room, #425),
and the bot unit (`native-mls-bot <relay-url> steward <device> --identity-file
… --rooms-dir … --access-jwt-file … --responder-unix /run/fleet-alerts/responder.sock`)
running as the user named in `--socket-owner` **with
`NATIVE_MLS_BOT_ROOM_FRAMES=1`** — an alert-mode room accepts `notice` frames
only on the `--room-frames` wire; on the single-room wire the bot drops them
(`agent_outbound_dropped`). Device naming: the bot posts its actor as the
device id up to the first hyphen and the relay checks it against the policy
actor (`commit_actor_mismatch` otherwise), so use a hyphen-free actor such as
`fleet` / device `fleet-bot`. Then:

1. `python3 fleet_alerts_sender_hande.py --queue /var/lib/fleet-alerts/queue --install-only`
   — adds `hande_alerts` + trigger `hande_mirror` under the queue lock. The
   receiver and the Matrix sender are not modified; alerts enqueued before this
   step are not mirrored.
2. Copy `fleet-alerts-sender-hande.service.example` to `/etc/systemd/system/`,
   set `--room` to the relay room id, `systemctl enable --now fleet-alerts-sender-hande`.
   Keep `RuntimeDirectoryMode=0755`: the bot user must traverse
   `/run/fleet-alerts` (the socket itself stays 0600).
3. Canary: one alert must appear in **both** rooms; `--status` shows the mirror
   backlog (0 when drained).

Delivery semantics (family-messenger#703): each `notice` frame carries
`"id"` (the row's txn, or `hande-<row id>`), and the mirror row stays until the
bot answers on the same connection. One notice is in flight at a time, so
order is preserved.

| bot answer | lane |
| --- | --- |
| `{"type":"notice_ack","id":…,"seq":N}` | row deleted, `hande-ack` receipt (strong) |
| `notice_nack` `rate` | row kept, resent after ~60 s |
| `notice_nack` `relay` · `conflict` · `client_id_reuse` | row kept, resent on the next round (or the next connection) |
| `notice_nack` any other reason | reason logged (never the body), row deleted, `hande-dropped` receipt |
| none yet | wait — never resent on the same connection (the bot is still retrying its relay POST); a warning after 5 min |

If the connection ends before the answer, the unacked row is resent first on
the next connection (at-least-once: a bot crash after its relay POST but
before the ack can post it twice). `--no-notice-ack` restores the old
behaviour for a bot without acks — no `id`, the row is deleted once its frame
is written, so a bot crash between the write and its relay POST can lose that
one 「한데」 copy (Matrix is unaffected). Rows older than 24h are dropped (a
stopped lane is not an archive). The lane never posts
on its own behalf in reply to room traffic: every `turn` gets an empty
complete `result`, approve/deny/tool frames are ignored, no AI runtime.

Rollback: `systemctl stop fleet-alerts-sender-hande`, then `--uninstall`
(drops trigger + table). Pausing only: stop the unit — mirror rows wait up to
24h.

### Retiring the Matrix sender (`--close-source`)

Without the flag only the Matrix sender closes a queue row (`delivered` + body
wiped) and only its loop runs `policy.tick` (09:00 digest, re-notify), so
stopping it alone would leave every alert body in the queue and stop both.
`fleet_alerts_sender_hande.py --close-source` (ack mode only, **off by
default** — deploying the code changes nothing) takes both jobs over:

| event | `alerts` row |
| --- | --- |
| `notice_ack` | closed: `delivered`=now, `event_id` `hande:<notice id>`, body wiped (`hande-ack` receipt as before) |
| dropping `notice_nack` | closed as `hande-dropped:<reason>` (no strong receipt → never re-notified) |
| `rate` / `relay` / `conflict` / `client_id_reuse` nack | stays open, resent as before |
| non-`info` row older than 24h without a mirror row | closed as `hande-expired` |
| row the Matrix sender already closed (`$event`) | left as it is |
| `info` row | never closed here — held and closed by the digest (`digested`), as with Matrix |

The lane also runs `policy.tick` once per poll while the bot is connected; the
digest and re-notify rows it makes are non-`info` inserts, so the mirror
delivers them to 「한데」. Re-notify accepts `hande-ack` as the strong receipt
(one candidate per alert even with both receipts).

Cut-over (each step a separate owner decision): (1) add `--close-source` to the
`fleet-alerts-sender-hande` unit and restart it; (2) stop and disable
`fleet-alerts-sender` (and drop it from the host's self-update restart list).
Between (1) and (2) both lanes tick; `policy.lock` lets one of them run each
round, so no second digest or re-notify is made. A row this lane closes first
is no longer sent to Matrix (the Matrix sender only sends `delivered IS NULL`
rows) — that is the intended direction. Rollback: remove the flag and restart
the lane; re-enabling `fleet-alerts-sender` resumes Matrix delivery for rows
that are still open (rows already closed by 「한데」 are not re-sent to Matrix).

## Operations

- Pending backlog: `python3 -c 'import fleet_alerts_outbox as o; print(o.pending_count("/var/lib/fleet-alerts/queue"))'`
  from `scripts/fleet-alerts` (the receiver keeps accepting while the
  sender is down; the sender drains in order on return).
- `systemctl stop fleet-alerts-sender` pauses Matrix delivery without losing
  alerts (the 「한데」 lane keeps draining its own mirror and vice versa); `stop fleet-alerts-receiver` makes nodes keep their records (503 /
  unreachable are transient for the bridge).
- The code runs from `/opt/ccc-node`; a self-update changes it on disk but
  both processes pick it up only on their next restart.
