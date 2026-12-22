// Coupang search through its Android app (#3279), for phone_search.mjs.
//
// The other engines read a web page in an isolated Chrome tab. This one opens the
// installed app at its own search link (coupang://search?q=…, so Korean words need no
// keyboard input) and reads the results screen with `uiautomator dump`. It only looks
// and scrolls: it never taps a product, a cart or a button, and it never types — an app
// that asks for a login stops the search. A refusal page is never retried or worked around.
//
// Everything but searchCoupangApp is pure. No dependencies.

import { UI_DUMP_DEX, UI_DUMP_SHA256 } from "./ui_dump_dex.mjs";

export const COUPANG_PACKAGE = "com.coupang.mobile";

/** The app's search link. encodeURIComponent leaves !'()* alone: encode them too (shell, URI). */
export function coupangLink(query) {
  const q = encodeURIComponent(String(query)).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
  return `coupang://search?q=${q}`;
}

const ENTITIES = { lt: "<", gt: ">", amp: "&", quot: '"', apos: "'" };
function unescapeXml(s) {
  return s.replace(/&(#x[0-9a-fA-F]+|#\d+|lt|gt|amp|quot|apos);/g, (m, e) => {
    if (e[0] !== "#") return ENTITIES[e];
    const code = e[1] === "x" ? parseInt(e.slice(2), 16) : Number(e.slice(1));
    try { return String.fromCodePoint(code); } catch { return m; }
  });
}

/** Text as a person reads it: no zero-width joiners, single spaces. */
export function cleanText(s) {
  return String(s ?? "").replace(/[​-‍⁠﻿]/g, "").replace(/\s+/g, " ").trim();
}

/** Screen XML (UiDump, same form as `uiautomator dump`) -> node tree {id, cls, pkg, text, bounds:[l,t,r,b], children}, or null when there is no complete dump. */
export function parseUiDump(xml) {
  const src = String(xml ?? "");
  const start = src.indexOf("<hierarchy");
  const end = src.lastIndexOf("</hierarchy>");
  if (start < 0 || end < start) return null;
  const root = { id: "", cls: "", pkg: "", text: "", bounds: null, children: [] };
  const stack = [root];
  // Attribute values never hold a raw `<` or `"`; `>` may appear, so match whole quoted values.
  const tag = /<node\b((?:\s+[\w:-]+="[^"]*")*)\s*(\/?)>|<\/node>/g;
  tag.lastIndex = start;
  for (let m; (m = tag.exec(src)) && m.index < end;) {
    if (m[0] === "</node>") { if (stack.length > 1) stack.pop(); continue; }
    const a = {};
    for (const [, k, v] of m[1].matchAll(/([\w:-]+)="([^"]*)"/g)) a[k] = v;
    const b = /^\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]$/.exec(a.bounds ?? "");
    const node = {
      id: (a["resource-id"] ?? "").split("/").pop(), cls: a.class ?? "", pkg: a.package ?? "",
      text: cleanText(unescapeXml(a.text ?? "")), bounds: b ? b.slice(1).map(Number) : null, children: [],
    };
    stack[stack.length - 1].children.push(node);
    if (!m[2]) stack.push(node);
  }
  return root;
}

function* walk(node) { yield node; for (const c of node.children) yield* walk(c); }
const find = (root, id) => { for (const n of walk(root)) if (n.id === id) return n; return null; };

const PRICE = /^([\d,]+)원$/;
const won = (s) => { const m = PRICE.exec(s); return m ? Number(m[1].replace(/,/g, "")) : null; };
// Lines above the price that are not the product's name: award/rank ribbons and
// selling points (the app ends those with " -").
const NOT_TITLE = /\s-$|^BEST AWARDS|^구매 \d+위|^(쿠폰|와우|즉시)?할인$/;
const DELIVERY = /^무료배송$|^무료반품$|^배송비 [\d,]+원$|도착( 예정)?$|^품절임박$/;

/**
 * The app highlights the searched words in a name and gives a bare "-" for each instead of
 * its text ("로지텍 무소음 - -, M331"). One run of dashes that stands for the whole query (one per
 * word, or a single one) is filled in from the query; any other gap is shown as "…". A name that
 * already holds the searched words has no gap: its dash is its own.
 */
export function fillTitle(title, query) {
  const words = cleanText(query).split(" ").filter(Boolean);
  const plain = (s) => s.toLowerCase().replace(/\s+/g, "");
  if (words.every((w) => plain(title).includes(plain(w)))) return title;
  const runs = [...title.matchAll(/(?<=^|\s)-(?:\s-)*(?=$|[\s,])/g)];
  const n = runs.length === 1 ? runs[0][0].split(" ").length : 0;
  const fill = n === 1 || n === words.length ? words.join(" ") : null;
  return title.replace(/(?<=^|\s)-(?:\s-)*(?=$|[\s,])/g, () => fill ?? "…");
}

/** One list cell -> {title, price, …, ad} or null when it is not exactly one product. */
export function parseCard(card, query = "") {
  const nodes = [...walk(card)].filter((n) => n.text);
  const texts = nodes.map((n) => n.text);
  const stars = nodes.filter((n) => n.id === "star_rating_text");
  const prices = texts.map(won).filter((v) => v !== null);
  // A shelf of several products in one cell (recommendations) has no single price.
  if (stars.length > 1 || !prices.length || prices.length > 3) return null;
  const head = texts.slice(0, texts.findIndex((t) => PRICE.test(t) || /^\d{1,2}%$/.test(t)));
  const title = head.filter((t) => t.length >= 4 && !NOT_TITLE.test(t)).sort((a, b) => b.length - a.length)[0];
  if (!title) return null; // the top of the cell is scrolled away
  const price = prices[prices.length - 1];
  const original = Math.max(...prices);
  const reviews = stars.length ? /^\(([\d,]+)\)$/.exec(stars[0].text) : null;
  return {
    title: fillTitle(title, query), price, ad: texts.includes("광고"),
    ...(original > price ? { original_price: original } : {}),
    ...(texts.find((t) => /^\d{1,2}%$/.test(t)) ? { discount: texts.find((t) => /^\d{1,2}%$/.test(t)) } : {}),
    ...(reviews ? { reviews: Number(reviews[1].replace(/,/g, "")) } : {}),
    badges: texts.filter((t) => t.length <= 24 && DELIVERY.test(t)),
  };
}

const BLOCKED = /access denied|사용권한이 (없습니다|제한)|비정상적인 (접근|요청|트래픽)|자동 ?입력 ?방지|로봇이 아닙니다|보안 ?문자|접속이 (일시적으로 )?(제한|차단)/i;
const NO_RESULTS = /검색 ?결과가 없습니다|검색된 상품이 없습니다/;
const LOGIN = /^(로그인|비밀번호|아이디\(이메일\)|이메일 로그인)$/;

/**
 * What one dump shows: {state, products, list}. state is "results",
 * "none", "blocked", "login", "loading" (also: another query's results are
 * still on screen) or "elsewhere" (the app is not in front).
 */
export function readScreen(root, query) {
  const nodes = root ? [...walk(root)] : [];
  if (!nodes.some((n) => n.pkg === COUPANG_PACKAGE)) return { state: "elsewhere", products: [] };
  const list = nodes.find((n) => n.id === "result_recycler_view");
  if (!list) {
    // Product names may hold any words, so these are read only where no product list is shown.
    const texts = nodes.map((n) => n.text).filter(Boolean);
    if (texts.some((t) => BLOCKED.test(t))) return { state: "blocked", products: [] };
    if (texts.filter((t) => LOGIN.test(t)).length >= 2) return { state: "login", products: [] };
    if (texts.some((t) => NO_RESULTS.test(t)) && sameQuery(root, query)) return { state: "none", products: [] };
    return { state: "loading", products: [] };
  }
  if (!sameQuery(root, query)) return { state: "loading", products: [] };
  const products = [];
  for (const card of list.children) {
    // "광고" is the last line of a cell: a cell cut off at the bottom could pass for an
    // unsponsored one. It is read after the next scroll instead.
    if (!card.bounds || !list.bounds || card.bounds[3] >= list.bounds[3]) continue;
    const p = parseCard(card, query);
    if (p) products.push(p);
  }
  const empty = !products.length && nodes.some((n) => NO_RESULTS.test(n.text));
  return { state: products.length ? "results" : empty ? "none" : "loading", products, list: list.bounds };
}

function sameQuery(root, query) {
  const field = find(root, "edit_text");
  return !!field && field.text.toLowerCase() === cleanText(query).toLowerCase();
}

/** Merge products of successive screens by title (a sponsored copy never hides the ordinary one). */
export function mergeProducts(seen, products) {
  let added = 0;
  for (const { ad, ...p } of products) {
    if (ad || seen.has(p.title)) continue;
    seen.set(p.title, p);
    added++;
  }
  return added;
}

/**
 * The results screen shows no product address, so `url` is a Coupang search for the
 * product's name — a link for a person to open (url_resolved: false), unique per product.
 */
export function toResult(p) {
  return { ...p, url: `https://www.coupang.com/np/search?q=${encodeURIComponent(p.title)}`, url_resolved: false };
}

const DEX = "/data/local/tmp/phone-search-ui.dex";
/** Phone-shell script that puts the screen reader (ui-dump/UiDump.java) in place, or fails. */
export const INSTALL = `umask 077; echo ${UI_DUMP_DEX} | base64 -d > ${DEX} && echo "${UI_DUMP_SHA256}  ${DEX}" | sha256sum -c - >/dev/null 2>&1 && echo ready`;
export const UNINSTALL = `rm -f ${DEX}`;
/** Prints the front window at once. Not `uiautomator dump`: that waits for a second without screen
 *  events, which a results page with a rotating banner never has ("could not get idle state"). */
export const LOOK = `CLASSPATH=${DEX}:/system/framework/uiautomator.jar timeout 8 app_process /system/bin UiDump`;

/** Swipe one screen up inside the list, slowly enough not to fling past products. */
export function swipeArgs([l, t, r, b]) {
  const x = Math.round((l + r) / 2);
  const h = b - t;
  return `${x} ${Math.round(t + h * 0.82)} ${x} ${Math.round(t + h * 0.2)} 900`;
}

/**
 * Open the search link, wait for this query's results, scroll until `want` products.
 * `adb(words)` runs one adb command on the phone and resolves to its stdout.
 * Resolves to {results} | {captcha:true} | {login:true}; throws when no list appears.
 */
export async function searchCoupangApp(adb, query, { want = 10, maxScrolls = 12, waitMs = 15000, budgetMs = 40000, sleep, now = Date.now, aborted = () => false, shq }) {
  const t0 = now();
  if (!(await adb(`shell ${shq(INSTALL)}`)).includes("ready")) throw Object.assign(new Error("could not put the screen reader on the phone"), { code: "not-opened" });
  const look = async (first = "") => { // `first`: a scroll done in the same round trip
    const root = parseUiDump(await adb(`exec-out ${shq(first + LOOK)}`));
    return root ? readScreen(root, query) : { state: "unreadable", products: [] };
  };
  // Nothing waits for the screen to be still, so a list counts once two looks in a row agree
  // (the search field also changes before the list does).
  const names = (s) => s.products.map((p) => `${p.title}\n${p.price}\n${p.ad}`).join("\n\n");
  const settled = async (first, until) => {
    let last = await look(first);
    while (!aborted() && now() < until) {
      if (["blocked", "login", "none"].includes(last.state)) return last;
      await sleep(400);
      const next = await look();
      if (next.state === "results" && last.state === "results" && names(next) === names(last)) return next;
      last = next;
    }
    return { ...last, state: last.state === "results" ? "loading" : last.state };
  };
  await adb(`shell ${shq(`am start -a android.intent.action.VIEW -d ${shq(coupangLink(query))} -p ${COUPANG_PACKAGE}`)}`);
  await sleep(1000);
  let screen = await settled("", t0 + waitMs);
  if (screen.state === "blocked") return { captcha: true };
  if (screen.state === "login") return { login: true };
  if (screen.state === "none") return { results: [] };
  if (screen.state !== "results") throw new Error(`the coupang app showed no product list (${screen.state})`);
  const seen = new Map();
  mergeProducts(seen, screen.products);
  let list = screen.list;
  // A screen may hold nothing new (sponsored products, a banner): give up after three of them.
  for (let i = 0, idle = 0; seen.size < want && i < maxScrolls && idle < 3 && now() - t0 < budgetMs && !aborted(); i++) {
    screen = await settled(`input swipe ${swipeArgs(list)}; sleep 0.5; `, now() + 5000);
    if (screen.state === "blocked") return { captcha: true };
    if (screen.list) list = screen.list;
    idle = mergeProducts(seen, screen.products) ? 0 : idle + 1;
  }
  return { results: [...seen.values()].map(toResult) };
}
