"""Login and secret files an answer only names are never attached (#3309)."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from telegram_bot.core import credential_files
from telegram_bot.core.bot_delivery import BotDeliveryMixin
from telegram_bot.core.frontend.outbound_media import OutboundMediaError, read_deliverable

# Built at run time: no credential-shaped literal in the repository.
GITHUB_TOKEN = "gho_" + "a1B2" * 9
OPAQUE = "9f3c" * 10
JWT = ".".join(["eyJ" + "hbGciOi" * 4, "eyJ" + "zdWIiOi" * 6, "c2ln" * 8])


def _write(root: Path, name: str, content: str | bytes = "x") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path.resolve()


def _reason(path: Path, root: Path) -> str | None:
    try:
        read_deliverable(path, max_bytes=50 * 1024 * 1024, root=root.resolve())
    except OutboundMediaError as error:
        return error.reason
    return None


# -- by place and name: the content says nothing ---------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        ".claude/.credentials.json",
        ".codex/auth.json",
        ".agent/danso-auth.json",
        ".gemini/oauth_creds.json",
        ".config/gh/hosts.yml",
        ".config/gh-other/hosts.yml",
        ".config/gh/hosts-someone.yml",
        ".config/gcloud/adc.json",
        ".docker/config.json",
        ".ssh/notes.txt",
        ".ccc-node/secrets/provider.txt",
        "live/credentials/google.json",
        "client_secret_1234.apps.example.com.json",
        "service-account.json",
        "deploy/service_account_key.json",
        "db_password.txt",
        "cookies.txt",
        "storage_state.json",
        "auth.json.gz",
    ],
)
def test_login_files_are_withheld_by_place_or_name(tmp_path: Path, name: str) -> None:
    assert _reason(_write(tmp_path, name), tmp_path) == "secret"


@pytest.mark.parametrize(
    "name",
    [
        "credential-rotation.md",
        "secret-files-plan.pdf",
        "docs/auth-flow.md",
        "auth-flow-notes.txt",
        "token-usage.csv",
        "output_tokens.json",
        "author.json",
        "authors.yml",
        "gh/report.json",
        ".config/ghostty/theme.txt",
        "secretary-report.txt",
        "artifacts/fleet-matrix.html",
        "chart.png",
        "backup.tar.gz",
    ],
)
def test_reports_about_logins_still_go_out(tmp_path: Path, name: str) -> None:
    assert _reason(_write(tmp_path, name, "plain words, 2026"), tmp_path) is None


def test_a_link_with_a_harmless_name_does_not_hide_the_login_file(tmp_path: Path) -> None:
    _write(tmp_path, ".config/gh/hosts.yml")
    link = tmp_path / "report.txt"
    link.symlink_to(tmp_path / ".config/gh/hosts.yml")
    assert _reason(link.resolve(), tmp_path) == "secret"


def test_a_login_file_is_refused_before_it_is_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(tmp_path, ".codex/auth.json")

    def _no_open(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("opened a login file")

    monkeypatch.setattr("telegram_bot.core.frontend.outbound_media.os.open", _no_open)
    assert _reason(path, tmp_path) == "secret"


# -- by content: the name says nothing -------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        f"github.com:\n    oauth_token: {GITHUB_TOKEN}\n    user: someone\n",
        json.dumps({"tokens": {"access": JWT}}),
        json.dumps({"access_token": "mct_" + OPAQUE}),
        json.dumps({"accessToken": OPAQUE}),
        json.dumps({"engine": {"provider_api_key": OPAQUE}}, indent=2),
        "engines:\n  - name: search\n    api_key: '" + OPAQUE + "'\n",
        "-----BEGIN PRIVATE KEY-----\n" + "QUJD" * 200 + "\n-----END PRIVATE KEY-----\n",
        OPAQUE,
        "\n  " + "Zx9_" * 8 + "\n",
    ],
)
@pytest.mark.parametrize("name", ["out/settings.yml", "out/dump.txt", "out/state.json", "out/report.md"])
def test_text_with_a_credential_is_withheld(tmp_path: Path, name: str, content: str) -> None:
    assert _reason(_write(tmp_path, name, content), tmp_path) == "secret"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "EXIT=0\n",
        "head " + "ab12" * 10 + " merged\n",
        json.dumps({"access_token": None, "password": "", "api_key": "[REDACTED_CREDENTIAL]"}),
        json.dumps({"access_token": {"type": "string"}, "tokens": 128000}),
        json.dumps({"api_key": "your-api-key-here", "password": "${DB_PASSWORD}"}),
        json.dumps({"task": "task-01a06f79-b493-7640-a491-9a1df0c516f1", "sha": "ab12" * 16}),
        "https://example.com/report/2026-12-22/summary\n",
        "비밀번호는 보관함에 있습니다. 토큰 값은 적지 않습니다.\n",
    ],
)
def test_ordinary_text_goes_out(tmp_path: Path, content: str) -> None:
    assert _reason(_write(tmp_path, "out/notes.json", content), tmp_path) is None


@pytest.mark.parametrize("before", [0, 65_536 - 20, 65_536, 65_536 + 20, 200_000])
def test_a_credential_is_found_wherever_the_scan_windows_meet(tmp_path: Path, before: int) -> None:
    text = "a b " * (before // 4) + " " * (before % 4) + GITHUB_TOKEN + " c d" * 30_000
    assert _reason(_write(tmp_path, "run.log", text), tmp_path) == "secret"


def test_a_window_edge_does_not_turn_a_word_into_a_key(tmp_path: Path) -> None:
    # "task-<id>" cut after "ta" would read as an "sk-…" key.
    text = "x" * (65_536 - 3) + " task-" + "ab12" * 8
    assert _reason(_write(tmp_path, "run.log", text), tmp_path) is None


def test_text_too_large_to_check_is_withheld_and_binary_files_are_not_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credential_files, "MAX_SCAN_BYTES", 1000)
    assert _reason(_write(tmp_path, "big.csv", "a,b\n" * 300), tmp_path) == "secret"
    assert _reason(_write(tmp_path, "big.pdf", b"%PDF-1.4\n" + b"a,b\n" * 300), tmp_path) is None
    assert _reason(_write(tmp_path, "photo.png", b"\x89PNG" + GITHUB_TOKEN.encode()), tmp_path) is None


def test_the_scan_stays_linear_on_awkward_text(tmp_path: Path) -> None:
    path = _write(tmp_path, "blob.txt", "-".join(["aB3dE6gH"] * 60_000))
    started = time.monotonic()
    assert _reason(path, tmp_path) is None
    assert time.monotonic() - started < 20


# -- archives --------------------------------------------------------------------------


def _zip(names: list[str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, "x")
    return buffer.getvalue()


def _tar(names: list[str], mode: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:  # type: ignore[call-overload]
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("name", "make"),
    [
        ("backup.zip", _zip),
        ("backup.tar", lambda names: _tar(names, "w")),
        ("backup.tar.gz", lambda names: _tar(names, "w:gz")),
        ("backup.tgz", lambda names: _tar(names, "w:gz")),
        ("backup.tar.xz", lambda names: _tar(names, "w:xz")),
    ],
)
def test_an_archive_is_judged_by_its_member_names(tmp_path: Path, name: str, make) -> None:  # noqa: ANN001
    assert _reason(_write(tmp_path, f"a/{name}", make(["report.md", "data/x.csv"])), tmp_path) is None
    assert _reason(_write(tmp_path, f"b/{name}", make(["report.md", "home/.ssh/id_ed25519"])), tmp_path) == "secret"
    assert _reason(_write(tmp_path, f"c/{name}", make(["conf/auth.json"])), tmp_path) == "secret"


@pytest.mark.parametrize(
    "member", [".env", "app/.env.local", ".git-credentials", "home/.netrc", "tls/server.key", "tls/server.pem", "id_ed25519"]
)
def test_an_archive_with_a_key_or_env_file_is_withheld(tmp_path: Path, member: str) -> None:
    assert _reason(_write(tmp_path, "project.zip", _zip(["src/app.py", member])), tmp_path) == "secret"


def test_an_archive_of_ordinary_source_goes_out(tmp_path: Path) -> None:
    names = [".env.example", "src/env.py", "docs/keys.md", "monkey", "package.json", "tokenizer.json"]
    assert _reason(_write(tmp_path, "project.zip", _zip(names)), tmp_path) is None


def test_an_archive_that_unpacks_too_far_to_check_is_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credential_files, "MAX_UNPACKED_BYTES", 600)
    path = _write(tmp_path, "many.tar.gz", _tar(["a.md", "b.md", "c.md"], "w:gz"))
    assert _reason(path, tmp_path) == "secret"


def test_a_broken_archive_goes_out_as_before(tmp_path: Path) -> None:
    for name in ("broken.zip", "broken.tar.gz", "notes.log.gz"):
        assert _reason(_write(tmp_path, name, b"not an archive"), tmp_path) is None


# -- Telegram: the same rule, also after a tap on "send external files" ----------------


class _TelegramHarness(BotDeliveryMixin):
    _IMAGE_EXTS = {".png"}

    def __init__(self) -> None:
        self.documents: list[str] = []
        self.messages: list[str] = []
        self._app = SimpleNamespace(bot=self)

    def _require_application(self) -> SimpleNamespace:
        return self._app

    async def send_document(self, chat_id: int, document) -> None:  # noqa: ANN001
        self.documents.append(Path(document.name).name)

    async def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append(text)


def test_telegram_withholds_login_files_and_says_how_many() -> None:
    root = Path(tempfile.mkdtemp())
    report = _write(root, "report.md", "done")
    hosts = _write(root, ".config/gh/hosts.yml")
    dump = _write(root, "dump.txt", f"token {GITHUB_TOKEN}")
    bot = _TelegramHarness()
    asyncio.run(bot._send_file_paths(10, [hosts, report, dump]))
    assert bot.documents == ["report.md"]
    assert len(bot.messages) == 1 and "2 file(s) not sent" in bot.messages[0]
    assert "hosts" not in bot.messages[0] and GITHUB_TOKEN not in bot.messages[0]


def test_telegram_says_nothing_when_nothing_is_withheld() -> None:
    bot = _TelegramHarness()
    asyncio.run(bot._send_file_paths(10, [_write(Path(tempfile.mkdtemp()), "report.md", "done")]))
    assert bot.documents == ["report.md"] and bot.messages == []
