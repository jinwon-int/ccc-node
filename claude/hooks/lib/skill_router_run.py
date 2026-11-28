#!/usr/bin/env python3
"""Run skill_router.py from its cached bytecode (#2960).

``python3 skill_router.py`` compiles the ~1,200-line source on every call: a
file run as ``__main__`` never uses ``__pycache__``. The UserPromptSubmit hook
runs once per prompt and its output must reach that prompt, so it cannot be
detached; importing the module instead reuses the cached ``.pyc`` (22-28 ms
per prompt on a 4-vCPU VPS). Python puts this file's directory at
``sys.path[0]``, exactly as for ``python3 skill_router.py``. Fail-open like
skill_router.py's own ``__main__`` guard: any error, including a failed
import, exits 0 so a hook never breaks a turn.
"""

import sys

try:
    import skill_router

    raise SystemExit(skill_router.main(sys.argv[1:]))
except SystemExit:
    raise
except Exception:  # noqa: BLE001 - a hook must never break a turn
    raise SystemExit(0)
