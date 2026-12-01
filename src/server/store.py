"""本地服务的发送工单和 AI 跟进记录，独立于微信数据库。"""

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class CidConflict(ValueError):
    """同一个客户端发送编号被用于不同的消息。"""


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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
        except sqlite3.Error:
            self._db.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def enqueue(
        self, talker: str, content: str, cid: str
    ) -> tuple[dict[str, Any], bool]:
        """原子入队；客户端重试时返回第一次入队的工单。"""
        with self._lock, self._db:
            created_ns = time.time_ns()
            result = self._db.execute(
                """INSERT INTO tickets (talker, content, cid, timestamp, created_ns)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(cid) DO NOTHING""",
                (talker, content, cid, created_ns // 1_000_000_000, created_ns),
            )
            ticket = self._db.execute(
                """SELECT ticket_id, cid, talker, content, status, timestamp
                   FROM tickets WHERE cid = ?""", (cid,)
            ).fetchone()
            if ticket["talker"] != talker or ticket["content"] != content:
                raise CidConflict("此 cid 已用于另一条消息")
            return dict(ticket), result.rowcount == 1

    def pending(self, talker: str, limit: int) -> list[dict[str, Any]]:
        """取该会话最近的待发消息，按入队顺序展示。"""
        with self._lock:
            rows = self._db.execute(
                """SELECT * FROM tickets WHERE talker = ? AND status = 'queued'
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
