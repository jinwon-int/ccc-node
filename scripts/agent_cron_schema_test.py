#!/usr/bin/env python3
"""Contract tests for the agent-cron schema and import boundary (#347)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

from agent_cron_schema import load_schema, validate_store  # noqa: E402
from agent_cron_repository import load_doc, write_doc  # noqa: E402


def valid_store() -> dict[str, object]:
    return {
        "version": 1,
        "tasks": [
            {
                "id": "daily",
                "schedule": "0 0 * * *",
                "prompt": "Summarize safely",
                "enabled": True,
                "notify": "none",
            }
        ],
    }


class SchemaContractTests(unittest.TestCase):
    def test_checked_in_schema_accepts_valid_store(self) -> None:
        self.assertEqual(validate_store(valid_store()), [])
        self.assertEqual(load_schema()["$id"], (
            "https://github.com/jinwon-int/ccc-node/"
            "schemas/agent-cron-task-store.schema.json"
        ))

    def test_task_without_notify_is_legal_and_needs_no_chat_id(self) -> None:
        # Regression: the notifyChatId conditional's `if` lacked
        # `required: ["notify"]`, so a task that simply omitted notify
        # (schema default "none") satisfied the guard and the whole store
        # failed closed with "notifyChatId is required" — bricking every
        # CLI command over a hand-edited or externally generated store.
        store = valid_store()
        del store["tasks"][0]["notify"]  # type: ignore[union-attr,index]
        self.assertEqual(validate_store(store), [])

    def test_chat_notify_still_requires_chat_id(self) -> None:
        store = valid_store()
        store["tasks"][0]["notify"] = "telegram-chat"  # type: ignore[index]
        self.assertTrue(
            any("notifyChatId is required" in error for error in validate_store(store))
        )

    def test_unknown_fields_fail_closed_at_every_object_boundary(self) -> None:
        cases = []
        root = valid_store()
        root["surprise"] = True
        cases.append((root, "surprise"))

        task = valid_store()
        task["tasks"][0]["surprise"] = True  # type: ignore[index]
        cases.append((task, "tasks[0].surprise"))

        policy = valid_store()
        policy["tasks"][0]["retryPolicy"] = {"surprise": 1}  # type: ignore[index]
        cases.append((policy, "tasks[0].retryPolicy.surprise"))

        for payload, path in cases:
            with self.subTest(path=path):
                self.assertTrue(any(path in error for error in validate_store(payload)))

    def test_missing_type_enum_and_boundaries_match_schema(self) -> None:
        cases = (
            ("missing", lambda task: task.pop("prompt"), "tasks[0].prompt"),
            ("type", lambda task: task.__setitem__("enabled", 1), "tasks[0].enabled"),
            ("enum", lambda task: task.__setitem__("notify", "channel"), "tasks[0].notify"),
            ("minimum", lambda task: task.__setitem__("maxCatchup", 0), "tasks[0].maxCatchup"),
            ("maximum", lambda task: task.__setitem__("maxCatchup", 101), "tasks[0].maxCatchup"),
            ("max-runs-minimum", lambda task: task.__setitem__("maxRuns", 0), "tasks[0].maxRuns"),
            ("run-count-minimum", lambda task: task.__setitem__("runCount", -1), "tasks[0].runCount"),
            ("not-before-type", lambda task: task.__setitem__("notBefore", 1), "tasks[0].notBefore"),
            ("pattern", lambda task: task.__setitem__("id", "bad id"), "tasks[0].id"),
            ("blank", lambda task: task.__setitem__("prompt", "   "), "tasks[0].prompt"),
        )
        for name, mutate, path in cases:
            payload = copy.deepcopy(valid_store())
            mutate(payload["tasks"][0])  # type: ignore[index]
            with self.subTest(name=name):
                self.assertTrue(any(path in error for error in validate_store(payload)))

    def test_duplicate_ids_are_rejected_as_store_semantics(self) -> None:
        payload = valid_store()
        payload["tasks"].append(copy.deepcopy(payload["tasks"][0]))  # type: ignore[union-attr,index]
        self.assertIn("duplicate task id: daily", validate_store(payload))

    def test_payload_semantics_fail_closed(self) -> None:
        store = valid_store()
        task = store["tasks"][0]

        task["payload"] = {"kind": "command"}
        self.assertIn(
            "tasks[0].payload.argv is required for kind 'command'",
            validate_store(store),
        )

        task["payload"] = {"kind": "command", "argv": ["sh", "-c", "true"],
                           "model": "m"}
        self.assertIn(
            "tasks[0].payload.model is not allowed for kind 'command'",
            validate_store(store),
        )

        task["payload"] = {"kind": "prompt", "argv": ["sh"]}
        self.assertIn(
            "tasks[0].payload.argv is not allowed for kind 'prompt'",
            validate_store(store),
        )

        task["payload"] = {"kind": "command", "argv": ["sh", "-c", "true"],
                           "cwd": "/tmp", "timeoutSec": 30,
                           "outputMaxBytes": 4096}
        self.assertEqual(validate_store(store), [])
        task["payload"] = {"kind": "prompt", "model": "claude-test",
                           "timeoutSec": 60}
        self.assertEqual(validate_store(store), [])

    def test_repository_uses_same_validator_for_reads_and_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.json"
            write_doc(path, valid_store())
            loaded, errors = load_doc(path)
            self.assertEqual(errors, [])
            self.assertEqual(loaded, valid_store())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

            invalid = valid_store()
            invalid["unknown"] = True
            with self.assertRaisesRegex(ValueError, "unknown"):
                write_doc(path, invalid)
            self.assertEqual(load_doc(path)[0], valid_store())


class DeadlineFieldTests(unittest.TestCase):
    """deadline / trackingIssue / onEnd and the fields the end handling owns (#3102)."""

    DEADLINE = "2026-12-08T23:59:00+09:00"
    ISSUE = "example-org/example-repo#12"

    def errors(self, **fields: object) -> list[str]:
        store = valid_store()
        store["tasks"][0].update(fields)  # type: ignore[index,union-attr]
        return validate_store(store)

    def test_accepted_shapes(self) -> None:
        cases = (
            {"deadline": self.DEADLINE},
            {"deadline": "2026-12-08T14:59Z"},
            {"deadline": "2026-12-08T14:59:30-05:00", "onEnd": "none"},
            {"onEnd": "none"},
            {"deadline": self.DEADLINE, "trackingIssue": self.ISSUE, "onEnd": "report"},
            {"deadline": self.DEADLINE, "trackingIssue": "o/r.name_x#1", "onEnd": "none"},
            {"deadline": self.DEADLINE, "trackingIssue": self.ISSUE, "onEnd": "report",
             "enabled": False, "endedAt": "2026-12-08T15:00:00Z",
             "endReportedAt": "2026-12-08T15:00:00Z", "endReportAttempts": 1},
            {"deadline": self.DEADLINE, "endedAt": None, "endReportedAt": None},
            # The reservation comment's state (#3102 stage 2).
            {"deadline": self.DEADLINE, "trackingIssue": self.ISSUE, "onEnd": "none",
             "reservationDeadline": "2026-12-08T14:59:00Z",
             "reservationRequestedAt": "2026-12-01T00:00:00Z"},
            {"deadline": self.DEADLINE, "trackingIssue": self.ISSUE, "onEnd": "report",
             "reservationDeadline": "2026-12-08T14:59:00Z",
             "reservationRequestedAt": "2026-12-01T00:00:00Z",
             "reservationPostedAt": "2026-12-01T00:01:00Z", "reservationAttempts": 1},
            {"reservationDeadline": None, "reservationRequestedAt": None,
             "reservationPostedAt": None, "reservationAttempts": 0},
        )
        for fields in cases:
            with self.subTest(fields=fields):
                self.assertEqual(self.errors(**fields), [])

    def test_deadline_must_be_an_absolute_instant(self) -> None:
        for value in (
            "2026-12-08T23:59:00",          # naive: whose midnight?
            "2026-12-08 23:59:00+09:00",    # space separator
            "2026-12-08T23:59:00+0900",     # offset without a colon
            "2026-12-08",                   # a date is not an instant
            "2026-12-08T23:59:00+09:00\n",  # `$` alone would accept this
            "2026-02-30T00:00:00+09:00",    # no such day
            "2026-12-08T23:59:00+25:00",    # no such offset
            "tomorrow", "", 1765205940, None,
        ):
            with self.subTest(value=value):
                self.assertTrue(any("tasks[0].deadline" in error
                                    for error in self.errors(deadline=value)))

    def test_tracking_issue_must_be_owner_repo_number(self) -> None:
        for value in (
            "example-org/example-repo", "example-repo#12", "#12", "example-org/example-repo#0",
            "example-org/example-repo#abc", "example-org/example-repo#12 ",
            "example-org/example-repo#12\n", "example-org/..#12", "-org/example-repo#12",
            "https://github.com/example-org/example-repo/issues/12", "a/b/c#1", "", 12,
        ):
            with self.subTest(value=value):
                errors = self.errors(deadline=self.DEADLINE, trackingIssue=value, onEnd="report")
                self.assertTrue(any("tasks[0].trackingIssue" in error for error in errors))

    def test_report_needs_a_deadline_and_an_issue(self) -> None:
        self.assertIn("tasks[0].trackingIssue is required",
                      self.errors(deadline=self.DEADLINE, onEnd="report"))
        self.assertIn("tasks[0].deadline is required",
                      self.errors(trackingIssue=self.ISSUE, onEnd="report"))
        both = self.errors(onEnd="report")
        self.assertIn("tasks[0].deadline is required", both)
        self.assertIn("tasks[0].trackingIssue is required", both)

    def test_tracking_issue_must_say_what_the_end_does(self) -> None:
        # Naming an issue and forgetting `onEnd` would end the task in
        # silence — the incident this feature exists for.
        self.assertIn("tasks[0].onEnd is required",
                      self.errors(deadline=self.DEADLINE, trackingIssue=self.ISSUE))

    def test_on_end_and_end_state_are_bounded(self) -> None:
        cases = (
            ({"onEnd": "email"}, "tasks[0].onEnd"),
            ({"onEnd": True}, "tasks[0].onEnd"),
            ({"endedAt": 1}, "tasks[0].endedAt"),
            ({"endReportedAt": 1}, "tasks[0].endReportedAt"),
            ({"endReportAttempts": -1}, "tasks[0].endReportAttempts"),
            ({"endReportAttempts": "1"}, "tasks[0].endReportAttempts"),
            ({"reservationDeadline": 1}, "tasks[0].reservationDeadline"),
            ({"reservationRequestedAt": 1}, "tasks[0].reservationRequestedAt"),
            ({"reservationPostedAt": True}, "tasks[0].reservationPostedAt"),
            ({"reservationAttempts": -1}, "tasks[0].reservationAttempts"),
            ({"reservationAttempts": 1001}, "tasks[0].reservationAttempts"),
            ({"reservationAttempts": "1"}, "tasks[0].reservationAttempts"),
            ({"reservationAttempts": True}, "tasks[0].reservationAttempts"),
            ({"reservationIssue": "o/r#1"}, "tasks[0].reservationIssue is not allowed"),
        )
        for fields, path in cases:
            with self.subTest(fields=fields):
                self.assertTrue(any(path in error for error in self.errors(**fields)))

    def test_schema_patterns_are_the_ones_the_parser_enforces(self) -> None:
        import agent_cron_lib

        properties = load_schema()["properties"]["tasks"]["items"]["properties"]
        self.assertEqual(properties["deadline"]["pattern"], agent_cron_lib.DEADLINE_PATTERN)
        self.assertEqual(properties["trackingIssue"]["pattern"],
                         agent_cron_lib.TRACKING_ISSUE_PATTERN)

    def test_invalid_deadline_cannot_be_written(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.json"
            store = valid_store()
            store["tasks"][0]["deadline"] = "2026-12-08T23:59:00"  # type: ignore[index]
            with self.assertRaisesRegex(ValueError, "deadline"):
                write_doc(path, store)
            self.assertFalse(path.exists())


class ImportBoundaryTests(unittest.TestCase):
    def test_import_has_no_dispatch_output_or_environment_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            probe = (
                "import json, os; "
                "before=dict(os.environ); import agent_cron; "
                "print(json.dumps({'changed': before != dict(os.environ), "
                "'has_main': callable(agent_cron.main)}))"
            )
            env = {"HOME": home, "PATH": os.environ.get("PATH", "")}
            completed = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=HERE,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            json.loads(completed.stdout),
            {"changed": False, "has_main": True},
        )


if __name__ == "__main__":
    unittest.main()
