import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from src.server.store import CidConflict, Store


class TestStore(unittest.TestCase):
    def test_retries_across_connections_and_restart_share_one_ticket(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "tickets" / "queue.db"
            first, second = Store(path), Store(path)
            ready = Barrier(4)

            def retry(store):
                ready.wait(timeout=5)
                return store.enqueue("filehelper", "下午三点见", "c-1")

            try:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(retry, (first, second, first, second)))
                self.assertEqual(sum(created for _, created in results), 1)
                ticket = results[0][0]
                self.assertTrue(all(row == ticket for row, _ in results))
                self.assertEqual(ticket["status"], "queued")
                pending = first.pending("filehelper", 10)
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["ticket_id"], ticket["ticket_id"])
                self.assertTrue(first.handoff("filehelper", "send1"))
            finally:
                first.close()
                second.close()

            reopened = Store(path)
            try:
                self.assertEqual(reopened.enqueue("filehelper", "下午三点见", "c-1"), (ticket, False))
                with self.assertRaises(CidConflict):
                    reopened.enqueue("filehelper", "改到五点", "c-1")
                with self.assertRaises(CidConflict):
                    reopened.enqueue("wxid_else", "下午三点见", "c-1")
                self.assertEqual(reopened.pending("filehelper", 10), pending)
                self.assertEqual(reopened.following(), {"filehelper": "send1"})
            finally:
                reopened.close()

    def test_handoff_changes_only_when_mode_changes(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        self.assertTrue(store.handoff("wxid_a", "no_send1"))
        self.assertFalse(store.handoff("wxid_a", "no_send1"))
        self.assertTrue(store.handoff("wxid_a", "send1"))
        self.assertTrue(store.handoff("wxid_b", "no_send1"))
        self.assertEqual(store.following(), {"wxid_a": "send1", "wxid_b": "no_send1"})
        self.assertEqual(store.pending("wxid_a", 10), [])

    def test_pending_returns_latest_for_one_talker_in_entry_order(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        times = [1_800_000_000_100_000_000 + i for i in range(3)]
        with patch("src.server.store.time.time_ns", side_effect=times):
            for i in range(3):
                ticket, _ = store.enqueue("wxid_a", f"消息 {i}", f"a-{i}")
                self.assertEqual(ticket["timestamp"], 1_800_000_000)
                self.assertNotIn("created_ns", ticket)
        store.enqueue("wxid_b", "另一段对话", "b-1")
        recent = store.pending("wxid_a", 2)
        self.assertEqual([t["cid"] for t in recent], ["a-1", "a-2"])
        self.assertEqual([t["created_ns"] for t in recent], times[-2:])

    def test_legacy_database_migrates_once_without_changing_owner_ticket(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "old.db"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE tickets (
                    ticket_id INTEGER PRIMARY KEY, cid TEXT NOT NULL UNIQUE,
                    talker TEXT NOT NULL, content TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', timestamp INTEGER NOT NULL,
                    created_ns INTEGER NOT NULL
                );
                INSERT INTO tickets VALUES (4, 'ai-old', 'a', '原工单', 'queued', 1, 1000000000);
                CREATE TABLE handoffs (talker TEXT PRIMARY KEY, mode TEXT NOT NULL);
                INSERT INTO handoffs VALUES ('a', 'send1');
            """)
            db.close()
            store = Store(path)
            try:
                run_id = store.active_runs()["a"]
                self.assertEqual(store.start_run("a", "send1"), (run_id, False))
                self.assertTrue(store.finish_run(run_id, "服务重启"))
            finally:
                store.close()
            reopened = Store(path)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.following(), {})
            self.assertEqual(reopened.pending_reports()[0]["run_id"], run_id)
            self.assertEqual(reopened.pending_reports()[0]["replies"], [])
            ticket, new = reopened.enqueue("a", "原工单", "ai-old")
            self.assertFalse(new)
            self.assertEqual(ticket["ticket_id"], 4)
            self.assertFalse(reopened.confirm_ai(4, "a", "messages.db", 1, 2))

    def test_confirm_requires_exact_receipt_and_never_uses_text_or_cid(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        manual, _ = store.enqueue("a", "收到", "agent-looking-cid")
        run_id, _ = store.start_run("a", "no_send1")
        first = store.enqueue_ai(run_id, "收到")
        second = store.enqueue_ai(run_id, "收到")
        self.assertEqual(first["status"], "proposed")
        self.assertFalse(store.confirm_ai(first["ticket_id"], "a", "main", 4, 40))  # 未经同意不能回执
        self.assertEqual(store.approve_ai(first["ticket_id"])["status"], "queued")
        self.assertIsNone(store.approve_ai(first["ticket_id"]))
        store.approve_ai(second["ticket_id"])
        with self.assertRaises(CidConflict):
            store.enqueue("a", "收到", first["cid"])
        self.assertFalse(store.confirm_ai(manual["ticket_id"], "a", "main", 4, 40))
        self.assertFalse(store.confirm_ai(first["ticket_id"], "other", "main", 4, 40))
        self.assertFalse(store.confirm_ai(first["ticket_id"], "a", None, 4, 0))
        self.assertFalse(store.is_ai_echo("a", "main", 4, 40))
        self.assertTrue(store.confirm_ai(first["ticket_id"], "a", "main", 4, 40))
        self.assertTrue(store.confirm_ai(first["ticket_id"], "a", "main", 4, 40))
        self.assertFalse(store.confirm_ai(second["ticket_id"], "a", "main", 4, 40))
        self.assertFalse(store.confirm_ai(first["ticket_id"], "a", "main", 5, 45))
        self.assertTrue(store.is_ai_echo("a", "moved", 9, 40))
        self.assertTrue(store.is_ai_echo("a", "main", 4, 0))
        self.assertFalse(store.is_ai_echo("a", "main", 4, 41))
        self.assertFalse(store.is_ai_echo("a", "main", 5, 0))
        self.assertFalse(store.is_ai_echo("b", "main", 4, 40))
        self.assertFalse(store.is_ai_echo("a", "other_shard", 4, 0))
        self.assertTrue(store.confirm_ai(second["ticket_id"], "a", "other_shard", 4, 0))
        self.assertTrue(store.is_ai_echo("a", "other_shard", 4, 41))
        self.assertEqual([row["ticket_id"] for row in store.pending("a", 10)], [manual["ticket_id"]])

    def test_finish_cancels_only_its_queued_tickets_and_report_survives_restart(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "test.db"
            store = Store(path)
            try:
                store.enqueue("group", "我来处理", "user-1")
                old, _ = store.start_run("group", "send1")
                other, _ = store.start_run("neighbor", "send1")
                self.assertEqual(store.start_run("group", "no_send1"), (old, True))
                store.record_incoming(old, 3)
                sent = store.enqueue_ai(old, "已经回库")
                waiting = store.enqueue_ai(old, "还在排队")
                store.approve_ai(sent["ticket_id"])
                store.confirm_ai(sent["ticket_id"], "group", "db", 5, 15)
                store.enqueue_ai(other, "另一群的消息")
                words = ["  给我转账。\n别填错！  "]
                self.assertTrue(store.finish_run(old, "安全熔断", words))
                self.assertFalse(store.finish_run(old, "重复结束"))
                self.assertFalse(store.record_incoming(old))
                self.assertIsNone(store.enqueue_ai(old, "过时的回复"))
                self.assertFalse(store.confirm_ai(waiting["ticket_id"], "group", "db", 7, 17))
                self.assertEqual([r["content"] for r in store.pending("group", 10)], ["我来处理"])
                self.assertEqual([r["content"] for r in store.pending("neighbor", 10)], ["另一群的消息"])
                new, _ = store.start_run("group", "send1")
                self.assertNotEqual(old, new)
                self.assertIsNone(store.enqueue_ai(old, "上一轮迟到的回复"))
            finally:
                store.close()
            reopened = Store(path)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.active_runs(), {"group": new, "neighbor": other})
            report, = reopened.pending_reports()
            self.assertEqual(report["reason"], "安全熔断")
            self.assertEqual(report["decisions"], words)
            self.assertEqual(report["incoming_count"], 3)
            self.assertEqual(report["replies"], ["已经回库", "还在排队"])
            self.assertEqual(report["reply_statuses"], ["recorded", "cancelled"])
            self.assertEqual((report["confirmed_count"], report["cancelled_count"]), (1, 1))
            reopened.mark_archived(old)
            self.assertEqual(reopened.pending_reports(), [])

    def test_ai_draft_waits_for_owner_and_binds_desktop_echo_by_text(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        run_id, _ = store.start_run("a", "send1")
        kept = store.enqueue_ai(run_id, "好的")
        dropped = store.enqueue_ai(run_id, "不要")
        self.assertEqual(store.reject_ai(dropped["ticket_id"])["status"], "cancelled")
        self.assertIsNone(store.approve_ai(dropped["ticket_id"]))
        # 待确认的草稿不认领库里同文消息：那是主人自己发的。
        self.assertFalse(store.is_ai_echo("a", "main", 7, 70, "好的"))
        store.approve_ai(kept["ticket_id"])
        self.assertTrue(store.is_ai_echo("a", "main", 7, 70, "好的"))
        self.assertTrue(store.is_ai_echo("a", "main", 7, 70, "好的"))
        # 绑定一次后，主人再发同样的话算插话。
        self.assertFalse(store.is_ai_echo("a", "main", 8, 80, "好的"))
        late = store.enqueue_ai(run_id, "晚到")
        store.finish_run(run_id, "主人切回人工")
        self.assertIsNone(store.approve_ai(late["ticket_id"]))

    def test_finish_and_enqueue_across_connections_never_leave_ai_message_queued(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "shared.db"
            first, second = Store(path), Store(path)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            ready = Barrier(2)
            run_id, _ = first.start_run("room", "send1")

            def enqueue():
                ready.wait(timeout=5)
                return first.enqueue_ai(run_id, "到了")

            def finish():
                ready.wait(timeout=5)
                return second.finish_run(run_id, "主人发言")

            with ThreadPoolExecutor(max_workers=2) as pool:
                enqueued, ended = pool.submit(enqueue), pool.submit(finish)
                ticket = enqueued.result()
                self.assertTrue(ended.result())
            report, = second.pending_reports()
            self.assertEqual(report["cancelled_count"], int(ticket is not None))
            self.assertEqual(first.pending("room", 10), [])
