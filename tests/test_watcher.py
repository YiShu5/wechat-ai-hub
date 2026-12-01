"""测试 macOS kqueue WAL 文件实时监听与 60ms 防抖。"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from src.reader.watcher import (
    WalChangeEvent,
    WalWatcher,
    find_latest_message_wal,
    find_wal_watch_targets,
)


class TestWalWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wechat_watch_test_"))
        self.session_dir = self.root / "session"
        self.message_dir = self.root / "message"
        self.session_dir.mkdir()
        self.message_dir.mkdir()

        self.session_wal = self.session_dir / "session.db-wal"
        self.session_wal.write_bytes(b"init-session")

        # 构造多个分库和干扰文件，验证按数字编号选出最新分库（10 > 2）
        for name in (
            "message_0.db",
            "message_0.db-wal",
            "message_2.db",
            "message_2.db-wal",
            "message_10.db",
            "message_10.db-wal",
            "biz_message_99.db",
            "biz_message_99.db-wal",
            "media_0.db",
            "media_0.db-wal",
        ):
            (self.message_dir / name).write_bytes(b"init")

        self.latest_msg_wal = self.message_dir / "message_10.db-wal"

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_find_targets_picks_numeric_latest_message_wal(self) -> None:
        self.assertEqual(find_latest_message_wal(self.root), self.latest_msg_wal)
        targets = find_wal_watch_targets(self.root)
        self.assertEqual(targets, [self.session_wal, self.latest_msg_wal])

    def test_rejects_shm_target(self) -> None:
        shm = self.session_dir / "session.db-shm"
        shm.write_bytes(b"shm")
        with self.assertRaises(ValueError):
            WalWatcher([shm], on_change=lambda ev: None)

    def test_kqueue_debounce_merges_burst_writes_into_single_callback(self) -> None:
        received: list[WalChangeEvent] = []
        first_ready = threading.Event()
        second_ready = threading.Event()

        def on_change(ev: WalChangeEvent) -> None:
            received.append(ev)
            if len(received) == 1:
                first_ready.set()
            elif len(received) >= 2:
                second_ready.set()

        with WalWatcher.for_db_storage(self.root, on_change=on_change, debounce_ms=60.0) as watcher:
            self.assertTrue(watcher.is_running)

            # 第一波：在 ~50ms 内高频连续写入 6 次（交替写 session.db-wal 和 message_10.db-wal）
            t_start = time.monotonic()
            for i in range(3):
                with self.session_wal.open("ab") as f:
                    f.write(f"s-{i}".encode())
                    f.flush()
                time.sleep(0.01)
                with self.latest_msg_wal.open("ab") as f:
                    f.write(f"m-{i}".encode())
                    f.flush()
                time.sleep(0.01)

            self.assertTrue(first_ready.wait(timeout=1.5), "60ms 防抖后应触发第一次回调")
            # 等多一小会儿确认没有被拆成多次回调
            time.sleep(0.12)
            self.assertEqual(len(received), 1, f"高频 6 次写入应合并为 1 次回调，实际: {len(received)}")

            ev1 = received[0]
            self.assertEqual(set(ev1.changed_paths), {self.session_wal, self.latest_msg_wal})
            self.assertGreaterEqual(ev1.event_count, 2)
            elapsed_ms = (time.monotonic() - t_start) * 1000.0
            print(
                f"\n[实测] kqueue 60ms 防抖：6 次连续写入合并为 1 次回调"
                f"（捕获内核事件数={ev1.event_count}，总耗时={elapsed_ms:.1f} ms）"
            )

            # 第二波：安静之后再来一次独立写入，应正常触发第 2 次回调
            with self.session_wal.open("ab") as f:
                f.write(b"second-wave")
                f.flush()
            self.assertTrue(second_ready.wait(timeout=1.5), "第二波独立写入应触发第二次回调")
            self.assertEqual(len(received), 2)
            self.assertEqual(received[1].changed_paths, (self.session_wal,))

        # 退出 with 后，stop() 应立刻关闭后台线程
        self.assertFalse(watcher.is_running)

    def test_stop_is_immediate_without_polling_delay(self) -> None:
        watcher = WalWatcher([self.session_wal], on_change=lambda ev: None, debounce_ms=60.0)
        watcher.start()
        t0 = time.monotonic()
        watcher.stop(timeout=1.0)
        stop_ms = (time.monotonic() - t0) * 1000.0
        self.assertFalse(watcher.is_running)
        self.assertLess(stop_ms, 200.0, f"自唤醒管道停止过慢: {stop_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main(verbosity=2)
