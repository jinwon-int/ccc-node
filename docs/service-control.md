# Service control

This node runs the native Claude Code posture: there is **no PreToolUse policy
hook** (the semantic guard was removed, TM-1306). The Fresh-Approval /
service-control boundary is now two things working together:

1. **Behavioral policy** the agent self-enforces from `CLAUDE.md` (what is
   autonomous vs. what needs fresh operator approval), and
2. **Real OS-level boundaries** — an unprivileged agent account plus root-owned
   wrappers and root-owned exact-unit allowlists — for anything that must be
   enforceable by the OS rather than by policy.

The catastrophic / injection set is **always** fresh-approval regardless of
lane: catastrophic `rm`, secret exfiltration, force-push/history-rewrite of
protected branches, DB destructive/migrate/replay, release/publish +
repo-visibility, host power-down (`poweroff`/`halt`), and operator-config
writes. These stay behaviorally gated because an unattended prompt injection
reading untrusted input (PRs, web, A2A) could otherwise trigger irreversible
damage; the OS-level boundaries below are the backstop for the destructive
subset.

## Policy (behavioral — self-enforced from CLAUDE.md)

- **Fleet-service lifecycle is autonomous**: `start`/`restart`/`reload`/`stop`/
  `kill` of units whose name carries `a2a`/`hermes`/`openclaw`/`worker` or is
  `ccc-telegram-bridge` — locally or toward a peer node
  (`ssh <node> systemctl restart <unit>`, `systemctl -H <node> …`).
- **Broker and Gateway lifecycle is fresh-approval**, and this overrides every
  autonomous bullet in this section: `start`/`restart`/`reload`/`stop`/`kill` of
  any unit or container whose name carries `broker` or `gateway`, by every route
  — local, peer, managed node, Compose reconciliation, or a host reboot that
  takes one down. A broker or Gateway serves other nodes, so its restart is
  never one node's own decision. A name that carries both kinds of token (for
  example `hermes-gateway`) is fresh-approval.
- **Managed-node operations are autonomous for operator-designated hosts**: a
  statement whose only remote reach (via `ssh`/`scp`/`rsync`/`sftp`/
  `systemctl -H`) is to an operator-managed host may deploy secrets/keys, clean
  up remote paths, run remote service **config** verbs (`enable`/`daemon-reload`),
  and reboot that host.
- **Reboot is autonomous on the LOCAL node and managed nodes** — `reboot` /
  `shutdown -r` is disruptive but recoverable (the node comes back). It stays
  fresh-approval for an unlisted remote host. Every reboot follows
  [`reboot-procedure.md`](reboot-procedure.md): export the waiting scheduled
  timers before it and restore them after it (#2827), because a reboot erases
  transient timers.
- **Local non-fleet apps the node self-manages are autonomous**: `systemctl`/
  `service`/`pm2`/`docker`/`podman` lifecycle of a LOCAL unit/container the
  operator designated as self-managed. System services you did not designate
  (`sshd`/`ufw`/`nginx`/…) stay fresh-approval. Direct local detached
  reconciliation (`docker compose up -d [services...]`) of those apps is
  autonomous; broker reconciliation is not (see above), and new runbook needs go
  through the reviewed `ccc-broker-reconcile` wrapper, not ad-hoc grammar. This
  does not replace the standing fresh approval requirement for cross-broker
  mutations.
- Everything else is fresh-approval: `systemctl`/`service`/`pm2` lifecycle of
  non-fleet units on unmanaged hosts, config-changing verbs on the local node,
  `pm2 delete`, and other docker/podman/kubectl lifecycle.
- The down-class of host lifecycle (`poweroff`/`halt`/`shutdown` without `-r`)
  requires fresh operator approval **everywhere** — local, managed, or unlisted —
  because a powered-off node stays offline until manual power-on.
- Pre-reviewed self-update remains available through `ccc-self-update.sh`; its
  operator config must be root-owned and unavailable for agent writes.
- Where a real privilege boundary is required (unprivileged agent account),
  pre-approved service lifecycle uses the installed `ccc-service-control`
  wrapper (`restart`/`start`/`stop`/`status`, #2892 B1) and exact `.service`
  names with their allowed verbs in `/etc/ccc-node/service-control.allow`.
- Broker Compose reconciliation, once approved, uses the installed
  `ccc-broker-reconcile` wrapper (root-owned, so the agent cannot alter the
  wrapper or its operator config) instead of raw `docker compose up -d`.
  New runbook needs are reviewed inside the wrapper.

## Operator installation (not performed by setup.sh)

This is intentionally a separate, reviewed host operation.  Never grant sudo
to the mutable copy inside a Git checkout.

1. Install `scripts/ccc-service-control.sh` as
   `/usr/local/libexec/ccc-service-control`, owned by `root:root`, mode `0755`.
2. Create `/etc/ccc-node/service-control.allow`, owned by `root:root`, mode
   `0600`, with one exact `.service` unit per line, optionally followed by the
   verbs it may receive (`restart`, `start`, `stop`, `status`, comma-separated).
   A bare unit line keeps its pre-#2892 meaning: `restart` plus read-only
   `status`. A unit listed twice or an unknown verb makes every call fail.
3. Grant the agent account passwordless sudo only for the installed wrapper.
   Do not use `SETENV`; the wrapper ignores allowlist overrides for real runs.
4. Keep the agent itself unprivileged and unable to write the wrapper,
   allowlist, sudoers entry, or self-update operator config.
5. Do not grant the agent Docker/Podman socket access, membership in the
   `docker` group, or broad Kubernetes credentials. Those are privilege
   boundaries equivalent to direct service/root control.

Example allowlist:

```text
# exact names; globs and aliases are rejected
a2a-hermes-worker.service   restart,start,stop,status
ccc-telegram-bridge.service
# an on-demand app the operator starts and stops per session
example-inbox.service       start,stop,status
```

Example sudoers shape (replace `ccc-agent` with the node's dedicated account):

```text
ccc-agent ALL=(root) NOPASSWD: /usr/local/libexec/ccc-service-control restart *, \
    /usr/local/libexec/ccc-service-control start *, \
    /usr/local/libexec/ccc-service-control stop *, \
    /usr/local/libexec/ccc-service-control status *
```

The wildcards do not grant arbitrary service control: the immutable wrapper
accepts only `<restart|start|stop|status> <exact-unit.service>`, rechecks the
root-owned allowlist for that unit **and verb** before invoking
`/usr/bin/systemctl`, and never passes `enable`, `disable`, `mask`,
`daemon-reload` or any other verb. `status` runs a fixed
`systemctl show --property=…` (state, PID, start time, restart count) and prints
no journal lines. The allowlist bounds what the account *can* do; whether an
action also needs owner approval (non-fleet units) is still the policy above.

### Read-only wrapper: `ccc-ro` (#2892)

Most of a node account's ad-hoc `sudo` is reading root-owned state (`cat`,
`ls`, `stat`, `grep`, `tail`, `crontab -l`, `docker ps`, firewall listings).
`scripts/ccc-ro.sh` gives those reads a fixed, allowlisted form so blanket
`NOPASSWD: ALL` can be replaced by a few wrapper lines. It never writes, never
runs a caller-supplied program, and never prints environment values.

Install it like `ccc-service-control`: `/usr/local/libexec/ccc-ro`,
`root:root 0755`, with `/etc/ccc-node/ro.allow` `root:root 0600`:

```text
# <kind> <absolute normalised path>  — paths are prefixes (a tree)
path /var/lib/example-app      # ls, stat, sha256, du, find (depth 1-3): metadata only
read /var/log/example-deploy.log   # cat (256 KiB cap), tail (1-500), grep -E (500 lines)
env  /etc/default/example-worker   # env-names: variable NAMES only
repo /opt/example-checkout     # git-head: `git log -1` hash/date/refs (no hooks, no fsmonitor)
cmd  fw                        # ufw status verbose, iptables -S, nft list ruleset
cmd  cron-root                 # crontab -l -u root
cmd  docker-ps                 # docker ps -a, fixed Names/Image/Status format
cmd  proc-env-names            # NAMES in /proc/<pid>/environ
```

```text
ccc-agent ALL=(root) NOPASSWD: /usr/local/libexec/ccc-ro *
```

Fail-closed rules the wrapper enforces itself (tested by `scripts/ccc-ro.test.sh`):

- Every path argument must be absolute; it is resolved with `realpath -e` and
  the **resolved** path must sit inside a grant of the right kind (`/x` does
  not cover `/x2`). A symlink pointing out of a grant is refused.
- A resolved path whose file or any ancestor is owned by the calling account
  (`SUDO_UID`), is world writable, or is group writable by a group the caller
  belongs to (`id -G`; an unknown membership counts as belonging) is refused —
  sticky ancestors such as `/tmp` excepted — so the caller cannot swap the
  target after the check.
- Content reads (`cat`/`tail`/`grep`) refuse secret-shaped names (`*.env`,
  `*.pem`, `*.key`, `id_*`, `*secret*`, `*token*`, `*passw*`, `.credentials*`,
  `authorized_keys`, sudoers/shadow, `/proc`) **and any file under an `env`
  grant** — list env files under `env` so only their names are readable. Name
  matching cannot recognise every secret: do not put a `read` grant over a
  directory that holds secret files.
- The allowlist itself must be root-owned, a regular non-symlink file and not
  group/world writable; an unknown kind, unknown `cmd`, relative or
  non-normalised path, or a grant of `/` makes every call fail.
- Each real run logs one line (`ccc-sudo: ccc-ro <subcommand> caller_uid=…`)
  to the journal, without arguments' contents.

`journalctl -u <unit>` and `systemctl show` need no sudo for an account in the
`adm` group, so they are deliberately not wrapped.

### Time-boxed approval window: `ccc-sudo-window` (#3070)

With `NOPASSWD: ALL` replaced by the wrapper lines above, the agent account can
restart allowlisted units and read allowlisted state, and nothing else. The
occasional write, deploy or ad-hoc root task still has to happen somehow.
`scripts/ccc-sudo-window.sh` opens a window for it: full sudo for **one
configured account**, for **at most 60 minutes**, with a **recorded reason**.

The point of the design is who may open it. **The agent session must not be
able to.** A session that can open its own window has no boundary, so this tool
is never listed in the agent account's sudoers. It is run by the operator, or
by root on another admin host acting on the operator's direct instruction — a
request from the agent session itself is not a reason to open one.

Operator installation (a separate, reviewed host operation, like the wrappers):

1. Install `scripts/ccc-sudo-window.sh` as `/usr/local/sbin/ccc-sudo-window`,
   owned by `root:root`, mode `0700`. Do **not** add a sudoers line for it.
2. Create `/etc/ccc-node/sudo-window.conf`, `root:root 0600`:

   ```text
   # the one account a window grants to (a plain name, no dots)
   account ccc-agent
   ```
3. Create the window directory on tmpfs at every boot, e.g.
   `/etc/tmpfiles.d/ccc-sudo-window.conf`:

   ```text
   d /run/ccc-sudo-window 0750 root root -
   ```
4. Include that directory from sudoers once, e.g. `/etc/sudoers.d/90-ccc-window`
   (`root:root 0440`, checked with `visudo -cf` before it is installed):

   ```text
   @includedir /run/ccc-sudo-window
   ```
5. Run `visudo -c` and confirm the agent account's `sudo -n -l` is unchanged
   while no window is open.

Use:

```text
ccc-sudo-window open 30 "deploy the canary build"   # 1-60 minutes, reason required
ccc-sudo-window status                               # open / closed, seconds left, reason
ccc-sudo-window close                                # close now
```

What the tool enforces (tested by `scripts/ccc-sudo-window.test.sh`):

- **The window cannot outlive a reboot.** The fragment lives only in the window
  directory, and the tool refuses a directory that is not on tmpfs. A failed
  timer therefore cannot leave a window open forever.
- **The expiry is scheduled before the window exists.** `open` schedules a
  transient timer (`ccc-sudo-window-close`) that runs `close expired`, and only
  then writes the fragment. If the timer cannot be scheduled, or the fragment
  fails `visudo -cf`, nothing is opened and the timer is cancelled.
- **The fragment has no caller-controlled text.** It is exactly
  `<account> ALL=(ALL) NOPASSWD: ALL`, with the account read from the root-owned
  config. The reason is stored beside it in a dotted file, which sudoers
  `@includedir` skips, and is refused if it is empty, longer than 360 bytes,
  multi-line or contains control characters.
- **One window at a time, no extension.** `open` is refused while a window is
  open; close it and open a new one. A window that is past its expiry but still
  present (the timer never fired) is reported as `stale` by `status` and
  removed by the next `open` or `close`.
- **Tampering is visible.** If the fragment is not exactly the expected line, is
  a symlink, or its metadata is missing, `status` reports `unexpected` and
  `open` is refused until `close` removes it.
- The config and the window directory must be root-owned, real (not symlinks)
  and not group/world writable; the account must exist, must not be root and
  must be a plain name. Any violation makes every call fail.
- `open`, `close` and expiry each log one line to the journal
  (`ccc-sudo-window: open account=… minutes=… opener_uid=… reason=…`). Commands
  run inside the window are in the journal as ordinary sudo lines.

How the agent session uses it: when a task needs more than the wrappers allow,
it stops and asks the operator for a window — minutes, reason, and the exact
commands it will run — and runs only those commands once the window is open.

What a window does not fix: while it is open the account has the same root
exposure as before. The cap, the reason and the tmpfs directory shrink that
exposure in time; they do not remove it. Work that keeps needing a window is a
candidate for its own fixed wrapper.

### Self-update systemctl front: `ccc-selfupdate-systemctl` (#3070)

`scripts/ccc-self-update.sh` calls its service manager as one executable
(`CCC_SELF_UPDATE_SYSTEMCTL`), so a node whose agent account has only the
wrapper lines above cannot point it at `sudo systemctl`. Before #3070 a
node-local wrapper did exactly that for non-`--user` calls; after the B2 sudo
cut that branch simply fails. `scripts/ccc-selfupdate-systemctl.sh` replaces it:

| Call | Goes to |
|---|---|
| `--user …` | `systemctl --user …`, no privilege (fills `XDG_RUNTIME_DIR`, which cron does not set) |
| `show` · `is-active` · `is-failed` · `is-enabled` · `status` · `cat` · `list-units` · `list-timers` | `systemctl …`, read-only, no privilege |
| `restart` · `start` · `stop` + exactly one unit | `sudo -n /usr/local/libexec/ccc-service-control <verb> <unit>` (a bare name gets `.service`) |
| anything else (`daemon-reload`, `enable`, `mask`, a second unit, a non-`.service` unit, metacharacters) | refused with exit 2 and a message pointing to the approval window — never `sudo systemctl` |

It grants nothing by itself: it runs as the calling account, and the only
privileged path is `ccc-service-control`, which rechecks its own allowlist per
unit and verb. Install it like the other wrappers — copy to
`/usr/local/sbin/ccc-selfupdate-systemctl`, `root:root 0755`, and set
`CCC_SELF_UPDATE_SYSTEMCTL` to that path in the self-update job. Units the
self-update allowlist restarts as `system:` must also be listed for `restart`
in `/etc/ccc-node/service-control.allow`.

### Token lock lifetime

The token PID file under `~/.telegram-bot-locks/` also carries the kernel
`flock`. Cleanup retains that file and its inode; an empty file after shutdown
is intentional. Unlinking it while any holder still has its descriptor open
would let another launcher create a new inode and acquire a second lock.

Shell stop/supervisor cleanup, launchd uninstall and Python health cleanup use
`bridge/token_lock.py`. It reads PID metadata only under a nonblocking lock,
reuses the inherited holder descriptor when appropriate, and clears an
eligible PID in place with mode 0600. Closing the helper does not unlock the
holder's descriptor. Busy locks and live foreign claims are preserved;
symlinks, hardlinks, unsafe parents and malformed metadata are not changed.
If Python or safe cleanup is unavailable, stale bookkeeping stays for the
existing next-claim recovery path. The no-Python mkdir fallback is retained,
but it is not the kernel-lock guarantee used by a running Python bridge.

All cleanup writers must use this protocol. Older checkouts or external
scripts that delete/replace token lock files can still split the lock inode;
update those writers together before relying on this across a fleet
transition. Do not remove active lock files during maintenance. This change
protects cleanup versus acquisition; it does not serialize every lifecycle
command or prove an end-to-end production single-poller transition.

### Bridge restart drain

Canonical Linux bridge units use a bounded graceful-restart contract. On the
first `SIGTERM`/`SIGINT`, the bridge closes provider admission before sampling
workload. Requests that reached the gate first may finish; later requests get a
typed `bridge_draining` response and must be retried against the replacement.
The workload snapshot covers active provider turns, accepted Telegram run
tasks, and Claude Bash tasks whose run-in-background ID has not yet received a
terminal task notification. Idle bridges stop immediately.

The in-process drain window is 45 seconds. The unit uses `KillMode=mixed`, so
the first stop signal reaches only the bridge main process rather than killing
its provider/Bash children concurrently. `TimeoutStopSec=70` and
`SendSIGKILL=yes` are the fail-safe: after the drain and bounded application /
runtime cleanup budget, systemd kills any remaining process in the cgroup.
Nothing is moved to a detached scope, so the orphan-tree protection from #303
is preserved. A second termination signal explicitly skips the remaining drain;
an operator who needs an immediate hard stop can use systemd's `SIGKILL`
facility, accepting loss of in-flight work.

Unmanaged `start.sh --stop` and `--restart` also allow 70 seconds for all
snapshotted bot/supervisor targets together. A daemon supervisor forwards the
first TERM to its direct bot child; the outer stop driver does not repeat that
signal. At the deadline it kills only remaining targets, then observes exit
for at most two more seconds. A surviving or newly discovered project bot
causes failure and keeps PID/token-lock bookkeeping; restart must not launch
on top of it. This is a bounded drain, not a guarantee that work exceeding the
45-second application window will finish. `CCC_BRIDGE_STOP_GRACE_SECONDS`
accepts integer1–3600 to explicitly change the outer allowance; a value below70
can interrupt drain/cleanup. Managed systemd restarts still belong to systemd.
Unmanaged signalling targets the bot/supervisor, not an entire cgroup; the
systemd descendant-cleanup guarantee does not extend to this path.

`systemctl stop` uses the same bounded drain and still leaves the service
stopped; `Restart=always` does not override an explicit systemd stop. A normal
restart—including one issued through `ccc-service-control`—drains and then
starts the replacement. Transport-only Telegram reconnects do not enter this
process-shutdown path. The wrapper's exact allowlist, ownership checks, and
accepted command shape are unchanged.

Existing ccc-generated main units gain this policy through the normal
setup/self-update reconciliation (daemon-reload only; the current service is
not restarted by reconciliation). Bespoke units remain untouched and are not
covered until an operator deliberately normalizes their main-unit policy.

### Broker Compose reconcile wrapper

Same trust model (never grant to a mutable checkout copy):

1. Install `scripts/ccc-broker-reconcile.sh` as
   `/usr/local/libexec/ccc-broker-reconcile`, owned by `root:root`, mode `0755`.
2. Create `/etc/ccc-node/broker-reconcile.dir`, owned by `root:root`, mode
   `0600`, containing the single absolute broker project directory.
3. Create `/etc/ccc-node/broker-reconcile.allow`, owned by `root:root`, mode
   `0600`, with one exact Compose service name per line.
4. The agent invokes
   `/usr/local/libexec/ccc-broker-reconcile <service> [<service>...]` with exact
   service tokens. The wrapper rechecks itself and both root-owned config files,
   rejects daemon/Compose environment overrides, serializes the run against any
   other concurrent reconcile (an exclusive flock on the fixed project
   directory itself; wait budget `CCC_BROKER_RECONCILE_LOCK_WAIT` seconds,
   default 120), `cd`s to the fixed project dir,
   exports `A2A_BROKER_REVISION=$(git rev-parse HEAD)`, and runs
   `/usr/bin/docker compose up -d <allowlisted services>`. After docker
   returns, it re-reads HEAD and fails loudly if the checkout moved mid-run,
   so containers never silently keep an `A2A_BROKER_REVISION` label that does
   not match the Compose payload docker actually used (#1133).

Scope note: this wrapper performs no `sudo` and no privilege escalation. Its
purpose is wrapper/config and command-shape **integrity** — keeping the runbook
as a single reviewed root-owned entrypoint — not privilege reduction or
integrity of the broker checkout/Compose payload itself. The serialization and
the stale-label guard above ARE part of the contract: at most one reconcile
runs at a time against the fixed project directory, and a run whose label no
longer matches the checkout is reported as failed (re-run to converge). The
guard detects drift; it still cannot attest that the checkout content itself
is the intended one. For unattended
reconciliation the agent account still needs Docker
access, which remains a host-root-equivalent grant (see the note above); the
wrapper does not change that boundary.

### Relay gate: `ccc-relay-gate` (#3070 P1)

The gh-pr-flow relay helpers used to run `ssh <relay> bash -s -- … <<'REMOTE'`:
the agent account's key could run **any** command as root on the relay, and the
relay root can log into the agent's node as root (recovery, approval window).
That two-step path gave a non-root agent root on its own node without sudo.
`scripts/relay/ccc-relay-gate.sh` closes the first step. The key is pinned to
the gate, and the gate accepts only:

| Request | Runs |
|---|---|
| `ccc-relay-gate version` | prints `ccc-relay-gate 1` (helpers probe this first) |
| `ccc-relay-gate approve-pr …` · `approve-deployment …` · `merge-pr …` · `repo-hygiene …` | `bash /usr/local/libexec/ccc-relay/<verb>.sh …` — the relay half of `approve-via-relay.sh` · `approve-deployment-via-relay.sh` · `merge-via-relay.sh` · `repo-hygiene-via-relay.sh`, unchanged |
| `ccc-relay-gate approve-pr-delegated …` · `delegated-stop …` | the [delegated approval gate](delegated-approval-gate.md) (#2137), off by default and installed separately |
| `ccc-relay-gate gh-app-mint …` | mints a one-repository, one-hour [GitHub credential](gh-app-credential.md) (#3070 P5), off by default and installed separately |
| `rsync --server --sender … . <wiki_dir>` (forced command only) | `rsync …` — wiki-agent's read-only cache sync of the configured Wiki source |

Every argument must match `[A-Za-z0-9@._:/=+,-]+` without `..`; an empty
argument travels as `@empty@`. Anything else — an empty command, `bash`,
`sh -c`, an unknown verb, shell metacharacters, a newline, a receiving rsync, a
second path, `--remove-source-files` — is refused with a message and nothing
runs. A relay half that is a symlink, not owned by root, or group/world-writable
is refused too. The gate logs the verb and the argument count (not the
arguments) with `logger -t ccc-relay-gate`. `CCC_RELAY_GATE_*` overrides exist
for tests and are ignored for any call that arrived over ssh.

**Install on the relay node** (operator, under approval — the helpers refuse
with exit `69` and a pointer here until this is done, so install it right after
the merge and before nodes self-update):

1. `scripts/relay/ccc-relay-gate.sh` → `/usr/local/sbin/ccc-relay-gate`,
   `root:root 0755`.
2. `scripts/relay/{approve-pr,approve-deployment,merge-pr,repo-hygiene}.sh` →
   `/usr/local/libexec/ccc-relay/`, directory and files `root:root 0755`.
3. If the relay serves wiki-agent's cache: `/etc/ccc-node/relay-gate.conf`,
   `root:root 0644`, one line `wiki_dir <absolute path of the Wiki source>`.
4. From an agent node: `ssh <relay> ccc-relay-gate version` prints
   `ccc-relay-gate 1`; a helper with `--dry-run` passes.
5. Pin the key — back up the relay root's `authorized_keys`, then prefix that
   agent account's key line with
   `restrict,command="/usr/local/sbin/ccc-relay-gate"`. Leave the keys used for
   recovery and for opening approval windows alone.
6. Verify from the agent node: `ssh <relay> true` and `ssh <relay> bash -s`
   are refused (`unknown verb`); `--dry-run` of each helper and
   `wiki-agent sync-cache` still work. Roll back by restoring the backed-up
   line.

The helpers and the relay halves are one interface: after a merge that touches
`scripts/relay/`, reinstall step 2 before the nodes pick up the new helpers.
Out of scope here: the relay root → agent node path itself (it is how windows
open and how the node is recovered), and keys of other nodes that can log into
the agent's node as root (#3070 P2).

## Verification

```bash
bash scripts/ccc-service-control.test.sh
bash scripts/ccc-sudo-window.test.sh
bash scripts/ccc-broker-reconcile.test.sh
bash scripts/validate-harness.sh
```

Host rollout, account/sudoers changes, and service restarts require separate
approval and node-by-node verification.
