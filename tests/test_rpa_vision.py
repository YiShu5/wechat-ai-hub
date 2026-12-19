import sys
from contextlib import nullcontext
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFont

from src.rpa.desktop import DesktopBlocked, Layout, MacDesktop, Window, _clipboard, _hit, _mouse_events, _paste_events
from src.rpa.vision import LowConfidence, blank_editor, green_button, read_exact, read_title, recognize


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
        # 输入框/发送键这类内容核对不放宽。
        with self.assertRaises(LowConfidence):
            read_exact(title, "读书会（1）", all_low)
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
        for title in ((-1, 0, 80, 20), (0, 0, 401, 30), (0, 250, 30, 260)):
            with self.assertRaises(ValueError):
                Layout(LAYOUT.window_size, title, LAYOUT.composer, LAYOUT.send_button)
        self.assertEqual(Layout(list(LAYOUT.window_size), list(LAYOUT.title), list(LAYOUT.composer),
                                list(LAYOUT.send_button)), LAYOUT)

    @unittest.skipUnless(sys.platform == "darwin", "native event construction")
    def test_native_events_bind_window_number_point_and_private_source_without_posting(self):
        import AppKit
        import Quartz as q

        source = q.CGEventSourceCreate(q.kCGEventSourceStatePrivate)
        source_id = q.CGEventSourceGetSourceStateID(source)
        point = WINDOW.center(LAYOUT.send_button)
        mouse = _mouse_events(WINDOW, point, source)
        keys = _paste_events(WINDOW, source)
        for event in mouse + keys:
            self.assertEqual(AppKit.NSEvent.eventWithCGEvent_(event).windowNumber(), WINDOW.number)
            self.assertEqual(q.CGEventGetIntegerValueField(event, q.kCGEventSourceStateID), source_id)
        self.assertEqual([q.CGEventGetType(e) for e in mouse], [q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp])
        for event in mouse:
            self.assertEqual(tuple(q.CGEventGetLocation(event)), point)
        for event in keys:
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
        self.mouse_events = patch("src.rpa.desktop._mouse_events", return_value=[1, 2]).start()
        self.paste_events = patch("src.rpa.desktop._paste_events", return_value=[3, 4]).start()
        self.addCleanup(patch.stopall)

    def test_dry_inspection_requires_matching_text_green_and_unobstructed_button(self):
        self.desktop.inspect_draft(WINDOW, "文件传输助手", "fixture", lambda: None)
        for title, text in (("文件传输助于", "fixture"), ("文件传输助手", "stale")):
            with self.assertRaises(DesktopBlocked):
                self.desktop.inspect_draft(WINDOW, title, text, lambda: None)
        self.capture.return_value = screenshot(False)
        with self.assertRaises(DesktopBlocked):
            self.desktop.inspect_draft(WINDOW, "文件传输助手", "fixture", lambda: None)
        self.capture.return_value = screenshot()
        overlay = Window(301, 73, WINDOW.center(LAYOUT.send_button), (20, 20))
        self.front.return_value = (WINDOW, [row(overlay), row(WINDOW)])
        with self.assertRaises(DesktopBlocked):
            self.desktop.inspect_draft(WINDOW, "文件传输助手", "fixture", lambda: None)
        self.events.CGEventPostToPid.assert_not_called()

    def test_recheck_pixels_blocks_window_changes_after_ocr(self):
        first = screenshot()
        changed = first.copy()
        ImageDraw.Draw(changed).text((320, 473), "new", fill="black")
        self.capture.side_effect = (first, changed)
        marker = Mock()
        with self.assertRaises(DesktopBlocked):
            self.desktop.send(WINDOW, "文件传输助手", "fixture", lambda: None, marker)
        marker.assert_not_called()
        self.events.CGEventPostToPid.assert_not_called()

    def test_clipped_title_or_changed_account_blocks_without_click(self):
        cropped = screenshot()
        x, y = LAYOUT.title[:2]
        ImageDraw.Draw(cropped).text((x * 2, y * 2 + 2), "x", fill="black")
        self.capture.return_value = cropped
        with self.assertRaises(DesktopBlocked):
            self.desktop.begin("文件传输助手", lambda: None)
        self.capture.return_value = screenshot()
        self.account.side_effect = DesktopBlocked("不同账号")
        marker = Mock()
        with self.assertRaises(DesktopBlocked):
            self.desktop.send(WINDOW, "文件传输助手", "fixture", lambda: None, marker)
        marker.assert_not_called()
        self.events.CGEventPostToPid.assert_not_called()

    def test_existing_draft_blocks_before_any_native_input(self):
        with patch.dict(sys.modules, {"Quartz": Mock()}), self.assertRaises(DesktopBlocked):
            self.desktop.prepare(WINDOW, "文件传输助手", "fixture", lambda: None)
        self.events.CGEventPostToPid.assert_not_called()

    def test_prepare_pastes_once_into_empty_editor_and_checks_result(self):
        empty, draft = screenshot(False), screenshot()
        self.capture.side_effect = [empty, empty, empty, empty, draft, draft]
        q = self.events
        with patch("src.rpa.desktop._clipboard", return_value=nullcontext(lambda: True)) as clipboard:
            self.desktop.prepare(WINDOW, "文件传输助手", "fixture", lambda: None)
        clipboard.assert_called_once_with("fixture")
        self.paste_events.assert_called_once_with(WINDOW, q.CGEventSourceCreate.return_value)
        self.assertEqual(q.CGEventPostToPid.call_count, 4)
        self.assertEqual(self.account.call_count, 2)

    def test_submit_reaches_only_the_calibrated_button(self):
        checkpoint, marker = Mock(), Mock()
        self.desktop.send(WINDOW, "文件传输助手", "fixture", checkpoint, marker)
        self.mouse_events.assert_called_once_with(
            WINDOW, WINDOW.center(LAYOUT.send_button), self.events.CGEventSourceCreate.return_value,
        )
        self.assertEqual(self.events.CGEventPostToPid.call_count, 2)
        marker.assert_called_once()
        self.account.assert_called_once_with(WINDOW)
