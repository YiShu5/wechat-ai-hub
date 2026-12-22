"""从项目根目录执行 uv run python -m src.server；加 --linux 打开 Linux 微信测试账号的协作台。"""

import argparse

import uvicorn

from src.linux_profile import LinuxProfile


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linux", action="store_true",
                        help="读 Linux 微信容器的测试账号，端口 8001，数据在 tickets/linux")
    if not parser.parse_args().linux:
        uvicorn.run("src.server.app:app", host="127.0.0.1", port=8000, workers=1)
        return
    from src.server.app import create_app

    profile = LinuxProfile()
    if not profile.keys_path.is_file():
        # 缺密钥时默认会进演示模式，容易误以为连上了测试账号。
        parser.exit(1, "缺少 tickets/linux/keys.json，请先运行 tools/linux_keys.sh\n")
    try:
        db_storage_dir = profile.db_storage_dir()
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")
    app = create_app(keys_path=profile.keys_path, db_storage_dir=db_storage_dir, tickets_dir=profile.tickets_dir)
    uvicorn.run(app, host="127.0.0.1", port=profile.port, workers=1)


if __name__ == "__main__":
    main()
