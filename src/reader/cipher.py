"""SQLCipher4 解密与 PBKDF2 密钥记忆化缓存模块。

核心原理（对应 docs/01-architecture.md 第 2 节）：
1. 微信 4.x 数据库使用 SQLCipher4（AES-256-CBC，页大小 4096，HMAC-SHA512，PBKDF2 迭代 256,000 轮）。
2. 每个加密 .db 文件开头的 16 字节是随机 salt（盐值）。
3. 真正的页加密密钥 = PBKDF2-HMAC-SHA512(原始 32 字节密钥, salt, 256000 轮)。
4. 256,000 轮哈希每次要花 ~40ms；因为同一个数据库的 salt 不会变，
   我们算完一次后把结果缓存在内存（记忆化），后续直接把 96 位十六进制的
   `x'<页密钥64位><salt32位>'` 交给 SQLCipher4，就能跳过 PBKDF2，打开耗时降至 < 1ms！

安全铁律：
- 本模块只打开经过 APFS clonefile 克隆到临时目录的 `DbSnapshot` 副本，绝不直开原库。
"""

from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

import sqlcipher3

from src.reader.snapshot import DbSnapshot, with_snapshot_retry

# 微信 4.x SQLCipher4 固定加密参数
WECHAT4_PAGE_SIZE = 4096
WECHAT4_KDF_ITER = 256_000
WECHAT4_KEY_LEN = 32
WECHAT4_SALT_LEN = 16
SQLITE_PLAINTEXT_HEADER = b"SQLite format 3\x00"


class CipherError(RuntimeError):
    """数据库密钥格式错误或解密失败时抛出。"""


def read_db_salt(snapshot_db_path: Path | str) -> bytes:
    """从快照 .db 文件头读取前 16 字节随机 salt。"""
    path = Path(snapshot_db_path)
    with path.open("rb") as f:
        header = f.read(WECHAT4_SALT_LEN)

    if len(header) < WECHAT4_SALT_LEN:
        raise CipherError(f"数据库文件过短（不足 16 字节），无法读取 salt: {path}")
    if header == SQLITE_PLAINTEXT_HEADER:
        raise CipherError(f"该文件是未加密的明文 SQLite 数据库，无需 SQLCipher4 解密: {path}")
    return header


def _parse_raw_key(raw_key_hex: str) -> bytes:
    """校验并解析 64 位十六进制（32 字节）原始密钥。"""
    cleaned = raw_key_hex.strip().lower()
    if cleaned.startswith("0x"):
        cleaned = cleaned[2:]
    try:
        key_bytes = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise CipherError("原始密钥必须是合法的十六进制字符串（64 个字符 = 32 字节）") from exc

    if len(key_bytes) != WECHAT4_KEY_LEN:
        raise CipherError(
            f"原始密钥长度应为 32 字节（64 位十六进制），实际为 {len(key_bytes)} 字节"
        )
    return key_bytes


@dataclass
class KeyCacheStats:
    """密钥缓存命中统计（方便观察 PBKDF2 记忆化的加速效果）。"""

    hits: int = 0
    misses: int = 0


class KeyCache:
    """线程安全的 PBKDF2 页密钥记忆化缓存。

    缓存键是 (raw_key_bytes, salt)，缓存值是 32 字节派生后的 enc_key。
    同一个数据库只要 salt 不变，PBKDF2 256,000 轮只会算一次。
    """

    def __init__(self, iterations: int = WECHAT4_KDF_ITER) -> None:
        self._iterations = iterations
        self._cache: dict[tuple[bytes, bytes], bytes] = {}
        self._lock = threading.Lock()
        self.stats = KeyCacheStats()

    def derive_enc_key(self, raw_key_hex: str, salt: bytes) -> bytes:
        """根据 64 位十六进制原始密钥 + 16 字节 salt 派生（或命中缓存获取）32 字节页密钥。"""
        if len(salt) != WECHAT4_SALT_LEN:
            raise CipherError(f"salt 长度必须为 16 字节，实际为 {len(salt)} 字节")

        raw_key_bytes = _parse_raw_key(raw_key_hex)
        cache_key = (raw_key_bytes, salt)

        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self.stats.hits += 1
                return cached

        # 缓存未命中：在锁外执行 256,000 轮 PBKDF2-HMAC-SHA512，避免阻塞其他线程
        enc_key = hashlib.pbkdf2_hmac(
            "sha512",
            raw_key_bytes,
            salt,
            self._iterations,
            dklen=WECHAT4_KEY_LEN,
        )

        with self._lock:
            self._cache[cache_key] = enc_key
            self.stats.misses += 1
        return enc_key

    def build_pragma_key(self, raw_key_hex: str, salt: bytes) -> str:
        """构造 96 位十六进制 `x'<enc_key><salt>'` 字符串，让 SQLCipher4 跳过 PBKDF2。"""
        enc_key = self.derive_enc_key(raw_key_hex, salt)
        return f"x'{enc_key.hex()}{salt.hex()}'"

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self.stats = KeyCacheStats()


# 模块级默认缓存，整个进程内复用，免去重复做 256,000 轮 PBKDF2
DEFAULT_KEY_CACHE = KeyCache()


def load_keys_file(keys_path: Path | str = "keys.json") -> dict[str, str]:
    """从本地 keys.json 读取各分库密钥（注意：keys.json 已加入 .gitignore，绝不入库）。"""
    path = Path(keys_path)
    if not path.is_file():
        raise FileNotFoundError(f"未找到密钥文件: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise CipherError("keys.json 顶层必须是 JSON 对象（例如 {\"session.db\": \"<64位hex>\"}）")
    return {str(k): str(v) for k, v in data.items()}


@contextmanager
def open_encrypted_snapshot(
    snap: DbSnapshot,
    raw_key_hex: str,
    key_cache: Optional[KeyCache] = None,
) -> Iterator[sqlcipher3.Connection]:
    """用 SQLCipher4 + 记忆化页密钥打开【快照副本】（绝不直开原库）。

    注意一个容易踩的小细节：
    虽然我们只想“只读”，但因为快照目录里故意没有 `-shm`，SQLite 首次打开带 `-wal` 的
    快照时需要在临时目录里自动新建一份临时 `-shm` 并回放 `-wal`，所以连接本身不能加 `?mode=ro`。
    我们在配置完密钥后立刻执行 `PRAGMA query_only = ON;`，既能正常回放 `-wal`，
    又能从 SQL 层杜绝任何误写操作。
    """
    cache = key_cache or DEFAULT_KEY_CACHE
    salt = read_db_salt(snap.db_path)
    if raw_key_hex.startswith("enc:"):
        # 预派生的「每库页密钥」（来自运行态内存扫描 x'<页密钥><salt>'）：
        # 直接用 x'<页密钥><salt>' 交给 SQLCipher4，跳过 256000 轮 PBKDF2。
        enc_key_hex = raw_key_hex[4:].strip().lower()
        if len(enc_key_hex) != WECHAT4_KEY_LEN * 2 or any(
            c not in "0123456789abcdef" for c in enc_key_hex
        ):
            raise CipherError("enc: 预派生密钥必须是 64 位十六进制（32 字节页密钥）")
        pragma_key = f"x'{enc_key_hex}{salt.hex()}'"
    else:
        pragma_key = cache.build_pragma_key(raw_key_hex, salt)

    conn = sqlcipher3.connect(str(snap.db_path))
    try:
        conn.execute(f'PRAGMA key = "{pragma_key}";')
        conn.execute(f"PRAGMA cipher_page_size = {WECHAT4_PAGE_SIZE};")
        conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")
        conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
        conn.execute("PRAGMA query_only = ON;")

        # 立刻触发一次轻量读取，验证密钥是否正确、文件是否完好
        conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
        yield conn
    except sqlcipher3.DatabaseError as exc:
        msg = str(exc).lower()
        if "file is not a database" in msg or "hmac check failed" in msg:
            raise CipherError(
                f"SQLCipher4 解密失败（可能是密钥不匹配或遇到瞬态 checkpoint）: {exc}"
            ) from exc
        raise
    finally:
        conn.close()


def query_encrypted_db(
    src_db: Path | str,
    raw_key_hex: str,
    sql: str,
    params: Sequence[Any] = (),
    key_cache: Optional[KeyCache] = None,
    max_retries: int = 3,
) -> list[tuple[Any, ...]]:
    """端到端安全查询入口：APFS 零拷贝快照 → PBKDF2 记忆化解密 → 执行查询 → 自动清理副本。"""

    def _run(snap: DbSnapshot) -> list[tuple[Any, ...]]:
        with open_encrypted_snapshot(snap, raw_key_hex, key_cache=key_cache) as conn:
            return conn.execute(sql, params).fetchall()

    return with_snapshot_retry(src_db, _run, max_retries=max_retries)
