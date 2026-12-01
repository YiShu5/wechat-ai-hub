"""测试 APFS clonefile 零拷贝快照模块。

验证要点：
1. 能用 clonefile 毫秒级零拷贝 .db 和伴生 -wal 到独立临时目录。
2. 绝不复制 -shm 文件，也拒绝把 -shm 当作源库传入。
3. 副本与原文件拥有不同的 inode，且具备 Copy-on-Write 隔离性（改副本绝不影响原库）。
4. 从副本中能完整读出主库和 -wal 里尚未 checkpoint 的最新数据。
5. 退出 with 上下文后，临时目录自动清理干净。
6. 遇到短暂 malformed 错误时，with_snapshot_retry 会自动重拍快照并恢复。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src.reader.snapshot import (
    create_snapshot,
    with_snapshot_retry,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestApfsSnapshot(unittest.TestCase):
    def setUp(self) -> None:
        # 构造一个模拟微信 WAL 模式的本地数据库（同时产生 .db、.db-wal、.db-shm）
        self.work_dir = Path(tempfile.mkdtemp(prefix="wechat_mock_src_"))
        self.src_db = self.work_dir / "mock_message.db"

        # 保持一个活跃连接不关闭，模拟“正在运行中的微信”：
        # 此时 SQLite WAL 模式下磁盘上会同时存在 .db、.db-wal 和 .db-shm
        self.live_conn = sqlite3.connect(self.src_db)
        self.live_conn.execute("PRAGMA journal_mode=WAL;")
        # 关闭自动 checkpoint，确保最新写入的数据留在 -wal 文件里
        self.live_conn.execute("PRAGMA wal_autocheckpoint=0;")
        self.live_conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)"
        )
        self.live_conn.execute(
            "INSERT INTO messages (content) VALUES (?)", ("早期已落盘消息",)
        )
        self.live_conn.commit()
        # 先手动把第一条刷入主库，再写入第二条留在 -wal 中
        self.live_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        # 再插一大批数据让 -wal 有明显内容（几 MB）
        payload = "新消息-留在WAL里-" + ("A" * 1024)
        self.live_conn.executemany(
            "INSERT INTO messages (content) VALUES (?)",
            [(f"{i}:{payload}",) for i in range(2000)],
        )
        self.live_conn.commit()

        self.src_wal = Path(f"{self.src_db}-wal")
        self.src_shm = Path(f"{self.src_db}-shm")
        self.assertTrue(self.src_db.is_file(), "测试前置：应存在 .db")
        self.assertTrue(self.src_wal.is_file(), "测试前置：应存在 -wal")
        self.assertTrue(self.src_shm.is_file(), "测试前置：应存在 -shm")
        self.assertGreater(self.src_wal.stat().st_size, 0, "测试前置：-wal 不应为空")

    def tearDown(self) -> None:
        self.live_conn.close()
        for child in self.work_dir.iterdir():
            child.unlink(missing_ok=True)
        self.work_dir.rmdir()

    def test_zero_copy_snapshot_copies_db_and_wal_only(self) -> None:
        orig_db_hash = _sha256(self.src_db)
        orig_wal_hash = _sha256(self.src_wal)
        orig_db_ino = self.src_db.stat().st_ino

        with create_snapshot(self.src_db) as snap:
            temp_dir = snap.temp_dir
            copied_names = sorted(p.name for p in temp_dir.iterdir())

            # 1. 只拷了 .db 和 -wal，绝没有 -shm
            self.assertEqual(
                copied_names,
                ["mock_message.db", "mock_message.db-wal"],
            )
            self.assertFalse((temp_dir / "mock_message.db-shm").exists())

            # 2. 独立 inode（不是硬链接/软链接，而是 APFS CoW 克隆）
            self.assertNotEqual(orig_db_ino, snap.db_path.stat().st_ino)

            # 3. 内容完全一致
            self.assertEqual(_sha256(snap.db_path), orig_db_hash)
            self.assertIsNotNone(snap.wal_path)
            self.assertEqual(_sha256(snap.wal_path), orig_wal_hash)

            # 4. 速度极快（APFS 零拷贝通常在几毫秒甚至 1ms 以内）
            print(
                f"\n[实测] 克隆 {self.src_db.stat().st_size / 1024:.1f}KB (.db) + "
                f"{self.src_wal.stat().st_size / 1024:.1f}KB (-wal) "
                f"耗时: {snap.elapsed_ms:.3f} ms"
            )

            # 5. 从副本中可以完整读出主库 + -wal 里的全部 2001 条消息
            snap_conn = sqlite3.connect(snap.db_path)
            try:
                count = snap_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                self.assertEqual(count, 2001)
                # 6. 验证写时复制隔离：哪怕修改副本，原库也丝毫不受影响
                snap_conn.execute(
                    "INSERT INTO messages (content) VALUES (?)", ("仅写入副本的测试",)
                )
                snap_conn.commit()
            finally:
                snap_conn.close()

            orig_count = self.live_conn.execute(
                "SELECT COUNT(*) FROM messages"
            ).fetchone()[0]
            self.assertEqual(orig_count, 2001, "修改副本绝不能影响原库")

        # 7. 退出 with 后临时目录自动清理
        self.assertFalse(temp_dir.exists())

    def test_rejects_shm_path(self) -> None:
        with self.assertRaises(ValueError):
            create_snapshot(self.src_shm)

    def test_retry_on_transient_malformed(self) -> None:
        attempts = {"count": 0}

        def flaky_reader(snap) -> int:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise sqlite3.DatabaseError("database disk image is malformed")
            conn = sqlite3.connect(snap.db_path)
            try:
                return conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            finally:
                conn.close()

        total = with_snapshot_retry(
            self.src_db, flaky_reader, max_retries=3, retry_delay_sec=0.01
        )
        self.assertEqual(total, 2001)
        self.assertEqual(attempts["count"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
