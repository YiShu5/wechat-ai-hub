"""用前台微信进程已打开的文件描述符，把窗口绑定到工单所属的账号库。"""

import os
import re
import subprocess
from pathlib import Path

from src.rpa.vision import DesktopBlocked


def require_account(pid: int, db_storage_dir: Path) -> None:
    if type(pid) is not int or pid <= 0:
        raise DesktopBlocked("无法识别前台微信进程")
    try:
        listing = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-F0pftn"],
            capture_output=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise DesktopBlocked("无法核对前台微信的账号库") from None
    # lsof 的警告可能意味着枚举不完整。错误信息和原始文件列表都不进入日志。
    records = listing.stdout.split(b"\0\n")
    if (listing.returncode or listing.stderr or records[0] != f"p{pid}".encode()
            or records[-1] != b""):
        raise DesktopBlocked("未能完整取得微信进程的文件列表")

    roots = set()
    found_chat_db = False
    for record in records[1:-1]:
        fields = {part[:1]: part[1:] for part in record.split(b"\0")}
        if not record.startswith(b"f") or not fields.get(b"t"):
            raise DesktopBlocked("文件列表包含其他进程或格式异常")
        if fields.get(b"t") != b"REG":
            continue
        path = Path(os.fsdecode(fields.get(b"n", b"")))
        if not path.is_absolute():
            raise DesktopBlocked("微信进程有无法识别的打开文件")
        if not re.fullmatch(r".+\.db(?:-(?:shm|wal|journal))?", path.name):
            continue
        # session/session.db 和 message/message_N.db 是 reader 使用的聊天数据库。
        # 单有缓存、联系人库或遗留的 WAL 不足以确认当前账号。
        root = next((part for part in path.parents if part.name == "db_storage"), None)
        if root is None:
            continue
        roots.add(root.resolve())
        relative = path.relative_to(root).as_posix()
        if fields[b"f"].isdigit() and re.fullmatch(r"session/session\.db|message/message_[0-9]+\.db", relative):
            found_chat_db = True
    if not found_chat_db or roots != {Path(db_storage_dir).resolve()}:
        raise DesktopBlocked("前台微信账号库与工单不符或存在歧义")
