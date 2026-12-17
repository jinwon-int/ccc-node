# phone-search — fleet-internal search API over Android phones (#3206)

`phone_search.mjs` answers a search query by driving a fleet Android phone's
real Chrome over CDP and reading the **mobile** results page. It exists for the
cases the other fleet search paths miss: Korean results (Naver), results that
only look right on a phone, or a residential connection instead of a server.
It is slow (about 10–40 s a query) and deliberately rate limited — not a bulk
crawler.

```
phone_search.mjs serve  [--config F] [--listen 127.0.0.1:8791]   # HTTP API
phone_search.mjs query  [--config F] [--engine naver|google] [--device NAME] [-n N] <words...>
phone_search.mjs status [--config F]                              # per-device verdicts
phone_search_mcp.mjs                                              # MCP stdio tool -> serve
```

HTTP (`serve`, binds `127.0.0.1` unless told otherwise; there is no auth, keep it local):

| Request | Response |
|---|---|
| `GET /search?q=<words>&engine=naver\|google&n=10[&device=NAME][&resolve=0]` | `{engine, query, device, took_ms, phase_ms, cached, results:[{title, url, snippet[, display, url_resolved]}]}` |
| `GET /devices` | `[{name, ok, reason?}]` — why each device can or cannot take a query now |
| `GET /health` | `{ok:true}` |

Errors: `400` bad input, `503` no device available (body lists each device's reason) or the
engine showed a CAPTCHA/block page (that device then rests `cooldown_sec`).

MCP: `claude mcp add -s user phone-search -- node <checkout>/scripts/phone-search/phone_search_mcp.mjs`
(the tool forwards to `PHONE_SEARCH_URL`, default `http://127.0.0.1:8791`, so every session shares
one rate limit and one cache).

From another fleet node, reach that one service over ssh — no new port, no token:

```
claude mcp add -s user phone-search -e PHONE_SEARCH_SSH=<service host> -- node <checkout>/scripts/phone-search/phone_search_mcp.mjs
```

Keep the server name before `-e`: `-e` takes several values, so a name after it is read as one more
`KEY=value` and the command fails (`Invalid environment variable format`).

Each call runs `ssh -o BatchMode=yes -o ConnectTimeout=10 -o ControlMaster=no -W <addr> -- <host>`:
stdio forwarding to `PHONE_SEARCH_URL` as seen from that host (the default needs no change), no
remote command. It needs a non-interactive ssh login to that host and `AllowTcpForwarding` there,
and it adds an ssh handshake (about 1–4 s) to the 10–40 s search. A running master connection is
reused; none is started. `PHONE_SEARCH_TIMEOUT_MS` (default 90000) bounds a call either way.

The tool permission `mcp__phone-search__*` is pre-allowed in `claude/settings.base.json`, so a node
needs only the `claude mcp add` line. Root nodes drop `bypassPermissions`, and an allow entry added to
`~/.claude/settings.json` by hand is lost at the next re-render.

## How a query runs

1. Pick a device. `pick: "lru"` (default): every configured device is probed in parallel and the
   least recently used eligible one wins. `pick: "order"`: the device list is a preference order —
   devices are probed one at a time and the first eligible one wins, so later devices take over only
   while earlier ones are busy, resting, rate limited or otherwise ineligible.
2. Shared-screen devices take the screen lease (`scripts/device_lease.py`) first.
3. Bring Chrome to the front — a backgrounded Chrome can be frozen by Android's cached-app
   freezer, and then its DevTools socket queues connections without accepting them.
4. `adb forward tcp:0 localabstract:chrome_devtools_remote` on the phone (its own adb,
   self-loop `127.0.0.1:5555`), then an ssh `-L` tunnel — the same path as `phone-browser-mcp`.
   With `via`, the tunnel is chained: this node → via host (random port, retried on collision)
   → phone; the outer session runs with `-tt` so the inner hop ends with it.
5. CDP: new **isolated browser context** (no cookies, no profile), mobile user agent, open the
   results page, read it with a DOM-only extractor, dispose the context.
6. Clean up whatever happened: remove the forward, give the screen back (home screen, or off
   again if it was off), release the lease. A 60 s deadline covers steps 2–5.

Engines:

- **naver** (default): `m.search.naver.com`. Ads (`ader/adcr.naver.com`) and Naver's own search
  pages are dropped. Links are direct.
- **google**: result links are opaque `/goto` redirects. The resolver opens them one at a time in
  one helper tab, recording the target's first document request and failing it (the target page is
  never loaded), at most 5 per query. When Google shows its "checking your request" page the
  resolver stops for that query — it never waits it out or works around it. Unresolved results keep
  the Google link (`url_resolved: false`) and the site in `display`.

## Device config (outside the repository)

Default path `~/.config/phone-search/devices.json` (or `--config` / `PHONE_SEARCH_CONFIG`), mode 0600.
Start from `devices.example.json`. Real device names and network names do not belong in this repo.

| Key | Meaning |
|---|---|
| `home_ssids` | Wi-Fi names that count as "home" for `home_only` devices |
| `devices[].name`, `.ssh` | label and ssh host (Termux sshd with adb) |
| `.serial` | adb serial on the phone (default `127.0.0.1:5555`) |
| `.via` | reach the phone **through this fleet host** (its ssh key and network): commands and the DevTools tunnel take two hops. For a phone that trusts only one node. Not combinable with `lease` |
| `.ssh_port` | ssh port of the phone (e.g. Termux `8022`) when `.ssh` is `user@host` rather than an alias |
| `.enabled` | `false` = never used |
| `.consent` | if present it must be `"granted"` — for a device that belongs to someone else |
| `.lease` | `true` = shared screen: hold `device_lease.py` while the query runs |
| `.blackout` | `["HH:MM-HH:MM", …]` KST windows to stay away from (e.g. a scheduled job) |
| `.home_only` | only while on one of `home_ssids` (a device someone carries; avoids mobile data) |
| `.idle_only` | only while its screen is off; the screen is turned off again afterwards |
| `.min_interval_sec` | per-device gap between queries (default 10) |

Live checks, every query: adb reachable, **USB debugging on** (Chrome opens its DevTools socket only
then), no secure lock screen, not busy, not cooling down.

Top-level defaults: `pick` `"lru"` (or `"order"`), `min_interval_sec` 10, `cache_ttl_sec` 3600, `cooldown_sec` 1800,
`nav_timeout_ms` 15000, `deadline_ms` 60000, `max_results` 10, `lease_ttl` `"3m"`.

## Limits and care

- Automated queries can conflict with a search engine's terms. Keep it internal and low volume;
  the cache and per-device gap are there for that, and block pages stop a device instead of being
  retried.
- Every phone on one home connection shares one public IP: heavy use can bring CAPTCHAs to the
  people browsing from it.
- Logs: set `PHONE_SEARCH_DEBUG=1` for a per-step trace on stderr.

Tests: `scripts/phone-search/phone-search.test.sh` (no phone and no real ssh; the MCP tests use a
fake `ssh` and a local HTTP server).
