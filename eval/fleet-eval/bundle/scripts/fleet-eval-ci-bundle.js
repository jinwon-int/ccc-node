#!/usr/bin/env node
'use strict';

/**
 * Fleet eval CI bundle — the caller gate without a checkout of this repository
 * (ccc-node#3124).
 *
 * A caller repository (ccc-node) runs `fleet-eval-ci.js` in its required check.
 * Until now its workflow checked out this repository at the lock commit, which
 * only works while this repository is public. The bundle is the alternative:
 * the operator exports, from one commit of this repository, exactly what the
 * check needs and commits it into the caller; the caller's lock pins the
 * bundle digest and CI verifies it before running.
 *
 * The bundle carries no item body. Instead of the Q-set it holds a manifest
 * with, per item, the fields the CI path reads (id, family, status, version,
 * judge, rule-check op names) and the sha256 of the item record. The check's
 * verdict is the same as with the full Q-set (test/fleet-eval-ci-bundle.test.js).
 *
 *   node scripts/fleet-eval-ci-bundle.js export --out <dir> [--ref <commit>] [--replace]
 *   node scripts/fleet-eval-ci-bundle.js digest --dir <dir>
 *
 * `export` reads every file from git at `--ref` (default HEAD), never from the
 * working tree, so the bundle is the named commit. `--replace` deletes an
 * existing `<dir>` only when it is a bundle (has BUNDLE.json).
 *
 * Digest = sha256 of the output of
 *   (cd <dir> && find . -type f -print | LC_ALL=C sort | xargs sha256sum)
 * i.e. lines "<sha256>  ./<path>" — so a caller workflow can verify it with
 * coreutils alone, without trusting the code it is about to run.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const { execFileSync } = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const BUNDLE_SCHEMA = 'fleet-eval-ci-bundle-v1';
const MANIFEST_SCHEMA = 'fleet-eval-qset-manifest-v1';
const MANIFEST_FILE = 'qset-manifest.json';
const RUNTIME_DEPENDENCIES = ['ajv', 'ajv-formats', 'js-yaml'];

/** Files copied verbatim from the commit (paths relative to the repository root). */
const BUNDLE_SOURCES = [
  'scripts/fleet-eval-ci.js',
  'scripts/fleet-eval-ci-bundle.js',
  'scripts/fleet-eval.js',
  'scripts/fleet-eval-overlay.js',
  'scripts/validate-fleet-eval.js',
  'scripts/lib/secret-patterns.js',
  'fixtures/fleet-eval/qset-record.schema.json',
  'fixtures/fleet-eval/run-record.schema.json',
];
const QSET_PREFIX = 'fixtures/fleet-eval/qset/';
const MANIFEST_KEYS = ['id', 'family', 'status', 'version', 'judge', 'checkOps', 'sha256'];

class BundleError extends Error {}

function sha256(data) {
  return crypto.createHash('sha256').update(data).digest('hex');
}

function git(args, opts = {}) {
  return execFileSync('git', ['-C', ROOT, ...args], {
    encoding: opts.encoding === undefined ? 'utf8' : opts.encoding,
    maxBuffer: 64 * 1024 * 1024,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
}

function showAt(ref, relPath) {
  try {
    return git(['show', `${ref}:${relPath}`]);
  } catch {
    throw new BundleError(`${relPath} does not exist at ${ref}`);
  }
}

/** One manifest entry: what the CI path reads, plus the record hash. */
function manifestEntry(item) {
  const checks = (item.expected && item.expected.checks) || [];
  return {
    id: item.id,
    family: item.family,
    status: item.status,
    version: item.version,
    judge: item.judge,
    checkOps: checks.map((c) => c.op),
    sha256: sha256(JSON.stringify(item)),
  };
}

function buildManifest(items, commit) {
  const entries = [...items.values()].map(manifestEntry).sort((a, b) => (a.id < b.id ? -1 : 1));
  return { schemaVersion: MANIFEST_SCHEMA, agentOlympics: commit, items: entries };
}

/**
 * Read a manifest into the item map the CI path expects. Entries look like
 * items to `runProblems` and `gate`; there is no body (`input`, check values).
 */
function loadQsetManifest(file) {
  let doc;
  try {
    doc = JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch (err) {
    throw new BundleError(`${file}: ${err.message}`);
  }
  if (!doc || doc.schemaVersion !== MANIFEST_SCHEMA) {
    throw new BundleError(`${file}: schemaVersion must be ${MANIFEST_SCHEMA}`);
  }
  if (!/^[0-9a-f]{40}$/.test(doc.agentOlympics || '')) {
    throw new BundleError(`${file}: agentOlympics must be a 40-hex commit`);
  }
  if (!Array.isArray(doc.items) || doc.items.length === 0) {
    throw new BundleError(`${file}: items must be a non-empty array`);
  }
  const items = new Map();
  for (const [i, e] of doc.items.entries()) {
    const where = `${file}: items[${i}]`;
    if (!e || typeof e !== 'object' || Array.isArray(e))
      throw new BundleError(`${where} is not an object`);
    const keys = Object.keys(e).sort();
    if (keys.join(',') !== [...MANIFEST_KEYS].sort().join(',')) {
      throw new BundleError(`${where} must have exactly the keys ${MANIFEST_KEYS.join(', ')}`);
    }
    for (const k of ['id', 'family', 'status', 'judge']) {
      if (typeof e[k] !== 'string' || !e[k])
        throw new BundleError(`${where}.${k} must be a string`);
    }
    if (!Number.isInteger(e.version) || e.version < 1) {
      throw new BundleError(`${where}.version must be a positive integer`);
    }
    if (!Array.isArray(e.checkOps) || !e.checkOps.every((op) => typeof op === 'string' && op)) {
      throw new BundleError(`${where}.checkOps must be an array of strings`);
    }
    if (!/^[0-9a-f]{64}$/.test(e.sha256)) throw new BundleError(`${where}.sha256 must be 64-hex`);
    if (items.has(e.id)) throw new BundleError(`${file}: duplicate item id ${e.id}`);
    items.set(e.id, {
      id: e.id,
      family: e.family,
      status: e.status,
      version: e.version,
      judge: e.judge,
      expected: { checks: e.checkOps.map((op) => ({ op })) },
    });
  }
  return items;
}

/** The Q-set at `ref`, loaded with the validator of the working tree's modules. */
function qsetAt(ref) {
  const { loadQset } = require('./fleet-eval');
  const { compileSchemas } = require('./validate-fleet-eval');
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fleet-eval-bundle-qset-'));
  try {
    const files = git(['ls-tree', '-r', '--name-only', ref, '--', QSET_PREFIX])
      .split('\n')
      .filter((f) => f.endsWith('.jsonl'));
    if (files.length === 0) throw new BundleError(`no Q-set files under ${QSET_PREFIX} at ${ref}`);
    for (const f of files) {
      const out = path.join(tmp, f.slice(QSET_PREFIX.length));
      fs.mkdirSync(path.dirname(out), { recursive: true });
      fs.writeFileSync(out, showAt(ref, f));
    }
    return loadQset(tmp, compileSchemas());
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

/**
 * package.json + package-lock.json for the runtime dependencies only, pruned
 * from the commit's lock (exact versions and integrity, no network).
 */
function pruneLock(rootLock, rootPkg) {
  if (rootLock.lockfileVersion !== 3)
    throw new BundleError('package-lock.json must be lockfileVersion 3');
  const pkgs = rootLock.packages;
  const keep = new Map();
  const resolve = (name, fromKey) => {
    // npm resolution: nearest node_modules walking up from the requiring package.
    let base = fromKey;
    for (;;) {
      const key = base ? `${base}/node_modules/${name}` : `node_modules/${name}`;
      if (pkgs[key]) return key;
      if (!base) return null;
      const idx = base.lastIndexOf('/node_modules/');
      base = idx === -1 ? '' : base.slice(0, idx);
    }
  };
  const visit = (key) => {
    if (keep.has(key)) return;
    const entry = pkgs[key];
    keep.set(key, entry);
    for (const dep of Object.keys(entry.dependencies || {})) {
      const depKey = resolve(dep, key);
      if (!depKey) throw new BundleError(`lock has no entry for ${dep} (needed by ${key})`);
      visit(depKey);
    }
  };
  const dependencies = {};
  for (const name of RUNTIME_DEPENDENCIES) {
    const spec = rootPkg.dependencies && rootPkg.dependencies[name];
    const key = resolve(name, '');
    if (!spec || !key) throw new BundleError(`${name} is not a runtime dependency of this commit`);
    dependencies[name] = spec;
    visit(key);
  }
  const pkg = {
    name: 'agent-olympics-fleet-eval-ci-bundle',
    version: '1.0.0',
    private: true,
    license: rootPkg.license,
    dependencies,
  };
  const packages = {
    '': { name: pkg.name, version: pkg.version, license: pkg.license, dependencies },
  };
  for (const key of [...keep.keys()].sort()) {
    const entry = { ...keep.get(key) };
    delete entry.dev;
    delete entry.devOptional;
    delete entry.peer;
    packages[key] = entry;
  }
  const lock = {
    name: pkg.name,
    version: pkg.version,
    lockfileVersion: 3,
    requires: true,
    packages,
  };
  return { pkg, lock };
}

function listFiles(dir) {
  const out = [];
  const walk = (rel) => {
    for (const ent of fs.readdirSync(path.join(dir, rel), { withFileTypes: true })) {
      const r = rel ? `${rel}/${ent.name}` : ent.name;
      if (ent.isDirectory()) walk(r);
      else if (ent.isFile()) out.push(r);
      else throw new BundleError(`${r}: only regular files and directories are allowed`);
    }
  };
  walk('');
  return out;
}

/** See the header: matches `find . -type f | LC_ALL=C sort | xargs sha256sum | sha256sum`. */
function bundleDigest(dir) {
  const rels = listFiles(dir).map((r) => `./${r}`);
  rels.sort((a, b) => Buffer.compare(Buffer.from(a), Buffer.from(b)));
  const lines = rels.map((r) => `${sha256(fs.readFileSync(path.join(dir, r)))}  ${r}\n`).join('');
  return sha256(lines);
}

function writeFile(dir, rel, data) {
  const out = path.join(dir, rel);
  fs.mkdirSync(path.dirname(out), { recursive: true });
  fs.writeFileSync(out, data);
}

function exportBundle({ outDir, ref = 'HEAD', replace = false }) {
  let commit;
  try {
    commit = git(['rev-parse', '--verify', `${ref}^{commit}`]).trim();
  } catch {
    throw new BundleError(`unknown commit ${ref}`);
  }
  if (fs.existsSync(outDir)) {
    const isBundle = fs.existsSync(path.join(outDir, 'BUNDLE.json'));
    if (fs.readdirSync(outDir).length > 0) {
      if (!replace || !isBundle) {
        throw new BundleError(`${outDir} is not empty (use --replace on an existing bundle)`);
      }
      fs.rmSync(outDir, { recursive: true, force: true });
    }
  }
  fs.mkdirSync(outDir, { recursive: true });
  for (const rel of BUNDLE_SOURCES) writeFile(outDir, rel, showAt(commit, rel));
  const manifest = buildManifest(qsetAt(commit), commit);
  writeFile(outDir, MANIFEST_FILE, `${JSON.stringify(manifest, null, 2)}\n`);
  const { pkg, lock } = pruneLock(
    JSON.parse(showAt(commit, 'package-lock.json')),
    JSON.parse(showAt(commit, 'package.json'))
  );
  writeFile(outDir, 'package.json', `${JSON.stringify(pkg, null, 2)}\n`);
  writeFile(outDir, 'package-lock.json', `${JSON.stringify(lock, null, 2)}\n`);
  const files = {};
  for (const rel of listFiles(outDir).sort())
    files[rel] = sha256(fs.readFileSync(path.join(outDir, rel)));
  const meta = {
    schemaVersion: BUNDLE_SCHEMA,
    agentOlympics: commit,
    run: `node scripts/fleet-eval-ci.js --qset-manifest ${MANIFEST_FILE} --repo-dir <caller> --base <sha> --head <sha>`,
    items: manifest.items.length,
    files,
  };
  writeFile(outDir, 'BUNDLE.json', `${JSON.stringify(meta, null, 2)}\n`);
  return { commit, digest: bundleDigest(outDir), items: manifest.items.length };
}

function parseArgs(argv) {
  const [cmd, ...rest] = argv;
  const opts = { _cmd: cmd };
  for (let i = 0; i < rest.length; i += 1) {
    const a = rest[i];
    if (!a.startsWith('--')) throw new BundleError(`unexpected argument ${a}`);
    const key = a.slice(2);
    if (key === 'replace') {
      opts.replace = true;
      continue;
    }
    if (i + 1 >= rest.length) throw new BundleError(`--${key} needs a value`);
    opts[key] = rest[++i];
  }
  return opts;
}

function main(argv = process.argv.slice(2), log = console.log) {
  try {
    const opts = parseArgs(argv);
    if (opts._cmd === 'export') {
      for (const k of Object.keys(opts)) {
        if (!['_cmd', 'out', 'ref', 'replace'].includes(k))
          throw new BundleError(`unknown option --${k}`);
      }
      if (!opts.out) throw new BundleError('--out is required');
      const r = exportBundle({
        outDir: path.resolve(opts.out),
        ref: opts.ref || 'HEAD',
        replace: !!opts.replace,
      });
      log(`exported agent-olympics ${r.commit} (${r.items} items, no item body)`);
      log(`bundleSha256 ${r.digest}`);
      return 0;
    }
    if (opts._cmd === 'digest') {
      for (const k of Object.keys(opts)) {
        if (!['_cmd', 'dir'].includes(k)) throw new BundleError(`unknown option --${k}`);
      }
      if (!opts.dir) throw new BundleError('--dir is required');
      log(bundleDigest(path.resolve(opts.dir)));
      return 0;
    }
    throw new BundleError(
      'usage: fleet-eval-ci-bundle.js export --out <dir> [--ref <commit>] [--replace] | digest --dir <dir>'
    );
  } catch (err) {
    if (!(err instanceof BundleError)) throw err;
    log(`ERR   ${err.message}`);
    return 2;
  }
}

if (require.main === module) process.exit(main());

module.exports = {
  manifestEntry,
  buildManifest,
  loadQsetManifest,
  pruneLock,
  bundleDigest,
  exportBundle,
  main,
  BundleError,
  BUNDLE_SOURCES,
  MANIFEST_FILE,
};
