#!/usr/bin/env python3
"""Hermetic verdict tests for doctor's tools-cheatsheet row (#3205).

The web routing rules moved from the node-owned ``hooks/tools-cheatsheet.md``
into the repo-managed fleet notes that load-tools.sh appends. These tests pin
that the doctor warns while routing lines are still in a node cheatsheet and
when cheatsheet + fleet notes pass the 9,500 B budget (load-tools.sh then
drops the whole notes block, web routing included), stays quiet on a refreshed
node, and never rewrites the file.

If these tests fail, a node may silently lose the fleet web routing or keep
two different routing rules in one session.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import hashlib
import shutil
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ccc_doctor  # noqa: E402
from ccc_doctor import Doctor  # noqa: E402

ITEM = "tools-cheatsheet"
REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "claude" / "hooks" / "tools-cheatsheet.md"
NOTES = REPO / "claude" / "hooks" / "lib" / "tools-fleet-notes.txt"
# Known old template lines that name no fleet node (template ba35332e).
OLD_SEARCH = "- **웹검색**: `mcp__searxng__*` (Seoyoon 공용 SearXNG, 1차 검색). 외부 API는 폴백."
OLD_FETCH = "- **웹 fetch/scrape**: `mcp__firecrawl__*` (URL→markdown/추출). 동적 페이지/추출에."


class ToolsCheatsheetCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.claude_dir = Path(self._temp.name) / ".claude"
        self.hooks = self.claude_dir / "hooks"
        (self.hooks / "lib").mkdir(parents=True)
        self.cheat = self.hooks / "tools-cheatsheet.md"
        self.notes = self.hooks / "lib" / "tools-fleet-notes.txt"

    def tearDown(self) -> None:
        self._temp.cleanup()

    def install(self, cheat_text: str | None = None, notes: bool = True) -> None:
        if cheat_text is None:
            shutil.copyfile(TEMPLATE, self.cheat)
        else:
            self.cheat.write_text(cheat_text, encoding="utf-8")
        if notes:
            shutil.copyfile(NOTES, self.notes)

    def row(self, env: dict[str, str] | None = None):
        doctor = Doctor(REPO, self.claude_dir, "settings")
        with patch.dict("os.environ", env or {}, clear=True):
            doctor.check_tools_cheatsheet()
        rows = [r for r in doctor.rows if r.item == ITEM]
        self.assertEqual(len(rows), 1, [r.item for r in doctor.rows])
        return rows[0]

    def node_with_routing(self) -> str:
        template = TEMPLATE.read_text(encoding="utf-8")
        pointer = next(line for line in template.splitlines() if line.startswith("- **웹 라우팅**:"))
        return template.replace(pointer, OLD_SEARCH + "\n" + OLD_FETCH, 1)

    def test_no_cheatsheet_is_not_applicable(self) -> None:
        row = self.row()
        self.assertEqual(row.klass, "정상")
        self.assertIn("해당 없음", row.status)

    def test_template_node_is_normal_and_within_budget(self) -> None:
        self.install()
        row = self.row()
        self.assertEqual(row.klass, "정상", row.status)
        self.assertIn("routing-lines=0", row.status)
        self.assertIn(f"/ {ccc_doctor.TOOLS_FLEET_NOTES_MAX_BYTES:,} B", row.status)

    def test_routing_lines_warn_with_line_numbers_and_remedy(self) -> None:
        self.install(self.node_with_routing())
        row = self.row()
        self.assertEqual(row.klass, "경고", row.status)
        self.assertRegex(row.status, r"web routing lines L\d+,L\d+ still in cheatsheet \(known=2/2\)")
        self.assertNotIn("SearXNG", row.status)  # line numbers only, never file text
        self.assertIn("--refresh-guidance", row.action)
        self.assertIn("#3205", row.action)

    def test_over_budget_warns_that_notes_are_dropped(self) -> None:
        self.install("# big node cheatsheet\n" + "x" * ccc_doctor.TOOLS_FLEET_NOTES_MAX_BYTES + "\n")
        row = self.row()
        self.assertEqual(row.klass, "경고", row.status)
        self.assertIn("over budget by", row.status)
        self.assertIn("drops the fleet notes", row.status)
        self.assertIn("trim the node-owned hooks/tools-cheatsheet.md", row.action)

    def fill_to(self, room: int) -> None:
        """A cheatsheet that leaves exactly ``room`` bytes beside the real notes."""
        notes = len(NOTES.read_bytes().rstrip(b"\n"))
        self.install("x" * (ccc_doctor.TOOLS_FLEET_NOTES_MAX_BYTES - notes - 2 - room))

    def test_low_headroom_warns_before_the_notes_are_dropped(self) -> None:
        limit = ccc_doctor.TOOLS_FLEET_NOTES_MIN_ROOM_BYTES
        self.fill_to(limit)
        row = self.row()
        self.assertEqual(row.klass, "정상", row.status)
        self.assertIn(f"({limit:,} B left)", row.status)
        for room in (limit - 1, 0):  # 0 left still fits, so it is not "over budget"
            self.fill_to(room)
            row = self.row()
            self.assertEqual(row.klass, "경고", row.status)
            self.assertIn("low headroom", row.status)
            self.assertNotIn("over budget", row.status)
        self.fill_to(-1)
        row = self.row()
        self.assertIn("over budget by 1 B", row.status)
        self.assertNotIn("low headroom", row.status)

    def test_missing_notes_warn(self) -> None:
        self.install(notes=False)
        row = self.row()
        self.assertEqual(row.klass, "경고", row.status)
        self.assertIn("fleet-notes=missing", row.status)

    def test_notes_switched_off_is_not_a_missing_file(self) -> None:
        self.install(notes=False)
        row = self.row({"CCC_TOOLS_FLEET_NOTES": "0"})
        self.assertEqual(row.klass, "정상", row.status)
        self.assertIn("fleet-notes=off", row.status)

    def test_check_never_rewrites_files(self) -> None:
        self.install(self.node_with_routing())
        before = hashlib.sha256(self.cheat.read_bytes()).hexdigest()
        self.row()
        self.assertEqual(hashlib.sha256(self.cheat.read_bytes()).hexdigest(), before)
        self.assertEqual(sorted(p.name for p in self.hooks.iterdir()), ["lib", "tools-cheatsheet.md"])

    def test_template_plus_notes_leave_headroom(self) -> None:
        """A freshly seeded template + fleet notes keep ~1 kB of the budget for node lines (#3205)."""
        total = len(TEMPLATE.read_bytes().rstrip(b"\n")) + len(NOTES.read_bytes().rstrip(b"\n")) + 2
        self.assertLessEqual(total, 8500)


if __name__ == "__main__":
    unittest.main()
