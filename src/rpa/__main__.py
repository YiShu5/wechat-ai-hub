"""从本机服务的账号队列领取工单，默认只读演练一张。

真发（--execute）时程序自己 ⌘F 搜收件人打开聊天。默认只发文件传输助手和 --test-session；
加 --any-contact 才对联系人/群聊开放（公众号与系统账号始终拒绝）。
加 --linux 改为操作 Linux 微信容器（测试账号），不需要 --layout，也不占用本机键鼠。
加 --watch 常驻：有工单就等键鼠空闲、切到微信处理、再切回原应用（需同时 --execute）。
"""

import argparse
import json
import logging
import signal
from contextlib import closing
from pathlib import Path

from src.linux_profile import LinuxProfile
from src.reader import WeChatReader
from src.rpa.desktop import Layout, MacDesktop, activate_wechat, restore_front
from src.rpa.idle_gate import IdleGate
from src.rpa.linux import GatewayClient, LinuxDesktop, NoGate
from src.rpa.sender import Sender
from src.rpa.ticket import TicketQueue
from src.rpa.worker import run_forever
from src.server.store import Store

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--layout", type=Path, help="本机微信窗口的逻辑点坐标 JSON")
    target.add_argument("--linux", action="store_true", help="操作 Linux 微信容器，使用 tickets/linux 下的独立数据")
    parser.add_argument("--test-session", action="append", nargs=2, metavar=("WXID", "TITLE"),
                        default=[], help="额外允许的测试会话，可重复指定")
    parser.add_argument("--any-contact", action="store_true",
                        help="允许代发给任意联系人或群聊（仍需名字唯一、标题核对通过）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", help="只核对手动预填的草稿（默认）")
    mode.add_argument("--execute", dest="dry_run", action="store_false", help="对本次工单启用实际输入和点击")
    parser.set_defaults(dry_run=True)
    parser.add_argument("--watch", action="store_true", help="常驻处理队列，直到收到停止信号")
    parser.add_argument("--keys-path", type=Path, help="默认 keys.json；--linux 时为 tickets/linux/keys.json")
    parser.add_argument("--db-storage-dir", type=Path, help="和本地服务相同的账号 db_storage 路径")
    args = parser.parse_args()
    if args.watch and args.dry_run:
        parser.error("--watch 只用于真发，请同时指定 --execute")
    if args.linux and (args.any_contact or args.keys_path or args.db_storage_dir):
        parser.error("--linux 处于测试阶段，只发文件传输助手和 --test-session，且使用固定的数据位置")
    profile = LinuxProfile() if args.linux else None
    tickets_dir = profile.tickets_dir if profile else PROJECT_ROOT / "tickets"
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # 拦截原因另存一份到本机（tickets/ 不进 Git）；日志只含工单号与原因，不含正文。
    tickets_dir.mkdir(parents=True, exist_ok=True)
    log_file = logging.FileHandler(tickets_dir / "rpa.log", encoding="utf-8")
    log_file.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logging.getLogger().addHandler(log_file)
    try:
        if len(dict(args.test_session)) != len(args.test_session):
            raise ValueError("同一个测试会话只能配置一次")
        if profile:
            reader = WeChatReader(db_storage_dir=profile.db_storage_dir(), keys_path=profile.keys_path)
            gate, activate, restore = NoGate(), lambda: None, lambda _: None
            desktop = LinuxDesktop(GatewayClient(profile.base_url, profile.token_path),
                                   profile.db_storage_dir, reader.db_storage_dir)
        else:
            layout = Layout(**json.loads(args.layout.read_text(encoding="utf-8")))
            reader = WeChatReader(db_storage_dir=args.db_storage_dir,
                                  keys_path=args.keys_path or PROJECT_ROOT / "keys.json")
            gate, activate, restore = IdleGate(), activate_wechat, restore_front
            desktop = MacDesktop(layout, reader.db_storage_dir)
            desktop.debug_dir = tickets_dir / "debug"
        reader.load_keys()
        sender = Sender(
            reader, desktop, gate,
            test_sessions=dict(args.test_session), any_contact=args.any_contact,
            dry_run=args.dry_run,
        )
        with closing(Store(Store.account_path(tickets_dir, reader.db_storage_dir))) as store:
            queue = TicketQueue(store)
            if args.watch:
                stopping = []
                # launchd/kill 发 SIGTERM：做完手上这张再退出，不在半途丢下工单。
                signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
                run_forever(queue, sender.execute, gate, activate=activate,
                            restore=restore, should_stop=lambda: bool(stopping))
                return
            ticket = queue.run_one(sender.execute)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    if ticket is None:
        print("没有可领取的工单")
    else:
        print(f"工单 {ticket['ticket_id']}  {ticket['status']}")


if __name__ == "__main__":
    main()
