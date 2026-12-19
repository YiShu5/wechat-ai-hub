"""用只读假账号和模拟点击验证收件人及回执的判定。"""

import time
import unittest
from dataclasses import replace
from unittest.mock import Mock

from src.reader import ChatMessage, Contact, WeChatReader
from src.rpa.desktop import DesktopBlocked, MacDesktop
from src.rpa.idle_gate import IdleGate, UserIntervened
from src.rpa.sender import FILEHELPER, Sender


class SenderTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock(spec=WeChatReader)
        self.reader.get_contact_map.return_value = {"filehelper": Contact("filehelper", FILEHELPER)}
        self.reader.get_sessions.return_value = []
        self.reader.list_message_dbs.return_value = ["message_0.db"]
        self.gate = Mock(spec=IdleGate)
        self.desktop = Mock(spec=MacDesktop)
        self.ticket = dict(ticket_id=4, talker="filehelper", content="周五见")
        self.old = ChatMessage(
            local_id=1, server_id=10, talker="filehelper", sender="wxid_me", sender_name="我",
            msg_type=1, content="周五见", timestamp=int(time.time()), is_from_me=True,
            source_db="message_0.db",
        )
        self.desktop.send.side_effect = lambda window, title, text, check, mark: (check(), mark())
        self.sender = Sender(self.reader, self.desktop, self.gate, dry_run=False, receipt_timeout=0)

    def test_untrusted_id_and_title_collision_block_before_desktop(self):
        self.assertEqual(self.sender.execute({**self.ticket, "talker": FILEHELPER}), "blocked")
        self.assertEqual(self.sender.execute({**self.ticket, "talker": "wxid_other"}), "blocked")
        self.reader.get_contact_map.assert_not_called()
        self.gate.wait.assert_not_called()
        self.reader.get_contact_map.return_value["wxid_other"] = Contact("wxid_other", FILEHELPER)
        self.assertEqual(self.sender.execute(self.ticket), "blocked")
        self.desktop.begin.assert_not_called()

    def test_default_dry_run_reads_configured_test_chat_without_input(self):
        uid, title = "wxid_test", "代发验收"
        self.reader.get_contact_map.return_value[uid] = Contact(uid, remark=title)
        sender = Sender(self.reader, self.desktop, self.gate, test_sessions={uid: title})
        self.assertEqual(sender.execute({**self.ticket, "talker": uid}), "dry_run")
        self.desktop.inspect_draft.assert_called_once_with(
            self.desktop.begin.return_value, title, self.ticket["content"], self.gate.wait.return_value
        )
        self.desktop.prepare.assert_not_called()
        self.desktop.send.assert_not_called()
        self.reader.get_recent_messages.assert_not_called()

    def test_unsafe_or_ambiguous_test_mapping_is_refused(self):
        for conf in ({"filehelper": "其他"}, {"wxid_test": FILEHELPER}, {"w1": "同名", "w2": "同名"}):
            with self.subTest(conf=conf), self.assertRaises(ValueError):
                Sender(self.reader, self.desktop, self.gate, test_sessions=conf)
        sender = Sender(self.reader, self.desktop, self.gate, test_sessions={"wxid_unknown": "测试"})
        self.assertEqual(sender.execute({**self.ticket, "talker": "wxid_unknown"}), "blocked")
        self.desktop.begin.assert_not_called()

    def test_intervention_between_typing_and_click_aborts(self):
        self.reader.get_recent_messages.return_value = []
        self.gate.wait.return_value.side_effect = [None, UserIntervened("移动了鼠标")]
        self.assertEqual(self.sender.execute(self.ticket), "blocked")
        self.desktop.prepare.assert_called_once()
        self.desktop.send.assert_not_called()

    def test_missing_shards_block_before_typing(self):
        self.reader.list_message_dbs.return_value = []
        self.assertEqual(self.sender.execute(self.ticket), "blocked")
        self.desktop.prepare.assert_not_called()

    def test_duplicate_name_synced_during_typing_blocks_send(self):
        original = self.reader.get_contact_map.return_value
        self.reader.get_contact_map.side_effect = [
            original, {**original, "wxid_other": Contact("wxid_other", FILEHELPER)},
        ]
        self.assertEqual(self.sender.execute(self.ticket), "blocked")
        self.desktop.prepare.assert_called_once()
        self.desktop.send.assert_not_called()

    def test_preview_must_pass_draft_and_button_inspection(self):
        self.desktop.inspect_draft.side_effect = DesktopBlocked("按钮未变绿")
        sender = Sender(self.reader, self.desktop, self.gate)
        self.assertEqual(sender.execute(self.ticket), "blocked")
        self.desktop.send.assert_not_called()

    def test_narrow_receipt_checks_reject_old_wrong_and_ambiguous_rows(self):
        now = int(time.time())
        new = replace(self.old, local_id=2, server_id=0, timestamp=now)
        cases = [
            [], [self.old], [replace(new, content="周六见")], [replace(new, talker="其他")],
            [replace(new, is_from_me=False)], [replace(new, timestamp=now-10)],
            [replace(new, msg_type=3)], [replace(new, local_id=0)],
            [replace(new, server_id=self.old.server_id, source_db="message_1.db")],
            [new, replace(new, local_id=3)],
        ]
        for after in cases:
            with self.subTest(after=after):
                self.reader.get_recent_messages.side_effect = [[self.old], after]
                self.desktop.send.reset_mock()
                self.assertEqual(self.sender.execute(self.ticket), "unconfirmed")
                self.desktop.send.assert_called_once()

    def test_error_at_click_boundary_is_unconfirmed(self):
        self.reader.get_recent_messages.return_value = []
        def ambiguous_click(window, title, text, check, mark):
            mark()
            raise DesktopBlocked("点击后窗口消失")
        self.desktop.send.side_effect = ambiguous_click
        self.assertEqual(self.sender.execute(self.ticket), "unconfirmed")
        self.desktop.send.assert_called_once()


class SearchRecipientTests(unittest.TestCase):
    """真发时由搜索打开聊天；标题用显示名（备注优先），搜索名对文件传输助手用内置名。"""

    def setUp(self):
        self.reader = Mock(spec=WeChatReader)
        self.contacts = {
            "filehelper": Contact("filehelper", FILEHELPER, remark="W 文件传输助手"),
            "wxid_y": Contact("wxid_y", "昵称Y", remark="张三"),
        }
        self.reader.get_contact_map.return_value = self.contacts
        self.reader.get_sessions.return_value = []
        self.reader.list_message_dbs.return_value = ["message_0.db"]
        self.reader.get_recent_messages.return_value = []
        self.gate = Mock(spec=IdleGate)
        self.desktop = Mock(spec=MacDesktop)

    def sender(self, **kw):
        return Sender(self.reader, self.desktop, self.gate, dry_run=False, receipt_timeout=0, **kw)

    def ticket(self, talker):
        return dict(ticket_id=9, talker=talker, content="周五见")

    def test_filehelper_is_searched_by_builtin_name_and_checked_by_remark(self):
        self.sender().execute(self.ticket("filehelper"))
        check = self.gate.wait.return_value
        self.desktop.open_chat.assert_called_once_with(FILEHELPER, FILEHELPER, "W 文件传输助手", check)
        self.desktop.begin.assert_not_called()
        self.desktop.prepare.assert_called_once_with(
            self.desktop.open_chat.return_value, "W 文件传输助手", "周五见", check)

    def test_contacts_need_explicit_opt_in(self):
        self.assertEqual(self.sender().execute(self.ticket("wxid_y")), "blocked")
        self.reader.get_contact_map.assert_not_called()
        self.desktop.open_chat.assert_not_called()
        self.sender(any_contact=True).execute(self.ticket("wxid_y"))
        self.desktop.open_chat.assert_called_once_with("张三", "张三", "张三", self.gate.wait.return_value)

    def test_public_system_and_unknown_accounts_are_refused(self):
        sender = self.sender(any_contact=True)
        for talker in ("gh_abc", "weixin", " "):
            with self.subTest(talker=talker):
                self.assertEqual(sender.execute(self.ticket(talker)), "blocked")
        self.reader.get_contact_map.assert_not_called()
        self.assertEqual(sender.execute(self.ticket("wxid_stranger")), "blocked")
        self.desktop.open_chat.assert_not_called()

    def test_same_name_ignoring_spaces_blocks(self):
        self.contacts["wxid_z"] = Contact("wxid_z", "张 三")
        self.assertEqual(self.sender(any_contact=True).execute(self.ticket("wxid_y")), "blocked")
        self.desktop.open_chat.assert_not_called()

    def test_name_changed_while_typing_blocks_before_send(self):
        renamed = {**self.contacts, "wxid_y": Contact("wxid_y", "昵称Y", remark="张三新")}
        self.reader.get_contact_map.side_effect = [self.contacts, renamed]
        self.assertEqual(self.sender(any_contact=True).execute(self.ticket("wxid_y")), "blocked")
        self.desktop.prepare.assert_called_once()
        self.desktop.send.assert_not_called()
