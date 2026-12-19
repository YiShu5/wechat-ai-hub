"""常驻代发循环：只在有单且用户停手后才切微信、领单；单张出错不退出；每张之间留节奏。"""

import unittest
from unittest.mock import Mock

from src.rpa.idle_gate import IdleGate
from src.rpa.ticket import TicketQueue
from src.rpa.vision import DesktopBlocked
from src.rpa.worker import run_forever


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.queue = Mock(spec=TicketQueue)
        self.gate = Mock(spec=IdleGate)
        self.gate.is_idle.return_value = True
        self.activate = Mock(return_value="前一个应用")
        self.restore = Mock()
        self.sleeps = []
        self.execute = Mock(return_value="delivered")

    def run_loop(self, rounds, **kw):
        ticks = iter(range(rounds))
        return run_forever(
            self.queue, self.execute, self.gate, activate=self.activate, restore=self.restore,
            should_stop=lambda: next(ticks, None) is None, sleep=self.sleeps.append, **kw,
        )

    def test_empty_queue_never_touches_wechat(self):
        self.queue.has_queued.return_value = False
        self.run_loop(3)
        self.queue.recover.assert_called_once()
        self.activate.assert_not_called()
        self.queue.run_one.assert_not_called()
        self.gate.is_idle.assert_not_called()

    def test_waits_for_idle_before_switching_or_claiming(self):
        self.queue.has_queued.return_value = True
        self.gate.is_idle.side_effect = [False, False, True]
        self.queue.run_one.return_value = {"ticket_id": 7, "status": "delivered"}
        results = []
        self.run_loop(3, on_result=results.append, pace=3.0)
        self.assertEqual(self.activate.call_count, 1)
        self.queue.run_one.assert_called_once_with(self.execute)
        self.restore.assert_called_once_with("前一个应用")
        self.assertEqual(results, [{"ticket_id": 7, "status": "delivered"}])
        self.assertEqual(self.sleeps[-1], 3.0)  # 发完留出节奏

    def test_wechat_unavailable_leaves_ticket_queued(self):
        self.queue.has_queued.return_value = True
        self.activate.side_effect = DesktopBlocked("微信没有在运行")
        self.run_loop(2)
        self.queue.run_one.assert_not_called()
        self.restore.assert_not_called()
        self.assertTrue(all(s >= 10 for s in self.sleeps))

    def test_ticket_error_is_logged_and_loop_continues_and_front_restored(self):
        self.queue.has_queued.return_value = True
        self.queue.run_one.side_effect = [RuntimeError("坏了"), {"ticket_id": 8, "status": "blocked"}]
        with self.assertLogs("src.rpa.worker", "INFO"):
            self.run_loop(2)
        self.assertEqual(self.queue.run_one.call_count, 2)
        self.assertEqual(self.restore.call_count, 2)
