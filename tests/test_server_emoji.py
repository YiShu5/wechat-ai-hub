"""表情：XML 解析、域名白名单、md5 校验、AES 回退与磁盘缓存。不连真实网络。"""

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

from src.server.emoji import EmojiStore, _allowed, aes_cbc_decrypt, media_type, parse_emoji

GIF = b"GIF89a" + b"\x00" * 40


def xml(md5, cdn="https://vweixinf.tc.qq.com/a.gif", enc="", key="", desc=""):
    return (f'wxid_x:\n<msg><emoji md5="{md5}" cdnurl="{cdn}" encrypturl="{enc}" aeskey="{key}" '
            f'width="240" height="120" desc="{desc}"/></msg>')


class EmojiTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.requests = []

    def store(self, responses):
        def handler(request):
            self.requests.append(str(request.url))
            body = responses.get(str(request.url))
            return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

        return EmojiStore(self.root, httpx.Client(transport=httpx.MockTransport(handler)))

    def test_parse_and_media_type(self):
        md5 = hashlib.md5(GIF).hexdigest()
        emoji = parse_emoji(xml(md5.upper(), desc="哈哈"))
        self.assertEqual((emoji.md5, emoji.width, emoji.height, emoji.desc), (md5, 240, 120, "哈哈"))
        self.assertIsNone(parse_emoji("纯文本"))
        self.assertIsNone(parse_emoji('<msg><emoji md5="nothex"/></msg>'))
        self.assertIsNone(parse_emoji("<msg><emoji"))
        self.assertEqual(media_type(GIF), "image/gif")
        self.assertEqual(media_type(b"\xff\xd8\xff\xe0xx"), "image/jpeg")

    def test_only_tencent_cdn_hosts(self):
        self.assertTrue(_allowed("https://vweixinf.tc.qq.com/x"))
        self.assertTrue(_allowed("http://mmbiz.qpic.cn/x"))
        for url in ("https://evil.com/x", "https://tc.qq.com.evil.com/x", "file:///etc/passwd",
                    "https://vweixinf.tc.qq.com:8080/x", "http://127.0.0.1/x"):
            self.assertFalse(_allowed(url), url)

    def test_download_requires_matching_md5_and_is_cached(self):
        md5 = hashlib.md5(GIF).hexdigest()
        store = self.store({"https://vweixinf.tc.qq.com/a.gif": GIF})
        self.assertIsNone(store.get(md5))  # 未登记的 md5 不会去下载
        store.remember(parse_emoji(xml(md5)))
        self.assertEqual(store.get(md5), GIF)
        self.assertEqual(store.get(md5), GIF)
        self.assertEqual(len(self.requests), 1)  # 第二次读缓存
        self.assertTrue(store.path(md5).is_file())

        wrong = "0" * 32
        store.remember(parse_emoji(xml(wrong)))
        self.assertIsNone(store.get(wrong))  # 内容 md5 对不上就不收
        self.assertFalse(store.path(wrong).exists())

    def test_disallowed_host_is_never_requested(self):
        md5 = hashlib.md5(GIF).hexdigest()
        store = self.store({"https://evil.com/a.gif": GIF})
        store.remember(parse_emoji(xml(md5, cdn="https://evil.com/a.gif")))
        self.assertIsNone(store.get(md5))
        self.assertEqual(self.requests, [])

    @unittest.skipUnless(sys.platform == "darwin", "CommonCrypto")
    def test_encrypted_fallback_uses_aes_cbc_with_key_as_iv(self):
        import ctypes

        key = bytes(range(16))
        lib = ctypes.CDLL("/usr/lib/libSystem.dylib")
        out = ctypes.create_string_buffer(len(GIF) + 16)
        moved = ctypes.c_size_t()
        lib.CCCrypt(0, 0, 1, key, 16, key, GIF, len(GIF), out, len(out), ctypes.byref(moved))
        sealed = out.raw[:moved.value]
        self.assertEqual(aes_cbc_decrypt(sealed, key), GIF)

        md5 = hashlib.md5(GIF).hexdigest()
        store = self.store({"https://wxapp.tc.qq.com/enc": sealed})
        store.remember(parse_emoji(xml(md5, cdn="https://vweixinf.tc.qq.com/missing",
                                       enc="https://wxapp.tc.qq.com/enc", key=key.hex())))
        self.assertEqual(store.get(md5), GIF)


if __name__ == "__main__":
    unittest.main()
