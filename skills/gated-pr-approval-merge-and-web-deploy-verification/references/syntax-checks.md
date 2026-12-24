# Choosing a syntax check

Run the check on the exact bytes that will be served, before the swap. `scripts/swap-static-file.sh` chooses a default from the file extension. It runs the check on a copy in a private temp directory, so project files such as `package.json` beside the live file do not influence the result. To override the default, set `CHECK_CMD`; the file path is appended as the last argument.

| File type | Default in script | Notes |
|---|---|---|
| `.js` `.cjs` `.mjs` | `node --check` | Parses the file without running it. `.cjs` and `.mjs` are unambiguous. For a `.js` file that uses `import` or `export` (a browser ES module), some Node releases do not really check it: v22.24.0 exits 0 even for a broken module. The script therefore probes the `.js` default with a broken module first and stops with exit 20 if Node accepts it. For a module, set `CHECK_CMD="bash <skill-dir>/scripts/check-esm-module.sh"`; for a classic script, `CHECK_CMD="node --check"` (see below) |
| `.json` `.webmanifest` | `python3 -I -m json.tool` | `-I` isolates Python from the current directory and environment, so no planted module can load |
| `.svg` `.xml` | `xmllint --noout` | Checks well-formedness only |
| `.html` `.htm` | none | The libxml2 HTML parser flags valid HTML5 elements, so it is not a default. Use the project's HTML validator (for example html-validate), or set `CHECK_CMD=none` after reviewing the diff |
| `.css` | none | Use the project's linter (for example stylelint), or set `CHECK_CMD=none` after reviewing the diff |
| Images, fonts, other binaries | none | Set `CHECK_CMD=none`. Hash verification is the check. Optionally run `file` to confirm the type |

## Verifying the Node default for `.js` ES modules
Module-syntax detection has changed across Node releases (see the Node.js documentation, "Modules: Packages", section on syntax detection). Do not infer the behavior from a version number. A checker is only trusted if it **accepts a valid module and rejects a broken one** — a probe that only shows acceptance cannot tell a real check from one that passes everything. Probe the Node that will actually run the check:

```bash
node --version                      # record in the report
probe=$(mktemp -d)
printf 'export const probe = 1;\n' > "$probe/good.js"
printf 'export const probe = ;\n'  > "$probe/broken.js"
node --check "$probe/good.js"   >/dev/null 2>&1; echo "valid module:  exit $?"   # want 0
node --check "$probe/broken.js" >/dev/null 2>&1; echo "broken module: exit $?"   # want non-zero
rm -rf "$probe"
```

| Valid | Broken | Meaning |
|---|---|---|
| 0 | non-zero | The default checks ES modules saved as `.js`. The script's own probe passes and it uses `node --check` |
| 0 | **0** | **The default is blind to ES modules** (observed on Node v22.24.0). The script stops with exit 20. Set `CHECK_CMD="bash <skill-dir>/scripts/check-esm-module.sh"` for a module |
| non-zero | non-zero | This Node does not detect module syntax in `.js`. A module would fail the default check (exit 20). Use the module checker |

- `scripts/check-esm-module.sh` copies the file to a private `.mjs`, which every Node release parses as a module. Before trusting it on a new host, run the same probe through it: `bash <skill-dir>/scripts/check-esm-module.sh "$probe/broken.js"` must fail. On v22.24.0 and v24.24.0 it rejected the broken module and accepted the valid one. `node --input-type=module --check < FILE` behaves the same but reads stdin, so it cannot be used as `CHECK_CMD` directly.
- Do not use `--experimental-default-type=module`: Node v24.24.0 rejects it as a bad option (exit 9).
- Classic (non-module) `.js` files are checked correctly by `node --check` on every release seen so far. When the script stops for a classic script, set `CHECK_CMD="node --check"` explicitly after confirming the file has no `import` or `export`. Do not run a classic script through the module checker: module strict-mode rules can reject valid classic code.
- The scripts ship without the executable bit; call them through `bash`.

## Rules
- If the checker is not installed on the static-file host, run it in the clone on the same extracted `merged` file. Record that in the report. The sha256 ties the checked bytes to the swapped bytes.
- Never skip a check silently. Every use of `CHECK_CMD=none` needs a reason in the report.
- A failed check leaves the live file untouched. Fix forward through a new PR, or switch to the correct checker; do not hand-edit the live file.
