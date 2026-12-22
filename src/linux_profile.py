"""Linux 微信容器（weixin-runtime）的本机路径。与 Mac 主号的密钥、工单、日志完全分开。"""

from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class LinuxProfile:
    data_dir: Path = Path.home() / ".config" / "weixin-runtime"
    tickets_dir: Path = PROJECT_ROOT / "tickets" / "linux"
    base_url: str = "http://127.0.0.1:3000"
    port: int = 8001

    @property
    def keys_path(self) -> Path:
        return self.tickets_dir / "keys.json"

    @property
    def token_path(self) -> Path:
        return self.data_dir / "token"

    def db_storage_dir(self) -> Path:
        """容器里只能有一个登录过的账号；出现第二个就无法确定当前是谁，一律拒绝。"""
        found = sorted(p for p in (self.data_dir / "xwechat_files").glob("*/db_storage") if p.is_dir())
        if len(found) != 1:
            raise RuntimeError(f"Linux 微信数据目录里有 {len(found)} 个账号，需要恰好一个")
        return found[0]
