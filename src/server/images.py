"""图片消息（type 3）：在微信本机附件目录里找到文件，按需解密后交给网页。

消息行的 packed_info_data 记着文件名，文件位于
`msg/attach/<md5(会话)>/<年-月>/Img/<文件名>{_t,_h,}.dat`，分别是缩略图、高清图和原图。
V2 格式为 15 字节头（6 字节标识、小端 aes 长度、小端 xor 长度、1 字节），随后依次是
AES-128-ECB（PKCS7）段、明文段、单字节 XOR 段。密钥放在 `tickets/image_key.json`：
`{"aes": "16 个字符", "xor": 0-255}`；没有它，网页照旧显示「[图片]」。

原图常是微信自有的 wxgf，里面装着 HEVC，用 ffmpeg 转成 JPEG。解密结果不写盘。
"""

import hashlib
import json
import re
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from src.reader import ChatMessage
from src.server.emoji import aes_decrypt, media_type

CHAT = re.compile(r"[0-9a-f]{32}")
MONTH = re.compile(r"[0-9]{4}-[0-9]{2}")
NAME = CHAT
_V2 = b"\x07\x08V2\x08\x07"
_HEADER = 15
_HEVC_START = b"\x00\x00\x00\x01\x40\x01"  # 每条 HEVC 流以 VPS 开头
MAX_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True)
class ImageKey:
    aes: bytes
    xor: int


def load_image_key(path: Path) -> ImageKey | None:
    """缺文件返回 None；内容不对则报错，但不把密钥带进错误信息。"""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        key = ImageKey(raw["aes"].encode("ascii"), raw["xor"])
        valid = len(key.aes) == 16 and type(key.xor) is int and 0 <= key.xor <= 255
    except (ValueError, KeyError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise ValueError(f"图片密钥文件格式不对：{path}") from None
    return key


def decrypt(data: bytes, key: ImageKey) -> bytes | None:
    if len(data) < _HEADER or not data.startswith(_V2):
        return None
    aes_size, xor_size = struct.unpack_from("<II", data, len(_V2))
    body = data[_HEADER:]
    sealed = (aes_size // 16 + 1) * 16  # PKCS7 总会补齐到下一个整块
    if sealed + xor_size > len(body):
        return None
    head = aes_decrypt(body[:sealed], key.aes)
    if head is None or len(head) != aes_size:
        return None
    middle_end = len(body) - xor_size
    tail = body[middle_end:].translate(bytes(value ^ key.xor for value in range(256)))
    return head + body[sealed:middle_end] + tail


def main_stream(data: bytes) -> bytes | None:
    """取 wxgf 里最大的一条 HEVC 流。带透明度的图有两条，在前面的小流只是透明度遮罩。"""
    streams = data.split(_HEVC_START)[1:]
    return _HEVC_START + max(streams, key=len) if streams else None


def wxgf_to_jpeg(data: bytes) -> bytes | None:
    stream = main_stream(data)
    ffmpeg = shutil.which("ffmpeg")
    if stream is None or ffmpeg is None:
        return None
    try:
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-f", "hevc", "-i", "pipe:0", "-frames:v", "1",
             "-q:v", "2", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
            input=stream, capture_output=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.stdout.startswith(b"\xff\xd8\xff") else None


def image_size(content: str) -> tuple[int, int] | None:
    """从图片 XML 取缩略图尺寸，让网页在图片加载前就留好位置。"""
    sizes = [re.search(rf'\bcdnthumb{side}\s*=\s*"([0-9]{{1,5}})"', content or "")
             for side in ("width", "height")]
    if not all(sizes):
        return None
    width, height = (int(match[1]) for match in sizes)
    return (width, height) if width and height else None


class ImageStore:
    def __init__(self, attach_dir: Path | None, key: ImageKey | None) -> None:
        self.attach_dir = attach_dir
        self.key = key

    def reference(self, row: ChatMessage) -> str | None:
        """图片在接口里的编号 `会话哈希/年-月/文件名`；本机没有任何一档文件时为 None。"""
        if self.attach_dir is None or self.key is None or not row.image_name:
            return None
        chat = hashlib.md5(row.talker.encode()).hexdigest()
        month = time.strftime("%Y-%m", time.localtime(row.timestamp))
        found = any(path.is_file() for path in self._paths(chat, month, row.image_name))
        return f"{chat}/{month}/{row.image_name}" if found else None

    def _paths(self, chat: str, month: str, name: str) -> tuple[Path, Path, Path]:
        folder = self.attach_dir / chat / month / "Img"
        return folder / f"{name}_h.dat", folder / f"{name}.dat", folder / f"{name}_t.dat"

    def get(self, chat: str, month: str, name: str, full: bool) -> tuple[bytes, bool] | None:
        """返回（图片, 是否就是想要的那一档）。大图没下载或转不出来时退回缩略图，反之亦然。"""
        if self.attach_dir is None or self.key is None or not (
            CHAT.fullmatch(chat) and MONTH.fullmatch(month) and NAME.fullmatch(name)
        ):
            return None
        high, original, thumb = self._paths(chat, month, name)
        for path in (high, original, thumb) if full else (thumb, original, high):
            data = self._open(path)
            if data is not None:
                return data, (path != thumb) == full
        return None

    def _open(self, path: Path) -> bytes | None:
        try:
            if path.stat().st_size > MAX_BYTES:
                return None
            data = decrypt(path.read_bytes(), self.key)
        except OSError:
            return None
        if data is not None and data.startswith(b"wxgf"):
            data = wxgf_to_jpeg(data)
        # 密钥不对或格式不认识时，不把乱码当图片交出去。
        return data if data and media_type(data).startswith("image/") else None
