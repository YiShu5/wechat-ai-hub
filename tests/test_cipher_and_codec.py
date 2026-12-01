"""端到端测试：APFS 零拷贝快照 + SQLCipher4 解密（PBKDF2 记忆化）+ zstd 解压与 hex() 防乱码。"""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import time
import unittest
from pathlib import Path

import sqlcipher3
import zstandard as zstd

from src.reader.cipher import (
    WECHAT4_KDF_ITER,
    WECHAT4_PAGE_SIZE,
    CipherError,
    KeyCache,
    open_encrypted_snapshot,
    query_encrypted_db,
    read_db_salt,
)
from src.reader.codec import (
    ZSTD_MAGIC,
    compress_zstd,
    decode_message_content,
    hex_column_expr,
    is_zstd_compressed,
)
from src.reader.snapshot import create_snapshot


def _compress_without_content_size(text: str) -> bytes:
    """用流式压缩构造“帧头不含解压长度”的 zstd 数据（模拟微信真实边缘情况）。"""
    cctx = zstd.ZstdCompressor(level=3)
    buf = io.BytesIO()
    with cctx.stream_writer(buf, closefd=False) as writer:
        writer.write(text.encode("utf-8"))
    return buf.getvalue()


class TestCipherAndCodecPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.work_dir = Path(tempfile.mkdtemp(prefix="wechat4_sim_"))
        self.src_db = self.work_dir / "message_0.db"

        # 构造与微信 4.x 字节格式完全一致的 SQLCipher4 加密库（含 WAL 和 SHM）
        self.raw_key_hex = os.urandom(32).hex()
        self.salt = os.urandom(16)
        enc_key = hashlib.pbkdf2_hmac(
            "sha512",
            bytes.fromhex(self.raw_key_hex),
            self.salt,
            WECHAT4_KDF_ITER,
            dklen=32,
        )

        self.live_conn = sqlcipher3.connect(str(self.src_db))
        self.live_conn.execute(f"PRAGMA key = \"x'{enc_key.hex()}{self.salt.hex()}'\";")
        self.live_conn.execute(f"PRAGMA cipher_page_size = {WECHAT4_PAGE_SIZE};")
        self.live_conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")
        self.live_conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
        self.live_conn.execute("PRAGMA journal_mode=WAL;")
        self.live_conn.execute("PRAGMA wal_autocheckpoint=0;")
        self.live_conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, message_content BLOB)"
        )

        # 消息 1：短文本，直接明文存进主库
        self.short_text = "今晚 8 点开会，别忘了"
        self.live_conn.execute(
            "INSERT INTO messages (id, message_content) VALUES (1, ?)",
            (self.short_text,),
        )
        self.live_conn.commit()
        self.live_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

        # 消息 2：长文本，经 zstd 压缩后留在 -wal 里（模拟刚收到的长消息）
        self.long_text = "【报销发票通知】" + ("这是一段很长的微信聊天记录，会被 zstd 压缩。" * 30)
        compressed_long = compress_zstd(self.long_text)
        self.assertTrue(compressed_long.startswith(ZSTD_MAGIC))

        # 消息 3：XML 卡片消息，使用不含长度帧头的流式 zstd + 末尾 \x00，留在 -wal 里
        self.xml_text = "<msg><appmsg><title>月度报销发票清单</title><des>点击查看详情</des></appmsg></msg>"
        compressed_xml = _compress_without_content_size(self.xml_text + "\x00")
        self.assertTrue(compressed_xml.startswith(ZSTD_MAGIC))

        self.live_conn.execute(
            "INSERT INTO messages (id, message_content) VALUES (2, ?)",
            (compressed_long,),
        )
        self.live_conn.execute(
            "INSERT INTO messages (id, message_content) VALUES (3, ?)",
            (compressed_xml,),
        )
        self.live_conn.commit()

        # 确认磁盘上同时存在 .db、-wal、-shm
        self.assertTrue(self.src_db.is_file())
        self.assertTrue(Path(f"{self.src_db}-wal").is_file())
        self.assertTrue(Path(f"{self.src_db}-shm").is_file())

    def tearDown(self) -> None:
        self.live_conn.close()
        for child in self.work_dir.iterdir():
            child.unlink(missing_ok=True)
        self.work_dir.rmdir()

    def test_end_to_end_snapshot_decrypt_cache_and_zstd(self) -> None:
        cache = KeyCache()
        sql = f"SELECT id, {hex_column_expr('message_content')} FROM messages ORDER BY id"

        # 第 1 次查询：缓存未命中，需要跑 256,000 轮 PBKDF2
        t0 = time.perf_counter()
        rows_first = query_encrypted_db(
            self.src_db, self.raw_key_hex, sql, key_cache=cache
        )
        t_first_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(cache.stats.misses, 1)
        self.assertEqual(cache.stats.hits, 0)

        # 第 2 次查询：命中内存页密钥缓存，跳过 256,000 轮 PBKDF2！
        t1 = time.perf_counter()
        rows_second = query_encrypted_db(
            self.src_db, self.raw_key_hex, sql, key_cache=cache
        )
        t_second_ms = (time.perf_counter() - t1) * 1000.0
        self.assertEqual(cache.stats.misses, 1)
        self.assertEqual(cache.stats.hits, 1)

        print(
            f"\n[实测] 全流程（APFS快照 + SQLCipher4解密 + 查询）"
            f"首次(算PBKDF2)={t_first_ms:.2f} ms -> 二次(命中缓存)={t_second_ms:.2f} ms"
            f"（提速 {t_first_ms / max(t_second_ms, 0.01):.1f}x）"
        )
        self.assertEqual(rows_first, rows_second)

        # 用 hex() 防乱码解码 + zstd 解压还原全部 3 条消息
        decoded = {
            msg_id: decode_message_content(hex_val, is_hex=True)
            for msg_id, hex_val in rows_second
        }
        self.assertEqual(decoded[1], self.short_text)
        self.assertEqual(decoded[2], self.long_text)
        self.assertEqual(decoded[3], self.xml_text)

        # 验证架构文档第 3 节的坑 1：SQL LIKE 搜不到 zstd 压缩后的关键词，Python 解压后可以搜到
        like_rows = query_encrypted_db(
            self.src_db,
            self.raw_key_hex,
            "SELECT id FROM messages WHERE message_content LIKE '%报销发票%'",
            key_cache=cache,
        )
        self.assertEqual(like_rows, [], "压缩消息在磁盘上是二进制，SQL LIKE 搜不到")
        matched_ids = [
            msg_id for msg_id, text in decoded.items() if "报销发票" in text
        ]
        self.assertEqual(matched_ids, [2, 3])

    def test_snapshot_is_query_only_and_salt_matches(self) -> None:
        cache = KeyCache()
        with create_snapshot(self.src_db) as snap:
            self.assertEqual(read_db_salt(snap.db_path), self.salt)
            with open_encrypted_snapshot(snap, self.raw_key_hex, key_cache=cache) as conn:
                with self.assertRaises(sqlcipher3.OperationalError):
                    conn.execute("DELETE FROM messages WHERE id = 1")

    def test_wrong_key_raises_cipher_error(self) -> None:
        wrong_key = ("00" * 31) + "ff"
        if wrong_key == self.raw_key_hex:
            wrong_key = "11" * 32
        with self.assertRaises(CipherError):
            query_encrypted_db(
                self.src_db,
                wrong_key,
                "SELECT count(*) FROM messages",
                key_cache=KeyCache(),
                max_retries=1,
            )

    def test_codec_helpers(self) -> None:
        raw = compress_zstd("你好，微信 4.x")
        self.assertTrue(is_zstd_compressed(raw))
        self.assertFalse(is_zstd_compressed(b"plain text"))
        self.assertEqual(decode_message_content(raw), "你好，微信 4.x")
        self.assertEqual(decode_message_content(raw.hex(), is_hex=True), "你好，微信 4.x")
        self.assertEqual(decode_message_content("普通短消息"), "普通短消息")
        self.assertEqual(decode_message_content(None), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
