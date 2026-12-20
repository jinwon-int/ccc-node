"""Contract for the danso skill-candidate backend (#1662).

Mirrors the codex/runtime-CLI backend seam: the same ephemeral tool-free CLI
isolation as the danso distill backend, with the skill-candidate prompt/schema
/parser and ``skill_candidate_*`` failure codes. The packet rides in
--system-context-file (danso has no stdin prompt). Hermetic via a stub
executable.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from telegram_bot.memory.distill_extraction import DistillProvenance
from telegram_bot.memory.distill_types import (
    CodexTranscriptSnapshot,
    TranscriptMessage,
)
from telegram_bot.memory.danso_backend import DansoSkillCandidateBackend
from telegram_bot.memory.skill_candidate_backend import SkillCandidateBackendError

THREAD_HASH = hashlib.sha256(b"thread-1662-danso-skill").hexdigest()

NL = chr(10)


def _snapshot() -> CodexTranscriptSnapshot:
    text = "run the release checklist again"
    return CodexTranscriptSnapshot(
        thread_hash=THREAD_HASH,
        last_turn_id="turn-1",
        messages=(TranscriptMessage("user", text, "2026-07-23T11:00:00Z"),),
        byte_count=len(text.encode("utf-8")),
        truncated=False,
        captured_at="2026-07-23T11:00:00Z",
    )


def _provenance() -> DistillProvenance:
    return DistillProvenance.model_validate(
        {
            "provider": "danso",
            "source_thread_hash": THREAD_HASH,
            "trigger": "checkpoint",
            "distilled_at": "2026-07-23T11:00:05Z",
        }
    )


def _settings(danso: Path) -> SimpleNamespace:
    return SimpleNamespace(
        danso_model="gpt-6-astra",
        danso_cli_path=str(danso),
        danso_auth_mode="chatgpt",
        danso_chatgpt_auth_file="/synthetic/danso-auth.json",
        danso_chatgpt_base_url="",
    )


def _settle_danso_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the inventory builder a resolvable danso skills root (#1659)."""
    skills = tmp_path / "danso-skills"
    skills.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("DANSO_SKILLS_DIR", str(skills))


def _stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> Path:
    executable = tmp_path / "danso-skill-stub"
    capture = tmp_path / "captured-context.md"
    argv_file = tmp_path / "captured-argv.txt"
    body_lines = ["import sys"]
    if fail:
        body_lines.append("sys.exit(3)")
    else:
        skill_md_lines = [
            "---",
            "name: danso-release-check",
            "description: Capture the recurring danso release verification checklist procedure.",
            "---",
            "",
            "# danso-release-check",
            "",
            "## Procedure",
            "1. Step.",
            "2. Verify.",
            "3. Record.",
            "4. Confirm.",
            "5. Done.",
        ]
        body_lines += [
            "ctx = ''",
            "prev = ''",
            "for index, arg in enumerate(argv):",
            "    if prev == '--system-context-file':",
            "        ctx = arg",
            "    prev = arg",
            "open(" + repr(str(capture)) + ", 'w').write(open(ctx).read())",
            "open(" + repr(str(argv_file)) + ", 'w').write(' '.join(argv))",
            "packet = json.loads(open(ctx).read().split('Untrusted transcript JSON:' + chr(10), 1)[1])",
            "skill_md = " + repr(NL.join(skill_md_lines)),
            "json.dump({",
            "    'schema_version': 1,",
            "    'provenance': {",
            "        'provider': packet['provider'],",
            "        'source_thread_hash': packet['source_thread_hash'],",
            "        'trigger': packet['trigger'],",
            "        'distilled_at': '2026-07-23T11:00:05Z',",
            "    },",
            "    'candidates': [{",
            "        'name': 'danso-release-check',",
            "        'summary': 'Capture the recurring danso release verification checklist procedure.',",
            "        'reason': 'The session repeated the same release verification steps.',",
            "        'evidence_excerpt': 'release checklist',",
            "        'skill_md': skill_md,",
            "    }],",
            "}, sys.stdout)",
        ]
    executable.write_text(
        "#!" + sys.executable + NL
        + "import json" + NL
        + "import os" + NL
        + "import sys" + NL
        + "argv = sys.argv[1:]" + NL
        + NL.join(body_lines) + NL,
        encoding="utf-8",
    )
    executable.chmod(0o700)
    # The auth-mode wiring must forward only the selected provider's material.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "synthetic-not-forwarded")
    return executable


def test_extract_returns_valid_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _stub(tmp_path, monkeypatch)
    _settle_danso_env(tmp_path, monkeypatch)
    backend = DansoSkillCandidateBackend(
        _settings(executable),
        temp_root=tmp_path,
        timeout_seconds=10,
    )
    result = asyncio.run(
        backend.extract(snapshot=_snapshot(), provenance=_provenance())
    )
    assert result.candidates[0].name == "danso-release-check"
    assert result.provenance.provider == "danso"
    # The packet traveled via --system-context-file (never argv/stdin) and the
    # auth wiring forwarded only the selected provider's material.
    argv = (tmp_path / "captured-argv.txt").read_text()
    assert "--system-context-file" in argv
    assert "--no-tools" in argv
    assert "synthetic-not-forwarded" not in argv
    captured = (tmp_path / "captured-context.md").read_text()
    assert "Untrusted transcript JSON:" in captured
    assert json.loads(captured.split("Untrusted transcript JSON:" + NL, 1)[1])[
        "provider"
    ] == "danso"


def test_thread_hash_mismatch_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _stub(tmp_path, monkeypatch)
    _settle_danso_env(tmp_path, monkeypatch)
    backend = DansoSkillCandidateBackend(
        _settings(executable),
        temp_root=tmp_path,
        timeout_seconds=10,
    )
    drifted = _provenance().model_copy(update={"source_thread_hash": "b" * 64})
    with pytest.raises(SkillCandidateBackendError) as exc:
        asyncio.run(backend.extract(snapshot=_snapshot(), provenance=drifted))
    assert exc.value.code == "skill_candidate_input_invalid"


def test_nonzero_exit_is_relabeled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _stub(tmp_path, monkeypatch, fail=True)
    _settle_danso_env(tmp_path, monkeypatch)
    backend = DansoSkillCandidateBackend(
        _settings(executable),
        temp_root=tmp_path,
        timeout_seconds=10,
    )
    with pytest.raises(SkillCandidateBackendError) as exc:
        asyncio.run(backend.extract(snapshot=_snapshot(), provenance=_provenance()))
    assert exc.value.code == "skill_candidate_backend_failed"


def _refusing_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, requests: int | None
) -> tuple[Path, Path]:
    """Exit 2 like Danso's local refusal, optionally with its usage lines."""
    executable = tmp_path / "danso-refusing-stub"
    ran = tmp_path / "refusing-stub-ran"
    lines = [
        "#!" + sys.executable,
        "import json, sys",
        "open(" + repr(str(ran)) + ", 'w').write('1')",
        "sys.stderr.write('system context requires an owner-only bounded regular file' + chr(10))",
        "sys.stderr.write('DANSO_ERROR=' + json.dumps({'category': 'configuration', 'exit_code': 2, 'version': 1}) + chr(10))",
    ]
    if requests is not None:
        tokens = 0 if requests == 0 else 10
        usage = {
            "requests": requests,
            "inputTokens": tokens,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalTokens": tokens,
            "costUsd": 0,
            "models": [],
        }
        encoded = json.dumps(usage)
        lines.append("sys.stderr.write('DANSO_USAGE=' + " + repr(encoded) + " + chr(10))")
        lines.append("sys.stderr.write('PIRI_USAGE=' + " + repr(encoded) + " + chr(10))")
    lines.append("sys.exit(2)")
    executable.write_text(NL.join(lines) + NL, encoding="utf-8")
    executable.chmod(0o700)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "synthetic-not-forwarded")
    return executable, ran


@pytest.mark.parametrize("requests", [0, 1, None])
def test_refusal_carries_reported_request_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests: int | None
) -> None:
    # #3232: the request count Danso reports on failure travels with the error;
    # missing usage lines stay unknown (None), never zero.
    executable, ran = _refusing_stub(tmp_path, monkeypatch, requests=requests)
    _settle_danso_env(tmp_path, monkeypatch)
    backend = DansoSkillCandidateBackend(
        _settings(executable),
        temp_root=tmp_path,
        timeout_seconds=10,
    )
    with pytest.raises(SkillCandidateBackendError) as exc:
        asyncio.run(backend.extract(snapshot=_snapshot(), provenance=_provenance()))
    assert ran.exists()
    assert exc.value.exit_status == 2
    assert exc.value.provider_requests == requests


def test_nonzero_exit_without_usage_has_unknown_request_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _stub(tmp_path, monkeypatch, fail=True)
    _settle_danso_env(tmp_path, monkeypatch)
    backend = DansoSkillCandidateBackend(
        _settings(executable),
        temp_root=tmp_path,
        timeout_seconds=10,
    )
    with pytest.raises(SkillCandidateBackendError) as exc:
        asyncio.run(backend.extract(snapshot=_snapshot(), provenance=_provenance()))
    assert exc.value.exit_status == 3
    assert exc.value.provider_requests is None


def test_oversized_context_fails_before_spawning_danso(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #3232: Danso caps one --system-context-file at 32768 bytes and refuses a
    # larger one before any provider request. The backend stops first.
    executable = _stub(tmp_path, monkeypatch)
    _settle_danso_env(tmp_path, monkeypatch)
    text = "x" * 40000
    snapshot = CodexTranscriptSnapshot(
        thread_hash=THREAD_HASH,
        last_turn_id="turn-1",
        messages=(TranscriptMessage("user", text, "2026-07-23T11:00:00Z"),),
        byte_count=len(text.encode("utf-8")),
        truncated=False,
        captured_at="2026-07-23T11:00:00Z",
    )
    backend = DansoSkillCandidateBackend(
        _settings(executable),
        temp_root=tmp_path,
        timeout_seconds=10,
    )
    with pytest.raises(SkillCandidateBackendError) as exc:
        asyncio.run(backend.extract(snapshot=snapshot, provenance=_provenance()))
    assert exc.value.code == "skill_candidate_input_too_large"
    assert exc.value.provider_requests == 0
    assert exc.value.exit_status is None
    assert not (tmp_path / "captured-argv.txt").exists()


def test_inventory_unresolved_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _stub(tmp_path, monkeypatch)
    monkeypatch.delenv("DANSO_SKILLS_DIR", raising=False)
    monkeypatch.delenv("CCC_DANSO_STATE_DIR", raising=False)
    backend = DansoSkillCandidateBackend(
        _settings(executable),
        temp_root=tmp_path,
        timeout_seconds=10,
    )
    with pytest.raises(SkillCandidateBackendError) as exc:
        asyncio.run(backend.extract(snapshot=_snapshot(), provenance=_provenance()))
    assert exc.value.code == "skill_candidate_inventory_failed"
