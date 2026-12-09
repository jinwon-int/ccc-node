- **deps: cap `pyromark<0.10.7` so Termux nodes can build the bridge
  generation again (#3082).** The 2026-12-07 lock round (#3066) moved
  pyromark 0.10.6 → 0.10.9. Since 0.10.7 its sdist `Cargo.toml` sets
  `[lints.cargo]` groups to deny, and the Termux cargo (1.100.x) rejects the
  manifest (`cargo::manual_readme`), so self-update `prepare` failed with
  `native-wheels_fail` on both Termux nodes and their bridges stayed on the
  previous generation. glibc hosts install the published wheel and were not
  affected. The cap lives in `.github/requirements/bridge-ci.in`, the lock
  pair is regenerated without `--upgrade` (only pyromark moves, back to
  0.10.6), and `test_native_lock_keeps_pyromark_below_the_cargo_lint_floor`
  fails a future lock round that crosses the floor.
