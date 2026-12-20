"""macOS adapter: open a WeChat conversation by search, verify it and act in a calibrated window."""

import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops

from src.rpa.search import BoxReader, pick_result, recognize_boxes
from src.rpa.vision import (
    DesktopBlocked, Recognizer, blank_editor, green_button, placeholder_only, read_exact, read_title, recognize,
    title_margins,
)

Rect = tuple[int, int, int, int]
Point = tuple[float, float]
Checkpoint = Callable[..., None]


TITLE_LEFT_SLACK = 10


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
        # 标题文字紧贴聊天栏左缘（比输入框边框还靠左），标题区左端可放宽到输入框左侧
        # TITLE_LEFT_SLACK 点以内，仍在同一聊天栏里，否则左侧留白核对放不下。
        for rect, slack in ((self.title, TITLE_LEFT_SLACK), (self.send_button, 0)):
            if rect[0] < self.composer[0] - slack or rect[2] > self.composer[2]:
                raise ValueError("标题与发送按钮必须位于同一聊天正文栏内")

    def fit(self, size: tuple[float, float]) -> "Layout":
        """按窗口边缘把校准区域推算到当前窗口尺寸。

        微信的布局：左侧会话栏宽度不随窗口变，标题贴着聊天栏顶部，输入框是底部一块
        固定高度的区域，发送键钉在右下角。所以左边缘的 x 不动；标题与输入框的右边缘、
        发送键整体跟着窗口右边走；输入框与发送键跟着窗口底边走。推算出的区域照样要
        通过标题识别、绿色发送键与全文核对，对不上就拦截，不会因此点错。
        """
        w, h = (round(v) for v in size)
        if (w, h) == self.window_size:
            return self
        if (w, h) != tuple(size):
            raise DesktopBlocked("微信窗口尺寸不是整点")
        dw, dh = w - self.window_size[0], h - self.window_size[1]
        tl, tt, tr, tb = self.title
        cl, ct, cr, cb = self.composer
        bl, bt, br, bb = self.send_button
        try:
            return Layout((w, h), (tl, tt, tr + dw, tb), (cl, ct + dh, cr + dw, cb + dh),
                          (bl + dw, bt + dh, br + dw, bb + dh))
        except ValueError:
            raise DesktopBlocked("微信窗口太小，放不下标题、输入框和发送键") from None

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


def _dump_debug(debug_dir: Path | None, frame: Image.Image, layout: "Layout") -> None:
    """拦截时把整窗截图与三块核对区域存到本机（tickets/debug，已被 .gitignore 忽略），便于排查。"""
    if debug_dir is None:
        return
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        frame.save(debug_dir / f"{stamp}-window.png")
        for name in ("title", "composer", "send_button"):
            layout.crop(frame, getattr(layout, name)).save(debug_dir / f"{stamp}-{name}.png")
    except Exception:
        pass


MAIN_WINDOW_NAMES = ("微信", "WeChat")


def _main_window(rows, pid: int) -> Window:
    """微信最上层的普通窗口必须是聊天主窗口。

    「搜索聊天记录」、图片查看、独立聊天等窗口也是 layer 0，若排在最前，按聊天主窗口的
    布局去核对和点击就会落在别的窗口上，所以一律拦截，请主人先关掉。窗口名需要屏幕
    录制权限才能读到；读不到也拦截。
    """
    for row in rows:
        if row["kCGWindowOwnerPID"] == pid and row["kCGWindowLayer"] == 0 and row["kCGWindowAlpha"] > 0:
            name = row.get("kCGWindowName")
            if name not in MAIN_WINDOW_NAMES:
                raise DesktopBlocked(
                    f"微信最前面是「{name}」窗口，不是聊天主窗口，请先关掉它" if name
                    else "无法确认最前面的微信窗口是聊天主窗口")
            return _window(row)
    raise DesktopBlocked("没有找到前台微信窗口")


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
    def __init__(self, layout: Layout, db_storage_dir: Path, *, reader: Recognizer = recognize,
                 box_reader: BoxReader = recognize_boxes):
        self.db_storage_dir = db_storage_dir
        self.debug_dir: Path | None = None  # 命令行代发设为 tickets/debug；测试中不落盘
        self.calibration = layout
        self.layout = layout  # 每次读取前台窗口时按其实际尺寸重新推算
        self.reader = reader
        self.box_reader = box_reader

    def _account(self, window):
        from src.rpa.account import require_account

        require_account(window.pid, self.db_storage_dir)

    def _front(self):
        import AppKit
        import Quartz as q

        app = _frontmost_app()
        if app is None or app.bundleIdentifier() != "com.tencent.xinWeChat":
            raise DesktopBlocked("微信没有位于前台")
        rows = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID)
        win = _main_window(rows or (), app.processIdentifier())
        self.layout = self.calibration.fit(win.size)
        return win, rows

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

        _global_click(q, events, still_on_target, checkpoint)

    def open_chat(self, query: str, label: str, expected_title: str, checkpoint: Checkpoint) -> Window:
        """⌘F 搜 query，点结果弹窗里会话分栏中唯一名为 label 的一行，再核对聊天标题。

        当前已是目标聊天就不搜索。永远不按回车（回车执行的是搜一搜联想词）。名字只粘贴
        进搜索框：粘贴后当前聊天的输入框必须仍为空，否则说明搜索框没打开，立刻中止。
        """
        import Quartz as q

        window, _ = self._front()
        self._account(window)
        try:
            self._frame(window, expected_title, checkpoint)
            return window
        except DesktopBlocked:
            pass
        self._require_empty(self._capture(window), allow_caret=True)
        private = _event_source(q)
        existing = {row["kCGWindowNumber"] for row in _owned_rows(q, window.pid)}
        opened = False
        try:
            self._guard(window, self.layout.title, checkpoint)
            _post_keys(q, window, _key_events(window, private, 3, "f", command=True))
            opened = True
            time.sleep(0.5)
            with _clipboard(query) as clipboard_unchanged:
                self._guard(window, self.layout.title, checkpoint)
                if not clipboard_unchanged():
                    raise DesktopBlocked("搜索前剪贴板已变化")
                _post_keys(q, window, _paste_events(window, private))
                popup, layer = self._wait_popup(q, window, existing, checkpoint)
            self._require_empty(self._capture(window), allow_caret=True)
            shot = self._capture(popup)
            scale = shot.width / popup.size[0]
            x0, y0, x1, y1 = pick_result(self.box_reader(shot), label)
            point = (popup.origin[0] + (x0 + x1) / 2 / scale, popup.origin[1] + (y0 + y1) / 2 / scale)

            def still_on_result():
                front, _ = self._front()
                if front != window:
                    raise DesktopBlocked("微信前台窗口已改变")
                _hit_popup(_screen_rows(q), point, popup, layer)

            self._account(window)
            checkpoint()
            still_on_result()
            _global_click(q, _click_events(point, private), still_on_result, checkpoint)
            opened = False  # 点中结果后弹窗自行关闭
        finally:
            if opened:
                _post_keys(q, window, _key_events(window, private, 53, "\x1b"))  # Esc 收起搜索
        time.sleep(0.8)
        window, _ = self._front()
        self._frame(window, expected_title, checkpoint)
        return window

    def _wait_popup(self, q, window, existing, checkpoint):
        """粘贴后新出现、层级高于普通窗口、落在主窗口内的微信窗口就是结果弹窗。"""
        wx, wy = window.origin
        ww, wh = window.size
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            time.sleep(0.1)
            found = []
            for row in _owned_rows(q, window.pid):
                if row["kCGWindowNumber"] in existing or row.get("kCGWindowLayer", 0) <= 0:
                    continue
                win = _window(row)
                x, y = win.origin
                if wx <= x and wy <= y and x + win.size[0] <= wx + ww and y + win.size[1] <= wy + wh:
                    found.append((win, row["kCGWindowLayer"]))
            if found:
                number = max(found, key=lambda item: item[0].size[0] * item[0].size[1])[0].number
                return self._settled_popup(q, window, number, checkpoint)
        raise DesktopBlocked("没有等到搜索结果弹窗")

    def _settled_popup(self, q, window, number, checkpoint):
        """结果分批加载，弹窗会长高：连续两次读到相同位置和大小才算稳定。"""
        previous = None
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            time.sleep(0.4)
            checkpoint()
            rows = [r for r in _owned_rows(q, window.pid) if r["kCGWindowNumber"] == number]
            if not rows:
                raise DesktopBlocked("搜索结果弹窗已关闭")
            current = (_window(rows[0]), rows[0].get("kCGWindowLayer", 0))
            if current == previous:
                return current
            previous = current
        raise DesktopBlocked("搜索结果弹窗一直在变化")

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
        problem = None
        if not (blank_editor(editor, caret) or placeholder_only(editor, caret, self.reader)):
            problem = "输入框里已有文字（可能是没发出的草稿）"
        elif green_button(button):
            problem = "发送键是绿色的，输入框里可能有草稿"
        else:
            try:
                if not read_exact(button, "发送", self.reader):
                    problem = "发送键位置上没认出「发送」二字"
            except DesktopBlocked:
                problem = "发送键位置上没认出「发送」二字"
        if problem:
            _dump_debug(self.debug_dir, frame, self.layout)
            raise DesktopBlocked(problem)

    def send(self, window, expected_title, content, checkpoint, before_click) -> None:
        frame = self._frame(window, expected_title, checkpoint)
        self._check_draft(frame, content)
        # 粘贴后输入框保有焦点，光标在草稿末尾闪烁。
        self._click(window, self.layout.send_button, frame, checkpoint, before_click, allow_caret=True)


WECHAT_BUNDLE = "com.tencent.xinWeChat"


def _frontmost_app():
    """当前前台应用。NSWorkspace 靠主线程 run loop 上的通知刷新这个值；常驻进程不跑
    run loop 就会一直读到启动时的旧值，所以每次读之前先处理积压的通知。"""
    import AppKit
    import Foundation

    Foundation.NSRunLoop.currentRunLoop().runUntilDate_(
        Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.02))
    return AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()


def _open_bundle(bundle: str) -> None:
    """经 LaunchServices 前置应用（同点程序坞图标）。新版 macOS 会忽略后台进程的
    activateWithOptions_ 请求，open 不受此限，也不需要额外权限。"""
    import subprocess

    subprocess.run(["/usr/bin/open", "-b", bundle], check=False, timeout=10,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def activate_wechat(timeout: float = 3.0):
    """把微信切到前台（不产生键鼠事件），返回原先在前台的其他应用，供事后切回。"""
    import AppKit

    previous = _frontmost_app()
    if previous is not None and previous.bundleIdentifier() == WECHAT_BUNDLE:
        return None
    if not AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(WECHAT_BUNDLE):
        raise DesktopBlocked("微信没有在运行")
    _open_bundle(WECHAT_BUNDLE)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        front = _frontmost_app()
        if front is not None and front.bundleIdentifier() == WECHAT_BUNDLE:
            time.sleep(0.4)  # 等窗口完成前置
            return previous
        time.sleep(0.05)
    raise DesktopBlocked("无法把微信切到前台")


def restore_front(previous) -> None:
    """代发结束后切回原来的应用；用户已自己切走时不动。"""
    import AppKit

    if previous is None or previous.isTerminated() or previous.bundleIdentifier() is None:
        return
    front = _frontmost_app()
    if front is not None and front.bundleIdentifier() == WECHAT_BUNDLE:
        _open_bundle(previous.bundleIdentifier())


def _global_click(q, events, before_press, checkpoint) -> None:
    home = q.CGEventGetLocation(q.CGEventCreate(None))
    try:
        _post_click(events, before_press)
    finally:
        # 全局点击会真的移动光标；点完放回原处。
        q.CGWarpMouseCursorPosition(home)
        q.CGAssociateMouseAndMouseCursorPosition(True)
    # 等系统把本次点击与光标归位产生的事件计完，再按「一次自身点击」记账。
    time.sleep(0.2)
    checkpoint(own_click=True)


def _screen_rows(q):
    return q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID) or ()


def _owned_rows(q, pid):
    return [row for row in _screen_rows(q) if row["kCGWindowOwnerPID"] == pid]


def _hit_popup(rows, point: Point, popup: Window, layer: int) -> None:
    """该点最上层（忽略更高的系统层与透明层）必须就是结果弹窗。"""
    for row in rows:
        if row["kCGWindowAlpha"] == 0 or not 0 <= row.get("kCGWindowLayer", 0) <= layer:
            continue
        win = _window(row)
        x, y = win.origin
        if x <= point[0] < x + win.size[0] and y <= point[1] < y + win.size[1]:
            if win == popup:
                return
            break
    raise DesktopBlocked("搜索结果被遮挡或弹窗已变化")


def _key_events(window: Window, source, code: int, char: str, *, command: bool = False):
    import AppKit as a
    import Quartz as q

    flags = a.NSEventModifierFlagCommand if command else 0
    events = []
    for kind in (a.NSEventTypeKeyDown, a.NSEventTypeKeyUp):
        raw = a.NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            kind, (0, 0), flags, time.monotonic(), window.number, None, char, char, False, code,
        )
        event = q.CGEventCreateCopy(raw.CGEvent())
        q.CGEventSetSource(event, source)
        if a.NSEvent.eventWithCGEvent_(event).windowNumber() != window.number:
            raise DesktopBlocked("按键事件无法绑定到指定窗口")
        events.append(event)
    return events


def _post_keys(q, window: Window, events) -> None:
    for event in events:
        q.CGEventPostToPid(window.pid, event)
        time.sleep(0.03)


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
    return _key_events(window, source, 9, "v", command=True)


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
