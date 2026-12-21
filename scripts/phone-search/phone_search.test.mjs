// Unit tests for the pure parts of phone_search.mjs (#3206). No phone, no network.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { spawnSync } from "node:child_process";
import {
  DEFAULTS, ENGINES, ENGINE_NOTES, EXTRACTORS, PhoneSearch, RETIRED_ENGINES, SHOPPING_ENGINES, USAGE_SCHEMA, UsageCounter,
  addUsage, buildSearchUrl, cacheKey, eligibility, emptyUsage,
  groupDigits, inWindow, isGoogleRedirect, kstDate, kstMinutes, loadConfig, mobileUserAgent, normalizeResults,
  parseProbe, parseWindow, pickDevice, pruneUsage, shopFields, shopSnippet, shouldCache, shq, sshArgv, summarizeUsage,
  tunnelArgv, usageDir, usageOutcome,
} from "./phone_search.mjs";

// 2026-12-17 12:00 KST == 03:00 UTC
const NOON_KST = Date.UTC(2026, 11, 17, 3, 0, 0);
const GOOD = { adb: "device", adbEnabled: "1", lockDisabled: "true", wakefulness: "Asleep", ssid: "home-net" };
const CFG = { ...DEFAULTS, home_ssids: ["home-net"] };

test("kstMinutes reads Asia/Seoul wall time", () => {
  assert.equal(kstMinutes(new Date(NOON_KST)), 12 * 60);
  assert.equal(kstMinutes(new Date(Date.UTC(2026, 11, 17, 15, 30))), 30); // 00:30 next day KST
});

test("parseWindow / inWindow: plain, wrap-around, malformed", () => {
  assert.deepEqual(parseWindow("09:30-10:05"), [570, 605]);
  assert.equal(parseWindow("9:3-10:00"), null);
  assert.equal(parseWindow("24:00-01:00"), null);
  assert.equal(inWindow(580, "09:30-10:05"), true);
  assert.equal(inWindow(605, "09:30-10:05"), false); // end exclusive
  assert.equal(inWindow(10, "23:00-01:00"), true);
  assert.equal(inWindow(120, "23:00-01:00"), false);
  assert.equal(inWindow(580, "garbage"), false);
});

test("buildSearchUrl encodes the query per engine", () => {
  assert.equal(buildSearchUrl("naver", "a b&c"), "https://m.search.naver.com/search.naver?where=m&query=a%20b%26c");
  assert.match(buildSearchUrl("google", "x"), /^https:\/\/www\.google\.com\/search\?q=x&hl=ko&gl=kr$/);
  assert.throws(() => buildSearchUrl("bing", "x"));
});

test("shopping engines (#3218): entry pages, one extractor per engine", () => {
  // the Naver search shopping tab, not msearch.shopping.naver.com (that one sends a logged-out browser to log in)
  assert.equal(buildSearchUrl("naver_shopping", "a&b"), "https://m.search.naver.com/search.naver?where=m_shop&query=a%26b");
  assert.equal(buildSearchUrl("aliexpress", " usb c  케이블 "),
    "https://ko.aliexpress.com/w/wholesale-usb-c-%EC%BC%80%EC%9D%B4%EB%B8%94.html?SearchText=%20usb%20c%20%20%EC%BC%80%EC%9D%B4%EB%B8%94%20");
  for (const e of SHOPPING_ENGINES) assert.ok(ENGINES.includes(e), e);
  for (const e of ENGINES) {
    assert.equal(typeof EXTRACTORS[e], "string", `extractor for ${e}`);
    assert.doesNotThrow(() => new Function(`return ${EXTRACTORS[e]};`), `extractor for ${e} parses`);
  }
  assert.match(ENGINE_NOTES.aliexpress, /logged-out/);
});

test("coupang is off (#3256): refused with the reason before any device, page or cache", async () => {
  assert.ok(!ENGINES.includes("coupang"));
  assert.ok(!SHOPPING_ENGINES.includes("coupang"));
  assert.equal(EXTRACTORS.coupang, undefined, "no page script for coupang");
  assert.throws(() => buildSearchUrl("coupang", "x"), /unknown engine/);
  for (const e of Object.keys(RETIRED_ENGINES)) assert.ok(!ENGINES.includes(e), `${e} is retired, not an engine`);
  assert.match(RETIRED_ENGINES.coupang, /#3256/);
  assert.match(RETIRED_ENGINES.coupang, /naver_shopping/);

  const dir = usageTmp("retired");
  const ps = new PhoneSearch({ ...DEFAULTS, devices: [] }, { usage: new UsageCounter({ ...DEFAULTS, usage_dir: dir }) });
  Object.defineProperty(ps.cfg, "devices", { get() { throw new Error("a device was looked at"); } });
  ps.cache = { get() { throw new Error("the cache was looked at"); } };
  const refused = (e) => e.http === 400 && /engine coupang is off \(#3256\)/.test(e.message);
  await assert.rejects(ps.searchOnce("보조배터리", { engine: "coupang" }), refused);
  await assert.rejects(ps.search("보조배터리", { engine: "coupang", device: "p1" }), refused);
  const d = JSON.parse(fs.readFileSync(path.join(dir, fs.readdirSync(dir)[0]), "utf8"));
  assert.deepEqual(d.by_outcome, { bad_request: 1 });
  assert.deepEqual(d.by_engine, { other: { bad_request: 1 } }, "a retired name is counted as other, like any unknown engine");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("shouldCache: only answers with results", () => {
  assert.equal(shouldCache({ results: [{ title: "t", url: "https://e.example/" }] }), true);
  assert.equal(shouldCache({ results: [] }), false);
  assert.equal(shouldCache({}), false);
  assert.equal(shouldCache(null), false);
});

test("groupDigits / shopSnippet: one line from the product fields", () => {
  assert.equal(groupDigits(19800), "19,800");
  assert.equal(groupDigits(1234567), "1,234,567");
  assert.equal(groupDigits(980), "980");
  assert.equal(shopSnippet({ price: 19800, original_price: 98550, discount: "79%", rating: 5, reviews: 11860, badges: ["판매자로켓", "무료배송"] }),
    "19,800원 · 정가 98,550원 · 79% · ★5 (11,860) · 판매자로켓 · 무료배송");
  assert.equal(shopSnippet({ price: 25070, rating: 4.88, reviews: 5711, sellers: 46 }), "25,070원 · ★4.88 (5,711) · 판매처 46곳");
  assert.equal(shopSnippet({ price: 39400, coupon_price: 32300 }), "39,400원 · 쿠폰 적용 32,300원");
  // the page's own wording wins over the bare number; an "original" below the price is not a list price
  assert.equal(shopSnippet({ price: 1517, original_price: 707, price_text: "₩1,517 · ₩707 가격 인하", sold: "5,000+" }),
    "₩1,517 · ₩707 가격 인하 · 5,000+ 판매");
  assert.equal(shopSnippet({ reviews: 3 }), "리뷰 3");
  assert.equal(shopSnippet({}), "");
});

test("shopFields keeps well-formed product fields only", () => {
  assert.deepEqual(shopFields({
    price: 19800.4, original_price: -1, coupon_price: "100", reviews: 11860, sellers: Infinity,
    rating: 4.876, discount: "79%", sold: " 10만+ ", price_text: " ₩1,517   ·  x ", badges: ["무료배송", "무료배송", 3, " ", "a".repeat(40)],
  }), {
    price: 19800, reviews: 11860, rating: 4.88, discount: "79%", sold: "10만+", price_text: "₩1,517 · x",
    badges: ["무료배송", "a".repeat(30)],
  });
  assert.deepEqual(shopFields({ rating: 0, discount: "100%", badges: [] }), {});
  assert.deepEqual(shopFields({ rating: 7 }), {});
  assert.deepEqual(shopFields(null), {});
});

test("normalizeResults: product fields pass through and fill an empty snippet", () => {
  const out = normalizeResults([
    { title: "보조배터리 A", url: "https://shop.example/p/1", price: 19800, original_price: 98550, discount: "79%", rating: 5, reviews: 11860, badges: ["무료배송"], junk: "x" },
    { title: "B", url: "https://e.example/b", snippet: "given", price: 1000 },
  ], 5);
  assert.deepEqual(out[0], {
    title: "보조배터리 A", url: "https://shop.example/p/1",
    snippet: "19,800원 · 정가 98,550원 · 79% · ★5 (11,860) · 무료배송",
    price: 19800, original_price: 98550, discount: "79%", rating: 5, reviews: 11860, badges: ["무료배송"],
  });
  assert.equal(out[1].snippet, "given");
  assert.equal(out[1].price, 1000);
});

test("cacheKey normalizes spacing and case", () => {
  assert.equal(cacheKey("naver", "  Foo   Bar ", 5), cacheKey("naver", "foo bar", 5));
  assert.notEqual(cacheKey("naver", "foo", 5), cacheKey("google", "foo", 5));
});

test("eligibility: config refusals come first", () => {
  assert.equal(eligibility({ name: "a", enabled: false }, GOOD, NOON_KST, {}, CFG).reason, "disabled");
  assert.equal(eligibility({ name: "a", consent: "pending" }, GOOD, NOON_KST, {}, CFG).reason, "consent-pending");
  assert.equal(eligibility({ name: "a", consent: "granted" }, GOOD, NOON_KST, {}, CFG).ok, true);
  assert.match(eligibility({ name: "a", blackout: ["11:30-12:30"] }, GOOD, NOON_KST, {}, CFG).reason, /^blackout/);
  assert.equal(eligibility({ name: "a", blackout: ["09:30-10:05"] }, GOOD, NOON_KST, {}, CFG).ok, true);
});

test("eligibility: in-process state", () => {
  const dev = { name: "a" };
  assert.equal(eligibility(dev, GOOD, NOON_KST, { busy: true }, CFG).reason, "busy");
  assert.equal(eligibility(dev, GOOD, NOON_KST, { cooldownUntil: NOON_KST + 1 }, CFG).reason, "cooldown");
  assert.equal(eligibility(dev, GOOD, NOON_KST, { lastUsed: NOON_KST - 5000 }, CFG).reason, "rate-limit");
  assert.equal(eligibility(dev, GOOD, NOON_KST, { lastUsed: NOON_KST - 11000 }, CFG).ok, true);
  assert.equal(eligibility({ name: "a", min_interval_sec: 60 }, GOOD, NOON_KST, { lastUsed: NOON_KST - 30000 }, CFG).reason, "rate-limit");
});

test("eligibility: live probe", () => {
  const dev = { name: "a" };
  assert.equal(eligibility(dev, null, NOON_KST, {}, CFG).reason, "unreachable");
  assert.equal(eligibility(dev, { unreachable: true }, NOON_KST, {}, CFG).reason, "unreachable");
  assert.equal(eligibility(dev, { ...GOOD, adb: "offline" }, NOON_KST, {}, CFG).reason, "adb");
  assert.equal(eligibility(dev, { ...GOOD, adbEnabled: "0" }, NOON_KST, {}, CFG).reason, "usb-debugging-off");
  assert.equal(eligibility(dev, { ...GOOD, lockDisabled: "false" }, NOON_KST, {}, CFG).reason, "secure-lock");
});

test("eligibility: home_only and idle_only (a device someone carries)", () => {
  const tab = { name: "tab", home_only: true, idle_only: true };
  assert.equal(eligibility(tab, GOOD, NOON_KST, {}, CFG).ok, true);
  assert.equal(eligibility(tab, { ...GOOD, ssid: "office" }, NOON_KST, {}, CFG).reason, "not-home");
  assert.equal(eligibility(tab, { ...GOOD, ssid: "" }, NOON_KST, {}, CFG).reason, "not-home"); // on mobile data
  assert.equal(eligibility(tab, { ...GOOD, wakefulness: "Awake" }, NOON_KST, {}, CFG).reason, "in-use");
  assert.equal(eligibility(tab, GOOD, NOON_KST, {}, { ...CFG, home_ssids: [] }).reason, "not-home");
});

test("pickDevice: least recently used among eligible", () => {
  const a = { name: "a" }, b = { name: "b" }, c = { name: "c" };
  const cands = [
    { dev: a, verdict: { ok: true } },
    { dev: b, verdict: { ok: true } },
    { dev: c, verdict: { ok: false, reason: "busy" } },
  ];
  assert.equal(pickDevice(cands, { a: { lastUsed: 200 }, b: { lastUsed: 100 }, c: {} }), b);
  assert.equal(pickDevice(cands, { a: {}, b: { lastUsed: 100 } }), a);
  assert.equal(pickDevice([{ dev: c, verdict: { ok: false } }], {}), null);
});

test("normalizeResults: dedupe, drop non-http and empty titles, cap, keep display/url_resolved", () => {
  const out = normalizeResults([
    { title: " A  title ", url: "https://x.example/1", snippet: " s1 " },
    { title: "dup", url: "https://x.example/1" },
    { title: "", url: "https://x.example/2" },
    { title: "js", url: "javascript:void(0)" },
    { title: "B", url: "https://www.google.com/goto?url=abc", display: "https://y.example", url_resolved: false },
    { title: "C", url: "https://z.example/" },
  ], 2);
  assert.deepEqual(out, [
    { title: "A title", url: "https://x.example/1", snippet: "s1" },
    { title: "B", url: "https://www.google.com/goto?url=abc", snippet: "", display: "https://y.example", url_resolved: false },
  ]);
});

test("parseProbe reads key=value lines", () => {
  assert.deepEqual(parseProbe("adb=device\nadbEnabled=1\nssid=my=net\n\njunk"), { adb: "device", adbEnabled: "1", ssid: "my=net" });
});

test("shq quotes for a POSIX shell", () => {
  assert.equal(shq("a'b"), "'a'\\''b'");
  assert.equal(shq("plain"), "'plain'");
});

test("isGoogleRedirect", () => {
  assert.equal(isGoogleRedirect("https://www.google.com/goto?url=x"), true);
  assert.equal(isGoogleRedirect("https://www.google.co.kr/url?q=x"), true);
  assert.equal(isGoogleRedirect("https://www.google.com/search?q=x"), false);
  assert.equal(isGoogleRedirect("https://namu.wiki/w/x"), false);
  assert.equal(isGoogleRedirect("not a url"), false);
});

test("mobileUserAgent keeps the major version", () => {
  assert.match(mobileUserAgent("Chrome/159.0.8154.58"), /Chrome\/159\.0\.0\.0 Mobile Safari/);
  assert.match(mobileUserAgent(undefined), /Chrome\/158\.0\.0\.0 Mobile/);
});

test("sshArgv: direct, with port, and through via", () => {
  const direct = sshArgv({ ssh: "phone-a" }, ["sh", "-s"]);
  assert.deepEqual(direct.slice(-3), ["phone-a", "sh", "-s"]);
  assert.ok(direct.includes("ControlMaster=auto"));
  const port = sshArgv({ ssh: "u@10.0.0.2", ssh_port: 8022 }, ["sh", "-s"]);
  assert.deepEqual(port.slice(-5), ["-p", "8022", "u@10.0.0.2", "sh", "-s"]);
  const via = sshArgv({ ssh: "u@10.0.0.2", ssh_port: 8022, via: "hop" }, ["sh", "-s"]);
  const i = via.indexOf("hop");
  assert.ok(i > 0 && via[i + 1] === "ssh", "outer hop runs ssh on the via host");
  assert.deepEqual(via.slice(-5), ["-p", "8022", "u@10.0.0.2", "sh", "-s"]);
  assert.ok(!via.slice(i).some((w) => /ControlMaster/.test(w)), "inner hop is a plain connection");
});

test("tunnelArgv: one forward direct, two chained forwards through via", () => {
  const direct = tunnelArgv({ ssh: "phone-a" }, 5000, 37000, null);
  assert.ok(direct.includes("-N") && direct.includes("127.0.0.1:5000:127.0.0.1:37000"));
  assert.ok(direct.includes("ControlPath=none"), "tunnel never rides a shared master");
  const via = tunnelArgv({ ssh: "u@10.0.0.2", ssh_port: 8022, via: "hop" }, 5000, 37000, 42000);
  assert.ok(via.includes("-tt"), "inner hop gets SIGHUP when the outer session ends");
  assert.ok(via.includes("127.0.0.1:5000:127.0.0.1:42000"));
  assert.ok(via.includes("127.0.0.1:42000:127.0.0.1:37000"));
  assert.equal(via[via.length - 1], "u@10.0.0.2");
});

test("loadConfig validates via / ssh_port and refuses lease through via", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ps-cfg-"));
  const write = (devices) => { const f = path.join(dir, "d.json"); fs.writeFileSync(f, JSON.stringify({ devices })); return f; };
  const ok = loadConfig(write([{ name: "p", ssh: "u@10.0.0.2", ssh_port: 8022, via: "hop" }]));
  assert.equal(ok.devices[0].via, "hop");
  assert.throws(() => loadConfig(write([{ name: "p", ssh: "x", via: "hop", lease: true }])), /lease is not supported through via/);
  assert.throws(() => loadConfig(write([{ name: "p", ssh: "x", ssh_port: 70000 }])), /bad ssh_port/);
  assert.throws(() => loadConfig(write([{ name: "p", ssh: "x", via: "a b" }])), /bad via/);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("pickDevice order mode: first eligible in config order, later ones take over", () => {
  const a = { name: "a" }, b = { name: "b" }, c = { name: "c" };
  const st = { a: { lastUsed: 900 }, b: { lastUsed: 100 }, c: {} };
  const all = [{ dev: a, verdict: { ok: true } }, { dev: b, verdict: { ok: true } }, { dev: c, verdict: { ok: true } }];
  assert.equal(pickDevice(all, st, "order"), a, "order ignores recency");
  assert.equal(pickDevice(all, st, "lru"), c);
  const aBusy = [{ dev: a, verdict: { ok: false, reason: "rate-limit" } }, { dev: b, verdict: { ok: true } }];
  assert.equal(pickDevice(aBusy, st, "order"), b);
});

test("loadConfig: pick defaults to lru and rejects unknown modes", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ps-pick-"));
  const f = path.join(dir, "d.json");
  fs.writeFileSync(f, JSON.stringify({ devices: [{ name: "p", ssh: "p" }] }));
  assert.equal(loadConfig(f).pick, "lru");
  fs.writeFileSync(f, JSON.stringify({ pick: "order", devices: [{ name: "p", ssh: "p" }] }));
  assert.equal(loadConfig(f).pick, "order");
  fs.writeFileSync(f, JSON.stringify({ pick: "random", devices: [] }));
  assert.throws(() => loadConfig(f), /pick must be one of/);
  fs.rmSync(dir, { recursive: true, force: true });
});

// ---------------------------------------------------------------- usage counter (#3234)

const usageTmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `ps-usage-${tag}-`));
const readDay = (dir, date) => JSON.parse(fs.readFileSync(path.join(dir, `${date}.json`), "utf8"));

test("kstDate: the KST day turns at 15:00 UTC", () => {
  assert.equal(kstDate(Date.UTC(2026, 11, 18, 14, 59, 59)), "2026-12-18");
  assert.equal(kstDate(Date.UTC(2026, 11, 18, 15, 0, 0)), "2026-12-19");
  assert.equal(kstDate(NOON_KST), "2026-12-17");
});

test("usageDir: default under the home state dir, configurable, false turns it off", () => {
  assert.equal(usageDir({}), path.join(os.homedir(), ".local", "state", "phone-search", "usage"));
  assert.equal(usageDir({ usage_dir: "/x/y" }), "/x/y");
  assert.equal(usageDir({ usage_dir: false }), null);
  assert.equal(DEFAULTS.usage_keep_days, 90);
});

test("usageOutcome classifies every way a search ends", () => {
  assert.equal(usageOutcome({ results: [{}] }), "ok");
  assert.equal(usageOutcome({ results: [] }), "empty");
  assert.equal(usageOutcome({ results: [{}], cached: true }), "cached");
  assert.equal(usageOutcome(undefined, { http: 400 }), "bad_request");
  assert.equal(usageOutcome(undefined, { http: 503, usage: "no_device" }), "no_device");
  assert.equal(usageOutcome(undefined, { http: 503, usage: "blocked" }), "blocked");
  assert.equal(usageOutcome(undefined, { http: 502, usage: "login" }), "login");
  assert.equal(usageOutcome(undefined, { usage: "made-up" }), "error");
  assert.equal(usageOutcome(undefined, new Error("cdp closed")), "error");
});

test("addUsage: counts per outcome/engine/device; live time only for real page loads", () => {
  const d = emptyUsage("2026-12-19");
  addUsage(d, { engine: "naver", device: "p1", outcome: "ok", took_ms: 1000 });
  addUsage(d, { engine: "naver", device: "p1", outcome: "empty", took_ms: 3000 });
  addUsage(d, { engine: "naver", outcome: "cached" });
  addUsage(d, { engine: "naver_shopping", device: "p2", outcome: "blocked" });
  addUsage(d, { engine: "bing<script>", outcome: "bad_request" });
  addUsage(d, { engine: "google", outcome: "weird" });
  assert.equal(d.total, 6);
  assert.deepEqual(d.by_outcome, { ok: 1, empty: 1, cached: 1, blocked: 1, bad_request: 1, error: 1 });
  assert.deepEqual(d.by_engine, { naver: { ok: 1, empty: 1, cached: 1 }, naver_shopping: { blocked: 1 }, other: { bad_request: 1 }, google: { error: 1 } });
  assert.deepEqual(d.by_device, { p1: { ok: 1, empty: 1 }, p2: { blocked: 1 } });
  assert.deepEqual(d.live_ms, { naver: { count: 2, sum: 4000, max: 3000 } });
});

test("PhoneSearch.search counts successes and failures without storing request text", async () => {
  const dir = usageTmp("search");
  const at = Date.UTC(2026, 11, 19, 4, 0, 0);
  const ps = new PhoneSearch({ ...DEFAULTS, devices: [] }, { usage: new UsageCounter({ ...DEFAULTS, usage_dir: dir }, { now: () => at }) });
  ps.searchOnce = async (q, o) => ({ engine: o.engine ?? "naver", query: q, device: "p1", took_ms: 1234, cached: false, results: [{ title: "t", url: "https://e.x/secret-result" }] });
  const v = await ps.search("secret 질의 내용", { engine: "naver" });
  assert.equal(v.query, "secret 질의 내용", "the caller still gets the full answer");
  ps.searchOnce = async (q, o) => ({ engine: o.engine, query: q, device: "p1", took_ms: 9, cached: true, results: [{ title: "t", url: "u" }] });
  await ps.search("secret again", { engine: "google" });
  ps.searchOnce = async () => { throw Object.assign(new Error("block on p2"), { http: 503, usage: "blocked", device: "p2" }); };
  await assert.rejects(ps.search("secret blocked", { engine: "naver_shopping" }), /block on p2/);
  ps.searchOnce = async () => { throw Object.assign(new Error("engine must be one of …"), { http: 400 }); };
  await assert.rejects(ps.search("secret bad", { engine: "bing-secret-engine", device: "secret-device" }), /engine must be/);

  const raw = fs.readFileSync(path.join(dir, "2026-12-19.json"), "utf8");
  for (const s of ["secret", "질의", "e.x", "bing", "4000"]) assert.ok(!raw.includes(s), `usage file must not contain ${s}`);
  const d = JSON.parse(raw);
  assert.equal(d.schema, USAGE_SCHEMA);
  assert.equal(d.total, 4);
  assert.deepEqual(d.by_outcome, { ok: 1, cached: 1, blocked: 1, bad_request: 1 });
  assert.deepEqual(d.by_engine, { naver: { ok: 1 }, google: { cached: 1 }, naver_shopping: { blocked: 1 }, other: { bad_request: 1 } });
  assert.deepEqual(d.by_device, { p1: { ok: 1 }, p2: { blocked: 1 } }, "cached hits and request-named devices are not filed under a device");
  assert.deepEqual(d.live_ms, { naver: { count: 1, sum: 1234, max: 1234 } });
  assert.equal(fs.statSync(path.join(dir, "2026-12-19.json")).mode & 0o777, 0o600);
  assert.deepEqual(fs.readdirSync(dir), ["2026-12-19.json"], "no temp file left behind");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("UsageCounter: a second writer (restart or CLI query) adds to the same day; days roll over", () => {
  const dir = usageTmp("rw");
  let at = Date.UTC(2026, 11, 19, 14, 0, 0); // 23:00 KST
  const now = () => at;
  new UsageCounter({ usage_dir: dir }, { now }).record({ engine: "naver", device: "p1", outcome: "ok", took_ms: 10 });
  new UsageCounter({ usage_dir: dir }, { now }).record({ engine: "naver", device: "p1", outcome: "ok", took_ms: 30 });
  assert.equal(readDay(dir, "2026-12-19").total, 2);
  assert.deepEqual(readDay(dir, "2026-12-19").live_ms.naver, { count: 2, sum: 40, max: 30 });
  at += 2 * 3600 * 1000; // 01:00 KST next day
  new UsageCounter({ usage_dir: dir }, { now }).record({ engine: "google", outcome: "no_device" });
  assert.equal(readDay(dir, "2026-12-20").total, 1);
  assert.equal(readDay(dir, "2026-12-19").total, 2);
  fs.writeFileSync(path.join(dir, "2026-12-20.json"), "{not json");
  new UsageCounter({ usage_dir: dir }, { now }).record({ engine: "google", outcome: "ok", took_ms: 1 });
  assert.equal(readDay(dir, "2026-12-20").total, 1, "an unreadable day starts over instead of failing");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("UsageCounter: off when usage_dir is false; a write failure never fails the search", async () => {
  const off = new UsageCounter({ usage_dir: false });
  off.record({ engine: "naver", outcome: "ok" }); // no throw, nothing written
  const dir = usageTmp("fail");
  const blocker = path.join(dir, "not-a-dir");
  fs.writeFileSync(blocker, "x");
  const errs = [];
  const orig = process.stderr.write;
  process.stderr.write = (s) => { errs.push(String(s)); return true; };
  try {
    const ps = new PhoneSearch({ ...DEFAULTS, devices: [] }, { usage: new UsageCounter({ usage_dir: path.join(blocker, "usage") }) });
    ps.searchOnce = async () => ({ engine: "naver", device: "p1", took_ms: 1, cached: false, results: [{}] });
    assert.equal((await ps.search("q")).engine, "naver");
    assert.equal((await ps.search("q")).engine, "naver");
  } finally {
    process.stderr.write = orig;
  }
  assert.equal(errs.filter((s) => s.includes("usage counter write failed")).length, 1, "reported once");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("pruneUsage removes only this counter's day files older than the keep window", () => {
  const dir = usageTmp("prune");
  for (const n of ["2026-09-19.json", "2026-09-20.json", "2026-12-18.json", "notes.txt", "2026-01-01.json.bak"]) fs.writeFileSync(path.join(dir, n), "{}");
  assert.deepEqual(pruneUsage(dir, "2026-12-19", 90), ["2026-09-19.json"]);
  assert.deepEqual(fs.readdirSync(dir).sort(), ["2026-01-01.json.bak", "2026-09-20.json", "2026-12-18.json", "notes.txt"]);
  assert.deepEqual(pruneUsage(dir, "2026-12-19", 0), [], "0 or invalid keeps everything");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("summarizeUsage totals the last N KST days, zero-filling missing ones", () => {
  const dir = usageTmp("sum");
  const c = (iso) => new UsageCounter({ usage_dir: dir }, { now: () => Date.parse(iso) });
  c("2026-12-17T03:00:00Z").record({ engine: "naver", device: "p1", outcome: "ok", took_ms: 1000 });
  c("2026-12-19T03:00:00Z").record({ engine: "naver", device: "p2", outcome: "ok", took_ms: 3000 });
  c("2026-12-19T03:00:01Z").record({ engine: "naver_shopping", device: "p2", outcome: "blocked" });
  c("2026-12-10T03:00:00Z").record({ engine: "google", outcome: "ok", took_ms: 5 }); // outside the window
  const s = summarizeUsage(dir, { days: 3, now: Date.parse("2026-12-19T10:00:00Z") });
  assert.equal(s.from, "2026-12-17");
  assert.equal(s.to, "2026-12-19");
  assert.equal(s.total, 3);
  assert.deepEqual(s.days, [{ date: "2026-12-17", total: 1 }, { date: "2026-12-18", total: 0 }, { date: "2026-12-19", total: 2 }]);
  assert.deepEqual(s.by_outcome, { ok: 2, blocked: 1 });
  assert.deepEqual(s.by_device, { p1: { ok: 1 }, p2: { ok: 1, blocked: 1 } });
  assert.deepEqual(s.live_ms, { naver: { count: 2, sum: 4000, max: 3000, avg: 2000 } });
  assert.equal(summarizeUsage(dir, { days: "junk", now: Date.parse("2026-12-19T10:00:00Z") }).days.length, 7);
  assert.equal(summarizeUsage(dir, { days: 9999 }).days.length, 366);
  assert.equal(summarizeUsage(null, { days: 2 }).total, 0, "counter off: an all-zero summary");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("CLI `usage --days N` prints the summary for the configured directory", () => {
  const dir = usageTmp("cli");
  const usage = path.join(dir, "usage");
  new UsageCounter({ usage_dir: usage }).record({ engine: "naver", device: "p1", outcome: "ok", took_ms: 7 });
  const cfg = path.join(dir, "devices.json");
  fs.writeFileSync(cfg, JSON.stringify({ usage_dir: usage, devices: [] }));
  const r = spawnSync(process.execPath, [path.join(import.meta.dirname, "phone_search.mjs"), "usage", "--config", cfg, "--days", "2"], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  const s = JSON.parse(r.stdout);
  assert.equal(s.days.length, 2);
  assert.equal(s.total, 1);
  assert.deepEqual(s.by_engine, { naver: { ok: 1 } });
  fs.rmSync(dir, { recursive: true, force: true });
});
