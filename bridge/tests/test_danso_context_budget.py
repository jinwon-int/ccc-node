"""Danso context budget (#3230): memory is sized to the room Danso leaves."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from telegram_bot.core import danso_context_budget as budget
from telegram_bot.core.danso_memory import _rule_reserve
from telegram_bot.core.memory_audience import MemoryAudience
from test_danso_memory import memory_settings  # noqa: F401
from test_danso_runtime import configured, anyio_backend  # noqa: F401
from test_report_style import style_home  # noqa: F401


def _skill(path: Path, front: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(front + "\nbody\n")


def _danso_compact_prompt(home: Path, agents: str, skills: list[tuple[str, Path]]) -> str:
    """Danso c2b0eea src/context.rs, written out independently of the estimator."""
    def xml(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    path = (home / ".pi/agent/AGENTS.md").resolve()
    prompt = f'\n<project_instructions path="{xml(str(path))}">\n{agents}\n</project_instructions>\n'
    prompt += "\n<available_skills>\n"
    for name, location in skills:
        prompt += f"<skill><name>{xml(name)}</name><location>{xml(str(location.resolve()))}</location></skill>\n"
    prompt += "</available_skills>\nRead the skill file before using its instructions.\n"
    prompt += "Skill descriptions omitted to fit the context budget; all names and locations retained.\n"
    return prompt


def test_prefix_mirrors_danso_discovery(tmp_path):
    home = tmp_path / "home"
    agents = "node rules 가나다 & <tags>"
    (home / ".pi/agent").mkdir(parents=True)
    (home / ".pi/agent/AGENTS.md").write_text(agents)
    skills = home / ".pi/agent/skills"
    _skill(skills / "alpha/SKILL.md", "---\nname: alpha\ndescription: first\n---")
    _skill(skills / "beta/SKILL.md", '---\nname: "renamed & co"\ndescription: >-\n  folded\n---')
    _skill(skills / "gamma/SKILL.md", "---\ndescription: name comes from the directory\n---")
    _skill(skills / "hidden/SKILL.md", "---\nname: hidden\ndescription: x\ndisable-model-invocation: true\n---")
    _skill(skills / "nodesc/SKILL.md", "---\nname: nodesc\n---")
    _skill(skills / "empty/SKILL.md", '---\nname: empty\ndescription: ""\n---')
    _skill(skills / "zdup/SKILL.md", "---\nname: alpha\ndescription: duplicate name\n---")
    _skill(skills / "loose.md", "---\nname: loose\ndescription: root md counts here\n---")
    _skill(skills / "alpha/references/notes.md", "# no frontmatter")
    _skill(home / ".agents/skills/delta/SKILL.md", "---\nname: delta\ndescription: second root\n---")
    _skill(home / ".agents/skills/stray.md", "---\nname: stray\ndescription: root md ignored here\n---")
    expected = _danso_compact_prompt(home, agents, [
        ("alpha", skills / "alpha/SKILL.md"),
        ("renamed & co", skills / "beta/SKILL.md"),
        ("gamma", skills / "gamma/SKILL.md"),
        ("loose", skills / "loose.md"),
        ("delta", home / ".agents/skills/delta/SKILL.md"),
    ])
    assert budget.danso_prefix_bytes(home) == len(expected.encode())


def test_budget_is_capped_and_can_run_out(tmp_path):
    home = tmp_path / "home"
    (home / ".pi/agent").mkdir(parents=True)
    (home / ".pi/agent/AGENTS.md").write_text("short")
    assert budget.memory_file_budget(home) == budget.FILE_LIMIT
    (home / ".pi/agent/AGENTS.md").write_text("x" * 60000)
    assert budget.memory_file_budget(home) < budget.MIN_MEMORY_FILE


def test_unreadable_tree_is_unknown(tmp_path):
    home = tmp_path / "home"
    _skill(home / ".pi/agent/skills/big/SKILL.md", "---\ndescription: x\n---\n" + "y" * (256 * 1024))
    assert budget.danso_prefix_bytes(home) is None
    assert budget.memory_file_budget(home) is None


def _audience(settings):
    return MemoryAudience("private", "private-" + "a" * 32, Path(settings.bridge_memory_audience_root))


def _danso_rules(settings, size: int) -> Path:
    path = Path(settings.danso_state_dir) / "home/.pi/agent/AGENTS.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("r" * size)
    return path.parent.parent.parent


@pytest.mark.anyio
async def test_memory_is_sized_to_the_remaining_room(memory_settings, monkeypatch):  # noqa: F811
    from telegram_bot.core.danso_memory import prepare_memory_context
    home = _danso_rules(memory_settings, 40000)
    captured = {}

    async def materialize(path, command, timeout, *, environment):
        captured.update(environment)
        file = Path(environment["CCC_DANSO_BOOTSTRAP_CONTEXT_FILE"])
        file.write_text("memory")
        file.chmod(0o600)
        return True
    monkeypatch.setattr("telegram_bot.core.danso_memory._run_materializer_command", materialize)
    assert await prepare_memory_context(memory_settings, _audience(memory_settings)) is not None
    room = budget.memory_file_budget(home)
    assert budget.MIN_MEMORY_FILE <= room < budget.FILE_LIMIT
    # #3244: the question rule takes its place in the same context file first.
    memory_room = room - _rule_reserve()
    assert captured["CCC_CODEX_AGENTS_BUDGET_BYTES"] == str(memory_room)
    assert int(captured["CCC_CODEX_MEMORY_MAX_BYTES"]) == min(memory_room, 24576)


@pytest.mark.anyio
async def test_roomy_node_keeps_the_previous_limits(memory_settings, monkeypatch):  # noqa: F811
    from telegram_bot.core.danso_memory import prepare_memory_context
    _danso_rules(memory_settings, 100)
    captured = {}

    async def materialize(path, command, timeout, *, environment):
        captured.update(environment)
        file = Path(environment["CCC_DANSO_BOOTSTRAP_CONTEXT_FILE"])
        file.write_text("memory")
        file.chmod(0o600)
        return True
    monkeypatch.setattr("telegram_bot.core.danso_memory._run_materializer_command", materialize)
    await prepare_memory_context(memory_settings, _audience(memory_settings))
    # #3244: a roomy node still gives the question rule its place beside a full-size file.
    assert captured["CCC_CODEX_AGENTS_BUDGET_BYTES"] == str(budget.FILE_LIMIT - _rule_reserve())
    assert captured["CCC_CODEX_MEMORY_MAX_BYTES"] == "24576"


@pytest.mark.anyio
async def test_roomy_node_without_question_rule_keeps_the_previous_limits(memory_settings, monkeypatch):  # noqa: F811
    from telegram_bot.core.danso_memory import prepare_memory_context
    monkeypatch.setenv("CCC_DANSO_QUESTION_RULE", "0")
    _danso_rules(memory_settings, 100)
    captured = {}

    async def materialize(path, command, timeout, *, environment):
        captured.update(environment)
        file = Path(environment["CCC_DANSO_BOOTSTRAP_CONTEXT_FILE"])
        file.write_text("memory")
        file.chmod(0o600)
        return True
    monkeypatch.setattr("telegram_bot.core.danso_memory._run_materializer_command", materialize)
    await prepare_memory_context(memory_settings, _audience(memory_settings))
    assert captured["CCC_CODEX_AGENTS_BUDGET_BYTES"] == "32768"
    assert captured["CCC_CODEX_MEMORY_MAX_BYTES"] == "24576"


@pytest.mark.anyio
async def test_memory_is_omitted_when_no_room_is_left(memory_settings, monkeypatch):  # noqa: F811
    from telegram_bot.core.danso_memory import prepare_memory_context
    _danso_rules(memory_settings, 62000)
    materialize = AsyncMock(return_value=True)
    monkeypatch.setattr("telegram_bot.core.danso_memory._run_materializer_command", materialize)
    assert await prepare_memory_context(memory_settings, _audience(memory_settings)) is None
    materialize.assert_not_called()


@pytest.mark.anyio
async def test_style_falls_back_to_memory_within_the_shared_budget(memory_settings, style_home, tmp_path):  # noqa: F811
    from telegram_bot.core.danso_memory import report_style_context_loader
    settings = memory_settings.model_copy(update={"claude_settings_path": style_home / "settings.json"})
    (style_home / "state/report-style-canary.flag").touch()
    (style_home / "state/report-style-canary.flag").chmod(0o600)
    home = _danso_rules(settings, 50000)
    room = budget.memory_file_budget(home)
    assert 0 < room < budget.FILE_LIMIT
    memory = tmp_path / "memory.md"
    memory.write_text("m" * (room - 100))
    memory.chmod(0o600)
    loader = report_style_context_loader(settings, tmp_path / "context", AsyncMock(return_value=memory))
    assert await loader() == memory
