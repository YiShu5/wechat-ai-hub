"""读微信 ⌘F 搜索结果弹窗：只认会话分栏里与名字完全一致的唯一一行。

结果弹窗自上而下是若干分栏（联系人、群聊、功能、聊天记录、搜索网络结果……）。回车会
执行默认高亮的「搜一搜」联想词，所以永远不按回车，只点击核对过的那一行。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from io import BytesIO

from PIL import Image

from src.rpa.vision import DesktopBlocked

Box = tuple[float, float, float, float]  # 图像像素，原点左上 (x0, y0, x1, y1)
Line = tuple[str, float, Box]
BoxReader = Callable[[Image.Image], list[Line]]

# 点进去就是聊天的分栏。其余分栏一律不碰：「聊天记录」点开的是记录搜索，
# 「搜索网络结果」打开搜一搜。
CHAT_SECTIONS = frozenset({"联系人", "群聊", "功能", "最常使用", "最近使用"})
KNOWN_SECTIONS = CHAT_SECTIONS | {
    "搜索网络结果", "聊天记录", "公众号", "小程序", "视频号", "文章", "收藏", "文件", "搜一搜",
}


def squash(text: str) -> str:
    """OCR 读不准空格（「W 文件传输助手」常读成「W文件传输助手」），比较时去掉所有空白。"""
    return re.sub(r"\s+", "", text)


def recognize_boxes(image: Image.Image) -> list[Line]:
    """Vision 逐行文字、置信度和像素框，按自上而下排序。"""
    import Foundation
    import Vision

    png = BytesIO()
    image.save(png, format="PNG")
    data = Foundation.NSData.dataWithBytes_length_(png.getvalue(), png.tell())
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(["zh-Hans", "en-US"])
    request.setUsesLanguageCorrection_(False)
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
        data, Foundation.NSDictionary.dictionary())
    ok, error = handler.performRequests_error_([request], None)
    if not ok or error:
        raise DesktopBlocked("Vision 无法读取搜索结果")
    w, h = image.size
    lines = []
    for observation in request.results():
        candidates = observation.topCandidates_(1)
        if not candidates:
            continue
        b = observation.boundingBox()
        box = (b.origin.x * w, (1 - b.origin.y - b.size.height) * h,
               (b.origin.x + b.size.width) * w, (1 - b.origin.y) * h)
        lines.append((str(candidates[0].string()).strip(), candidates[0].confidence(), box))
    return sorted(lines, key=lambda line: (line[2][1], line[2][0]))


def _header(text: str) -> str | None:
    """分栏标题；OCR 偶尔把旁边的图标读成多一个字符。"""
    for known in KNOWN_SECTIONS:
        if text == known or (len(text) <= len(known) + 1 and known in text):
            return known
    return None


def pick_result(lines: list[Line], label: str) -> Box:
    """返回唯一可点结果行的像素框；0 个或多个都拦截。

    每行归入它上方最近的分栏标题；「查看全部」结束一个分栏，直到认出下一个标题前
    的行都不认。即使「聊天记录」标题没被认出，其条目下方紧跟「…条相关聊天记录」，
    据此排除。
    """
    target = squash(label)
    section = None
    matches = []
    for i, (text, _, box) in enumerate(lines):
        header = _header(text)
        if header:
            section = header
            continue
        if text.startswith("查看全部"):
            section = None
            continue
        if section not in CHAT_SECTIONS or squash(text) != target:
            continue
        below = [t for t, _, b in lines[i + 1:i + 3] if b[1] >= box[1]]
        if any("相关聊天记录" in t for t in below):
            continue
        matches.append(box)
    if len(matches) != 1:
        raise DesktopBlocked(f"搜索结果中与收件人同名的会话有 {len(matches)} 个，无法确定点哪一个")
    return matches[0]
