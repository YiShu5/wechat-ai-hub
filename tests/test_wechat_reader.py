"""测试微信 4.x 统一只读数据层（会话列表 / 最近消息 / 联系人映射 / 动态分库枚举 / keys.json 提示）。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import sqlcipher3

from src.reader.cipher import WECHAT4_KDF_ITER, WECHAT4_PAGE_SIZE
from src.reader.codec import compress_zstd
from src.reader.wechat_reader import (
    KeysNotFoundError,
    WeChatReader,
    message_table_name,
)


def _create_encrypted_wal_db(db_path: Path, raw_key_hex: str) -> sqlcipher3.Connection:
    """构造一个与微信 4.x 格式一致的 SQLCipher4 + WAL 加密测试库，并保持连接模拟运行中状态。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    salt = os.urandom(16)
    enc_key = hashlib.pbkdf2_hmac(
        "sha512",
        bytes.fromhex(raw_key_hex),
        salt,
        WECHAT4_KDF_ITER,
        dklen=32,
    )
    conn = sqlcipher3.connect(str(db_path))
    conn.execute(f"PRAGMA key = \"x'{enc_key.hex()}{salt.hex()}'\";")
    conn.execute(f"PRAGMA cipher_page_size = {WECHAT4_PAGE_SIZE};")
    conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")
    conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA wal_autocheckpoint=0;")
    return conn


class TestWeChatReader(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wechat_reader_test_"))
        self.account_dir = self.root / "wxid_me_1234"
        self.db_storage = self.account_dir / "db_storage"
        self.keys_path = self.root / "keys.json"
        self.open_conns: list[sqlcipher3.Connection] = []

        # 为不同分库生成各自独立的 64 位十六进制原始密钥
        self.keys = {
            "session/session.db": os.urandom(32).hex(),
            "contact/contact.db": os.urandom(32).hex(),
            "message/message_0.db": os.urandom(32).hex(),
            "message/message_1.db": os.urandom(32).hex(),
            "message/message_10.db": os.urandom(32).hex(),
        }
        self.keys_path.write_text(json.dumps(self.keys, indent=2), encoding="utf-8")

        self._build_contact_db()
        self._build_session_db()
        self._build_message_shards()

    def tearDown(self) -> None:
        for conn in self.open_conns:
            conn.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _build_contact_db(self) -> None:
        conn = _create_encrypted_wal_db(
            self.db_storage / "contact" / "contact.db",
            self.keys["contact/contact.db"],
        )
        self.open_conns.append(conn)
        conn.execute(
            "CREATE TABLE contact (username TEXT, nick_name TEXT, remark TEXT, alias TEXT)"
        )
        conn.executemany(
            "INSERT INTO contact VALUES (?, ?, ?, ?)",
            [
                ("wxid_alice", "爱丽丝", "产品经理小爱", "alice_pm"),  # 优先 remark
                ("wxid_bob", "老王", "", "bob_dev"),                   # 其次 nick_name
                ("wxid_carol", "", "", "carol_id"),                    # 再次 alias
                ("wxid_me", "我自己", "", ""),
                ("123456@chatroom", "AI 产品讨论群", "", ""),
            ],
        )
        conn.commit()

    def _build_session_db(self) -> None:
        conn = _create_encrypted_wal_db(
            self.db_storage / "session" / "session.db",
            self.keys["session/session.db"],
        )
        self.open_conns.append(conn)
        conn.execute(
            "CREATE TABLE SessionTable ("
            "username TEXT, summary BLOB, unread_count INT, last_timestamp INT)"
        )
        conn.executemany(
            "INSERT INTO SessionTable VALUES (?, ?, ?, ?)",
            [
                ("wxid_alice", compress_zstd("明天的方案我发你了，记得看一下"), 2, 1700000200),
                ("123456@chatroom", "老王: 周五聚餐", 5, 1700000300),
                ("wxid_unknown", "你好", 0, 1700000100),
            ],
        )
        conn.commit()

    def _build_message_shards(self) -> None:
        table_alice = message_table_name("wxid_alice")
        table_group = message_table_name("123456@chatroom")

        # message_0.db：存早期消息
        c0 = _create_encrypted_wal_db(
            self.db_storage / "message" / "message_0.db",
            self.keys["message/message_0.db"],
        )
        self.open_conns.append(c0)
        c0.execute("CREATE TABLE Name2Id (user_name TEXT)")
        c0.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (1, 'wxid_alice')")
        c0.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (2, 'wxid_me')")
        c0.execute(
            f'CREATE TABLE "{table_alice}" ('
            "local_id INT, server_id INT, local_type INT, create_time INT, "
            "real_sender_id INT, message_content BLOB)"
        )
        c0.execute(
            f'INSERT INTO "{table_alice}" VALUES (1, 1001, 1, 1700000010, 1, ?)',
            ("早期普通短消息",),
        )
        c0.commit()

        # message_1.db：空分库（没有 alice 的表，验证跨分库时能自动跳过）
        c1 = _create_encrypted_wal_db(
            self.db_storage / "message" / "message_1.db",
            self.keys["message/message_1.db"],
        )
        self.open_conns.append(c1)
        c1.execute("CREATE TABLE Name2Id (user_name TEXT)")
        c1.commit()

        # message_10.db：最新分库，存着留在 -wal 里的最新压缩消息 + 群消息
        c10 = _create_encrypted_wal_db(
            self.db_storage / "message" / "message_10.db",
            self.keys["message/message_10.db"],
        )
        self.open_conns.append(c10)
        c10.execute("CREATE TABLE Name2Id (user_name TEXT)")
        c10.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (1, 'wxid_alice')")
        c10.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (2, 'wxid_me')")
        c10.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (3, 'wxid_bob')")
        c10.execute(
            f'CREATE TABLE "{table_alice}" ('
            "local_id INT, server_id INT, local_type INT, create_time INT, "
            "real_sender_id INT, message_content BLOB)"
        )
        c10.execute(
            f'INSERT INTO "{table_alice}" VALUES (2, 1002, 1, 1700000100, 2, ?)',
            ("收到，我马上看",),
        )
        c10.execute(
            f'INSERT INTO "{table_alice}" VALUES (3, 1003, 1, 1700000200, 1, ?)',
            (compress_zstd("【长消息】明天的方案细节如下：" + ("详细条款。" * 20)),),
        )
        c10.execute(
            f'CREATE TABLE "{table_group}" ('
            "local_id INT, server_id INT, local_type INT, create_time INT, "
            "real_sender_id INT, message_content BLOB)"
        )
        c10.execute(
            f'INSERT INTO "{table_group}" VALUES (1, 2001, 1, 1700000300, 3, ?)',
            ("周五聚餐去哪吃？",),
        )
        c10.commit()

        # 干扰文件：不应被 list_message_dbs() 枚举
        for decoy in ("biz_message_99.db", "media_0.db", "message_fts.db"):
            (self.db_storage / "message" / decoy).write_bytes(b"decoy")

    def test_missing_keys_json_gives_friendly_error(self) -> None:
        reader = WeChatReader(
            db_storage_dir=self.db_storage,
            keys_path=self.root / "not_exist_keys.json",
        )
        with self.assertRaises(KeysNotFoundError) as ctx:
            reader.get_sessions()
        msg = str(ctx.exception)
        self.assertIn("keys.json", msg)
        self.assertIn(".gitignore", msg)
        self.assertIn("session/session.db", msg)

    def test_dynamic_message_shard_enumeration(self) -> None:
        reader = WeChatReader(db_storage_dir=self.db_storage, keys_path=self.keys_path)
        names = [p.name for p in reader.list_message_dbs()]
        # 严格按整数编号排序（0 -> 1 -> 10），并忽略 biz_message / media / fts
        self.assertEqual(names, ["message_0.db", "message_1.db", "message_10.db"])

        # 模拟运行中途微信新滚动出一个 message_11.db，无需重启即可动态发现
        new_shard = self.db_storage / "message" / "message_11.db"
        new_shard.write_bytes(b"placeholder")
        names_after = [p.name for p in reader.list_message_dbs()]
        self.assertEqual(
            names_after,
            ["message_0.db", "message_1.db", "message_10.db", "message_11.db"],
        )

    def test_contacts_sessions_and_cross_shard_messages(self) -> None:
        reader = WeChatReader(
            db_storage_dir=self.db_storage,
            keys_path=self.keys_path,
        )
        # 验证从 wxid_me_1234 自动推断出 self_wxid = wxid_me
        self.assertEqual(reader.self_wxid, "wxid_me")

        # 1. 联系人昵称优先级：remark > nick_name > alias > username
        contacts = reader.get_contact_map()
        self.assertEqual(contacts["wxid_alice"].display_name, "产品经理小爱")
        self.assertEqual(contacts["wxid_bob"].display_name, "老王")
        self.assertEqual(contacts["wxid_carol"].display_name, "carol_id")

        # 2. 会话列表（倒序 + 昵称映射 + zstd 摘要解压 + 群聊标识）
        sessions = reader.get_sessions(limit=10, contact_map=contacts)
        self.assertEqual(len(sessions), 3)
        self.assertEqual(sessions[0].username, "123456@chatroom")
        self.assertEqual(sessions[0].display_name, "AI 产品讨论群")
        self.assertTrue(sessions[0].is_group)
        self.assertEqual(sessions[0].unread_count, 5)

        self.assertEqual(sessions[1].username, "wxid_alice")
        self.assertEqual(sessions[1].display_name, "产品经理小爱")
        self.assertFalse(sessions[1].is_group)
        self.assertEqual(sessions[1].summary, "明天的方案我发你了，记得看一下")

        self.assertEqual(sessions[2].display_name, "wxid_unknown")

        # 3. 跨分库读取最近消息（message_0.db + message_10.db 归并，zstd 自动解压）
        msgs_desc = reader.get_recent_messages("wxid_alice", limit=10, contact_map=contacts)
        self.assertEqual(len(msgs_desc), 3)
        self.assertEqual([m.local_id for m in msgs_desc], [3, 2, 1])
        self.assertEqual(msgs_desc[0].source_db, "message_10.db")
        self.assertTrue(msgs_desc[0].content.startswith("【长消息】明天的方案细节如下："))
        self.assertEqual(msgs_desc[0].sender_name, "产品经理小爱")
        self.assertFalse(msgs_desc[0].is_from_me)

        self.assertEqual(msgs_desc[1].sender, "wxid_me")
        self.assertTrue(msgs_desc[1].is_from_me)
        self.assertEqual(msgs_desc[1].content, "收到，我马上看")

        self.assertEqual(msgs_desc[2].source_db, "message_0.db")
        self.assertEqual(msgs_desc[2].content, "早期普通短消息")

        # 正序排列（适合聊天窗口自上而下渲染）
        msgs_asc = reader.get_recent_messages(
            "wxid_alice", limit=10, ascending=True, contact_map=contacts
        )
        self.assertEqual([m.local_id for m in msgs_asc], [1, 2, 3])
        # 验证第二次读取命中了 PBKDF2 内存页密钥缓存
        self.assertGreater(reader.key_cache.stats.hits, 0)

        # 4. 群聊发言人通过 Name2Id -> contact_map 精准翻译成昵称
        group_msgs = reader.get_recent_messages("123456@chatroom", limit=5, contact_map=contacts)
        self.assertEqual(len(group_msgs), 1)
        self.assertEqual(group_msgs[0].sender, "wxid_bob")
        self.assertEqual(group_msgs[0].sender_name, "老王")
        self.assertEqual(group_msgs[0].content, "周五聚餐去哪吃？")


if __name__ == "__main__":
    unittest.main(verbosity=2)
