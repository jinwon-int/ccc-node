#!/usr/bin/env python3
"""A successful run that asks the owner something is not filed as an `info` notice.

The card of a scheduled run sat in the 09:00 digest queue while its owner was
told an answer was awaited: the report was a success, so the record was `info`.
"""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_cron
import agent_cron_question as aq

CARD = "**[답변 필요]** 하나만 선택\n1. (권장) 다시 게시\n2. 보류"
REPORT = "## 게시하지 않음: 답이 필요합니다\n\n설명\n\n" + CARD
SECRET = "ghp_" + "Q" * 36


class QuestionTextTest(unittest.TestCase):
    def setUp(self):
        self.scan = agent_cron._scan_question
        self.assertIsNotNone(self.scan, "the bridge's question grammar must load")

    def fp(self, text):
        return (self.scan(text) or {}).get("fp")

    def test_card_and_direct_question_are_found_and_end_with_the_task(self):
        for report in (REPORT, "상태를 확인했습니다.\n\n**[직접 답변]** 처리 상태를 알려 주세요."):
            text = aq.question_text(report, "task-a", self.scan)
            self.assertTrue(text.startswith(report))
            self.assertTrue(text.endswith("예약 작업: `task-a`"))
            self.assertEqual(self.fp(text), self.fp(report))

    def test_no_question(self):
        for report in ("", None, "끝났습니다.\n1. 하나\n2. 둘", "[답변 필요] 카드는 없습니다.",
                       "```\n" + CARD + "\n```"):
            self.assertIsNone(aq.question_text(report, "t", self.scan))
        self.assertIsNone(aq.question_text(REPORT, "t", None), "no grammar: ordinary notice")

    def test_long_report_keeps_its_beginning_and_the_whole_card(self):
        text = aq.question_text("## 제목\n" + "가나다 " * 3000 + "\n" + CARD, "t", self.scan)
        self.assertLessEqual(len(text), aq.QUESTION_TEXT_LIMIT)
        self.assertTrue(text.startswith("## 제목\n"))
        self.assertIn(aq.CUT_MARK, text)
        self.assertIn(CARD, text)

    def test_long_text_after_the_card_is_cut_not_the_card(self):
        text = aq.question_text("## 제목\n" + CARD + "\n\n" + "뒷글 " * 3000, "t", self.scan)
        self.assertLessEqual(len(text), aq.QUESTION_TEXT_LIMIT)
        self.assertEqual(self.fp(text), self.fp(CARD))

    def test_open_fence_in_the_kept_beginning_does_not_swallow_the_card(self):
        text = aq.question_text("```\n" + "x\n" * 4000 + "```\n" + CARD, "t", self.scan)
        self.assertEqual(self.fp(text), self.fp(CARD))

    def test_card_longer_than_the_limit_is_not_cut(self):
        card = "**[답변 필요]** 하나만 선택\n1. " + "가" * 4000 + "\n2. 나"
        self.assertIsNone(aq.question_text(card, "t", self.scan))


class QuestionSpoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-cron-question-"))
        self._env = {k: os.environ.get(k) for k in (
            "CCC_PUSH_SPOOL", "CCC_AGENT_CRON_PUSH_SPOOL", "CCC_AGENT_CRON_FULL_OUTPUT_DIR",
            "CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS")}
        os.environ.pop("CCC_AGENT_CRON_PUSH_SPOOL", None)
        os.environ["CCC_PUSH_SPOOL"] = str(self.tmp / "spool")
        os.environ["CCC_AGENT_CRON_FULL_OUTPUT_DIR"] = str(self.tmp / "full")

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def spool(self, stdout, status="success", task=None):
        result = agent_cron.write_owner_spool(
            task or {"notify": "owner"}, "task", "task-1", "2026-12-28T04:00:00Z", status,
            {"exitCode": 0 if status == "success" else 1, "stdout": stdout, "stderr": ""}, None)
        return result, [json.loads(p.read_text(encoding="utf-8"))
                        for p in sorted((self.tmp / "spool").glob("*.json"))]

    def test_success_with_a_question_is_one_owner_room_record(self):
        result, (record,) = self.spool(REPORT)
        self.assertEqual(result["delivery"], "spooled")
        self.assertEqual((record["event"], record["tier"], record["ownerRoom"]),
                         ("AgentCronQuestion", "notice", True))
        self.assertTrue(record["text"].startswith("## 게시하지 않음"))
        self.assertNotIn("execution status=", record["text"])

    def test_card_past_the_notice_cut_survives_and_is_redacted(self):
        _, (record,) = self.spool("## 제목\n" + "설명 " * 500 + SECRET + "\n" + CARD)
        self.assertIn(CARD, record["text"])
        self.assertNotIn(SECRET, record["text"])

    def test_everything_else_keeps_its_ordinary_notice(self):
        os.environ["CCC_AGENT_CRON_NOTIFY_ALLOWED_CHATS"] = "-100"
        cases = (("끝났습니다.", "success", None, "info"), (REPORT, "failed", None, "action"),
                 (REPORT, "success", {"notify": "telegram-chat", "notifyChatId": "-100"}, "info"))
        for stdout, status, task, tier in cases:
            with self.subTest(status=status, task=task):
                shutil.rmtree(self.tmp / "spool", ignore_errors=True)
                _, (record,) = self.spool(stdout, status, task)
                self.assertEqual((record["event"], record["tier"]), ("AgentCronRun", tier))
                self.assertNotIn("ownerRoom", record)

    def test_on_failure_mode_still_skips_a_success(self):
        result, records = self.spool(REPORT, task={"notify": "owner-on-failure"})
        self.assertEqual((result["delivery"], records), ("skipped-success", []))


if __name__ == "__main__":
    unittest.main()
