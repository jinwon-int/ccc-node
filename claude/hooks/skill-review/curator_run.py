#!/usr/bin/env python3
"""Run curator.py from its cached bytecode (#2960).

``python3 curator.py`` compiles the ~2,300-line source on every call: a file
run as ``__main__`` never uses ``__pycache__``. Importing it as a module reuses
the cached ``.pyc`` (20-30 ms saved per call on a 4-vCPU VPS). The
PostToolUse(Skill) curator bump runs once per skill invocation, so it goes
through this launcher; arguments and exit status are curator.py's own.
Python puts this file's directory at ``sys.path[0]``, exactly as for
``python3 curator.py``, so the import resolves to the sibling module.
"""

import sys

import curator

raise SystemExit(curator.main(sys.argv[1:]))
