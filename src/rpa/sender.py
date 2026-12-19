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
# 公众号与系统账号不是聊天对象，即使开放任意联系人也不代发。
_SYSTEM_TALKERS = frozenset({
    "weixin", "fmessage", "medianote", "floatbottle", "qqmail", "newsapp", "qmessage",
    "notifymessage", "tmessage", "brandsessionholder", "brandservicesessionholder",
})


def _squash(text: str) -> str:
    return "".join(text.split())


class Sender:
    def __init__(
        self,
        reader: WeChatReader,
        desktop: MacDesktop,
        gate: IdleGate,
        *,
        test_sessions: Mapping[str, str] | None = None,
        any_contact: bool = False,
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
        if not isinstance(any_contact, bool) or not isinstance(dry_run, bool):
            raise ValueError("any_contact 与 dry_run 必须是布尔值")
        if not math.isfinite(receipt_timeout) or receipt_timeout < 0:
            raise ValueError("回库等待时间必须是非负有限秒数")
        self.any_contact = any_contact
        self.dry_run = dry_run
        self.receipt_timeout = receipt_timeout

    def _check_recipient(self, talker: str, configured: str | None) -> tuple[str, str]:
        """核对收件人，返回 (聊天标题, 搜索名)。

        界面只显示名字，所以另一个 wxid 的备注、昵称、微信号或会话标题与之相同（忽略
        空白）都拦截。聊天标题取会话列表/联系人里的显示名（有备注即备注）；配置了测试
        会话标题时，它必须就是这个账号的名字之一。文件传输助手在搜索结果里只显示内置名。
        """
        contacts = self.reader.get_contact_map()
        if not contacts:
            raise DesktopBlocked("无法核对当前账号的联系人")
        sessions = self.reader.get_sessions(limit=-1, contact_map=contacts)
        own = [row.display_name for row in sessions if row.username == talker]
        if talker in contacts:
            own.append(contacts[talker].display_name)
        title = next((name for name in own if name and name != talker), None)
        if title is None:
            raise DesktopBlocked("收件人不在当前账号的联系人或会话中")
        query = FILEHELPER if talker == "filehelper" else title
        names = set(own)
        if talker in contacts:
            names.update((contacts[talker].nick_name, contacts[talker].alias))
        if talker == "filehelper":
            names.add(FILEHELPER)
        if configured is not None and configured not in names:
            raise DesktopBlocked("配置的会话标识和标题与当前账号不符")
        targets = {_squash(title), _squash(query)}
        for uid, contact in contacts.items():
            if uid != talker and targets & {
                _squash(contact.display_name), _squash(contact.nick_name), _squash(contact.alias)
            }:
                raise DesktopBlocked("联系人中存在同名收件人")
        if any(row.username != talker and _squash(row.display_name) in targets for row in sessions):
            raise DesktopBlocked("会话列表中存在同名收件人")
        return title, query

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
        configured = self.allowed.get(talker)
        if configured is None and (
            not self.any_contact or not talker.strip() or talker.startswith("gh_")
            or talker in _SYSTEM_TALKERS
        ):
            log.info("工单 %s 被白名单拦截", ticket["ticket_id"])
            return "blocked"

        clicked_at = None

        def before_click() -> None:
            nonlocal clicked_at
            # 自此以后，抛错也无法证明按钮没有被按下。
            clicked_at = int(time.time())

        try:
            checkpoint = self.gate.wait()
            title, query = self._check_recipient(talker, configured)
            checkpoint()
            if self.dry_run:
                window = self.desktop.begin(title, checkpoint)
                self.desktop.inspect_draft(window, title, content, checkpoint)
                checkpoint()
                return "dry_run"
            if not self.reader.list_message_dbs():
                raise DesktopBlocked("没有可供核实的消息分库")
            window = self.desktop.open_chat(query, query, title, checkpoint)
            self.desktop.prepare(window, title, content, checkpoint)
            if self._check_recipient(talker, configured) != (title, query):
                raise DesktopBlocked("核对期间收件人名字发生变化")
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
