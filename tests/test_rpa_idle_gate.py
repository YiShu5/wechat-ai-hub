import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from src.rpa.idle_gate import IdleGate, QuartzInput, UserIntervened


class SimulatedHID:
    def __init__(self) -> None:
        self.now = 20.0
        self.last_input = 0.0
        self.inputs = 0
        self.moves = 0
        self.downs = 0
        self.ups = 0

    def press(self) -> None:
        """真人输入：刷新空闲时长，同时让对应计数器加一。"""
        self.last_input = self.now
        self.inputs += 1

    def advance(self, duration: float) -> None:
        self.now += duration

    def seconds_idle(self) -> float:
        return self.now - self.last_input

    def input_counts(self) -> tuple[int, ...]:
        return (self.inputs, self.moves, self.downs, self.ups)

    def own_click_allowance(self) -> tuple[tuple[int, int], ...]:
        return ((0, 0), (0, 2), (0, 1), (0, 1))

    def own_click(self) -> None:
        """本程序的全局点击（实测）：只有移动计数，并清零空闲时长。"""
        self.last_input = self.now
        self.moves += 1

    def gate(self, **options) -> IdleGate:
        return IdleGate(
            source=self, sleep=options.pop("sleep", self.advance), **options
        )


class IdleGateTests(unittest.TestCase):
    def test_gives_up_when_never_idle(self):
        hid = SimulatedHID()
        hid.press()
        start = hid.now

        def busy(seconds):
            hid.advance(seconds)
            hid.last_input = hid.now  # 一直有人在操作

        with self.assertLogs("src.rpa.idle_gate", "INFO") as logs, \
                self.assertRaisesRegex(UserIntervened, "仍未空闲"):
            hid.gate(sleep=busy, max_wait=10).wait()
        self.assertEqual(len(logs.output), 1)  # 只提示一次
        self.assertGreaterEqual(hid.now - start, 10)

    def test_waits_for_full_quiet_interval_after_last_input(self):
        hid = SimulatedHID()
        hid.last_input = hid.now
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            hid.advance(seconds)
            if len(sleeps) == 2:
                hid.last_input = hid.now

        check = hid.gate(idle_seconds=5, poll_interval=2, sleep=sleep).wait()
        self.assertEqual(sleeps, [2, 2, 2, 2, 1])
        check()
        hid.advance(90)
        check()

    def test_mouse_moved_away_and_back_during_slow_ocr(self):
        hid = SimulatedHID()
        check = hid.gate().wait()
        hid.inputs += 2  # 移出又移回：空闲时长已复原，计数差仍在。
        hid.advance(30)
        with self.assertRaises(UserIntervened):
            check()

    def test_keyboard_during_operation_aborts_even_after_another_quiet_period(self):
        hid = SimulatedHID()
        check = hid.gate().wait()
        hid.advance(0.1)
        hid.press()
        hid.advance(30)
        with self.assertRaises(UserIntervened):
            check()
        # 下一张工单重新等待，独立取基线。
        hid.gate().wait()()

    def test_own_synthetic_click_resets_idle_but_is_not_user_input(self):
        hid = SimulatedHID()
        check = hid.gate().wait()
        hid.advance(3)
        hid.last_input = hid.now  # 合成点击：HID 空闲时长清零，计数器不变（macOS 27 实测）
        hid.advance(0.2)
        check()
        hid.press()
        with self.assertRaises(UserIntervened):
            check()

    def test_own_global_click_is_accepted_once_then_becomes_baseline(self):
        hid = SimulatedHID()
        check = hid.gate().wait()
        hid.own_click()
        with self.assertRaises(UserIntervened):
            check()  # 不声明自身点击时，任何计数变化都算干预
        check = hid.gate().wait()
        hid.own_click()
        check(own_click=True)
        check()  # 点击后的增量已成为新基线
        hid.advance(30)
        check()

    def test_late_counted_press_of_own_click_is_still_accepted(self):
        # 实测：按下/松开会晚于点击后核对才计入，落到之后的普通复查里。
        hid = SimulatedHID()
        check = hid.gate().wait()
        hid.moves += 1
        check(own_click=True)
        hid.downs += 1
        hid.ups += 1
        check()
        check(own_click=True)  # 第二次点击也按累计额度核对
        hid.moves += 2
        hid.downs += 1
        hid.ups += 1
        check()
        hid.downs += 1  # 超出两次点击的额度
        with self.assertRaises(UserIntervened):
            check()

    def test_user_input_during_own_click_is_not_absorbed(self):
        for extra in ("click", "move", "key"):
            with self.subTest(extra=extra):
                hid = SimulatedHID()
                check = hid.gate().wait()
                hid.own_click()
                if extra == "click":
                    # 实测真人点按一次触控板：移动 8、左拖 6、按下/松开各 1。
                    hid.moves += 8
                    hid.downs += 1
                    hid.ups += 1
                elif extra == "move":
                    hid.moves += 5
                else:
                    hid.press()
                with self.assertRaises(UserIntervened):
                    check(own_click=True)
        # 程序点一次，真人又轻点一下：按下总数超过额度。
        hid = SimulatedHID()
        check = hid.gate().wait()
        hid.own_click()
        hid.downs += 2
        with self.assertRaisesRegex(UserIntervened, "中止本次代发"):
            check(own_click=True)

    def test_motion_at_handoff_is_caught_at_first_checkpoint(self):
        hid = SimulatedHID()
        original = hid.seconds_idle

        def move_right_after_sample():
            idle = original()
            hid.press()
            return idle

        with patch.object(hid, "seconds_idle", side_effect=move_right_after_sample):
            check = hid.gate().wait()
        with self.assertRaises(UserIntervened):
            check()

    def test_sensor_and_configuration_errors_keep_gate_closed(self):
        hid = SimulatedHID()
        for invalid in [0, -1, float("inf"), float("nan")]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                hid.gate(idle_seconds=invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                hid.gate(poll_interval=invalid)
        check = hid.gate().wait()
        for invalid in [-1, float("nan"), float("inf")]:
            with patch.object(hid, "seconds_idle", return_value=invalid):
                with self.assertRaises(RuntimeError):
                    hid.gate().wait()
        check()

    def test_native_probes_count_every_human_input_type(self):
        quartz = SimpleNamespace(
            kCGEventSourceStateHIDSystemState=1, kCGAnyInputEventType=0xFFFFFFFF,
            kCGEventMouseMoved=5, kCGEventLeftMouseDragged=6,
            kCGEventRightMouseDragged=7, kCGEventOtherMouseDragged=27,
            kCGEventLeftMouseDown=1, kCGEventLeftMouseUp=2,
            kCGEventRightMouseDown=3, kCGEventRightMouseUp=4,
            kCGEventOtherMouseDown=25, kCGEventOtherMouseUp=26,
            kCGEventScrollWheel=22, kCGEventKeyDown=10, kCGEventKeyUp=11,
            kCGEventFlagsChanged=12,
            CGEventSourceSecondsSinceLastEventType=Mock(return_value=8.25),
            CGEventSourceCounterForEventType=Mock(side_effect=range(14)),
        )
        with patch.dict("sys.modules", {"Quartz": quartz}):
            source = QuartzInput()
        self.assertEqual(source.seconds_idle(), 8.25)
        self.assertEqual(source.input_counts(), tuple(range(14)))
        # 每次自身点击记一笔额度：移动 ≤2、左键按下/松开 ≤1，其余必须为 0。
        self.assertEqual(
            source.own_click_allowance(),
            ((0, 2),) + ((0, 0),) * 3 + ((0, 1), (0, 1)) + ((0, 0),) * 8,
        )
        quartz.CGEventSourceSecondsSinceLastEventType.assert_called_once_with(1, 0xFFFFFFFF)
        self.assertEqual(
            quartz.CGEventSourceCounterForEventType.call_args_list,
            [call(1, n) for n in (5, 6, 7, 27, 1, 2, 3, 4, 25, 26, 22, 10, 11, 12)],
        )
