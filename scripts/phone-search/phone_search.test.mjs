// Unit tests for the pure parts of phone_search.mjs (#3206). No phone, no network.
import assert from "node:assert/strict";
import test from "node:test";
import {
  DEFAULTS, buildSearchUrl, cacheKey, eligibility, inWindow, isGoogleRedirect, kstMinutes,
  mobileUserAgent, normalizeResults, parseProbe, parseWindow, pickDevice, shq,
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
