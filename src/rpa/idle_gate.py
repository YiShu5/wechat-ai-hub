"""以 macOS 硬件输入为准。每次取单后重新等待空闲，再把检查函数传给每个界面动作。"""

import logging
import math
import time
from collections.abc import Callable
from typing import Protocol


log = logging.getLogger(__name__)


class UserIntervened(RuntimeError):
    """工单执行期间出现了新的硬件输入。"""


class InputSource(Protocol):
    def seconds_idle(self) -> float: ...

    def input_counts(self) -> tuple[int, ...]: ...

    def own_click_allowance(self) -> tuple[tuple[int, int], ...]: ...


class QuartzInput:
    def __init__(self) -> None:
        import Quartz

        self._quartz = Quartz
        self._hid = Quartz.kCGEventSourceStateHIDSystemState
        # 每一类真人可产生的输入都单独计数。实测（macOS 27）：经 CGEventPostToPid
        # 投递的 ⌘V 不改变这些计数器；本程序的全局点击（独立事件源的移动→按下→
        # 松开）只让「移动」加一，按下/松开不计数，但会清零 HID 空闲时长。所以执行
        # 期间只按计数器判断，并在每次自身点击后只放行这一下点击的增量。
        self._input_types = (
            Quartz.kCGEventMouseMoved,
            Quartz.kCGEventLeftMouseDragged,
            Quartz.kCGEventRightMouseDragged,
            Quartz.kCGEventOtherMouseDragged,
            Quartz.kCGEventLeftMouseDown,
            Quartz.kCGEventLeftMouseUp,
            Quartz.kCGEventRightMouseDown,
            Quartz.kCGEventRightMouseUp,
            Quartz.kCGEventOtherMouseDown,
            Quartz.kCGEventOtherMouseUp,
            Quartz.kCGEventScrollWheel,
            Quartz.kCGEventKeyDown,
            Quartz.kCGEventKeyUp,
            Quartz.kCGEventFlagsChanged,
        )

    def seconds_idle(self) -> float:
        return self._quartz.CGEventSourceSecondsSinceLastEventType(
            self._hid, self._quartz.kCGAnyInputEventType
        )

    def input_counts(self) -> tuple[int, ...]:
        return tuple(
            self._quartz.CGEventSourceCounterForEventType(self._hid, event_type)
            for event_type in self._input_types
        )

    input_names = ("移动", "左拖", "右拖", "其他拖", "左键按下", "左键松开", "右键按下", "右键松开",
                   "其他键按下", "其他键松开", "滚轮", "按键按下", "按键松开", "修饰键")

    def own_click_allowance(self) -> tuple[tuple[int, int], ...]:
        """一次自身左键点击允许造成的计数增量 (最少, 最多)，与 input_counts 一一对应。"""
        # 实测按下/松开可能晚于核对才计入，所以按上限记账（下限不作要求）。
        allowed = {
            self._quartz.kCGEventMouseMoved: (0, 2),
            self._quartz.kCGEventLeftMouseDown: (0, 1),
            self._quartz.kCGEventLeftMouseUp: (0, 1),
        }
        return tuple(allowed.get(t, (0, 0)) for t in self._input_types)


class IdleGate:
    def __init__(
        self,
        idle_seconds: float = 5.0,
        poll_interval: float = 0.1,
        *,
        max_wait: float = 60.0,
        source: InputSource | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not all(math.isfinite(n) and n > 0 for n in (idle_seconds, poll_interval, max_wait)):
            raise ValueError("空闲时长、轮询间隔和最长等待都必须是有限正数")
        self._max_wait = max_wait
        self._threshold = idle_seconds
        self._interval = poll_interval
        self._source = source if source is not None else QuartzInput()
        self._sleep = sleep

    def _idle(self) -> float:
        seconds = self._source.seconds_idle()
        if not math.isfinite(seconds) or seconds < 0:
            raise RuntimeError("无法读取有效的 HID 空闲时长")
        return seconds

    def is_idle(self) -> bool:
        """键鼠是否已连续空闲够久。常驻执行器在领取工单前用它等待，不占用工单。"""
        return self._idle() >= self._threshold

    def wait(self) -> Callable[..., None]:
        """等待连续空闲，返回绑定此轮基线的检查函数。发现干预后本轮不得继续。

        checkpoint() 要求计数与基线完全一致；checkpoint(own_click=True) 在本程序刚
        完成一次全局点击后调用：增量必须恰好落在一次自身点击的范围内，随后以当前
        计数为新基线。点击期间真人的移动、点击或按键都会让增量越界而中止。
        """
        waited = 0.0
        while True:
            # 先记计数基线，后读空闲时长；交接瞬间的输入会让第一道检查不一致。
            baseline = self._source.input_counts()
            idle = self._idle()
            if idle >= self._threshold:
                break
            if waited == 0:
                log.info("等待键鼠连续空闲 %g 秒后开始代发……", self._threshold)
            if waited >= self._max_wait:
                # 不无限期等下去：一直有人在用电脑，这张工单就让出来，免得之后突然自己动。
                raise UserIntervened(f"等待 {self._max_wait:g} 秒仍未空闲，放弃本次代发")
            step = min(self._interval, self._threshold - idle)
            self._sleep(step)
            waited += step

        clicks = 0

        def checkpoint(*, own_click: bool = False) -> None:
            # 不看空闲时长：本程序自己的点击也会把它清零。累计计数器只随键鼠事件
            # 变化，鼠标移出又移回、按一下键再停很久，都会留下计数差。
            # 自身点击按「记账」放行：系统可能晚些才把按下/松开计进去，所以每次都
            # 比对本轮起点以来的总增量，只要不超过已完成自身点击的累计额度即可。
            nonlocal clicks
            if own_click:
                clicks += 1
            current = self._source.input_counts()
            deltas = [now - before for now, before in zip(current, baseline)]
            allowance = self._source.own_click_allowance() if clicks else ()
            limits = [high * clicks for _, high in allowance] or [0] * len(deltas)
            if len(limits) != len(deltas) or not all(0 <= d <= lim for d, lim in zip(deltas, limits)):
                names = getattr(self._source, "input_names", ())
                detail = "、".join(
                    f"{names[i] if i < len(names) else i}{d:+d}" for i, d in enumerate(deltas) if d
                ) or "无"
                raise UserIntervened(
                    f"检测到用户键鼠输入，中止本次代发（本轮计数变化：{detail}；自身点击 {clicks} 次）"
                )

        return checkpoint
