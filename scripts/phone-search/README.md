# phone-search — fleet-internal search API over Android phones (#3206)

`phone_search.mjs` answers a search query by driving a fleet Android phone's
real Chrome over CDP and reading the **mobile** results page. It exists for the
cases the other fleet search paths miss: Korean results (Naver), results that
only look right on a phone, or a residential connection instead of a server.
It is slow (about 10–40 s a query) and deliberately rate limited — not a bulk
crawler.

```
phone_search.mjs serve  [--config F] [--listen 127.0.0.1:8791]   # HTTP API
phone_search.mjs query  [--config F] [--engine ENGINE] [--device NAME] [-n N] <words...>
                        # ENGINE: naver | google | naver_shopping | aliexpress | coupang
phone_search.mjs status [--config F]                              # per-device verdicts
phone_search.mjs usage  [--config F] [--days N]                   # count-only usage, last N KST days (default 7)
phone_search_mcp.mjs                                              # MCP stdio tool -> serve
```

HTTP (`serve`, binds `127.0.0.1` unless told otherwise; there is no auth, keep it local):

| Request | Response |
|---|---|
| `GET /search?q=<words>&engine=<ENGINE>&n=10[&device=NAME][&resolve=0]` | `{engine, query, device, took_ms, phase_ms, cached, note?, results:[{title, url, snippet[, display, url_resolved][, product fields]}]}` |
| `GET /devices` | `[{name, ok, reason?}]` — why each device can or cannot take a query now |
| `GET /usage[?days=7]` | count-only totals for the last N KST days (1..366) — see [Usage counter](#usage-counter-3234) |
| `GET /health` | `{ok:true}` |

Errors: `400` bad input, `503` no device available (body lists each device's reason) or the
engine showed a CAPTCHA/block page (that device then rests `cooldown_sec`), `502` the engine's
entry page sent the isolated browser to a login page (no rest; the entry URL needs updating).

## Shopping engines (#3218)

| `engine` | Entry page | Results |
|---|---|---|
| `naver_shopping` | Naver search's shopping tab (`m.search.naver.com/search.naver?where=m_shop`) | price-comparison products (lowest price, `sellers`) and single-store products (sale and coupon price); links are Naver's own shopping redirects |
| `aliexpress` | `ko.aliexpress.com/w/wholesale-…` | products in KRW; `price_text` keeps the page wording (e.g. `₩1,517 · ₩707 가격 인하`) and the response carries a `note` |

Each product carries, when the page shows it: `price` (KRW integer), `original_price`,
`coupon_price`, `discount` (`"79%"`), `rating` (0–5), `reviews`, `sold` (`"10만+"`), `sellers`
(price comparison), `badges`, `price_text`. `snippet` is the same information on one line, so a
caller that reads only `title/url/snippet` still sees the price. Sponsored products (Naver
`ader.naver.com`, a "광고" line) are dropped, and AliExpress links lose their tracking parameters.

Limits worth knowing:

- Every web page is a **logged-out** visitor's view in a cookie-less context: no member prices,
  and AliExpress shows new-customer deals (many items at one low price) — check the item page
  before quoting. Nothing is logged in to, put in a cart or bought.
- `msearch.shopping.naver.com` sends such a browser to the Naver login page, which is why
  `naver_shopping` reads the shopping tab of Naver search instead (fewer items: about 10–20).
- The product list renders after the page loads: the extractor waits until the item count
  stops changing (at most 10 s), so a shopping query takes about 20–30 s.
- Results are cached for `cache_ttl_sec` (1 h) like any other query — but an answer with no
  results is never cached (it may be a refusal page the extractor did not recognise).

## Coupang, through its app (#3279)

`engine=coupang` does not open a web page (that engine was removed in #3256). It opens the
installed Coupang app at its own search link (`coupang://search?q=…`) and reads the results
screen through the adb shell (`coupang_app.mjs`). Korean words need no keyboard input.

- **Opt-in per device:** only devices with `"coupang_app": true` are used; the others answer
  `no-coupang-app`. A person signs in to the app on the device. The engine holds no credentials
  and never types: when the app asks for a login it stops (`502`).
- **Looks and scrolls only.** No product, cart, coupon or buy button is ever tapped. Afterwards
  the phone goes back to its home screen (and to sleep if it was asleep). The app is not
  force-stopped, which would silence its notifications. While someone has the app open on a lit
  screen the device answers `app-in-use`.
- **What comes back:** `price` (what this signed-in account sees, so member or coupon prices may
  be included), `original_price`, `discount`, `reviews` and delivery `badges`. The screen shows no
  product address, so `url` is a Coupang search for the product's name, for a person to open
  (`url_resolved: false`). Sponsored products are dropped; that label is the last line of a cell,
  so a cell cut off at the bottom of the screen is read only after the next scroll. The app gives
  a bare `-` for each search word it highlights in a name: these are filled in from the query when
  they clearly stand for it, otherwise shown as `…`.
- **Limits of its own**, counted for the whole service rather than per device (the devices share
  an account and a home IP): one search a minute (`app_min_interval_sec` 60), 20 a day
  (`app_daily_max`, from the usage files, so a restart does not reset it). A refusal or login page
  rests the engine for 6 h (`app_cooldown_sec` 21600), an unreadable screen for `cooldown_sec`.
  Nothing is retried or handed to another device. A restart does clear a running rest.
- **Risk to know:** Coupang's terms forbid automated access without its approval, for its web and
  app alike (#3255). The owner of this service chose to use it at this low volume. A refusal could
  affect the signed-in account as well as the shared home IP, and each search stays in the
  account's search history.
- **Reading the screen:** `uiautomator dump` first waits for a second without screen events, and a
  results page with a rotating banner never has one. `ui-dump/UiDump.java` prints the same tree
  without that wait (about 0.5 s). It is a 3.6 KB read-only helper built from the source here
  (`ui-dump/build.sh`, reproducible; a test ties the shipped `ui_dump_dex.mjs` to the source), put
  in the phone's `/data/local/tmp` for the search and removed afterwards. Do not pause the app
  with `am freeze` instead: Android then kills it.
- It depends on the app's screen layout (`result_recycler_view`, `edit_text`, `star_rating_text`;
  seen in 9.5.5). An app update can break it; the search then fails with "no product list".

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
| `.coupang_app` | `true` = the Coupang app on this device is installed, signed in and may be used for `engine=coupang` |

Live checks, every query: adb reachable, **USB debugging on** (Chrome opens its DevTools socket only
then), no secure lock screen, not busy, not cooling down.

Top-level defaults: `pick` `"lru"` (or `"order"`), `min_interval_sec` 10, `cache_ttl_sec` 3600, `cooldown_sec` 1800,
`nav_timeout_ms` 15000, `deadline_ms` 60000, `max_results` 10, `lease_ttl` `"3m"`, `app_min_interval_sec` 60, `app_daily_max` 20,
`app_cooldown_sec` 21600, `usage_dir`
(default `~/.local/state/phone-search/usage`, `false` = off), `usage_keep_days` 90.

## Usage counter (#3234)

Every search — through `serve` or a CLI `query` — adds one count to a file per KST day,
`<usage_dir>/YYYY-MM-DD.json` (mode 0600, written atomically):

```
{"schema":"phone-search.usage.v1","date":"2026-12-19","tz":"Asia/Seoul","total":4,
 "by_outcome":{"ok":2,"cached":1,"blocked":1},
 "by_engine":{"naver":{"ok":2,"cached":1},"naver_shopping":{"blocked":1}},
 "by_device":{"<config name>":{"ok":2,"blocked":1}},
 "live_ms":{"naver":{"count":2,"sum":9100,"max":5200}},"updated_at":"…"}
```

- Outcomes: `ok` (results), `empty` (a page with none), `cached`, `blocked` (CAPTCHA/block page),
  `login`, `no_device`, `bad_request`, `error`. `live_ms` covers only real page loads (`ok`/`empty`).
- **Nothing that was asked is stored**: no query text, no results, no caller. An engine outside the
  list is counted as `other`, and a device appears only under its config name (cached answers and
  failures before a device was picked have none), so no request string reaches the file.
- Files older than `usage_keep_days` are deleted (only `YYYY-MM-DD.json` names). A write failure
  never fails the search; it is reported once on stderr.
- Read it with `phone_search.mjs usage --days 30` on the service host, or `GET /usage?days=30`
  (from another node: `ssh -W 127.0.0.1:8791 <service host>`, the same path the MCP tool uses).

## Limits and care

- Automated queries can conflict with a search engine's terms. Keep it internal and low volume;
  the cache and per-device gap are there for that, and block pages stop a device instead of being
  retried.
- Every phone on one home connection shares one public IP: heavy use can bring CAPTCHAs to the
  people browsing from it.
- Logs: set `PHONE_SEARCH_DEBUG=1` for a per-step trace on stderr.

Tests: `scripts/phone-search/phone-search.test.sh` (no phone and no real ssh; the MCP tests use a
fake `ssh` and a local HTTP server).
