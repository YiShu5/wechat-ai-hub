import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.reader import CipherError, WalWatcher, WeChatReader
from src.server.source import MockSource, open_source


class SourceTests(unittest.TestCase):
    def test_missing_keys_work_without_a_wechat_installation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with open_source(root / "keys.json", root / "missing-storage", lambda: None) as source:
                self.assertIsInstance(source, MockSource)
                sessions = source.get_sessions()
                group = next(s for s in sessions if s.is_group)
                received_ns = (group.last_timestamp + 1) * 1_000_000_000 + 817
                with patch("src.server.source.time.time_ns", return_value=received_ns):
                    received = source.receive(group.username, "折叠桌已经装车啦。")
                self.assertEqual(received.timestamp_ns, received_ns)
                self.assertEqual(received.timestamp, received_ns // 1_000_000_000)
                self.assertFalse(received.is_from_me)
                self.assertNotEqual(received.sender, received.talker)
                newest = source.get_sessions(limit=1)[0]
                self.assertEqual(newest.summary, received.content)
                self.assertEqual(newest.unread_count, group.unread_count + 1)
                history = source.get_recent_messages(group.username, limit=2, ascending=True)
                self.assertEqual(history[-1], received)
                with self.assertRaises(KeyError):
                    source.receive("unknown", "你好")

    def test_invalid_keys_report_a_configuration_error(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            keys = root / "keys.json"
            keys.write_text("{")
            with self.assertRaises(CipherError):
                with open_source(keys, root, lambda: None):
                    self.fail("配置损坏时不能进入演示模式")


class WalSubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_wal_created_and_removed_within_debounce_wakes_pollers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            keys = root / "keys.json"
            keys.write_text("{}")
            session_dir = root / "session"
            session_dir.mkdir()
            changed = asyncio.Event()
            with open_source(keys, root, changed.set):
                wal = session_dir / "session.db-wal"
                wal.write_bytes(b"frame")
                wal.unlink()
                await asyncio.wait_for(changed.wait(), timeout=2)

    async def test_wal_created_between_discovery_and_subscription(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            keys = root / "keys.json"
            keys.write_text("{}")
            session_dir = root / "session"
            session_dir.mkdir()
            wal = session_dir / "session.db-wal"
            start = WalWatcher.start

            def start_after_wal_creation(watcher):
                # 第一次扫描没看到 WAL，此刻内核也还没有任何目录订阅。
                if not wal.exists():
                    wal.touch()
                start(watcher)

            changed = asyncio.Event()
            with patch.object(WalWatcher, "start", start_after_wal_creation):
                with open_source(keys, root, changed.set):
                    await asyncio.wait_for(changed.wait(), timeout=2)
                    changed.clear()
                    with wal.open("ab") as file:
                        file.write(b"frame")
                    await asyncio.wait_for(changed.wait(), timeout=2)

    async def test_wal_appears_after_startup_then_moves_to_a_new_shard(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            keys = root / "keys.json"
            keys.write_text("{}")
            changed = asyncio.Event()
            with open_source(keys, root, changed.set) as source:
                self.assertIsInstance(source, WeChatReader)
                msg_dir = root / "message"
                msg_dir.mkdir()
                for shard in ("message_0.db", "message_1.db"):
                    (msg_dir / shard).touch()
                    wal = msg_dir / f"{shard}-wal"
                    wal.touch()
                    await asyncio.wait_for(changed.wait(), timeout=2)
                    changed.clear()
                    # 父目录不变，只有已重新挂载的 WAL 订阅能捕获文件内容变化。
                    with wal.open("ab") as file:
                        file.write(b"frame")
                    await asyncio.wait_for(changed.wait(), timeout=2)
                    changed.clear()
            with wal.open("ab") as file:
                file.write(b"after shutdown")
            await asyncio.sleep(0.12)
            self.assertFalse(changed.is_set())
