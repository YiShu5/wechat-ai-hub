"""基于 macOS 原生 kqueue 的微信 WAL 文件实时监听模块（带 60ms 防抖）。

核心原理（对应 docs/01-architecture.md 第 4 节）：
1. 微信收到或发出新消息时，会先把变更写入 `session.db-wal` 和最新分库的 `message_N.db-wal`。
2. 我们在内核里用 macOS 原生 `kqueue` 盯住这两个 `-wal` 文件：
   - 没新消息时，线程在内核里彻底休眠（0% CPU，不用死循环空转）；
   - 一有字节落盘，内核在微秒级唤醒我们的线程。
3. 专门使用 macOS 的 `os.O_EVTONLY` 标志打开文件描述符：
   - 只向内核订阅文件事件，不申请读/写权限，绝不给原库加任何锁，安全无侵扰。
4. 60ms 尾沿防抖（Trailing-edge Debounce）：
   - 一次收发消息往往伴随连续多次 WAL 写入（写帧、写头、更新会话摘要）。
   - 收到第一次事件后，我们等 60ms；如果 60ms 内又有新写入就顺延窗口，
     直到连续 60ms 没动静才触发一次回调，避免读到写了一半的数据，也防止重复刷库。
"""

from __future__ import annotations

import logging
import os
import re
import select
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

logger = logging.getLogger(__name__)

# 匹配微信 4.x 消息分库：message_0.db / message_1.db / ...
_MESSAGE_SHARD_RE = re.compile(r"^message_(\d+)\.db$")

# macOS 专属打开标志：只监听事件，不读写文件内容、不阻止磁盘卸载
_O_EVTONLY = getattr(os, "O_EVTONLY", os.O_RDONLY)

# 需要关注的内核文件事件（写入、扩容、删除/重命名重建）
_VNODE_FFLAGS = (
    select.KQ_NOTE_WRITE
    | select.KQ_NOTE_EXTEND
    | select.KQ_NOTE_ATTRIB
    | select.KQ_NOTE_DELETE
    | select.KQ_NOTE_RENAME
    | select.KQ_NOTE_REVOKE
)
_REOPEN_FFLAGS = (
    select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
)


@dataclass(frozen=True)
class WalChangeEvent:
    """经过防抖合并后的一次 WAL 变更通知。"""

    changed_paths: tuple[Path, ...]
    event_count: int
    triggered_at: float


def find_latest_message_wal(db_storage_dir: Path | str) -> Optional[Path]:
    """在 db_storage/message/ 中定位编号最大的 message_N.db 对应的 -wal 文件。"""
    msg_dir = Path(db_storage_dir) / "message"
    if not msg_dir.is_dir():
        return None

    shards: list[tuple[int, Path]] = []
    for entry in msg_dir.iterdir():
        m = _MESSAGE_SHARD_RE.match(entry.name)
        if m and entry.is_file():
            shards.append((int(m.group(1)), entry))

    if not shards:
        return None

    # 优先选编号最大且已有 -wal 的分库；如果都没有 -wal，则退回编号最大的 .db 对应的 -wal 路径
    shards.sort(key=lambda item: item[0], reverse=True)
    for _, db_path in shards:
        wal_path = Path(f"{db_path}-wal")
        if wal_path.is_file():
            return wal_path
    return Path(f"{shards[0][1]}-wal")


def find_wal_watch_targets(db_storage_dir: Path | str) -> list[Path]:
    """发现微信 db_storage 下需要监听的两个核心 WAL 文件：session.db-wal 与最新 message_N.db-wal。"""
    root = Path(db_storage_dir)
    targets: list[Path] = []

    session_wal = root / "session" / "session.db-wal"
    if session_wal.is_file():
        targets.append(session_wal)

    latest_msg_wal = find_latest_message_wal(root)
    if latest_msg_wal is not None and latest_msg_wal.is_file():
        targets.append(latest_msg_wal)

    return targets


class WalWatcher:
    """基于 macOS kqueue 的后台 WAL 文件监听器（带可配置防抖，默认 60ms）。"""

    def __init__(
        self,
        watch_paths: Sequence[Path | str],
        on_change: Callable[[WalChangeEvent], None],
        debounce_ms: float = 60.0,
    ) -> None:
        if debounce_ms < 0:
            raise ValueError("debounce_ms 不能为负数")
        self._watch_paths: list[Path] = [Path(p) for p in watch_paths]
        if not self._watch_paths:
            raise ValueError("watch_paths 不能为空，至少需要监听一个 -wal 文件")

        for p in self._watch_paths:
            if p.name.endswith("-shm"):
                raise ValueError(f"安全拦截：绝不允许监听或触碰 -shm 文件: {p}")

        self._on_change = on_change
        self._debounce_sec = debounce_ms / 1000.0

        self._kq: Optional[select.kqueue] = None
        self._fd_to_path: dict[int, Path] = {}
        self._wake_r: Optional[int] = None
        self._wake_w: Optional[int] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    @classmethod
    def for_db_storage(
        cls,
        db_storage_dir: Path | str,
        on_change: Callable[[WalChangeEvent], None],
        debounce_ms: float = 60.0,
    ) -> "WalWatcher":
        """快捷构造：自动发现 db_storage 里的 session.db-wal 和最新 message_N.db-wal。"""
        targets = find_wal_watch_targets(db_storage_dir)
        if not targets:
            raise FileNotFoundError(
                f"在 {db_storage_dir} 下未找到 session.db-wal 或 message_N.db-wal"
            )
        return cls(targets, on_change=on_change, debounce_ms=debounce_ms)

    @property
    def watch_paths(self) -> tuple[Path, ...]:
        return tuple(self._watch_paths)

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """注册 kqueue 内核监听并在后台线程中启动事件循环。"""
        with self._lock:
            if self.is_running:
                return
            self._stop_event.clear()
            self._kq = select.kqueue()
            self._wake_r, self._wake_w = os.pipe()
            os.set_blocking(self._wake_r, False)

            try:
                # 注册自唤醒管道：调用 stop() 时往管道写 1 字节，立刻唤醒阻塞中的 kqueue
                wake_ev = select.kevent(
                    self._wake_r,
                    filter=select.KQ_FILTER_READ,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                )
                self._kq.control([wake_ev], 0, 0)

                for path in self._watch_paths:
                    self._register_file(path)
            except Exception:
                self._close_resources()
                raise

            self._thread = threading.Thread(
                target=self._run_loop,
                name="wechat-wal-kqueue-watcher",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """优雅停止监听并释放所有文件描述符与 kqueue 句柄。"""
        self._stop_event.set()
        wake_w = self._wake_w
        if wake_w is not None:
            try:
                os.write(wake_w, b"\x01")
            except OSError:
                pass

        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

        with self._lock:
            self._close_resources()
            self._thread = None

    def __enter__(self) -> "WalWatcher":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()

    def _register_file(self, path: Path) -> None:
        assert self._kq is not None
        if not path.exists():
            raise FileNotFoundError(f"要监听的文件不存在: {path}")
        fd = os.open(os.fsencode(path), _O_EVTONLY)
        try:
            ev = select.kevent(
                fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
                fflags=_VNODE_FFLAGS,
            )
            self._kq.control([ev], 0, 0)
            self._fd_to_path[fd] = path
        except Exception:
            os.close(fd)
            raise

    def _reopen_file(self, old_fd: int, path: Path) -> None:
        """当 SQLite checkpoint 重建了 -wal 文件时，关闭失效 fd 并重新挂载新 inode。"""
        self._fd_to_path.pop(old_fd, None)
        try:
            os.close(old_fd)
        except OSError:
            pass
        if path.exists() and self._kq is not None:
            try:
                self._register_file(path)
            except OSError as exc:
                logger.warning("重新监听 %s 失败: %s", path, exc)

    def _close_resources(self) -> None:
        for fd in list(self._fd_to_path.keys()):
            try:
                os.close(fd)
            except OSError:
                pass
        self._fd_to_path.clear()

        for pipe_fd in (self._wake_r, self._wake_w):
            if pipe_fd is not None:
                try:
                    os.close(pipe_fd)
                except OSError:
                    pass
        self._wake_r = None
        self._wake_w = None

        if self._kq is not None:
            try:
                self._kq.close()
            except OSError:
                pass
            self._kq = None

    def _run_loop(self) -> None:
        pending_paths: dict[Path, None] = {}
        pending_count = 0
        deadline: Optional[float] = None

        while not self._stop_event.is_set():
            kq = self._kq
            if kq is None:
                break

            timeout: Optional[float]
            if deadline is None:
                # 没待处理事件：彻底在内核里休眠，0% CPU
                timeout = None
            else:
                timeout = max(0.0, deadline - time.monotonic())

            try:
                events = kq.control(None, 32, timeout)
            except OSError:
                if self._stop_event.is_set():
                    break
                raise

            if self._stop_event.is_set():
                break

            if events:
                for ev in events:
                    if ev.ident == self._wake_r:
                        # 收到停止信号
                        return
                    path = self._fd_to_path.get(ev.ident)
                    if path is None:
                        continue
                    pending_paths[path] = None
                    pending_count += 1
                    # 尾沿防抖：只要 60ms 内有新写入，就把触发时间顺延 60ms
                    deadline = time.monotonic() + self._debounce_sec
                    if ev.fflags & _REOPEN_FFLAGS:
                        self._reopen_file(ev.ident, path)

            # 如果防抖计时到期，合并触发一次回调
            if deadline is not None and time.monotonic() >= deadline:
                event = WalChangeEvent(
                    changed_paths=tuple(pending_paths.keys()),
                    event_count=pending_count,
                    triggered_at=time.time(),
                )
                pending_paths.clear()
                pending_count = 0
                deadline = None
                try:
                    self._on_change(event)
                except Exception:
                    logger.exception("WalWatcher 回调执行出错")
