"""本地服务的发送工单和 AI 跟进记录，独立于微信数据库。"""

import hashlib
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from src.rpa.ticket import TicketQueue


class CidConflict(ValueError):
    """同一个客户端发送编号被用于不同的消息。"""


class Store:
    def __init__(self, path: Path | str) -> None:
        self.spool_dir: Path | None = None
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.spool_dir = path.with_suffix(".queue")
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id INTEGER PRIMARY KEY,
                    cid TEXT NOT NULL UNIQUE,
                    talker TEXT NOT NULL,
                    content TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    timestamp INTEGER NOT NULL,
                    created_ns INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tickets_by_talker
                    ON tickets(talker, status, ticket_id);
                CREATE TABLE IF NOT EXISTS handoffs (
                    talker TEXT PRIMARY KEY,
                    mode TEXT NOT NULL CHECK (mode IN ('send1', 'no_send1'))
                );
            """)
            self._queue = TicketQueue(self) if self.spool_dir is not None else None
            if self._queue is not None:
                self._queue.recover()
        except BaseException:
            self._db.close()
            raise

    @staticmethod
    def account_path(tickets_dir: Path, db_storage_dir: Path) -> Path:
        account = hashlib.sha256(str(db_storage_dir.resolve()).encode()).hexdigest()
        return tickets_dir / f"{account}.db"

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """在跨进程写锁下协调文件改名和 SQLite 状态；离开时提交或回滚。"""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            yield self._db

    def data_version(self) -> int:
        with self._lock:
            return self._db.execute("PRAGMA data_version").fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def enqueue(
        self, talker: str, content: str, cid: str
    ) -> tuple[dict[str, Any], bool]:
        """原子入队；客户端重试时返回第一次入队的工单。"""
        with self.transaction() as db:
            created_ns = time.time_ns()
            result = db.execute(
                """INSERT INTO tickets (talker, content, cid, timestamp, created_ns)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(cid) DO NOTHING""",
                (talker, content, cid, created_ns // 1_000_000_000, created_ns),
            )
            row = db.execute(
                """SELECT ticket_id, cid, talker, content, status, timestamp
                   FROM tickets WHERE cid = ?""", (cid,)
            ).fetchone()
            ticket = dict(row)
            if ticket["talker"] != talker or ticket["content"] != content:
                raise CidConflict("此 cid 已用于另一条消息")
            created = result.rowcount == 1
            if self._queue is not None and ticket["status"] == "queued":
                self._queue.publish(ticket, new=created)
            return ticket, created

    def pending(self, talker: str, limit: int) -> list[dict[str, Any]]:
        """保留待处理与未送达的工单；已证实落库的消息由 Reader 提供。"""
        with self._lock:
            rows = self._db.execute(
                """SELECT * FROM tickets WHERE talker = ? AND status != 'delivered'
                   ORDER BY ticket_id DESC LIMIT ?""",
                (talker, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def handoff(self, talker: str, mode: str | None) -> bool:
        """设置 AI 跟进模式，传 None 结束跟进。返回状态是否发生变化。"""
        with self._lock, self._db:
            if mode is None:
                return self._db.execute(
                    "DELETE FROM handoffs WHERE talker = ?", (talker,)
                ).rowcount == 1
            result = self._db.execute(
                """INSERT INTO handoffs (talker, mode) VALUES (?, ?)
                   ON CONFLICT(talker) DO UPDATE SET mode = excluded.mode
                   WHERE handoffs.mode <> excluded.mode""",
                (talker, mode),
            )
            return result.rowcount == 1

    def following(self) -> dict[str, str]:
        with self._lock:
            return dict(self._db.execute("SELECT talker, mode FROM handoffs"))
