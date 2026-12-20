"""把每次托管的交班结果写成可独立阅读、也可按会话读回的 Markdown。"""

import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pydantic import TypeAdapter

logger = logging.getLogger(__name__)
_RUN_ID = re.compile(r"[0-9a-f]{32}")
# recorded/delivered 都是已在消息库核实；其余为代发执行器（src/rpa）的终态或中间态。
_STATUS_LABELS = {
    "recorded": "已回库", "delivered": "已送达", "cancelled": "已取消", "proposed": "待确认",
    "queued": "已同意待代发",
    "taken": "代发中", "blocked": "已拦截未发出", "unconfirmed": "未确认，请人工核对",
    "dry_run": "演练未发出",
}


@dataclass(frozen=True)
class RunReport:
    run_id: str
    talker: str
    started_at: int
    ended_at: int
    reason: str
    decisions: list[str]
    replies: list[str]
    incoming_count: int
    cancelled_count: int = 0
    confirmed_count: int = 0
    reply_statuses: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.reply_statuses and (len(self.reply_statuses) != len(self.replies)
                                    or any(s not in _STATUS_LABELS for s in self.reply_statuses)):
            raise ValueError("每条回复工单须有对应的状态")

    def markdown(self) -> str:
        # 单行 JSON 是合法的 YAML front matter，逐字保留引号、换行和空格。
        metadata = json.dumps(asdict(self), ensure_ascii=False)
        start = datetime.fromtimestamp(self.started_at, timezone.utc).astimezone()
        end = datetime.fromtimestamp(self.ended_at, timezone.utc).astimezone()
        pending = len(self.replies) - self.confirmed_count - self.cancelled_count
        replies = []
        for index, text in enumerate(self.replies):
            status = _STATUS_LABELS[self.reply_statuses[index]] if self.reply_statuses else "已提交工单"
            replies.append(f"{status}\n\n{_quote(text)}")
        return "\n".join((
            "---", metadata, "---", "", "# 交班战报", "", "会话", "", _quote(self.talker), "",
            f"{start:%Y-%m-%d %H:%M:%S %z} 至 {end:%Y-%m-%d %H:%M:%S %z}", "",
            "## 等您定的事", "",
            "\n\n".join(_quote(text) for text in self.decisions) or "没有待决定事项。", "",
            "## 回了什么", "",
            "\n\n".join(replies) or "没有回复入队。", "",
            "## 效果", "", _quote(self.reason), "",
            f"收到 {self.incoming_count} 条来信。AI 提交 {len(self.replies)} 条回复工单，"
            f"其中已回库确认 {self.confirmed_count} 条，已取消 {self.cancelled_count} 条，"
            f"待确认 {pending} 条。", "",
        ))


def _quote(text: str) -> str:
    # 缩进代码块让来信中的 HTML、链接和标题按原话显示。
    return "\n".join("    " + line for line in text.split("\n"))


_REPORT = TypeAdapter(RunReport)


class Reporter:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _conversation(self, talker: str) -> Path:
        return self.root / hashlib.sha256(talker.encode()).hexdigest()

    def save(self, report: RunReport) -> Path:
        if not _RUN_ID.fullmatch(report.run_id):
            raise ValueError("run_id 必须是 UUID 的 32 位十六进制表示")
        directory = self._conversation(report.talker)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = directory / f"{report.run_id}.md"
        if target.is_file():
            return target
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
            staging = Path(temp.name)
            try:
                temp.write(report.markdown().encode("utf-8"))
                temp.flush()
                os.fsync(temp.fileno())
                # 目标一次出现完整内容。重试或并发交班不会覆盖已归档的原件。
                try:
                    os.link(staging, target)
                except FileExistsError:
                    pass
            finally:
                staging.unlink(missing_ok=True)
        return target

    @staticmethod
    def _read(path: Path) -> RunReport:
        with path.open(encoding="utf-8") as stream:
            if stream.readline().rstrip() != "---":
                raise ValueError(f"缺少战报元数据：{path.name}")
            report = _REPORT.validate_json(stream.readline(), strict=True)
            if report.run_id != path.stem or hashlib.sha256(report.talker.encode()).hexdigest() != path.parent.name:
                raise ValueError("战报会话或编号不匹配")
            return report

    def _newest_first(self, paths: Iterable[Path]) -> list[RunReport]:
        # 时间戳精确到秒；如果同一秒多次交班，按首次成功归档的顺序展示。
        rows = []
        for path in paths:
            if not _RUN_ID.fullmatch(path.stem) or not re.fullmatch(r"[0-9a-f]{64}", path.parent.name):
                continue
            try:
                rows.append((self._read(path), path.stat().st_mtime_ns))
            except (ValueError, OSError):
                logger.warning("跳过无法读取的交班档案 %s", path.name)
        rows.sort(key=lambda row: (row[0].ended_at, row[1]), reverse=True)
        return [report for report, _ in rows]

    def list_reports(self) -> list[RunReport]:
        return self._newest_first(self.root.glob("*/*.md"))

    def recent(self, talker: str, limit: int = 3) -> list[RunReport]:
        if limit <= 0:
            return []
        return self._newest_first(self._conversation(talker).glob("*.md"))[:limit]
