"""常驻代发：盯着工单队列，有单就等用户停手、切到微信、处理一张、切回原应用。

工单在用户停手之前一直留在队列里（只窥视、不领取），所以用户一直在用电脑时不会
领了单又被迫放弃。领取后的每一步仍由 Sender 做完整的安全核对。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from src.rpa.idle_gate import IdleGate
from src.rpa.ticket import FinalStatus, TicketQueue
from src.rpa.vision import DesktopBlocked

log = logging.getLogger(__name__)


def run_forever(
    queue: TicketQueue,
    execute: Callable[[dict[str, Any]], FinalStatus],
    gate: IdleGate,
    *,
    activate: Callable[[], Any],
    restore: Callable[[Any], None],
    should_stop: Callable[[], bool] = lambda: False,
    on_result: Callable[[dict[str, Any]], None] = lambda ticket: None,
    poll: float = 1.0,
    pace: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """循环到 should_stop() 为真。单张工单的异常只记录，不让常驻进程退出。"""
    queue.recover()
    log.info("常驻代发已启动，等待工单……")
    waiting = False
    while not should_stop():
        if not queue.has_queued():
            waiting = False
            sleep(poll)
            continue
        if not gate.is_idle():
            if not waiting:
                log.info("有待发工单，等键鼠空闲后开始……")
                waiting = True
            sleep(0.2)
            continue
        waiting = False
        try:
            previous = activate()
        except DesktopBlocked as exc:
            # 微信没开或切不到前台：工单留在队列，稍后再试。
            log.warning("暂不代发：%s", exc)
            sleep(max(poll, 10.0))
            continue
        try:
            ticket = queue.run_one(execute)
        except Exception:
            log.exception("代发出错，工单已按未确认处理")
            ticket = None
        finally:
            restore(previous)
        if ticket is not None:
            log.info("工单 %s  %s", ticket["ticket_id"], ticket["status"])
            on_result(ticket)
            sleep(pace)  # 两条之间留出人的节奏，不连发
