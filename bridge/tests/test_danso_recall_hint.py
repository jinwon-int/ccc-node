"""The Danso side of the recall hint (#3131): real installed-script layout, no provider calls."""
import json
import shutil
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import telegram_bot.core.danso_memory as dm
import telegram_bot.core.danso_recall_hint as hint
from telegram_bot.core.answer_format import DANSO_QUESTION_RULE
from telegram_bot.core.danso_runtime import build_danso_runtime
from test_danso_memory import memory_settings, request, route  # noqa: F401
from test_danso_runtime import anyio_backend, configured  # noqa: F401

REPO = Path(__file__).resolve().parents[2]
RECALL = "지난번에 돌리던 색인 어디까지 갔어?"


@pytest.fixture
def node(memory_settings, tmp_path, monkeypatch):  # noqa: F811
    """A node HOME with the real hint script and a live, empty gotgan store."""
    for name in ("CCC_RECALL_HINT", "GOTGAN_DB", "CCC_NUNCHI_GOTGAN_STATUS"):
        monkeypatch.delenv(name, raising=False)
    claude = tmp_path / "node-home" / ".claude"
    (claude / "hooks" / "lib").mkdir(parents=True)
    shutil.copy(REPO / "claude/hooks/lib/recall_hint.py", claude / "hooks/lib/recall_hint.py")
    store = claude.parent / ".nunchi"
    store.mkdir()
    (store / "gotgan.db").touch()
    (store / "gotgan-refresh.status.json").write_text(json.dumps({"state": "ok", "finished_at": time.time()}))
    return memory_settings.model_copy(update={"claude_settings_path": claude / "settings.json"})


def _claude(settings):
    return Path(settings.claude_settings_path).parent


@pytest.mark.anyio
async def test_recall_question_gets_the_gotgan_line_and_other_messages_do_not(node):
    text = await hint.recall_hint(node, RECALL)
    assert text.startswith(hint.HEADING + "🧭")
    assert "gotgan.py search" in text
    assert "--also" in text
    assert await hint.recall_hint(node, "머지 전에 확인해줘") == ""
    assert await hint.recall_hint(node, "[external_event: detached_job terminal=success] 지난번 작업") == ""
    assert await hint.recall_hint(node, "") == ""
    ledger = (_claude(node) / "state/recall-hint/hints.jsonl").read_text()
    assert json.loads(ledger)["session"] == "danso"
    assert "색인" not in ledger  # body-free


@pytest.mark.anyio
async def test_switches_and_missing_script_mean_no_hint_and_no_reserved_room(node, monkeypatch):
    assert hint.hint_reserve(node) == hint.HINT_RESERVE
    off = _claude(node) / "state/recall-hint/off"
    off.parent.mkdir(parents=True)
    off.touch()
    assert (await hint.recall_hint(node, RECALL), hint.hint_reserve(node)) == ("", 0)
    off.unlink()
    monkeypatch.setenv("CCC_RECALL_HINT", "0")
    assert (await hint.recall_hint(node, RECALL), hint.hint_reserve(node)) == ("", 0)
    monkeypatch.delenv("CCC_RECALL_HINT")
    (_claude(node) / "hooks/lib/recall_hint.py").unlink()
    assert (await hint.recall_hint(node, RECALL), hint.hint_reserve(node)) == ("", 0)


@pytest.mark.anyio
@pytest.mark.parametrize("body", [
    "raise SystemExit(1)", "print('not json')", "print('{}')", "print('[]')",
    "import json; print(json.dumps({'hookSpecificOutput': {'additionalContext': 'x' * 4000}}))",
    "import time; time.sleep(30)",
])
async def test_a_broken_or_slow_script_fails_open(node, monkeypatch, body):
    monkeypatch.setattr(hint, "_TIMEOUT_SECONDS", 1.0)
    (_claude(node) / "hooks/lib/recall_hint.py").write_text(body)
    started = time.monotonic()
    assert await hint.recall_hint(node, RECALL) == ""
    assert time.monotonic() - started < 10


@pytest.mark.anyio
async def test_script_gets_no_bridge_secrets_and_the_message_only_on_stdin(node, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "UNRELATED_SECRET")
    seen = tmp_path / "seen.json"
    (_claude(node) / "hooks/lib/recall_hint.py").write_text(
        "import json,os,sys\n"
        f"json.dump({{'env': dict(os.environ), 'argv': sys.argv, 'in': sys.stdin.read()}}, open({str(seen)!r}, 'w'))\n")
    await hint.recall_hint(node, RECALL)
    got = json.loads(seen.read_text())
    assert "UNRELATED_SECRET" not in json.dumps(got)
    assert got["env"]["HOME"] == str(_claude(node).parent)
    assert RECALL not in json.dumps(got["argv"], ensure_ascii=False)
    assert json.loads(got["in"])["prompt"] == RECALL


@pytest.mark.anyio
async def test_hint_keeps_its_place_when_memory_fills_its_budget(node, tmp_path, monkeypatch):
    room = 9000
    monkeypatch.setattr(dm, "_context_room", lambda settings: room)
    budget = dm._memory_budget(node)
    memory = tmp_path / "memory.md"
    memory.write_text("m" * budget)
    memory.chmod(0o600)
    load = dm.report_style_context_loader(node, tmp_path / "context", AsyncMock(return_value=memory))
    body = (await load(RECALL)).read_text()
    assert body.startswith(DANSO_QUESTION_RULE + "\n\n" + hint.HEADING)
    assert body.endswith("m" * budget)
    assert len(body.encode("utf-8")) <= room
    assert hint.HEADING not in (await load("머지 전에 확인해줘")).read_text()


@pytest.mark.anyio
async def test_hint_reaches_the_dispatch_file_for_that_turn_only(node):
    runtime = build_danso_runtime(node)
    session = await runtime.start_or_resume(request(node, route(node)))

    async def dispatch(message):
        events = [e async for e in session.send_turn(message)]
        assert events[-1].kind == "completion", events
        argv = json.loads((Path(node.danso_workspace) / "argv.json").read_text())
        assert argv[-1] == message  # the owner's message itself is unchanged
        return Path(argv[argv.index("--system-context-file") + 1]).read_text()

    first = await dispatch(RECALL)
    assert first.count(hint.HEADING) == 1 and "PRIVATE_SENTINEL" in first
    second = await dispatch("오늘 색인 상태 보여줘")
    assert hint.HEADING not in second and "PRIVATE_SENTINEL" in second
