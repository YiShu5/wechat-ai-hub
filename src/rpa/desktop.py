"""macOS adapter for a manually selected WeChat conversation and calibrated window."""

import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops

from src.rpa.vision import (
    DesktopBlocked, Recognizer, blank_editor, green_button, placeholder_only, read_exact, read_title, recognize,
    title_margins,
)

Rect = tuple[int, int, int, int]
Point = tuple[float, float]
Checkpoint = Callable[..., None]


@dataclass(frozen=True)
class Layout:
    """All rectangles are (left, top, right, bottom) in window-local logical points."""

    window_size: tuple[int, int]
    title: Rect
    composer: Rect
    send_button: Rect

    def __post_init__(self):
        for field, length in (("window_size", 2), ("title", 4), ("composer", 4), ("send_button", 4)):
            points = tuple(getattr(self, field))
            if len(points) != length or any(type(v) is not int for v in points):
                raise ValueError("窗口尺寸与区域必须使用整点坐标")
            object.__setattr__(self, field, points)
        w, h = self.window_size
        for l, t, r, b in (self.title, self.composer, self.send_button):
            if not (0 <= l < r <= w and 0 <= t < b <= h):
                raise ValueError("校准区域必须在窗口内")
        if self.title[3] > self.composer[1] or self.composer[3] > self.send_button[1]:
            raise ValueError("标题、正文输入区和发送按钮必须自上而下分开")
        for rect in (self.title, self.send_button):
            if rect[0] < self.composer[0] or rect[2] > self.composer[2]:
                raise ValueError("标题与发送按钮必须位于同一聊天正文栏内")

    def crop(self, frame: Image.Image, rect: Rect) -> Image.Image:
        sx = frame.width / self.window_size[0]
        sy = frame.height / self.window_size[1]
        if not (sx >= 1 and abs(sx - sy) < 0.01):
            raise DesktopBlocked("截图比例与校准窗口不符")
        l, t, r, b = rect
        return frame.crop((round(l * sx), round(t * sy), round(r * sx), round(b * sy)))


@dataclass(frozen=True)
class Window:
    pid: int
    number: int
    origin: Point
    size: tuple[float, float]

    def center(self, rect: Rect) -> Point:
        return self.origin[0] + (rect[0] + rect[2]) / 2, self.origin[1] + (rect[1] + rect[3]) / 2


def _window(row) -> Window:
    bounds = row["kCGWindowBounds"]
    return Window(int(row["kCGWindowOwnerPID"]), int(row["kCGWindowNumber"]),
                  (bounds["X"], bounds["Y"]), (bounds["Width"], bounds["Height"]))


def _hit(rows, point: Point, expected: Window) -> None:
    """CGWindowList orders windows front-to-back, including panels of the same app."""
    for row in rows:
        if row["kCGWindowAlpha"] == 0:
            continue
        # 只认普通应用窗口（layer 0）。Dock 背景、菜单栏、桌面小组件、Stage Manager
        # 背景这类系统层会以满屏窗口“盖住”所有坐标，但并不真正拦截对 app 的点击；
        # 不跳过它们，命中测试就会被这些幽灵层永久误判为“遮挡”。
        if row.get("kCGWindowLayer", 0) != 0:
            continue
        win = _window(row)
        x, y = win.origin
        if x <= point[0] < x + win.size[0] and y <= point[1] < y + win.size[1]:
            if win == expected:
                return
            break
    raise DesktopBlocked("点击坐标被遮挡或窗口号已改变")


def _await_capture(start):
    done = threading.Event()
    response = []

    def complete(value, error):
        response.extend((value, error))
        done.set()

    start(complete)
    if not done.wait(5) or response[1] or response[0] is None:
        raise DesktopBlocked("无法取得微信窗口截图，请检查屏幕录制权限")
    return response[0]


class MacDesktop:
    def __init__(self, layout: Layout, db_storage_dir: Path, *, reader: Recognizer = recognize):
        self.db_storage_dir = db_storage_dir
        self.layout = layout
        self.reader = reader

    def _account(self, window):
        from src.rpa.account import require_account

        require_account(window.pid, self.db_storage_dir)

    def _front(self):
        import AppKit
        import Quartz as q

        app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None or app.bundleIdentifier() != "com.tencent.xinWeChat":
            raise DesktopBlocked("微信没有位于前台")
        rows = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID)
        for row in rows or ():
            if (row["kCGWindowOwnerPID"] == app.processIdentifier()
                    and row["kCGWindowLayer"] == 0 and row["kCGWindowAlpha"] > 0):
                win = _window(row)
                if win.size != self.layout.window_size:
                    raise DesktopBlocked("微信窗口尺寸与校准记录不符")
                return win, rows
        raise DesktopBlocked("没有找到前台微信窗口")

    def _guard(self, window: Window, rect: Rect, checkpoint: Checkpoint):
        front, rows = self._front()
        if front != window:
            raise DesktopBlocked("微信前台窗口已改变")
        _hit(rows, window.center(rect), window)
        checkpoint()

    def _capture(self, win: Window) -> Image.Image:
        import AppKit
        import Quartz
        import ScreenCaptureKit as sc

        if not Quartz.CGPreflightScreenCaptureAccess():
            raise DesktopBlocked("缺少屏幕录制权限")
        content = _await_capture(lambda cb: sc.SCShareableContent
                                 .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                                     True, True, cb))
        target = next((w for w in content.windows() if w.windowID() == win.number
                       and w.owningApplication().processID() == win.pid), None)
        if target is None:
            raise DesktopBlocked("截图时微信窗口已消失")
        filt = sc.SCContentFilter.alloc().initWithDesktopIndependentWindow_(target)
        scale = filt.pointPixelScale()
        cfg = sc.SCStreamConfiguration.alloc().init()
        cfg.setWidth_(round(win.size[0] * scale))
        cfg.setHeight_(round(win.size[1] * scale))
        cfg.setIgnoreShadowsSingleWindow_(True)
        cfg.setShowsCursor_(False)
        image = _await_capture(lambda cb: sc.SCScreenshotManager
                               .captureImageWithFilter_configuration_completionHandler_(filt, cfg, cb))
        rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
        data = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, AppKit.NSDictionary.dictionary())
        return Image.open(BytesIO(bytes(data))).convert("RGB")

    def _frame(self, win, expected, checkpoint):
        self._guard(win, self.layout.title, checkpoint)
        frame = self._capture(win)
        title = self.layout.crop(frame, self.layout.title)
        if not title_margins(title) or not read_title(title, expected, self.reader):
            raise DesktopBlocked("聊天标题与白名单不完全相同")
        self._guard(win, self.layout.title, checkpoint)
        return frame

    def begin(self, expected_title: str, checkpoint: Checkpoint) -> Window:
        window, _ = self._front()
        self._account(window)
        self._frame(window, expected_title, checkpoint)
        return window

    def _check_draft(self, frame, content):
        button = self.layout.crop(frame, self.layout.send_button)
        if not green_button(button) or not read_exact(button, "发送", self.reader):
            raise DesktopBlocked("未找到绿色发送按钮")
        editor = self.layout.crop(frame, self.layout.composer)
        if not read_exact(editor, content, self.reader, scales=(1, 2)):
            raise DesktopBlocked("输入框可见全文与工单不一致")

    def inspect_draft(self, window, expected_title, content, checkpoint) -> None:
        frame = self._frame(window, expected_title, checkpoint)
        self._check_draft(frame, content)
        self._guard(window, self.layout.send_button, checkpoint)

    def _unchanged(self, window, frame, checkpoint, *, allow_caret=False):
        """Pin the visual evidence across OCR latency.

        Title and button must match pixel for pixel. Once the composer has focus its caret
        blinks, so with allow_caret the composer may differ only inside one caret-wide column.
        """
        latest = self._capture(window)
        for rect in (self.layout.title, self.layout.send_button):
            if self.layout.crop(latest, rect) != self.layout.crop(frame, rect):
                raise DesktopBlocked("核对期间标题、输入框或按钮发生变化")
        caret = round(2 * frame.width / self.layout.window_size[0]) if allow_caret else 0
        changed = ImageChops.difference(
            self.layout.crop(latest, self.layout.composer).convert("RGB"),
            self.layout.crop(frame, self.layout.composer).convert("RGB"),
        ).getbbox()
        if changed is not None and changed[2] - changed[0] > caret:
            raise DesktopBlocked("核对期间标题、输入框或按钮发生变化")
        checkpoint()

    def _click(self, window, rect, frame, checkpoint, before_click, *, allow_caret=False):
        import Quartz as q

        private = _event_source(q)
        point = window.center(rect)
        events = _click_events(point, private)
        self._account(window)
        self._unchanged(window, frame, checkpoint, allow_caret=allow_caret)
        self._guard(window, rect, checkpoint)

        def still_on_target():
            # 指针移过去后、按下之前再做一次命中测试：最上层仍是这个微信窗口才按。
            front, rows = self._front()
            if front != window:
                raise DesktopBlocked("微信前台窗口已改变")
            _hit(rows, point, window)
            before_click()  # 自此无法证明没有按下

        home = q.CGEventGetLocation(q.CGEventCreate(None))
        try:
            _post_click(events, still_on_target)
        finally:
            # 全局点击会真的移动光标；点完放回原处。
            q.CGWarpMouseCursorPosition(home)
            q.CGAssociateMouseAndMouseCursorPosition(True)
        # 等系统把本次点击与光标归位产生的事件计完，再按「一次自身点击」核对并换基线；
        # 否则迟到的计数会落进下一次普通复查，被误判成真人输入。
        time.sleep(0.2)
        checkpoint(own_click=True)

    def prepare(self, window, expected_title, content, checkpoint) -> None:
        import Quartz as q

        frame = self._frame(window, expected_title, checkpoint)
        # 输入框可能已带着焦点（上一次点过），空输入框里那根闪烁光标不算草稿。
        self._require_empty(frame, allow_caret=True)
        self._click(window, self.layout.composer, frame, checkpoint, lambda: None, allow_caret=True)
        frame = self._frame(window, expected_title, checkpoint)
        self._require_empty(frame, allow_caret=True)
        private = _event_source(q)
        # A single Cmd+V inserts multiline text without ever synthesizing Return.
        events = _paste_events(window, private)
        self._account(window)
        self._guard(window, self.layout.composer, checkpoint)
        with _clipboard(content) as clipboard_unchanged:
            self._unchanged(window, frame, checkpoint, allow_caret=True)
            self._guard(window, self.layout.composer, checkpoint)
            if not clipboard_unchanged():
                raise DesktopBlocked("粘贴前剪贴板已变化")
            for event in events:
                q.CGEventPostToPid(window.pid, event)
            # Wait for WeChat to consume the paste before restoring the clipboard.
            deadline = time.monotonic() + 3.0
            while True:
                self._guard(window, self.layout.composer, checkpoint)
                frame = self._capture(window)
                if green_button(self.layout.crop(frame, self.layout.send_button)):
                    break
                if time.monotonic() >= deadline:
                    raise DesktopBlocked("微信输入框没有收到草稿")
                time.sleep(0.05)
        self.inspect_draft(window, expected_title, content, checkpoint)

    def _require_empty(self, frame, *, allow_caret=False):
        editor = self.layout.crop(frame, self.layout.composer)
        scale = frame.width / self.layout.window_size[0]
        button = self.layout.crop(frame, self.layout.send_button)
        caret = round(2 * scale) if allow_caret else 0
        empty = blank_editor(editor, caret) or placeholder_only(editor, caret, self.reader)
        if not empty or green_button(button) or not read_exact(button, "发送", self.reader):
            raise DesktopBlocked("输入框已有草稿或发送控件无法确认")

    def send(self, window, expected_title, content, checkpoint, before_click) -> None:
        frame = self._frame(window, expected_title, checkpoint)
        self._check_draft(frame, content)
        # 粘贴后输入框保有焦点，光标在草稿末尾闪烁。
        self._click(window, self.layout.send_button, frame, checkpoint, before_click, allow_caret=True)


def _click_events(point: Point, source):
    """Move, press and release at one global point, like a person's click.

    WeChat 4.x (Qt) ignores clicks synthesized from NSEvent and posted to its pid: the
    pointer must really arrive first, with system-assigned timestamps.
    """
    import Quartz as q

    where = q.CGPointMake(*point)
    events = []
    for kind in (q.kCGEventMouseMoved, q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp):
        event = q.CGEventCreateMouseEvent(source, kind, where, q.kCGMouseButtonLeft)
        if event is None:
            raise DesktopBlocked("无法创建点击事件")
        q.CGEventSetIntegerValueField(event, q.kCGMouseEventClickState, 1)
        events.append(event)
    return events


def _post_click(events, before_press) -> None:
    """Post globally with human pauses. before_press re-checks the target after the move."""
    import Quartz as q

    move, down, up = events
    q.CGEventPost(q.kCGHIDEventTap, move)
    time.sleep(0.1)
    before_press()
    q.CGEventPost(q.kCGHIDEventTap, down)
    time.sleep(0.08)
    q.CGEventPost(q.kCGHIDEventTap, up)
    time.sleep(0.05)


def _paste_events(window: Window, source):
    import AppKit as a
    import Quartz as q

    events = []
    for kind in (a.NSEventTypeKeyDown, a.NSEventTypeKeyUp):
        raw = a.NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            kind, (0, 0), a.NSEventModifierFlagCommand, time.monotonic(), window.number,
            None, "v", "v", False, 9,
        )
        event = q.CGEventCreateCopy(raw.CGEvent())
        q.CGEventSetSource(event, source)
        if a.NSEvent.eventWithCGEvent_(event).windowNumber() != window.number:
            raise DesktopBlocked("粘贴事件无法绑定到指定窗口")
        events.append(event)
    return events


def _event_source(q):
    if not q.CGPreflightPostEventAccess():
        raise DesktopBlocked("缺少辅助功能输入权限")
    source = q.CGEventSourceCreate(q.kCGEventSourceStatePrivate)
    if source is None:
        raise DesktopBlocked("无法创建独立键鼠事件源")
    return source


@contextmanager
def _clipboard(text: str):
    """Restore all pasteboard types unless someone has published a newer clipboard."""
    import AppKit

    board = AppKit.NSPasteboard.generalPasteboard()
    initial = board.changeCount()
    previous = []
    for item in board.pasteboardItems() or ():
        saved = AppKit.NSPasteboardItem.alloc().init()
        for kind in item.types():
            data = item.dataForType_(kind)
            if data is None or not saved.setData_forType_(data, kind):
                raise DesktopBlocked("无法完整保留当前剪贴板")
        previous.append(saved)
    if board.changeCount() != initial:
        raise DesktopBlocked("剪贴板正在被使用")
    installed = board.clearContents()
    published = False

    def still_ours():
        if board.changeCount() != installed:
            return False
        if published:
            return board.stringForType_(AppKit.NSPasteboardTypeString) == text
        return not board.types()

    try:
        if not still_ours() or not board.setString_forType_(text, AppKit.NSPasteboardTypeString):
            raise DesktopBlocked("无法装入待粘贴正文")
        published = True
        yield still_ours
    finally:
        if still_ours():
            board.clearContents()
            if previous and not board.writeObjects_(previous):
                raise DesktopBlocked("无法恢复剪贴板")
