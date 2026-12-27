"""YAML-safe single-line SKILL.md frontmatter render/unquote (#2032).

fleet-skills validate.py (fleet-skills#328) parses SKILL.md frontmatter with
PyYAML and rejects unquoted descriptions YAML reads differently, while every
ccc-node reader still parses it line by line. These tests pin that the shared
renderer produces one line both kinds of reader agree on, with and without
PyYAML on the node.
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

from telegram_bot.utils import skill_frontmatter as sf

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO_ROOT / "bridge" / "utils" / "skill_frontmatter.py"

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is optional on nodes and CI
    yaml = None

# The unquoted descriptions that broke fleet-skills #326/#323/#262/#256/#252
# under the #328 gate (abridged), plus the " #" comment-truncation shape.
REAL_FAILURES = [
    "Validate a Cloudflare API token's active status and permission groups. Use when "
    "invalidating cache after content deploys. Triggers: Cloudflare cache purge, purge by URL.",
    "Cluster heterogeneous async task failures across a fleet by duration and error signature. "
    "Use when one rollout fails differently on many nodes. Trigger keywords: fleet-wide failures, "
    "timeout cluster.",
    "Approve a GitHub PR from a second fleet account. Use when relay routing fails with errors "
    "like `ssh: Could not resolve hostname relay` or a missing ssh alias.",
    "Use when unit tests pass but invariants fail on production data. Triggers: production "
    "backup, invariant test, retention.",
    "Use when X: do Y",
    "Use when a PR fixes issue #42 and the changelog must follow",
]

CASES = REAL_FAILURES + [
    "Use when checking a plain description with no YAML hazards at all",
    "- starts with a sequence indicator",
    "? starts with a mapping key indicator",
    "[flow] sequence start",
    "{flow} mapping start",
    "# looks like a comment",
    "& anchor start",
    "* alias start",
    "! tag start",
    "| literal start",
    "> folded start",
    "'single quote start",
    '"double quote start',
    "% directive start",
    "@ reserved start",
    "`backtick` reserved start",
    "ends with a colon:",
    "  leading and trailing spaces  ",
    "yes",
    "No",
    "null",
    "~",
    "3 steps to recover a node",
    "2026-09-28 release notes",
    "1:20 sexagesimal",
    ".inf",
    "=",
    'contains "inner" quotes and a \\ backslash',
    "tab\tinside",
    "control\x07bell and \x1b escape and \x7f del and \x9f c1",
    "bom\ufeffinside and nel\x85 and ls\u2028 and ps\u2029",
    "emoji 😀 and 한국어 설명: 콜론",
    "colon:without space stays plain",
    "hash#without space stays plain",
]


def _yaml_value(raw: str):
    data = yaml.safe_load(f"description: {raw}\n")
    assert isinstance(data, dict) and set(data) == {"description"}
    return data["description"]


@pytest.fixture(params=["with-pyyaml", "without-pyyaml"])
def renderer(request, monkeypatch):
    """The helper as loaded on a node with, and on one without, PyYAML."""
    if request.param == "without-pyyaml":
        monkeypatch.setattr(sf, "_yaml", None)
    elif sf._pyyaml() is None:
        pytest.skip("PyYAML not installed")
    return sf


@pytest.mark.parametrize("value", CASES)
def test_render_is_single_line_and_round_trips(renderer, value):
    rendered = renderer.render_scalar(value)
    expected = renderer.collapse(value)
    assert "\n" not in rendered and "\r" not in rendered
    assert renderer.unquote_scalar(rendered) == expected
    assert renderer.is_yaml_safe(rendered)
    # Idempotent: re-rendering the decoded value yields the same line.
    assert renderer.render_scalar(renderer.unquote_scalar(rendered)) == rendered


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
@pytest.mark.parametrize("pyyaml_during_render", [True, False])
@pytest.mark.parametrize("value", CASES)
def test_rendered_value_is_what_pyyaml_reads(monkeypatch, value, pyyaml_during_render):
    if not pyyaml_during_render:
        monkeypatch.setattr(sf, "_yaml", None)
    rendered = sf.render_scalar(value)
    assert _yaml_value(rendered) == sf.collapse(value)


@pytest.mark.parametrize("value", REAL_FAILURES)
def test_real_failures_are_quoted_and_flagged_unsafe_unquoted(renderer, value):
    assert renderer.needs_quoting(value)
    assert renderer.render_scalar(value).startswith('"')
    assert not renderer.is_yaml_safe(value)


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
def test_real_failures_really_break_pyyaml_unquoted():
    for value in REAL_FAILURES:
        try:
            parsed = _yaml_value(value)
        except yaml.YAMLError:
            continue
        assert parsed != value  # " #" truncation


def test_plain_values_stay_plain(renderer):
    value = "Use when checking a plain description with no YAML hazards at all"
    assert renderer.render_scalar(value) == value
    assert renderer.render_scalar("colon:without space stays plain") == "colon:without space stays plain"


def test_newlines_collapse_to_one_space(renderer):
    assert renderer.render_scalar("first line\n  second line\r\nthird") == "first line second line third"


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ('"Use when X: do Y"', "Use when X: do Y"),
        ('"say \\"hi\\" and C:\\\\path"', 'say "hi" and C:\\path'),
        ('"tab\\tand \\x41 \\u00e9 \\U0001F600 \\/ \\e"', "tab\tand A \u00e9 \U0001F600 / \x1b"),
        ("'it''s single-quoted'", "it's single-quoted"),
        ('"quoted"   # trailing comment', "quoted"),
        ("'quoted' # trailing comment", "quoted"),
        ("plain value # kept verbatim", "plain value # kept verbatim"),
        ('  "padded raw"  ', "padded raw"),
        ('"unterminated', '"unterminated'),
        ('"bad \\q escape"', '"bad \\q escape"'),
        ('"closed" trailing junk', '"closed" trailing junk'),
        ("", ""),
    ],
)
def test_unquote(raw, value):
    assert sf.unquote_scalar(raw) == value


def test_parse_scalar_reports_malformed_quotes():
    assert sf.parse_scalar('"unterminated') == ('"unterminated', False)
    assert sf.parse_scalar('"ok"') == ("ok", True)
    assert not sf.is_yaml_safe('"unterminated')
    assert not sf.is_yaml_safe(">-")
    assert not sf.is_yaml_safe("")


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
@pytest.mark.parametrize(
    "raw",
    ['"Use when X: do Y"', "'it''s single-quoted'", '"a \\x41 \\u00e9"', '"quoted" # comment'],
)
def test_unquote_matches_pyyaml_for_quoted_scalars(raw):
    assert sf.unquote_scalar(raw) == _yaml_value(raw)


SKILL_MD = (
    "---\n"
    "name: demo-skill\n"
    "description: Use when X: do Y and fix issue #42\n"
    "---\n"
    "# Demo\n\nStep one.\nStep two.\n"
)


def test_normalize_skill_md_quotes_only_the_description_line(renderer):
    out = renderer.normalize_skill_md(SKILL_MD)
    lines = out.splitlines()
    assert lines[1] == "name: demo-skill"
    assert lines[2] == 'description: "Use when X: do Y and fix issue #42"'
    assert out.split("---\n", 2)[2] == SKILL_MD.split("---\n", 2)[2]
    assert renderer.normalize_skill_md(out) == out


@pytest.mark.skipif(yaml is None, reason="PyYAML not installed")
def test_normalized_frontmatter_passes_pyyaml_like_fleet_skills():
    out = sf.normalize_skill_md(SKILL_MD)
    lines = out.splitlines()
    end = lines.index("---", 1)
    data = yaml.safe_load("\n".join(lines[1:end]))
    assert data == {"name": "demo-skill", "description": "Use when X: do Y and fix issue #42"}
    # Line-reader view (fleet-skills raw check, ccc-node installers) agrees.
    raw = lines[2].partition(":")[2].strip()
    assert sf.unquote_scalar(raw) == data["description"]


def test_normalize_leaves_block_scalars_crlf_and_missing_frontmatter():
    block = "---\nname: x\ndescription: >-\n  folded text\n---\nbody\n"
    assert sf.normalize_skill_md(block) == block
    crlf = "---\r\nname: x\r\ndescription: a: b\r\n---\r\nbody\r\n"
    assert sf.normalize_skill_md(crlf) == '---\r\nname: x\r\ndescription: "a: b"\r\n---\r\nbody\r\n'
    assert sf.normalize_skill_md("no frontmatter: here\n") == "no frontmatter: here\n"
    body_only = "---\nname: x\ndescription: a: b\nno closing fence\n"
    assert sf.normalize_skill_md(body_only) == body_only


def test_cli_normalize_render_unquote(tmp_path):
    source = tmp_path / "SKILL.md"
    source.write_text(SKILL_MD, encoding="utf-8")
    target = tmp_path / "out.md"
    env = {**os.environ, "PYTHONPATH": ""}
    run = [sys.executable, str(MODULE_PATH)]
    assert subprocess.run([*run, "normalize", str(source), str(target)], env=env).returncode == 0
    assert target.read_text(encoding="utf-8") == sf.normalize_skill_md(SKILL_MD)
    assert source.read_text(encoding="utf-8") == SKILL_MD
    assert subprocess.run([*run, "normalize", str(source)], env=env).returncode == 0
    assert source.read_text(encoding="utf-8") == target.read_text(encoding="utf-8")
    rendered = subprocess.run(
        [*run, "render"], input="Use when X: do Y\n", capture_output=True, text=True, env=env
    )
    assert rendered.stdout == '"Use when X: do Y"'
    decoded = subprocess.run(
        [*run, "unquote"], input='"Use when X: do Y"\n', capture_output=True, text=True, env=env
    )
    assert decoded.stdout == "Use when X: do Y"
    assert subprocess.run([*run, "normalize", str(tmp_path / "missing")], env=env).returncode == 2
    assert subprocess.run([*run, "bogus"], env=env, capture_output=True).returncode == 64


def test_scripts_adapter_reexports_the_canonical_module():
    adapter_path = REPO_ROOT / "scripts" / "ccc_skill_frontmatter.py"
    spec = importlib.util.spec_from_file_location("ccc_skill_frontmatter_adapter_test", adapter_path)
    assert spec is not None and spec.loader is not None
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    public = {
        name
        for name, value in vars(sf).items()
        if inspect.isfunction(value) and value.__module__ == sf.__name__ and not name.startswith("_")
    }
    assert public and public <= set(vars(adapter))
    assert adapter.render_scalar("Use when X: do Y") == sf.render_scalar("Use when X: do Y")
    assert adapter.SKILL_NAME_RE.pattern == sf.SKILL_NAME_RE.pattern
    assert adapter.SKILL_NAME_MAX_LEN == sf.SKILL_NAME_MAX_LEN


def test_bridge_line_readers_decode_quoted_values():
    from telegram_bot.core import skill_command, skill_lookup

    text = (
        "---\n"
        'name: "demo-skill"\n'
        'description: "Use when X: do Y and fix issue #42"\n'
        "---\nbody\n"
    )
    values = skill_lookup._frontmatter(text.replace('"demo-skill"', "demo-skill"))
    assert values is not None
    assert values["description"] == "Use when X: do Y and fix issue #42"
    assert skill_command._frontmatter_name(text) == "demo-skill"
    assert skill_command._frontmatter_name("---\nname: 'demo-skill'\n---\n") == "demo-skill"


# --- #1822: one strict frontmatter contract for install and promotion --------

_STRICT_BODY = "\n# Demo\n\n## Procedure\n1. Step.\n"
_STRICT_OK = (
    "---\nname: demo-skill\n"
    'description: "Use when X: do Y after the rollout finishes"\n---\n' + _STRICT_BODY
)


def test_strict_frontmatter_accepts_the_promotion_shape():
    description, raw = sf.strict_frontmatter_fields(_STRICT_OK, "demo-skill")
    assert description == "Use when X: do Y after the rollout finishes"
    assert raw == '"Use when X: do Y after the rollout finishes"'
    assert sf.strict_frontmatter_fields(_STRICT_OK)[0] == description


@pytest.mark.parametrize(
    "frontmatter",
    [
        # Codex-style nested metadata block: installable before #1822, never promotable.
        "name: demo-skill\ndescription: Use when checking the backup rotation\n"
        "metadata:\n  short-description: backup rotation",
        "name: demo-skill\ndescription: Use when checking the backup rotation\ncompatibility: any",
        "name: demo-skill\n\ndescription: Use when checking the backup rotation",
        "name: demo-skill\n# comment\ndescription: Use when checking the backup rotation",
        "name: demo-skill\nname: demo-skill\ndescription: Use when checking the backup rotation",
        "name: demo-skill\ndescription: too short",
        "name: demo-skill\ndescription: >-",
        "name: demo-skill",
    ],
)
def test_strict_frontmatter_rejects_what_promotion_rejects(frontmatter):
    with pytest.raises(sf.FrontmatterError) as caught:
        sf.strict_frontmatter_fields(f"---\n{frontmatter}\n---\n{_STRICT_BODY}")
    assert caught.value.code == "skill_frontmatter_invalid"


def test_strict_frontmatter_structure_codes():
    padded = _STRICT_OK.replace("---\nname", "--- \nname", 1)
    with pytest.raises(sf.FrontmatterError):
        sf.strict_frontmatter_fields(padded)
    with pytest.raises(sf.FrontmatterError) as caught:
        sf.strict_frontmatter_fields(_STRICT_OK, "other-skill")
    assert caught.value.code == "skill_name_mismatch"
    short_body = "---\nname: demo-skill\ndescription: Use when checking the backup rotation\n---\nx\n"
    with pytest.raises(sf.FrontmatterError):
        sf.strict_frontmatter_fields(short_body)
    unsafe = "---\nname: demo-skill\ndescription: Use when X: do Y after the rollout\n---\n" + _STRICT_BODY
    assert sf.strict_frontmatter_fields(unsafe)[0] == "Use when X: do Y after the rollout"
    with pytest.raises(sf.FrontmatterError) as caught:
        sf.strict_frontmatter_fields(unsafe, require_yaml_safe=True)
    assert caught.value.code == "skill_description_yaml_unsafe"


def test_cli_check(tmp_path):
    env = {**os.environ, "PYTHONPATH": ""}
    run = [sys.executable, str(MODULE_PATH), "check"]
    good = tmp_path / "good.md"
    good.write_text(_STRICT_OK, encoding="utf-8")
    assert subprocess.run([*run, str(good)], env=env).returncode == 0
    bad = tmp_path / "bad.md"
    bad.write_text(_STRICT_OK.replace("---\n\n", "compatibility: any\n---\n\n", 1), encoding="utf-8")
    result = subprocess.run([*run, str(bad)], env=env, capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (1, "skill_frontmatter_invalid\n")
    binary = tmp_path / "binary.md"
    binary.write_bytes(b"---\nname: \xff\n---\n")
    result = subprocess.run([*run, str(binary)], env=env, capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (1, "skill_not_utf8\n")
    assert subprocess.run([*run, str(tmp_path / "missing")], env=env).returncode == 2


def test_character_classes_are_written_as_ascii_escapes():
    """#2744: the printable/line-break classes must stay reviewable in source.

    They used to hold the code points themselves (line/paragraph separators,
    private-use and near-noncharacter range ends), which no diff or terminal
    shows and which a static analyser misread as an overlapping range. The
    ranges are pinned here from integers so a re-encoded literal cannot move
    them silently.
    """
    definitions = [
        line
        for line in MODULE_PATH.read_text(encoding="utf-8").splitlines()
        if line.startswith(("_LINE_BREAK_RE", "_PRINTABLE_RE"))
    ]
    assert len(definitions) == 2
    assert all(line.isascii() for line in definitions)

    printable = (
        [(0x20, 0x7E), (0x85, 0x85), (0xA0, 0xD7FF), (0xE000, 0xFEFE)]
        + [(0xFF00, 0xFFFD), (0x10000, 0x10FFFF)]
    )
    expected = "[" + "".join(
        chr(lo) if lo == hi else f"{chr(lo)}-{chr(hi)}" for lo, hi in printable
    ) + "]"
    assert sf._PRINTABLE_RE.pattern == expected
    # Boundaries: C1 controls, surrogates, the BOM and U+FFFE/U+FFFF stay out.
    for inside in (0x20, 0x7E, 0x85, 0xA0, 0xD7FF, 0xE000, 0xFEFE, 0xFF00, 0xFFFD, 0x10000):
        assert sf._PRINTABLE_RE.fullmatch(chr(inside)), hex(inside)
    for outside in (0x1F, 0x7F, 0x84, 0x9F, 0xFEFF, 0xFFFE, 0xFFFF):
        assert not sf._PRINTABLE_RE.fullmatch(chr(outside)), hex(outside)
    for separator in ("\n", "\r", "\r\n", "\x85", chr(0x2028), chr(0x2029)):
        assert sf._LINE_BREAK_RE.fullmatch(separator), repr(separator)


# --- #3137: one skill-name rule ----------------------------------------------

VALID_SKILL_NAMES = ["a", "0", "a-b", "a1-b2-c3", "a" * 64, "x" * 62 + "-y"]
INVALID_SKILL_NAMES = [
    "", "-", "a" * 65, "x" * 63 + "-y", "a--b", "a-", "-a", "A", "Skill", "a_b",
    "a.b", "a b", "a/b", "..", "a\n", "\na", "\u00e9", "a\x00",
]


@pytest.mark.parametrize("name", VALID_SKILL_NAMES)
def test_skill_name_rule_accepts(name):
    assert sf.is_valid_skill_name(name)
    assert sf.SKILL_NAME_RE.match(name) and sf.SKILL_NAME_RE.fullmatch(name)


@pytest.mark.parametrize("name", INVALID_SKILL_NAMES)
def test_skill_name_rule_rejects(name):
    # match() and fullmatch() agree: a site's choice of either stays exact.
    assert not sf.is_valid_skill_name(name)
    assert sf.SKILL_NAME_RE.match(name) is None
    assert sf.SKILL_NAME_RE.fullmatch(name) is None


@pytest.mark.parametrize("value", [None, 7, b"abc", ["a"], {"name": "a"}])
def test_skill_name_rule_rejects_non_strings(value):
    assert not sf.is_valid_skill_name(value)


def test_skill_name_max_len_is_the_pattern_cap():
    assert sf.SKILL_NAME_MAX_LEN == 64
    assert sf.is_valid_skill_name("a" * sf.SKILL_NAME_MAX_LEN)
    assert not sf.is_valid_skill_name("a" * (sf.SKILL_NAME_MAX_LEN + 1))


def test_bridge_name_checks_share_the_canonical_rule():
    from telegram_bot.core import skill_command, skill_lookup

    assert skill_lookup._NAME_RE is sf.SKILL_NAME_RE
    assert skill_command._SKILL_NAME_RE is sf.SKILL_NAME_RE


def test_pyyaml_is_imported_on_first_render_only():
    """#3137: loading the module for the name rule or the decoder skips PyYAML."""
    code = (
        "import importlib.util, sys\n"
        "available = importlib.util.find_spec('yaml') is not None\n"
        "spec = importlib.util.spec_from_file_location('fm', sys.argv[1])\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "assert 'yaml' not in sys.modules, 'imported at load'\n"
        "assert m.is_valid_skill_name('a-b') and m.unquote_scalar('\"x\"') == 'x'\n"
        "assert 'yaml' not in sys.modules, 'imported by the name rule or the decoder'\n"
        "m.render_scalar('Use when X: do Y')\n"
        "print(available, m._pyyaml() is not None, 'yaml' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(MODULE_PATH)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    available, loaded, in_modules = result.stdout.split()
    # The first render loads PyYAML exactly when this interpreter has it.
    assert available == loaded == in_modules


# --- characters a reader cannot see (#3366) ----------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "a\u200bb", "a\u200cb", "a\u200eb", "a\u202eb", "a\u2060b", "a\u2066b", "\ufeffa",
        "a\u00adb", "a\u3164b", "a\ufe00b", "a\U000e0041b", "a\U000e0100b", "a\x1b[8mb", "a\x08b",
        "a\u200db", "a\u200d\U0001f4bb", "\U0001f469\u200d",
    ],
)
def test_hidden_characters_are_found(text):
    assert sf.HIDDEN_CHAR_RE.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "plain\ttext\r\nnext line\n",
        "\ud55c\uad6d\uc5b4 \u300c\uc778\uc6a9\u300d \u2014 \u2192 \u00b7 \u2026",
        "\u26a0\ufe0f \u2714\ufe0e",
        "\U0001f469\u200d\U0001f4bb",
        "\u2764\ufe0f\u200d\U0001f525",
        "written as an escape: \\u200b",
    ],
)
def test_visible_text_and_composed_emoji_pass(text):
    assert not sf.HIDDEN_CHAR_RE.search(text)
