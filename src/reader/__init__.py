"""第 1 阶段：读层（APFS clonefile 快照 + SQLCipher4 解密 + zstd 解压 + kqueue 监听）。"""

from src.reader.cipher import (
    DEFAULT_KEY_CACHE,
    CipherError,
    KeyCache,
    load_keys_file,
    open_encrypted_snapshot,
    query_encrypted_db,
    read_db_salt,
)
from src.reader.codec import (
    ZSTD_MAGIC,
    compress_zstd,
    decode_message_content,
    decompress_zstd,
    hex_column_expr,
    is_zstd_compressed,
)
from src.reader.snapshot import (
    DbSnapshot,
    SnapshotError,
    clonefile,
    create_snapshot,
    discover_wechat_db_dirs,
    with_snapshot_retry,
)
from src.reader.watcher import (
    WalChangeEvent,
    WalWatcher,
    find_latest_message_wal,
    find_wal_watch_targets,
)
from src.reader.wechat_reader import (
    ChatMessage,
    Contact,
    KeysNotFoundError,
    SessionSummary,
    WeChatReader,
    message_table_name,
)

__all__ = [
    "ChatMessage",
    "CipherError",
    "Contact",
    "DEFAULT_KEY_CACHE",
    "DbSnapshot",
    "KeyCache",
    "KeysNotFoundError",
    "SessionSummary",
    "SnapshotError",
    "WalChangeEvent",
    "WalWatcher",
    "WeChatReader",
    "ZSTD_MAGIC",
    "clonefile",
    "compress_zstd",
    "create_snapshot",
    "decode_message_content",
    "decompress_zstd",
    "discover_wechat_db_dirs",
    "find_latest_message_wal",
    "find_wal_watch_targets",
    "hex_column_expr",
    "is_zstd_compressed",
    "load_keys_file",
    "message_table_name",
    "open_encrypted_snapshot",
    "query_encrypted_db",
    "read_db_salt",
    "with_snapshot_retry",
]
