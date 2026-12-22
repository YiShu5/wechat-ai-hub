"""微信 4.x 统一只读数据层（会话列表 / 最近消息 / 联系人昵称 / 动态分库枚举）。

设计原则：
1. 100% 只读快照：所有数据库查询全部经由 APFS clonefile 零拷贝 + SQLCipher4 记忆化解密，
   全程绝不直接打开微信原库、绝不碰 -shm。
2. 动态枚举分库：微信 4.x 会随消息量增长自动滚动生成 message_0.db、message_1.db、message_2.db...
   本模块每次按需动态扫描 `db_storage/message/`，新分库出现时无需重启即可自动发现。
3. 密钥外置与友好提示：密钥统一从本地 `keys.json`（已在 .gitignore 中忽略）加载，
   缺失时抛出带清晰中文指引的 `KeysNotFoundError`。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from src.reader.cipher import CipherError, KeyCache, open_encrypted_snapshot
from src.reader.codec import decode_message_content, hex_column_expr
from src.reader.snapshot import (
    WECHAT4_FILES_ROOT,
    DbSnapshot,
    discover_wechat_db_dirs,
    with_snapshot_retry,
)

# 仅匹配微信 4.x 主消息分库：message_0.db / message_1.db ...
# 自动排除 biz_message_0.db、media_0.db、message_fts.db、-wal、-shm 等其他文件
_MESSAGE_SHARD_RE = re.compile(r"^message_(\d+)\.db$")
# 图片消息的 packed_info_data（protobuf）里带着本机附件的文件名
_IMAGE_NAME_RE = re.compile(rb"[0-9a-f]{32}")


class KeysNotFoundError(FileNotFoundError):
    """本地缺少 keys.json 时抛出的友好异常。"""


@dataclass(frozen=True)
class Contact:
    """微信联系人信息。"""

    username: str
    nick_name: str = ""
    remark: str = ""
    alias: str = ""

    @property
    def display_name(self) -> str:
        """展示名称优先级：备注名 > 微信昵称 > 微信号 > 原始 wxid。"""
        return self.remark or self.nick_name or self.alias or self.username


@dataclass(frozen=True)
class SessionSummary:
    """会话列表中的单条会话摘要。"""

    username: str
    display_name: str
    summary: str
    unread_count: int
    last_timestamp: int
    is_group: bool


@dataclass(frozen=True)
class ChatMessage:
    """解码后的单条微信消息。"""

    local_id: int
    server_id: int
    talker: str
    sender: str
    sender_name: str
    msg_type: int
    content: str
    timestamp: int
    is_from_me: bool
    source_db: str
    image_name: str | None = field(default=None, kw_only=True)


def message_table_name(talker_username: str) -> str:
    """计算微信 4.x 中某个会话在 message_N.db 里对应的表名：`Msg_<md5(username)>`。"""
    digest = hashlib.md5(talker_username.encode("utf-8")).hexdigest()
    return f"Msg_{digest}"


def _build_missing_keys_message(keys_path: Path) -> str:
    return (
        f"未找到本地密钥文件：{keys_path.resolve()}\n"
        "请先在项目根目录创建 keys.json（它已加入 .gitignore，不会被提交到 Git），示例格式：\n"
        "{\n"
        '  "session/session.db": "<64位十六进制原始密钥>",\n'
        '  "contact/contact.db": "<64位十六进制原始密钥>",\n'
        '  "message/message_0.db": "<64位十六进制原始密钥>"\n'
        "}\n"
        "提示：每个分库对应的 64 位十六进制密钥长度固定为 64 个字符（32 字节）。"
    )


def _normalize_keys_dict(raw_data: Any) -> dict[str, str]:
    """兼容多种常见 keys.json 结构（顶层扁平映射，或嵌套在 keys/databases 字段下）。"""
    if not isinstance(raw_data, dict):
        raise CipherError("keys.json 顶层必须是 JSON 对象")

    if "keys" in raw_data and isinstance(raw_data["keys"], dict):
        source = raw_data["keys"]
    elif "databases" in raw_data and isinstance(raw_data["databases"], dict):
        source = raw_data["databases"]
    else:
        source = raw_data

    normalized: dict[str, str] = {}
    for k, v in source.items():
        if isinstance(v, str):
            normalized[str(k)] = v.strip()
        elif isinstance(v, dict) and isinstance(v.get("enc_key"), str):
            # 来自内存扫描的「每库预派生页密钥」：加 enc: 前缀，open 时直接用、跳过 PBKDF
            normalized[str(k)] = "enc:" + v["enc_key"].strip()
        elif isinstance(v, dict) and isinstance(v.get("key"), str):
            normalized[str(k)] = v["key"].strip()
    return normalized


class WeChatReader:
    """微信 4.x 只读数据引擎。

    把 APFS 快照、SQLCipher4 记忆化解密、zstd 解压、分库枚举和联系人映射
    统一封装为干净的业务读取接口，供上层 FastAPI 服务或命令行直接调用。
    """

    def __init__(
        self,
        db_storage_dir: Optional[Path | str] = None,
        keys_path: Path | str = "keys.json",
        self_wxid: Optional[str] = None,
        key_cache: Optional[KeyCache] = None,
    ) -> None:
        self.db_storage_dir = self._resolve_db_storage_dir(db_storage_dir)
        self.keys_path = Path(keys_path)
        self.self_wxid = self_wxid or self._infer_self_wxid(self.db_storage_dir)
        self.key_cache = key_cache or KeyCache()
        self._keys: Optional[dict[str, str]] = None

    @staticmethod
    def _resolve_db_storage_dir(db_storage_dir: Optional[Path | str]) -> Path:
        if db_storage_dir is not None:
            path = Path(db_storage_dir).expanduser()
            if not path.is_dir():
                raise FileNotFoundError(f"指定的微信 db_storage 目录不存在: {path}")
            return path

        dirs = discover_wechat_db_dirs(WECHAT4_FILES_ROOT)
        if not dirs:
            raise FileNotFoundError(
                f"未在 {WECHAT4_FILES_ROOT} 下发现微信 4.x 的 db_storage 目录，"
                "请确认已登录微信 4.x 并授予完全磁盘访问权限，或手动传入 db_storage_dir。"
            )
        return dirs[0]

    @staticmethod
    def _infer_self_wxid(db_storage_dir: Path) -> Optional[str]:
        """从路径 .../xwechat_files/wxid_xxx_hash/db_storage 中粗略推断账号标识。"""
        parent_name = db_storage_dir.parent.name
        if parent_name.startswith("wxid_"):
            # 微信 4.x 目录名常带 _4位后缀，如 wxid_xxxx_2b25
            parts = parent_name.rsplit("_", 1)
            if len(parts) == 2 and len(parts[1]) == 4:
                return parts[0]
            return parent_name
        return None

    def load_keys(self, force_reload: bool = False) -> dict[str, str]:
        """加载本地 keys.json；若文件不存在则给出清晰的中文创建指引。"""
        if self._keys is not None and not force_reload:
            return self._keys

        if not self.keys_path.is_file():
            raise KeysNotFoundError(_build_missing_keys_message(self.keys_path))

        try:
            raw_data = json.loads(self.keys_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CipherError(f"keys.json 不是合法的 JSON 文件: {exc}") from exc

        self._keys = _normalize_keys_dict(raw_data)
        return self._keys

    def get_key_for_db(self, db_path: Path) -> str:
        """按「相对路径 → 文件名 → 去后缀名 → default」顺序查找对应分库的 64 位密钥。"""
        keys = self.load_keys()
        candidates: list[str] = []
        try:
            rel = db_path.relative_to(self.db_storage_dir).as_posix()
            candidates.append(rel)
        except ValueError:
            pass
        candidates.extend([db_path.name, db_path.stem, "default"])

        for candidate in candidates:
            if candidate in keys and keys[candidate]:
                return keys[candidate]

        raise CipherError(
            f"在 {self.keys_path} 中找不到数据库 {candidates[0]} 对应的密钥，"
            f"已尝试键名: {candidates}"
        )

    # ------------------------------------------------------------------
    # 动态分库路径发现
    # ------------------------------------------------------------------

    @property
    def session_db_path(self) -> Path:
        return self.db_storage_dir / "session" / "session.db"

    @property
    def contact_db_path(self) -> Path:
        return self.db_storage_dir / "contact" / "contact.db"

    def list_message_dbs(self) -> list[Path]:
        """动态枚举 db_storage/message/ 下全部 message_N.db 分库（按编号升序排列）。"""
        msg_dir = self.db_storage_dir / "message"
        if not msg_dir.is_dir():
            return []

        shards: list[tuple[int, Path]] = []
        for entry in msg_dir.iterdir():
            m = _MESSAGE_SHARD_RE.match(entry.name)
            if m and entry.is_file():
                shards.append((int(m.group(1)), entry))

        shards.sort(key=lambda item: item[0])
        return [path for _, path in shards]

    # ------------------------------------------------------------------
    # 业务读取接口（全部走快照 + SQLCipher4 + zstd 解压）
    # ------------------------------------------------------------------

    def get_contact_map(self) -> dict[str, Contact]:
        """读取 contact.db，返回 `{username: Contact}` 映射表，用于把 wxid 翻译成昵称/备注。"""
        db_path = self.contact_db_path
        if not db_path.is_file():
            return {}
        raw_key = self.get_key_for_db(db_path)

        def _read(snap: DbSnapshot) -> dict[str, Contact]:
            with open_encrypted_snapshot(snap, raw_key, key_cache=self.key_cache) as conn:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(contact)").fetchall()
                }
                if "username" not in cols:
                    return {}

                nick_col = "nick_name" if "nick_name" in cols else "''"
                remark_col = "remark" if "remark" in cols else "''"
                alias_col = "alias" if "alias" in cols else "''"

                rows = conn.execute(
                    f"SELECT username, {nick_col}, {remark_col}, {alias_col} FROM contact"
                ).fetchall()

                contacts: dict[str, Contact] = {}
                for username, nick_name, remark, alias in rows:
                    if not username:
                        continue
                    contacts[str(username)] = Contact(
                        username=str(username),
                        nick_name=str(nick_name or ""),
                        remark=str(remark or ""),
                        alias=str(alias or ""),
                    )
                return contacts

        return with_snapshot_retry(db_path, _read)

    def get_sessions(
        self,
        limit: int = 50,
        contact_map: Optional[dict[str, Contact]] = None,
        *,
        talkers: list[str] | None = None,
    ) -> list[SessionSummary]:
        """读取 session.db 的最近会话列表（按最新消息时间倒序，并附带联系人备注/昵称）。"""
        db_path = self.session_db_path
        if not db_path.is_file():
            raise FileNotFoundError(f"未找到会话数据库: {db_path}")

        raw_key = self.get_key_for_db(db_path)
        contacts = contact_map if contact_map is not None else self._safe_load_contacts()

        def _read(snap: DbSnapshot) -> list[SessionSummary]:
            with open_encrypted_snapshot(snap, raw_key, key_cache=self.key_cache) as conn:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(SessionTable)").fetchall()
                }
                if "username" not in cols:
                    return []

                summary_expr = (
                    hex_column_expr("summary") if "summary" in cols else "''"
                )
                unread_col = "unread_count" if "unread_count" in cols else "0"
                ts_col = (
                    "last_timestamp"
                    if "last_timestamp" in cols
                    else ("sort_timestamp" if "sort_timestamp" in cols else "0")
                )

                selection = ""
                params: list[str | int] = []
                if talkers is not None:
                    selection = "WHERE username IN (" + ",".join("?" for _ in talkers) + ")"
                    params.extend(talkers)
                rows = conn.execute(
                    f"SELECT username, {summary_expr}, {unread_col}, {ts_col} "
                    f"FROM SessionTable {selection} ORDER BY {ts_col} DESC LIMIT ?",
                    [*params, limit],
                ).fetchall()

                sessions: list[SessionSummary] = []
                for username, summary_hex, unread_count, last_ts in rows:
                    if not username:
                        continue
                    uname = str(username)
                    contact = contacts.get(uname)
                    display_name = contact.display_name if contact else uname
                    summary_text = decode_message_content(
                        summary_hex, is_hex=("summary" in cols)
                    )
                    sessions.append(
                        SessionSummary(
                            username=uname,
                            display_name=display_name,
                            summary=summary_text,
                            unread_count=int(unread_count or 0),
                            last_timestamp=int(last_ts or 0),
                            is_group=uname.endswith("@chatroom"),
                        )
                    )
                return sessions

        return with_snapshot_retry(db_path, _read)

    def get_recent_messages(
        self,
        talker: str,
        limit: int = 30,
        ascending: bool = False,
        contact_map: Optional[dict[str, Contact]] = None,
    ) -> list[ChatMessage]:
        """跨所有 message_N.db 分库读取指定会话的最近消息，自动完成 zstd 解压与昵称映射。

        参数:
            talker: 对方 wxid 或群聊 `xxx@chatroom`。
            limit: 最多返回多少条最新消息。
            ascending: False（默认）按时间倒序（最新在前）；True 按时间正序（适合聊天窗口展示）。
            contact_map: 可选，传入已查好的联系人映射以避免重复查询 contact.db。
        """
        shards = self.list_message_dbs()
        if not shards:
            return []

        contacts = contact_map if contact_map is not None else self._safe_load_contacts()
        table = message_table_name(talker)
        collected: list[ChatMessage] = []

        # 从编号最大的最新分库倒序扫描，优先拿到最新消息
        for shard_path in reversed(shards):
            raw_key = self.get_key_for_db(shard_path)
            shard_msgs = self._read_messages_from_shard(
                shard_path=shard_path,
                raw_key=raw_key,
                table=table,
                talker=talker,
                limit=limit,
                contacts=contacts,
            )
            collected.extend(shard_msgs)
            # 如果已经攒够 limit 条且当前分库已按时间倒序取满，可继续检查其他分库再统一归并

        collected.sort(key=lambda m: (m.timestamp, m.local_id), reverse=True)
        result = collected[:limit]
        if ascending:
            result.reverse()
        return result

    def read_agent_messages(
        self, talker: str, after: dict[str, int] | None
    ) -> list[ChatMessage]:
        """转交时每个分库取最近 30 条作上下文；之后按分库自增 ID 读全量增量。"""
        table = message_table_name(talker)
        collected = []
        for path in self.list_message_dbs():
            collected.extend(self._read_messages_from_shard(
                shard_path=path, raw_key=self.get_key_for_db(path), table=table,
                talker=talker, contacts={}, limit=30 if after is None else -1,
                after_local_id=0 if after is None else after.get(path.name, 0),
            ))
        return sorted(collected, key=lambda row: (row.timestamp, row.local_id, row.source_db))

    def _read_messages_from_shard(
        self,
        shard_path: Path,
        raw_key: str,
        table: str,
        talker: str,
        limit: int,
        contacts: dict[str, Contact],
        after_local_id: int | None = None,
    ) -> list[ChatMessage]:
        def _read(snap: DbSnapshot) -> list[ChatMessage]:
            with open_encrypted_snapshot(snap, raw_key, key_cache=self.key_cache) as conn:
                # 先确认该分库里确实存在 Msg_<md5(talker)> 表
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if not exists:
                    return []

                # 读取 Name2Id 映射表（微信 4.x 用整数 real_sender_id 指向 Name2Id.rowid）
                id_to_user = self._load_name2id(conn)

                cols = {
                    row[1]
                    for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                }
                local_id_col = "local_id" if "local_id" in cols else "rowid"
                server_id_col = "server_id" if "server_id" in cols else "0"
                type_col = "local_type" if "local_type" in cols else "0"
                ts_col = "create_time" if "create_time" in cols else "0"
                sender_id_col = "real_sender_id" if "real_sender_id" in cols else "0"
                is_sender_col = "is_sender" if "is_sender" in cols else "NULL"
                content_expr = (
                    hex_column_expr("message_content")
                    if "message_content" in cols
                    else "''"
                )
                packed_col = (
                    f"CASE WHEN ({type_col} & 4294967295) = 3 THEN packed_info_data END"
                    if "packed_info_data" in cols
                    else "NULL"
                )

                if after_local_id is None:
                    selection = f"ORDER BY {ts_col} DESC, {local_id_col} DESC LIMIT ?"
                    params = (limit,)
                else:
                    selection = f"WHERE {local_id_col} > ? ORDER BY {local_id_col} DESC LIMIT ?"
                    params = (after_local_id, limit)
                rows = conn.execute(
                    f"SELECT {local_id_col}, {server_id_col}, {type_col}, {ts_col}, "
                    f"{sender_id_col}, {is_sender_col}, {content_expr}, {packed_col} "
                    f'FROM "{table}" {selection}', params,
                ).fetchall()

                messages: list[ChatMessage] = []
                for (
                    local_id,
                    server_id,
                    msg_type,
                    ts,
                    sender_id,
                    is_sender_flag,
                    content_hex,
                    packed_info,
                ) in rows:
                    sender = id_to_user.get(int(sender_id or 0), "")
                    if not sender:
                        if is_sender_flag == 1 and self.self_wxid:
                            sender = self.self_wxid
                        elif not talker.endswith("@chatroom"):
                            sender = talker

                    if is_sender_flag is not None:
                        is_from_me = bool(is_sender_flag)
                    elif self.self_wxid and sender:
                        is_from_me = sender == self.self_wxid
                    else:
                        is_from_me = False

                    contact = contacts.get(sender)
                    sender_name = contact.display_name if contact else (sender or talker)
                    content_text = decode_message_content(
                        content_hex, is_hex=("message_content" in cols)
                    )

                    image = (
                        _IMAGE_NAME_RE.search(packed_info)
                        if isinstance(packed_info, bytes)
                        else None
                    )

                    messages.append(
                        ChatMessage(
                            local_id=int(local_id or 0),
                            server_id=int(server_id or 0),
                            talker=talker,
                            sender=sender,
                            sender_name=sender_name,
                            msg_type=int(msg_type or 0),
                            content=content_text,
                            timestamp=int(ts or 0),
                            is_from_me=is_from_me,
                            source_db=shard_path.name,
                            image_name=image[0].decode() if image else None,
                        )
                    )
                return messages

        return with_snapshot_retry(shard_path, _read)

    @staticmethod
    def _load_name2id(conn) -> dict[int, str]:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'"
        ).fetchone()
        if not has_table:
            return {}
        rows = conn.execute("SELECT rowid, user_name FROM Name2Id").fetchall()
        return {int(rid): str(uname) for rid, uname in rows if uname}

    def _safe_load_contacts(self) -> dict[str, Contact]:
        """当 contact.db 不存在或未提供其密钥时降级为空映射，不阻断会话/消息读取。"""
        try:
            return self.get_contact_map()
        except (FileNotFoundError, CipherError):
            return {}
