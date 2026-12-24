"""Recall hint for Danso turns: the Claude prompt hook's one line, without a hook (#3131).

Claude sessions get the hint from ``claude/hooks/recall-hint.sh``
(``UserPromptSubmit``). Danso runs no Claude hooks, so the bridge asks the same
installed script and puts its line into that turn's system-context file. The
cues, the store check, the kill switches and the body-free ledgers therefore
stay in one place (``hooks/lib/recall_hint.py``).

Fail-open: a missing script, a slow or failing run, or unexpected output means
no hint. The prompt goes to the script on stdin, never in argv or a log.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

HEADING = "# Hint for the owner's current message\n"
# Room kept for the hint beside caller memory, which otherwise fills the file (#3230).
HINT_RESERVE = 1024
_TIMEOUT_SECONDS = 3.0
_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "CCC_RECALL_HINT", "GOTGAN_DB", "CCC_NUNCHI_GOTGAN_STATUS")


def _claude_dir(settings: Any) -> Path:
    return Path(settings.claude_settings_path).expanduser().parent


def _script(settings: Any) -> Path | None:
    """The installed hint script, or None when this node has none or has it switched off."""
    if os.environ.get("CCC_RECALL_HINT", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    claude = _claude_dir(settings)
    script = claude / "hooks" / "lib" / "recall_hint.py"
    if not script.is_file() or (claude / "state" / "recall-hint" / "off").exists():
        return None
    return script


def hint_reserve(settings: Any) -> int:
    """Bytes of the caller context file to keep free for a hint."""
    return HINT_RESERVE if _script(settings) is not None else 0


def _run(script: Path, claude: Path, message: str) -> str:
    environment = {key: os.environ[key] for key in _PASSTHROUGH if key in os.environ}
    environment.update(HOME=str(claude.parent), CCC_CLAUDE_DIR=str(claude))
    try:
        done = subprocess.run(
            ["python3", "-I", str(script), "suggest"],
            input=json.dumps({"prompt": message, "session_id": "danso"}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment,
            timeout=_TIMEOUT_SECONDS, check=False)
        if done.returncode != 0 or not done.stdout.strip():
            return ""
        line = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return ""
    if not isinstance(line, str) or not line.strip():
        return ""
    section = HEADING + line.strip()
    return section if len(section.encode("utf-8")) + 2 <= HINT_RESERVE else ""


async def recall_hint(settings: Any, message: str) -> str:
    """The hint section for this turn's context file, or "" when there is nothing to hint."""
    script = _script(settings)
    if script is None or not message.strip():
        return ""
    return await asyncio.to_thread(_run, script, _claude_dir(settings), message)
