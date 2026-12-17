// Unit tests for the pure parts of phone_search.mjs (#3206). No phone, no network.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  DEFAULTS, buildSearchUrl, cacheKey, eligibility, inWindow, isGoogleRedirect, kstMinutes, loadConfig,
  mobileUserAgent, normalizeResults, parseProbe, parseWindow, pickDevice, shq, sshArgv, tunnelArgv,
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
