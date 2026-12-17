#!/usr/bin/env node
// phone-search (#3206) — fleet-internal search API over the fleet's Android
// phones. Each query drives a phone's real Chrome over CDP, in a throwaway
// (isolated, cookie-less) browser context, and returns the mobile results page
// as JSON: [{title, url, snippet}].
//
// Path per query (same as phone-browser-mcp, #2522):
//   this node --ssh -L--> phone 127.0.0.1:<pp> --adb forward-->
//   localabstract:chrome_devtools_remote (Android Chrome)
//
// Usage:
//   phone_search.mjs serve   [--config F] [--listen 127.0.0.1:8791]
//   phone_search.mjs query   [--config F] [--engine naver|google] [--device NAME] [-n N] <query...>
//   phone_search.mjs status  [--config F]
//
// The device list lives OUTSIDE the repository (default
// ~/.config/phone-search/devices.json, see devices.example.json). Every device
// carries its own conditions; a device that fails one is never picked:
//   enabled=false                -> disabled
//   consent other than "granted" -> consent-pending (someone else's device)
//   blackout ["HH:MM-HH:MM"]     -> blackout (KST, e.g. a scheduled job's slot)
//   lease=true                   -> shared screen: device_lease.py acquire/release
//   home_only=true               -> only on one of home_ssids (Wi-Fi)
//   via="host" [ssh_port=N]      -> reach the phone through that fleet host (its key, its network)
// Selection (top-level `pick`): "lru" (default) = least recently used eligible
// device; "order" = devices are a preference list, first eligible one wins.
//   idle_only=true               -> only while its screen is off; put back to sleep after
// plus live checks: adb reachable, USB debugging on (Chrome opens its DevTools
// socket only then), no secure lock screen, per-device min interval, cooldown
// after a CAPTCHA/block page. Blocks are never worked around: the device rests.
//
// No dependencies: Node >= 22 (global WebSocket, fetch).

import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const DEFAULTS = Object.freeze({
  serial: "127.0.0.1:5555",
  min_interval_sec: 10,
  cache_ttl_sec: 3600,
  cooldown_sec: 1800,
  nav_timeout_ms: 15000,
  deadline_ms: 60000,
  settle_ms: 800,
  max_results: 10,
  lease_ttl: "3m",
  home_ssids: [],
});

export const ENGINES = Object.freeze(["naver", "google"]);

// ---------------------------------------------------------------- pure helpers

/** Minutes since midnight in Asia/Seoul for a Date. */
export function kstMinutes(date) {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Seoul", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(date);
  const h = Number(parts.find((p) => p.type === "hour").value);
  const m = Number(parts.find((p) => p.type === "minute").value);
  return h * 60 + m;
}

/** "HH:MM-HH:MM" -> [start, end] minutes, or null when malformed. */
export function parseWindow(win) {
  const m = /^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$/.exec(String(win ?? ""));
  if (!m) return null;
  const a = Number(m[1]) * 60 + Number(m[2]);
  const b = Number(m[3]) * 60 + Number(m[4]);
  if (a > 1439 || b > 1439 || Number(m[2]) > 59 || Number(m[4]) > 59) return null;
  return [a, b];
}

/** True when `minutes` falls in the window (end exclusive; wraps midnight). */
export function inWindow(minutes, win) {
  const w = parseWindow(win);
  if (!w) return false;
  const [a, b] = w;
  return a <= b ? minutes >= a && minutes < b : minutes >= a || minutes < b;
}

export function buildSearchUrl(engine, query) {
  const q = encodeURIComponent(String(query));
  if (engine === "naver") return `https://m.search.naver.com/search.naver?where=m&query=${q}`;
  if (engine === "google") return `https://www.google.com/search?q=${q}&hl=ko&gl=kr`;
  throw new Error(`unknown engine: ${engine}`);
}

export function cacheKey(engine, query, n) {
  return `${engine}\u0000${String(query).trim().replace(/\s+/g, " ").toLowerCase()}\u0000${n}`;
}

/**
 * Can this device take a query now? Pure: `probe` is the live snapshot
 * (see probeDevice), `st` the in-process state {busy, lastUsed, cooldownUntil}.
 * Returns {ok:true} or {ok:false, reason}.
 */
export function eligibility(dev, probe, nowMs, st = {}, cfg = DEFAULTS) {
  if (!dev || dev.enabled === false) return { ok: false, reason: "disabled" };
  if (dev.consent !== undefined && dev.consent !== "granted") return { ok: false, reason: "consent-pending" };
  const minutes = kstMinutes(new Date(nowMs));
  for (const w of dev.blackout ?? []) if (inWindow(minutes, w)) return { ok: false, reason: `blackout ${w}` };
  if (st.busy) return { ok: false, reason: "busy" };
  if (st.cooldownUntil && nowMs < st.cooldownUntil) return { ok: false, reason: "cooldown" };
  const gap = (dev.min_interval_sec ?? cfg.min_interval_sec) * 1000;
  if (st.lastUsed && nowMs - st.lastUsed < gap) return { ok: false, reason: "rate-limit" };
  if (!probe || probe.unreachable) return { ok: false, reason: "unreachable" };
  if (probe.adb !== "device") return { ok: false, reason: "adb" };
  if (probe.adbEnabled !== "1") return { ok: false, reason: "usb-debugging-off" };
  if (probe.lockDisabled !== "true") return { ok: false, reason: "secure-lock" };
  if (dev.home_only) {
    const homes = cfg.home_ssids ?? [];
    if (!probe.ssid || !homes.includes(probe.ssid)) return { ok: false, reason: "not-home" };
  }
  if (dev.idle_only && probe.wakefulness === "Awake") return { ok: false, reason: "in-use" };
  return { ok: true };
}

export const PICK_MODES = Object.freeze(["lru", "order"]);

/**
 * Choose among eligible candidates (kept in config order): "lru" = least
 * recently used, "order" = the first one in config order (a fixed preference
 * list; later devices take over while earlier ones are busy, resting or
 * ineligible). null when none is eligible.
 */
export function pickDevice(candidates, state, mode = "lru") {
  const ok = candidates.filter((c) => c.verdict.ok);
  if (!ok.length) return null;
  if (mode === "order") return ok[0].dev;
  ok.sort((a, b) => (state[a.dev.name]?.lastUsed ?? 0) - (state[b.dev.name]?.lastUsed ?? 0));
  return ok[0].dev;
}

/** Dedupe by URL, trim, drop empties, cap at n. */
export function normalizeResults(raw, n) {
  const out = [];
  const seen = new Set();
  for (const r of raw ?? []) {
    const url = String(r?.url ?? "").trim();
    const title = String(r?.title ?? "").replace(/\s+/g, " ").trim();
    if (!/^https?:\/\//.test(url) || !title || seen.has(url)) continue;
    seen.add(url);
    const snippet = String(r?.snippet ?? "").replace(/\s+/g, " ").trim().slice(0, 300);
    const item = { title: title.slice(0, 200), url, snippet };
    if (r.display) item.display = String(r.display).slice(0, 200);
    if (typeof r.url_resolved === "boolean") item.url_resolved = r.url_resolved;
    out.push(item);
    if (out.length >= n) break;
  }
  return out;
}

/** Parse the key=value lines printed by PROBE_SCRIPT. */
export function parseProbe(text) {
  const p = {};
  for (const line of String(text).split("\n")) {
    const i = line.indexOf("=");
    if (i > 0) p[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  }
  return p;
}

// Page-side extractors (run with Runtime.evaluate). They only read the DOM.
// Google mobile (2026): result anchors point at an opaque /goto?url=… redirect;
// the title is the anchor's level-3 heading and the box shows only the domain.
// The redirect is resolved best-effort on the phone afterwards (resolveOnPhone:
// one tab, one link at a time, stops at Google's verification page); links it
// does not resolve stay Google redirects (url_resolved=false). Sponsored boxes dropped.
const GOOGLE_EXTRACT = `(() => {
  const captcha = location.pathname.startsWith('/sorry') || !!document.querySelector('form#captcha-form, #recaptcha, iframe[src*="recaptcha"]');
  const out = [];
  const seen = new Set();
  for (const h of document.querySelectorAll('a [role="heading"][aria-level="3"], a h3')) {
    const a = h.closest('a'); if (!a || seen.has(a)) continue; seen.add(a);
    const box = a.closest('[data-hveid]') || a.parentElement;
    const boxText = ((box && box.innerText) || '').replace(/\\s+/g, ' ').trim();
    if (/^(스폰서|광고|Sponsored|Ad)\\b/.test(boxText)) continue;
    const title = (h.innerText || '').replace(/\\s+/g, ' ').trim();
    const cite = Array.from(a.querySelectorAll('cite, span')).map((e) => (e.innerText || '').trim()).find((t) => /^https?:\\/\\//.test(t)) || '';
    const i = boxText.indexOf(title);
    let snippet = i >= 0 ? boxText.slice(i + title.length) : '';
    snippet = snippet.replace(/^\\s*(\\d+\\s*(초|분|시간|일|주|개월|년)\\s*전|\\d{4}\\.\\s*\\d{1,2}\\.\\s*\\d{1,2}\\.)\\s*—\\s*/, '').trim();
    out.push({ title, url: a.href, display: cite, snippet });
  }
  return { url: location.href, title: document.title, captcha, results: out };
})()`;

// Naver mobile (2026 "sds-comps" layout, obfuscated classes): one result = several
// anchors sharing one href whose texts read [date | site›path] / title / summary.
// Site-name and sitelink anchors carry a single text and are dropped. Ads go
// through ader/adcr.naver.com and are dropped with Naver's own search pages.
const NAVER_EXTRACT = `(() => {
  const body = (document.body && document.body.innerText) || '';
  const captcha = !!document.querySelector('#captcha, .captcha_wrap, form[action*="captcha"]') || /자동입력 방지|비정상적인 검색|검색 서비스 이용이 제한/.test(body.slice(0, 2000));
  const root = document.querySelector('#ct, #container, main') || document.body;
  const skip = /(^|\\.)(ader|adcr)\\.naver\\.com$|(^|\\.)(search|help|keep|nid)\\.naver\\.com$|^m\\.naver\\.com$/;
  const groups = new Map();
  for (const a of root.querySelectorAll('a[href]')) {
    if (a.closest('[class*="PowerLink"], [class*="powerlink"], [class*="power_link"]')) continue;
    let host = ''; try { host = new URL(a.href).hostname; } catch (e) { continue; }
    if (!/^https?:/.test(a.href) || skip.test(host)) continue;
    if (!groups.has(a.href)) groups.set(a.href, []);
    const t = (a.innerText || '').replace(/\\s+/g, ' ').trim();
    if (t) groups.get(a.href).push(t);
  }
  const noise = (t) => t.includes('›') || /^\\d{4}\\.\\d{1,2}\\.\\d{1,2}\\.?$/.test(t) || /^\\d+\\s*(초|분|시간|일|주|개월|년)\\s*전$/.test(t);
  const out = [];
  for (const [url, texts] of groups) {
    const uniq = Array.from(new Set(texts)).filter((t) => !noise(t));
    if (uniq.length < 2 || uniq[0].length < 4) continue;
    const title = uniq[0];
    const snippet = uniq.slice(1).sort((x, y) => y.length - x.length)[0] || '';
    out.push({ title, url, snippet });
  }
  return { url: location.href, title: document.title, captcha, results: out };
})()`;

export const EXTRACTORS = Object.freeze({ naver: NAVER_EXTRACT, google: GOOGLE_EXTRACT });

// ---------------------------------------------------------------- config / IO

export function loadConfig(file) {
  const p = file || process.env.PHONE_SEARCH_CONFIG || path.join(os.homedir(), ".config", "phone-search", "devices.json");
  const raw = JSON.parse(fs.readFileSync(p, "utf8"));
  const cfg = { ...DEFAULTS, ...raw, devices: [] };
  for (const d of raw.devices ?? []) {
    if (!d || typeof d.name !== "string" || typeof d.ssh !== "string") throw new Error("device needs name and ssh");
    if (!/^[A-Za-z0-9._-]+$/.test(d.name) || !/^[A-Za-z0-9._@-]+$/.test(d.ssh)) throw new Error(`bad device name/ssh: ${d.name}`);
    const serial = d.serial ?? cfg.serial;
    if (!/^[A-Za-z0-9._:-]+$/.test(serial)) throw new Error(`bad serial for ${d.name}`);
    if (d.via !== undefined && (typeof d.via !== "string" || !/^[A-Za-z0-9._@-]+$/.test(d.via))) throw new Error(`bad via for ${d.name}`);
    if (d.ssh_port !== undefined && !(Number.isInteger(d.ssh_port) && d.ssh_port > 0 && d.ssh_port < 65536)) throw new Error(`bad ssh_port for ${d.name}`);
    if (d.via && d.lease) throw new Error(`${d.name}: lease is not supported through via (device_lease.py needs a direct ssh target)`);
    cfg.devices.push({ ...d, serial });
  }
  if (!PICK_MODES.includes(cfg.pick ?? "lru")) throw new Error(`pick must be one of ${PICK_MODES.join(", ")}`);
  cfg.pick = cfg.pick ?? "lru";
  cfg.lease_script = raw.lease_script || path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "device_lease.py");
  return cfg;
}

// Resolves on the child's *exit* (not stdio close): a grandchild such as a
// backgrounded ssh ControlMaster may keep the pipes open long after the child ends.
function run(cmd, args, { timeoutMs = 20000, input } = {}) {
  const t0 = Date.now();
  return new Promise((resolve) => {
    const child = spawn(cmd, args, { stdio: ["pipe", "pipe", "pipe"] });
    let out = "", err = "", done = false;
    const finish = (code) => {
      if (done) return; done = true; clearTimeout(t);
      debug(`run ${cmd} ${args.slice(-2).join(" ").slice(0, 60)} rc=${code} ${Date.now() - t0}ms`);
      resolve({ code, out, err });
    };
    const t = setTimeout(() => { child.kill("SIGKILL"); finish(-1); }, timeoutMs);
    child.stdout.on("data", (d) => (out += d));
    child.stderr.on("data", (d) => (err += d));
    // 'exit' can precede the last data chunk: give buffered output a moment, then settle.
    child.on("exit", (code) => setTimeout(() => finish(code ?? -1), 50));
    child.on("close", (code) => finish(code ?? -1));
    child.on("error", (e) => { err += String(e); finish(-1); });
    if (input !== undefined) child.stdin.end(input); else child.stdin.end();
  });
}

const CM_DIR = path.join(os.homedir(), ".cache", "phone-search");
// One multiplexed ssh connection per device (ControlMaster): later calls cost ~50 ms, not a new handshake.
const SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ControlMaster=auto",
  "-o", `ControlPath=${path.join(CM_DIR, "cm-%C")}`, "-o", "ControlPersist=120"];
try { fs.mkdirSync(CM_DIR, { recursive: true, mode: 0o700 }); } catch {}

// Inner hop (run on the via host) and CDP tunnels: plain connections, no multiplexing,
// so ending the ssh process ends its forwards (and, with -tt, the inner hop).
const PLAIN_SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8"];
const TUNNEL_OPTS = [...PLAIN_SSH_OPTS, "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes"];

/**
 * ssh argv (without the binary) that runs `words` on the device. A device with
 * `via` is reached through that host — the via host's own key and network make
 * the inner hop — so a phone that trusts only one fleet node keeps that
 * boundary. All words are validated identifiers or fixed strings.
 */
export function sshArgv(dev, words) {
  const port = dev.ssh_port ? ["-p", String(dev.ssh_port)] : [];
  if (!dev.via) return [...SSH_OPTS, ...port, dev.ssh, ...words];
  return [...SSH_OPTS, dev.via, "ssh", ...PLAIN_SSH_OPTS, ...port, dev.ssh, ...words];
}

/**
 * ssh argv for the CDP tunnel to the phone's forwarded DevTools port. Through
 * `via` it is two hops: local -> via:viaPort -> phone:phonePort; -tt gives the
 * outer session a tty so the inner ssh gets SIGHUP (and drops its forward)
 * when the outer one ends.
 */
export function tunnelArgv(dev, local, phonePort, viaPort) {
  const port = dev.ssh_port ? ["-p", String(dev.ssh_port)] : [];
  if (!dev.via) return [...TUNNEL_OPTS, "-N", ...port, "-L", `127.0.0.1:${local}:127.0.0.1:${phonePort}`, dev.ssh];
  return [...TUNNEL_OPTS, "-tt", "-L", `127.0.0.1:${local}:127.0.0.1:${viaPort}`, dev.via,
    "ssh", ...PLAIN_SSH_OPTS, "-o", "ExitOnForwardFailure=yes", "-N", ...port, "-L", `127.0.0.1:${viaPort}:127.0.0.1:${phonePort}`, dev.ssh];
}

function sshRun(dev, script, timeoutMs = 20000) {
  // The remote side reads the script from stdin (through both hops with via):
  // no quoting of user data on argv.
  return run("ssh", sshArgv(dev, ["sh", "-s"]), { timeoutMs, input: script });
}

// `</dev/null` keeps adb from eating the rest of a script fed to `sh -s` on stdin.
function adbLine(dev) { return `adb -s ${dev.serial}`; }
const NOIN = "</dev/null";

/** One ssh round trip and one `adb shell`; key=value snapshot of the phone. */
export async function probeDevice(dev) {
  const A = adbLine(dev);
  // Runs on the phone's own shell (toybox): every value printed as key=value.
  const inner = [
    "echo adbEnabled=$(settings get global adb_enabled)",
    "echo lockDisabled=$(locksettings get-disabled 2>/dev/null | head -1)",
    "echo wakefulness=$(dumpsys power | grep -oE 'mWakefulness=[A-Za-z]+' | head -1 | cut -d= -f2)",
    "W=$(dumpsys window)",
    "echo keyguard=$(echo \"$W\" | grep -oE 'isKeyguardShowing=[a-z]+' | head -1 | cut -d= -f2)",
    "echo focus=$(echo \"$W\" | grep -m1 -oE 'mCurrentFocus=Window\\{[^ ]+ [^ ]+ [^/} ]+' | awk '{print $3}')",
    "echo ssid=$(cmd wifi status 2>/dev/null | grep -m1 -oE 'SSID: \"[^\"]*\"' | sed -E 's/SSID: \"(.*)\"/\\1/')",
    "echo devtools=$(grep -c chrome_devtools_remote /proc/net/unix)",
  ].join("; ");
  const script = `echo "adb=$(${A} get-state ${NOIN} 2>/dev/null)"\n${A} shell ${shq(inner)} ${NOIN} 2>/dev/null | tr -d '\\r'\n`;
  const r = await sshRun(dev, script, 25000);
  if (r.code !== 0) return { unreachable: true, error: r.err.trim().slice(0, 200) };
  return parseProbe(r.out);
}

/** Single-quote for a POSIX shell. */
export function shq(x) { return `'${String(x).replace(/'/g, `'\\''`)}'`; }

async function leaseOp(cfg, dev, op, sessionId) {
  const args = [cfg.lease_script, "--target", dev.ssh, "--session", sessionId, op];
  if (op === "acquire") args.push("--purpose", "phone-search (#3206)", "--ttl", cfg.lease_ttl);
  const r = await run("python3", ["-I", ...args], { timeoutMs: 30000 });
  let j = {};
  try { j = JSON.parse(r.out.trim().split("\n").pop() || "{}"); } catch {}
  return { ok: r.code === 0 && j.ok !== false, detail: j.error || r.err.trim().slice(0, 200) };
}

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.listen(0, "127.0.0.1", () => { const { port } = s.address(); s.close(() => resolve(port)); });
    s.on("error", reject);
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const DEBUG = process.env.PHONE_SEARCH_DEBUG === "1";
function debug(msg) { if (DEBUG) process.stderr.write(`[phone-search ${new Date().toISOString().slice(11, 23)}] ${msg}\n`); }

/** Open forward + tunnel, run fn(browserWsUrl), always tear down and restore the screen. */
async function withPhoneChrome(cfg, dev, probe, fn) {
  const A = adbLine(dev);
  const mark = cfg.mark || (() => {});
  const sessionId = `phone-search-${process.pid}`;
  // Resources are recorded here as soon as they exist, so the cleanup below
  // also catches the ones a step created after the deadline fired.
  const res = { leased: false, tunnel: null, phonePort: null, viaPort: null, restore: [], aborted: false };
  const work = async () => {
    if (dev.lease) {
      const l = await leaseOp(cfg, dev, "acquire", sessionId);
      if (!l.ok) throw Object.assign(new Error(`lease busy: ${l.detail}`), { code: "busy" });
      res.leased = true;
      mark("lease");
    }
    if (res.aborted) return null;
    if (probe.wakefulness !== "Awake") {
      await sshRun(dev, `${A} shell input keyevent KEYCODE_WAKEUP`);
      res.restore.push(`${A} shell input keyevent KEYCODE_SLEEP`);
    } else if (probe.focus && !/chrome/i.test(probe.focus) && /launcher/i.test(probe.focus)) {
      // Chrome comes to the front for the new tab: give the home screen back after.
      res.restore.push(`${A} shell input keyevent KEYCODE_HOME`);
    }
    if (!/chrome/i.test(probe.focus || "")) {
      // A backgrounded Chrome may be frozen by Android's cached-app freezer: its
      // DevTools socket then queues connections without accepting them. Bringing
      // Chrome to the front thaws it (and starts it when it is not running).
      await sshRun(dev, `${A} shell am start -n com.android.chrome/com.google.android.apps.chrome.Main >/dev/null 2>&1`);
      if (!res.restore.some((c) => /KEYCODE_(HOME|SLEEP)/.test(c))) res.restore.push(`${A} shell input keyevent KEYCODE_HOME`);
      await sleep(800);
    }
    if (probe.devtools === "0") {
      for (let i = 0; i < 16 && !res.aborted; i++) {
        const r = await sshRun(dev, `${A} shell cat /proc/net/unix | grep -c chrome_devtools_remote`);
        if (Number(r.out.trim()) > 0) break;
        await sleep(500);
      }
    }
    if (res.aborted) return null;
    debug(`${dev.name}: forward`);
    const f = await sshRun(dev, `${A} forward tcp:0 localabstract:chrome_devtools_remote`);
    const port = Number(f.out.trim());
    if (!(port > 0)) throw new Error(`adb forward failed: ${f.err.trim().slice(0, 120)}`);
    res.phonePort = port;
    if (res.aborted) return null;
    let ver = null, local = 0;
    // Through via, the via host's port is picked at random; a taken port ends
    // the tunnel at once (ExitOnForwardFailure) and the next attempt picks another.
    for (let attempt = 0; attempt < (dev.via ? 3 : 1) && !ver && !res.aborted; attempt++) {
      if (res.tunnel) { res.tunnel.kill("SIGTERM"); res.tunnel = null; }
      local = await freePort();
      res.viaPort = dev.via ? 41000 + Math.floor(Math.random() * 8000) : null;
      res.tunnel = spawn("ssh", tunnelArgv(dev, local, port, res.viaPort), { stdio: "ignore" });
      const tunnel = res.tunnel;
      for (let i = 0; i < 40 && !ver && !res.aborted && tunnel.exitCode === null; i++) {
        await sleep(250);
        try { ver = await (await fetch(`http://127.0.0.1:${local}/json/version`, { signal: AbortSignal.timeout(1500) })).json(); } catch {}
      }
    }
    if (!ver?.webSocketDebuggerUrl) throw new Error("devtools endpoint not reachable");
    mark("connect");
    const ws = ver.webSocketDebuggerUrl.replace(/^ws:\/\/[^/]+/, `ws://127.0.0.1:${local}`);
    const out = await fn(ws);
    mark("search");
    return out;
  };
  let timer;
  const deadline = new Promise((_, rej) => {
    timer = setTimeout(() => { res.aborted = true; rej(new Error(`search on ${dev.name} exceeded ${cfg.deadline_ms} ms`)); }, cfg.deadline_ms);
  });
  const job = work();
  try {
    return await Promise.race([job, deadline]);
  } finally {
    clearTimeout(timer);
    res.aborted = true;
    // A step still in flight (deadline case) gets a short grace period to record what it created.
    await Promise.race([job.catch(() => {}), sleep(3000)]);
    if (res.tunnel) res.tunnel.kill("SIGTERM");
    if (dev.via && res.viaPort && res.phonePort) {
      await run("ssh", [...SSH_OPTS, dev.via, "pkill", "-f", `127.0.0.1:${res.viaPort}:127.0.0.1:${res.phonePort}`]);
    }
    if (res.phonePort) await sshRun(dev, `${A} forward --remove tcp:${res.phonePort}`);
    for (const c of res.restore) await sshRun(dev, c);
    if (res.leased) await leaseOp(cfg, dev, "release", sessionId);
    mark("cleanup");
  }
}

class Cdp {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.id = 0;
    this.pending = new Map();
    this.waiters = [];
    this.handlers = [];
    this.ws.onmessage = (ev) => {
      const m = JSON.parse(typeof ev.data === "string" ? ev.data : Buffer.from(ev.data).toString());
      if (m.id && this.pending.has(m.id)) {
        const { resolve, reject } = this.pending.get(m.id);
        this.pending.delete(m.id);
        m.error ? reject(new Error(`${m.error.message}`)) : resolve(m.result);
      } else if (m.method) {
        this.waiters = this.waiters.filter((w) => !(w.method === m.method && (!w.sessionId || w.sessionId === m.sessionId) && (w.resolve(m.params), true)));
        for (const h of this.handlers) if (h.method === m.method && h.sessionId === m.sessionId) h.fn(m.params);
      }
    };
    this.ready = new Promise((res, rej) => { this.ws.onopen = res; this.ws.onerror = () => rej(new Error("cdp websocket error")); });
  }
  send(method, params = {}, sessionId, timeoutMs = 20000) {
    const id = ++this.id;
    const t0 = Date.now();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(`cdp ${method} timed out after ${timeoutMs} ms`)); }, timeoutMs);
      this.pending.set(id, {
        resolve: (v) => { clearTimeout(timer); debug(`cdp ${method} ${Date.now() - t0}ms`); resolve(v); },
        reject: (e) => { clearTimeout(timer); debug(`cdp ${method} error ${e.message}`); reject(e); },
      });
      this.ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
    });
  }
  waitEvent(method, sessionId, timeoutMs) {
    return new Promise((resolve, reject) => {
      const w = { method, sessionId, resolve };
      this.waiters.push(w);
      setTimeout(() => { this.waiters = this.waiters.filter((x) => x !== w); reject(new Error(`timeout waiting for ${method}`)); }, timeoutMs);
    });
  }
  on(method, sessionId, fn) {
    const h = { method, sessionId, fn };
    this.handlers.push(h);
    return () => { this.handlers = this.handlers.filter((x) => x !== h); };
  }
  close() { try { this.ws.close(); } catch {} }
}

/** On a Google redirect page: the target link if it shows one, or whether it is the "checking your request" page. */
const REDIRECT_PAGE_STATE = `(() => {
  const text = ((document.body && document.body.innerText) || '').slice(0, 1000);
  const verifying = /요청 확인 중|unusual traffic|Checking your request|비정상적인 트래픽/i.test(text) || location.pathname.startsWith('/sorry');
  for (const a of document.querySelectorAll('a[href]')) {
    try { const u = new URL(a.href); if (/^https?:$/.test(u.protocol) && !/(^|\\\\.)(google\\\\.[a-z.]+|gstatic\\\\.com)$/.test(u.hostname)) return { link: a.href, verifying }; } catch (e) {}
  }
  return { link: null, verifying };
})()`;

/**
 * Best-effort resolution of Google's opaque /goto|/url result links on the
 * phone, in the same isolated context: ONE helper tab, one link at a time (no
 * faster than a person clicking through), at most `max` links. The tab
 * navigates with Fetch interception; the first top-level document request
 * that leaves google.* is recorded and failed, so target pages are never
 * loaded. When Google answers with its "checking your request" page the
 * resolver stops for this search — it never waits out or works around it.
 * Sets item.resolved; returns {stopped}.
 */
async function resolveOnPhone(cdp, ctx, items, { max = 5, waitMs = 2500 } = {}) {
  const queue = items.filter((x) => isGoogleRedirect(x.url)).slice(0, max);
  if (!queue.length) return { stopped: false };
  const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank", browserContextId: ctx });
  let stopped = false;
  try {
    const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
    let current = null;
    const off = cdp.on("Fetch.requestPaused", sessionId, (ev) => {
      let host = "";
      try { host = new URL(ev.request.url).hostname; } catch {}
      const google = /(^|\.)(google\.[a-z.]+|gstatic\.com|googleusercontent\.com)$/.test(host);
      if (ev.resourceType === "Document" && !google && /^https?:/.test(ev.request.url)) {
        cdp.send("Fetch.failRequest", { requestId: ev.requestId, errorReason: "Aborted" }, sessionId).catch(() => {});
        if (current) current(ev.request.url);
      } else {
        cdp.send("Fetch.continueRequest", { requestId: ev.requestId }, sessionId).catch(() => {});
      }
    });
    try {
      await cdp.send("Fetch.enable", { patterns: [{ urlPattern: "*", requestStage: "Request" }] }, sessionId);
      for (const item of queue) {
        const found = new Promise((resolve) => { current = resolve; });
        cdp.send("Page.navigate", { url: item.url }, sessionId).catch(() => {});
        item.resolved = await Promise.race([found, sleep(waitMs).then(() => null)]);
        current = null;
        if (item.resolved) continue;
        const r = await cdp.send("Runtime.evaluate", { expression: REDIRECT_PAGE_STATE, returnByValue: true }, sessionId, 4000).catch(() => null);
        const st = r?.result?.value || {};
        if (st.link) { item.resolved = st.link; continue; }
        if (st.verifying) { stopped = true; debug("google redirect verification page: stop resolving"); break; }
      }
    } finally { off(); }
  } finally {
    await cdp.send("Target.closeTarget", { targetId }).catch(() => {});
  }
  return { stopped };
}

/** A phone Chrome UA string for the browser's own version ("Chrome/159.0.0.0" -> mobile UA). */
export function mobileUserAgent(product) {
  const v = /Chrome\/([\d.]+)/.exec(String(product ?? ""))?.[1]?.split(".")[0] ?? "158";
  return `Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${v}.0.0.0 Mobile Safari/537.36`;
}
const MOBILE_UA_METADATA = { platform: "Android", platformVersion: "10.0.0", architecture: "", model: "K", mobile: true };

/** Isolated context -> navigate -> extract -> dispose. */
async function searchOverCdp(wsUrl, engine, query, cfg) {
  const cdp = new Cdp(wsUrl);
  await cdp.ready;
  let ctx = null, targetId = null;
  try {
    ({ browserContextId: ctx } = await cdp.send("Target.createBrowserContext", { disposeOnDetach: true }));
    ({ targetId } = await cdp.send("Target.createTarget", { url: "about:blank", browserContextId: ctx }));
    const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
    // Same (mobile) results layout on every device, whatever its Chrome's desktop-site setting.
    const ua = mobileUserAgent((await cdp.send("Browser.getVersion").catch(() => ({}))).product);
    await cdp.send("Emulation.setUserAgentOverride", { userAgent: ua, userAgentMetadata: MOBILE_UA_METADATA }, sessionId).catch(() => {});
    await cdp.send("Page.enable", {}, sessionId);
    const loaded = cdp.waitEvent("Page.domContentEventFired", sessionId, cfg.nav_timeout_ms).catch(() => null);
    await cdp.send("Page.navigate", { url: buildSearchUrl(engine, query) }, sessionId);
    await loaded;
    await sleep(cfg.settle_ms);
    (cfg.mark || (() => {}))("navigate");
    const r = await cdp.send("Runtime.evaluate", { expression: cfg.extractor || EXTRACTORS[engine], returnByValue: true }, sessionId);
    const page = r?.result?.value ?? { results: [] };
    if (!cfg.extractor && engine === "google" && Array.isArray(page.results)) {
      const want = page.results.slice(0, (cfg.want ?? cfg.max_results) + 3);
      if (cfg.resolve !== false) page.resolveStopped = (await resolveOnPhone(cdp, ctx, want).catch(() => ({}))).stopped || false;
      (cfg.mark || (() => {}))("resolve");
      page.results = want;
    }
    return page;
  } finally {
    if (targetId) await cdp.send("Target.closeTarget", { targetId }).catch(() => {});
    if (ctx) await cdp.send("Target.disposeBrowserContext", { browserContextId: ctx }).catch(() => {});
    cdp.close();
  }
}

/** Diagnostics: evaluate `expression` on the engine's result page (used by the `inspect` command). */
export async function inspectPage(cfg, dev, engine, query, expression) {
  const probe = await probeDevice(dev);
  const v = eligibility(dev, probe, Date.now(), {}, cfg);
  if (!v.ok) throw new Error(`${dev.name}: ${v.reason}`);
  return withPhoneChrome(cfg, dev, probe, (ws) => searchOverCdp(ws, engine, query, { ...cfg, extractor: expression }));
}

/** True for Google's own result redirect links (/goto, /url) that hide the target. */
export function isGoogleRedirect(u) {
  try { const x = new URL(u); return /(^|\.)google\.[a-z.]+$/.test(x.hostname) && (x.pathname === "/goto" || x.pathname === "/url"); } catch { return false; }
}

// ---------------------------------------------------------------- service

export class PhoneSearch {
  constructor(cfg) {
    this.cfg = cfg;
    this.state = Object.fromEntries(cfg.devices.map((d) => [d.name, {}]));
    this.cache = new Map();
  }

  async status() {
    const now = Date.now();
    return Promise.all(this.cfg.devices.map(async (dev) => {
      const pre = eligibility(dev, { adb: "device", adbEnabled: "1", lockDisabled: "true", ssid: this.cfg.home_ssids?.[0] }, now, this.state[dev.name], this.cfg);
      // Config-only refusals need no ssh round trip (and never touch a device without consent).
      if (!pre.ok && /^(disabled|consent-pending|blackout)/.test(pre.reason)) return { name: dev.name, ok: false, reason: pre.reason };
      const probe = await probeDevice(dev);
      const v = eligibility(dev, probe, now, this.state[dev.name], this.cfg);
      return { name: dev.name, ok: v.ok, reason: v.reason, wakefulness: probe.wakefulness, home: dev.home_only ? (this.cfg.home_ssids ?? []).includes(probe.ssid) : undefined };
    }));
  }

  async search(query, { engine = "naver", n = this.cfg.max_results, device, resolve = true } = {}) {
    if (!ENGINES.includes(engine)) throw Object.assign(new Error(`engine must be one of ${ENGINES.join(", ")}`), { http: 400 });
    query = String(query ?? "").trim();
    if (!query || query.length > 200) throw Object.assign(new Error("query must be 1..200 chars"), { http: 400 });
    n = Math.max(1, Math.min(20, Number(n) || this.cfg.max_results));
    const key = cacheKey(engine, query, n) + (resolve ? "" : "\u0000noresolve");
    const hit = this.cache.get(key);
    if (hit && Date.now() - hit.at < this.cfg.cache_ttl_sec * 1000) return { ...hit.value, cached: true };

    const pool = device ? this.cfg.devices.filter((d) => d.name === device) : this.cfg.devices;
    const now = Date.now();
    const optimistic = { adb: "device", adbEnabled: "1", lockDisabled: "true", ssid: this.cfg.home_ssids?.[0] };
    const assess = async (dev) => {
      const st = this.state[dev.name];
      const pre = eligibility(dev, optimistic, now, st, this.cfg); // config/state refusals: no ssh round trip
      if (!pre.ok) return { dev, verdict: pre };
      const probe = await probeDevice(dev);
      return { dev, probe, verdict: eligibility(dev, probe, now, st, this.cfg) };
    };
    const candidates = [];
    if (this.cfg.pick === "order") {
      // Preference list: probe one device at a time and stop at the first eligible one.
      for (const dev of pool) {
        const c = await assess(dev);
        candidates.push(c);
        if (c.verdict.ok) break;
      }
    } else {
      candidates.push(...(await Promise.all(pool.map(assess)))); // probes in parallel
    }
    const dev = pickDevice(candidates, this.state, this.cfg.pick);
    if (!dev) {
      const why = Object.fromEntries(candidates.map((c) => [c.dev.name, c.verdict.reason]));
      throw Object.assign(new Error(`no device available: ${JSON.stringify(why)}`), { http: 503 });
    }
    const probe = candidates.find((c) => c.dev === dev).probe;
    const st = this.state[dev.name];
    st.busy = true;
    const t0 = Date.now();
    const phases = {};
    let last = t0;
    const mark = (name) => { const t = Date.now(); phases[name] = t - last; last = t; };
    try {
      const page = await withPhoneChrome({ ...this.cfg, mark }, dev, probe, (ws) => searchOverCdp(ws, engine, query, { ...this.cfg, want: n, mark, resolve }));
      if (page.captcha) {
        st.cooldownUntil = Date.now() + this.cfg.cooldown_sec * 1000;
        throw Object.assign(new Error(`${engine} showed a CAPTCHA/block page on ${dev.name}; device resting ${this.cfg.cooldown_sec}s`), { http: 503 });
      }
      let raw = page.results ?? [];
      if (engine === "google") {
        raw = raw.map((r) => (r.resolved ? { ...r, url: r.resolved, url_resolved: true }
          : { ...r, url_resolved: !isGoogleRedirect(r.url) }));
      }
      const value = { engine, query, device: dev.name, took_ms: Date.now() - t0, phase_ms: phases, cached: false, ...(page.resolveStopped ? { note: "google redirect verification seen: remaining links left as google redirects" } : {}), results: normalizeResults(raw.filter(Boolean), n) };
      this.cache.set(key, { at: Date.now(), value });
      return value;
    } finally {
      st.busy = false;
      st.lastUsed = Date.now();
    }
  }
}

function parseArgs(argv) {
  const o = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--config") o.config = argv[++i];
    else if (a === "--listen") o.listen = argv[++i];
    else if (a === "--engine") o.engine = argv[++i];
    else if (a === "--device") o.device = argv[++i];
    else if (a === "-n") o.n = Number(argv[++i]);
    else o._.push(a);
  }
  return o;
}

function serve(ps, listen) {
  const [host, port] = (listen || "127.0.0.1:8791").split(":");
  const server = http.createServer(async (req, res) => {
    const u = new URL(req.url, "http://x");
    const send = (code, body) => { res.writeHead(code, { "content-type": "application/json; charset=utf-8" }); res.end(JSON.stringify(body)); };
    try {
      if (req.method !== "GET") return send(405, { error: "GET only" });
      if (u.pathname === "/search") return send(200, await ps.search(u.searchParams.get("q"), { engine: u.searchParams.get("engine") || "naver", n: u.searchParams.get("n"), device: u.searchParams.get("device") || undefined, resolve: u.searchParams.get("resolve") !== "0" }));
      if (u.pathname === "/devices") return send(200, await ps.status());
      if (u.pathname === "/health") return send(200, { ok: true });
      return send(404, { error: "not found" });
    } catch (e) {
      return send(e.http || 500, { error: String(e.message || e) });
    }
  });
  server.listen(Number(port), host, () => process.stderr.write(`phone-search listening on ${host}:${port}\n`));
}

async function main() {
  const o = parseArgs(process.argv.slice(2));
  const cmd = o._.shift();
  if (!cmd || !["serve", "query", "status"].includes(cmd)) {
    process.stderr.write("usage: phone_search.mjs serve|query|status [--config F] [--listen H:P] [--engine naver|google] [--device NAME] [-n N] [query...]\n");
    process.exit(2);
  }
  const ps = new PhoneSearch(loadConfig(o.config));
  if (cmd === "serve") return serve(ps, o.listen);
  if (cmd === "status") { process.stdout.write(JSON.stringify(await ps.status(), null, 2) + "\n"); return; }
  const r = await ps.search(o._.join(" "), { engine: o.engine, n: o.n, device: o.device });
  process.stdout.write(JSON.stringify(r, null, 2) + "\n");
}

/** True when this file is the entry point — also when started through a symlink. */
function isMain() {
  if (!process.argv[1]) return false;
  try { return fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1]); } catch { return false; }
}

if (isMain()) {
  main().catch((e) => { process.stderr.write(`phone-search: ${e.message || e}\n`); process.exit(1); });
}
