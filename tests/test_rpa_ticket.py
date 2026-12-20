import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from src.rpa.ticket import TicketQueue
from src.server.store import Store


class TicketQueueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "account.db"
        self.store = self.enterContext(closing(Store(self.path)))
        self.queue = TicketQueue(self.store)

    def test_ai_drafted_tickets_are_never_claimed(self):
        run_id, _ = self.store.start_run("filehelper", "send1")
        ai = self.store.enqueue_ai(run_id, "AI 草稿")
        self.assertIsNotNone(ai)
        self.assertFalse(self.queue.has_queued())
        self.assertIsNone(self.queue.run_one(self.fail))
        manual, _ = self.store.enqueue("filehelper", "人工", "manual-1")
        self.assertEqual(self.queue.run_one(lambda claim: "blocked")["ticket_id"], manual["ticket_id"])

    def test_has_queued_peeks_without_claiming(self):
        self.assertFalse(self.queue.has_queued())
        ticket, _ = self.store.enqueue("filehelper", "文本", "peek")
        self.assertTrue(self.queue.has_queued())
        self.assertTrue((self.queue.directory / f"{ticket['ticket_id']}.queued").exists())
        self.queue.run_one(lambda claim: "blocked")
        self.assertFalse(self.queue.has_queued())

    def test_claim_and_terminal_receipt_are_idempotent_even_on_http_retry(self):
        for status in ("delivered", "unconfirmed", "blocked", "dry_run"):
            with self.subTest(status=status):
                ticket, _ = self.store.enqueue("filehelper", "文本", status)
                queued = self.queue.directory / f"{ticket['ticket_id']}.queued"
                taken = queued.with_suffix(".taken")
                self.assertEqual(json.loads(queued.read_text()), ticket)

                def execute(claim):
                    self.assertEqual(claim, {**ticket, "status": "taken"})
                    self.assertFalse(queued.exists())
                    self.assertEqual(json.loads(taken.read_text()), ticket)
                    return status

                receipt = self.queue.run_one(execute)
                self.assertEqual(receipt, {**ticket, "status": status})
                self.assertEqual(self.store.enqueue("filehelper", "文本", status), (receipt, False))
                self.assertFalse(taken.exists())
                self.assertFalse(queued.exists())
                self.assertIsNone(self.queue.run_one(self.fail))
        self.assertEqual(
            [t["status"] for t in self.store.pending("filehelper", 10)],
            ["unconfirmed", "blocked", "dry_run"],
        )

    def test_crash_between_rename_and_sql_commit_recovers_as_unconfirmed(self):
        ticket, _ = self.store.enqueue("filehelper", "文本", "crash")
        queued = self.queue.directory / f"{ticket['ticket_id']}.queued"
        queued.rename(queued.with_suffix(".taken"))
        with self.assertLogs("src.rpa.ticket", level="WARNING"):
            reopened = self.enterContext(closing(Store(self.path)))
        self.assertEqual(reopened.enqueue("filehelper", "文本", "crash")[0]["status"], "unconfirmed")
        self.assertIsNone(TicketQueue(reopened).run_one(self.fail))

    def test_orphan_evidence_survives_recovery_and_blocks_later_id_reuse(self):
        taken = self.queue.directory / "1.taken"
        with self.assertLogs("src.rpa.ticket", level="WARNING"):
            for evidence in (b"original bytes", b"second copy"):
                taken.write_bytes(evidence)
                self.assertIsNone(self.queue.run_one(self.fail))
                self.assertFalse(taken.exists())
        archived = list(self.queue.directory.glob("*.unconfirmed"))
        self.assertCountEqual([path.read_bytes() for path in archived], [b"original bytes", b"second copy"])
        self.assertEqual(taken.with_suffix(".unconfirmed").read_bytes(), b"original bytes")
        self.assertEqual(self.store.pending("filehelper", 10), [])
        self.store.enqueue("filehelper", "复用了编号", "reused")
        second, _ = self.store.enqueue("filehelper", "新任务", "fresh")
        execute = Mock(return_value="dry_run")
        with self.assertLogs("src.rpa.ticket", level="WARNING"):
            self.assertEqual(self.queue.run_one(execute)["ticket_id"], second["ticket_id"])
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[0]["cid"], "fresh")
        self.assertEqual(self.store.enqueue("filehelper", "复用了编号", "reused")[0]["status"], "unconfirmed")
        self.assertIsNone(self.queue.run_one(self.fail))

    def test_worker_process_exit_and_competing_worker_cannot_send_again(self):
        self.store.enqueue("filehelper", "文本", "killed")
        other_account = self.enterContext(closing(Store(self.root / "other.db")))
        other_account.enqueue("filehelper", "另一账号", "two")
        # 子进程进入执行点后改由父进程检查数据库和共享的桌面锁。
        script = """
import os, sys
from src.rpa.ticket import TicketQueue
from src.server.store import Store

def execute(ticket):
    print(ticket["status"], flush=True)
    input()
    os._exit(7)

TicketQueue(Store(sys.argv[1])).run_one(execute)
"""
        before = self.store.data_version()
        with subprocess.Popen(
            [sys.executable, "-c", script, str(self.path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as worker:
            try:
                self.assertEqual(worker.stdout.readline().strip(), "taken")
                self.assertNotEqual(self.store.data_version(), before)
                with closing(Store(self.path)) as observer:
                    self.assertEqual(observer.pending("filehelper", 1)[0]["status"], "taken")
                    self.assertIsNone(TicketQueue(observer).run_one(self.fail))
                self.assertIsNone(TicketQueue(other_account).run_one(self.fail))
                self.assertEqual(other_account.pending("filehelper", 1)[0]["status"], "queued")
            finally:
                worker.communicate(input="\n", timeout=10)
        self.assertEqual(worker.returncode, 7)
        with self.assertLogs("src.rpa.ticket", level="WARNING"):
            self.assertIsNone(self.queue.run_one(self.fail))
        self.assertEqual(self.store.pending("filehelper", 1)[0]["status"], "unconfirmed")

    def test_missing_marker_for_taken_row_is_never_recreated_as_queued(self):
        self.store.enqueue("filehelper", "文本", "partial-finish")
        with self.store.transaction() as db:
            db.execute("UPDATE tickets SET status = 'taken'")
        (self.queue.directory / "1.queued").unlink()
        with self.assertLogs("src.rpa.ticket", level="WARNING"):
            self.assertIsNone(self.queue.run_one(self.fail))
        self.assertEqual(self.store.pending("filehelper", 1)[0]["status"], "unconfirmed")

    def test_loads_old_queued_row_and_seals_callback_exception(self):
        with self.store.transaction() as db:
            db.execute(
                """INSERT INTO tickets (cid, talker, content, timestamp, created_ns)
                   VALUES ('legacy', 'filehelper', '文本', 1, 1000000000)"""
            )
        failed = Mock(side_effect=RuntimeError("模拟点击后断线"))
        with self.assertRaisesRegex(RuntimeError, "断线"):
            self.queue.run_one(failed)
        failed.assert_called_once()
        self.assertEqual(failed.call_args.args[0]["cid"], "legacy")
        self.assertEqual(self.store.pending("filehelper", 1)[0]["status"], "unconfirmed")
        self.assertIsNone(self.queue.run_one(self.fail))

    def test_mock_queue_has_no_desktop_entry(self):
        with closing(Store(":memory:")) as mock:
            mock.enqueue("filehelper", "模拟", "demo")
            with self.assertRaisesRegex(ValueError, "演示工单"):
                TicketQueue(mock)
