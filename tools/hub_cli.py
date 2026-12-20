#!/usr/bin/env python3
"""wechat-ai-hub 读写桥 CLI —— 让 Claude Code 当「托管大脑」用。

通过本机 hub API（默认 http://127.0.0.1:8000，只连本机）读会话/消息、提交代发草稿。
不直接碰库、不碰密钥；一切走 hub 已有的只读 reader 和代发队列。

子命令：
  sessions [--managed] [--limit N]   列最近会话；--managed 只列 AI 接管/跟进中的
  read <talker> [--limit N]          读某会话最近 N 条（从旧到新）
  emoji <md5> [--out PATH]           把表情图存到本机文件并打印路径（read 输出里的 emoji:md5）
  transcript <talker> [--day YYYY-MM-DD] [--out PATH]
                                     取某会话某一天（默认今天）的全部消息，写成文本文件并打印路径
  digest <talker> --file PATH [--day YYYY-MM-DD]
                                     把写好的 Markdown 日报交到协作台（只存档展示，不发微信）
  draft <talker> <content>           把 AI 草稿交到协作台，等主人点「同意发送」才代发
                                     （会话须已「转交 AI」；不同意就不会发出）
  send <talker> <content> [--cid X]  直接投进代发队列（RPA 去发、回库核实）
                                     ⚠️ 真发给真人——必须先经主人在对话里明确同意再调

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
        text = _render(mo)
        if mo.get("emoji_md5"):
            text += f" (emoji:{mo['emoji_md5']})"  # 用 `emoji <md5>` 取图来看
        print(f"[{mo.get('timestamp')}] {who}: {text}")


def cmd_send(a):
    cid = a.cid or f"cc-{int(time.time() * 1000)}"
    r = _post("/api/send", {"talker": a.talker, "content": a.content, "cid": cid})
    print(json.dumps(r, ensure_ascii=False, indent=2))


def cmd_emoji(a):
    """把表情图存到本机文件，打印路径，方便 Claude Code 用 Read 看图。"""
    out = a.out or os.path.join(os.getenv("TMPDIR", "/tmp"), f"hub-emoji-{a.md5}")
    try:
        with urllib.request.urlopen(f"{BASE}/api/emoji/{a.md5}", timeout=25) as r:
            data, kind = r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        print(f"取不到表情：HTTP {e.code}（先用 read 读到这条消息，hub 才知道去哪下载）", file=sys.stderr); sys.exit(1)
    ext = {"image/gif": ".gif", "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(kind, "")
    with open(out + ext, "wb") as f:
        f.write(data)
    print(out + ext)


def cmd_transcript(a):
    q = urllib.parse.quote(a.talker, safe="")
    d = _get(f"/api/transcript?talker={q}" + (f"&day={a.day}" if a.day else ""))
    out = a.out or os.path.join(os.getenv("TMPDIR", "/tmp"), f"hub-transcript-{d['day']}.txt")
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(d["lines"]) + "\n")
    chars = sum(len(x) for x in d["lines"])
    print(f"{d['display_name']} {d['day']}：{len(d['lines'])} 条，{chars} 字\n{out}")


def cmd_digest(a):
    with open(a.file, encoding="utf-8") as f:
        body = {"talker": a.talker, "content": f.read()}
    if a.day:
        body["day"] = a.day
    try:
        r = _post("/api/digest", body)
    except urllib.error.HTTPError as e:
        detail = json.loads(e.read() or b"{}").get("detail", e.reason)
        print(f"日报没存上：{detail}", file=sys.stderr); sys.exit(1)
    print(f"日报已存到协作台（Agent 页）：{r['talker']} {r['day']}，{len(r['content'])} 字")


def cmd_draft(a):
    try:
        r = _post("/api/draft", {"talker": a.talker, "content": a.content})
    except urllib.error.HTTPError as e:
        detail = json.loads(e.read() or b"{}").get("detail", e.reason)
        print(f"未交出草稿：{detail}", file=sys.stderr); sys.exit(1)
    t = r["ticket"]
    print(f"草稿 #{t['ticket_id']} 已送到协作台，等主人点「同意发送」：\n{t['content']}")


def main():
    ap = argparse.ArgumentParser(description="wechat-ai-hub 读写桥")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("sessions"); p.add_argument("--managed", action="store_true"); p.add_argument("--limit", type=int, default=50); p.set_defaults(fn=cmd_sessions)
    p = sub.add_parser("read"); p.add_argument("talker"); p.add_argument("--limit", type=int, default=30); p.set_defaults(fn=cmd_read)
    p = sub.add_parser("emoji"); p.add_argument("md5"); p.add_argument("--out", default=None); p.set_defaults(fn=cmd_emoji)
    p = sub.add_parser("transcript"); p.add_argument("talker"); p.add_argument("--day", default=None); p.add_argument("--out", default=None); p.set_defaults(fn=cmd_transcript)
    p = sub.add_parser("digest"); p.add_argument("talker"); p.add_argument("--file", required=True); p.add_argument("--day", default=None); p.set_defaults(fn=cmd_digest)
    p = sub.add_parser("draft"); p.add_argument("talker"); p.add_argument("content"); p.set_defaults(fn=cmd_draft)
    p = sub.add_parser("send"); p.add_argument("talker"); p.add_argument("content"); p.add_argument("--cid", default=None); p.set_defaults(fn=cmd_send)
    a = ap.parse_args()
    try:
        a.fn(a)
    except urllib.error.URLError as e:
        print(f"ERROR: 连不上 hub（{BASE}）——确认服务在跑: {e}", file=sys.stderr); sys.exit(2)


if __name__ == "__main__":
    main()
