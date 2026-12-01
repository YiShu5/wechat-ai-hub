"""把本地微信快照或中文演示会话接到相同的读取接口。"""

import asyncio
import itertools
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from src.reader import (
    ChatMessage,
    SessionSummary,
    WalChangeEvent,
    WalWatcher,
    WeChatReader,
    find_wal_watch_targets,
)


@dataclass(frozen=True)
class MockMessage(ChatMessage):
    timestamp_ns: int


class MockSource:
    self_wxid = "wxid_demo_me"
    _names = {
        self_wxid: "我",
        "filehelper": "文件传输助手",
        "wxid_demo_xu": "小许",
        "demo_market@chatroom": "周末市集筹备群",
        "wxid_demo_chen": "陈姐",
    }

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._unread = {"filehelper": 0, "wxid_demo_xu": 1, "demo_market@chatroom": 1}
        self._messages: dict[str, list[MockMessage]] = {t: [] for t in self._unread}
        now = int(time.time())
        self._append("filehelper", self.self_wxid, "备忘：周六带上桌布和价签。", now - 3600)
        self._append("wxid_demo_xu", self.self_wxid, "明天几点去搭摊位？", now - 900)
        self._append("wxid_demo_xu", "wxid_demo_xu", "九点吧，我带折叠桌，咱们西门见。", now - 420)
        self._append("demo_market@chatroom", self.self_wxid, "海报排好了，今晚送去印。", now - 300)
        self._append("demo_market@chatroom", "wxid_demo_chen", "收到，我再带几个夹子，现场好挂。", now - 120)

    def _append(
        self, talker: str, sender: str, content: str, timestamp: int | None = None
    ) -> MockMessage:
        local_id = next(self._ids)
        timestamp_ns = time.time_ns() if timestamp is None else timestamp * 1_000_000_000
        message = MockMessage(
            local_id=local_id, server_id=local_id, talker=talker, sender=sender,
            sender_name=self._names[sender], msg_type=1, content=content,
            timestamp=timestamp_ns // 1_000_000_000, timestamp_ns=timestamp_ns,
            is_from_me=sender == self.self_wxid, source_db="mock",
        )
        self._messages[talker].append(message)
        return message

    def receive(self, talker: str, content: str) -> MockMessage:
        with self._lock:
            if talker not in self._messages:
                raise KeyError(talker)
            sender = "wxid_demo_chen" if talker.endswith("@chatroom") else talker
            message = self._append(talker, sender, content)
            self._unread[talker] += 1
            return message

    def record_self(self, talker: str, content: str) -> MockMessage:
        with self._lock:
            if talker not in self._messages:
                raise KeyError(talker)
            return self._append(talker, self.self_wxid, content)

    def read_agent_messages(
        self, talker: str, after: dict[str, int] | None
    ) -> list[MockMessage]:
        with self._lock:
            rows = self._messages[talker]
            if after is None:
                return rows[-30:]
            return [row for row in rows if row.local_id > after.get("mock", 0)]

    def get_sessions(
        self, limit: int = 50, *, talkers: list[str] | None = None
    ) -> list[SessionSummary]:
        with self._lock:
            latest = sorted(
                (messages[-1] for talker, messages in self._messages.items()
                 if messages and (talkers is None or talker in talkers)),
                key=lambda m: (m.timestamp, m.local_id),
                reverse=True,
            )
            return [
                SessionSummary(
                    username=m.talker, display_name=self._names[m.talker], summary=m.content,
                    unread_count=self._unread[m.talker], last_timestamp=m.timestamp,
                    is_group=m.talker.endswith("@chatroom"),
                )
                for m in latest[:limit]
            ]

    def get_recent_messages(
        self, talker: str, limit: int = 30, ascending: bool = False
    ) -> list[MockMessage]:
        with self._lock:
            rows = self._messages.get(talker, [])
            recent = rows[-limit:] if limit > 0 else []
        return recent if ascending else list(reversed(recent))


class _WalSubscription:
    """同时订阅父目录事件，以便 WAL 出现或被替换时重新挂载文件监听。"""

    def __init__(self, storage_dir: Path, on_change: Callable[[], None]) -> None:
        self.root = storage_dir
        self.on_change = on_change
        self.loop = asyncio.get_running_loop()
        self.watcher: WalWatcher | None = None
        self.inodes: dict[Path, int] = {}
        self.pending_refresh: asyncio.Handle | None = None
        self.closed = False

    def refresh(self) -> bool:
        if self.closed:
            return False
        if self.pending_refresh:
            self.pending_refresh.cancel()
            self.pending_refresh = None
        try:
            dirs = [self.root / "session", self.root / "message"]
            paths = [self.root, *(d for d in dirs if d.is_dir()), *find_wal_watch_targets(self.root)]
            inodes = {p: p.stat().st_ino for p in paths}
            if inodes == self.inodes:
                return False
            watcher = WalWatcher(paths, self._on_kqueue)
            watcher.start()
        except FileNotFoundError:
            # 微信恰好在发现路径与注册事件之间做了 checkpoint。
            self.pending_refresh = self.loop.call_later(0.5, self._rediscover)
            return False
        if self.watcher:
            self.watcher.stop()
        self.inodes = inodes
        self.watcher = watcher
        # 注册前的扫描可能错过 WAL 创建或换 inode；挂好父目录监听后再核对一次。
        self.pending_refresh = self.loop.call_soon(self._rediscover)
        return True

    def _rediscover(self) -> None:
        if self.refresh():
            self.on_change()

    def _on_kqueue(self, event: WalChangeEvent) -> None:
        self.loop.call_soon_threadsafe(self._on_event, event)

    def _on_event(self, event: WalChangeEvent) -> None:
        if self.closed:
            return
        if any(not p.name.endswith("-wal") for p in event.changed_paths):
            self.refresh()
        # 防抖期间 WAL 可能已创建、提交并被 checkpoint 删除，即使路径没有变化也要刷新。
        self.on_change()

    def close(self) -> None:
        self.closed = True
        if self.pending_refresh:
            self.pending_refresh.cancel()
        if self.watcher:
            self.watcher.stop()


@contextmanager
def open_source(
    keys_path: Path, db_storage_dir: Path | None, on_change: Callable[[], None]
) -> Iterator[MockSource | WeChatReader]:
    if not keys_path.exists():
        yield MockSource()
        return

    reader = WeChatReader(db_storage_dir=db_storage_dir, keys_path=keys_path)
    reader.load_keys()
    subscription = _WalSubscription(reader.db_storage_dir, on_change)
    try:
        subscription.refresh()
        yield reader
    finally:
        subscription.close()
