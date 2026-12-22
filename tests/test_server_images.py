"""聊天图片：V2 解密、按档位取图、编号校验，以及从消息库到 HTTP 接口的整条路。"""

import ctypes
import hashlib
import json
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from src.reader import ChatMessage
from src.server.app import create_app
from src.server.images import ImageKey, ImageStore, decrypt, image_size, load_image_key, main_stream
from tests.test_wechat_reader import _create_encrypted_wal_db

KEY = ImageKey(b"0123456789abcdef", 0xA5)
NAME = "ab" * 16
TALKER = "wxid_zhangsan"
CHAT = hashlib.md5(TALKER.encode()).hexdigest()
JPEG = b"\xff\xd8\xff" + bytes(range(200)) + b"\xff\xd9"
PNG = b"\x89PNG" + bytes(range(100))


def seal(data: bytes, key: ImageKey = KEY, head: int = 32, tail: int = 20) -> bytes:
    lib = ctypes.CDLL("/usr/lib/libSystem.dylib")
    out = ctypes.create_string_buffer(head + 16)
    moved = ctypes.c_size_t()
    lib.CCCrypt(0, 0, 3, key.aes, 16, None, data[:head], head, out, len(out), ctypes.byref(moved))
    return (b"\x07\x08V2\x08\x07" + struct.pack("<II", head, tail) + b"\x01" + out.raw[:moved.value]
            + data[head:len(data) - tail] + bytes(b ^ key.xor for b in data[len(data) - tail:]))


@unittest.skipUnless(sys.platform == "darwin", "CommonCrypto")
class ImageStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / CHAT / "2026-05" / "Img"
        self.folder.mkdir(parents=True)
        self.store = ImageStore(self.root, KEY)

    def put(self, suffix, data):
        (self.folder / f"{NAME}{suffix}.dat").write_bytes(data)

    def get(self, full):
        return self.store.get(CHAT, "2026-05", NAME, full)

    def test_decrypt_round_trip_and_damaged_input(self):
        for head in (32, 33, 47):
            self.assertEqual(decrypt(seal(JPEG, head=head), KEY), JPEG)
        sealed = seal(JPEG)
        for bad in (b"", b"\xff\xd8\xff", sealed[:14], sealed[:40], b"\x07\x08V1" + sealed[4:]):
            self.assertIsNone(decrypt(bad, KEY))

    def test_prefers_requested_size_and_reports_fallback(self):
        self.assertIsNone(self.get(True))
        self.put("_t", seal(JPEG))
        self.assertEqual(self.get(False), (JPEG, True))
        self.assertEqual(self.get(True), (JPEG, False))
        self.put("", seal(PNG))
        self.assertEqual(self.get(True), (PNG, True))
        self.put("_h", seal(PNG + b"high"))
        self.assertEqual(self.get(True), (PNG + b"high", True))
        self.assertEqual(self.get(False), (JPEG, True))

    def test_wrong_key_or_unconvertible_original_is_not_served(self):
        self.put("_t", seal(JPEG))
        self.put("", seal(b"wxgf" + bytes(100)))  # 没有 HEVC 数据，转不出来
        self.assertEqual(self.get(True), (JPEG, False))
        self.assertIsNone(ImageStore(self.root, ImageKey(b"f" * 16, 1)).get(CHAT, "2026-05", NAME, False))

    def test_wxgf_picks_picture_stream_not_alpha_mask(self):
        start = b"\x00\x00\x00\x01\x40\x01"
        mask, picture = start + b"m" * 10, start + b"p" * 50
        self.assertEqual(main_stream(b"wxgf-header" + mask + picture), picture)
        self.assertEqual(main_stream(b"wxgf-header" + picture), picture)
        self.assertIsNone(main_stream(b"wxgf-header"))

    def test_identifiers_cannot_leave_attach_folder(self):
        self.put("_t", seal(JPEG))
        for chat, month, name in (("..", "2026-05", NAME), (CHAT, "../..", NAME), (CHAT, "2026-05", "../x"),
                                  (CHAT, "2026-05", NAME + "\n"), (CHAT.upper(), "2026-05", NAME)):
            self.assertIsNone(self.store.get(chat, month, name, False))

    def test_reference_needs_key_and_local_file(self):
        stamp = int(time.mktime((2026, 5, 20, 12, 0, 0, 0, 0, -1)))
        row = ChatMessage(1, 1, TALKER, TALKER, "张三", 3, "", stamp, False, "message_0.db", image_name=NAME)
        self.assertIsNone(self.store.reference(row))
        self.put("_t", seal(JPEG))
        self.assertEqual(self.store.reference(row), f"{CHAT}/2026-05/{NAME}")
        self.assertIsNone(ImageStore(self.root, None).reference(row))

    def test_key_file_and_xml_size(self):
        path = self.root / "image_key.json"
        self.assertIsNone(load_image_key(path))
        path.write_text(json.dumps({"aes": KEY.aes.decode(), "xor": KEY.xor}))
        self.assertEqual(load_image_key(path), KEY)
        for bad in ("{", "[]", '{"aes": "secret", "xor": 1}', '{"aes": "0123456789abcdef", "xor": 256}'):
            path.write_text(bad)
            with self.assertRaises(ValueError) as caught:
                load_image_key(path)
            self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(image_size('<img cdnthumbwidth="90" cdnthumbheight="160"/>'), (90, 160))
        self.assertIsNone(image_size('<img cdnthumbwidth="0" cdnthumbheight="160"/>'))
        self.assertIsNone(image_size(""))


@unittest.skipUnless(sys.platform == "darwin", "CommonCrypto")
class ImageApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_message_row_leads_to_decrypted_image(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        storage = root / "wxid_me_0000" / "db_storage"
        (storage / "message").mkdir(parents=True)
        db_key = "11" * 32
        (root / "keys.json").write_text(json.dumps({"default": db_key}))
        (root / "tickets").mkdir()
        (root / "tickets" / "image_key.json").write_text(json.dumps({"aes": KEY.aes.decode(), "xor": KEY.xor}))
        now = int(time.time())
        db = _create_encrypted_wal_db(storage / "message" / "message_0.db", db_key)
        self.addCleanup(db.close)
        db.execute(f'CREATE TABLE "Msg_{CHAT}" (local_id INTEGER, local_type INTEGER, create_time INTEGER, '
                   "message_content TEXT, packed_info_data BLOB)")
        xml = '<msg><img aeskey="not-for-the-page" cdnthumbwidth="90" cdnthumbheight="160"/></msg>'
        packed = b"\x08\x03\x12\x22\x0a\x20" + NAME.encode() + b"\x30\x01"
        db.executemany(f'INSERT INTO "Msg_{CHAT}" VALUES (?, ?, ?, ?, ?)', [
            (1, 1, now - 2, "你好", packed), (2, 3, now - 1, xml, packed), (3, 3, now, xml, None)])
        db.commit()
        folder = root / "wxid_me_0000" / "msg" / "attach" / CHAT / time.strftime("%Y-%m") / "Img"
        folder.mkdir(parents=True)
        (folder / f"{NAME}_t.dat").write_bytes(seal(JPEG))

        with patch.dict("os.environ", {"AGENT_MODEL_PROVIDER": "none"}):
            app = create_app(keys_path=root / "keys.json", db_storage_dir=storage, tickets_dir=root / "tickets")
        await self.enterAsyncContext(app.router.lifespan_context(app))
        client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"))
        response = await client.get("/api/messages", params={"talker": TALKER})
        self.assertNotIn("not-for-the-page", response.text)
        text, image, missing = response.json()["messages"]
        self.assertIsNone(text["image_id"])
        self.assertEqual((image["content"], image["image_width"], image["image_height"]), ("[图片]", 90, 160))
        self.assertIsNone(missing["image_id"])
        self.assertEqual(missing["content"], "[图片]")

        thumb = await client.get(f"/api/image/{image['image_id']}")
        self.assertEqual((thumb.content, thumb.headers["content-type"]), (JPEG, "image/jpeg"))
        self.assertIn("immutable", thumb.headers["cache-control"])
        full = await client.get(f"/api/image/{image['image_id']}", params={"full": True})
        self.assertEqual((full.headers["x-image-exact"], full.headers["cache-control"]), ("0", "no-store"))
        self.assertEqual((await client.get(f"/api/image/{CHAT}/2026-05/{'0' * 32}")).status_code, 404)


if __name__ == "__main__":
    unittest.main()
