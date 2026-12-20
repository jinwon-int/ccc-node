// Tests for phone_search_mcp.mjs (#3206): settings, the ssh stdio-forward path and the MCP
// loop. No phone and no real ssh: a fake `ssh` on PATH pipes stdin/stdout to a local HTTP
// server, which is what `ssh -W` does.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  ENGINE_NAMES, TOOL, parseHttpResponse, readSettings, requestThroughCommand, searchTarget, sshForwardArgv,
} from "./phone_search_mcp.mjs";
import { ENGINES } from "./phone_search.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MCP = path.join(HERE, "phone_search_mcp.mjs");

// A stand-in for `ssh [opts] -W host:port -- dest` that behaves like it at both ends: our stdin
// EOF becomes a TCP half-close, the service's EOF closes our stdout, and it exits only once
// stdin has ended. Records its argv.
const FAKE_SSH = `#!/usr/bin/env node
import fs from "node:fs";
import net from "node:net";
const a = process.argv.slice(2);
if (process.env.FAKE_SSH_LOG) fs.appendFileSync(process.env.FAKE_SSH_LOG, JSON.stringify(a) + "\\n");
const w = a[a.indexOf("-W") + 1];
const i = w.lastIndexOf(":");
const s = net.connect({ port: Number(w.slice(i + 1)), host: w.slice(0, i), allowHalfOpen: true });
s.on("error", (e) => { process.stderr.write("channel 0: open failed: " + e.code + "\\nstdio forwarding failed\\n"); process.exit(255); });
process.stdin.on("data", (d) => s.write(d));
process.stdin.on("end", () => { s.end(); setTimeout(() => process.exit(0), 50); });
s.on("data", (d) => fs.writeSync(1, d));
s.on("end", () => fs.closeSync(1));
`;

function fakeSshDir() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ps-mcp-test-"));
  fs.writeFileSync(path.join(dir, "ssh"), FAKE_SSH, { mode: 0o755 });
  return dir;
}

/** A local stand-in for `phone_search.mjs serve`: answers like it (writeHead + end), after `delayMs`. */
async function fakeService(handler, delayMs = 0) {
  const seen = [];
  const server = http.createServer((req, res) => {
    seen.push(req.url);
    const [code, body] = handler(req);
    setTimeout(() => {
      res.writeHead(code, { "content-type": "application/json; charset=utf-8" });
      res.end(JSON.stringify(body));
    }, delayMs);
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { port: server.address().port, seen, close: () => new Promise((r) => server.close(r)) };
}

test("readSettings: local default, ssh mode, and refused values", () => {
  assert.deepEqual(readSettings({}), { base: "http://127.0.0.1:8791", timeoutMs: 90000, ssh: null });
  const s = readSettings({ PHONE_SEARCH_SSH: "search-host" });
  assert.equal(s.ssh, "search-host");
  assert.equal(s.forward, "127.0.0.1:8791");
  assert.equal(readSettings({ PHONE_SEARCH_SSH: "root@search-host", PHONE_SEARCH_URL: "http://127.0.0.1/" }).forward, "127.0.0.1:80");
  for (const bad of ["-oProxyCommand=x", "a b", "host;rm", "-", "ho\nst"]) {
    assert.throws(() => readSettings({ PHONE_SEARCH_SSH: bad }), /bad PHONE_SEARCH_SSH/, bad);
  }
  assert.throws(() => readSettings({ PHONE_SEARCH_SSH: "h", PHONE_SEARCH_URL: "https://127.0.0.1:8791" }), /http:\/\//);
  assert.throws(() => readSettings({ PHONE_SEARCH_TIMEOUT_MS: "abc" }), /TIMEOUT/);
});

test("sshForwardArgv: batch mode, no new master, -W, destination after --", () => {
  const a = sshForwardArgv("search-host", "127.0.0.1:8791");
  assert.deepEqual(a.slice(-4), ["-W", "127.0.0.1:8791", "--", "search-host"]);
  assert.ok(a.includes("BatchMode=yes") && a.includes("ControlMaster=no"));
});

test("tool schema lists the same engines as the service (#3218)", () => {
  assert.deepEqual([...ENGINE_NAMES], [...ENGINES]);
  assert.deepEqual(TOOL.inputSchema.properties.engine.enum, [...ENGINES]);
  assert.equal(TOOL.inputSchema.properties.engine.default, "naver");
  assert.match(TOOL.description, /\(naver_shopping, aliexpress\)/);
  assert.ok(!TOOL.inputSchema.properties.engine.enum.includes("coupang"), "coupang is off (#3256)");
  assert.match(TOOL.description, /no Coupang engine/);
  assert.equal(searchTarget({ query: "보조배터리", engine: "naver_shopping", n: 5 }), "/search?q=%EB%B3%B4%EC%A1%B0%EB%B0%B0%ED%84%B0%EB%A6%AC&engine=naver_shopping&n=5");
});

test("searchTarget encodes the words", () => {
  assert.equal(searchTarget({ query: "날씨 & x=1", n: 3 }), "/search?q=%EB%82%A0%EC%94%A8+%26+x%3D1&engine=naver&n=3");
  assert.equal(searchTarget({ query: "a\r\nHost: evil", engine: "google" }), "/search?q=a%0D%0AHost%3A+evil&engine=google");
});

test("parseHttpResponse: content-length, chunked, connection-close, and broken input", () => {
  const r = parseHttpResponse(Buffer.from('HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}extra'));
  assert.deepEqual([r.status, r.body], [200, "{}"]);
  const c = parseHttpResponse(Buffer.from("HTTP/1.1 503 X\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n"));
  assert.deepEqual([c.status, c.body], [503, "abcde"]);
  assert.equal(parseHttpResponse(Buffer.from("HTTP/1.0 200 OK\r\n\r\n한글")).body, "한글");
  assert.throws(() => parseHttpResponse(Buffer.from("HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{}")), /truncated/);
  assert.throws(() => parseHttpResponse(Buffer.from("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab")), /truncated/);
  assert.throws(() => parseHttpResponse(Buffer.from("SSH-2.0-x\r\n\r\n")), /not an HTTP/);
  assert.throws(() => parseHttpResponse(Buffer.alloc(0)), /empty/);
});

test("requestThroughCommand: one GET through a stdio pipe, status and body kept", async () => {
  const svc = await fakeService((req) => (req.url.startsWith("/search") ? [503, { error: "no device" }] : [200, { ok: true }]));
  const dir = fakeSshDir();
  try {
    const ok = await requestThroughCommand(path.join(dir, "ssh"), ["-W", `127.0.0.1:${svc.port}`, "--", "h"], "/health", 10000);
    assert.deepEqual([ok.status, JSON.parse(ok.body)], [200, { ok: true }]);
    const busy = await requestThroughCommand(path.join(dir, "ssh"), ["-W", `127.0.0.1:${svc.port}`, "--", "h"], "/search?q=x", 10000);
    assert.equal(busy.status, 503);
    assert.deepEqual(svc.seen, ["/health", "/search?q=x"]);
  } finally {
    await svc.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("requestThroughCommand: a slow answer still arrives (stdin stays open until the service ends)", async () => {
  // A phone search takes seconds; ending stdin early half-closes the TCP connection and Node's
  // HTTP server then drops the request unanswered.
  const svc = await fakeService(() => [200, { results: [] }], 700);
  const dir = fakeSshDir();
  try {
    const r = await requestThroughCommand(path.join(dir, "ssh"), ["-W", `127.0.0.1:${svc.port}`, "--", "h"], "/search?q=slow", 10000);
    assert.deepEqual([r.status, JSON.parse(r.body)], [200, { results: [] }]);
  } finally {
    await svc.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("requestThroughCommand: failure text from the command, and the timeout kills it", async () => {
  await assert.rejects(
    requestThroughCommand(process.execPath, ["-e", "process.stderr.write('channel 0: open failed: connect failed\\n'); process.exit(255)"], "/health", 10000),
    /without a response: channel 0: open failed/,
  );
  const t0 = Date.now();
  await assert.rejects(requestThroughCommand(process.execPath, ["-e", "setInterval(() => {}, 1000)"], "/health", 500), /timed out after 500 ms/);
  assert.ok(Date.now() - t0 < 5000);
});

/** Run the MCP server with `env`, send `lines`, collect replies until `want` arrive. */
function runMcp(env, lines, want, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [MCP], { env: { ...process.env, ...env }, stdio: ["pipe", "pipe", "pipe"] });
    let out = "";
    let err = "";
    const timer = setTimeout(() => { child.kill(); reject(new Error(`mcp timeout; stderr=${err}`)); }, timeoutMs);
    child.stdout.on("data", (d) => {
      out += d;
      const msgs = out.split("\n").filter(Boolean);
      if (msgs.length >= want) { clearTimeout(timer); child.stdin.end(); resolve({ msgs: msgs.map((m) => JSON.parse(m)) }); }
    });
    child.stderr.on("data", (d) => { err += d; });
    child.on("close", (code) => { clearTimeout(timer); resolve({ code, err, msgs: out.split("\n").filter(Boolean).map((m) => JSON.parse(m)) }); });
    for (const l of lines) child.stdin.write(JSON.stringify(l) + "\n");
  });
}

test("MCP in ssh mode: tools/call goes through `ssh -W <addr> -- <host>`", async () => {
  const svc = await fakeService(() => [200, { engine: "naver", results: [{ title: "t", url: "https://e.example/", snippet: "s" }] }], 500);
  const dir = fakeSshDir();
  const log = path.join(dir, "argv.log");
  try {
    const { msgs } = await runMcp(
      { PATH: `${dir}:${process.env.PATH}`, PHONE_SEARCH_SSH: "search-host", PHONE_SEARCH_URL: `http://127.0.0.1:${svc.port}`, FAKE_SSH_LOG: log },
      [
        { jsonrpc: "2.0", id: 1, method: "initialize", params: {} },
        { jsonrpc: "2.0", method: "notifications/initialized" },
        { jsonrpc: "2.0", id: 2, method: "tools/call", params: { name: "phone_search", arguments: { query: "서울 날씨", n: 2 } } },
      ],
      2,
    );
    const call = msgs.find((m) => m.id === 2).result;
    assert.equal(call.isError, false);
    assert.equal(JSON.parse(call.content[0].text).results[0].title, "t");
    assert.deepEqual(svc.seen, ["/search?q=%EC%84%9C%EC%9A%B8+%EB%82%A0%EC%94%A8&engine=naver&n=2"]);
    const argv = JSON.parse(fs.readFileSync(log, "utf8").trim());
    assert.deepEqual(argv.slice(-4), ["-W", `127.0.0.1:${svc.port}`, "--", "search-host"]);
  } finally {
    await svc.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("MCP in ssh mode: an unreachable service is a tool error, not a crash", async () => {
  const dir = fakeSshDir();
  // A port nothing listens on: bind, read the port, close.
  const probe = http.createServer();
  await new Promise((r) => probe.listen(0, "127.0.0.1", r));
  const port = probe.address().port;
  await new Promise((r) => probe.close(r));
  try {
    const { msgs } = await runMcp(
      { PATH: `${dir}:${process.env.PATH}`, PHONE_SEARCH_SSH: "search-host", PHONE_SEARCH_URL: `http://127.0.0.1:${port}` },
      [{ jsonrpc: "2.0", id: 7, method: "tools/call", params: { name: "phone_search", arguments: { query: "x" } } }],
      1,
    );
    const r = msgs[0].result;
    assert.equal(r.isError, true);
    assert.match(r.content[0].text, /unreachable through ssh search-host .*open failed/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("MCP refuses to start on a bad PHONE_SEARCH_SSH", async () => {
  const r = await runMcp({ PHONE_SEARCH_SSH: "-oProxyCommand=sh" }, [], 1);
  assert.equal(r.code, 2);
  assert.match(r.err, /bad PHONE_SEARCH_SSH/);
});

test("docs: every `claude mcp add` example puts the server name before -e", () => {
  // `-e` is variadic in the Claude CLI: `-e K=V phone-search --` reads the name as another K=V.
  for (const f of ["README.md", "phone_search_mcp.mjs"]) {
    // Command lines only: `claude mcp add` followed by arguments (prose such as "the `claude mcp add`
    // line" has none).
    const lines = fs.readFileSync(path.join(HERE, f), "utf8").split("\n").filter((l) => /claude mcp add\s+-/.test(l));
    assert.ok(lines.length >= 1, f);
    for (const l of lines) {
      const m = /claude mcp add((?:\s+-s\s+\S+)?)\s+(\S+)/.exec(l);
      assert.ok(m && !m[2].startsWith("-"), `${f}: server name must follow "claude mcp add [-s scope]": ${l.trim()}`);
    }
  }
});
