"""以 macOS 硬件输入为准。每次取单后重新等待空闲，再把检查函数传给每个界面动作。"""

import math
import time
from collections.abc import Callable
from typing import Protocol


class UserIntervened(RuntimeError):
    """工单执行期间出现了新的硬件输入。"""


class InputSource(Protocol):
    def seconds_idle(self) -> float: ...

    def motion_counts(self) -> tuple[int, ...]: ...


class QuartzInput:
    def __init__(self) -> None:
        import Quartz

        self._quartz = Quartz
        self._hid = Quartz.kCGEventSourceStateHIDSystemState
        self._motion_types = (
            Quartz.kCGEventMouseMoved,
            Quartz.kCGEventLeftMouseDragged,
            Quartz.kCGEventRightMouseDragged,
            Quartz.kCGEventOtherMouseDragged,
        )

    def seconds_idle(self) -> float:
        return self._quartz.CGEventSourceSecondsSinceLastEventType(
            self._hid, self._quartz.kCGAnyInputEventType
        )

    def motion_counts(self) -> tuple[int, ...]:
        return tuple(
            self._quartz.CGEventSourceCounterForEventType(self._hid, event_type)
            for event_type in self._motion_types
        )


class IdleGate:
    def __init__(
        self,
        idle_seconds: float = 5.0,
        poll_interval: float = 0.1,
        *,
        source: InputSource | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not all(math.isfinite(n) and n > 0 for n in (idle_seconds, poll_interval)):
            raise ValueError("空闲时长和轮询间隔都必须是有限正数")
        self._threshold = idle_seconds
        self._interval = poll_interval
        self._source = source if source is not None else QuartzInput()
        self._clock = monotonic
        self._sleep = sleep

    def _idle(self) -> float:
        seconds = self._source.seconds_idle()
        if not math.isfinite(seconds) or seconds < 0:
            raise RuntimeError("无法读取有效的 HID 空闲时长")
        return seconds

    def wait(self) -> Callable[[], None]:
        """等待连续空闲，返回绑定此轮基线的检查函数。发现干预后本轮不得继续。"""
        while True:
            # 先记基线，后读空闲时长；交接瞬间的移动也会落在其中一道检查里。
            started = self._clock()
            motion = self._source.motion_counts()
            idle = self._idle()
            if idle >= self._threshold:
                break
            self._sleep(min(self._interval, self._threshold - idle))

        def checkpoint() -> None:
            # 一旦用户动过键鼠，系统的空闲时长就只能小于或等于本轮经过的时间。
            # 移动和拖动另核对累计事件数，即便慢速 OCR 结束时鼠标已回原位也会中止。
            idle = self._idle()
            if idle <= self._clock() - started or self._source.motion_counts() != motion:
                raise UserIntervened("检测到用户键鼠输入，中止本次代发")

        return checkpoint
