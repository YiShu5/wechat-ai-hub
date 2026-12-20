import sys
from contextlib import nullcontext
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from PIL import Image, ImageDraw, ImageFont

from src.rpa.desktop import DesktopBlocked, Layout, MacDesktop, Window, _clipboard, _click_events, _hit, _paste_events
from src.rpa.vision import (
    LowConfidence, blank_editor, green_button, placeholder_only, read_exact, read_title, recognize,
)


LAYOUT = Layout((400, 360), (150, 12, 330, 48), (145, 230, 385, 302), (306, 320, 382, 350))
WINDOW = Window(301, 72, (-450, 55), (400, 360))


def row(win):
    x, y = win.origin
    w, h = win.size
    return {"kCGWindowOwnerPID": win.pid, "kCGWindowNumber": win.number,
            "kCGWindowAlpha": 1, "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h}}


def screenshot(draft=True):
    frame = Image.new("RGB", (800, 720), "#eeeeee")

    def fill(rect, color):
        frame.paste(color, tuple(2 * c for c in rect))

    fill(LAYOUT.title, "#dddddd")
    fill(LAYOUT.composer, "#ffffff")
    fill(LAYOUT.send_button, "#07c160" if draft else "#cccccc")
    if draft:
        ImageDraw.Draw(frame).text((300, 472), "fixture", fill="black")
    return frame


def fixture_reader(image):
    # Identify our synthetic labels by the background of each isolated crop.
    return {
        (221, 221, 221): ["文件传输助手"],
        (255, 255, 255): ["fixture"],
        (7, 193, 96): ["发送"],
        (204, 204, 204): ["发送"],
    }.get(image.getpixel((0, 0)), [])


class TestVision(unittest.TestCase):
    def test_empty_reading_falls_back_4_2_1_but_never_rewrites_a_mismatch(self):
        title = Image.new("RGB", (30, 15))
        sizes = []

        def reader(im):
            sizes.append(im.size)
            return ["许"] if im.size == title.size else []

        self.assertTrue(read_exact(title, "许", reader))
        self.assertEqual(sizes, [(120, 60), (60, 30), (30, 15)])
        for wrong in (["文件传输助于"], [" 文件传输助手"], ["文件传输助手", "另一个标题"]):
            ocr = Mock(side_effect=[wrong, ["文件传输助手"]])
            self.assertFalse(read_exact(title, "文件传输助手", ocr))
            self.assertEqual(ocr.call_count, 1)
        self.assertFalse(read_exact(title, "许", lambda _: []))

    def test_low_confidence_draft_passes_only_on_exact_reading(self):
        draft = Image.new("RGB", (30, 15))

        def low(reading):
            def reader(_):
                raise LowConfidence("文字识别置信度过低", reading)
            return reader

        self.assertTrue(read_exact(draft, "不用回～", low(["不用回～"])))
        for wrong in (["不用回~"], ["不用回"], ["不用回～", "多一行"]):
            with self.subTest(wrong=wrong), self.assertRaises(LowConfidence):
                read_exact(draft, "不用回～", low(wrong))

    def test_low_confidence_falls_back_to_smaller_scale_but_never_passes_alone(self):
        title = Image.new("RGB", (30, 15))

        def reader(im):
            if im.size != title.size:
                raise LowConfidence("文字识别置信度过低")
            return ["读书会 (1)"]

        self.assertTrue(read_title(title, "读书会", reader))
        self.assertFalse(read_title(title, "读书会笔记", reader))
        self.assertFalse(read_title(title, "别的群", reader))

        def always_low(_):
            raise LowConfidence("文字识别置信度过低")

        with self.assertRaises(LowConfidence):
            read_exact(title, "许", always_low)
        with self.assertRaises(LowConfidence):
            read_title(title, "读书会", always_low)

        def low_reading(text_by_size):
            def reader(im):
                text = text_by_size.get(im.size)
                if text is None:
                    raise LowConfidence("文字识别置信度过低", ["（L）恒区"])
                confident, lines = text
                if not confident:
                    raise LowConfidence("文字识别置信度过低", lines)
                return lines
            return reader

        # 所有尺度都低：低置信度读数只能凭与白名单标题完全一致放行。
        all_low = low_reading({(120, 60): (False, ["读书会（1）"]), (60, 30): (False, ["读书会（1）"])})
        self.assertTrue(read_title(title, "读书会", all_low))
        with self.assertRaises(LowConfidence):
            read_title(title, "读书会笔记", all_low)
        with self.assertRaises(LowConfidence):
            read_title(title, "恒区", all_low)
        # 内容核对同样只凭逐字一致放行（全角「～」常让 Vision 给低置信度），差一字即拦截。
        self.assertTrue(read_exact(title, "读书会（1）", all_low))
        with self.assertRaises(LowConfidence):
            read_exact(title, "读书会（2）", all_low)
        # 任一尺度有高置信度读数，就只按它判定，低置信度的匹配不能翻盘。
        mixed = low_reading({(120, 60): (False, ["读书会（1）"]), (60, 30): (True, ["别的群 (3)"])})
        self.assertFalse(read_title(title, "读书会", mixed))

        def broken(_):
            raise DesktopBlocked("Vision 无法读取截图")

        calls = Mock(side_effect=broken)
        with self.assertRaises(DesktopBlocked):
            read_exact(title, "许", calls)
        self.assertEqual(calls.call_count, 1)

    @unittest.skipUnless(sys.platform == "darwin", "native Apple Vision")
    def test_apple_vision_reads_only_the_calibrated_chinese_title(self):
        path = Path("/System/Library/Fonts/STHeiti Medium.ttc")
        self.assertTrue(path.is_file())
        image = Image.new("RGB", (350, 85), "white")
        font = ImageFont.truetype(str(path), 40)
        ImageDraw.Draw(image).text((10, 10), "文件传输助手", fill="black", font=font)
        self.assertTrue(read_exact(image, "文件传输助手", recognize))

    def test_focused_composer_placeholder_counts_as_empty_only_when_dim_and_exact(self):
        def composer(text_color, caret=False):
            im = Image.new("RGB", (200, 60), (30, 30, 31))
            ImageDraw.Draw(im).rectangle((20, 20, 120, 34), fill=text_color)
            if caret:
                ImageDraw.Draw(im).rectangle((10, 16, 11, 38), fill=(230, 230, 230))
            return im

        hint = lambda _: ["长按触控板语音输入"]  # noqa: E731 - OCR 可能吞掉空格
        self.assertTrue(placeholder_only(composer((75, 75, 78)), 0, hint))
        self.assertTrue(placeholder_only(composer((75, 75, 78), caret=True), 4, hint))
        # 光标宽度未获允许时，亮竖线就是未知内容。
        self.assertFalse(placeholder_only(composer((75, 75, 78), caret=True), 0, hint))
        # 正常亮度的文字即便读成占位提示，也是真草稿。
        self.assertFalse(placeholder_only(composer((224, 224, 224)), 4, hint))
        # 暗字但内容不同（或多一行）都不是占位提示。
        self.assertFalse(placeholder_only(composer((75, 75, 78)), 0, lambda _: ["长按触控板 语音输入x"]))
        self.assertFalse(placeholder_only(composer((75, 75, 78)), 0, lambda _: ["长按触控板 语音输入", "第二行"]))
        # 完全空白不靠这条路径判空。
        self.assertFalse(placeholder_only(Image.new("RGB", (200, 60), (30, 30, 31)), 0, hint))

        def low(lines):
            def reader(_):
                raise LowConfidence("文字识别置信度过低", lines)
            return reader

        self.assertTrue(placeholder_only(composer((75, 75, 78)), 0, low(["长按触控板 语音输入"])))
        self.assertFalse(placeholder_only(composer((75, 75, 78)), 0, low(["代发演练测试123"])))
        # 鼠标版文案同样是占位提示；4 倍下光标被读成「|」时，退到其他尺度仍可确认。
        self.assertTrue(placeholder_only(composer((75, 75, 78)), 0, lambda _: ["长按鼠标 语音输入"]))

        def caret_at_4x(im):
            if im.size == (800, 240):
                raise LowConfidence("文字识别置信度过低", ["|长按鼠标 语音输入"])
            raise LowConfidence("文字识别置信度过低", ["长按鼠标 语音输入"])

        self.assertTrue(placeholder_only(composer((75, 75, 78)), 0, caret_at_4x))

    def test_button_requires_green_on_both_sides_and_empty_composer_is_checked(self):
        button = LAYOUT.crop(screenshot(), LAYOUT.send_button)
        self.assertTrue(green_button(button))
        button.paste("gray", (0, 0, button.width // 2, button.height))
        self.assertFalse(green_button(button))
        self.assertFalse(green_button(Image.new("RGB", (60, 24), (40, 200, 190))))
        self.assertFalse(blank_editor(LAYOUT.crop(screenshot(), LAYOUT.composer)))
        self.assertTrue(blank_editor(LAYOUT.crop(screenshot(False), LAYOUT.composer)))

    def test_layout_rejects_invalid_and_maps_retina_to_negative_desktop_points(self):
        self.assertEqual(WINDOW.center(LAYOUT.send_button), (-106, 390))
        self.assertEqual(LAYOUT.crop(screenshot(), LAYOUT.send_button).size, (152, 60))
        with self.assertRaises(DesktopBlocked):
            LAYOUT.crop(Image.new("RGB", (400, 720)), LAYOUT.title)
        for title in ((-1, 0, 80, 20), (0, 0, 401, 30), (0, 250, 30, 260), (134, 12, 330, 48)):
            with self.assertRaises(ValueError):
                Layout(LAYOUT.window_size, title, LAYOUT.composer, LAYOUT.send_button)
        # 标题区可比输入框左缘再靠左至多 10 点；发送按钮不放宽。
        Layout(LAYOUT.window_size, (135, 12, 330, 48), LAYOUT.composer, LAYOUT.send_button)
        with self.assertRaises(ValueError):
            Layout(LAYOUT.window_size, LAYOUT.title, LAYOUT.composer, (144, 320, 382, 350))
        self.assertEqual(Layout(list(LAYOUT.window_size), list(LAYOUT.title), list(LAYOUT.composer),
                                list(LAYOUT.send_button)), LAYOUT)

    def test_layout_follows_window_edges_when_resized(self):
        calibrated = Layout((879, 833), (302, 17, 700, 37), (309, 666, 864, 780), (800, 782, 855, 804))
        self.assertIs(calibrated.fit((879.0, 833.0)), calibrated)
        small = calibrated.fit((720, 640))
        # 左缘不动；标题、输入框右缘与发送键跟着右边走；输入框与发送键跟着底边走。
        self.assertEqual(small, Layout((720, 640), (302, 17, 541, 37), (309, 473, 705, 587),
                                       (641, 589, 696, 611)))
        # 发送键离右下角的距离与校准时相同。
        self.assertEqual((879 - 855, 833 - 804), (720 - small.send_button[2], 640 - small.send_button[3]))
        with self.assertRaises(DesktopBlocked):
            calibrated.fit((400, 300))  # 放不下输入框
        with self.assertRaises(DesktopBlocked):
            calibrated.fit((720.5, 640))

    @unittest.skipUnless(sys.platform == "darwin", "native event construction")
    def test_native_events_use_private_source_and_target_point_without_posting(self):
        import AppKit
        import Quartz as q

        source = q.CGEventSourceCreate(q.kCGEventSourceStatePrivate)
        source_id = q.CGEventSourceGetSourceStateID(source)
        point = WINDOW.center(LAYOUT.send_button)
        mouse = _click_events(point, source)
        keys = _paste_events(WINDOW, source)
        for event in mouse + keys:
            self.assertEqual(q.CGEventGetIntegerValueField(event, q.kCGEventSourceStateID), source_id)
        # 微信只认先移到目标上、再按下松开的全局点击。
        self.assertEqual([q.CGEventGetType(e) for e in mouse],
                         [q.kCGEventMouseMoved, q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp])
        for event in mouse:
            self.assertEqual(tuple(q.CGEventGetLocation(event)), point)
            self.assertEqual(q.CGEventGetIntegerValueField(event, q.kCGMouseEventClickState), 1)
        for event in keys:
            self.assertEqual(AppKit.NSEvent.eventWithCGEvent_(event).windowNumber(), WINDOW.number)
            self.assertEqual(q.CGEventGetIntegerValueField(event, q.kCGKeyboardEventKeycode), 9)
            self.assertEqual(q.CGEventGetFlags(event), q.kCGEventFlagMaskCommand)

    @unittest.skipUnless(sys.platform == "darwin", "private native pasteboard")
    def test_clipboard_restores_text_but_preserves_a_newer_copy(self):
        import AppKit as a

        # A named, isolated test pasteboard never touches the user's general clipboard.
        board = a.NSPasteboard.pasteboardWithUniqueName()
        self.addCleanup(board.releaseGlobally)
        key = a.NSPasteboardTypeString
        board.clearContents()
        board.setString_forType_("previous", key)
        api = SimpleNamespace(NSPasteboard=SimpleNamespace(generalPasteboard=lambda: board),
                              NSPasteboardTypeString=key, NSPasteboardItem=a.NSPasteboardItem)
        with patch.dict(sys.modules, {"AppKit": api}):
            with _clipboard("draft") as current:
                self.assertTrue(current())
                self.assertEqual(board.stringForType_(key), "draft")
            self.assertEqual(board.stringForType_(key), "previous")
            with _clipboard("draft") as current:
                board.clearContents()
                board.setString_forType_("new user copy", key)
                self.assertFalse(current())
            self.assertEqual(board.stringForType_(key), "new user copy")

    def test_hit_requires_frontmost_window_number_and_pid(self):
        point = WINDOW.center(LAYOUT.send_button)
        for overlay in (Window(401, 13, point, (20, 20)), Window(301, 73, point, (20, 20))):
            with self.assertRaises(DesktopBlocked):
                _hit([row(overlay), row(WINDOW)], point, WINDOW)
        _hit([row(Window(401, 13, (0, 0), (20, 20))), row(WINDOW)], point, WINDOW)
        with self.assertRaises(DesktopBlocked):
            _hit([], point, WINDOW)


class TestDesktopGuards(unittest.TestCase):
    def setUp(self):
        self.desktop = MacDesktop(LAYOUT, Path("/fixture/db_storage"), reader=fixture_reader)
        self.account = patch.object(self.desktop, "_account").start()
        self.front = patch.object(self.desktop, "_front", return_value=(WINDOW, [row(WINDOW)])).start()
        self.capture = patch.object(self.desktop, "_capture", return_value=screenshot()).start()
        # Never create a system event, even if a failed test would have clicked.
        self.events = Mock()
        self.quartz = patch.dict(sys.modules, {"Quartz": self.events})
        self.quartz.start()
        self.click_events = patch("src.rpa.desktop._click_events", return_value=[1, 2, 3]).start()
        # 模拟发出点击：只执行「按下前复核」，不产生任何系统事件。
        self.post_click = patch(
            "src.rpa.desktop._post_click", side_effect=lambda events, before_press: before_press()
        ).start()
        self.paste_events = patch("src.rpa.desktop._paste_events", return_value=[3, 4]).start()
        self.addCleanup(patch.stopall)

    def test_dry_inspection_requires_matching_text_green_and_unobstructed_button(self):
        self.desktop.inspect_draft(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        for title, text in (("文件传输助于", "fixture"), ("文件传输助手", "stale")):
            with self.assertRaises(DesktopBlocked):
                self.desktop.inspect_draft(WINDOW, title, text, lambda **_: None)
        self.capture.return_value = screenshot(False)
        with self.assertRaises(DesktopBlocked):
            self.desktop.inspect_draft(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        self.capture.return_value = screenshot()
        overlay = Window(301, 73, WINDOW.center(LAYOUT.send_button), (20, 20))
        self.front.return_value = (WINDOW, [row(overlay), row(WINDOW)])
        with self.assertRaises(DesktopBlocked):
            self.desktop.inspect_draft(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        self.events.CGEventPostToPid.assert_not_called()
        self.post_click.assert_not_called()

    def test_recheck_pixels_blocks_window_changes_after_ocr(self):
        first = screenshot()
        changed = first.copy()
        ImageDraw.Draw(changed).text((320, 473), "new", fill="black")
        self.capture.side_effect = (first, changed)
        marker = Mock()
        with self.assertRaises(DesktopBlocked):
            self.desktop.send(WINDOW, "文件传输助手", "fixture", lambda **_: None, marker)
        marker.assert_not_called()
        self.events.CGEventPostToPid.assert_not_called()
        self.post_click.assert_not_called()

    def test_clipped_title_or_changed_account_blocks_without_click(self):
        cropped = screenshot()
        x, y = LAYOUT.title[:2]
        ImageDraw.Draw(cropped).text((x * 2, y * 2 + 2), "x", fill="black")
        self.capture.return_value = cropped
        with self.assertRaises(DesktopBlocked):
            self.desktop.begin("文件传输助手", lambda **_: None)
        self.capture.return_value = screenshot()
        self.account.side_effect = DesktopBlocked("不同账号")
        marker = Mock()
        with self.assertRaises(DesktopBlocked):
            self.desktop.send(WINDOW, "文件传输助手", "fixture", lambda **_: None, marker)
        marker.assert_not_called()
        self.events.CGEventPostToPid.assert_not_called()
        self.post_click.assert_not_called()

    def test_existing_draft_blocks_before_any_native_input(self):
        with patch.dict(sys.modules, {"Quartz": Mock()}), self.assertRaises(DesktopBlocked):
            self.desktop.prepare(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        self.events.CGEventPostToPid.assert_not_called()
        self.post_click.assert_not_called()

    def test_prepare_pastes_once_into_empty_editor_and_checks_result(self):
        empty, draft = screenshot(False), screenshot()
        self.capture.side_effect = [empty, empty, empty, empty, draft, draft]
        q = self.events
        with patch("src.rpa.desktop._clipboard", return_value=nullcontext(lambda: True)) as clipboard:
            self.desktop.prepare(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        clipboard.assert_called_once_with("fixture")
        self.paste_events.assert_called_once_with(WINDOW, q.CGEventSourceCreate.return_value)
        self.assertEqual(self.post_click.call_count, 1)  # 点输入框
        self.assertEqual(q.CGEventPostToPid.call_count, 2)  # 一次 ⌘V
        self.assertEqual(self.account.call_count, 2)

    def test_prepare_tolerates_blinking_caret_but_not_other_composer_changes(self):
        empty, draft = screenshot(False), screenshot()

        def with_mark(width):
            im = empty.copy()
            x, y = 2 * LAYOUT.composer[0] + 10, 2 * LAYOUT.composer[1] + 10
            ImageDraw.Draw(im).rectangle((x, y, x + width - 1, y + 30), fill="black")
            return im

        q = self.events
        # 输入框一开始就有焦点（带光标）：点击前的空白核对也要放行。
        self.capture.side_effect = [with_mark(2), with_mark(2), empty, empty, draft, draft]
        with patch("src.rpa.desktop._clipboard", return_value=nullcontext(lambda: True)):
            self.desktop.prepare(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        self.assertEqual(self.post_click.call_count, 1)
        q.CGEventPostToPid.reset_mock()
        self.post_click.reset_mock()
        # 第 4 张截图是粘贴前的复核：一根光标宽的变化放行。
        self.capture.side_effect = [empty, empty, empty, with_mark(2), draft, draft]
        with patch("src.rpa.desktop._clipboard", return_value=nullcontext(lambda: True)):
            self.desktop.prepare(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        self.assertEqual(q.CGEventPostToPid.call_count, 2)

        q.CGEventPostToPid.reset_mock()
        self.post_click.reset_mock()
        self.capture.side_effect = [empty, empty, empty, with_mark(30), draft, draft]
        with patch("src.rpa.desktop._clipboard", return_value=nullcontext(lambda: True)):
            with self.assertRaisesRegex(DesktopBlocked, "发生变化"):
                self.desktop.prepare(WINDOW, "文件传输助手", "fixture", lambda **_: None)
        self.assertEqual(self.post_click.call_count, 1)  # 只有点击，没有粘贴
        q.CGEventPostToPid.assert_not_called()

    def test_submit_reaches_only_the_calibrated_button(self):
        checkpoint, marker = Mock(), Mock()
        self.desktop.send(WINDOW, "文件传输助手", "fixture", checkpoint, marker)
        self.click_events.assert_called_once_with(
            WINDOW.center(LAYOUT.send_button), self.events.CGEventSourceCreate.return_value,
        )
        self.assertEqual(self.post_click.call_count, 1)
        self.events.CGEventPostToPid.assert_not_called()
        marker.assert_called_once()
        self.account.assert_called_once_with(WINDOW)
        # 点完放回光标，并只按「一次自身点击」的增量复核键鼠计数。
        self.events.CGWarpMouseCursorPosition.assert_called_once()
        self.assertEqual(checkpoint.call_args_list[-1], call(own_click=True))

    def test_press_is_skipped_when_target_changes_after_pointer_moves(self):
        overlay = Window(301, 73, WINDOW.center(LAYOUT.send_button), (20, 20))
        calls = iter([(WINDOW, [row(WINDOW)])] * 3 + [(WINDOW, [row(overlay), row(WINDOW)])])
        self.front.side_effect = lambda: next(calls)
        checkpoint, marker = Mock(), Mock()
        with self.assertRaises(DesktopBlocked):
            self.desktop.send(WINDOW, "文件传输助手", "fixture", checkpoint, marker)
        marker.assert_not_called()  # 没按下，工单可判为 blocked 而非 unconfirmed
        self.events.CGWarpMouseCursorPosition.assert_called_once()  # 光标仍被放回
        self.assertNotIn(call(own_click=True), checkpoint.call_args_list)

    def test_submit_tolerates_caret_after_draft_but_not_edited_draft(self):
        draft = screenshot()

        def with_mark(width):
            im = draft.copy()
            x, y = 2 * LAYOUT.composer[2] - 40, 2 * LAYOUT.composer[1] + 10
            ImageDraw.Draw(im).rectangle((x, y, x + width - 1, y + 30), fill="black")
            return im

        self.capture.side_effect = [draft, with_mark(2)]
        self.desktop.send(WINDOW, "文件传输助手", "fixture", Mock(), Mock())
        self.assertEqual(self.post_click.call_count, 1)

        self.post_click.reset_mock()
        marker = Mock()
        self.capture.side_effect = [draft, with_mark(20)]
        with self.assertRaisesRegex(DesktopBlocked, "发生变化"):
            self.desktop.send(WINDOW, "文件传输助手", "fixture", Mock(), marker)
        self.events.CGEventPostToPid.assert_not_called()
        self.post_click.assert_not_called()
        marker.assert_not_called()
