import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from src.agent.reporter import Reporter, RunReport


class ReporterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "reports"
        self.reporter = Reporter(self.root)
        self.report = RunReport(
            run_id=uuid4().hex, talker="../群聊/🍃", started_at=50, ended_at=70,
            reason="主人发言，已交还会话。", decisions=['  改地址？\n## 效果\n<script>"</script>'],
            replies=["周六见。", "我查一下。"], incoming_count=3, cancelled_count=1,
            confirmed_count=1,
        )

    def test_markdown_sections_and_exact_text_survive_restart(self):
        path = self.reporter.save(self.report)
        self.assertTrue(path.resolve().is_relative_to(self.root.resolve()))
        content = path.read_text(encoding="utf-8")
        self.assertEqual([line for line in content.splitlines() if line.startswith("## ")],
                         ["## 等您定的事", "## 回了什么", "## 效果"])
        self.assertIn('    ## 效果\n    <script>"</script>', content)
        self.assertIn("其中已回库确认 1 条，已取消 1 条，待确认 0 条", content)
        self.assertEqual(Reporter(self.root).list_reports(), [self.report])

    def test_newest_first_and_memory_scoped_to_conversation(self):
        older = replace(self.report, run_id=uuid4().hex, ended_at=60)
        other = replace(self.report, run_id=uuid4().hex, talker="另一个群", ended_at=80)
        for report in (other, self.report, older):
            self.reporter.save(report)
        self.assertEqual(self.reporter.list_reports(), [other, self.report, older])
        self.assertEqual(self.reporter.recent(self.report.talker, 1), [self.report])
        self.assertEqual(self.reporter.recent("全新的会话"), [])
        self.assertEqual(self.reporter.recent(self.report.talker, 0), [])

    def test_retry_and_concurrent_archiving_publish_one_original(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(self.reporter.save, [self.report] * 8))
        self.assertEqual(len(set(paths)), 1)
        self.reporter.save(replace(self.report, ended_at=80))
        self.assertEqual(self.reporter.list_reports(), [self.report])
        self.assertEqual(list(paths[0].parent.iterdir()), paths[:1])

    def test_failure_before_publication_can_be_retried(self):
        with patch("src.agent.reporter.os.link", side_effect=OSError("磁盘已满")):
            with self.assertRaises(OSError):
                self.reporter.save(self.report)
        self.assertEqual(self.reporter.list_reports(), [])
        self.assertFalse(any(path.is_file() for path in self.root.rglob("*")))
        self.reporter.save(self.report)
        self.assertEqual(self.reporter.list_reports(), [self.report])

    def test_queued_entries_and_empty_report(self):
        report = replace(self.report, decisions=[], replies=[], confirmed_count=0, cancelled_count=0)
        self.assertIn("没有待决定事项。", report.markdown())
        self.assertIn("没有回复入队。", report.markdown())
        pending = replace(report, replies=["还有一张工单。"])
        self.assertIn("已回库确认 0 条，已取消 0 条，待确认 1 条", pending.markdown())

    def test_each_reply_status_and_older_archive_without_statuses(self):
        report = replace(self.report, reply_statuses=["recorded", "cancelled"])
        path = self.reporter.save(report)
        self.assertIn("已回库\n\n    周六见。", path.read_text())
        self.assertIn("已取消\n\n    我查一下。", path.read_text())
        self.assertEqual(self.reporter.recent(report.talker), [report])
        lines = path.read_text().splitlines()
        front = json.loads(lines[1])
        del front["reply_statuses"]
        lines[1] = json.dumps(front)
        path.write_text("\n".join(lines))
        self.assertEqual(self.reporter.recent(report.talker), [self.report])

    def test_desktop_sender_statuses_are_reported(self):
        # 真发由 src/rpa 执行，工单终态是 delivered/blocked/unconfirmed 等；不得让服务启动失败。
        report = replace(self.report, reply_statuses=["delivered", "blocked"],
                         cancelled_count=0, confirmed_count=1)
        text = self.reporter.save(report).read_text()
        self.assertIn("已送达\n\n    周六见。", text)
        self.assertIn("已拦截未发出\n\n    我查一下。", text)
        with self.assertRaises(ValueError):
            replace(self.report, reply_statuses=["delivered", "某种新状态"])

    def test_unrelated_and_corrupt_notes_do_not_hide_valid_reports(self):
        path = self.reporter.save(self.report)
        path.with_name("备注.md").write_text("# 我的工作笔记")
        broken = path.with_name(f"{uuid4().hex}.md")
        broken.write_text("---\n{私密的损坏内容}\n---")
        with self.assertLogs("src.agent.reporter", level="WARNING") as logs:
            self.assertEqual(self.reporter.list_reports(), [self.report])
            self.assertEqual(self.reporter.recent(self.report.talker), [self.report])
        self.assertEqual(len(logs.output), 2)
        self.assertIn(broken.name, logs.output[0])
        self.assertNotIn("私密", str(logs.output))

    def test_run_id_cannot_escape_the_archive(self):
        with self.assertRaises(ValueError):
            self.reporter.save(replace(self.report, run_id="../../other"))
        self.assertFalse(self.root.exists())
