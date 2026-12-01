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
