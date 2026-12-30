"""The intake review compares a candidate with every skill the fleet has (#3225).

The comparison list stopped at the first 64 approved paths and never named the
skills this repository ships, so a candidate repeating a core skill, or one late
in the alphabet, was approved. These tests pin that:

* no approved skill is dropped, and a list that is cut says so to the reviewer;
* harness skills are listed (audience `harness`), once, in both layouts;
* a harness name is refused at the machine gate, a similar description is a
  warning the reviewer sees.
"""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).with_name("ccc-skill-promotion.py")
SPEC = importlib.util.spec_from_file_location("promotion_inventory_test", SCRIPT)
promotion = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = promotion
SPEC.loader.exec_module(promotion)

LONG = "Use when rotating the archive index after a nightly export finished with stale shards"


def write_skill(directory: Path, description: str | None = LONG) -> None:
    directory.mkdir(parents=True)
    line = f"description: {description}\n" if description is not None else ""
    (directory / "SKILL.md").write_text(f"---\nname: {directory.name}\n{line}---\n# x\n", encoding="utf-8")


def candidate(name: str = "new-skill", description: str = "Use when nothing else fits this one case"):
    return promotion.Candidate(
        node="testnode", provider="claude", name=name, skill_sha256="a" * 64, tree_sha256="b" * 64,
        source_dir=Path("/nonexistent"), files=(), description=description)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.central = self.tmp / "central"
        self.harness = self.tmp / "harness"
        self.central.mkdir()
        self.config = SimpleNamespace(promotion_state_dir=self.tmp, base="main", remote=str(self.central))

    def ship(self, *names: str, description: str = LONG) -> None:
        for name in names:
            write_skill(self.harness / name, description)

    def with_harness(self):
        paths = sorted(self.harness.glob("*/SKILL.md"))
        return patch.object(promotion, "_harness_skill_files", return_value=paths)


class InventoryTest(Case):
    def snapshot(self, **kwargs):
        def git(*args: str) -> None:
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           cwd=self.central, check=True, capture_output=True)
        git("init", "--quiet", "-b", "main")
        git("add", "-A")
        git("commit", "--quiet", "--allow-empty", "-m", "seed")
        with self.with_harness():
            return promotion._inventory_snapshot(self.config, **kwargs)

    def test_every_approved_skill_is_listed(self) -> None:
        for index in range(70):
            write_skill(self.central / "approved" / "shared" / f"skill-{index:02d}")
        write_skill(self.central / "approved" / "danso" / "zz-last")
        rows, left_out = self.snapshot()
        self.assertEqual((len(rows), left_out), (71, 0))
        self.assertIn(("zz-last", "danso"), [(r["name"], r["audience"]) for r in rows])

    def test_harness_skills_are_listed_once(self) -> None:
        self.ship("core-flow", "moved-here")
        write_skill(self.central / "approved" / "shared" / "moved-here")
        write_skill(self.central / "approved" / "shared" / "other")
        rows, _ = self.snapshot()
        self.assertEqual([(r["name"], r["audience"]) for r in rows],
                         [("core-flow", "harness"), ("moved-here", "harness"), ("other", "shared")])

    def test_unreadable_description_keeps_the_row(self) -> None:
        write_skill(self.central / "approved" / "shared" / "no-text", None)
        write_skill(self.central / "approved" / "shared" / "long-text", "Use when " + "x" * 900)
        rows, _ = self.snapshot()
        by_name = {r["name"]: r["description"] for r in rows}
        self.assertEqual(by_name["no-text"], "(description not readable)")
        self.assertEqual(len(by_name["long-text"]), 200)

    def test_a_cut_list_is_reported_to_the_reviewer(self) -> None:
        self.ship("core-flow")
        for index in range(5):
            write_skill(self.central / "approved" / "shared" / f"skill-{index}")
        rows, left_out = self.snapshot(limit=4)
        self.assertEqual((len(rows), left_out), (4, 2))
        self.assertEqual(rows[0]["audience"], "harness")
        self.assertIn("INCOMPLETE: 2 approved", promotion._inventory_note(left_out))
        self.assertNotIn("INCOMPLETE", promotion._inventory_note(0))
        self.assertIn("return `revise`", promotion._inventory_note(0))


class HarnessGateTest(Case):
    def test_harness_name_is_refused(self) -> None:
        self.ship("core-flow")
        with self.with_harness():
            with self.assertRaises(promotion.PromotionError) as caught:
                promotion._central_dedup(self.central, candidate("coreflow"))
            self.assertEqual(caught.exception.code, "harness_name_exists")
            promotion._central_dedup(self.central, candidate("core-flow-two"))

    def dedup_gate(self, description: str) -> str:
        with self.with_harness():
            manifest = promotion._build_dispatch_manifest(
                SimpleNamespace(node="pub", broker_url="http://b"), candidate(description=description),
                pr_number="7", branch="b", head="c" * 40, reviewer="r", broker_id="x",
                procedure="P", inventory=[], now="20261230T000000Z")
        return manifest["lanes"][0]["payload"]["machineGate"]["dedup"]

    def test_similar_harness_description_is_a_warning(self) -> None:
        self.ship("core-flow")
        with self.with_harness():
            promotion._central_dedup(self.central, candidate(description=LONG))  # not refused
        self.assertEqual(self.dedup_gate(LONG), "warn:harness_description_similar:core-flow")
        self.assertEqual(self.dedup_gate("Use when nothing else fits this one case"), "pass")


class HarnessLayoutTest(unittest.TestCase):
    def test_repo_layout_lists_the_skills_directory(self) -> None:
        names = [path.parent.name for path in promotion._harness_skill_files()]
        self.assertEqual(names, sorted(p.parent.name for p in (SCRIPT.parents[1] / "skills").glob("*/SKILL.md")))
        self.assertIn("gh-pr-flow", names)

    def test_installed_layout_follows_the_setup_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            write_skill(root / "skills" / "from-repo")
            write_skill(root / "skills" / "node-own")
            (root / "state").mkdir()
            (root / "state" / "repo-skills.manifest").write_text("from-repo abc\ngone def\n../x 1\n", encoding="utf-8")
            with patch.object(promotion, "__file__", str(root / "hooks" / "ccc-skill-promotion.py")):
                self.assertEqual(promotion._harness_skill_files(), [root / "skills" / "from-repo" / "SKILL.md"])
                (root / "state" / "repo-skills.manifest").unlink()
                self.assertEqual(promotion._harness_skill_files(), [])


if __name__ == "__main__":
    unittest.main()
