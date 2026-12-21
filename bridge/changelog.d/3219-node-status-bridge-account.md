- `node_status` judges a node by the bridge process's own user and HOME, not
  the caller's (#3219). Run over ssh as root on a node whose bridge runs as
  another user, it read root's HOME and reported the bridge service as
  `unavailable (process not running)` with `frontends: {}` while the bridge
  process was running. `bridge_process` now reports `user`, `uid`, `home` and
  `home_source` (`process` from `/proc/<pid>/environ`, `passwd` from the uid,
  `self` when no bridge process is readable — the old behavior). `start.sh
  --status` gets the bridge's own `--path` (`service.path`), and the frontend
  list and each frontend's `health.json` are read under the bridge HOME. When
  the bridge runs as another user and `<path>/.telegram_bot/logs` is missing,
  the status probe is skipped (`not probed: …`) instead of creating a
  root-owned directory in that user's HOME. Only `HOME`, `USER`, `LOGNAME`
  and `CCC_FRONTENDS` are read from the bridge environment. The resolver
  (`core/bridge_account.py`, stdlib-only) also runs piped to a peer.
