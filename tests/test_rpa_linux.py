"""用假的容器网关验证 Linux 微信适配器：核对不过就不点击、不输入。"""

import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.linux_profile import LinuxProfile
from src.reader import ChatMessage, Contact, WeChatReader
from src.rpa.linux import GatewayClient, LinuxDesktop, NoGate
from src.rpa.sender import FILEHELPER, Sender
from src.rpa.vision import DesktopBlocked


def node(role, name="", box=None, text=None, children=(), **states):
    bounds = dict(zip("xywh", box)) if box else None
    return {"role": role, "name": name, "bounds": bounds, "text": text,
            "states": {"showing": True, "enabled": True, **states}, "children": list(children)}


class FakeWeChat:
    """880×640 的主窗口。点击会话行、输入框、发送键会像真微信一样改变状态。"""

    def __init__(self, scale=1.0):
        self.scale, self.origin = scale, (520, 220)
        self.rows = [f"{FILEHELPER}\n旧消息\n15:24\n", "张三\n在吗\n15:20\n", "张三 丰\n在吗\n15:19\n"]
        self.title, self.draft, self.focused, self.sent, self.actions = None, "", False, [], []
        self.extra_windows, self.header, self.garble = [], None, lambda text: text

    def __call__(self, name, args):
        if name == "ui_desktop":
            main = dict(id=8, app_id="wechat", mapped=True, minimized=False, type="normal", modal=False,
                        rect=[*self.origin, int(880 * self.scale), int(640 * self.scale)], scale=self.scale)
            return {"windows": [main, dict(id=1, app_id="panel", mapped=True), *self.extra_windows]}
        if name == "ui_window_tree":
            return {"tree": self.tree()}
        tool, arguments = args["name"], args["arguments"]
        self.actions.append(tool)
        if tool == "click":
            self.click(*[(v - o) / self.scale + o for v, o in zip(arguments["at"], self.origin)])
        elif tool == "type" and self.focused:
            self.draft += self.garble(arguments["text"])
        return {"failed": False}

    def tree(self):
        x, y = self.origin
        items = [node("text", "搜索", (x + 99, y + 46, 148, 22), editable=True)]
        items += [node("list item", row, (x + 71, y + 80 + 65 * i, 220, 65)) for i, row in enumerate(self.rows)]
        if self.title:
            hint = "按住鼠标 语音输入" if self.focused and not self.draft else ""
            items += [node("label", self.header or self.title, (x + 317, y + 46, 84, 21)),
                      node("text", self.title + hint, (x + 321, y + 508, 542, 79), text=self.draft or None, editable=True),
                      node("button", "发送", (x + 811, y + 594, 48, 30), enabled=bool(self.draft)),
                      node("button", "发送文件", (x + 390, y + 597, 24, 24))]
        return node("frame", "微信", (x, y, 880, 640), children=[node("filler", children=items)])

    def click(self, x, y):
        x, y = x - self.origin[0], y - self.origin[1]
        if 71 <= x < 291 and y >= 80:
            self.title = self.rows[int((y - 80) // 65)].split("\n")[0]
        elif 321 <= x < 863 and 508 <= y < 587:
            self.focused = True
        elif 811 <= x < 859 and 594 <= y < 624 and self.draft:
            self.sent.append((self.title, self.draft))
            self.draft = ""


class LinuxDesktopTests(unittest.TestCase):
    def setUp(self):
        self.wechat = FakeWeChat()
        self.account = Path("/data/wxid_test/db_storage")
        self.now = 0.0
        self.desktop = self.make(lambda: self.account)

    def make(self, account_dir):
        def sleep(seconds):
            self.now += seconds
        return LinuxDesktop(self.wechat, account_dir, Path("/data/wxid_test/db_storage"),
                            sleep=sleep, clock=lambda: self.now)

    def deliver(self, title=FILEHELPER, text="周五见"):
        check, mark = Mock(), Mock()
        window = self.desktop.open_chat(title, title, title, check)
        self.desktop.prepare(window, title, text, check)
        self.desktop.send(window, title, text, check, mark)
        return mark

    def assert_nothing_sent(self, **kw):
        with self.assertRaises(DesktopBlocked):
            self.deliver(**kw)
        self.assertEqual(self.wechat.sent, [])

    def test_sends_once_to_the_right_chat(self):
        mark = self.deliver()
        self.assertEqual(self.wechat.sent, [(FILEHELPER, "周五见")])
        mark.assert_called_once()

    def test_coordinates_follow_window_scale(self):
        self.wechat = FakeWeChat(scale=2.0)
        self.desktop = self.make(lambda: self.account)
        self.deliver(title="张三")
        self.assertEqual(self.wechat.sent, [("张三", "周五见")])

    def test_open_chat_skips_the_click_when_already_there(self):
        self.wechat.title = FILEHELPER
        self.desktop.open_chat(FILEHELPER, FILEHELPER, FILEHELPER, Mock())
        self.assertNotIn("click", self.wechat.actions)

    def test_missing_or_ambiguous_row_is_not_clicked(self):
        for rows in (["李四\n张三\n15:20\n"], ["张三\n在吗\n15:20\n", "张三\n你好\n15:19\n"],
                     ["张三 丰\n在吗\n15:20\n"]):
            with self.subTest(rows=rows):
                self.wechat.rows = rows
                self.assert_nothing_sent(title="张三")
                self.assertNotIn("click", self.wechat.actions)

    def test_existing_draft_is_left_alone(self):
        self.wechat.title, self.wechat.draft = FILEHELPER, "没写完"
        self.assert_nothing_sent()
        self.assertEqual(self.wechat.draft, "没写完")
        self.assertNotIn("type", self.wechat.actions)

    def test_multiline_text_never_reaches_the_keyboard(self):
        for text in ("第一行\n第二行", "回车\r", "制表\t符", " "):
            with self.subTest(text=text):
                self.assert_nothing_sent(text=text)
        self.assertNotIn("type", self.wechat.actions)

    def test_text_that_reads_back_differently_is_not_sent(self):
        self.wechat.garble = lambda text: text[:-1]
        self.assert_nothing_sent()

    def test_extra_window_or_login_dialog_blocks(self):
        self.wechat.extra_windows = [dict(id=9, app_id="wechat", mapped=True, minimized=False, type="utility",
                                          modal=True, rect=[0, 0, 280, 170], scale=1.0)]
        self.assert_nothing_sent()
        self.assertEqual(self.wechat.actions, [])

    def test_header_must_agree_with_composer(self):
        self.wechat.header = "李四"
        self.assert_nothing_sent()

    def test_chat_switched_before_send_blocks_without_marking_click(self):
        check, mark = Mock(), Mock()
        window = self.desktop.open_chat(FILEHELPER, FILEHELPER, FILEHELPER, check)
        self.desktop.prepare(window, FILEHELPER, "周五见", check)
        self.wechat.title = "张三"
        with self.assertRaises(DesktopBlocked):
            self.desktop.send(window, FILEHELPER, "周五见", check, mark)
        mark.assert_not_called()
        self.assertEqual(self.wechat.sent, [])

    def test_other_or_unknown_account_blocks_before_any_action(self):
        def ambiguous():
            raise RuntimeError("两个账号")
        for source in (lambda: Path("/data/wxid_other/db_storage"), ambiguous):
            self.desktop = self.make(source)
            self.assert_nothing_sent()
        self.assertEqual(self.wechat.actions, [])

    def test_dry_run_only_reads(self):
        self.wechat.title, self.wechat.draft = FILEHELPER, "周五见"
        window = self.desktop.begin(FILEHELPER, Mock())
        self.desktop.inspect_draft(window, FILEHELPER, "周五见", Mock())
        self.assertEqual(self.wechat.actions, [])

    def test_sender_confirms_delivery_only_from_the_database(self):
        reader = Mock(spec=WeChatReader)
        reader.get_contact_map.return_value = {"filehelper": Contact("filehelper", FILEHELPER)}
        reader.get_sessions.return_value = []
        reader.list_message_dbs.return_value = ["message_0.db"]
        echo = ChatMessage(local_id=2, server_id=11, talker="filehelper", sender="wxid_me", sender_name="我",
                           msg_type=1, content="周五见", timestamp=int(time.time()) + 1, is_from_me=True,
                           source_db="message_0.db")
        ticket = dict(ticket_id=1, talker="filehelper", content="周五见")
        for after, status in (([echo], "delivered"), ([], "unconfirmed")):
            with self.subTest(status=status):
                self.wechat.sent.clear()
                reader.get_recent_messages.side_effect = [[], after]
                sender = Sender(reader, self.desktop, NoGate(), dry_run=False, receipt_timeout=0)
                self.assertEqual(sender.execute(ticket), status)
                self.assertEqual(len(self.wechat.sent), 1)


class GatewayClientTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.token = Path(self.dir.name) / "token"
        self.token.write_text("secret-token\n")

    def reply(self, value, is_error=False, sse=False):
        body = json.dumps({"result": {"isError": is_error, "content": [
            {"type": "text", "text": json.dumps(value)}]}})
        return io.BytesIO((f"event: message\ndata: {body}\n\n" if sse else body).encode())

    def test_only_loopback_is_allowed(self):
        for url in ("http://192.168.1.2:3000", "https://example.com", "http://127.0.0.1.example.com"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                GatewayClient(url, self.token)

    def test_reads_both_response_formats_and_reports_failures(self):
        client = GatewayClient("http://127.0.0.1:3000", self.token)
        with patch.object(client, "_opener") as opener:
            for sse in (False, True):
                opener.open.return_value = self.reply({"ok": 1}, sse=sse)
                self.assertEqual(client("ui_desktop", {}), {"ok": 1})
            for bad in (self.reply({"failed": True}), self.reply({}, is_error=True), io.BytesIO(b"oops")):
                opener.open.return_value = bad
                with self.assertRaises(DesktopBlocked):
                    client("ui_tool", {})
            opener.open.side_effect = OSError("secret-token")
            with self.assertRaises(DesktopBlocked) as caught:
                client("ui_tool", {})
            self.assertNotIn("secret-token", str(caught.exception))


class LinuxProfileTests(unittest.TestCase):
    def test_requires_exactly_one_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = LinuxProfile(data_dir=Path(tmp))
            with self.assertRaises(RuntimeError):
                profile.db_storage_dir()
            first = Path(tmp) / "xwechat_files" / "wxid_a_1234" / "db_storage"
            first.mkdir(parents=True)
            self.assertEqual(profile.db_storage_dir(), first)
            (Path(tmp) / "xwechat_files" / "wxid_b_1234" / "db_storage").mkdir(parents=True)
            with self.assertRaises(RuntimeError):
                profile.db_storage_dir()


if __name__ == "__main__":
    unittest.main()
