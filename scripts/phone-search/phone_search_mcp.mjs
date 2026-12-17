#!/usr/bin/env node
// phone-search MCP (#3206) — a stdio MCP server with one tool, `phone_search`,
// that forwards to a running `phone_search.mjs serve` over HTTP. It holds no
// device logic itself: rate limits, cache and device conditions stay in the
// one service, shared by every session.
//
//   claude mcp add -s user phone-search -- node <checkout>/scripts/phone-search/phone_search_mcp.mjs
//
// Env: PHONE_SEARCH_URL (default http://127.0.0.1:8791), PHONE_SEARCH_TIMEOUT_MS (90000).

import readline from "node:readline";

const BASE = (process.env.PHONE_SEARCH_URL || "http://127.0.0.1:8791").replace(/\/+$/, "");
const TIMEOUT = Number(process.env.PHONE_SEARCH_TIMEOUT_MS || 90000);

const TOOL = {
  name: "phone_search",
  description:
    "Search the web through a fleet Android phone's real Chrome (mobile results page) and return " +
    "[{title, url, snippet}] as JSON. Naver (default) returns direct links; Google links may stay " +
    "Google redirects (url_resolved=false, with the site in `display`). Slow (10-40 s) and rate " +
    "limited per phone: use for Korean/mobile results other search tools miss, not for bulk queries.",
  inputSchema: {
    type: "object",
    properties: {
      query: { type: "string", description: "search words (1-200 chars)" },
      engine: { type: "string", enum: ["naver", "google"], default: "naver" },
      n: { type: "integer", minimum: 1, maximum: 20, default: 10 },
    },
    required: ["query"],
    additionalProperties: false,
  },
};

function reply(id, result) { process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n"); }
function fail(id, code, message) { process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, error: { code, message } }) + "\n"); }

async function callTool(args) {
  const q = new URLSearchParams({ q: String(args?.query ?? ""), engine: String(args?.engine ?? "naver") });
  if (args?.n) q.set("n", String(args.n));
  try {
    const r = await fetch(`${BASE}/search?${q}`, { signal: AbortSignal.timeout(TIMEOUT) });
    const body = await r.text();
    return { content: [{ type: "text", text: body }], isError: !r.ok };
  } catch (e) {
    return { content: [{ type: "text", text: `phone-search service unreachable at ${BASE}: ${e.message}` }], isError: true };
  }
}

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
      serverInfo: { name: "phone-search", version: "0.1.0" },
    });
  }
  if (method === "ping") return reply(id, {});
  if (method === "tools/list") return reply(id, { tools: [TOOL] });
  if (method === "tools/call") {
    if (params?.name !== TOOL.name) return fail(id, -32602, `unknown tool: ${params?.name}`);
    return reply(id, await callTool(params.arguments));
  }
  return fail(id, -32601, `method not found: ${method}`);
});
