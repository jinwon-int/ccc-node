# Matrix frontend (family messenger) — `CCC_CHANNEL=matrix`

Status: #1780 in progress. PR-1 (#1781) landed the transport-neutral seams;
PR-2 adds the frontend (`bridge/core/matrix/`); PR-3 is the seoseo cutover.

The Matrix frontend runs the **same** `ProjectChatHandler` as the Telegram
bridge — persistent per-room sessions, draft/interim progress, `/new /model
/effort /usage /skills /stop`, memory materializer, working state — behind the
E2EE Matrix transport ported from `jinwon-int/family-messenger`
(`scripts/fleet_matrix.py`, `fleet_core.py`, `fleet_matrix_state.py`). What
changed versus the family-messenger pilot bot ("fambot"):

| | fambot (family-messenger `fleet_worker`) | `CCC_CHANNEL=matrix` |
|---|---|---|
| brain | one Codex process per turn, JSON port | `ProjectChatHandler` in-process (as Telegram) |
| session | `session_id` per room, cold start each turn | warm `AgentSession` per room |
| progress | "작업을 시작했습니다" only | typing + interim/status notices + the Telegram session-start banner (`◐ CCC session started (<reason>)…`) whenever a turn opens a fresh provider stream |
| commands | `/cancel /ack /approve /deny` | + `/new /model /effort /usage /skills /stop` (`/ack` gate removed: interrupted turns end with a notice, like Telegram) + `/task_pause /task_resume /task_recover` (#1895, Danso long-task mode only) + `/history /resume` (#1895 PR-B) + `/continue` (#1825) + `/restart` (#2003) + `/waits /cancelwait` (#2004) + `/memory_promote` (#2004, audience-scoped memory only) + `/revert` (#2004, numbered text menu) |
| output | plain `m.text` | plain `body` + Matrix HTML `formatted_body` |
| E2EE / trust / room gate | fleet_matrix | same code, ported (fail-closed reasons unchanged) |

## Install

```sh
cd bridge && pip install -r requirements-matrix.txt   # matrix-nio[e2e] (needs libolm)
```

Telegram-only nodes never import `nio`; the transport imports it lazily.

## Configuration

Environment (same `.env` as the Telegram bridge may be reused; the Matrix
service overrides two keys in its unit):

| key | value |
|---|---|
| `CCC_CHANNEL` | `matrix` |
| `CCC_MATRIX_CONFIG_PATH` | private 0600 JSON (below) |
| `CCC_AGENT_PROVIDER`, `CCC_CODEX_*`, memory keys | as the Telegram bridge on the node |

`CCC_MATRIX_CONFIG_PATH` JSON — identical to family-messenger's
`/etc/family-matrix/config.json` minus the worker keys (`worker_argv`,
`worker_argv_family`, `remote_worker` are ignored on upgrade):

```json
{
  "homeserver": "https://matrix.example.invalid",
  "account": "@agent:matrix.example.invalid",
  "device_id": "AGENT_DEVICE",
  "access_token": "PRIVATE_TOKEN",
  "pickle_key": "GENERATE_A_PRIVATE_RANDOM_KEY_AT_LEAST_24_CHARACTERS",
  "state_directory": "/var/lib/family-matrix-pilot",
  "owner": "@owner:matrix.example.invalid",
  "rooms": ["!PRIVATE_ROOM:matrix.example.invalid", "!FAMILY_ROOM:matrix.example.invalid"],
  "devices": {"OWNER_DEVICE": {"ed25519": "43_BASE64_CHARACTERS", "curve25519": "43_BASE64_CHARACTERS"}},
  "family_rooms": ["!FAMILY_ROOM:matrix.example.invalid"],
  "family_users": ["@dad:matrix.example.invalid"],
  "family_devices": {"@dad:matrix.example.invalid": {"DAD_DEVICE": {"ed25519": "…", "curve25519": "…"}}},
  "not_before_ms": 1788825600000,
  "mention_aliases": ["seoseo"],
  "wake_words": ["서서", "서서야"],
  "turn_timeout_minutes": 360,
  "conversation_hold_minutes": 10,
  "identities": {"@owner:matrix.example.invalid": {"master": "43_BASE64_CHARACTERS"}}
}
```

The frontend also consumes the channel-neutral push spool
(`CCC_PUSH_SPOOL`, default `~/.claude/state/telegram-spool`) when
`CCC_PUSH_ENABLED` is set for the **matrix service** — self-update,
fleet-alert and agent-cron records are delivered to the owner's direct
room (fallback: family room) with the same dedup/rate/archive semantics
as the Telegram notifier. On a node running both frontends, set the
override on each unit (`Environment=CCC_PUSH_ENABLED=true` on the matrix
unit, `=false` on the telegram unit) so exactly one process consumes the
spool; real environment beats the shared `.env`.

**When you turn one frontend's push off, the remaining consumer must drain
the writers' directory.** Cron and hook writers (self-update, skill
autosave, PR status poll, agent-cron, security audit, `notify.sh`) use
`${CCC_PUSH_SPOOL:-<state>/telegram-spool}` from *their own* environment,
which normally does not carry a unit's override. If the matrix unit
consumes a different directory (for example an overridden
`CCC_PUSH_SPOOL=…/matrix-spool`) and the telegram unit stops consuming,
every writer keeps queueing into `telegram-spool` and nothing delivers it
(#2223). Keep the consumer on the default directory, or symlink the orphan
directory to the consumed one. `ccc-doctor` reports undrained records in
its `push spool dwell` row.

To deliver every record on **both** frontends, keep one consumer per dir
and fan out instead of sharing the spool:

| Unit | Environment |
|---|---|
| matrix | `CCC_PUSH_ENABLED=true`, `CCC_PUSH_MIRROR_DIRS=~/.claude/state/telegram-spool/fanout-telegram` |
| telegram | `CCC_PUSH_ENABLED=true`, `CCC_PUSH_CONSUME_SPOOL=~/.claude/state/telegram-spool/fanout-telegram` |

Each drain cycle the matrix notifier first copies every pending record
into the mirror dir (temp file + rename, skipped if the mirror already
holds it or archived it in `sent/`), then delivers. A record whose copy
failed is withheld from Matrix too and retried, so neither channel gets a
notice the other cannot; Matrix's own rate limit or send failures do not
hold back the copies. The telegram notifier drains only the mirror dir.
Both processes' own writers (health alerts, owner notices) still write to
`CCC_PUSH_SPOOL`, so they too reach both channels, and the telegram
health probe counts the backlog of both dirs. A mirror dir that points
back at the consumer's own spool is ignored. Dedup and rate limits stay
per channel.

Caveats: Telegram delivery depends on the matrix unit being up (it is the
only process reading the primary spool). Records naming an allowlisted
Telegram `chatId` (agent-cron group delivery) reach that group through the
mirror again, while Matrix still posts them to the owner room. A record
the matrix side keeps failing to send for longer than the 7-day `sent/`
retention can be mirrored a second time.

### Fleet alert relay mode (#2182)

The owner's direct room is also where the agent posts its progress bubbles,
so a spool notice posted there *as the agent* can bury the work in flight.
Set `CCC_PUSH_FLEET_RELAY_URL` on the matrix unit and the notifier forwards
every record to the central fleet alert relay instead — an HMAC-signed
`POST` (`X-Fleet-Node`, `X-Fleet-Timestamp`, `X-Fleet-Signature:
sha256=HMAC(secret, "<ts>." + body)`, schema `ccc.fleet-alert.v2` (v1 plus `tier`, #2413), text
already formatted, `dedup` namespaced `node:dedup`). A dedicated bot
(`@fleet-alerts`) then posts it into the owner's **🔔 플릿 알림** room; the
agent room receives nothing.

| Variable | Meaning |
|---|---|
| `CCC_PUSH_FLEET_RELAY_URL` | relay endpoint (Tailscale-internal http(s)); unset = owner-room delivery as before |
| `CCC_PUSH_FLEET_RELAY_SECRET_FILE` | owner-only (0600, no symlink) file with the shared secret |
| `CCC_PUSH_FLEET_NODE` | node name in the payload; empty = `CCC_NODE` or short hostname |
| `CCC_PUSH_FLEET_RELAY_TIMEOUT` | seconds per record (default 10) |
| `CCC_PUSH_FLEET_RELAY_DIRECT_EVENTS` | comma-separated record `event` values kept in the owner room as the agent (#2227); default `SelfUpdate` (#2242); an explicit value replaces the default; empty = everything to the relay |

**Owner-personal notices (#2227).** Relay mode is meant for operational
alerts. Notices that are the owner's own business rather than fleet state —
important mail (`event: mail`), the daily schedule brief (`schedule-brief`),
lotto results — can stay in the agent's own room: list their `event` values
in `CCC_PUSH_FLEET_RELAY_DIRECT_EVENTS`. Those records take the pre-#2182
owner-room path (same format, dedup window and rate limit); everything else
still goes to the relay. Until the transport is open (the notifier starts
early in relay mode, #2207) and on a transient room failure, a listed record
waits in the spool — later listed records wait behind it so their order
holds — while relay records keep draining, and the transport-failed exit
drain does not wait on them. With no direct/family room configured a listed
record goes to the relay instead of being dropped.

**Self-update notices (#2242).** `SelfUpdate` is listed by default, so each
node's ccc-node self-update notice lands in that node's own room rather than
the fleet room. A node that sets the variable explicitly replaces the
default — keep `SelfUpdate` in its list to keep this behaviour, or set an
empty value to send everything to the relay. A node whose
`~/.claude/self-update.notify` is `none` or `failures` writes `SelfUpdate`
records only for failures and incomplete activations (#2589); only `silent`
writes none at all.

Semantics are otherwise unchanged: `sent/` archive, dedup window, rate
limit and fan-out mirrors behave exactly as in owner-room mode. A 2xx
archives the record; a transient failure (5xx, 408/429, connection error)
keeps it and stops the cycle to preserve order (logged at streak 1, 10, then
every 100th); a refusal (other 4xx) is poison and is archived. A relay URL
with a missing, empty or group-readable secret file **fails closed**: the
records are kept and the misconfiguration is logged — the notifier never
falls back to the agent room. The owner room is not required in relay mode.
The Telegram notifier and the fan-out mirror are untouched (Telegram
delivery is stage 2).
The startup banner (`🟢 … Matrix 프론트엔드 기동 …`; the 「한데」 frontend's says
`한데`, #3138) is **not** relayed: it
describes this agent, so it is always posted in the agent's own room (owner
decision 2026-10-09; #2192's spool routing was reverted).

`turn_timeout_minutes` (optional, default 360 — 6 h —, allowed 5–360) caps one
running turn; a timed-out turn still resolves uncertain exactly as
before — only the ceiling moves. Set it to 360 (6 h) for genuinely long
work (owner request 2026-09-18).

Room policy is unchanged from the pilot: a direct room is exactly
`{owner, bot}`; a family room admits only the allowlisted family users and
answers only when addressed (`m.mentions`, a reply to a recent bot message
(#1808, below), a follow-up inside the sender's conversation hold (#1808,
below), a typed `@localpart`, or a typed
`@<alias>` from `mention_aliases` — Matrix ids cannot be renamed, so a bot
that is *displayed* as "seoseo" is reachable as `@seoseo` this way).

`wake_words` (optional, up to 8, `[0-9A-Za-z가-힣]{1,64}`) widens the same
gate to **bare** whole-token nicknames without a leading `@` — for Korean
display names that have no typed handle (the family calls the bot "서서" or
"서서야"). A wake word never fires inside a longer word ("서서" does not match "서서히"),
but one glued to a Korean particle without a space still matches (#1809:
"서서야뭐해" is the wake word + 야 + the rest). Aliases only widen the
mention gate — sender and room admission are unchanged.

**Replies carry their parent (#1943).** When someone uses the client's reply
feature, the agent receives the replied-to message as a quoted
`[Reply context: …]` excerpt (≤2000 chars) above the reply text. The parent
comes from a bounded in-memory cache of recent trusted texts (the bot's own
answers included) or is fetched and decrypted on demand; only encrypted
parents from the bot or a trusted device of an allowed sender are quoted.
Encrypted file/image/audio/video parents are also supported (#2076). The
replied-to attachment is stored separately from any new attachment and is
staged through the same bounded download, integrity check and private-file
cleanup path at turn execution. The provider receives the earlier attachment
as reply context alongside the current question (and current attachment, if
present). If staging the original fails, the question still runs with an
explicit "reply attachment unavailable" context rather than inferred contents.
Parent decryption keys are dropped when a turn completes or becomes uncertain.
A missing, plaintext, untrusted or undecryptable parent simply leaves the
reply as-is. `/command` and bare-number replies are never rewritten.

**A reply to the bot addresses it (#1808).** In a family room, a message
whose `m.relates_to` carries an `m.in_reply_to` naming an event the bot sent
*to that room* is addressed without a handle, alias or wake word. The
transport records the event id of every message it sends (replies, notices,
files, the progress bubble — not its `m.replace` edits, which reuse the
original's id) in a bounded in-memory ring (`SENT_EVENTS_CAP = 512`, oldest
evicted). The ring is never persisted: after a restart it is empty, so a
reply to a message sent before the restart is not addressed by this rule
(fail closed — use a handle). A reply to anyone else's message still needs a
mention, as does a reply naming a bot event of another room. Edits
(`rel_type: m.replace`) stay refused whatever they point at. A thread event
(`rel_type: m.thread`) is still never run; when its `m.in_reply_to` (fallback
or not) names a recent bot event — a thread started on the bot's message —
its sender gets the thread notice below instead of silence. A client that
puts the replied-to sender in `m.mentions` (Matrix v1.7 intentional mentions
recommends it) was already addressed through `m.mentions`, restart or not;
this rule covers clients that do not, and replies whose mention the user
removed. Direct rooms are unchanged (always addressed).

**Conversation hold: follow-ups need no handle for a while (#1808).** After
the bot completes a turn for a family member's message in a family room,
that member's next messages *in that room* are addressed without a handle
for `conversation_hold_minutes` (optional, default 10; `0` turns it off; a
number above the hard cap of 120 is clamped to 120 and logged; a bool,
string, negative or non-finite value stops the service like any other
invalid knob). The hold is per scope `sha(account, room, sender)`:

- Only that sender's own completed turns open or extend it — a held
  follow-up's completed turn restarts the window from its end, so a
  back-and-forth keeps going. Other members' messages are never admitted
  by it and never extend it; the same sender in another family room is not
  held. A completed turn counts whether it answered or reported an error;
  a turn that ended cancelled, timed out or uncertain opens nothing (an
  existing hold just runs out), and neither do agent-queued self-jobs
  (`$self-…` continuations).
- A message aimed at someone else is not admitted by the hold: one whose
  `m.mentions.user_ids` names other users but not the bot, or a reply to an
  event the bot did not send (a reply to the bot is addressed by the rule
  above anyway). Mentioning the bot, a handle, alias or wake word always
  addresses it, hold or not.
- Edits (`m.replace`) and threads stay refused exactly as before, and the
  "not read" notices below are unchanged — the hold only widens admission
  of plain text and media.
- The hold stays within the agent's idle-session reset
  (`AUTO_NEW_SESSION_AFTER_HOURS`, default 24 h), so an answer never lands
  in a session that is about to be reset: a window longer than the reset
  is clamped to it and logged at startup, and each hold also ends at the
  start of the turn that opened it + the reset (the runner measures the
  reset from that user message). A runner without a time-based reset
  (Grok-on-Matrix) keeps the configured window.
- The table lives in memory only (pruned lazily as holds expire): after a
  restart nobody is held (fail closed — use a handle once). Direct rooms
  are unaffected (always addressed). HandeBot does not use this gate: its
  native bot addresses room messages before a turn reaches the bridge.

### Device trust: cross-signing identity (preferred) or pinned devices

`"identities": {"@owner:hs": {"master": "<ed25519 master key>"}}` pins the
user's **cross-signing master key** instead of a device list
(family-messenger #149). On every `keys/query` the transport checks that the
master key is unchanged, that the self-signing key is signed by it, and
trusts exactly the devices the self-signing key has signed (nio
`verify_json` over canonical JSON). Logging in, logging out, deleting a
device or verifying a new one in the app therefore never stops the service;
unsigned devices are blacklisted for key sharing and a message sent from
one is ignored with a one-time notice ("기기 검증을 마친 뒤 다시 보내
주세요"). Only a changed master key (account reset) stops the service
(`owner-identity-changed`; `cross-signing-missing` / `cross-signing-invalid`
for a broken chain). With an identity, `devices` may be `{}`.

Users without an identity keep the pinned-device rule (`devices`,
`family_devices`):

- **Owner** — any change to the owner's device *set* (a new device or a
  signed-out pinned one) or a pinned *key* stops the service
  (`owner-device-set-changed`, `owner-device-key-changed`) until an
  operator re-pins. An owner message from a device outside the (unchanged)
  pinned set is anomalous key material on the operator's own channel and
  also stops the service (`unverified-owner-event`).
- **Family member** (#1958) — an *extra* unpinned device (a new phone) and a
  pinned device that is *gone* (signed out or deleted) are both contained:
  a message — text or media — from such a device is never processed, the
  room gets one notice per device ("등록되지 않은 기기에서 보낸 메시지는
  처리하지 않습니다 … 운영자에게 기기 등록을 요청해 주세요"; deduplicated
  through meta `untrusted_senders`), and the sync batch still commits, so
  the owner's room and every other room keep working and nothing is
  replayed on restart. A missing pinned device leaves the trusted set (family
  room sends stop expecting it) and is listed in meta `family_pins_missing`
  (logged once per change); it is trusted again if it reappears with its
  pinned keys. In-app verification cannot fix pin mode; the operator re-pins
  (or moves the user to `identities`). A pinned family device id that
  presents *different* keys still stops the service
  (`pinned-device-key-changed`): clients never re-key a device id (a new
  login is a new device), so that is key injection by the homeserver — the
  same one that serves the owner's device list — and needs an operator.

**Re-pinning** (`devices`, `family_devices`, `identities`). The saved policy
(`meta.policy`) is fail-closed against config edits (`saved-policy-changed`),
so never edit it in the database; use the audited `repin` command:

1. Read the new device keys (`keys/query` from the bot token:
   `device_keys[user][device].keys`) or, for cross-signing, the master key
   (`master_keys[user].keys`; then set `devices` to `{}` for the owner).
2. `systemctl stop ccc-matrix-bridge` — the state store is single-process
   and locked while the service runs (the command exits 3 otherwise).
3. Edit only the pins in the 0600 config (`CCC_MATRIX_CONFIG_PATH`).
4. `<venv>/bin/python -m telegram_bot.core.matrix.repin --config <config>
   --reason "<why>"` (same venv and `WorkingDirectory` as the unit's
   `ExecStart`). It validates the config, refuses anything but a pin
   change (owner, rooms, family membership and `not_before_ms` reroute saved
   jobs and stay `saved-policy-changed`), refuses a no-op, then writes the new
   `meta.policy` and an `operator_audit` row (`action=repin`, actor, reason,
   before/after device ids with short key fingerprints — no key material or
   secrets) in one transaction and prints that record. Exit 2 = refused.
5. `systemctl start ccc-matrix-bridge`; the replayed batch (if any) is
   checked against the new pins.

Known gap: an `unverified-owner-event` stop with an *unchanged* owner device
set is not something a re-pin can clear (there is nothing to re-pin); the
failed batch stays in `meta.pending_sync` and needs a deliberate operator
decision to discard it after the device has been investigated.

## Transport contract (#2380 PR-1)

The shapes the transport and the frontend meet on — `TurnRunner`, `TurnSink`,
`TurnResult`, `TransportPort` — are defined once in
`telegram_bot.contracts.transport` (see `bridge/contracts/README.md`).
`core/matrix/transport.py` re-exports them, so nothing here changed in
behaviour; the point is that the next channel (the family messenger's native
relay, family-messenger#420) implements the same seam rather than a copy of
it. Matrix-specific meanings (typing = `PUT /typing`, status = the edited and
then redacted progress bubble, approval = `/approve <turn> <nonce>`) stay
documented in `core/matrix/transport.py`.

## Identity mapping

`ProjectChatHandler` keys conversations by `(user_id: int, chat_id: int)`.
`core/matrix_ids.py` maps `@user:server` / `!room:server` to stable positive
ints (persisted at `<bot_data_dir>/matrix-ids.json`, 0600) above the
Telegram id range. A direct room reports the sender's int as `chat_id`, so
`session_scope.is_group_conversation` stays false (private memory/session
scope); a family room gets its own int (shared audience). Private memory
audiences are namespaced by `memory_route="matrix"`, so a Matrix user can
never collide with a Telegram user's private scope.

## Running alongside the Telegram bridge (seoseo)

The frontend is a second systemd service on the same node and project root
(`bridge/service-systemd-matrix.service.example`). The Matrix unit launches
the package directly — `<venv>/bin/python -m telegram_bot --path /root` —
with its own `BOT_DATA_DIR` (logs and the session store follow it),
`CCC_CHANNEL=matrix` and `CCC_MATRIX_CONFIG_PATH`. `start.sh` still owns the
Telegram unit (pid file, health file, token lock under `.telegram_bot`). Its
process oracle (`find_project_bot_pids`) matches `--path` **and**
`CCC_CHANNEL`, so a healthy Matrix frontend is not "already running" for
Telegram start/`--stop`/`reap_competing_pollers` (jingun 2026-09-18 crash
loop). It still reads the project `.env`
(`<project>/.telegram_bot/.env`) and `bridge/.env` for provider and memory
keys (wrapper paths reach the wrapper child via #2065), and — like the Telegram
unit — the shared owner-only EnvironmentFile `~/.config/ccc-node/bridge.env`
for keys that must be in the process environment (provider selection,
env-only secrets such as `CLAUDE_CODE_OAUTH_TOKEN`; see
[bridge-ops.md](bridge-ops.md#provider-environment-contract), #1771). Both
frontends therefore run the same model, materializer and working-state files;
they do not share Telegram state or sessions. `MatrixBot.run()` is the blocking entry
`__main__` expects (access control + session store init, SIGTERM/SIGINT →
orderly stop).

Cutover from the pilot bot:

1. `<venv>/bin/pip install -r bridge/requirements-matrix.txt`; point
   `CCC_MATRIX_CONFIG_PATH` at the pilot config (0600) with the pilot's
   `state_directory` (same bot device, same crypto store — no new Matrix
   device). Worker keys in that file are ignored.
2. `systemctl stop family-matrix` (pilot) — one bot device must not run twice.
3. `systemctl enable --now ccc-matrix-bridge`; confirm health `ready` in the
   state store (`meta.health`) and a reply in the owner's direct room.
4. Family room: mention the bot from a family account; confirm the reply and
   that the disclosure notice was not re-posted.
5. `systemctl disable family-matrix`; keep its backups.

Rollback: stop `ccc-matrix-bridge`, start `family-matrix` — the pilot's
config, state and crypto store are untouched by the frontend.

## Retiring the Telegram bridge on a node (Matrix-only, #2342)

A node that keeps only the Matrix frontend declares it in the operator-owned
frontend list **`~/.claude/frontends`** — one name per line, `#` comments —
or `CCC_FRONTENDS` (comma/space separated; wins over the file). With no list
the harness keeps the legacy assumption that Telegram runs.

```
# Telegram retired <date> (operator decision)
matrix
```

What reads it:

- `ccc-doctor` `bridge status`: a list without `telegram` reports
  `정상 / telegram retired (frontend list)` instead of the Telegram probe's
  `unavailable`; if the retired Telegram bridge is alive again
  (`Process: alive`) it reports `경고 / telegram retired but running` — a
  watchdog, boot script or restart command revived it.
- `scripts/termux-restart-frontends.sh` (Termux self-update `restart-cmd`):
  the default mode skips the Telegram restart and recovery arming and only
  makes the Matrix frontend follow `bridge-current` (with the survive check
  and the busy follower). `--dry-run` prints `telegram=enabled|retired`.

Retiring Telegram is more than stopping the process — every path that starts
it again must be closed, or the next tick revives it:

1. Wait until the Telegram bridge is idle (`start.sh --status` →
   `Turn occupancy: idle`).
2. systemd: comment the `ccc-telegram-bridge.service` line out of
   `~/.claude/self-update.services` (otherwise every self-update restarts it),
   then `systemctl disable --now ccc-telegram-bridge.service`. `mask` fails
   while the unit file lives in `/etc/systemd/system`; disable is enough once
   the allowlist line is gone.
3. Termux: point `~/.claude/self-update.restart-cmd` at
   `scripts/termux-restart-frontends.sh` (it now honours the list) and
   `~/.claude/self-update.health-cmd` at
   `scripts/termux-restart-frontends.sh --verify 10`. A health-cmd that still
   greps the Telegram `Bot status: available` makes every up-to-date tick
   "recover" — i.e. restart — the retired bridge.
4. Termux: move every `~/.termux/boot/start-telegram-bridge.sh*` (including
   executable `.before-*` backups — Termux:Boot runs every executable file in
   the directory) into `~/.termux/boot/disabled/`, and comment any crontab
   watchdog that restarts the Telegram bridge.
5. Stop it (`start.sh --stop` / the node's `bridge-current.sh --stop`), write
   `~/.claude/frontends`, and confirm `ccc-doctor` shows the retired row.

Push notifications are unaffected when the fleet alert relay (or a
Matrix-only spool) already carries them. The bot token is left in place by
these steps so the node can be rolled back immediately; revoking the bot and
deleting the token is a separate, credential-handling step.

Rollback: remove the list (or add `telegram`), restore the allowlist line,
`systemctl enable --now ccc-telegram-bridge.service` / restore the Termux boot
script, cron line and restart/health commands.

## Provisioning a bot account for another node (e.g. `@jingun` on jingun)

Every node gets its own Matrix account, device and private room with the
owner; nodes never share a token or crypto store. Family rooms admit exactly
one bot (the room gate mutes a family room that contains a second bot), so a
second node starts with a direct room only.

1. **Account** — on the homeserver admin room: `!admin users create-user
   <localpart>`; capture the generated password into a 0600 file, never into
   a transcript. Set a display name (`PUT /profile/<id>/displayname`).
2. **Login on the node** — `POST /_matrix/client/v3/login` (password login)
   from the node itself → `device_id` + `access_token`; write them with a fresh
   random `pickle_key` (≥24 chars) into `CCC_MATRIX_CONFIG_PATH` (0600).
   `state_directory` is a new private directory (e.g. `/var/lib/ccc-matrix`).
3. **Room** — the bot creates an encrypted private room and invites the owner
   (`createRoom` with `preset: private_chat`, `m.room.encryption`
   `m.megolm.v1.aes-sha2`, `invite: [owner]`); the owner accepts in the app.
   Put the room id in `rooms` (not in `family_rooms`).
4. **Pins** — `devices` = the owner's current device keys (same set the other
   node pins; `keys/query` from the bot token), `not_before_ms` = now.
5. **Extra + unit** — `pip install -r bridge/requirements-matrix.txt`
   (needs `libolm3`/`libolm-dev`), install
   `bridge/service-systemd-matrix.service.example`. Provider settings the
   Telegram unit gets from its environment (Piri on jingun) belong in the
   shared `~/.config/ccc-node/bridge.env` both units read (#1771; see
   [bridge-ops.md](bridge-ops.md#provider-environment-contract)) —
   hand-mirrored `provider.conf` drop-ins are the legacy path. Run
   `systemd-analyze verify` on the unit; at startup the bridge logs
   `required provider environment missing: ...` (names only) if the selected
   provider still cannot resolve its CLI or auth.
6. **Initialize once** (after the owner accepted the invite — a direct room must be exactly {owner, bot}) — `CCC_MATRIX_INITIALIZE=1 BOT_DATA_DIR=… CCC_CHANNEL=matrix
   CCC_MATRIX_CONFIG_PATH=… <venv>/bin/python -m telegram_bot --path <root>`:
   creates the crypto store, uploads keys, pins devices, gates the room, exits.
   A normal start refuses an empty store (`explicit-new-device-initialization-required`).
7. `systemctl enable --now ccc-matrix-bridge`; expect the startup banner in
   the direct room.

## Photos and files (#1795)

Encrypted `m.image` / `m.file` / `m.video` / `m.audio` events are admitted
under the text rules — decrypted, from an allowed sender's pinned/verified
device, inside the 24 h window, not an edit — and reach the agent with the
same prompt contract as Telegram (a local path in the prompt):

- **Admission** — direct rooms accept a photo with or without a caption; a
  family room needs an explicit address in the caption (`@handle`, alias,
  wake word), an `m.mentions` pill, a reply to a recent bot message or the
  sender's conversation hold (#1808), so a caption-less photo there is
  otherwise ignored. Per Matrix v1.10 the `body` is a caption only when `filename` is
  present and differs from it. Plaintext media (a bare `url`, no
  `EncryptedFile`) is refused. An unverified device is ignored (with the
  existing cross-signing notice, or the pin-mode "unregistered device"
  notice for a family member) — media never adds a `SafetyStop` path. A
  media event the transport sees but does not admit is logged body-free as
  `matrix media ignored reason=… kind=…` and kept in meta `media_ignored`;
  an event nio cannot parse at all (e.g. a malformed `file`, which nio turns
  into a `BadEvent`) is dropped before admission, as before.
- **Queue** — the job keeps the caption as its body (`(attachment)` when there
  is none) plus the `EncryptedFile` in the `jobs.attachment` column (added by
  an idempotent migration); the caption stays the job body, so a long caption
  is not bounded by the attachment JSON cap. The column — it holds the
  decryption key — is cleared as soon as the turn has a result or is left
  uncertain, including a turn left `running` by a crash (cleared when the
  store reopens). A caption
  that looks like `/stop` is still an attachment turn, never a control.
- **Staging** — the runner downloads the ciphertext from the authenticated
  `/_matrix/client/v1/media/download/{server}/{id}` (no redirects), verifies
  the SHA-256, AES-256-CTR decrypts it (`cryptography`), and writes it to
  `<BOT_DATA_DIR>/matrix-media/document_<hex>.<ext>` (0700 dir, 0600
  `O_EXCL` file — the Telegram document helpers). Limits reuse the Telegram
  settings: images use `CCC_TELEGRAM_MAX_IMAGE_BYTES` /
  `CCC_TELEGRAM_MAX_IMAGE_PIXELS` when `CCC_BRIDGE_IMAGE_CONTEXT_GUARD` is on,
  everything else `CCC_MAX_DOCUMENT_SIZE_MB`; the declared size is checked
  before downloading. The file is deleted when the turn ends (also on
  failure); a file left by a killed process is swept (older than 1 h) on the
  next attachment.
- **Prompt** — images use `build_image_prompt(..., channel="Matrix")`, other
  media `build_document_prompt(..., channel="Matrix")`; the Telegram wording is
  unchanged. A download/integrity/size failure answers the room once and does
  not run the agent. The Grok frontend stays text-only.

## Files the agent names are sent to direct rooms (#2001)

As on Telegram, a real file an answer names — the shared rule in
`core/deliverables.py` (documents, data, archives, images, audio, video; not
source code; `html`/`htm` only under an `artifacts/` directory, #2109 C)
under `PROJECT_ROOT` — follows the answer. Matrix-specific:

- **Encrypted**: the file is AES-256-CTR encrypted locally (`EncryptedFile`
  v2), only the ciphertext is uploaded (`/_matrix/media/v3/upload`, no file
  name in the request), and an encrypted `m.image`/`m.file` event carries the
  key (`core/matrix/outbound_media.py`).
- **Durable, and after the answer**: each file is held (`held_files`) until
  its turn's answer is recorded, then becomes its own outbox row (`$file-…`,
  body `file`) behind that answer — idempotent per turn and index. A
  cancelled, timed-out or interrupted turn sends none of its files; a crash
  settles held files on the next start. A retryable upload error rides the
  send leg's back-off at most 3 times, then the file gets the "not sent"
  notice so it can never hold the ordered outbox (every room) behind it.
- **Re-checked at delivery**: the path must still resolve to itself (no
  symlink swapped in), stay inside `PROJECT_ROOT`, and is opened
  `O_NOFOLLOW`; a muted room uploads nothing until it reopens. A login or
  secret file is not uploaded (#3309, `core/credential_files.py`; the rule
  is described in `docs/hande-frontend.md`): the room gets
  `🔒 로그인·비밀 파일로 보이거나 확인할 수 없어 첨부하지 않았습니다: <name>` instead.
- **Direct rooms only**: a family room gets one notice instead — an
  owner-host file never lands where other people read.
- **Bounded**: at most 10 files per turn; each under 50 MB or the
  homeserver's `m.upload.size`, whichever is lower. Files outside
  `PROJECT_ROOT` are not sent (Telegram asks with a button; Matrix has none)
  and the room is told how many were skipped.
- A file that is gone, unreadable, too large or refused gets
  `📎 파일을 보내지 못했습니다: <name>` once and never blocks later rows;
  body-free counters in inbox meta `outbound_file_failures`.
- `CCC_MATRIX_SEND_FILES=0` turns it off.

## Messages that are not read are answered, not dropped (#2002)

`Policy.admit` still refuses these, but `Policy.rejection` names the refusal
and the transport answers the sender once (durable, idempotent notice; family
rooms only when the message addresses the bot):

| Message | Notice | Once per |
|---|---|---|
| text over `MAX_TEXT_BYTES` (16 KiB ≈ 5,400 Hangul) | `⚠️ 메시지가 너무 길어 읽지 않았습니다(N KiB, 한도 16 KiB)…` — send it as a file | event |
| an edit (`rel_type: m.replace`) | `✏️ 수정한 메시지는 다시 읽지 않습니다…` | edited message |
| a thread reply (`rel_type: m.thread`) | `🧵 스레드 안의 답글은 읽지 않습니다…` | event |
| sticker, `m.emote`, `m.notice` from a trusted device | `스티커·이모트·알림 형식 메시지는 읽지 않습니다…` | direct room |

Each refusal also bumps a body-free counter in the inbox meta
`ignored_messages` (`{reason: count, room, updated}`). Stale events, bots and
family chatter that does not address the bot stay silent as before.

## Live answer preview (#1796, opt-in)

`CCC_ROOM_STREAMING=1` (default **off**, like Telegram's
`CCC_TELEGRAM_STREAMING`; the older name `CCC_MATRIX_STREAMING` still works, see
[Room switch names](#room-switch-names-3138)) streams the answer-in-progress into the turn's
progress bubble — the same one-per-turn bubble the heartbeat uses: edited in
place (`m.replace`) while it is the newest event, reposted at the bottom when
buried. Edits are throttled by `CCC_ROOM_DRAFT_EDIT_INTERVAL_S` (formerly
`CCC_MATRIX_DRAFT_EDIT_INTERVAL_S`; default 2 s, clamped 1–60; process
environment only, not the `.env` files). The bubble shows the last 3 tool *names* (never arguments) and
the tail (≤ 3,000 chars) of the current message.

It is a preview, not the delivery (`core/frontend/streaming.py`, shared with the
「한데」 frontend since #3138):

- completed intermediate messages go out through the durable interim path,
  exactly as without the preview, and the bubble is cleared;
- at the end of the turn the bubble is cleared and the final answer is
  delivered through the durable outbox (`streamed` stays false), so a crash
  or a failed edit can never lose it;
- heartbeat texts are held back only while the preview has moved in the
  last 60 s — a long tool run or a silent engine gets the elapsed time and
  stall warnings back;
- direct rooms only: in a family room other people's messages bury the
  bubble, and every repost would notify the family.

Next stage (not yet): deliver the final answer *as* the last edit of the
draft through the outbox, which needs the outbox to record sent event ids.

## Voice messages (#2005)

Encrypted `m.audio` inputs, including `org.matrix.msc3245.voice` messages,
use the same sender, device-trust, room and replay gates as other attachments.
The bridge stages and decrypts the audio privately, transcribes it with the
existing `WhisperTranscriber`, posts a `🎤 Voice:` preview, and sends the
transcript through the ordinary agent turn. Spoken commands and captions are
agent input; they cannot execute bridge commands such as `/new`. An audio
attachment in an earlier message being replied to remains file context.

- Requires `TRANSCRIPTION_PROVIDER=whisper`, `OPENAI_API_KEY`, and ffmpeg
  (`FFMPEG_PATH` optional). `OPENAI_BASE_URL` and `WHISPER_MODEL` retain their
  existing meanings. Unsupported providers and a missing key get a short
  answer before any download; the bridge never silently switches providers.
- `MAX_VOICE_DURATION` (seconds, default 300) checks both the declared Matrix
  `info.duration` (milliseconds) and the actual decoded WAV duration before
  Whisper runs. Decode is capped at the limit plus one second, the conversion
  and transcription share a 120-second ceiling, and ffmpeg only accepts local
  audio containers (no network URLs or playlists). Existing byte caps also apply.
- `/stop`, timeout and shutdown cancel transcription with the runner task.
  Audio subprocesses are killed and reaped; original input, converted WAV and
  partial synthesis files are removed on every exit. Transcription errors or
  empty speech answer without starting an agent turn.
- Only Matrix **voice notes** (events carrying the MSC3245
  `org.matrix.msc3245.voice` marker) are transcribed. Other `m.audio` events
  (music, podcasts, recordings sent as files) keep the ordinary file path, so
  they need no transcription key and no duration limit applies to them.
- Voice replies are **opt-in**: `MATRIX_VOICE_REPLY=true` (default `false`).
  Synthesis runs as a background task *after* the turn (#2257), so the text
  answer is recorded and sent without waiting for it. When synthesis ends, the
  speech is filed by the turn's state in one store transaction: queued behind
  the answer if the turn finished (pending or delivered), held for it if it is
  still running, discarded with its file if the turn was stopped, timed out or
  failed. `/stop` in the room and bridge shutdown cancel synthesis and remove
  its temporary files; a failed or timed-out synthesis only logs and never
  affects the text answer or the turn state. The default stays `false` until
  this out-of-turn path is re-reviewed (#2257 item 5).
- When enabled on macOS, successful voice turns may also produce a reply with the existing
  `MacOSTtsSynthesizer` and `VOICE_REPLY_PERSONA`. The same long-reply threshold
  applies (more than 1000 Hanzi, 1000 English words or 2000 Hangul syllables
  stays text-only). Other platforms and failed synthesis keep the text answer. Speech
  is sent only to direct rooms, as an encrypted Ogg/Opus `m.audio` event with
  the voice marker, **after the complete text answer** through the durable
  file outbox. This retains a readable answer even if speech delivery fails.
- Generated replies are held privately under
  `<state_directory>/voice-replies/` (0700 directory, 0600 files), retained
  across restart while referenced by the outbox, and deleted after delivery,
  terminal delivery failure or cancellation. Startup also removes orphaned
  generated speech files without following directory symlinks.

Source tests use mocked providers and synthetic encrypted media. They do not
claim a production Whisper request, macOS voice synthesis or room delivery.

## Not yet

- Draft edits (`m.replace`) for streamed text: **opt-in preview only** (#1796, below);
  the final answer is still a separate message, not the edited draft.
- Approval buttons: approvals are `/approve <turn> <nonce>` replies in the
  room, exactly as the pilot. The prompt is the same redacted,
  provider-neutral snapshot Telegram shows (`build_approval_snapshot`:
  action, target shape, bounded summary, cwd and risk hints; sensitive fields
  omitted, credentials redacted) — never the raw provider arguments (#1959).
  Each prompt writes body-free `asked`/`answered` rows to
  `BOT_DATA_DIR/approval-audit/approval-audit.jsonl` (owner-only, same schema
  as Telegram; reasons `owner_allow`, `owner_deny`, `timeout`, `send_failure`,
  `cancelled`). An audit write failure never changes the decision.

## Danso long tasks and recovery (#1895 PR-A)

With `CCC_AGENT_PROVIDER=danso` and `CCC_DANSO_LONG_TASK_ENABLED=true` the
Matrix frontend reuses the Telegram recovery discipline
(`danso_recovery_flow.DansoRecoveryFlowMixin`, the channel-neutral half of
`bot_danso_recovery`: one-shot claim, binding guard, evidence-first continue)
through a few channel ports:

- `/task_pause` asks the exact active native task to pause at a settled
  boundary; `/task_resume` re-issues the explicit no-prompt resume for the
  stored journal; `/task_recover` posts the recovery summary on demand.
- Offers are always the numbered **text** menu (`1` continue / `2` new /
  `3` status) delivered through the outbox; Matrix has no inline keyboards.
  Only the owner sees offers, and only the owner's typed `1`/`2`/`3` answers
  one — inside the served turn, with that room's typing/status/interim
  callbacks. Other senders' digits are ordinary messages.
- A failed Danso turn is followed by the offer, after the failure text.
- The restart scan never dispatches by itself. With
  `CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME=true` an eligible journal
  (`ready`/`paused`, `resume_allowed`, not yet auto-resumed at this
  fingerprint) is handed to the transport as a **self-job** (`$self-…` event
  in the owner's scope, idempotent per fingerprint); it then runs as a normal
  turn — claim, room sink, finish — and inside that turn the shared automatic
  path posts the notice, claims the offer once and issues the explicit resume,
  with the same stale-lock retry as Telegram (#1888). Off, or ineligible, the
  scan just offers the menu; answer `1`.
- With `CCC_TELEGRAM_DANSO_RECOVERY_AUTO_RESUME_ON_FAILURE=true` (#3171) a
  failed turn that stopped on its own (`danso_compaction`, `danso_timeout`,
  `danso_provider_timeout`) over a `ready`/`paused` + `resume_allowed` journal
  resumes inside that same served turn instead of offering the menu (notice
  first, at most 3 in a row, one per fingerprint); see
  `docs/danso-telegram.md`. A provider rate limit (HTTP 429 without a quota
  code, #3194) is not resumed in that turn: the menu carries the scheduled
  time and, after the cooldown, a `danso-auto-resume` self-job with
  `failure_code=danso_provider_rate_limited` runs the resume in its own turn.
  Answering, `/stop`, `/new` or a new message cancels it.

## External waits — CI promises from a Matrix room are watched (#1934)

`gh-ci-wait` registrations made from a Matrix conversation are polled, not
just recorded. Previously the CLI answered `ok` and wrote the record while
nothing ever read it (`ExternalWaitMonitor` was Telegram-only), so the CI
rollup and the promised continuation silently never arrived. The Matrix
frontend now runs the shared `ExternalWaitMonitor` in its serve loop:

- **Registry** — this frontend's own home, `BOT_DATA_DIR/external-wait/` —
  exactly the directory the agent-side CLI resolves through
  `CCC_EXTERNAL_WAIT_HOME`; Telegram and Matrix registries stay separate.
- **Notifications** ride the room notice path, so the CI rollup lands in the
  conversation that registered the wait.
- **Continuation** is a durable **self-job** (`$self-…` turn in the waiting
  room, idempotent per `wait_id`, same mechanism as Danso auto-resume
  above): the resumed turn resolves the ordinary session, streams through
  the room sink and finishes like any answer. A restart drains the pending
  self-job instead of losing the wake.
- A wait whose session has moved on (`/new`, provider switch) is notified
  only — the stale promise is never injected into a new session (#740).

`/waits` lists and `/cancelwait <wait_id>` cancels waits from this frontend's
registry (#2004). Both are owner-only (#1955) and scoped to the requester's own
waits — records without a `user_id` (legacy) included, as on Telegram; a wait
registered by someone else is reported as not found, never cancelled.

Flags: `CCC_EXTERNAL_WAIT_ENABLED` (default on), `CCC_EXTERNAL_WAIT_RESUME`
(default on), `CCC_EXTERNAL_WAIT_RESUME_DAILY_CAP` (default 30 continuations
per UTC day; beyond the cap the rollup is still delivered, only the
auto-continuation is skipped). These `env_flag`/`env_int` switches are read
from the process environment first and then from the bridge `.env` layers
(project `.env` over the package fallback, #2841), so a unit or `run-*`
wrapper that bypasses `start.sh` still honours a value written to `.env`.

## Memory promotion (#2004)

`/memory_promote distill-<12 hex>` (#2004) promotes one fact from the owner's
private Matrix memory scope to shared memory, with Telegram's semantics and
answers: owner-only, `CCC_BRIDGE_MEMORY_MODE=audience-scoped` only (otherwise it
answers that promotion is unavailable), accepted only in the owner's direct
room, then the shared index is refreshed.

## Conversation revert (#2004)

`/revert` is Telegram's two-step revert (pick a message, then a mode) as a
numbered text menu, since Matrix has no inline keyboard. Owner-only (#1955);
same provider gates and answers as Telegram (unavailable on Piri/Danso,
disabled for Claude under `audience-scoped` memory).

1. `/revert` lists the conversation's last 50 user messages, newest first,
   ten per page (`/revert page <p>`); numbers are absolute across pages.
2. A bare number picks a message and shows the five modes (restore code and
   conversation, conversation only, code only, summarize from here, cancel);
   a second bare number picks the mode.
3. One-shot forms skip a step: `/revert <n>` (mode menu for message `n`) and
   `/revert <n> <mode>` (`full`, `conv`, `code`, `summary`, `cancel`, or
   `1`–`5`). `/revert cancel` closes an open menu.

The transcript is rewritten by the same helper Telegram uses
(`revert.revert_conversation`: path guard, then atomic truncation to the lines
before the chosen message); the room's provider stream is then dropped so the
next turn resumes the shortened transcript. As on Telegram, `full` and `code`
restore the conversation only (no file tracking yet); `summary` changes
nothing and says so.

A pending menu is in memory, per sender per room, and lasts 5 minutes (each
answered step restarts the clock). While it is open only a bare number is
taken as an answer: an out-of-range number keeps the menu open, a number after
it expired gets "menu expired" (it does not reach the agent), and anything
else — an ordinary message or another command — closes the menu and runs as
usual. Opening `/revert` also drops a pending `/resume` list, so one numbered
menu answers at a time. If the session changed in between, the pick is
refused.

## Auto-continue and dead-session notices (#1825)

**Yield-and-continue** (`continuation_cli`, #1113) now runs on Matrix. The
agent-side CLI resolves its queue next to `CCC_EXTERNAL_WAIT_HOME`, i.e.
`BOT_DATA_DIR/continuation`; before this change a Matrix registration answered
`ok`, wrote the record and nothing ever read it, so the promised next bundle
silently never started. The frontend now runs the shared `ContinuationMonitor`
over that queue:

- **Start** — only when the conversation has no fresh active-turn route (same
  fail-closed check as Telegram). The bundle is a durable **self-job**
  (`$self-continuation:<id>`) in the conversation's room, run as the person
  whose turn registered it (#1955) and metered as `autonomous_continuation`
  usage, which the daily autonomous token cap does not count (#3319).
- **Loop guards** — unchanged: `CCC_CONTINUATION_DAILY_CAP` (default 20) parks
  the bundle in `cap-hold` with a notice; three consecutive failed bundle turns
  park the chain. The monitor waits for the self-job turn's real outcome (up to
  the turn ceiling plus 30 min of queue slack), so a failed turn counts; after
  a restart the self-job records its own outcome.
- **`/stop`** — cancels the conversation's pending and running bundles before
  cancelling the turn, so a stopped bundle is never counted as a failure. With
  no turn running, a bare `/stop` still cancels queued bundles
  ("⏹️ 대기 중이던 자동 이어하기를 취소했습니다.") instead of the
  invalid-control notice. A bundle cancelled while its self-job was queued is
  skipped when the job comes up.
- **`/continue`** (owner) — re-arms `cap-hold` bundles for today.
- Opt out with `CCC_CONTINUATION_ENABLED=0`.

**Dead-session recovery** — terminal Claude task notifications left in a dead
session's transcript FIFO are delivered to the conversation's room at startup
and every `CCC_DEAD_SESSION_RECOVERY_INTERVAL_SECONDS` (same scanner, caps,
markers and quarantine as Telegram; `CCC_DEAD_SESSION_RECOVERY=0` disables).
Delivery rides the durable outbox; the marker is written after the outbox
accepted the notice (at-least-once). Only Claude-owned sessions are eligible.
The opt-in dead-session *wakeup* (`CCC_DEAD_SESSION_WAKEUP`) is not run by this
frontend, so recovery never defers to it.
A transcript over 512 MiB, or one that cannot be read, is quarantined: the room
gets one notice, in Korean by owner decision, until the transcript reads again
or `/new` starts another one (#3305). Rows over 2 MiB (pasted images, whole API
requests) are skipped unless they hold queue data. After
`CCC_DEAD_SESSION_MAX_REJECTS` rejects recovery stops for that conversation, and
the `notifications_dropped` health alert reports it once.

## Background services rebuilt for Matrix (#1825)

The rest of the Telegram lifecycle's background services, redesigned for a
frontend that runs directly under systemd and delivers through an E2EE
outbox (`core/frontend/lifecycle.py` since #3138, which the 「한데」 frontend
runs too; the channel-neutral loops live in
`core/lifecycle_loops.py` and the Telegram mixin now delegates to them):

| Service | On Matrix | Switch |
|---|---|---|
| Rapid-crash guard | `BOT_DATA_DIR/crash-budget.json` (0600, body-free) counts consecutive *rapid unclean* exits — a run that never stopped in an orderly way and was restarted within `CCC_PROCESS_CRASH_WINDOW_SECONDS` of its own start. The next start waits `CCC_RESTART_DELAY_BASE_SECONDS·2^(n-1)` capped at `CCC_RESTART_DELAY_MAX_SECONDS`; at `CCC_MAX_RAPID_CRASHES` a `matrix_crash_loop` health alert (the 「한데」 frontend's: `hande_crash_loop`, #3138) is spooled, then a reminder 10 min and 1 h after the streak began and every 6 h after that (#2086); each names the last exit's failure kind (`dns`, `timeout`, ...). Same `crash-policy.env` numbers as the Telegram supervisor; the window is measured from when serving began (after the back-off), like the supervisor's uptime. An orderly stop (SIGTERM — also during the back-off — or a clean return) ends the streak. An alerted streak gets exactly one `matrix_crash_loop_recovered` notice (「한데」: `hande_crash_loop_recovered`) (streak length, outage duration, last exit class) once a run has stayed up for the rapid window, or from the next start if that run's timer never fired; an orderly stop is not a recovery, so the notice waits for a later run that stays up. A streak that never alerted ends silently. Start-up checks inside `run()` (access control, session store) are counted; `validate_runtime_paths` runs in `__main__` before it and is not. | always on; the alert needs `CCC_PUSH_ENABLED` |
| Health alerts | shared probe; signals land in this frontend's `health.json`; fired alerts are spooled (dedup key `health-alert:<code>`), so a host-wide condition both frontends see reaches the owner once | `CCC_HEALTH_ALERTS_*`; spooling needs `CCC_PUSH_ENABLED` |
| Session resource guard | shared loop over the same `ProjectChat` enforcement | `CCC_BRIDGE_SESSION_GUARD_*` (off by default) |
| Skill-candidate collector | shared loop over this frontend's distill journal | the provider's collector switch; needs a distill journal |
| Turn-stall probe | shared `StallProbeMonitor`; notices go to the conversation's room, recovery is the outbox-backed dead-session scan | `CCC_TURN_STALL_PROBE_MIN` (default 20 min; 0 = off) |
| Orphan reaper | marker-scoped (`CCC_BRIDGE_CLAUDE_CHILD`) sweep at startup and every 15 min — only children a bridge started, reparented to PID 1 for 30+ min | `CCC_ROOM_ORPHAN_REAPER=0` (or `CCC_MATRIX_ORPHAN_REAPER=0`) disables |
| Task-ledger reconciliation | at startup, records a previous process left non-terminal are closed; the room already got the transport's interrupted-turn notice and the status bubble is transport-owned, so no message is edited | always on |
| GitHub webhook nudge | only on **`CCC_ROOM_WEBHOOK_NUDGE_PORT`** (formerly `CCC_MATRIX_WEBHOOK_NUDGE_PORT`, still read), which must differ from the Telegram listener's `CCC_WEBHOOK_NUDGE_PORT` (default 8791): both frontends restart together under self-update and would otherwise race for one socket. Same enable flag, secret, host and body cap. | `CCC_WEBHOOK_NUDGE_ENABLED` + the frontend's own port |

Not rebuilt, deliberately:

- **"⏳ Working" heartbeat sweep** — Telegram deletes status messages a killed
  run left frozen. The Matrix status bubble belongs to the transport, which
  already closes an interrupted turn with `NOTICE_RESTARTED` on restart.

## Room switch names (#3138)

The bot core both room frontends run (「한데」 on every node, Matrix) reads a
few switches that were named for Matrix. Each also has a channel-neutral
`CCC_ROOM_*` name (`core/frontend/switches.py`); the `CCC_MATRIX_*` name keeps
working, so no node has to change anything:

| Room name | Older name (still read) | Read from |
|---|---|---|
| `CCC_ROOM_STARTUP_BANNER` | `CCC_MATRIX_STARTUP_BANNER` | settings (process env, project `.env`, package `.env`) |
| `CCC_ROOM_STREAMING` | `CCC_MATRIX_STREAMING` | process env, then the `.env` layers (#2841) |
| `CCC_ROOM_DRAFT_EDIT_INTERVAL_S` | `CCC_MATRIX_DRAFT_EDIT_INTERVAL_S` | process env only |
| `CCC_ROOM_ORPHAN_REAPER` | `CCC_MATRIX_ORPHAN_REAPER` | process env, then the `.env` layers |
| `CCC_ROOM_WEBHOOK_NUDGE_PORT` | `CCC_MATRIX_WEBHOOK_NUDGE_PORT` | process env, then the `.env` layers |

- **Precedence**: the room name wins wherever it is set (process env or a
  `.env` layer — a `CCC_ROOM_*` line in `.env` beats a `CCC_MATRIX_*` one in
  the unit); the older name applies only when the room name is set nowhere;
  neither → the default. "Set" includes a blank value, as for every switch.
- Both frontends of a node read the same `.env` files, so a switch written
  there applies to both — under either name, as before. Put a per-frontend
  value (the nudge port above all) in that frontend's unit, never in `.env`.
- **Matrix-only, no room name**: `CCC_MATRIX_CONFIG_PATH`,
  `CCC_MATRIX_INITIALIZE`, `CCC_MATRIX_SEND_FILES` (「한데」 sends files per its
  `attachment_out_frames` config). Grok-on-Matrix (`GrokMatrixBot`) is not the
  room core and still reads only `CCC_MATRIX_STARTUP_BANNER`.
- The installers keep writing (and, for the 「한데」 unit cloned from the Matrix
  unit, dropping) the `CCC_MATRIX_*` names: a unit that set only a new name on
  a node still running older bridge code would be ignored silently. The
  「한데」 unit's pin drop-in unsets the nudge port under both names.

What operators see names the frontend: the banner (`… ccc-node Matrix
프론트엔드 기동` / `hande frontend started: … ccc-node 한데 프론트엔드 기동`), the
start/stop and crash-budget log lines (`Matrix frontend stopped` / `hande
frontend stopped`) and the crash-loop alerts (`matrix_crash_loop`,
`matrix_crash_loop_recovered` / `hande_crash_loop`,
`hande_crash_loop_recovered`). The shared modules log under their own names
(`telegram_bot.core.frontend.room_bot`, `.spool_notifier`, `.lifecycle`,
`.streaming`, `.wait_status`) instead of `telegram_bot.core.matrix.*`. Other
diagnostic log lines of the shared core still start with `Matrix`.

## /restart and the restart receipt (#2003)

`/restart` is the owner-only safe restart, mirroring Telegram's
`bot_commands._cmd_restart`: it schedules an external `systemd-run` transient
worker that waits out the delay and replaces the bridge process — the bridge
never restarts itself. It needs the owner's direct room and the
`CCC_BRIDGE_RESTART_HANDOFF=systemd` opt-in; anything else answers ⛔. On
success it replies `♻️ Restart scheduled (<id8>). I will report when the
replacement bridge is healthy.`; a scheduling failure answers ❌ with the
machine reason (e.g. `restart_already_pending`) and leaves the bridge running.
The unit is `CCC_BRIDGE_RESTART_UNIT` (empty resolves to
`ccc-matrix-bridge.service`; `restart_handoff.validate_unit` now accepts
`ccc-matrix-bridge*.service` alongside the Telegram units) and the delay is
`CCC_BRIDGE_RESTART_DELAY_SECONDS` (5-30 s).

While the opt-in is active a `matrix-restart-receipt` background leg polls the
receipt every 2 s (like `bot_lifecycle._restart_receipt_loop`): on a terminal
state it delivers `✅ Bridge restart completed (<id8>). New PID: <pid>.` or
`❌ Bridge restart failed (<id8>): <reason>.` exactly once to the chat that
asked, reverse-mapped through the direct-room map, and archives the receipt so
the next `/restart` can start. A room the map cannot reverse or a failed
delivery keeps the receipt pending for the next poll; the
`restart-receipt-<request_id>` enqueue key keeps a retry from posting the
notice twice.

## Transport robustness (#1959)

- **Retry pacing** — a retryable homeserver status (408/425/429/5xx) raises
  `MatrixTemporaryError` (still `matrix-temporary-error` in health). The leg
  waits the larger of its backoff (1 s doubling to 30 s) and the server's
  requested wait (`Retry-After`, or a 429 body's `retry_after_ms`, capped at
  300 s). A leg that ran ≥ 60 s before failing restarts its backoff at 1 s.
- **`/stop` never freezes the transport** — the control runs while
  `matrix_lock` is held, so the runner's graceful cancel is bounded (10 s);
  the turn task is then cancelled as before.
- **Unencrypted room** — a missing `m.room.encryption` state (404) stops the
  room as `encrypted-room-required`, not an opaque `matrix-http-404`.
- **Push spool** — a record that is valid JSON but not an object (`[]`, `"x"`)
  is archived like malformed input instead of jamming the spool head (both
  frontends).
- **Durable maps** — `matrix-ids.json` and `matrix-direct-rooms.json` are
  fsynced (file and directory) before and after the atomic rename.
- **Logs** — `nio`/`aiohttp`/`httpx`/`httpcore` records have their message,
  args and traceback withheld, as on the Grok frontends.
- `group-key-share-incomplete` already surfaces in health as a send retry label
  (#1820/#1963).
- **Inbox pruning** — the sync loop, at most hourly, replaces `done` job rows
  finished more than 48 h ago (outside the 24 h admission window) with a
  body-free tombstone (`pruned_jobs`: event id, digest, sent event id). A
  replayed sync, a re-queued self-job or notice key and a status-message
  lookup behave as with the full row; queued, running, uncertain and ready
  work is never touched. Rows done before the upgrade start their 48 h clock
  at the first open. SQLite reuses the freed pages, so `inbox.sqlite3` stops
  growing; it is not VACUUMed (the file does not shrink). The last non-empty
  pass is in meta `inbox_pruned`.

## Grok (`CCC_AGENT_PROVIDER=grok`) — owner direct room, opt-in family rooms

With the Grok provider, `CCC_CHANNEL=matrix` selects `core/grok_matrix_bot.py`
(`GrokMatrixBot`) instead of `MatrixBot`: the same restricted contract as the
Grok Telegram frontend ([GROK-BOT-PROVIDER.md](GROK-BOT-PROVIDER.md)) — text
only, one turn at a time, no `/new`/model/effort/approvals/history/files, the
persisted Grok journal as the only session authority — served through the
unchanged E2EE transport, room gate and event admission.

- **Direct room by default.** The Grok journal binds exactly one owner
  conversation. A config with `family_rooms` or `family_users` is refused
  before the transport opens (`grok_matrix_direct_room_only`) unless
  `CCC_GROK_MATRIX_FAMILY_ROOMS=1`; a message from any other sender, room
  kind or unlisted room gets a static denial and never reaches the journal or
  the Bot.
- **Family rooms (opt-in, `CCC_GROK_MATRIX_FAMILY_ROOMS=1`).** The listed
  `family_rooms` are served to the owner and the allowlisted `family_users`
  through the unchanged family gate: pinned `family_devices`/`identities`, and
  the bot must be addressed (`m.mentions`, a typed `@grok`, or a typed
  `@<alias>` from `mention_aliases`). What does not change: **every admitted
  family prompt enters the owner's one Grok conversation** (the family shares
  the owner's context and the exchange is visible in the owner's Grok app),
  one turn at a time across all rooms (`BUSY` otherwise), text only, and the
  reply is committed to the journal before the outbox posts it to the room it
  came from. The startup banner is still posted to the owner's direct rooms
  only. A family room admits exactly one bot (room gate), so the Grok bot must
  be that room's only bot.
- **Startup gates after the device authenticated:** single local Grok
  frontend (the same abstract socket as the Telegram frontend — Telegram and
  Matrix cannot serve the same Bot at once), persisted journal
  (`start_or_resume`), qualified host version, idle Bot. A failed gate closes
  the transport and exits; nothing is reset.
- `/status` describes the attachment; `/stop` and `/cancel <turn>` are the
  transport's controls and only cancel local waiting (the Bot's remote tools
  are not stopped). `CCC_MATRIX_INITIALIZE=1` provisions the bot device and
  exits without opening the journal, as for `MatrixBot`.
- The route still needs the Telegram identity keys (`TELEGRAM_BOT_TOKEN`,
  `CCC_GROK_TELEGRAM_BOT_ID`, `CCC_GROK_OWNER_ID`): they are the journal's
  immutable binding label, not a Telegram connection. No `getMe`/webhook
  check runs; the Matrix login and pinned owner devices are the identity gate.
- No streaming, typing/status bubbles, health.json tick or spool notifier:
  the reply is delivered by the outbox once the journal has committed it.

## health.json for the Matrix frontend

The Matrix unit writes `<BOT_DATA_DIR>/health.json` and `bot.pid` like the
Telegram bridge: bound to its own data dir at startup, `service`/`agent` marked
on start and stop, and a 10 s tick that records transport liveness (the
`telegram` block means the Matrix sync transport in this file) plus the in-flight
workload (`workload.turn_occupancy`, `active_requests`, `waiting_for_turn`).
Before this, the shared handler only recorded *turn* events, so an idle frontend
left the file frozen at its last turn and fleet freshness checks could not tell
idle from dead (observed 2026-09-21 on two nodes, stale since 09-19).

## /history and /resume (#1895 PR-B)

Same provider rules as Telegram, plain text: `/history` shows the last five
transcript messages for Claude (`get_recent_messages`) and Codex/Crush
(`read_runtime_session`); Piri and Danso resume by exact id and expose no
bounded history. `/resume` lists Codex/Crush runtime threads or Claude
sessions and stores a `resume_list`; the next **digit** reply switches to that
entry (provider mismatch and out-of-range are refused), any other reply clears
the list and is served normally. Claude browsing stays locked while private
memory is `audience-scoped` (`/new` instead); Danso reports the current
auto-resuming session; Piri accepts `/resume <session-id>`.

## Automatic memory writeback

Matrix and Telegram share `MemoryDistillMixin`: `/new`, provider changes,
automatic session expiry, opted-in completed-turn checkpoints and bounded
shutdown all enqueue the departing/current session in the channel's durable
`distill-journal`. Matrix also accepts `/distill` for an explicit queued save.
Matrix queues the departing session before `/model` changes its provider,
`/resume` selects another session, or `/skills` starts a new one. Successful
`/skills` responses participate in the same opted-in checkpoint policy.
The same snapshot, budget-gated extraction, audience-local sink and local Wiki
candidate workers run while the Matrix transport serves. Closing the transport
cancels its background workers and queues only bounded shutdown receipts; it
does not wait for an AI extraction. Private Matrix audiences retain the
`matrix` namespace; family rooms use the existing shared policy.

The current policy still applies: checkpoint thresholds default to zero; set
`CCC_MEMORY_DISTILL_CHECKPOINT_TURNS`, `_BYTES` or `_AGE_SECONDS` to opt in.
Extraction requires the configured provider budget. Local audience writeback
requires `CCC_BRIDGE_MEMORY_MODE=audience-scoped`; this change neither enables
it nor merges private memory stores. In unscoped Codex deployments, the existing
nunchi Codex feed independently collects the common Codex transcript tree.
`off` for `CCC_MEMORY_DISTILL_PROVIDER` or the global `distill.disabled` marker
prevents new bridge jobs. Wiki candidates remain local pending-review records.
