"""微信 4.x 消息内容 zstd 解压与 hex() 防乱码模块。

核心原理（对应 docs/01-architecture.md 第 3 节）：
1. 微信 4.x 会把较长的文本消息、XML 卡片消息用 Zstandard (zstd) 压缩后再存进 `message_content` 字段，
   压缩后的二进制数据开头永远是 4 字节魔数：`28 b5 2f fd`。
2. 两个经典坑：
   - 坑 1：直接写 SQL `WHERE message_content LIKE '%关键词%'` 搜不到压缩过的长消息，
     因为磁盘里存的是压缩后的乱码字节，根本没有明文关键词；必须在 Python 解压后再搜。
   - 坑 2：如果把二进制压缩数据当成普通 UTF-8 文本直接读取，非法字节会被替换成 ``（U+FFFD），
     破坏原始压缩流导致解压失败。所以推荐在 SQL 里用 `hex(message_content)` 转成纯 ASCII
     十六进制字符串取出，再在 Python 里用 `bytes.fromhex()` 100% 无损还原字节流并解压。
"""

from __future__ import annotations

import io
from typing import Union

import zstandard as zstd

# Zstandard 标准帧头魔数（小端序 0xFD2FB528 → 字节流 28 b5 2f fd）
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

# 复用解压器实例，避免每次解压重复分配底层 C 结构体
_DECOMPRESSOR = zstd.ZstdDecompressor()
_COMPRESSOR = zstd.ZstdCompressor(level=3)

RawContent = Union[str, bytes, bytearray, memoryview, None]


def is_zstd_compressed(data: bytes) -> bool:
    """判断一段字节是否以 zstd 魔数 `28 b5 2f fd` 开头。"""
    return data.startswith(ZSTD_MAGIC)


def compress_zstd(data: str | bytes) -> bytes:
    """将文本或字节压缩为 zstd 格式（主要用于测试或构造模拟数据）。"""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return _COMPRESSOR.compress(raw)


def decompress_zstd(data: bytes) -> bytes:
    """无损解压 zstd 字节流。

    为什么用 stream_reader 而不是直接调用 decompress(data)？
    微信写入的某些 zstd 帧头里没有记录“解压后总长度”，直接调 `decompress()` 会报错
    `could not determine content size in frame header`；改用流式读取器 `stream_reader`
    无论帧头里带不带长度都能稳妥解压。
    """
    with _DECOMPRESSOR.stream_reader(io.BytesIO(data)) as reader:
        return reader.read()


def hex_column_expr(column: str = "message_content") -> str:
    """生成防乱码的 SQL 十六进制取值表达式，如 `hex(message_content)`。"""
    if not column.replace("_", "").isalnum():
        raise ValueError(f"非法列名: {column!r}")
    return f"hex({column})"


def decode_message_content(value: RawContent, *, is_hex: bool = False) -> str:
    """将从微信数据库取出的 `message_content` 安全还原为明文字符串。

    支持三种常见输入：
    1. `is_hex=True` + SQL `hex(message_content)` 返回的十六进制字符串（最稳妥、绝不乱码）。
    2. 原始二进制 `bytes` / `bytearray` / `memoryview`。
    3. 未压缩的普通明文 `str`（`is_hex=False` 时直接原样返回）。
    """
    if value is None:
        return ""

    if isinstance(value, str):
        if not is_hex:
            return value.rstrip("\x00")
        if value == "":
            return ""
        raw = bytes.fromhex(value)
    elif isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
    else:
        raise TypeError(f"不支持的消息内容类型: {type(value).__name__}")

    if is_zstd_compressed(raw):
        raw = decompress_zstd(raw)

    # 微信 C++ 层偶尔会带末尾 '\x00' 字符串结束符，顺手去掉
    return raw.rstrip(b"\x00").decode("utf-8", errors="replace")
