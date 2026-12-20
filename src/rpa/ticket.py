"""把 SQLite 工单交给唯一的桌面执行器。磁盘上的 .taken 是禁止重发的证据。"""

import fcntl
import json
import logging
import os
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

if TYPE_CHECKING:
    from src.server.store import Store

FinalStatus = Literal["delivered", "unconfirmed", "blocked", "dry_run"]
# proposed：AI 草稿，等主人在协作台同意；执行器只领 queued，永远不碰 proposed。
TicketStatus = Literal["proposed", "queued", "taken"] | FinalStatus

log = logging.getLogger(__name__)


def _sync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class TicketQueue:
    def __init__(self, store: "Store") -> None:
        if store.spool_dir is None:
            raise ValueError("演示工单不能交给桌面执行器")
        self.store = store
        self.directory = store.spool_dir
        self.directory.mkdir(mode=0o700, exist_ok=True)

    def publish(self, ticket: dict[str, Any], *, new: bool) -> None:
        """调用者持有 SQLite 写事务。旧版本的 queued 工单也从同一入口补齐。"""
        queued = self.directory / f"{ticket['ticket_id']}.queued"
        if queued.with_suffix(".taken").exists() or queued.with_suffix(".unconfirmed").exists():
            # 改名后、提交 SQLite 前崩溃也可能出现 queued 行；留给恢复流程判断。
            return
        if not new and queued.exists():
            return
        # 完整写好才让 .queued 可见。回滚后被重新分配的 ID 也会拿到新工单的正文。
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.directory, delete=False
        ) as output:
            temp = Path(output.name)
            try:
                json.dump(ticket, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
                temp.replace(queued)
                _sync_dir(self.directory)
            finally:
                temp.unlink(missing_ok=True)

    @contextmanager
    def _worker_lock(self) -> Iterator[bool]:
        # 同一 tickets 目录下的所有账号都使用同一台桌面。进程退出时内核会释放锁。
        path = self.directory.parent / ".rpa-worker.lock"
        with path.open("a+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True

    def _recover(self) -> None:
        # 回收只在独占执行器时进行，避免把仍在运行的 .taken 误标为未确认。
        markers = list(self.directory.glob("*.taken"))
        with self.store.transaction() as db:
            stale_ids = {row[0] for row in db.execute(
                "SELECT ticket_id FROM tickets WHERE status = 'taken'"
            )}
            known = []
            for marker in markers:
                if marker.stem.isascii() and marker.stem.isdecimal():
                    row = db.execute(
                        "SELECT ticket_id FROM tickets WHERE ticket_id = ?", (marker.stem,)
                    ).fetchone()
                    if row is not None:
                        stale_ids.add(row[0])
                        known.append(marker)
                        continue
                # SQLite 可能被还原过。原样留下该文件，并封锁将来复用的编号。
                stem = marker.stem
                if stem.isascii() and stem.isdecimal():
                    stem = str(int(stem))
                archive = self.directory / f"{stem}.unconfirmed"
                if archive.exists():
                    # 同一个编号的第二份现场证据也必须保留。
                    archive = self.directory / f"evidence-{uuid.uuid4().hex}.unconfirmed"
                marker.rename(archive)
                _sync_dir(self.directory)
                log.warning("没有对应数据库行的领取记录已归档为未确认，保留待人工核查")
            db.executemany(
                "UPDATE tickets SET status = 'unconfirmed' WHERE ticket_id = ?",
                ((ticket_id,) for ticket_id in stale_ids),
            )
        # 即使再次断电，SQLite 里的未确认状态已先提交，残留文件也只会再恢复一次。
        for marker in known:
            marker.unlink()
        if known:
            _sync_dir(self.directory)
        for ticket_id in stale_ids:
            log.warning("工单 %d 上次执行中断，已标为未确认", ticket_id)

    def recover(self) -> None:
        with self._worker_lock() as owned:
            if owned:
                self._recover()

    def _claim(self) -> dict[str, Any] | None:
        with self.store.transaction() as db:
            while True:
                row = db.execute(
                    """SELECT ticket_id, cid, talker, content, status, timestamp
                       FROM tickets WHERE status = 'queued' ORDER BY ticket_id LIMIT 1"""
                ).fetchone()
                if row is None:
                    return None
                queued = self.directory / f"{row['ticket_id']}.queued"
                if not queued.with_suffix(".unconfirmed").exists():
                    break
                db.execute("UPDATE tickets SET status = 'unconfirmed' WHERE ticket_id = ?", (row["ticket_id"],))
                queued.unlink(missing_ok=True)
                log.warning("工单 %d 与未确认的归档编号相同，已隔离", row["ticket_id"])
            ticket = dict(row)
            self.publish(ticket, new=False)
            taken = queued.with_suffix(".taken")
            if taken.exists():
                raise RuntimeError("工单已有 .taken，禁止重复领取")
            queued.rename(taken)
            _sync_dir(self.directory)
            db.execute("UPDATE tickets SET status = 'taken' WHERE ticket_id = ?", (ticket["ticket_id"],))
            return {**ticket, "status": "taken"}

    def _finish(self, ticket_id: int, status: FinalStatus) -> None:
        with self.store.transaction() as db:
            updated = db.execute(
                "UPDATE tickets SET status = ? WHERE ticket_id = ? AND status = 'taken'",
                (status, ticket_id),
            )
            if updated.rowcount != 1:
                raise RuntimeError("工单已失去领取状态")
            # 删除后若事务提交失败，恢复流程仍会从 SQLite 的 taken 行找到它。
            (self.directory / f"{ticket_id}.taken").unlink()
            _sync_dir(self.directory)

    def has_queued(self) -> bool:
        """只读窥视：是否有待领取的工单。常驻执行器据此决定要不要等用户停手。"""
        with self.store.transaction() as db:
            return db.execute(
                "SELECT 1 FROM tickets WHERE status = 'queued' LIMIT 1"
            ).fetchone() is not None

    def run_one(self, execute: Callable[[dict[str, Any]], FinalStatus]) -> dict[str, Any] | None:
        """处理至多一张工单。另一执行器正在工作或队列为空时返回 None。"""
        with self._worker_lock() as owned:
            if not owned:
                return None
            self._recover()
            ticket = self._claim()
            if ticket is None:
                return None
            ticket_id = ticket["ticket_id"]
            try:
                status = execute(ticket.copy())
                if status not in get_args(FinalStatus):
                    raise ValueError("执行器返回未知的工单终态")
            except BaseException:
                self._finish(ticket_id, "unconfirmed")
                raise
            self._finish(ticket_id, status)
            return {**ticket, "status": status}
