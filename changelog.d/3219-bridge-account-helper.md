- **`scripts/ccc-bridge-account.sh` — which user and HOME the bridge runs as
  (#3219).** A read-only helper for fleet rollouts and checks, using the same
  resolver as `node_status`: `user= uid= home= source= pid=` lines, `--json`,
  or `--field home`, which prints nothing unless the answer came from a
  running bridge (exit 0 resolved · 2 no running bridge, self fallback · 4
  bridges on different accounts). On a peer:
  `ssh <node> python3 - --field home < bridge/core/bridge_account.py`. The
  fleet notes' rollout-account line now names it (+2 bytes; the template plus
  notes stay within the 8,500-byte headroom check).
