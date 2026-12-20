"""⌘F 搜索打开聊天：结果挑选、弹窗命中测试与整套流程（不产生任何系统事件）。"""

import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from src.rpa.desktop import DesktopBlocked, MacDesktop, Window, _hit_popup
from src.rpa.search import pick_result
from src.rpa.vision import _title_matches
from tests.test_rpa_vision import LAYOUT, WINDOW, fixture_reader, row


def line(text, y, x=60):
    return (text, 1.0, (x, y, x + 120, y + 20))


# 真实弹窗的结构（张三那次）：联系人 / 群聊 / 查看全部 / 聊天记录 / 搜索网络结果。
POPUP = [
    line("联系人", 20, 30), line("张三", 60),
    line("群聊", 110, 30), line("读书会", 140), line("包含:张三", 165),
    line("查看全部(14)", 300, 30),
    line("聊天记录", 330, 30), line("张三", 360), line("…你和张三…", 385), line("共105条相关聊天记录", 410),
    line("搜索网络结果", 600, 50), line("张三", 640),
]


class PickResultTests(unittest.TestCase):
    def test_only_the_chat_section_row_is_picked(self):
        self.assertEqual(pick_result(POPUP, "张三"), (60, 60, 180, 80))

    def test_chat_records_are_excluded_even_without_their_header(self):
        lines = [x for x in POPUP if x[0] not in ("聊天记录", "查看全部(14)")]
        self.assertEqual(pick_result(lines, "张三"), (60, 60, 180, 80))

    def test_rows_after_view_all_are_ignored_until_next_header(self):
        lines = [line("联系人", 20, 30), line("查看全部(3)", 50, 30), line("张三", 80)]
        with self.assertRaises(DesktopBlocked):
            pick_result(lines, "张三")

    def test_zero_or_several_matches_block(self):
        for lines in (
            [line("搜索网络结果", 10), line("张三", 40)],  # 只有联想词
            [line("联系人", 10), line("张三", 40), line("群聊", 80), line("张三", 110)],  # 同名
            [line("联系人", 10), line("张三2", 40)],  # 只是相近
        ):
            with self.subTest(lines=lines), self.assertRaises(DesktopBlocked):
                pick_result(lines, "张三")

    def test_header_with_icon_and_name_spaces_are_tolerated(self):
        lines = [line("六搜索网络结果", 10), line("文件传输助手", 40),
                 line("功能", 80), line("W文件传输助手", 110)]
        self.assertEqual(pick_result(lines, "W 文件传输助手"), (60, 110, 180, 130))

    def test_title_match_ignores_whitespace_only(self):
        self.assertTrue(_title_matches(["W文件传输助手"], "W 文件传输助手"))
        self.assertTrue(_title_matches(["读书 会 (3)"], "读书会"))
        self.assertFalse(_title_matches(["W文件传输助于"], "W 文件传输助手"))


POPUP_WIN = Window(WINDOW.pid, 90, (-430, 80), (200, 260))


def popup_row(win, layer=3, alpha=1):
    return {**row(win), "kCGWindowLayer": layer, "kCGWindowAlpha": alpha}


class HitPopupTests(unittest.TestCase):
    point = (-330, 120)

    def test_popup_must_be_topmost_below_system_layers(self):
        system = popup_row(Window(9, 1, (-2000, -2000), (5000, 5000)), layer=25)
        _hit_popup([system, popup_row(POPUP_WIN), popup_row(WINDOW, 0)], self.point, POPUP_WIN, 3)
        other = popup_row(Window(55, 7, (-340, 100), (50, 50)), layer=3)
        for rows in ([other, popup_row(POPUP_WIN)], [popup_row(WINDOW, 0)],
                     [popup_row(Window(WINDOW.pid, 91, (-430, 80), (200, 260)))]):
            with self.subTest(rows=rows), self.assertRaises(DesktopBlocked):
                _hit_popup(rows, self.point, POPUP_WIN, 3)


class OpenChatTests(unittest.TestCase):
    def setUp(self):
        self.lines = [line("联系人", 10, 10), line("张三", 40)]
        self.desktop = MacDesktop(LAYOUT, Path("/fixture"), reader=fixture_reader,
                                  box_reader=lambda _: self.lines)
        self.p = lambda target, **kw: patch.object(self.desktop, target, **kw).start()
        self.p("_account")
        self.p("_front", return_value=(WINDOW, [row(WINDOW)]))
        self.p("_guard")
        self.p("_require_empty")
        self.p("_capture", return_value=Image.new("RGB", (400, 520)))
        self.frame = self.p("_frame", side_effect=[DesktopBlocked("不是目标聊天"), None])
        self.p("_wait_popup", return_value=(POPUP_WIN, 3))
        self.addCleanup(patch.stopall)
        # 不产生任何系统事件：按键与点击都只记录。
        self.quartz = patch.dict(sys.modules, {"Quartz": Mock()})
        self.quartz.start()
        patch("src.rpa.desktop._event_source").start()
        patch("src.rpa.desktop._owned_rows", return_value=[]).start()
        patch("src.rpa.desktop._screen_rows", return_value=[popup_row(POPUP_WIN)]).start()
        patch("src.rpa.desktop._clipboard", return_value=nullcontext(lambda: True)).start()
        patch("src.rpa.desktop._key_events", side_effect=lambda w, s, code, ch, **k: [code]).start()
        patch("src.rpa.desktop._paste_events", return_value=["paste"]).start()
        self.keys = patch("src.rpa.desktop._post_keys").start()
        self.click = patch("src.rpa.desktop._click_events", return_value=["move", "down", "up"]).start()
        self.post = patch(
            "src.rpa.desktop._global_click",
            side_effect=lambda q, events, before_press, checkpoint: before_press(),
        ).start()
        patch("src.rpa.desktop.time.sleep").start()

    def pressed(self):
        return [c.args[2] for c in self.keys.call_args_list]

    def test_already_open_chat_skips_search(self):
        self.frame.side_effect = None
        self.assertEqual(self.desktop.open_chat("张三", "张三", "张三", Mock()), WINDOW)
        self.keys.assert_not_called()
        self.post.assert_not_called()

    def test_search_clicks_the_verified_row_then_checks_title(self):
        self.assertEqual(self.desktop.open_chat("张三", "张三", "张三", Mock()), WINDOW)
        self.assertEqual(self.pressed(), [[3], ["paste"]])  # ⌘F、粘贴；没有回车，没有 Esc
        # 像素框 (60,40)-(180,60) 的中心，按截图 2 倍缩放换算到弹窗坐标。
        self.click.assert_called_once()
        self.assertEqual(self.click.call_args.args[0], (-430 + 60, 80 + 25))
        self.assertEqual(self.frame.call_count, 2)

    def test_no_unique_result_presses_escape_and_never_clicks(self):
        self.lines = [line("搜索网络结果", 10), line("张三", 40)]
        with self.assertRaises(DesktopBlocked):
            self.desktop.open_chat("张三", "张三", "张三", Mock())
        self.assertEqual(self.pressed(), [[3], ["paste"], [53]])
        self.post.assert_not_called()

    def test_name_landing_in_composer_aborts_before_clicking(self):
        self.desktop._require_empty.side_effect = [None, DesktopBlocked("输入框已有草稿")]
        with self.assertRaises(DesktopBlocked):
            self.desktop.open_chat("张三", "张三", "张三", Mock())
        self.assertEqual(self.pressed()[-1], [53])
        self.post.assert_not_called()

    def test_covered_result_is_not_clicked(self):
        cover = popup_row(Window(55, 7, (-500, 0), (400, 400)), layer=3)
        patch("src.rpa.desktop._screen_rows", return_value=[cover, popup_row(POPUP_WIN)]).start()
        with self.assertRaises(DesktopBlocked):
            self.desktop.open_chat("张三", "张三", "张三", Mock())
        self.post.assert_not_called()

    def test_wrong_chat_after_click_blocks(self):
        self.frame.side_effect = [DesktopBlocked("不是目标聊天"), DesktopBlocked("标题不符")]
        with self.assertRaises(DesktopBlocked):
            self.desktop.open_chat("张三", "张三", "张三", Mock())
        self.post.assert_called_once()


class SettledPopupTests(unittest.TestCase):
    """弹窗在结果加载中长高：必须用稳定后的最新几何，而不是刚出现时的。"""

    def setUp(self):
        self.desktop = MacDesktop(LAYOUT, Path("/fixture"))
        patch("src.rpa.desktop.time.sleep").start()
        self.addCleanup(patch.stopall)

    def rows(self, *heights):
        frames = iter([[popup_row(Window(WINDOW.pid, 90, (-430, 80), (200, h)))] for h in heights])
        patch("src.rpa.desktop._owned_rows", side_effect=lambda q, pid: next(frames)).start()

    def test_returns_latest_geometry_once_two_reads_agree(self):
        self.rows(120, 260, 260)
        popup, layer = self.desktop._settled_popup(Mock(), WINDOW, 90, Mock())
        self.assertEqual(popup.size, (200, 260))
        self.assertEqual(layer, 3)

    def test_closed_popup_blocks(self):
        patch("src.rpa.desktop._owned_rows", return_value=[]).start()
        with self.assertRaises(DesktopBlocked):
            self.desktop._settled_popup(Mock(), WINDOW, 90, Mock())


class MainWindowTests(unittest.TestCase):
    def rows(self, *names):
        return [{"kCGWindowOwnerPID": 7, "kCGWindowLayer": 0, "kCGWindowAlpha": 1, "kCGWindowNumber": n,
                 "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 720, "Height": 640}, "kCGWindowName": name}
                for n, name in enumerate(names, 1)]

    def test_only_the_main_chat_window_in_front_is_accepted(self):
        from src.rpa.desktop import _main_window
        self.assertEqual(_main_window(self.rows("微信", "搜索聊天记录"), 7).number, 1)
        with self.assertRaisesRegex(DesktopBlocked, "搜索聊天记录"):
            _main_window(self.rows("搜索聊天记录", "微信"), 7)
        with self.assertRaisesRegex(DesktopBlocked, "无法确认"):
            _main_window(self.rows(None), 7)
        with self.assertRaises(DesktopBlocked):
            _main_window(self.rows("微信"), 8)

