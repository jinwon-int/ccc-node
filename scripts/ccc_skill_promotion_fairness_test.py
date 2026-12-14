"""Fair candidate admission within and across collect runs (#1617, #1647).

Publishing is capped at `max_prs` per run and takes the head of the list
`_collect_envelopes` returns. Before the #1617 fix that list was the sources
concatenated in `collect_nodes` order, so the first node with more pending
envelopes than the cap took every slot on every run, forever.

#1647 extended the contract to the local outbox and to runs: before that fix a
full local outbox spent the whole 64-envelope budget before any SSH exporter
was consulted, and with max_prs=1 every run began at the head of the local
queue, so remotes were never reached across runs. Admission is now bounded per
source, the run starts after the source the previous real collect rotated to
(owner-only cursor under the promotion lock), and dry-run neither writes the
cursor nor acks.

If these tests fail, a backlogged node may be starving the rest.
"""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "promotion_fairness_test", Path(__file__).with_name("ccc-skill-promotion.py"))
promotion = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = promotion
SPEC.loader.exec_module(promotion)


def envelope(
    node: str, name: str, created_at: str, *,
    description: str = "Use when testing fair candidate admission across collector sources",
) -> dict:
    """A minimal envelope that survives `_candidate_from_envelope`."""
    body = (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "---\n"
        f"# {name}\n"
        "\n"
        "Documented skill body for the fairness fixture.\n"
    )
    content = body.encode()
    files = [{"path": "SKILL.md", "content_b64": base64.b64encode(content).decode(),
              "executable": False}]
    skill_sha = hashlib.sha256(content).hexdigest()
    digest = hashlib.sha256()
    for item in files:
        digest.update(item["path"].encode())
        digest.update(b"\0")
        digest.update(skill_sha.encode())
        digest.update(b"\0")
    tree_sha = digest.hexdigest()
    return {
        "schema_version": 1,
        "transport_id": f"{node}-claude-{name}-{tree_sha[:12]}",
        "created_at": created_at,
        "node": node,
        "provider": "claude",
        "name": name,
        "description": description,
        "skill_sha256": skill_sha,
        "tree_sha256": tree_sha,
        "files": files,
    }


class CollectFairnessTests(unittest.TestCase):
    """`_collect_envelopes` ordering — the part that decides who gets published."""

    def setUp(self):
        self.max_prs = 3
        self.config = SimpleNamespace(
            node="publisher",
            max_prs=self.max_prs,
            collect_nodes=("deep", "starved", "alsostarved"),
            promotion_state_dir=Path("/nonexistent-outbox"),
            home=Path("/nonexistent-home"),
        )
        # `deep` has a backlog far larger than the cap; the others have work too.
        self.remote = {
            "deep": [envelope("deep", f"deep-skill-{i:02d}", "2026-08-01T00:00:00Z")
                     for i in range(12)],
            "starved": [envelope("starved", f"starved-skill-{i:02d}", "2026-08-02T00:00:00Z")
                        for i in range(4)],
            "alsostarved": [envelope("alsostarved", f"also-skill-{i:02d}", "2026-08-03T00:00:00Z")
                            for i in range(4)],
        }
        self.enterContext(patch.object(promotion, "_pending_envelopes", return_value=[]))
        self.enterContext(patch.object(
            promotion, "_remote_envelopes",
            side_effect=lambda node, *, limit, blocked=None: self.remote[node][:limit]))

    def published_nodes(self):
        """The nodes whose envelopes actually reach a PR in one run."""
        errors: list[dict[str, str]] = []
        collected = promotion._collect_envelopes(self.config, errors)
        self.assertEqual(errors, [])
        return [candidate.node for candidate, _, _, _ in collected[:self.max_prs]]

    def test_deep_backlog_does_not_take_every_published_slot(self):
        self.assertEqual(sorted(self.published_nodes()),
                         ["alsostarved", "deep", "starved"])

    def test_every_source_is_represented_before_any_source_repeats(self):
        errors: list[dict[str, str]] = []
        collected = promotion._collect_envelopes(self.config, errors)
        nodes = [candidate.node for candidate, _, _, _ in collected]
        first_round = nodes[:3]
        self.assertEqual(len(set(first_round)), 3, nodes)

    def test_starved_node_is_reached_when_an_earlier_node_fails(self):
        def explode(node, *, limit, blocked=None):
            if node == "deep":
                raise promotion.PromotionError("remote_export_failed")
            return self.remote[node][:limit]

        with patch.object(promotion, "_remote_envelopes", side_effect=explode):
            errors: list[dict[str, str]] = []
            collected = promotion._collect_envelopes(self.config, errors)
        self.assertEqual(errors, [{"source": "deep", "code": "remote_export_failed"}])
        nodes = {candidate.node for candidate, _, _, _ in collected[:self.max_prs]}
        self.assertEqual(nodes, {"starved", "alsostarved"})

    def test_duplicate_transport_ids_are_still_collapsed(self):
        shared = envelope("starved", "shared-skill", "2026-08-02T00:00:00Z")
        self.remote["starved"] = [shared, shared]
        errors: list[dict[str, str]] = []
        collected = promotion._collect_envelopes(self.config, errors)
        ids = [transport_id for _, _, transport_id, _ in collected]
        self.assertEqual(len(ids), len(set(ids)))

    def test_single_source_fleet_order_is_unchanged(self):
        self.config.collect_nodes = ("deep",)
        errors: list[dict[str, str]] = []
        collected = promotion._collect_envelopes(self.config, errors)
        names = [candidate.name for candidate, _, _, _ in collected]
        self.assertEqual(names, [row["name"] for row in self.remote["deep"][:self.max_prs]])


class PendingEnvelopeOrderTests(unittest.TestCase):
    """`_pending_envelopes` must serve a node's own outbox oldest-first."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        state = home / "state" / "skill-promotion"
        self.outbox = state / "outbox"
        self.outbox.mkdir(parents=True)
        (state / "sent").mkdir()
        self.config = SimpleNamespace(promotion_state_dir=state, home=home)

    def stage(self, name: str, created_at: str) -> None:
        value = envelope("author", name, created_at)
        path = self.outbox / f"{value['transport_id']}.json"
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def served(self, limit: int) -> list[str]:
        rows = promotion._pending_envelopes(self.config, limit=limit)
        return [str(row["name"]) for row in rows]

    def test_oldest_envelope_is_served_first_regardless_of_name(self):
        # `zulu` is oldest but sorts last alphabetically — the starvation case.
        self.stage("zulu-skill", "2026-08-01T00:00:00Z")
        self.stage("alpha-skill", "2026-09-01T00:00:00Z")
        self.assertEqual(self.served(1), ["zulu-skill"])

    def test_limit_is_honoured_in_chronological_order(self):
        self.stage("charlie-skill", "2026-08-03T00:00:00Z")
        self.stage("bravo-skill", "2026-08-02T00:00:00Z")
        self.stage("alpha-skill", "2026-08-01T00:00:00Z")
        self.assertEqual(self.served(2), ["alpha-skill", "bravo-skill"])

    def test_a_malformed_envelope_deeper_in_the_queue_does_not_break_the_head(self):
        self.stage("alpha-skill", "2026-08-01T00:00:00Z")
        broken = self.outbox / "author-claude-broken-skill-abcdef012345.json"
        broken.write_text(json.dumps({"schema_version": 1, "not": "an envelope"}))
        broken.chmod(0o600)
        self.assertEqual(self.served(1), ["alpha-skill"])


class LocalBudgetFairnessTests(unittest.TestCase):
    """#1647: the local outbox is one bounded source among the fleet's.

    Before the fix a full local outbox filled the global 64-envelope budget
    before a single SSH exporter was consulted (`total >= _MAX_CANDIDATES_PER_RUN`
    skipped every remote), so a backlogged publisher starved all remotes.
    """

    def setUp(self):
        self.max_prs = 3
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        state = home / "state" / "skill-promotion"
        self.outbox = state / "outbox"
        self.outbox.mkdir(parents=True)
        (state / "sent").mkdir()
        self.config = SimpleNamespace(
            node="publisher",
            max_prs=self.max_prs,
            collect_nodes=("deep", "starved"),
            promotion_state_dir=state,
            home=home,
        )
        for i in range(promotion._MAX_CANDIDATES_PER_RUN):
            value = envelope("publisher", f"local-skill-{i:02d}",
                             f"2026-08-01T00:00:{i:02d}Z")
            path = self.outbox / f"{value['transport_id']}.json"
            path.write_text(json.dumps(value))
            path.chmod(0o600)
        self.remote = {
            "deep": [envelope("deep", f"deep-skill-{i:02d}", "2026-08-02T00:00:00Z")
                     for i in range(8)],
            "starved": [envelope("starved", f"star-skill-{i:02d}", "2026-08-03T00:00:00Z")
                        for i in range(8)],
        }
        self.remote_limits: dict[str, int] = {}

        def fake_remote(node, *, limit, blocked=None):
            self.remote_limits[node] = limit
            return self.remote[node][:limit]

        self.enterContext(patch.object(promotion, "_remote_envelopes",
                                       side_effect=fake_remote))

    def collected(self):
        errors: list[dict[str, str]] = []
        rows = promotion._collect_envelopes(self.config, errors)
        self.assertEqual(errors, [])
        return rows

    def test_full_local_outbox_still_reaches_every_ssh_exporter(self):
        sources = {row[3] for row in self.collected()}
        self.assertEqual(sources, {"local", "deep", "starved"})

    def test_full_local_outbox_publish_window_is_one_per_source(self):
        window = [row[3] for row in self.collected()[: self.max_prs]]
        self.assertEqual(window, ["local", "deep", "starved"])

    def test_total_admission_stays_bounded(self):
        self.assertLessEqual(len(self.collected()), promotion._MAX_CANDIDATES_PER_RUN)

    def test_remote_fetch_limit_stays_within_exporter_cli_choices(self):
        self.collected()
        self.assertEqual(sorted(self.remote_limits), ["deep", "starved"])
        for limit in self.remote_limits.values():
            self.assertIn(limit, range(1, 4), limit)

    def test_single_source_fleet_keeps_the_full_budget(self):
        self.config.collect_nodes = ()
        errors: list[dict[str, str]] = []
        rows = promotion._collect_envelopes(self.config, errors)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), promotion._MAX_CANDIDATES_PER_RUN)
        self.assertEqual({row[3] for row in rows}, {"local"})

    def test_maximum_fleet_reserves_admission_for_all_33_sources(self):
        self.config.collect_nodes = tuple(f"node{i:02d}" for i in range(32))
        self.remote = {
            node: [envelope(node, f"skill-{i}", "2026-08-02T00:00:00Z")
                   for i in range(3)]
            for node in self.config.collect_nodes
        }
        for cursor in (None, "node00", "node31"):
            with self.subTest(cursor=cursor):
                self.remote_limits.clear()
                errors = []
                rows = promotion._collect_envelopes(self.config, errors, cursor)
                self.assertEqual(errors, [])
                self.assertEqual(set(self.remote_limits), set(self.config.collect_nodes))
                self.assertEqual(len(rows), 64)
                self.assertEqual(len({row[3] for row in rows[:33]}), 33)
                self.assertTrue(all(1 <= limit <= 3
                                    for limit in self.remote_limits.values()))


class CollectRunRotationTests(unittest.TestCase):
    """#1647: cross-run rotation, cursor state, and outcome bookkeeping.

    Each test drives the real locked-collect body (`_collect_unlocked`) with
    the GitHub, git, SSH, and ledger edges stubbed, so publish/ACK/cursor
    sequencing is exercised end to end without network or fleet access.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        state = home / "state" / "skill-promotion"
        self.outbox = state / "outbox"
        self.sent = state / "sent"
        self.outbox.mkdir(parents=True, mode=0o700)
        self.sent.mkdir(mode=0o700)
        state.chmod(0o700)
        self.cursor_path = state / promotion._COLLECT_CURSOR_FILENAME
        self.config = SimpleNamespace(
            node="publisher",
            max_prs=1,
            collect_nodes=("deep", "starved"),
            promotion_state_dir=state,
            home=home,
            repo="example/example",
            enabled=True,
            publisher_enabled=True,
            dispatch_enabled=False,
            revise_enabled=False,
            autonomy="collect",
        )
        self.remote: dict[str, list[dict]] = {
            "deep": [envelope("deep", f"deep-skill-{i}", "2026-08-02T00:00:00Z")
                     for i in range(2)],
            "starved": [envelope("starved", f"star-skill-{i}", "2026-08-03T00:00:00Z")
                        for i in range(2)],
        }
        self.acked: list[tuple[str, str]] = []
        self.ledger: list[dict] = []
        self.fail_nodes: set[str] = set()
        self.enterContext(patch.object(promotion, "_remote_envelopes", side_effect=self._remote))
        self.enterContext(patch.object(promotion, "_remote_ack", side_effect=self._remote_ack))
        self.enterContext(patch.object(promotion, "_run",
                                       side_effect=lambda argv, **kwargs:
                                       subprocess.CompletedProcess(argv, 0, b"{}", b"")))
        self.enterContext(patch.object(promotion, "_require_private_repo",
                                       lambda config: None))
        self.enterContext(patch.object(promotion, "_publish", side_effect=self._publish))
        self.enterContext(patch.object(promotion, "_ack_local", side_effect=self._ack_local))
        self.enterContext(patch.object(promotion, "_append_ledger",
                                       side_effect=lambda config, record: self.ledger.append(record)))

    # -- stub edges ---------------------------------------------------------
    def _remote(self, node, *, limit, blocked=None):
        return self.remote[node][:limit]

    def _remote_ack(self, node, transport_id):
        self.acked.append((node, transport_id))
        self.remote[node] = [row for row in self.remote[node]
                             if row["transport_id"] != transport_id]

    def _publish(self, config, candidate, *, created_at):
        if candidate.node in self.fail_nodes:
            raise promotion.PromotionError("git_push_rejected")
        return {"outcome": "pr-opened", "branch": "skill-intake/x"}

    def _ack_local(self, config, transport_id):
        self.acked.append(("local", transport_id))
        source = self.outbox / f"{transport_id}.json"
        if source.exists():
            source.replace(self.sent / source.name)
        return True

    # -- helpers ------------------------------------------------------------
    def stage_local(self, name: str, created_at: str) -> str:
        value = envelope("publisher", name, created_at)
        path = self.outbox / f"{value['transport_id']}.json"
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        return value["transport_id"]

    def collect(self, *, dry_run: bool = False):
        return promotion._collect_unlocked(self.config, dry_run=dry_run)

    def write_cursor(self, last_source: str) -> None:
        self.cursor_path.write_text(json.dumps(
            {"schema_version": 1, "last_source": last_source,
             "updated_at": "2026-09-01T00:00:00+00:00"}))
        self.cursor_path.chmod(0o600)

    def read_cursor(self) -> str:
        return json.loads(self.cursor_path.read_text())

    # -- rotation -----------------------------------------------------------
    def test_export_skips_legacy_head_without_mutation_or_starving_same_node(self):
        self.config.collect_nodes = ()
        invalid = envelope("publisher", "legacy-skill", "2026-08-01T00:00:00Z",
                           description="Audit a shared interface for consistency.")
        path = self.outbox / f"{invalid['transport_id']}.json"
        path.write_text(json.dumps(invalid))
        path.chmod(0o600)
        self.stage_local("valid-skill", "2026-08-02T00:00:00Z")
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.outbox.iterdir()}
        result = promotion._export_result(self.config, limit=1)
        self.assertEqual([r["name"] for r in result["envelopes"]], ["valid-skill"])
        self.assertEqual(result["blocked"], [{"name": "legacy-skill", "code": "description_trigger_missing"}])
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                                  for p in self.outbox.iterdir()})
        self.assertFalse(list(self.sent.iterdir()))
        result = self.collect()
        # #2285: the deliberate skip is reported in `blocked`, not as a failure.
        self.assertTrue(result["ok"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["blocked"], [{"source": "local", "name": "legacy-skill",
                                              "code": "description_trigger_missing"}])
        self.assertEqual([r["name"] for r in result["published"]], ["valid-skill"])
        self.assertEqual(path.read_bytes(), before[path.name][0])
        self.assertFalse(any(tid == invalid["transport_id"] for _, tid in self.acked))

    def test_triggerless_legacy_envelope_is_preserved_and_does_not_block_peers(self):
        invalid = envelope("deep", "legacy-skill", "2026-08-01T00:00:00Z",
                           description="Audit a shared interface for consistency.")
        self.remote["deep"] = [invalid]
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = self.collect(dry_run=dry_run)
                self.assertFalse(result["ok"])
                self.assertEqual(result["errors"], [{"source": "deep", "name": "legacy-skill",
                                                    "code": "description_trigger_missing"}])
                self.assertEqual([r["source"] for r in result["published"]], ["starved"])
                self.assertEqual(self.remote["deep"], [invalid])
                self.assertFalse(any(source == "deep" for source, _ in self.acked))
                if dry_run:
                    self.assertFalse(self.acked)
                    self.assertFalse(self.cursor_path.exists())

    def test_remote_exporter_blocked_diagnostic_does_not_fail_collect(self):
        """#2285: a current exporter leaves a triggerless legacy envelope in
        place and reports it in `blocked`. The collector keeps that visible in
        its own `blocked` field instead of folding it into `errors`, so the
        run is `ok` while peers publish normally (field: one lane source,
        2026-10-08..12 alternating `failed`)."""
        def exporter(node, *, limit, blocked=None):
            if node == "deep" and blocked is not None:
                blocked.append({"source": node, "name": "legacy-skill",
                                "code": "description_trigger_missing"})
            return self.remote[node][:limit]
        self.enterContext(patch.object(promotion, "_remote_envelopes", side_effect=exporter))
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = self.collect(dry_run=dry_run)
                self.assertTrue(result["ok"])
                self.assertEqual(result["errors"], [])
                self.assertEqual(result["blocked"], [{"source": "deep", "name": "legacy-skill",
                                                     "code": "description_trigger_missing"}])
                self.assertTrue(result["published"])

    def test_blocked_never_leaks_into_errors_via_collect_envelopes(self):
        errors: list[dict[str, str]] = []
        blocked: list[dict[str, str]] = []

        def exporter(node, *, limit, blocked=None):
            if blocked is not None:
                blocked.append({"source": node, "name": "legacy-skill",
                                "code": "description_trigger_missing"})
            return self.remote[node][:limit]
        self.enterContext(patch.object(promotion, "_remote_envelopes", side_effect=exporter))
        promotion._collect_envelopes(self.config, errors, blocked=blocked)
        self.assertEqual(errors, [])
        self.assertTrue(blocked)
        errors_only: list[dict[str, str]] = []
        promotion._collect_envelopes(self.config, errors_only)
        self.assertEqual(errors_only, [])

    def test_missing_cursor_starts_at_the_canonical_first_source(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        result = self.collect()
        self.assertEqual(result["published"][0]["source"], "local")
        self.assertEqual(self.read_cursor()["last_source"], "local")

    def test_repeated_max_prs_one_collects_rotate_across_sources(self):
        # Exactly one envelope per source: each run publishes a different
        # source until the fleet drains, proving the rotation is cross-run,
        # not just within-run ordering.
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        self.remote = {
            "deep": self.remote["deep"][:1],
            "starved": self.remote["starved"][:1],
        }
        heads = [self.collect()["published"][0]["source"] for _ in range(3)]
        self.assertEqual(heads, ["local", "deep", "starved"])
        cursor = self.read_cursor()
        self.assertEqual(cursor["last_source"], "starved")
        self.assertEqual(cursor["schema_version"], 1)
        self.assertIn("updated_at", cursor)
        self.assertEqual(stat.S_IMODE(self.cursor_path.lstat().st_mode), 0o600)
        # The rotation cycles back to the local source; the fleet is drained,
        # so the run admits nothing, reports clean, and still advances the
        # cursor to keep the cycle stable.
        result = self.collect()
        self.assertEqual(result["published"], [])
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.read_cursor()["last_source"], "local")

    def test_rotation_drains_each_source_fifo(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        self.stage_local("local-skill-b", "2026-08-01T00:01:00Z")
        first = [self.collect()["published"][0]["name"] for _ in range(3)]
        self.assertEqual(first[0], "local-skill-a")
        second = [self.collect()["published"][0]["name"] for _ in range(3)]
        self.assertEqual(second[0], "local-skill-b")

    def test_cursor_advances_past_the_source_actually_served(self):
        # #2203: the start source (local) is empty, so `deep` takes the slot.
        # The cursor must record `deep`, not the empty start source; otherwise
        # the next run starts at `deep` again and `starved` waits a full cycle.
        heads = []
        for _ in range(2):
            heads.append(self.collect()["published"][0]["source"])
            if len(heads) == 1:
                self.assertEqual(self.read_cursor()["last_source"], "deep")
        self.assertEqual(heads, ["deep", "starved"])

    def test_multi_slot_run_resumes_after_the_last_opened_source(self):
        # #2203 (publisher run 2026-10-08): max_prs=3 with backlog on the first
        # sources. The next run must resume after the third served source, so
        # a node late in `collect_nodes` gets a slot on the very next run
        # instead of after len(sources) runs of one-step rotation.
        self.config.max_prs = 3
        self.config.collect_nodes = ("n1", "n2", "n3", "n4", "late")
        self.remote = {
            node: [envelope(node, f"{node}-skill-{i}", "2026-08-02T00:00:00Z")
                   for i in range(3)]
            for node in self.config.collect_nodes
        }
        first = [row["source"] for row in self.collect()["published"]]
        self.assertEqual(first, ["n1", "n2", "n3"])
        self.assertEqual(self.read_cursor()["last_source"], "n3")
        second = [row["source"] for row in self.collect()["published"]]
        self.assertEqual(second, ["n4", "late", "n1"])
        self.assertEqual(self.read_cursor()["last_source"], "n1")

    def test_run_that_opens_nothing_still_steps_past_its_start_source(self):
        # #2203: with no PR opened there is no served source; the cursor keeps
        # the pre-#2203 one-step advance so a failing head cannot pin it.
        self.fail_nodes = {"deep", "starved"}
        self.write_cursor("local")  # next run starts at deep
        result = self.collect()
        self.assertEqual(result["published"], [])
        self.assertEqual(self.read_cursor()["last_source"], "deep")

    def test_unknown_cursor_label_falls_back_to_canonical_order(self):
        # A removed or renamed source must not wedge the rotation: the run
        # falls back to the canonical local-first order.
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        self.write_cursor("ghost")
        self.assertEqual(self.collect()["published"][0]["source"], "local")

    def test_source_set_change_keeps_every_valid_source_in_the_cycle(self):
        self.write_cursor("deep")
        self.config.collect_nodes = ("starved",)  # deep removed from the fleet
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        heads = [self.collect()["published"][0]["source"] for _ in range(2)]
        self.assertEqual(heads, ["local", "starved"])

    def test_failed_remote_export_does_not_starve_the_rest(self):
        def explode(node, *, limit, blocked=None):
            if node == "deep":
                raise promotion.PromotionError("remote_export_failed")
            return self.remote[node][:limit]

        self.write_cursor("local")  # next run starts at deep
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        with patch.object(promotion, "_remote_envelopes", side_effect=explode):
            result = self.collect()
        self.assertEqual(result["errors"],
                         [{"source": "deep", "code": "remote_export_failed"}])
        self.assertEqual(result["published"][0]["source"], "starved")

    # -- cursor state contract ----------------------------------------------
    def test_undecodable_cursor_fails_closed(self):
        self.cursor_path.write_text("{not json")
        self.cursor_path.chmod(0o600)
        with self.assertRaises(promotion.PromotionError) as caught:
            self.collect()
        self.assertEqual(caught.exception.code, "collect_cursor_invalid")

    def test_wrong_schema_cursor_fails_closed(self):
        self.write_cursor("deep")
        value = json.loads(self.cursor_path.read_text())
        del value["updated_at"]
        self.cursor_path.write_text(json.dumps(value))
        with self.assertRaises(promotion.PromotionError) as caught:
            self.collect()
        self.assertEqual(caught.exception.code, "collect_cursor_invalid")

    def test_unsafe_cursor_mode_fails_closed(self):
        self.write_cursor("deep")
        self.cursor_path.chmod(0o644)
        with self.assertRaises(promotion.PromotionError) as caught:
            self.collect()
        self.assertEqual(caught.exception.code, "collect_cursor_unsafe")

    def test_dangling_symlink_fails_closed_before_publish_or_ack(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        self.cursor_path.symlink_to(self.cursor_path.with_name("missing-target"))
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), patch.object(promotion, "_publish") as publish:
                with self.assertRaises(promotion.PromotionError) as caught:
                    self.collect(dry_run=dry_run)
                self.assertEqual(caught.exception.code, "collect_cursor_unsafe")
                publish.assert_not_called()
                self.assertEqual(self.acked, [])
                self.assertEqual(self.ledger, [])
                self.assertTrue(self.cursor_path.is_symlink())

    def test_fifo_cursor_rejected_in_bounded_subprocess(self):
        os.mkfifo(self.cursor_path, 0o600)
        code = """
import runpy, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(sys.argv[1]).parent))
promotion = runpy.run_path(sys.argv[1])["promotion"]
try:
    promotion._read_collect_cursor(SimpleNamespace(promotion_state_dir=Path(sys.argv[2])))
except promotion.PromotionError as error:
    assert error.code == "collect_cursor_unsafe"
else:
    raise AssertionError("FIFO accepted")
"""
        result = subprocess.run([sys.executable, "-c", code, __file__,
                                 str(self.config.promotion_state_dir)],
                                capture_output=True, timeout=2)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_fifo_substitution_between_lstat_and_open_is_nonblocking(self):
        self.write_cursor("deep")
        original_open = os.open
        def swapped(path, flags, *args, **kwargs):
            if Path(path) == self.cursor_path:
                self.assertTrue(flags & os.O_NONBLOCK)
                self.cursor_path.rename(self.cursor_path.with_name("saved-cursor"))
                os.mkfifo(self.cursor_path, 0o600)
            return original_open(path, flags, *args, **kwargs)
        with patch.object(promotion.os, "open", side_effect=swapped):
            with self.assertRaises(promotion.PromotionError) as caught:
                promotion._read_collect_cursor(self.config)
        self.assertEqual(caught.exception.code, "collect_cursor_unsafe")

    def test_hardlink_added_during_cursor_read_is_rejected(self):
        self.write_cursor("deep")
        original_read = os.read
        linked = False
        def changed(fd, count):
            nonlocal linked
            if not linked:
                os.link(self.cursor_path, self.cursor_path.with_name("second-link"))
                linked = True
            return original_read(fd, count)
        with patch.object(promotion.os, "read", side_effect=changed):
            with self.assertRaises(promotion.PromotionError) as caught:
                promotion._read_collect_cursor(self.config)
        self.assertEqual(caught.exception.code, "collect_cursor_unsafe")

    def test_cursor_schema_rejects_ambiguous_types_and_duplicate_keys(self):
        valid = {"schema_version": 1, "last_source": "deep", "updated_at": "2026-09-01"}
        invalid = [json.dumps({**valid, "schema_version": value}) for value in (True, 1.0)]
        invalid += [json.dumps({**valid, "updated_at": value}) for value in (None, 3, {}, "")]
        invalid.append('{"schema_version":1,"last_source":"local","last_source":"deep",'
                       '"updated_at":"2026-09-01"}')
        for payload in invalid:
            with self.subTest(payload=payload):
                self.cursor_path.write_text(payload)
                self.cursor_path.chmod(0o600)
                with self.assertRaises(promotion.PromotionError) as caught:
                    self.collect()
                self.assertEqual(caught.exception.code, "collect_cursor_invalid")

    def test_remote_alias_local_rotates_and_acks_the_remote_transport(self):
        self.config.collect_nodes = ("local",)
        self.remote = {"local": [envelope("local", "remote-skill", "2026-08-02T00:00:00Z")]}
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        first = self.collect()
        self.assertEqual(first["published"][0]["source"], "local")
        with patch.object(promotion, "_ack_local") as local_ack:
            second = self.collect()
            local_ack.assert_not_called()
        self.assertTrue(second["ok"])
        self.assertEqual(second["published"][0]["source"], "remote:local")
        self.assertEqual(second["published"][0]["node"], "local")
        self.assertEqual(self.remote["local"], [])
        self.assertEqual(self.read_cursor()["last_source"], "remote:local")
        self.stage_local("local-skill-b", "2026-08-03T00:00:00Z")
        self.assertEqual(self.collect()["published"][0]["source"], "local")

    def assert_cursor_write_failure_preserves_outcomes(self, result):
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"], [{"source": "collect-cursor",
                                            "code": "collect_cursor_write_failed"}])
        self.assertEqual(result["published"][0]["outcome"], "pr-opened")
        self.assertEqual(len(self.acked), 1)
        self.assertEqual(len(self.ledger), 1)

    def test_cursor_temp_write_failure_preserves_completed_outcomes(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        with patch.object(tempfile, "mkstemp", side_effect=OSError("synthetic private path")):
            result = self.collect()
        self.assert_cursor_write_failure_preserves_outcomes(result)
        self.assertFalse(self.cursor_path.exists())

    def test_cursor_post_rename_sync_failure_preserves_completed_outcomes(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        original_fsync = os.fsync
        def fail_directory_sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("synthetic private path")
            return original_fsync(fd)
        with patch.object(os, "fsync", side_effect=fail_directory_sync):
            result = self.collect()
        self.assert_cursor_write_failure_preserves_outcomes(result)
        self.assertEqual(self.read_cursor()["last_source"], "local")
        self.assertEqual(stat.S_IMODE(self.cursor_path.stat().st_mode), 0o600)

    def test_unconfirmed_directory_sync_is_not_reported_as_success(self):
        import errno
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        original_fsync = os.fsync
        def unsupported_directory_sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "unsupported directory sync")
            return original_fsync(fd)
        with patch.object(os, "fsync", side_effect=unsupported_directory_sync):
            result = self.collect()
        self.assert_cursor_write_failure_preserves_outcomes(result)

    def test_unsafe_cursor_created_during_publish_is_not_overwritten(self):
        def publish(config, candidate, *, created_at):
            self.cursor_path.symlink_to(self.cursor_path.with_name("missing-target"))
            return {"outcome": "pr-opened", "branch": "skill-intake/x"}
        with patch.object(promotion, "_publish", side_effect=publish):
            result = self.collect()
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"], [{"source": "collect-cursor",
                                            "code": "collect_cursor_unsafe"}])
        self.assertEqual(len(result["published"]), 1)
        self.assertEqual(len(self.acked), 1)
        self.assertTrue(self.cursor_path.is_symlink())

    def test_dry_run_neither_writes_cursor_nor_acks(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        result = self.collect(dry_run=True)
        self.assertTrue(result["published"])
        self.assertEqual({row["outcome"] for row in result["published"]},
                         {"would-open-private-intake-pr"})
        self.assertEqual(self.acked, [])
        self.assertEqual(self.ledger, [])
        self.assertFalse(self.cursor_path.exists())

    def test_dry_run_advances_nothing(self):
        self.write_cursor("local")
        before = self.cursor_path.read_text()
        self.collect(dry_run=True)
        self.assertEqual(self.cursor_path.read_text(), before)

    def test_lock_contention_reports_locked_and_writes_nothing(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        with promotion._secure_fs.flock_guard(
                self.config.promotion_state_dir / "promotion.lock",
                owner_id=os.geteuid(), exact_mode=0o600):
            result = promotion._collect(self.config, dry_run=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "locked")
        self.assertEqual(result["published"], [])
        self.assertFalse(self.cursor_path.exists())
        self.assertEqual(self.acked, [])

    def test_lock_wait_timeout_fails_visibly_and_writes_nothing(self):
        # #2232: a caller that asked to wait must not see an ok-looking no-op.
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        with promotion._secure_fs.flock_guard(
                self.config.promotion_state_dir / "promotion.lock",
                owner_id=os.geteuid(), exact_mode=0o600):
            started = time.monotonic()
            result = promotion._collect(self.config, dry_run=False, lock_wait=1)
            waited = time.monotonic() - started
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "lock_timeout")
        self.assertEqual(result["status"], "locked")
        self.assertEqual(result["lock_wait_sec"], 1)
        self.assertGreaterEqual(waited, 0.9)
        self.assertEqual(result["published"], [])
        self.assertFalse(self.cursor_path.exists())
        self.assertEqual(self.acked, [])

    def test_lock_wait_acquires_once_holder_releases(self):
        # #2232: a short overlap (the field case held the lock ~17 s) is
        # absorbed: the waiter takes the lock after release and runs normally.
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        lock_path = self.config.promotion_state_dir / "promotion.lock"
        held = threading.Event()
        release = threading.Event()

        def holder():
            with promotion._secure_fs.flock_guard(lock_path, owner_id=os.geteuid(), exact_mode=0o600):
                held.set()
                release.wait(10)

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(held.wait(10))
            threading.Timer(0.3, release.set).start()
            result = promotion._collect(self.config, dry_run=False, lock_wait=10)
        finally:
            release.set()
            thread.join(10)
        self.assertTrue(result["ok"])
        self.assertNotEqual(result.get("status"), "locked")
        self.assertNotIn("code", result)

    def test_run_lock_wait_timeout_fails_visibly(self):
        with promotion._secure_fs.flock_guard(
                self.config.promotion_state_dir / "promotion.lock",
                owner_id=os.geteuid(), exact_mode=0o600):
            result = promotion._execute(self.config, dry_run=False, lock_wait=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "lock_timeout")
        self.assertEqual(result["mode"], "run")
        self.assertEqual(result["staged"], [])

    # -- publish / ACK outcome bookkeeping ----------------------------------
    def test_publish_error_is_reported_and_source_not_acked(self):
        # The whole interleave is attempted until max_prs successes, so every
        # source reports its own failure and nothing is acked.
        self.fail_nodes = {"publisher", "deep", "starved"}
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        result = self.collect()
        self.assertFalse(result["ok"])
        self.assertEqual(
            [(row["source"], row["code"]) for row in result["errors"]],
            [("local", "git_push_rejected"),
             ("deep", "git_push_rejected"),
             ("starved", "git_push_rejected")])
        self.assertEqual(result["published"], [])
        self.assertEqual(self.acked, [])
        self.assertEqual(self.ledger, [])
        # The envelope stays pending in the outbox for the next rotation of
        # its source.
        self.assertEqual(len(list(self.outbox.glob("*.json"))), 1)
        self.assertEqual(len(list(self.sent.glob("*.json"))), 0)
        self.assertEqual(self.read_cursor()["last_source"], "local")

    def test_publish_error_does_not_starve_later_sources_in_the_run(self):
        self.fail_nodes = {"deep"}
        self.write_cursor("local")  # next run starts at deep
        result = self.collect()
        self.assertFalse(result["ok"])
        self.assertEqual(result["published"][0]["source"], "starved")
        self.assertEqual(
            [(row["source"], row["code"]) for row in result["errors"]],
            [("deep", "git_push_rejected")])

    def test_local_ack_failure_is_reported_and_not_hidden(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        self.enterContext(patch.object(promotion, "_ack_local", return_value=False))
        result = self.collect()
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"],
                         [{"source": "local", "name": "local-skill-a",
                           "code": "local_ack_failed"}])

    def test_remote_ack_failure_is_reported_and_not_hidden(self):
        def explode(node, transport_id):
            raise promotion.PromotionError("remote_ack_failed")

        self.enterContext(patch.object(promotion, "_remote_ack", side_effect=explode))
        result = self.collect()
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["code"], "remote_ack_failed")
        # The envelope was NOT consumed from the remote: it must be retried.
        self.assertEqual(len(self.remote["deep"]), 2)

    def test_successful_collect_acks_and_records_the_ledger(self):
        self.stage_local("local-skill-a", "2026-08-01T00:00:00Z")
        result = self.collect()
        self.assertTrue(result["ok"])
        self.assertEqual(result["published"][0]["outcome"], "pr-opened")
        self.assertEqual(self.acked, [("local", result["published"][0]["transport_id"])])
        self.assertEqual([row["outcome"] for row in self.ledger], ["pr-opened"])

    def test_existing_pr_is_acked_and_recorded(self):
        self.enterContext(patch.object(
            promotion, "_publish",
            side_effect=lambda config, candidate, *, created_at:
            {"outcome": "existing-pr", "branch": "skill-intake/x",
             "url": "https://github.com/example/example/pull/7"}))
        result = self.collect()
        self.assertTrue(result["ok"])
        self.assertEqual([row["outcome"] for row in result["published"]],
                         ["existing-pr", "existing-pr"])
        # Every admitted envelope whose PR already exists is acknowledged.
        self.assertEqual({source for source, _ in self.acked}, {"deep", "starved"})
        self.assertEqual([row["outcome"] for row in self.ledger],
                         ["existing-pr", "existing-pr"])

    def test_wrong_node_envelope_is_a_per_source_error_not_a_crash(self):
        def liar(node, *, limit, blocked=None):
            if node != "deep":
                return self.remote[node][:limit]
            # Self-consistent envelope claiming a different node than the SSH
            # alias it was exported from.
            return [envelope("someoneelse", "impostor-skill", "2026-08-02T00:00:00Z")]

        self.enterContext(patch.object(promotion, "_remote_envelopes", side_effect=liar))
        result = self.collect()
        self.assertFalse(result["ok"])
        self.assertIn({"source": "deep", "code": "remote_node_mismatch"},
                      result["errors"])
        self.assertEqual([row["source"] for row in result["published"] if row["source"] == "deep"],
                         [])

    def test_malformed_remote_envelope_is_a_per_source_error(self):
        def garbage(node, *, limit, blocked=None):
            return [{"schema_version": 1, "not": "an envelope"}]

        self.enterContext(patch.object(promotion, "_remote_envelopes", side_effect=garbage))
        result = self.collect()
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["source"], "deep")
        self.assertNotEqual(result["errors"][0]["code"], "remote_export_failed")


if __name__ == "__main__":
    unittest.main()
