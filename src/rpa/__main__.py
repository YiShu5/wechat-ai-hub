"""从本机服务的账号队列领取一张工单，默认只读演练。

真发（--execute）时程序自己 ⌘F 搜收件人打开聊天。默认只发文件传输助手和 --test-session；
加 --any-contact 才对联系人/群聊开放（公众号与系统账号始终拒绝）。
"""

import argparse
import json
import logging
from contextlib import closing
from pathlib import Path

from src.reader import WeChatReader
from src.rpa.desktop import Layout, MacDesktop
from src.rpa.idle_gate import IdleGate
from src.rpa.sender import Sender
from src.rpa.ticket import TicketQueue
from src.server.store import Store

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layout", type=Path, required=True, help="本机微信窗口的逻辑点坐标 JSON")
    parser.add_argument("--test-session", action="append", nargs=2, metavar=("WXID", "TITLE"),
                        default=[], help="额外允许的测试会话，可重复指定")
    parser.add_argument("--any-contact", action="store_true",
                        help="允许代发给任意联系人或群聊（仍需名字唯一、标题核对通过）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", help="只核对手动预填的草稿（默认）")
    mode.add_argument("--execute", dest="dry_run", action="store_false", help="对本次工单启用实际输入和点击")
    parser.set_defaults(dry_run=True)
    parser.add_argument("--keys-path", type=Path, default=PROJECT_ROOT / "keys.json")
    parser.add_argument("--db-storage-dir", type=Path, help="和本地服务相同的账号 db_storage 路径")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # 拦截原因另存一份到本机（tickets/ 不进 Git）；日志只含工单号与原因，不含正文。
    log_file = logging.FileHandler(PROJECT_ROOT / "tickets" / "rpa.log", encoding="utf-8")
    log_file.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logging.getLogger().addHandler(log_file)
    try:
        layout = Layout(**json.loads(args.layout.read_text(encoding="utf-8")))
        if len(dict(args.test_session)) != len(args.test_session):
            raise ValueError("同一个测试会话只能配置一次")
        reader = WeChatReader(db_storage_dir=args.db_storage_dir, keys_path=args.keys_path)
        reader.load_keys()
        sender = Sender(
            reader, MacDesktop(layout, reader.db_storage_dir), IdleGate(),
            test_sessions=dict(args.test_session), any_contact=args.any_contact,
            dry_run=args.dry_run,
        )
        with closing(Store(Store.account_path(PROJECT_ROOT / "tickets", reader.db_storage_dir))) as store:
            ticket = TicketQueue(store).run_one(sender.execute)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    if ticket is None:
        print("没有可领取的工单")
    else:
        print(f"工单 {ticket['ticket_id']}  {ticket['status']}")


if __name__ == "__main__":
    main()
