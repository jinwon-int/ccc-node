#!/usr/bin/env node
// phone-search MCP (#3206) — a stdio MCP server with one tool, `phone_search`,
// that forwards to a running `phone_search.mjs serve` over HTTP. It holds no
// device logic itself: rate limits, cache and device conditions stay in the
// one service, shared by every session.
//
//   claude mcp add -s user phone-search -- node <checkout>/scripts/phone-search/phone_search_mcp.mjs
//
// On another fleet node, reach the one service over ssh instead (no new port, no token):
//
//   claude mcp add -s user phone-search -e PHONE_SEARCH_SSH=<service host> -- node <checkout>/scripts/phone-search/phone_search_mcp.mjs
//
// The server name goes before -e: -e takes several values and would swallow it.
//
// Env:
//   PHONE_SEARCH_URL         service address (default http://127.0.0.1:8791). With PHONE_SEARCH_SSH it is
//                            the address as seen from that host, so the default needs no change.
//   PHONE_SEARCH_SSH         ssh destination of the host running the service. Each call opens
//                            `ssh -W <addr> <host>` (stdio forwarding: no remote command, no local port)
//                            and sends one HTTP/1.0 request through it.
//   PHONE_SEARCH_TIMEOUT_MS  per call (default 90000).

import { spawn } from "node:child_process";
import fs from "node:fs";
import readline from "node:readline";
import { fileURLToPath } from "node:url";

const MAX_RESPONSE_BYTES = 4 * 1024 * 1024;

// Same list as ENGINES in phone_search.mjs (a test keeps them equal). Not imported:
// loading that module would create its ssh cache directory on every node that runs this client.
export const ENGINE_NAMES = Object.freeze(["naver", "google", "naver_shopping", "aliexpress", "coupang"]);

export const TOOL = {
  name: "phone_search",
  description:
    "Search the web through a fleet Android phone's real Chrome (mobile results page) and return " +
    "[{title, url, snippet}] as JSON. Naver (default) returns direct links; Google links may stay " +
    "Google redirects (url_resolved=false, with the site in `display`). Shopping engines " +
    "(naver_shopping, aliexpress, coupang) return products with price (KRW), original_price, " +
    "coupon_price, discount, rating, reviews, sold, sellers and badges where the page shows them; " +
    "sponsored products are left out; aliexpress prices are the logged-out view (may include " +
    "new-customer deals). Slow (10-40 s) and rate limited per phone: use for Korean/mobile results " +
    "and Korean shopping prices other search tools miss, not for bulk queries. coupang reads " +
    "the signed-in Coupang app on one phone and has a small daily limit: use it only when Coupang's own " +
    "price is asked for, never retry a refusal (503), and treat its url as a name search, not a product link.",
  inputSchema: {
    type: "object",
    properties: {
      query: { type: "string", description: "search words (1-200 chars)" },
      engine: {
        type: "string", enum: [...ENGINE_NAMES], default: "naver",
        description: "naver | google: web results. naver_shopping | aliexpress | coupang: product search with prices",
      },
      n: { type: "integer", minimum: 1, maximum: 20, default: 10 },
    },
    required: ["query"],
    additionalProperties: false,
  },
};

/** Validated settings from the environment. Throws on a value this tool cannot use. */
export function readSettings(env = process.env) {
  const base = (env.PHONE_SEARCH_URL || "http://127.0.0.1:8791").replace(/\/+$/, "");
  const timeoutMs = Number(env.PHONE_SEARCH_TIMEOUT_MS || 90000);
  if (!Number.isFinite(timeoutMs) || timeoutMs < 1000) throw new Error(`bad PHONE_SEARCH_TIMEOUT_MS: ${env.PHONE_SEARCH_TIMEOUT_MS}`);
  const ssh = (env.PHONE_SEARCH_SSH || "").trim();
  if (!ssh) return { base, timeoutMs, ssh: null };
  // An ssh destination (alias, host or user@host), never an option.
  if (!/^[A-Za-z0-9_][A-Za-z0-9_.@-]{0,252}$/.test(ssh)) throw new Error(`bad PHONE_SEARCH_SSH: ${ssh}`);
  let url;
  try { url = new URL(base); } catch { throw new Error(`bad PHONE_SEARCH_URL: ${base}`); }
  if (url.protocol !== "http:") throw new Error("PHONE_SEARCH_SSH needs an http:// PHONE_SEARCH_URL");
  return { base, timeoutMs, ssh, forward: `${url.hostname}:${url.port || 80}` };
}

/** ssh argv for one stdio-forwarded connection to the service. */
export function sshForwardArgv(ssh, forward) {
  return [
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
    // Reuse a running master connection if there is one; never start a new one (a master
    // would outlive this call and hold its pipes open).
    "-o", "ControlMaster=no",
    "-W", forward, "--", ssh,
  ];
}

/** Undo `Transfer-Encoding: chunked`. Throws on a truncated body. */
function dechunk(buf) {
  const parts = [];
  let i = 0;
  for (;;) {
    const eol = buf.indexOf("\r\n", i);
    if (eol < 0) throw new Error("truncated chunked body");
    const size = parseInt(buf.subarray(i, eol).toString("latin1").split(";")[0], 16);
    if (!Number.isInteger(size) || size < 0) throw new Error("bad chunk size");
    if (size === 0) return Buffer.concat(parts);
    if (eol + 2 + size > buf.length) throw new Error("truncated chunked body");
    parts.push(buf.subarray(eol + 2, eol + 2 + size));
    i = eol + 2 + size + 2;
  }
}

/** Parse a complete HTTP/1.x response read until the connection closed. */
export function parseHttpResponse(buf) {
  const sep = buf.indexOf("\r\n\r\n");
  if (sep < 0) throw new Error(buf.length ? "incomplete HTTP response" : "empty response");
  const lines = buf.subarray(0, sep).toString("latin1").split("\r\n");
  const m = /^HTTP\/1\.[01] (\d{3})\b/.exec(lines[0]);
  if (!m) throw new Error("not an HTTP response");
  const headers = {};
  for (const line of lines.slice(1)) {
    const c = line.indexOf(":");
    if (c > 0) headers[line.slice(0, c).trim().toLowerCase()] = line.slice(c + 1).trim();
  }
  let body = buf.subarray(sep + 4);
  if (/\bchunked\b/i.test(headers["transfer-encoding"] || "")) {
    body = dechunk(body);
  } else if (headers["content-length"] !== undefined) {
    const len = Number(headers["content-length"]);
    if (!Number.isInteger(len) || len < 0) throw new Error("bad content-length");
    if (body.length < len) throw new Error("truncated body");
    body = body.subarray(0, len);
  }
  return { status: Number(m[1]), headers, body: body.toString("utf8") };
}

/**
 * Send one `GET <target>` through a command whose stdin/stdout is a byte pipe to the
 * service (`ssh -W`), and read the response until the service closes the connection.
 *
 * stdin stays open until then: `ssh -W` passes our EOF on as a TCP half-close, and Node's
 * HTTP server drops a request whose client half-closed before the answer was ready (a phone
 * search takes 10-40 s). `ssh -W` in turn closes our stdout on the service's EOF but exits
 * only after our stdin ends, so stdout EOF is the cue to end stdin.
 */
export function requestThroughCommand(cmd, argv, target, timeoutMs) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, argv, { stdio: ["pipe", "pipe", "pipe"] });
    const chunks = [];
    let size = 0;
    let stderr = "";
    let settled = false;
    const running = () => child.exitCode === null && child.signalCode === null;
    const settle = (err, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (err) {
        if (running()) child.kill("SIGTERM");
        return reject(err);
      }
      // Done: stdin has ended, so ssh exits by itself; stop it only if it lingers.
      if (running()) setTimeout(() => { if (running()) child.kill("SIGTERM"); }, 5000).unref();
      resolve(value);
    };
    const timer = setTimeout(() => settle(new Error(`timed out after ${timeoutMs} ms`)), timeoutMs);
    child.on("error", (e) => settle(e));
    child.stdout.on("data", (d) => {
      size += d.length;
      if (size > MAX_RESPONSE_BYTES) return settle(new Error("response too large"));
      chunks.push(d);
    });
    child.stderr.on("data", (d) => { if (stderr.length < 4000) stderr += d; });
    child.stdin.on("error", () => {}); // EPIPE when the command fails before reading
    child.stdout.on("end", () => {
      child.stdin.end();
      const buf = Buffer.concat(chunks);
      // Nothing came back: wait for the exit, whose stderr says why.
      if (!buf.length) return;
      try { settle(null, parseHttpResponse(buf)); } catch (e) { settle(e); }
    });
    child.on("close", (code, signal) => {
      const why = stderr.trim().split("\n").filter(Boolean).slice(-2).join(" / ").slice(0, 300);
      settle(new Error(`${cmd} ended (${signal || code}) without a response${why ? `: ${why}` : ""}`));
    });
    child.stdin.write(`GET ${target} HTTP/1.0\r\nHost: 127.0.0.1\r\nAccept: application/json\r\nConnection: close\r\n\r\n`);
  });
}

/** Query string for one tool call. */
export function searchTarget(args) {
  const q = new URLSearchParams({ q: String(args?.query ?? ""), engine: String(args?.engine ?? "naver") });
  if (args?.n) q.set("n", String(args.n));
  return `/search?${q}`;
}

async function callTool(settings, args) {
  const target = searchTarget(args);
  if (settings.ssh) {
    try {
      const r = await requestThroughCommand("ssh", sshForwardArgv(settings.ssh, settings.forward), target, settings.timeoutMs);
      return { content: [{ type: "text", text: r.body }], isError: !(r.status >= 200 && r.status < 300) };
    } catch (e) {
      return { content: [{ type: "text", text: `phone-search service unreachable through ssh ${settings.ssh} (${settings.forward}): ${e.message}` }], isError: true };
    }
  }
  try {
    const r = await fetch(`${settings.base}${target}`, { signal: AbortSignal.timeout(settings.timeoutMs) });
    const body = await r.text();
    return { content: [{ type: "text", text: body }], isError: !r.ok };
  } catch (e) {
    return { content: [{ type: "text", text: `phone-search service unreachable at ${settings.base}: ${e.message}` }], isError: true };
  }
}

function reply(id, result) { process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n"); }
function fail(id, code, message) { process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, error: { code, message } }) + "\n"); }

function serve(settings) {
  const rl = readline.createInterface({ input: process.stdin });
  rl.on("line", async (line) => {
    let msg;
    try { msg = JSON.parse(line); } catch { return; }
    const { id, method, params } = msg;
    if (id === undefined || id === null) return; // notifications (e.g. notifications/initialized)
    if (method === "initialize") {
      return reply(id, {
        protocolVersion: params?.protocolVersion || "2025-06-18",
        capabilities: { tools: {} },
        serverInfo: { name: "phone-search", version: "0.4.0" },
      });
    }
    if (method === "ping") return reply(id, {});
    if (method === "tools/list") return reply(id, { tools: [TOOL] });
    if (method === "tools/call") {
      if (params?.name !== TOOL.name) return fail(id, -32602, `unknown tool: ${params?.name}`);
      return reply(id, await callTool(settings, params.arguments));
    }
    return fail(id, -32601, `method not found: ${method}`);
  });
}

/** True when this file is the entry point — also when started through a symlink. */
function isMain() {
  if (!process.argv[1]) return false;
  try { return fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1]); } catch { return false; }
}

if (isMain()) {
  let settings;
  try { settings = readSettings(); } catch (e) {
    process.stderr.write(`phone-search-mcp: ${e.message}\n`);
    process.exit(2);
  }
  serve(settings);
}
