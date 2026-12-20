"""本地服务的发送工单和 AI 跟进记录，独立于微信数据库。"""

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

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
            self._initialize()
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

    def _initialize(self) -> None:
        # 同一事务升级旧库。未完成的升级回滚后，下次仍可从原表重试。
        self._db.executescript("""
            BEGIN IMMEDIATE;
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
            CREATE TABLE IF NOT EXISTS agent_runs (
                run_id TEXT PRIMARY KEY,
                talker TEXT NOT NULL,
                mode TEXT NOT NULL CHECK (mode IN ('send1', 'no_send1')),
                started_at INTEGER NOT NULL,
                ended_at INTEGER,
                incoming_count INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                decisions TEXT NOT NULL DEFAULT '[]',
                archived INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active_per_talker
                ON agent_runs(talker) WHERE ended_at IS NULL;
        """)
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(tickets)")}
        if "run_id" not in columns:
            # 旧工单一律保留人工来源。只有内部 enqueue_ai 可以写 run_id。
            for definition in ("run_id TEXT", "source_db TEXT", "local_id INTEGER", "server_id INTEGER"):
                self._db.execute(f"ALTER TABLE tickets ADD COLUMN {definition}")
            self._db.execute("CREATE INDEX tickets_by_run ON tickets(run_id) WHERE run_id IS NOT NULL")
            self._db.execute("""CREATE UNIQUE INDEX ticket_local_receipt
                ON tickets(talker, source_db, local_id) WHERE local_id IS NOT NULL""")
            self._db.execute("""CREATE UNIQUE INDEX ticket_server_receipt
                ON tickets(talker, server_id) WHERE server_id IS NOT NULL""")
        if "round_count" not in columns:
            self._db.execute("ALTER TABLE tickets ADD COLUMN round_count INTEGER")
            self._db.execute("ALTER TABLE tickets ADD COLUMN message_cursor TEXT")
        legacy = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'handoffs'"
        ).fetchone()
        if legacy:
            self._db.execute("""
                INSERT INTO agent_runs(run_id, talker, mode, started_at)
                SELECT lower(hex(randomblob(16))), talker, mode, ? FROM handoffs
            """, (int(time.time()),))
            self._db.execute("DROP TABLE handoffs")
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def enqueue(
        self, talker: str, content: str, cid: str
    ) -> tuple[dict[str, Any], bool]:
        """原子入队；新人工工单和交权在同一事务提交，重试旧工单不会结束后来开启的托管。"""
        with self.transaction() as db:
            created_ns = time.time_ns()
            result = db.execute(
                """INSERT INTO tickets (talker, content, cid, timestamp, created_ns)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(cid) DO NOTHING""",
                (talker, content, cid, created_ns // 1_000_000_000, created_ns),
            )
            row = db.execute(
                """SELECT ticket_id, cid, talker, content, status, timestamp
                   FROM tickets WHERE cid = ? AND run_id IS NULL""", (cid,)
            ).fetchone()
            if row is None or row["talker"] != talker or row["content"] != content:
                raise CidConflict("此 cid 已用于另一条消息")
            ticket = dict(row)
            created = result.rowcount == 1
            if created:
                active = db.execute(
                    "SELECT run_id FROM agent_runs WHERE talker = ? AND ended_at IS NULL", (talker,)
                ).fetchone()
                if active:
                    self._finish_run(active["run_id"], "主人已在协作台发消息，已交回人工", ())
            if self._queue is not None and ticket["status"] == "queued":
                self._queue.publish(ticket, new=created)
            return ticket, created

    def pending(self, talker: str, limit: int) -> list[dict[str, Any]]:
        """保留待处理与未送达的工单；已证实落库或已取消的工单不再显示。"""
        with self._lock:
            rows = self._db.execute(
                """SELECT ticket_id, cid, talker, content, status, timestamp, created_ns
                   FROM tickets WHERE talker = ? AND status NOT IN ('delivered', 'recorded', 'cancelled')
                   ORDER BY ticket_id DESC LIMIT ?""",
                (talker, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def start_run(self, talker: str, mode: str) -> tuple[str, bool]:
        """同一会话重复交接只更改模式，继续使用同一份日志。"""
        with self._lock, self._db:
            result = self._db.execute(
                """INSERT INTO agent_runs(run_id, talker, mode, started_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(talker) WHERE ended_at IS NULL DO UPDATE SET mode = excluded.mode
                   WHERE agent_runs.mode <> excluded.mode""",
                (uuid4().hex, talker, mode, int(time.time())),
            )
            row = self._db.execute(
                "SELECT run_id FROM agent_runs WHERE talker = ? AND ended_at IS NULL", (talker,)
            ).fetchone()
            return row["run_id"], result.rowcount == 1

    def following(self) -> dict[str, str]:
        with self._lock:
            return dict(self._db.execute("SELECT talker, mode FROM agent_runs WHERE ended_at IS NULL"))

    def active_runs(self) -> dict[str, str]:
        with self._lock:
            return dict(self._db.execute("SELECT talker, run_id FROM agent_runs WHERE ended_at IS NULL"))

    def record_incoming(self, run_id: str, count: int = 1) -> bool:
        if count <= 0:
            raise ValueError("来信计数必须为正数")
        with self._lock, self._db:
            return self._db.execute(
                """UPDATE agent_runs SET incoming_count = incoming_count + ?
                   WHERE run_id = ? AND ended_at IS NULL""", (count, run_id)
            ).rowcount == 1

    def last_confirmed_turn(self, talker: str) -> tuple[int, dict[str, int]] | None:
        """重新转交时从最后一条已确认回复续算条数，撤销的草稿不占额度。"""
        with self._lock:
            row = self._db.execute(
                """SELECT round_count, message_cursor FROM tickets
                   WHERE talker = ? AND status IN ('recorded', 'delivered') AND round_count IS NOT NULL
                   ORDER BY ticket_id DESC LIMIT 1""", (talker,)
            ).fetchone()
        return (row["round_count"], json.loads(row["message_cursor"])) if row else None

    def enqueue_ai(
        self, run_id: str, content: str, *, round_count: int = 1,
        message_cursor: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        """AI 草稿只以 proposed 入库：代发执行器只领 queued，必须主人逐条 approve_ai。

        只有这轮托管仍然有效才能入库，旧任务的迟到草稿无法进入新托管。
        """
        with self.transaction() as db:
            created_ns = time.time_ns()
            row = db.execute(
                """INSERT INTO tickets
                   (talker, run_id, content, cid, status, timestamp, created_ns, round_count,
                    message_cursor)
                   SELECT talker, run_id, ?, ?, 'proposed', ?, ?, ?, ? FROM agent_runs
                   WHERE run_id = ? AND ended_at IS NULL
                   RETURNING ticket_id, cid, talker, content, status, timestamp""",
                (content, uuid4().hex, created_ns // 1_000_000_000, created_ns,
                 round_count, json.dumps(message_cursor or {}), run_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def approve_ai(self, ticket_id: int) -> dict[str, Any] | None:
        """主人同意一条草稿：仅当它仍待确认且所属托管仍有效，才转为可代发的 queued。"""
        with self.transaction() as db:
            row = db.execute(
                """UPDATE tickets SET status = 'queued'
                   WHERE ticket_id = ? AND status = 'proposed' AND run_id IN
                     (SELECT run_id FROM agent_runs WHERE ended_at IS NULL)
                   RETURNING ticket_id, cid, talker, content, status, timestamp""",
                (ticket_id,),
            ).fetchone()
            if row is None:
                return None
            ticket = dict(row)
            if self._queue is not None:
                self._queue.publish(ticket, new=True)
            return ticket

    def reject_ai(self, ticket_id: int) -> dict[str, Any] | None:
        with self.transaction() as db:
            row = db.execute(
                """UPDATE tickets SET status = 'cancelled'
                   WHERE ticket_id = ? AND status = 'proposed'
                   RETURNING ticket_id, cid, talker, content, status, timestamp""",
                (ticket_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def confirm_ai(
        self, ticket_id: int, talker: str, source_db: str | None, local_id: int | None,
        server_id: int | None,
    ) -> bool:
        """代发回执把源库行绑定到本会话 AI 工单。重复确认同一个回执是幂等的。"""
        local_id = local_id if source_db and local_id else None
        server_id = server_id or None
        if local_id is None and server_id is None:
            return False
        with self._lock, self._db:
            return self._db.execute(
                """UPDATE OR IGNORE tickets
                   SET status = 'recorded', source_db = ?, local_id = ?, server_id = ?
                   WHERE ticket_id = ? AND talker = ? AND run_id IS NOT NULL
                     AND (status IN ('queued', 'taken', 'delivered', 'unconfirmed')
                          OR (status = 'recorded' AND source_db IS ?
                                               AND local_id IS ? AND server_id IS ?))""",
                (source_db, local_id, server_id, ticket_id, talker, source_db, local_id, server_id),
            ).rowcount == 1

    def is_ai_echo(
        self, talker: str, source_db: str | None, local_id: int | None, server_id: int | None,
        content: str | None = None,
    ) -> bool:
        """这条「我发的」消息是否是本程序代发的 AI 回复。

        桌面代发不知道新消息的库内编号，所以已同意的 AI 工单第一次在库里见到同文消息时，
        把这一行绑定为它的回执；之后只认这一行，主人再发同样的话仍算插话。
        """
        with self._lock, self._db:
            if self._db.execute(
                """SELECT 1 FROM tickets WHERE talker = ? AND run_id IS NOT NULL
                     AND status IN ('recorded', 'queued', 'taken', 'delivered', 'unconfirmed')
                     AND (server_id = ? OR
                       (source_db = ? AND local_id = ? AND (server_id IS NULL OR ? IS NULL)))""",
                (talker, server_id or None, source_db, local_id or None, server_id or None),
            ).fetchone():
                return True
            if content is None or not (local_id or server_id):
                return False
            row = self._db.execute(
                """SELECT ticket_id FROM tickets WHERE talker = ? AND run_id IS NOT NULL
                     AND content = ? AND status IN ('queued', 'taken', 'delivered', 'unconfirmed')
                     AND local_id IS NULL AND server_id IS NULL
                   ORDER BY ticket_id LIMIT 1""",
                (talker, content),
            ).fetchone()
            if row is None:
                return False
            self._db.execute(
                "UPDATE OR IGNORE tickets SET source_db = ?, local_id = ?, server_id = ? WHERE ticket_id = ?",
                (source_db if local_id else None, local_id or None, server_id or None, row["ticket_id"]),
            )
            return True

    def finish_run(self, run_id: str, reason: str, decisions: Sequence[str] = ()) -> bool:
        with self._lock, self._db:
            return self._finish_run(run_id, reason, decisions)

    def _finish_run(self, run_id: str, reason: str, decisions: Sequence[str]) -> bool:
        changed = self._db.execute(
            """UPDATE agent_runs SET ended_at = ?, reason = ?, decisions = ?
               WHERE run_id = ? AND ended_at IS NULL""",
            (int(time.time()), reason, json.dumps(list(decisions), ensure_ascii=False), run_id),
        ).rowcount
        if changed:
            self._db.execute(
                "UPDATE tickets SET status = 'cancelled' WHERE run_id = ? AND status IN ('queued', 'proposed')",
                (run_id,),
            )
        return changed == 1

    def handoff(self, talker: str, mode: str | None) -> bool:
        """兼容原服务调用方式。"""
        if mode is not None:
            return self.start_run(talker, mode)[1]
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            run = self._db.execute(
                "SELECT run_id FROM agent_runs WHERE talker = ? AND ended_at IS NULL", (talker,)
            ).fetchone()
            return bool(run and self._finish_run(run["run_id"], "主人切回人工", ()))

    def pending_reports(self) -> list[dict[str, Any]]:
        """已结束的行与其工单不可变。Markdown 写失败时，重启仍能按同一编号补写。"""
        with self._lock:
            runs = self._db.execute("""
                SELECT run_id, talker, started_at, ended_at, reason, decisions, incoming_count
                FROM agent_runs WHERE ended_at IS NOT NULL AND archived = 0 ORDER BY rowid
            """).fetchall()
            reports = []
            for run in runs:
                tickets = self._db.execute(
                    "SELECT content, status FROM tickets WHERE run_id = ? ORDER BY ticket_id",
                    (run["run_id"],),
                ).fetchall()
                reports.append({
                    **dict(run),
                    "decisions": json.loads(run["decisions"]),
                    "replies": [row["content"] for row in tickets],
                    "reply_statuses": [row["status"] for row in tickets],
                    "cancelled_count": sum(row["status"] == "cancelled" for row in tickets),
                    "confirmed_count": sum(row["status"] in ("recorded", "delivered") for row in tickets),
                })
            return reports

    def mark_archived(self, run_id: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE agent_runs SET archived = 1 WHERE run_id = ? AND ended_at IS NOT NULL",
                (run_id,),
            )
