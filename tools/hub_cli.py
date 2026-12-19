#!/usr/bin/env python3
"""wechat-ai-hub 读写桥 CLI —— 让 Claude Code 当「托管大脑」用。

通过本机 hub API（默认 http://127.0.0.1:8000，只连本机）读会话/消息、提交代发草稿。
不直接碰库、不碰密钥；一切走 hub 已有的只读 reader 和代发队列。

子命令：
  sessions [--managed] [--limit N]   列最近会话；--managed 只列 AI 接管/跟进中的
  read <talker> [--limit N]          读某会话最近 N 条（从旧到新）
  send <talker> <content> [--cid X]  把一条草稿投进代发队列（RPA 去发、回库核实）
                                     ⚠️ 真发给真人——必须先经主人确认再调

示例：
  python3 tools/hub_cli.py sessions --managed
  python3 tools/hub_cli.py read 12345678901@chatroom --limit 30
  python3 tools/hub_cli.py send 12345678901@chatroom "收到，稍等我看下"
"""
from __future__ import annotations
import argparse, json, re, sys, time, urllib.request, urllib.parse, os

_WXID_PREFIX = re.compile(r"^wxid_[A-Za-z0-9_-]+:\s*")

BASE = os.getenv("HUB_BASE", "http://127.0.0.1:8000").rstrip("/")


def _get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=25) as r:
        return json.load(r)


def _post(path: str, body: dict):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


def cmd_sessions(a):
    d = _get(f"/api/sessions?limit={a.limit}")
    foll = {f["username"]: f for f in d.get("following_sessions", [])}
    print(f"# mode={d.get('mode')}  共 {len(d.get('sessions', []))} 条"
          + ("（只列 AI 接管/跟进中）" if a.managed else ""))
    for s in d.get("sessions", []):
        u = s["username"]
        m = foll.get(u)
        managed = bool(m and m.get("ai_following"))
        if a.managed and not managed:
            continue
        tag = f"  ◀AI:{m.get('handoff_mode')}" if managed else ""
        kind = "群" if s.get("is_group") else "私"
        print(f"- [{kind}] {s.get('display_name')}  talker={u}  未读={s.get('unread_count')}  ts={s.get('last_timestamp')}{tag}")


_TYPE_LABEL = {
    3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[表情]",
    48: "[位置]", 49: "[应用消息/卡片/文件]", 10000: "[系统]", 10002: "[系统]",
}


def _render(mo) -> str:
    """把一条消息渲染成适合 AI 读的上下文：文本出正文，其它出占位，绝不吐 XML。"""
    t = mo.get("msg_type")
    c = (mo.get("content") or "").strip()
    c = _WXID_PREFIX.sub("", c)  # 剥掉群消息正文开头的 wxid_xxx: 前缀
    if t == 1:  # 文本
        return c
    # 非文本：XML/长 blob 一律占位；短文本型（如 [捂脸] 表情）照出
    if c and not c.startswith("<") and len(c) <= 40:
        return c
    return _TYPE_LABEL.get(t, f"[类型{t}]")


def cmd_read(a):
    q = urllib.parse.quote(a.talker, safe="")
    d = _get(f"/api/messages?talker={q}&limit={a.limit}")
    ms = d.get("messages", []) if isinstance(d, dict) else d
    print(f"# {a.talker} 最近 {len(ms)} 条（从旧到新）")
    for mo in ms:
        who = "我" if mo.get("is_from_me") else (mo.get("sender_name") or mo.get("sender") or "?")
        print(f"[{mo.get('timestamp')}] {who}: {_render(mo)}")


def cmd_send(a):
    cid = a.cid or f"cc-{int(time.time() * 1000)}"
    r = _post("/api/send", {"talker": a.talker, "content": a.content, "cid": cid})
    print(json.dumps(r, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser(description="wechat-ai-hub 读写桥")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("sessions"); p.add_argument("--managed", action="store_true"); p.add_argument("--limit", type=int, default=50); p.set_defaults(fn=cmd_sessions)
    p = sub.add_parser("read"); p.add_argument("talker"); p.add_argument("--limit", type=int, default=30); p.set_defaults(fn=cmd_read)
    p = sub.add_parser("send"); p.add_argument("talker"); p.add_argument("content"); p.add_argument("--cid", default=None); p.set_defaults(fn=cmd_send)
    a = ap.parse_args()
    try:
        a.fn(a)
    except urllib.error.URLError as e:
        print(f"ERROR: 连不上 hub（{BASE}）——确认服务在跑: {e}", file=sys.stderr); sys.exit(2)


if __name__ == "__main__":
    main()
