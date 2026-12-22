"""表情消息（type 47）：解析 XML，从腾讯 CDN 取图并缓存到本机。

表情 XML 的 <emoji> 带 md5、cdnurl（明文图）、encrypturl + aeskey（AES-128-CBC，key 与 iv 都是
aeskey 的 16 字节）。两条路都要求下载内容的 md5 与 XML 一致才收下。只连腾讯 CDN 的域名，
不跟随跳转、限制大小，地址来自消息内容，所以按不可信输入处理。
"""

import ctypes
import hashlib
import re
import threading
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import httpx

MD5 = re.compile(r"[0-9a-f]{32}")
ALLOWED_HOST_SUFFIXES = (".tc.qq.com", ".qpic.cn", ".wechat.com", ".weixin.qq.com")
MAX_BYTES = 10 * 1024 * 1024
_MAGIC = ((b"GIF8", "image/gif"), (b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))


@dataclass(frozen=True)
class Emoji:
    md5: str
    cdnurl: str | None = None
    encrypturl: str | None = None
    aeskey: str | None = None
    width: int | None = None
    height: int | None = None
    desc: str | None = None


def parse_emoji(content: str | None) -> Emoji | None:
    if not content or "<" not in content:
        return None
    try:
        node = ET.fromstring(content[content.find("<"):]).find(".//emoji")
    except ET.ParseError:
        return None
    if node is None or not MD5.fullmatch((node.get("md5") or "").lower()):
        return None

    def number(name):
        value = node.get(name) or ""
        return int(value) if value.isdigit() else None

    return Emoji(
        md5=node.get("md5").lower(),
        cdnurl=node.get("cdnurl") or None,
        encrypturl=node.get("encrypturl") or None,
        aeskey=node.get("aeskey") or None,
        width=number("width"), height=number("height"),
        desc=(node.get("desc") or None),
    )


def media_type(data: bytes) -> str:
    for magic, kind in _MAGIC:
        if data.startswith(magic):
            return kind
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def _allowed(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return (parts.scheme in ("http", "https") and parts.port in (None, 80, 443)
            and any(host.endswith(suffix) for suffix in ALLOWED_HOST_SUFFIXES))


def aes_decrypt(data: bytes, key: bytes, iv: bytes | None = None) -> bytes | None:
    """AES 解密（PKCS7）：给 iv 用 CBC，不给用 ECB。用系统 CommonCrypto，不引入额外依赖。"""
    if len(key) not in (16, 24, 32) or not data or len(data) % 16:
        return None
    lib = ctypes.CDLL("/usr/lib/libSystem.dylib")
    out = ctypes.create_string_buffer(len(data) + 16)
    moved = ctypes.c_size_t()
    options = 1 if iv is not None else 3  # kCCOptionPKCS7Padding，ECB 再加 kCCOptionECBMode
    status = lib.CCCrypt(1, 0, options, key, len(key), iv, data, len(data), out, len(out),
                         ctypes.byref(moved))
    return out.raw[:moved.value] if status == 0 else None


def aes_cbc_decrypt(data: bytes, key: bytes) -> bytes | None:
    """表情用的 AES-CBC：key 兼作 iv。"""
    return aes_decrypt(data, key, key[:16])


class EmojiStore:
    """md5 → 表情元数据（读消息时登记）+ 本机磁盘缓存。"""

    def __init__(self, cache_dir: Path, client: httpx.Client | None = None) -> None:
        self.cache_dir = cache_dir
        self.client = client
        self.known: dict[str, Emoji] = {}
        self._lock = threading.Lock()

    def remember(self, emoji: Emoji) -> None:
        with self._lock:
            self.known[emoji.md5] = emoji

    def path(self, md5: str) -> Path:
        return self.cache_dir / md5[:2] / md5

    def get(self, md5: str) -> bytes | None:
        """返回表情图片；未登记、下载失败或 md5 不符都返回 None。"""
        if not MD5.fullmatch(md5):
            return None
        cached = self.path(md5)
        if cached.is_file():
            return cached.read_bytes()
        with self._lock:
            emoji = self.known.get(md5)
        if emoji is None:
            return None
        data = self._fetch(emoji)
        if data is None:
            return None
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(cached)
        return data

    def _fetch(self, emoji: Emoji) -> bytes | None:
        plain = self._download(emoji.cdnurl)
        if plain is not None and hashlib.md5(plain).hexdigest() == emoji.md5:
            return plain
        if emoji.encrypturl and emoji.aeskey:
            try:
                key = bytes.fromhex(emoji.aeskey)
            except ValueError:
                return None
            sealed = self._download(emoji.encrypturl)
            opened = aes_cbc_decrypt(sealed, key) if sealed else None
            if opened is not None and hashlib.md5(opened).hexdigest() == emoji.md5:
                return opened
        return None

    def _download(self, url: str | None) -> bytes | None:
        if not url or not _allowed(url):
            return None
        client = self.client or httpx.Client(timeout=15.0, follow_redirects=False)
        try:
            with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as response:
                if response.status_code != 200:
                    return None
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        return None
                    chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError:
            return None
        finally:
            if self.client is None:
                client.close()
