"""群聊日报：把某一天的会话压成适合 AI 通读的文本，并保存 AI 交回的 Markdown 日报。

只读，不触发任何发送。日报由 Claude Code 写（`hub_cli transcript` 取料，`hub_cli digest` 交稿）。
"""

import html
import re
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_DIGEST_CHARS = 20000
_PLACEHOLDER = {3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[表情]", 48: "[位置]"}
_SENDER_PREFIX = re.compile(r"^[A-Za-z0-9_@.-]+:\n")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_@.-]")


def _tag(name: str, xml: str) -> str:
    found = re.search(rf"<{name}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{name}>", xml, re.S)
    return found.group(1).strip() if found else ""


def _quoted(content: str) -> str:
    """被引用的那条：文字照出；它本身是卡片或引用时只留标题，不带出转义的 XML。"""
    content = _SENDER_PREFIX.sub("", html.unescape(content).strip())
    if "<" in content:
        content = _tag("title", content) or "[非文字消息]"
    return " ".join(content.split())[:80]


def parse_day(day: str | None) -> date:
    """日期按本机时区解释；不传就是今天。"""
    if day is None:
        return date.today()
    if not DAY.fullmatch(day):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return date.fromisoformat(day)


def render(msg_type: int, content: str) -> str:
    """一条消息压成一行：文字照出，卡片只留标题和链接，其余给占位，不吐 XML。"""
    kind = msg_type & 0xFFFFFFFF
    content = _SENDER_PREFIX.sub("", content or "")
    if kind == 1:
        text = content
    elif kind == 49:
        title = _tag("title", content)
        refer = re.search(r"<refermsg>(.*?)</refermsg>", content, re.S)
        if refer:
            quoted = _quoted(_tag("content", refer.group(1)))
            text = f"{title} 〔引用 {_tag('displayname', refer.group(1))}: {quoted}〕"
        else:
            url = _tag("url", content)
            text = f"[卡片] {title}" + (f" {url[:200]}" if url.startswith("http") else "")
    elif kind == 10000:
        text = "[系统] " + re.sub(r"<[^>]+>", "", content)[:80]
    else:
        text = _PLACEHOLDER.get(kind, f"[类型{kind}]")
    return " ⏎ ".join(part.strip() for part in text.splitlines() if part.strip())


def transcript(source, talker: str, day: date, max_rows: int = 20000) -> list[str]:
    """取本机时区 day 这一天的全部消息，从旧到新，每条一行「时:分 昵称: 内容」。"""
    start = int(time.mktime(day.timetuple()))
    end = int(time.mktime((day + timedelta(days=1)).timetuple()))
    limit = 1000
    while True:
        rows = source.get_recent_messages(talker, limit=limit, ascending=True)
        # 取到的最早一条已早于当天，或会话没有更多消息，才算取全。
        if len(rows) < limit or rows[0].timestamp < start or limit >= max_rows:
            break
        limit *= 4
    lines = []
    for row in rows:
        if not start <= row.timestamp < end:
            continue
        who = "我" if row.is_from_me else (row.sender_name or row.sender or "?")
        stamp = time.strftime("%H:%M", time.localtime(row.timestamp))
        lines.append(f"{stamp} {who}: {render(row.msg_type, row.content)}")
    return lines


@dataclass(frozen=True)
class Digest:
    talker: str
    day: str
    content: str
    updated_at: int


class DigestStore:
    """每个会话每天一份 Markdown：<目录>/<会话标识>/<日期>.md，重写即覆盖。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _dir(self, talker: str) -> Path:
        name = _SAFE_NAME.sub("_", talker)
        if not name.strip("."):
            raise ValueError("无效的会话标识")
        return self.root / name

    def save(self, talker: str, day: date, content: str) -> Digest:
        content = content.strip()
        if not content or len(content) > MAX_DIGEST_CHARS:
            raise ValueError(f"日报不能为空，且不超过 {MAX_DIGEST_CHARS} 字")
        folder = self._dir(talker)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{day.isoformat()}.md"
        tmp = path.with_suffix(".tmp")
        # 首行记下原始会话标识，目录名做过替换后仍能还原。
        tmp.write_text(f"<!-- talker: {talker} -->\n{content}\n", encoding="utf-8")
        tmp.replace(path)
        return Digest(talker, day.isoformat(), content, int(path.stat().st_mtime))

    def list(self, limit: int = 30) -> list[Digest]:
        found = []
        for path in self.root.glob("*/*.md"):
            if not DAY.fullmatch(path.stem):
                continue
            head, _, body = path.read_text(encoding="utf-8").partition("\n")
            marker = re.fullmatch(r"<!-- talker: (.+) -->", head)
            if marker:
                found.append(Digest(marker.group(1), path.stem, body.strip(), int(path.stat().st_mtime)))
        found.sort(key=lambda d: (d.day, d.updated_at), reverse=True)
        return found[:limit]
