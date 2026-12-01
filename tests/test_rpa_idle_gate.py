import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from src.rpa.idle_gate import IdleGate, QuartzInput, UserIntervened


class SimulatedHID:
    def __init__(self) -> None:
        self.now = 20.0
        self.last_input = 0.0
        self.moves = 0

    def advance(self, duration: float) -> None:
        self.now += duration

    def seconds_idle(self) -> float:
        return self.now - self.last_input

    def motion_counts(self) -> tuple[int, ...]:
        return (self.moves,)

    def gate(self, **options) -> IdleGate:
        return IdleGate(
            source=self, monotonic=lambda: self.now,
            sleep=options.pop("sleep", self.advance), **options
        )


class IdleGateTests(unittest.TestCase):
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
        hid.moves += 2  # 终点与起点相同。独立验证事件计数这条判据。
        hid.advance(30)
        with self.assertRaises(UserIntervened):
            check()

    def test_keyboard_during_operation_aborts_even_after_another_quiet_period(self):
        hid = SimulatedHID()
        check = hid.gate().wait()
        hid.advance(0.1)
        hid.last_input = hid.now
        hid.advance(30)
        with self.assertRaises(UserIntervened):
            check()
        # 下一张工单重新等待，独立取基线。
        hid.gate().wait()()

    def test_motion_at_handoff_is_caught_at_first_checkpoint(self):
        hid = SimulatedHID()
        original = hid.seconds_idle

        def move_right_after_sample():
            idle = original()
            hid.moves += 1
            hid.last_input = hid.now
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
                with self.assertRaises(RuntimeError):
                    check()

    def test_native_probes_use_hardware_table_and_all_drag_types(self):
        quartz = SimpleNamespace(
            kCGEventSourceStateHIDSystemState=1, kCGAnyInputEventType=0xFFFFFFFF,
            kCGEventMouseMoved=5, kCGEventLeftMouseDragged=6,
            kCGEventRightMouseDragged=7, kCGEventOtherMouseDragged=27,
            CGEventSourceSecondsSinceLastEventType=Mock(return_value=8.25),
            CGEventSourceCounterForEventType=Mock(side_effect=[2, 0, 4, 0]),
        )
        with patch.dict("sys.modules", {"Quartz": quartz}):
            source = QuartzInput()
        self.assertEqual(source.seconds_idle(), 8.25)
        self.assertEqual(source.motion_counts(), (2, 0, 4, 0))
        quartz.CGEventSourceSecondsSinceLastEventType.assert_called_once_with(1, 0xFFFFFFFF)
        self.assertEqual(
            quartz.CGEventSourceCounterForEventType.call_args_list,
            [call(1, n) for n in (5, 6, 7, 27)],
        )
