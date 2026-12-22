// Unit tests for the Coupang app engine (#3279). No phone, no network; screens are made up.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { COUPANG_PACKAGE, INSTALL, LOOK, UNINSTALL, cleanText, coupangLink, fillTitle, mergeProducts, parseUiDump, readScreen, searchCoupangApp, swipeArgs, toResult } from "./coupang_app.mjs";
import { UI_DUMP_DEX, UI_DUMP_SHA256, UI_DUMP_SOURCE_SHA256 } from "./ui_dump_dex.mjs";
import { APP_ENGINES, DEFAULTS, ENGINES, PhoneSearch, UsageCounter, eligibility, emptyUsage, liveUses, loadConfig, shq } from "./phone_search.mjs";

const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const node = (o = {}, kids = "") => {
  const { id = "", text = "", b = [0, 0, 10, 10], pkg = COUPANG_PACKAGE } = o;
  const at = `index="0" text="${esc(text)}" resource-id="${id ? `${pkg}:id/${id}` : ""}" class="android.view.View" package="${pkg}" content-desc="" bounds="[${b[0]},${b[1]}][${b[2]},${b[3]}]"`;
  return kids ? `<node ${at}>${kids}</node>` : `<node ${at} />`;
};
const texts = (...ts) => ts.map((t) => node(t.startsWith("(") && t.endsWith(")") && /\d/.test(t) && !/당/.test(t) ? { id: "star_rating_text", text: t } : { text: t })).join("");
const card = (top, bottom, ...ts) => node({ b: [0, top, 1000, bottom] }, node({}, texts(...ts)));
const LIST = [0, 400, 1000, 2000];
const screen = (query, cards, b = LIST) => `<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">${
  node({}, node({ id: "edit_text", text: query }) + node({ id: "result_recycler_view", b }, cards.join("") || node({ b: [0, 400, 1000, 500] })))}</hierarchy>UI hierchary dumped to: /dev/tty`;
const page = (...ts) => `<hierarchy rotation="0">${node({}, texts(...ts))}</hierarchy>`;
const A = card(400, 800, "BEST AWARDS -", "구매 1위 보온병", "가나 보온병 500ml, 블랙 & 화이트, 1개", "가볍고 튼튼한 뚜껑 -", "쿠폰할인", "20,000원", "25%", "15,000원", "(1개당 15,000원)", "~750원 쿠팡캐시 적립", "무료배송", "무료반품", "내일(수) 도착", "(1,234)", "- 비슷한 상품 보기");
const AD = card(800, 1200, "다라 보온병 1L, 레드, 1개", "9,900원", "무료배송", "오늘(화) 도착", "(77)", "광고");
const CUT = card(1200, 2000, "마바 보온병 750ml, 그린, 1개", "12,000원");
const B = card(500, 900, "마바 보온병 750ml, 그린, 1개", "12,000원", "배송비 3,000원", "12/24(목) 도착 예정", "(5)");

test("coupangLink: Korean words and shell characters are encoded", () => {
  assert.equal(coupangLink("보온병"), "coupang://search?q=%EB%B3%B4%EC%98%A8%EB%B3%91");
  assert.equal(coupangLink("a b&c'$(id)`;!*"), "coupang://search?q=a%20b%26c%27%24%28id%29%60%3B%21%2A");
});

test("parseUiDump: tree, entities, > inside a value; null without a complete dump", () => {
  const r = parseUiDump(`<hierarchy rotation="0"><node text="a &amp; b &#48120; x>y" resource-id="p:id/t" class="C" package="p" bounds="[1,2][3,4]"><node text="2⁠2⁠.5W" bounds="bad" /></node></hierarchy>`);
  assert.deepEqual(r.children[0].bounds, [1, 2, 3, 4]);
  assert.equal(r.children[0].text, "a & b 미 x>y");
  assert.equal(r.children[0].id, "t");
  assert.equal(r.children[0].children[0].text, "22.5W");
  assert.equal(r.children[0].children[0].bounds, null);
  for (const bad of ["", null, "ERROR: could not get idle state.", "<hierarchy><node"]) assert.equal(parseUiDump(bad), null);
  assert.equal(cleanText(" a \n b "), "a b");
});

test("readScreen: products with fields; sponsored marked; a cell cut off at the bottom is not read", () => {
  const s = readScreen(parseUiDump(screen("보온병", [A, AD, CUT])), "보온병");
  assert.equal(s.state, "results");
  assert.deepEqual(s.list, LIST);
  assert.deepEqual(s.products, [
    { title: "가나 보온병 500ml, 블랙 & 화이트, 1개", price: 15000, ad: false, original_price: 20000, discount: "25%", reviews: 1234, badges: ["무료배송", "무료반품", "내일(수) 도착"] },
    { title: "다라 보온병 1L, 레드, 1개", price: 9900, ad: true, reviews: 77, badges: ["무료배송", "오늘(화) 도착"] },
  ]);
});

test("readScreen: a cell without its name, or a shelf of several products, is skipped", () => {
  const noName = card(400, 600, "31%", "109,900원", "무료배송", "(85)");
  const shelf = card(600, 900, "함께 본 상품", "사아 컵 1개", "1,000원", "(1)", "자차 컵 1개", "2,000원", "(2)");
  assert.deepEqual(readScreen(parseUiDump(screen("컵", [noName, shelf, card(900, 1300, "카타 머그컵 350ml, 1개", "7,000원")])), "컵").products.map((p) => p.title), ["카타 머그컵 350ml, 1개"]);
});

test("readScreen: another query's results count as loading", () => {
  assert.equal(readScreen(parseUiDump(screen("우산", [A])), "보온병").state, "loading");
  assert.equal(readScreen(parseUiDump(screen("USB 케이블", [A])), " usb  케이블 ").state, "results");
});

test("readScreen: refusal, login, no results, another app", () => {
  const state = (xml, q = "보온병") => readScreen(parseUiDump(xml), q).state;
  assert.equal(state(page("요청하신 페이지의 사용권한이 없습니다.")), "blocked");
  assert.equal(state(page("Access Denied")), "blocked");
  assert.equal(state(page("로그인", "비밀번호")), "login");
  assert.equal(state(page("로그인")), "loading", "one stray word is not a login screen");
  assert.equal(state(`<hierarchy>${node({}, node({ id: "edit_text", text: "보온병" }) + texts("검색결과가 없습니다."))}</hierarchy>`), "none");
  assert.equal(state(`<hierarchy>${node({ text: "Access Denied", pkg: "com.android.launcher" })}</hierarchy>`), "elsewhere");
  assert.equal(state("garbage"), "elsewhere");
  // a product may be called anything: refusal words inside the list are not a refusal
  assert.equal(state(screen("보온병", [card(400, 800, "로봇이 아닙니다 티셔츠, 1개", "9,000원")])), "results");
});

test("fillTitle: highlighted search words come back from the query, other gaps show as …", () => {
  assert.equal(fillTitle("가나 저소음 - -, M1, 레드", "무선 마우스"), "가나 저소음 무선 마우스, M1, 레드");
  assert.equal(fillTitle("가나 -, M2, 블랙", "무선 마우스"), "가나 무선 마우스, M2, 블랙");
  assert.equal(fillTitle("가나 A- 60W - A-C 충전 -, 1개", "usb c cable"), "가나 A- 60W … A-C 충전 …, 1개");
  assert.equal(fillTitle("가나 무선마우스 - 블랙, 1개", "무선 마우스"), "가나 무선마우스 - 블랙, 1개", "the name's own dash");
  assert.equal(fillTitle("가나 - - 컵", "빨간 큰 머그컵"), "가나 … 컵");
  const s = readScreen(parseUiDump(screen("무선 마우스", [card(400, 800, "가나 -, M2, 블랙", "9,000원")])), "무선 마우스");
  assert.equal(s.products[0].title, "가나 무선 마우스, M2, 블랙");
});

test("mergeProducts / toResult: sponsored and repeated ones left out; the link is a search for the name", () => {
  const seen = new Map();
  assert.equal(mergeProducts(seen, [{ title: "가", price: 1, ad: true }, { title: "나", price: 2, ad: false }, { title: "나", price: 3, ad: false }]), 1);
  assert.deepEqual([...seen.values()], [{ title: "나", price: 2 }]);
  assert.deepEqual(toResult({ title: "나 1개", price: 2 }), { title: "나 1개", price: 2, url: "https://www.coupang.com/np/search?q=%EB%82%98%201%EA%B0%9C", url_resolved: false });
  assert.equal(swipeArgs(LIST), "500 1712 500 720 900");
});

/** A phone that shows `screens` one look after another (the last one stays) and records what it was told. */
function fakePhone(screens, install = "ready\n") {
  const calls = [];
  let i = 0;
  const adb = async (w) => {
    calls.push(w);
    if (w.includes("UiDump")) return screens[Math.min(i++, screens.length - 1)];
    return w === `shell ${shq(INSTALL)}` ? install : "";
  };
  let t = 0;
  const opts = { sleep: async (ms) => { t += ms; }, now: () => (t += 50), shq };
  return { adb, calls, opts, looks: () => i };
}

test("searchCoupangApp: opens the link, waits for a settled list, scrolls, and only looks", async () => {
  const one = screen("보온병", [A, AD, CUT]), two = screen("보온병", [B]);
  // another query's list, a list still filling in, the settled one, then a scroll caught in motion
  const p = fakePhone([screen("우산", [A]), screen("보온병", [A]), one, one, one, two, two]);
  const r = await searchCoupangApp(p.adb, "보온병", { want: 2, ...p.opts });
  assert.deepEqual(r.results.map((x) => [x.title, x.price]), [["가나 보온병 500ml, 블랙 & 화이트, 1개", 15000], ["마바 보온병 750ml, 그린, 1개", 12000]]);
  assert.deepEqual(r.results[1].badges, ["배송비 3,000원", "12/24(목) 도착 예정"]);
  assert.equal(p.calls[0], `shell ${shq(INSTALL)}`);
  assert.match(p.calls[1], /^shell '.*coupang:\/\/search\?q=%EB%B3%B4%EC%98%A8%EB%B3%91.* -p com\.coupang\.mobile'$/);
  const plain = `exec-out ${shq(LOOK)}`, scroll = `exec-out ${shq(`input swipe 500 1712 500 720 900; sleep 0.5; ${LOOK}`)}`;
  assert.deepEqual(p.calls.slice(2), [plain, plain, plain, plain, scroll, plain, plain], "no tap, no text, no key");
});

test("searchCoupangApp: stops after three screens with nothing new, or when enough was found", async () => {
  const scrolls = (p) => p.calls.filter((c) => c.includes("input swipe")).length;
  const same = fakePhone([screen("보온병", [A, AD])]);
  assert.equal((await searchCoupangApp(same.adb, "보온병", { want: 10, ...same.opts })).results.length, 1);
  assert.equal(scrolls(same), 3);
  const enough = fakePhone([screen("보온병", [A, AD])]);
  await searchCoupangApp(enough.adb, "보온병", { want: 1, ...enough.opts });
  assert.equal(scrolls(enough), 0);
});

test("searchCoupangApp: refusal, login and no-result screens end the search at the first look", async () => {
  const ends = async (xml) => { const p = fakePhone([xml]); const r = await searchCoupangApp(p.adb, "보온병", p.opts); assert.equal(p.looks(), 1); return r; };
  assert.deepEqual(await ends(page("사용권한이 제한된 페이지")), { captcha: true });
  assert.deepEqual(await ends(page("로그인", "비밀번호")), { login: true });
  assert.deepEqual(await ends(`<hierarchy>${node({}, node({ id: "edit_text", text: "보온병" }) + texts("검색결과가 없습니다."))}</hierarchy>`), { results: [] });
  const later = fakePhone([screen("보온병", [A]), screen("보온병", [A]), page("Access Denied")]);
  assert.deepEqual(await searchCoupangApp(later.adb, "보온병", { want: 5, ...later.opts }), { captcha: true }, "also after a scroll");
});

test("searchCoupangApp: no list -> an error that says what was seen; no reader -> the app is not opened", async () => {
  for (const [xml, why] of [["", "unreadable"], [`<hierarchy>${node({ pkg: "com.android.launcher" })}</hierarchy>`, "elsewhere"], [screen("우산", [A]), "loading"]]) {
    const p = fakePhone([xml]);
    await assert.rejects(searchCoupangApp(p.adb, "보온병", p.opts), new RegExp(`no product list \\(${why}\\)`));
  }
  const p = fakePhone([screen("보온병", [A])], "");
  await assert.rejects(searchCoupangApp(p.adb, "보온병", p.opts), (e) => e.code === "not-opened");
  assert.equal(p.calls.length, 1);
});

test("screen reader: the shipped dex matches its hash and its source, and nothing pauses or stops the app", () => {
  const sha = (b) => createHash("sha256").update(b).digest("hex");
  const dex = Buffer.from(UI_DUMP_DEX, "base64");
  assert.equal(dex.subarray(0, 4).toString("latin1"), "dex\n");
  assert.equal(sha(dex), UI_DUMP_SHA256);
  assert.equal(sha(fs.readFileSync(new URL("./ui-dump/UiDump.java", import.meta.url))), UI_DUMP_SOURCE_SHA256, "UiDump.java changed: run ui-dump/build.sh");
  assert.ok(INSTALL.includes(UI_DUMP_SHA256));
  // `am freeze` made Android kill the app ("excessive binder traffic during cached").
  for (const s of [INSTALL, LOOK, UNINSTALL]) assert.doesNotMatch(s.replace(UI_DUMP_DEX, ""), /freeze|force-stop|am kill|\binput\b/);
});

// ---- limits in the service ----

const NOON_KST = Date.UTC(2026, 11, 22, 3, 0, 0);
const GOOD = { adb: "device", adbEnabled: "1", lockDisabled: "true", wakefulness: "Dozing", focus: "" };

test("eligibility: only a device that opted in, with the app engine's own rest and gap", () => {
  const on = { name: "p1", coupang_app: true };
  const v = (dev, st = {}, probe = GOOD, engine = "coupang") => eligibility(dev, probe, NOON_KST, st, DEFAULTS, engine);
  assert.deepEqual(v({ name: "p1" }), { ok: false, reason: "no-coupang-app" });
  assert.deepEqual(v({ name: "p1", coupang_app: "yes" }), { ok: false, reason: "no-coupang-app" });
  assert.deepEqual(v(on), { ok: true });
  assert.deepEqual(v({ ...on, consent: "pending" }), { ok: false, reason: "consent-pending" });
  const resting = { appCooldownUntil: NOON_KST + 1 };
  assert.deepEqual(v(on, resting), { ok: false, reason: "app-cooldown" });
  assert.deepEqual(v(on, resting, GOOD, "naver"), { ok: true }, "the phone's Chrome does not rest with the app");
  assert.deepEqual(v(on, { appLastUsed: NOON_KST - 59000 }), { ok: false, reason: "app-rate-limit" });
  assert.deepEqual(v(on, { appLastUsed: NOON_KST - 61000 }), { ok: true });
  const shopping = { ...GOOD, wakefulness: "Awake", focus: COUPANG_PACKAGE };
  assert.deepEqual(v(on, {}, shopping), { ok: false, reason: "app-in-use" });
  assert.deepEqual(v(on, {}, shopping, "naver"), { ok: true });
});

function service(over = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "phone-search-app-"));
  const cfg = { ...DEFAULTS, usage_dir: dir, devices: [{ name: "p1", ssh: "p1", serial: "s", coupang_app: true }], ...over };
  const ps = new PhoneSearch(cfg, { usage: new UsageCounter(cfg) });
  return { ps, dir, cfg, done: () => fs.rmSync(dir, { recursive: true, force: true }) };
}
const PROBE = { name: "p1", ssh: "p1", serial: "s", coupang_app: true };

test("searchApp: a refusal or login rests the app for long, a failure for a while, an app never opened not at all", async () => {
  const { ps, done } = service();
  const a = ps.apps.coupang;
  const rested = () => Math.round((a.cooldownUntil - Date.now()) / 1000);
  const run = async (fn) => { a.cooldownUntil = 0; ps.withApp = fn; await ps.searchApp("coupang", "q", 5, PROBE, GOOD, () => {}).catch(() => {}); return rested(); };
  assert.equal(await run(async () => ({ results: [] })) <= 0, true);
  assert.equal(await run(async () => ({ captcha: true })), DEFAULTS.app_cooldown_sec);
  assert.equal(await run(async () => ({ login: true })), DEFAULTS.app_cooldown_sec);
  assert.equal(await run(async () => { throw new Error("x"); }), DEFAULTS.cooldown_sec);
  for (const code of ["busy", "not-opened"]) assert.equal(await run(async () => { throw Object.assign(new Error("x"), { code }); }) <= 0, true, code);
  assert.equal(a.count, 6);
  assert.equal(a.busy, false);
  assert.equal(ps.state.p1.cooldownUntil, undefined, "the device itself does not rest");
  done();
});

test("daily limit: counted from the usage file too, so a restart does not reset it; refused before any device", async () => {
  const { ps, dir, cfg, done } = service({ app_daily_max: 2 });
  const day = { ...emptyUsage("x"), by_engine: { coupang: { ok: 1, blocked: 1, cached: 9, no_device: 9, bad_request: 9 } } };
  assert.equal(liveUses(day, "coupang"), 2);
  assert.equal(liveUses(day, "naver"), 0);
  assert.equal(ps.appUsesToday("coupang"), 0);
  new UsageCounter(cfg).record({ engine: "coupang", device: "p1", outcome: "ok", took_ms: 1 });
  new UsageCounter(cfg).record({ engine: "coupang", device: "p1", outcome: "error" });
  assert.equal(ps.appUsesToday("coupang"), 2);
  Object.defineProperty(ps.cfg, "devices", { get() { throw new Error("a device was looked at"); } });
  await assert.rejects(ps.searchOnce("보온병", { engine: "coupang" }), (e) => e.http === 503 && /limit of 2 app searches/.test(e.message));
  assert.ok(fs.readdirSync(dir).length);
  done();
});

test("no opted-in device: 503 with the reason, no ssh", async () => {
  const { ps, done } = service({ devices: [{ name: "p1", ssh: "p1", serial: "s" }] });
  await assert.rejects(ps.searchOnce("보온병", { engine: "coupang" }), (e) => e.http === 503 && /no-coupang-app/.test(e.message));
  done();
});

test("config: coupang_app must be a boolean; the app engine is listed", () => {
  const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "phone-search-cfg-")), "d.json");
  const load = (v) => { fs.writeFileSync(f, JSON.stringify({ devices: [{ name: "a", ssh: "a", coupang_app: v }] })); return loadConfig(f); };
  assert.equal(load(true).devices[0].coupang_app, true);
  assert.throws(() => load("true"), /coupang_app must be true or false/);
  fs.rmSync(path.dirname(f), { recursive: true, force: true });
  for (const e of APP_ENGINES) assert.ok(ENGINES.includes(e));
});
