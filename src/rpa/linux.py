"""Linux 微信适配器：经容器网关读控件树、输入和点击，不截图、不占用本机键鼠。

方法与 MacDesktop 一致，由同一个 Sender 调用。每次点击前都重新读一遍控件树；读不到、
多出窗口、标题不符、输入框有字都拦截。异常信息不含聊天内容和访问密码。
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from src.rpa.vision import DesktopBlocked

Checkpoint = Callable[..., None]
Point = tuple[int, int]
Call = Callable[[str, dict[str, Any]], Any]

SETTLE_SECONDS = 5.0
_POLL = 0.25


class NoGate:
    """容器有自己的屏幕和键鼠，本机用户在做什么都不影响代发，无需等待空闲。"""

    def is_idle(self) -> bool:
        return True

    def wait(self) -> Checkpoint:
        return lambda **_: None


class GatewayClient:
    """容器网关的 MCP 接口，只允许连本机。"""

    def __init__(self, base_url: str, token_path: Path, timeout: float = 20.0) -> None:
        url = urlsplit(base_url)
        if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("Linux 微信网关只允许使用本机地址")
        self._url = base_url.rstrip("/") + "/mcp"
        self._token = token_path.read_text(encoding="utf-8").strip()
        self._timeout = timeout
        # 不走系统代理，访问密码只到本机。
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}}).encode()
        request = urllib.request.Request(self._url, body, {
            "Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        })
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                text = response.read().decode("utf-8")
            if not text.lstrip().startswith("{"):
                text = [line[5:] for line in text.splitlines() if line.startswith("data:")][-1]
            result = json.loads(text)["result"]
            value = json.loads(next(c["text"] for c in result["content"] if c["type"] == "text"))
        except (OSError, ValueError, LookupError, TypeError, StopIteration):
            raise DesktopBlocked("Linux 微信容器没有正常响应") from None
        if result.get("isError") or (isinstance(value, dict) and value.get("failed")):
            raise DesktopBlocked("Linux 微信容器拒绝了操作")
        return value


@dataclass(frozen=True)
class Window:
    id: int
    rect: tuple[int, int, int, int]
    scale: float


@dataclass(frozen=True)
class Chat:
    """一次控件树读数。所有坐标已换算成容器屏幕坐标。"""

    title: str
    draft: str
    composer: Point
    send: Point
    can_send: bool


def _nodes(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if "role" in node:
            yield node
        for child in node.get("children") or ():
            yield from _nodes(child)


def _only(items: list, problem: str):
    if len(items) != 1:
        raise DesktopBlocked(f"{problem}（找到 {len(items)} 个）")
    return items[0]


class LinuxDesktop:
    def __init__(self, call: Call, account_dir: Callable[[], Path], db_storage_dir: Path, *,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._call = call
        self._account_dir = account_dir
        self._db_storage_dir = Path(db_storage_dir)
        self._sleep = sleep
        self._clock = clock

    # ---- 读 ----

    def _account(self) -> None:
        try:
            current = self._account_dir()
        except (OSError, RuntimeError):
            raise DesktopBlocked("无法核对 Linux 微信当前登录的账号") from None
        if current.resolve() != self._db_storage_dir.resolve():
            raise DesktopBlocked("Linux 微信登录的账号与工单不符")

    def _window(self) -> Window:
        """容器里只允许有一个微信窗口。弹窗、图片查看、登录页都会让核对失去意义。"""
        rows = [w for w in self._call("ui_desktop", {}).get("windows", ())
                if w.get("app_id") == "wechat" and w.get("mapped") and not w.get("minimized")]
        row = _only(rows, "Linux 微信应当只有一个打开的窗口")
        if row.get("type") != "normal" or row.get("modal"):
            raise DesktopBlocked("Linux 微信最前面不是聊天主窗口")
        return Window(row["id"], tuple(row["rect"]), float(row["scale"]))

    def _tree(self, window: Window) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        root = self._call("ui_window_tree", {"id": window.id}).get("tree")
        if not isinstance(root, dict) or not root.get("bounds"):
            raise DesktopBlocked("读不到 Linux 微信的界面控件")
        return root["bounds"], [n for n in _nodes(root) if n.get("bounds") and n["states"].get("showing")]

    @staticmethod
    def _center(window: Window, root: dict[str, int], node: dict[str, Any]) -> Point:
        b = node["bounds"]
        x, y = b["x"] + b["w"] / 2, b["y"] + b["h"] / 2
        if not (root["x"] <= x < root["x"] + root["w"] and root["y"] <= y < root["y"] + root["h"]):
            raise DesktopBlocked("目标控件不在微信窗口的可见范围内")
        return (round(window.rect[0] + (x - root["x"]) * window.scale),
                round(window.rect[1] + (y - root["y"]) * window.scale))

    def _chat(self, window: Window) -> Chat:
        root, nodes = self._tree(window)
        middle = root["y"] + root["h"] / 2
        # 输入框是窗口下半部唯一可编辑的文本框（搜索框在顶部）。
        composer = _only([n for n in nodes if n["role"] == "text" and n["states"].get("editable")
                          and n["bounds"]["y"] >= middle], "没有找到聊天输入框，微信可能未登录或没打开聊天")
        left = composer["bounds"]["x"] - 40
        # 标题以聊天区顶部的文字为准。输入框的名字也是聊天名，但空着并有焦点时后面会接一句
        # 「按住鼠标 语音输入…」的提示，所以只要求它以标题开头。
        title = _only(sorted({n["name"] for n in nodes if n["role"] == "label" and n["name"]
                              and n["bounds"]["x"] >= left and n["bounds"]["y"] < root["y"] + 100}),
                      "无法确定聊天标题")
        if not composer["name"].startswith(title):
            raise DesktopBlocked("聊天标题与输入框所属会话不一致")
        button = _only([n for n in nodes if n["role"] == "button" and n["name"] == "发送"
                        and n["bounds"]["y"] >= middle], "没有找到发送按钮")
        return Chat(title, composer.get("text") or "", self._center(window, root, composer),
                    self._center(window, root, button), bool(button["states"].get("enabled")))

    def _expect(self, window: Window, title: str, draft: str) -> Chat:
        if self._window() != window:
            raise DesktopBlocked("Linux 微信窗口已改变")
        chat = self._chat(window)
        if chat.title != title:
            raise DesktopBlocked("当前聊天不是工单的收件人")
        if chat.draft != draft:
            raise DesktopBlocked("输入框里已有文字" if not draft else "输入框全文与工单不一致")
        if chat.can_send != bool(draft):
            raise DesktopBlocked("发送按钮状态与输入框不符")
        return chat

    def _until(self, window: Window, title: str, draft: str) -> Chat:
        """界面更新有延迟，限时等到完全符合；超时抛出最后一次不符的原因。"""
        deadline = self._clock() + SETTLE_SECONDS
        while True:
            try:
                return self._expect(window, title, draft)
            except DesktopBlocked:
                if self._clock() >= deadline:
                    raise
            self._sleep(_POLL)

    # ---- 动作 ----

    def _click(self, point: Point) -> None:
        self._call("ui_tool", {"name": "click", "arguments": {"at": list(point)}})

    def begin(self, expected_title: str, checkpoint: Checkpoint) -> Window:
        self._account()
        window = self._window()
        checkpoint()
        if self._chat(window).title != expected_title:
            raise DesktopBlocked("当前聊天不是工单的收件人")
        return window

    def inspect_draft(self, window, expected_title, content, checkpoint) -> None:
        checkpoint()
        self._expect(window, expected_title, content)

    def open_chat(self, query: str, label: str, expected_title: str, checkpoint: Checkpoint) -> Window:
        """只从左侧会话列表打开；不搜索。列表里看不到或有同名会话就拦截。"""
        self._account()
        window = self._window()
        self._call("ui_tool", {"name": "look", "arguments": {"window": window.id}})  # 置前
        try:
            if self._chat(window).title == expected_title:
                return window
        except DesktopBlocked:
            pass  # 还没打开任何聊天
        root, nodes = self._tree(window)
        # 列表项的名字分行：会话名、摘要、时间。只认第一行完全一致的唯一一项。
        names = {expected_title, label}
        row = _only([n for n in nodes if n["role"] == "list item"
                     and n["bounds"]["x"] < root["x"] + root["w"] / 2
                     and n["name"].split("\n", 1)[0] in names],
                    "左侧会话列表里无法确定收件人，请先在 Linux 微信里打开一次这个聊天")
        checkpoint()
        self._click(self._center(window, root, row))
        deadline = self._clock() + SETTLE_SECONDS
        while True:
            try:
                if self._window() == window and self._chat(window).title == expected_title:
                    return window
            except DesktopBlocked:
                pass
            if self._clock() >= deadline:
                raise DesktopBlocked("点击后没有打开收件人的聊天")
            self._sleep(_POLL)

    def prepare(self, window, expected_title, content, checkpoint) -> None:
        # 换行会被当成回车键，可能把半句话直接发出去。
        if not content.strip() or not content.isprintable():
            raise DesktopBlocked("Linux 代发暂时只支持单行文字")
        chat = self._expect(window, expected_title, "")
        checkpoint()
        self._click(chat.composer)
        self._until(window, expected_title, "")
        self._account()
        checkpoint()
        self._call("ui_tool", {"name": "type", "arguments": {"text": content}})
        self._until(window, expected_title, content)

    def send(self, window, expected_title, content, checkpoint, before_click) -> None:
        self._account()
        checkpoint()
        chat = self._expect(window, expected_title, content)
        before_click()
        self._click(chat.send)
