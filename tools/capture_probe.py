"""截图探针：分别截微信主窗口和终端窗口，只打印尺寸与颜色统计，不保存、不显示内容。

用法（在常驻代发所用的同一个终端里运行）：
  uv run --locked python tools/capture_probe.py
"""

import sys
from pathlib import Path

import Quartz
from PIL import ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 直接当脚本跑时也能找到 src

from src.rpa.desktop import MacDesktop, _window


def main() -> None:
    print("屏幕录制授权：", "有" if Quartz.CGPreflightScreenCaptureAccess() else "没有")
    rows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
    targets = {}
    for row in rows or ():
        owner = row.get("kCGWindowOwnerName")
        if row.get("kCGWindowLayer") == 0 and owner in ("微信", "WeChat", "终端", "Terminal") and owner not in targets:
            if owner in ("微信", "WeChat") and row.get("kCGWindowName") not in ("微信", "WeChat"):
                continue
            targets[owner] = _window(row)
    desktop = MacDesktop.__new__(MacDesktop)
    for owner, win in targets.items():
        try:
            image = desktop._capture(win)
        except Exception as exc:  # noqa: BLE001
            print(f"{owner}: 截图失败：{exc}")
            continue
        stat = ImageStat.Stat(image.convert("L"))
        colors = image.getcolors(1 << 20)
        print(f"{owner}: 窗口 {win.size}，截图 {image.size}，平均亮度 {stat.mean[0]:.0f}，"
              f"颜色数 {len(colors) if colors else '很多'}"
              + ("  ← 全黑" if stat.extrema[0][1] == 0 else ""))
    if not targets:
        print("没找到微信主窗口或终端窗口")


if __name__ == "__main__":
    main()
