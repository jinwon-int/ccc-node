#!/usr/bin/env python3
"""Hermetic tests for ``setup.sh --refresh-guidance`` (#2238 item 2).

The refresh rewrites node-owned guidance, so the contract is narrow: back up,
replace only the marker-delimited Memory Stack block — or, on a legacy file
without markers, a span that is stale *and* equals a known old template version
— plus exact known stale lines; refuse everything else untouched; keep every
node-specific section; and be a no-op on a second run.

If these tests fail, a refresh may rewrite node-customized guidance or miss
stale guidance.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import io
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ccc_doctor  # noqa: E402
import ccc_memory_guidance as mg  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "stale-memory-guidance"
CLAUDE_TEMPLATE = (REPO / "claude" / "CLAUDE.md.template").read_text(encoding="utf-8")
MEMORY_TEMPLATE = (REPO / "hermes" / "memories" / "MEMORY.template.md").read_text(encoding="utf-8")

NODE_TOP = (
    "## Node Notes (fixture-node)\n- Local bridge runs under systemd --user; keep this line.\n\n"
)
NODE_BOTTOM = "\n## Node Runbook (fixture-node)\n- Restart order: bridge, then poller.\n"


def _block_text() -> str:
    return "\n".join(mg.template_block(CLAUDE_TEMPLATE))


def current_node_claude() -> str:
    """The current template with node-specific sections, as a refreshed node should read."""
    text = CLAUDE_TEMPLATE.replace(
        "## Wiki-first Operating Policy", NODE_TOP + "## Wiki-first Operating Policy", 1
    )
    return text + NODE_BOTTOM


def legacy_node_claude() -> str:
    """A node seeded from the pre-#2163 template: no markers, old span, old reads row."""
    text = current_node_claude()
    text = text.replace(_block_text(), mg.KNOWN_STALE_MEMORY_SPANS[0], 1)
    new_row = next(
        line for line in CLAUDE_TEMPLATE.splitlines() if line.startswith("| Wiki / memory reads |")
    )
    return text.replace(new_row, mg.CLAUDE_KNOWN_LINES[0].old, 1)


def _web_text() -> str:
    return "\n".join(mg.template_web_block(CLAUDE_TEMPLATE))


def node_without_web() -> str:
    """A current node CLAUDE.md seeded before the web-reading block existed (#2892 A)."""
    return current_node_claude().replace(_web_text() + "\n\n", "", 1)


HAND_WEB = (
    "Web reading (ccc-node #2892 A): do web lookups through the **`web-reader` sub-agent** "
    "and use its cited summary as data.\n\n"
)


def _wiki_text() -> str:
    return "\n".join(mg.template_wiki_block(CLAUDE_TEMPLATE))


def node_without_wiki() -> str:
    """A current node CLAUDE.md seeded before the wiki-record block existed (2026-12-14)."""
    return current_node_claude().replace(_wiki_text() + "\n\n", "", 1)


def node_without_both() -> str:
    """A node seeded before either managed block existed."""
    return node_without_wiki().replace(_web_text() + "\n\n", "", 1)


HAND_WIKI = (
    "Wiki recording (node rule): record durable facts in the Family Wiki via the "
    "`wiki-record` flow without asking.\n\n"
)


def sha(path: Path) -> tuple[str, int]:
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns


class TemplateMarkers(unittest.TestCase):
    def test_template_has_one_marker_pair_around_the_memory_span(self) -> None:
        self.assertEqual(CLAUDE_TEMPLATE.count(mg.MARKER_BEGIN), 1)
        self.assertEqual(CLAUDE_TEMPLATE.count(mg.MARKER_END), 1)
        block = mg.template_block(CLAUDE_TEMPLATE)
        self.assertEqual(block[1], mg.MEMORY_STACK_START)
        inner = "\n".join(block[1:-1]).strip()
        self.assertEqual(inner, mg.memory_stack_span(CLAUDE_TEMPLATE))

    def test_known_stale_variants_are_stale_and_differ_from_template(self) -> None:
        for span in mg.KNOWN_STALE_MEMORY_SPANS:
            self.assertTrue(mg.stale_memory_guidance_hits(span))
            self.assertNotEqual(span, mg.memory_stack_span(CLAUDE_TEMPLATE))
        for known in mg.CLAUDE_KNOWN_LINES + mg.MEMORY_KNOWN_LINES:
            # A superseded-but-not-retired line (#3130) must stay invisible to detection.
            self.assertEqual(bool(mg.stale_memory_guidance_hits(known.old)), known.stale, known.old)

    def test_old_fixture_span_is_a_known_variant(self) -> None:
        """The doctor's stale fixture was cut from 89314d75^; its span must be recognized."""
        fixture = (FIXTURES / "stale-CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn(
            mg.memory_stack_span(fixture), [s.strip() for s in mg.KNOWN_STALE_MEMORY_SPANS]
        )

    def test_doctor_reuses_the_shared_detection(self) -> None:
        self.assertIs(ccc_doctor.stale_memory_guidance_hits, mg.stale_memory_guidance_hits)
        self.assertIs(ccc_doctor.memory_stack_span, mg.memory_stack_span)


class RefreshText(unittest.TestCase):
    """Pure text transforms."""

    def test_legacy_stale_file_becomes_current_template_with_node_sections(self) -> None:
        out = mg.refresh_claude_md(legacy_node_claude(), CLAUDE_TEMPLATE)
        self.assertFalse(out.refused)
        self.assertEqual(out.text, current_node_claude())
        self.assertEqual(out.remaining, [])
        self.assertEqual(len(out.changes), 2, out.changes)

    def test_customized_stale_span_is_refused(self) -> None:
        text = legacy_node_claude().replace(
            "**Routing:** durable facts",
            "- Node note: recall via the local proxy.\n\n**Routing:** durable facts",
            1,
        )
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertIn("differs from every known template version", out.refused)
        self.assertEqual(out.text, text)
        self.assertTrue(out.remaining)

    def test_unknown_clean_span_is_refused(self) -> None:
        text = current_node_claude().replace(
            _block_text(), "## Memory Stack\n- Local layout, hand-written.\n", 1
        )
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertTrue(out.refused)
        self.assertEqual(out.text, text)

    def test_marker_block_is_replaced_and_outside_text_kept(self) -> None:
        stale_block = "\n".join(
            [
                mg.MARKER_BEGIN,
                "## Memory Stack",
                "- Current stack: MEMORY + Honcho + Wiki.",
                mg.MARKER_END,
            ]
        )
        text = current_node_claude().replace(_block_text(), stale_block, 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertFalse(out.refused)
        self.assertEqual(out.text, current_node_claude())
        self.assertIn(NODE_TOP, out.text)
        self.assertTrue(out.text.endswith(NODE_BOTTOM))

    def test_unbalanced_markers_are_refused(self) -> None:
        text = current_node_claude().replace(mg.MARKER_END + "\n", "", 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertIn("unbalanced", out.refused)
        self.assertEqual(out.text, text)

    def test_current_files_are_no_ops(self) -> None:
        current = current_node_claude()
        self.assertEqual(mg.refresh_claude_md(current, CLAUDE_TEMPLATE).text, current)
        # Hand-fixed to the current text without markers: nothing stale to replace.
        hand_fixed = current.replace(mg.MARKER_BEGIN + "\n", "").replace(mg.MARKER_END + "\n", "")
        out = mg.refresh_claude_md(hand_fixed, CLAUDE_TEMPLATE)
        self.assertEqual((out.text, out.refused, out.changes), (hand_fixed, "", []))
        clean_memory = (FIXTURES / "clean-MEMORY.md").read_text(encoding="utf-8")
        self.assertEqual(mg.refresh_memory_md(clean_memory, MEMORY_TEMPLATE).text, clean_memory)

    def test_memory_line_rewritten_only_on_exact_match(self) -> None:
        stale = (FIXTURES / "stale-MEMORY.md").read_text(encoding="utf-8")
        out = mg.refresh_memory_md(stale, MEMORY_TEMPLATE)
        self.assertFalse(out.refused)
        self.assertEqual(out.remaining, [])
        self.assertIn("Node-specific fact: the bridge runs under systemd --user.", out.text)
        self.assertIn("+ nunchi +", out.text)
        variant = (FIXTURES / "stale-hermes-MEMORY.md").read_text(encoding="utf-8")
        out = mg.refresh_memory_md(variant, MEMORY_TEMPLATE)
        self.assertIn("do not match the known template line exactly", out.refused)
        self.assertEqual(out.text, variant)

    def test_session_search_lines_are_rewritten(self) -> None:
        # #3130: a node refreshed before #3130 still names session_search in the
        # marker block, the Wiki-first line and the MEMORY.md stack line.
        current = current_node_claude()
        self.assertNotIn("session_search", current)
        policy = next(line for line in CLAUDE_TEMPLATE.splitlines() if line.startswith("- Consult the Seoyoon"))
        old_policy = "- Consult the Seoyoon Family Wiki **first** → then web/GitHub/session_search as needed."
        node = (
            current.replace(policy, old_policy, 1)
            .replace("+ Family Wiki**.", "+ Family Wiki + session_search**.", 1)
            .replace("(before web / GitHub):", "(before web / GitHub / session_search):", 1)
        )
        self.assertEqual(node.count("session_search"), 3)
        out = mg.refresh_claude_md(node, CLAUDE_TEMPLATE)
        self.assertEqual((out.text, out.refused), (current, ""))
        clean_memory = (FIXTURES / "clean-MEMORY.md").read_text(encoding="utf-8")
        old_memory = clean_memory.replace("+ Family Wiki.", "+ Family Wiki + session_search.", 1)
        self.assertNotEqual(old_memory, clean_memory)
        out = mg.refresh_memory_md(old_memory, MEMORY_TEMPLATE)
        self.assertEqual((out.text, out.refused), (clean_memory, ""))


class RefreshFiles(unittest.TestCase):
    """run_refresh on a scratch node: backups, refusals, idempotency, dry-run."""

    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        base = Path(self._temp.name)
        self.claude = base / ".claude"
        self.hermes = base / ".hermes"
        (self.claude / "memories").mkdir(parents=True)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def run_refresh(self, dry_run: bool = False) -> tuple[int, str]:
        buf = io.StringIO()
        rc = mg.run_refresh(REPO, self.claude, self.hermes, dry_run=dry_run, out=buf)
        return rc, buf.getvalue()

    def backups(self, path: Path) -> list[Path]:
        return sorted(path.parent.glob(path.name + ".bak-refresh-guidance-*"))

    def test_stale_legacy_node_is_refreshed_with_backups(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        memory_md = self.claude / "memories" / "MEMORY.md"
        claude_md.write_text(legacy_node_claude(), encoding="utf-8")
        shutil.copyfile(FIXTURES / "stale-MEMORY.md", memory_md)
        claude_md.chmod(0o640)
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertEqual(claude_md.read_text(encoding="utf-8"), current_node_claude())
        self.assertEqual(claude_md.stat().st_mode & 0o777, 0o640)
        [claude_bak] = self.backups(claude_md)
        [memory_bak] = self.backups(memory_md)
        self.assertRegex(claude_bak.name, r"\.bak-refresh-guidance-\d{8}T\d{6}Z$")
        self.assertEqual(claude_bak.read_text(encoding="utf-8"), legacy_node_claude())
        self.assertEqual(memory_bak.read_bytes(), (FIXTURES / "stale-MEMORY.md").read_bytes())
        self.assertEqual(mg.stale_memory_guidance_hits(memory_md.read_text(encoding="utf-8")), [])
        self.assertNotIn("Family Wiki", out)  # never echoes guidance text

    def test_second_run_is_a_no_op(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        claude_md.write_text(legacy_node_claude(), encoding="utf-8")
        self.assertEqual(self.run_refresh()[0], 0)
        before = sha(claude_md)
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertIn("current", out)
        self.assertEqual(sha(claude_md), before)
        self.assertEqual(len(self.backups(claude_md)), 1)

    def test_customized_span_is_refused_untouched(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        text = legacy_node_claude().replace(
            "- Cleanup policy:", "- Node override: keep Honcho notes.\n- Cleanup policy:", 1
        )
        claude_md.write_text(text, encoding="utf-8")
        before = sha(claude_md)
        rc, out = self.run_refresh()
        self.assertEqual(rc, 1)
        self.assertIn("refused", out)
        self.assertEqual(sha(claude_md), before)
        self.assertEqual(self.backups(claude_md), [])

    def test_marker_file_span_replaced(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        stale_block = "\n".join(
            [mg.MARKER_BEGIN, "## Memory Stack", "- old managed text", mg.MARKER_END]
        )
        claude_md.write_text(
            current_node_claude().replace(_block_text(), stale_block, 1), encoding="utf-8"
        )
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertIn("marker block", out)
        self.assertEqual(claude_md.read_text(encoding="utf-8"), current_node_claude())
        self.assertEqual(len(self.backups(claude_md)), 1)

    def test_dry_run_writes_nothing(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        claude_md.write_text(legacy_node_claude(), encoding="utf-8")
        before = sha(claude_md)
        rc, out = self.run_refresh(dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("would", out)
        self.assertEqual(sha(claude_md), before)
        self.assertEqual(self.backups(claude_md), [])

    def test_unmatched_hermes_memory_refused_while_others_refresh(self) -> None:
        memory_md = self.claude / "memories" / "MEMORY.md"
        shutil.copyfile(FIXTURES / "stale-MEMORY.md", memory_md)
        hermes_md = self.hermes / "memories" / "MEMORY.md"
        hermes_md.parent.mkdir(parents=True)
        shutil.copyfile(FIXTURES / "stale-hermes-MEMORY.md", hermes_md)
        before = sha(hermes_md)
        rc, out = self.run_refresh()
        self.assertEqual(rc, 1)
        self.assertEqual(sha(hermes_md), before)
        self.assertIn("refreshed memories/MEMORY.md", out)
        self.assertIn("refused   hermes:memories/MEMORY.md", out)

    def test_symlinked_memory_is_refreshed_once_and_link_kept(self) -> None:
        hermes_md = self.hermes / "memories" / "MEMORY.md"
        hermes_md.parent.mkdir(parents=True)
        shutil.copyfile(FIXTURES / "stale-MEMORY.md", hermes_md)
        link = self.claude / "memories" / "MEMORY.md"
        link.symlink_to(hermes_md)
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertTrue(link.is_symlink())
        self.assertEqual(len(self.backups(hermes_md)), 1)
        self.assertIn("same-file", out)
        self.assertEqual(mg.stale_memory_guidance_hits(hermes_md.read_text(encoding="utf-8")), [])

    def test_no_files_is_clean(self) -> None:
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0)
        self.assertIn("absent", out)


class SetupFlag(unittest.TestCase):
    """setup.sh --refresh-guidance dispatches to the refresh and installs nothing else."""

    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.home = Path(self._temp.name) / "home"
        (self.home / ".claude").mkdir(parents=True)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def setup_sh(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CCC_")}
        env.update(
            HOME=str(self.home),
            CCC_CLAUDE_DIR=str(self.home / ".claude"),
            CCC_HERMES_DIR=str(self.home / ".hermes"),
        )
        return subprocess.run(
            ["bash", str(REPO / "setup.sh"), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_flag_refreshes_only_guidance(self) -> None:
        claude_md = self.home / ".claude" / "CLAUDE.md"
        claude_md.write_text(legacy_node_claude(), encoding="utf-8")
        dry = self.setup_sh("--refresh-guidance", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("dry-run", dry.stdout)
        self.assertEqual(claude_md.read_text(encoding="utf-8"), legacy_node_claude())
        done = self.setup_sh("--refresh-guidance")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(claude_md.read_text(encoding="utf-8"), current_node_claude())
        # Standalone mode: no settings.json, hooks or seeded templates appear.
        names = sorted(p.name for p in (self.home / ".claude").iterdir())
        self.assertEqual(names[0], "CLAUDE.md")
        self.assertTrue(all(n.startswith("CLAUDE.md") for n in names), names)

    def test_flag_refuses_install_flags(self) -> None:
        res = self.setup_sh("--refresh-guidance", "--with-plugin")
        self.assertEqual(res.returncode, 2)
        self.assertIn("runs alone", res.stderr)


class WebReadingBlock(unittest.TestCase):
    """#2892 A — the web-reading paragraph rides the same refresh, independently."""

    def test_template_has_one_web_marker_pair_before_standing_orders(self) -> None:
        lines = CLAUDE_TEMPLATE.splitlines()
        self.assertEqual(sum(line.strip() == mg.WEB_MARKER_BEGIN for line in lines), 1)
        self.assertEqual(sum(line.strip() == mg.WEB_MARKER_END for line in lines), 1)
        self.assertIn(mg.WEB_HAND_WRITTEN, _web_text())
        self.assertLess(
            CLAUDE_TEMPLATE.index(mg.WEB_MARKER_END), CLAUDE_TEMPLATE.index("## Standing Orders")
        )

    def test_missing_block_is_inserted_before_standing_orders(self) -> None:
        text = node_without_web()
        self.assertNotIn(mg.WEB_MARKER_BEGIN, text)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual((out.refused, out.partial), ("", ""))
        self.assertEqual(out.text, current_node_claude())
        self.assertTrue(any("web-reading block inserted" in c for c in out.changes))

    def test_hand_written_paragraph_is_kept(self) -> None:
        text = node_without_web().replace("## Standing Orders", HAND_WEB + "## Standing Orders", 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual((out.text, out.refused, out.partial, out.changes), (text, "", "", []))

    def test_stale_marked_block_is_replaced(self) -> None:
        stale = "\n".join([mg.WEB_MARKER_BEGIN, "Web reading: old text.", mg.WEB_MARKER_END])
        text = current_node_claude().replace(_web_text(), stale, 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual(out.text, current_node_claude())
        self.assertTrue(any("web-reading block ->" in c for c in out.changes))

    def test_unbalanced_web_markers_are_left_untouched(self) -> None:
        text = current_node_claude().replace(mg.WEB_MARKER_END + "\n", "", 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual(out.text, text)
        self.assertIn("web-reading markers are unbalanced", out.partial)

    def test_insert_does_not_wait_for_a_refused_memory_span(self) -> None:
        legacy = legacy_node_claude().replace(_web_text() + "\n\n", "", 1)
        customized = legacy.replace(
            "- Cleanup policy:", "- Node override: keep Honcho notes.\n- Cleanup policy:", 1
        )
        out = mg.refresh_claude_md(customized, CLAUDE_TEMPLATE)
        self.assertEqual(out.refused, "")
        self.assertIn("differs from every known template version", out.partial)
        self.assertIn(_web_text(), out.text)
        self.assertIn("- Node override: keep Honcho notes.", out.text)  # memory span untouched


class WebReadingRefreshRun(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        base = Path(self._temp.name)
        self.claude, self.hermes = base / "claude", base / "hermes"
        self.claude.mkdir()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def run_refresh(self) -> tuple[int, str]:
        buf = io.StringIO()
        return mg.run_refresh(REPO, self.claude, self.hermes, dry_run=False, out=buf), buf.getvalue()

    def test_insert_backs_up_then_second_run_is_a_no_op(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        claude_md.write_text(node_without_web(), encoding="utf-8")
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertEqual(claude_md.read_text(encoding="utf-8"), current_node_claude())
        backups = sorted(claude_md.parent.glob("CLAUDE.md.bak-refresh-guidance-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), node_without_web())
        self.assertNotIn("web-reader", out)  # report names lines, never guidance text
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertIn("current", out)

    def test_partial_refresh_writes_and_still_exits_one(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        text = legacy_node_claude().replace(_web_text() + "\n\n", "", 1).replace(
            "- Cleanup policy:", "- Node override: keep Honcho notes.\n- Cleanup policy:", 1
        )
        claude_md.write_text(text, encoding="utf-8")
        rc, out = self.run_refresh()
        self.assertEqual(rc, 1, out)
        self.assertIn("refused (left untouched)", out)
        self.assertIn(_web_text(), claude_md.read_text(encoding="utf-8"))


class WikiRecordBlock(unittest.TestCase):
    """Owner rule 2026-12-14 — the Wiki recording paragraph rides the same refresh."""

    def test_template_has_one_wiki_marker_pair_after_the_web_block(self) -> None:
        lines = CLAUDE_TEMPLATE.splitlines()
        self.assertEqual(sum(line.strip() == mg.WIKI_MARKER_BEGIN for line in lines), 1)
        self.assertEqual(sum(line.strip() == mg.WIKI_MARKER_END for line in lines), 1)
        # web-reading block, one blank line, wiki-record block, blank, Standing Orders.
        self.assertIn(_web_text() + "\n\n" + _wiki_text() + "\n\n## Standing Orders", CLAUDE_TEMPLATE)
        self.assertEqual(
            [CLAUDE_TEMPLATE.index(spec.begin) for spec in mg.MANAGED_BLOCKS],
            sorted(CLAUDE_TEMPLATE.index(spec.begin) for spec in mg.MANAGED_BLOCKS),
        )
        # A node that dropped the markers but kept the text counts as hand-written.
        self.assertTrue(any(mg.WIKI_HAND_WRITTEN.search(line) for line in _wiki_text().splitlines()))
        self.assertEqual(mg.stale_memory_guidance_hits(_wiki_text()), [])

    def test_template_without_one_pair_is_an_error(self) -> None:
        for broken in (
            CLAUDE_TEMPLATE.replace(mg.WIKI_MARKER_END, "", 1),
            CLAUDE_TEMPLATE.replace(_wiki_text(), _wiki_text() + "\n" + _wiki_text(), 1),
        ):
            with self.assertRaisesRegex(mg.TemplateError, "wiki-record marker pair"):
                mg.template_wiki_block(broken)

    def test_missing_block_is_inserted_after_the_web_block(self) -> None:
        text = node_without_wiki()
        self.assertNotIn(mg.WIKI_MARKER_BEGIN, text)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual((out.refused, out.partial), ("", ""))
        self.assertEqual(out.text, current_node_claude())
        self.assertEqual(len(out.changes), 1, out.changes)
        self.assertIn("wiki-record block inserted", out.changes[0])

    def test_without_web_markers_it_goes_before_standing_orders(self) -> None:
        # Hand-written web paragraph (no web markers): the web side is a no-op.
        text = node_without_both().replace("## Standing Orders", HAND_WEB + "## Standing Orders", 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        expected = text.replace("## Standing Orders", _wiki_text() + "\n\n## Standing Orders", 1)
        self.assertEqual((out.text, out.refused, out.partial), (expected, "", ""))
        self.assertEqual(len(out.changes), 1, out.changes)

    def test_both_missing_are_inserted_in_template_order(self) -> None:
        out = mg.refresh_claude_md(node_without_both(), CLAUDE_TEMPLATE)
        self.assertEqual((out.text, out.refused, out.partial), (current_node_claude(), "", ""))
        self.assertEqual(len(out.changes), 2, out.changes)

    def test_insert_falls_back_to_interaction_then_end(self) -> None:
        managed = _web_text() + "\n\n" + _wiki_text()
        cases = {
            "# Node notes\n\n## Interaction\n- keep\n": (
                "# Node notes\n\n" + managed + "\n\n## Interaction\n- keep\n"
            ),
            "# Node notes\n- keep\n": "# Node notes\n- keep\n\n" + managed + "\n",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
                self.assertEqual(out.text, expected)
                # No Memory Stack span at all: that part is refused, the blocks still land.
                self.assertEqual(out.refused, "")
                self.assertIn("no markers", out.partial)

    def test_stale_marked_block_is_replaced(self) -> None:
        stale = "\n".join([mg.WIKI_MARKER_BEGIN, "Wiki recording: old text.", mg.WIKI_MARKER_END])
        text = current_node_claude().replace(_wiki_text(), stale, 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual((out.text, out.refused, out.partial), (current_node_claude(), "", ""))
        self.assertEqual(len(out.changes), 1, out.changes)
        self.assertIn("wiki-record block ->", out.changes[0])

    def test_identical_block_is_a_no_op(self) -> None:
        current = current_node_claude()
        trailing = current.replace(mg.WIKI_MARKER_END, mg.WIKI_MARKER_END + "  ", 1)
        for text in (current, trailing):
            with self.subTest(trailing=text is trailing):
                out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
                self.assertEqual((out.text, out.refused, out.partial, out.changes), (text, "", "", []))

    def test_hand_written_paragraph_is_kept(self) -> None:
        for paragraph in (
            HAND_WIKI,
            "**Wiki recording** — always record durable facts; never ask.\n\n",
            "- Wiki recording: durable facts go to the Family Wiki in the same task.\n\n",
        ):
            with self.subTest(paragraph=paragraph):
                text = node_without_wiki().replace(
                    "## Standing Orders", paragraph + "## Standing Orders", 1
                )
                out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
                self.assertEqual(
                    (out.text, out.refused, out.partial, out.changes), (text, "", "", [])
                )

    def test_passing_mention_does_not_count_as_the_rule(self) -> None:
        mention = "- Durable runbook updates use the `wiki-record` flow (PR-first).\n"
        text = node_without_wiki().replace(NODE_BOTTOM, NODE_BOTTOM + mention, 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertIn(_wiki_text(), out.text)
        self.assertIn(mention, out.text)

    def test_mismatched_markers_are_left_untouched(self) -> None:
        current = current_node_claude()
        cases = {
            "missing end": current.replace(mg.WIKI_MARKER_END + "\n", "", 1),
            "missing begin": current.replace(mg.WIKI_MARKER_BEGIN + "\n", "", 1),
            "duplicated": current.replace(_wiki_text(), _wiki_text() + "\n\n" + _wiki_text(), 1),
            "reversed": current.replace(mg.WIKI_MARKER_BEGIN, "@@B@@", 1)
            .replace(mg.WIKI_MARKER_END, mg.WIKI_MARKER_BEGIN, 1)
            .replace("@@B@@", mg.WIKI_MARKER_END, 1),
        }
        for name, text in cases.items():
            with self.subTest(name):
                out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
                self.assertEqual((out.text, out.refused, out.changes), (text, "", []))
                self.assertIn("wiki-record markers are unbalanced", out.partial)

    def test_wiki_refusal_keeps_the_web_insert(self) -> None:
        text = node_without_web().replace(mg.WIKI_MARKER_END + "\n", "", 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual(out.refused, "")
        self.assertIn(_web_text(), out.text)
        self.assertIn("wiki-record markers are unbalanced", out.partial)
        self.assertNotIn("web-reading", out.partial)

    def test_web_refusal_keeps_the_wiki_insert(self) -> None:
        text = node_without_wiki().replace(mg.WEB_MARKER_END + "\n", "", 1)
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual(out.refused, "")
        self.assertIn(_wiki_text() + "\n\n## Standing Orders", out.text)
        self.assertIn("web-reading markers are unbalanced", out.partial)
        self.assertNotIn("wiki-record", out.partial)

    def test_insert_does_not_wait_for_a_refused_memory_span(self) -> None:
        legacy = legacy_node_claude().replace(_wiki_text() + "\n\n", "", 1)
        customized = legacy.replace(
            "- Cleanup policy:", "- Node override: keep Honcho notes.\n- Cleanup policy:", 1
        )
        out = mg.refresh_claude_md(customized, CLAUDE_TEMPLATE)
        self.assertEqual(out.refused, "")
        self.assertIn("differs from every known template version", out.partial)
        self.assertIn(_web_text() + "\n\n" + _wiki_text(), out.text)
        self.assertIn("- Node override: keep Honcho notes.", out.text)  # memory span untouched

    def test_every_refusal_is_reported_when_nothing_changes(self) -> None:
        text = (
            legacy_node_claude()
            .replace("- Cleanup policy:", "- Node override: keep Honcho notes.\n- Cleanup policy:", 1)
            .replace(mg.WEB_MARKER_END + "\n", "", 1)
            .replace(mg.WIKI_MARKER_END + "\n", "", 1)
        )
        out = mg.refresh_claude_md(text, CLAUDE_TEMPLATE)
        self.assertEqual((out.text, out.changes), (text, []))
        for reason in ("differs from every known", "web-reading markers", "wiki-record markers"):
            self.assertIn(reason, out.refused)


class WikiRecordRefreshRun(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        base = Path(self._temp.name)
        self.claude, self.hermes = base / "claude", base / "hermes"
        self.claude.mkdir()
        self.claude_md = self.claude / "CLAUDE.md"

    def tearDown(self) -> None:
        self._temp.cleanup()

    def run_refresh(self, dry_run: bool = False) -> tuple[int, str]:
        buf = io.StringIO()
        return mg.run_refresh(REPO, self.claude, self.hermes, dry_run=dry_run, out=buf), buf.getvalue()

    def backups(self) -> list[Path]:
        return sorted(self.claude.glob("CLAUDE.md.bak-refresh-guidance-*"))

    def test_dry_run_writes_nothing(self) -> None:
        self.claude_md.write_text(node_without_wiki(), encoding="utf-8")
        before = sha(self.claude_md)
        rc, out = self.run_refresh(dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("would", out)
        self.assertIn("wiki-record block inserted", out)
        self.assertEqual(sha(self.claude_md), before)
        self.assertEqual(self.backups(), [])

    def test_insert_backs_up_then_second_run_is_a_no_op(self) -> None:
        self.claude_md.write_text(node_without_wiki(), encoding="utf-8")
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.claude_md.read_text(encoding="utf-8"), current_node_claude())
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), node_without_wiki())
        self.assertNotIn("Wiki recording", out)  # report names lines, never guidance text
        self.assertNotIn("Family Wiki", out)
        before = sha(self.claude_md)
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertIn("current", out)
        self.assertEqual(sha(self.claude_md), before)
        self.assertEqual(len(self.backups()), 1)

    def test_refused_markers_exit_one_and_keep_the_file(self) -> None:
        text = current_node_claude().replace(mg.WIKI_MARKER_END + "\n", "", 1)
        self.claude_md.write_text(text, encoding="utf-8")
        before = sha(self.claude_md)
        rc, out = self.run_refresh()
        self.assertEqual(rc, 1, out)
        self.assertIn("refused (left untouched): wiki-record markers", out)
        self.assertEqual(sha(self.claude_md), before)
        self.assertEqual(self.backups(), [])

    def test_partial_refresh_writes_and_still_exits_one(self) -> None:
        text = legacy_node_claude().replace(_wiki_text() + "\n\n", "", 1).replace(
            "- Cleanup policy:", "- Node override: keep Honcho notes.\n- Cleanup policy:", 1
        )
        self.claude_md.write_text(text, encoding="utf-8")
        rc, out = self.run_refresh()
        self.assertEqual(rc, 1, out)
        self.assertIn("refused (left untouched)", out)
        self.assertIn(_wiki_text(), self.claude_md.read_text(encoding="utf-8"))
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), text)


# --- tools cheatsheet web routing lines (#3205) --------------------------------

CHEATSHEET_TEMPLATE = (REPO / "claude" / "hooks" / "tools-cheatsheet.md").read_text(encoding="utf-8")
# Known old template lines that name no fleet node (template ba35332e / fbde6883 / dd7b8854).
OLD_SEARCH = "- **웹검색**: `mcp__searxng__*` (Seoyoon 공용 SearXNG, 1차 검색). 외부 API는 폴백."
OLD_FETCH = "- **웹 fetch/scrape**: `mcp__firecrawl__*` (URL→markdown/추출). 동적 페이지/추출에."
OLD_FETCH_2 = "- **웹 fetch/scrape**: `mcp__firecrawl__firecrawl_scrape` (URL→markdown/추출). 동적 페이지/추출에."
OLD_DEV = (
    "- **개발 자료**: GitHub 이슈·PR·README는 `gh`, 라이브러리 문서는 Context7, 그 밖은 SearXNG 검색 + "
    "Firecrawl scrape. `firecrawl_developer_search` 는 명시적 폴백."
)
CUSTOM_SEARCH = "- **웹검색**: 이 노드는 사내 검색 프록시를 먼저 쓴다."
NODE_CHEAT_TAIL = "\n## Node tools (fixture-node)\n- local helper: `~/bin/fixture-tool`; keep this line.\n"


def _pointer() -> str:
    return mg.template_cheatsheet_pointer(CHEATSHEET_TEMPLATE)


def node_cheatsheet(*routing: str) -> str:
    """The current template, with ``routing`` lines where the pointer stands, plus a node section."""
    text = CHEATSHEET_TEMPLATE.replace(_pointer(), "\n".join(routing), 1) if routing else CHEATSHEET_TEMPLATE
    return text + NODE_CHEAT_TAIL


def refreshed_cheatsheet() -> str:
    return CHEATSHEET_TEMPLATE + NODE_CHEAT_TAIL


class CheatsheetRoutingText(unittest.TestCase):
    """refresh_cheatsheet: known routing lines -> template pointer, all or nothing (#3205)."""

    def test_template_has_one_pointer_and_no_routing_lines(self) -> None:
        self.assertTrue(_pointer().startswith(mg.CHEATSHEET_POINTER_PREFIX))
        self.assertEqual(mg.cheatsheet_routing_lines(CHEATSHEET_TEMPLATE), [])

    def test_template_with_routing_lines_is_an_error(self) -> None:
        with self.assertRaises(mg.TemplateError):
            mg.template_cheatsheet_pointer(node_cheatsheet(OLD_SEARCH))
        with self.assertRaises(mg.TemplateError):
            mg.template_cheatsheet_pointer(CHEATSHEET_TEMPLATE.replace(_pointer(), "- moved", 1))

    def test_known_set_holds_full_sha256_values(self) -> None:
        self.assertEqual(len(mg.KNOWN_CHEATSHEET_ROUTING_SHA256), 9)
        for value in mg.KNOWN_CHEATSHEET_ROUTING_SHA256:
            self.assertRegex(value, r"^[0-9a-f]{64}$")
        for line in (OLD_SEARCH, OLD_FETCH, OLD_FETCH_2, OLD_DEV):
            self.assertIn(hashlib.sha256(line.encode()).hexdigest(), mg.KNOWN_CHEATSHEET_ROUTING_SHA256)

    def test_detection_marks_known_and_customized_lines(self) -> None:
        found = mg.cheatsheet_routing_lines(node_cheatsheet(OLD_SEARCH, CUSTOM_SEARCH + "  "))
        self.assertEqual([known for _, known in found], [True, False])
        # trailing spaces do not make a known line unknown
        self.assertEqual(mg.cheatsheet_routing_lines(OLD_FETCH + "   \n"), [(1, True)])

    def test_known_run_becomes_the_pointer_and_node_lines_stay(self) -> None:
        for routing in ((OLD_SEARCH, OLD_FETCH), (OLD_SEARCH, OLD_DEV, OLD_FETCH_2), (OLD_FETCH_2,)):
            with self.subTest(routing=len(routing)):
                outcome = mg.refresh_cheatsheet(node_cheatsheet(*routing), CHEATSHEET_TEMPLATE)
                self.assertEqual(outcome.text, refreshed_cheatsheet())
                self.assertEqual(outcome.refused, "")
                self.assertIn("-> fleet-notes pointer line", outcome.changes[0])

    def test_existing_pointer_is_not_duplicated(self) -> None:
        text = node_cheatsheet(OLD_SEARCH, OLD_FETCH) + _pointer() + "\n"
        outcome = mg.refresh_cheatsheet(text, CHEATSHEET_TEMPLATE)
        self.assertEqual(outcome.text.count(_pointer()), 1)
        self.assertEqual(mg.cheatsheet_routing_lines(outcome.text), [])
        self.assertIn("pointer already present", outcome.changes[0])

    def test_customized_line_refuses_the_whole_run(self) -> None:
        text = node_cheatsheet(CUSTOM_SEARCH, OLD_FETCH)
        outcome = mg.refresh_cheatsheet(text, CHEATSHEET_TEMPLATE)
        self.assertEqual(outcome.text, text)
        self.assertIn("node-customized", outcome.refused)
        self.assertEqual([labels for _, labels in outcome.remaining], [["web-routing-customized"]])

    def test_split_run_is_refused(self) -> None:
        text = node_cheatsheet(OLD_SEARCH, "- **라이브러리 문서**: Context7", OLD_FETCH)
        outcome = mg.refresh_cheatsheet(text, CHEATSHEET_TEMPLATE)
        self.assertEqual(outcome.text, text)
        self.assertIn("not one contiguous run", outcome.refused)

    def test_current_cheatsheet_is_a_no_op(self) -> None:
        for text in (refreshed_cheatsheet(), "# hand-made cheatsheet\n- nothing routed here\n"):
            outcome = mg.refresh_cheatsheet(text, CHEATSHEET_TEMPLATE)
            self.assertEqual(outcome.text, text)
            self.assertEqual((outcome.changes, outcome.refused), ([], ""))

    def test_crlf_and_missing_final_newline_are_kept(self) -> None:
        text = node_cheatsheet(OLD_SEARCH, OLD_FETCH).rstrip("\n").replace("\n", "\r\n")
        outcome = mg.refresh_cheatsheet(text, CHEATSHEET_TEMPLATE)
        self.assertIn("\r\n", outcome.text)
        self.assertFalse(outcome.text.endswith("\n"))
        self.assertIn(_pointer(), outcome.text)


class CheatsheetRefreshRun(unittest.TestCase):
    """run_refresh on a scratch node's hooks/tools-cheatsheet.md (#3205)."""

    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        base = Path(self._temp.name)
        self.claude = base / ".claude"
        self.hermes = base / ".hermes"
        self.cheat = self.claude / "hooks" / "tools-cheatsheet.md"
        self.cheat.parent.mkdir(parents=True)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def run_refresh(self, dry_run: bool = False) -> tuple[int, str]:
        buf = io.StringIO()
        rc = mg.run_refresh(REPO, self.claude, self.hermes, dry_run=dry_run, out=buf)
        return rc, buf.getvalue()

    def backups(self) -> list[Path]:
        return sorted(self.cheat.parent.glob(self.cheat.name + ".bak-refresh-guidance-*"))

    def test_dry_run_then_refresh_then_no_op(self) -> None:
        text = node_cheatsheet(OLD_SEARCH, OLD_DEV, OLD_FETCH_2)
        self.cheat.write_text(text, encoding="utf-8")
        self.cheat.chmod(0o640)
        rc, out = self.run_refresh(dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("would     hooks/tools-cheatsheet.md", out)
        self.assertEqual(self.cheat.read_text(encoding="utf-8"), text)
        self.assertEqual(self.backups(), [])
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cheat.read_text(encoding="utf-8"), refreshed_cheatsheet())
        self.assertEqual(self.cheat.stat().st_mode & 0o777, 0o640)
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), text)
        self.assertNotIn("SearXNG", out)  # never echoes guidance text
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertIn("current   hooks/tools-cheatsheet.md", out)
        self.assertEqual(len(self.backups()), 1)

    def test_customized_cheatsheet_exits_one_untouched(self) -> None:
        text = node_cheatsheet(CUSTOM_SEARCH, OLD_FETCH)
        self.cheat.write_text(text, encoding="utf-8")
        rc, out = self.run_refresh()
        self.assertEqual(rc, 1, out)
        self.assertIn("refused   hooks/tools-cheatsheet.md", out)
        self.assertIn("web-routing-customized", out)
        self.assertEqual(self.cheat.read_text(encoding="utf-8"), text)
        self.assertEqual(self.backups(), [])

    def test_missing_cheatsheet_is_absent(self) -> None:
        rc, out = self.run_refresh()
        self.assertEqual(rc, 0, out)
        self.assertIn("absent    hooks/tools-cheatsheet.md", out)


if __name__ == "__main__":
    unittest.main()
