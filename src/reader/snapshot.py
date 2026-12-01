"""APFS clonefile 零拷贝数据库快照模块。

安全铁律：
1. 绝不直接打开微信原始 .db 文件；所有读取必须先克隆到私有临时目录。
2. 只克隆目标 `.db` 以及同名 `.db-wal`（如果存在），绝不碰 `-shm`。
3. 借助 macOS APFS 的 Copy-on-Write（写时复制），克隆 GB 级文件也是毫秒级且几乎不占额外空间。
"""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, TypeVar

T = TypeVar("T")

# 微信 4.x 在 macOS 上的默认数据根目录（仅用于路径发现，绝不直开原库）
WECHAT4_FILES_ROOT = (
    Path.home()
    / "Library"
    / "Containers"
    / "com.tencent.xinWeChat"
    / "Data"
    / "Documents"
    / "xwechat_files"
)

# macOS 系统动态库：clonefile() 系统调用就位于 libSystem.B.dylib 中
_LIBSYSTEM_PATH = "/usr/lib/libSystem.B.dylib"
_libsystem: Optional[ctypes.CDLL] = None


class SnapshotError(OSError):
    """快照创建失败时抛出的异常。"""


def _get_clonefile_fn():
    """延迟加载 macOS 的 clonefile(src, dst, flags) C 函数。"""
    global _libsystem
    if _libsystem is None:
        # use_errno=True 会让 ctypes 自动保存线程安全的 errno，失败时可精准定位原因
        _libsystem = ctypes.CDLL(_LIBSYSTEM_PATH, use_errno=True)
        _libsystem.clonefile.argtypes = [
            ctypes.c_char_p,  # const char *src
            ctypes.c_char_p,  # const char *dst
            ctypes.c_uint32,  # uint32_t flags
        ]
        _libsystem.clonefile.restype = ctypes.c_int
    return _libsystem.clonefile


def clonefile(src: Path | str, dst: Path | str, flags: int = 0) -> None:
    """调用 macOS APFS 原生 clonefile() 执行零拷贝克隆。

    参数:
        src: 源文件路径（必须已存在）。
        dst: 目标文件路径（必须尚不存在，否则内核会返回 EEXIST）。
        flags: clonefile 标志位，默认 0。

    异常:
        SnapshotError: 当权限不足、跨磁盘卷、目标已存在或文件系统不支持 APFS CoW 时抛出。
    """
    src_path = Path(src)
    dst_path = Path(dst)

    fn = _get_clonefile_fn()
    ret = fn(os.fsencode(src_path), os.fsencode(dst_path), flags)
    if ret != 0:
        err = ctypes.get_errno()
        msg = os.strerror(err)
        hint = ""
        if err in (errno.EPERM, errno.EACCES):
            hint = (
                "（提示：如果是访问微信容器目录，请在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」"
                "中勾选当前终端或 Orca 后重启）"
            )
        elif err == errno.EXDEV:
            hint = "（提示：源文件与目标临时目录不在同一个 APFS 卷上，无法零拷贝）"
        elif err == errno.ENOTSUP:
            hint = "（提示：当前文件系统不支持 APFS clonefile）"
        raise SnapshotError(
            err,
            f"clonefile 失败: {src_path} -> {dst_path}: [{errno.errorcode.get(err, err)}] {msg}{hint}",
        )


@dataclass
class DbSnapshot:
    """一次数据库快照的句柄，支持 with 上下文自动清理临时副本。"""

    source_db: Path
    db_path: Path
    wal_path: Optional[Path]
    temp_dir: Path
    elapsed_ms: float
    _cleaned: bool = False

    def cleanup(self) -> None:
        """删除本次快照的私有临时目录（绝不影响源文件）。"""
        if self._cleaned:
            return
        self._cleaned = True
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def __enter__(self) -> "DbSnapshot":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup()


def _validate_source_db_path(src_db: Path) -> None:
    """安全守卫：拒绝任何 -shm / -wal 文件被当作主库传入。"""
    name = src_db.name
    if name.endswith("-shm"):
        raise ValueError(f"安全拦截：绝不允许触碰或克隆 -shm 文件: {src_db}")
    if name.endswith("-wal"):
        raise ValueError(f"请传入主 .db 文件路径，-wal 会自动随主库一并克隆: {src_db}")
    if not src_db.is_file():
        raise FileNotFoundError(f"找不到源数据库文件: {src_db}")


def create_snapshot(
    src_db: Path | str,
    base_temp_dir: Optional[Path | str] = None,
) -> DbSnapshot:
    """为单个 SQLite/WCDB 数据库创建 APFS 零拷贝快照。

    执行步骤：
    1. 校验源路径（拦截 -shm）。
    2. 创建本次快照专属的私有临时目录（权限 0700，仅当前用户可读写）。
    3. 调用 clonefile 零拷贝主库 `.db`。
    4. 如果同目录下存在 `<name>.db-wal`，同样用 clonefile 零拷贝过去。
    5. 全程绝不 stat、绝不打开、绝不克隆 `<name>.db-shm`。
    """
    src_path = Path(src_db)
    _validate_source_db_path(src_path)

    t0 = time.perf_counter()
    temp_dir = Path(
        tempfile.mkdtemp(
            prefix="wechat_snap_",
            dir=str(base_temp_dir) if base_temp_dir is not None else None,
        )
    )

    try:
        dst_db = temp_dir / src_path.name
        clonefile(src_path, dst_db)

        # 检查并克隆伴生 -wal 文件（WAL 里存着微信最近写入、尚未合并进主库的新消息）
        src_wal = Path(f"{src_path}-wal")
        dst_wal: Optional[Path] = None
        if src_wal.is_file():
            candidate_wal = temp_dir / src_wal.name
            try:
                clonefile(src_wal, candidate_wal)
                dst_wal = candidate_wal
            except SnapshotError as exc:
                # 极少数情况：刚检查完 exists，微信刚好做完 checkpoint 把 -wal 删除了
                if exc.errno == errno.ENOENT:
                    dst_wal = None
                else:
                    raise

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return DbSnapshot(
            source_db=src_path,
            db_path=dst_db,
            wal_path=dst_wal,
            temp_dir=temp_dir,
            elapsed_ms=elapsed_ms,
        )
    except Exception:
        # 任何一步失败都要顺手把建了一半的临时目录删干净，防止留下垃圾文件
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def with_snapshot_retry(
    src_db: Path | str,
    reader_fn: Callable[[DbSnapshot], T],
    max_retries: int = 3,
    retry_delay_sec: float = 0.05,
    base_temp_dir: Optional[Path | str] = None,
) -> T:
    """带自动重试的快照读取包装器。

    为什么需要重试？
    如果在 clonefile 克隆 .db 和 -wal 的微秒间隙里，微信恰好正在做 WAL checkpoint，
    拿到的副本可能处于半提交状态，SQLite/SQLCipher 打开时会报 `malformed`。
    遇到这种情况，丢弃旧副本、等几十毫秒重拍一张新快照即可恢复。
    """
    last_error: Optional[Exception] = None
    for attempt in range(1, max_retries + 1):
        with create_snapshot(src_db, base_temp_dir=base_temp_dir) as snap:
            try:
                return reader_fn(snap)
            except Exception as exc:
                msg = str(exc).lower()
                is_transient = "malformed" in msg or "not a database" in msg
                if is_transient and attempt < max_retries:
                    last_error = exc
                    time.sleep(retry_delay_sec)
                    continue
                raise
    assert last_error is not None
    raise last_error


def discover_wechat_db_dirs(
    root: Path = WECHAT4_FILES_ROOT,
) -> list[Path]:
    """只读发现本机微信 4.x 的 db_storage 目录（只列出目录，绝不打开任何 .db）。"""
    if not root.exists():
        return []
    db_dirs: list[Path] = []
    for entry in sorted(root.iterdir()):
        candidate = entry / "db_storage"
        if candidate.is_dir():
            db_dirs.append(candidate)
    return db_dirs


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        print("用法: python3 -m src.reader.snapshot <某个.db文件路径>")
        print("说明: 将使用 APFS clonefile 零拷贝该 .db 和伴生 -wal（绝不碰 -shm），验证后自动清理。")
        raise SystemExit(1)

    target = Path(sys.argv[1]).expanduser()
    with create_snapshot(target) as snap:
        files = sorted(p.name for p in snap.temp_dir.iterdir())
        src_ino = target.stat().st_ino
        dst_ino = snap.db_path.stat().st_ino
        print(f"✅ 快照成功！耗时: {snap.elapsed_ms:.3f} ms")
        print(f"   临时目录: {snap.temp_dir}")
        print(f"   拷出文件: {files}（确认不含 -shm）")
        print(f"   inode 校验: 原文件={src_ino}, 副本={dst_ino}（不同说明是独立 CoW 副本）")
    print("🧹 临时目录已自动清理，原库零触碰。")

