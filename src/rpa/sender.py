"""一张已领取工单只走一次界面流程，点击后只轮询只读快照。"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping

from src.reader import ChatMessage, WeChatReader
from src.rpa.desktop import DesktopBlocked, MacDesktop
from src.rpa.idle_gate import IdleGate, UserIntervened
from src.rpa.ticket import FinalStatus

log = logging.getLogger(__name__)
FILEHELPER = "文件传输助手"
_RECEIPT_LIMIT = 100


class Sender:
    def __init__(
        self,
        reader: WeChatReader,
        desktop: MacDesktop,
        gate: IdleGate,
        *,
        test_sessions: Mapping[str, str] | None = None,
        dry_run: bool = True,
        receipt_timeout: float = 5.0,
    ) -> None:
        self.reader = reader
        self.desktop = desktop
        self.gate = gate
        self.allowed = {"filehelper": FILEHELPER}
        for talker, title in (test_sessions or {}).items():
            if (not talker.strip() or not title.strip() or talker in self.allowed
                    or title in self.allowed.values() or not title.isprintable()):
                raise ValueError("测试会话需要独立的账号标识和唯一的标题")
            self.allowed[talker] = title
        if not isinstance(dry_run, bool):
            raise ValueError("dry_run 必须是布尔值")
        if not math.isfinite(receipt_timeout) or receipt_timeout < 0:
            raise ValueError("回库等待时间必须是非负有限秒数")
        self.dry_run = dry_run
        self.receipt_timeout = receipt_timeout

    def _check_recipient(self, talker: str, title: str) -> None:
        # 界面只显示名字，先排除另一个 wxid 使用同一备注、昵称或会话标题的情况。
        contacts = self.reader.get_contact_map()
        if not contacts:
            raise DesktopBlocked("无法核对当前账号的联系人")
        sessions = self.reader.get_sessions(limit=-1, contact_map=contacts)
        for uid, contact in contacts.items():
            if uid != talker and title in (contact.display_name, contact.nick_name, contact.alias):
                raise DesktopBlocked("联系人中存在同名收件人")
        if any(row.username != talker and row.display_name == title for row in sessions):
            raise DesktopBlocked("会话列表中存在同名收件人")
        # filehelper 有系统内置的中文名，联系人记录有时只有其英文标识。
        names = {contacts[talker].display_name} if talker in contacts else set()
        names.update(row.display_name for row in sessions if row.username == talker)
        if talker == "filehelper" and "filehelper" in names:
            names.add(FILEHELPER)
        if title not in names:
            raise DesktopBlocked("配置的会话标识和标题与当前账号不符")

    def _recent(self, talker: str) -> list[ChatMessage]:
        # 送达判断只需要消息身份和正文，跳过昵称库查询。
        return self.reader.get_recent_messages(talker, limit=_RECEIPT_LIMIT, contact_map={})

    def _confirm(
        self, talker: str, content: str, recent: list[ChatMessage], clicked_at: int,
        checkpoint: Callable[[], None],
    ) -> FinalStatus:
        previous = {(row.source_db, row.local_id) for row in recent}
        previous_server_ids = {row.server_id for row in recent if row.server_id}
        deadline = time.monotonic() + self.receipt_timeout
        while True:
            checkpoint()
            matches = [
                row for row in self._recent(talker)
                if row.talker == talker and row.is_from_me and row.msg_type == 1
                and row.content == content and row.timestamp >= clicked_at
                and row.local_id > 0 and (row.source_db, row.local_id) not in previous
                and row.server_id not in previous_server_ids
            ]
            checkpoint()
            if matches:
                return "delivered" if len(matches) == 1 else "unconfirmed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "unconfirmed"
            time.sleep(min(0.2, remaining))

    def execute(self, ticket: dict) -> FinalStatus:
        talker, content = ticket["talker"], ticket["content"]
        title = self.allowed.get(talker)
        if title is None:
            log.info("工单 %s 被白名单拦截", ticket["ticket_id"])
            return "blocked"

        clicked_at = None

        def before_click() -> None:
            nonlocal clicked_at
            # 自此以后，抛错也无法证明按钮没有被按下。
            clicked_at = int(time.time())

        try:
            checkpoint = self.gate.wait()
            self._check_recipient(talker, title)
            checkpoint()
            window = self.desktop.begin(title, checkpoint)
            if self.dry_run:
                self.desktop.inspect_draft(window, title, content, checkpoint)
                checkpoint()
                return "dry_run"
            if not self.reader.list_message_dbs():
                raise DesktopBlocked("没有可供核实的消息分库")
            self.desktop.prepare(window, title, content, checkpoint)
            self._check_recipient(talker, title)
            recent = self._recent(talker)
            if len(recent) == _RECEIPT_LIMIT and recent[-1].timestamp >= int(time.time()):
                raise DesktopBlocked("同一秒内的消息过多，无法可靠划分新旧记录")
            checkpoint()
            self.desktop.send(window, title, content, checkpoint, before_click)
            if clicked_at is not None:
                return self._confirm(talker, content, recent, clicked_at, checkpoint)
            return "unconfirmed"
        except (DesktopBlocked, UserIntervened) as exc:
            log.warning("工单 %s 被安全核对拦截：%s", ticket["ticket_id"], exc)
            return "blocked" if clicked_at is None else "unconfirmed"
