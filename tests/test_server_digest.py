"""群聊日报：按天取料、压行、存取，以及对应的 HTTP 接口。"""

import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx

from src.server.app import create_app
from src.server.digest import DigestStore, parse_day, render, transcript


def row(ts: int, content: str, *, me: bool = False, kind: int = 1, name: str = "张三"):
    return SimpleNamespace(
        timestamp=ts, content=content, is_from_me=me, msg_type=kind, sender_name=name, sender="wxid_a"
    )


class FakeSource:
    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda r: r.timestamp)
        self.limits = []

    def get_recent_messages(self, talker, limit=30, ascending=False):
        self.limits.append(limit)
        return self.rows[-limit:]


class RenderTests(unittest.TestCase):
    def test_text_keeps_words_and_folds_newlines(self):
        self.assertEqual(render(1, "wxid_a:\n第一行\n\n第二行"), "第一行 ⏎ 第二行")

    def test_card_keeps_title_and_link_without_xml(self):
        xml = "<msg><appmsg><title>周报</title><url>https://example.com/a</url></appmsg></msg>"
        self.assertEqual(render(49, xml), "[卡片] 周报 https://example.com/a")

    def test_quote_shows_reply_and_quoted_speaker(self):
        xml = ("<msg><appmsg><title>可以</title><refermsg><displayname>李四</displayname>"
               "<content>明天几点</content></refermsg></appmsg></msg>")
        self.assertEqual(render(49 + (57 << 32), xml), "可以 〔引用 李四: 明天几点〕")

    def test_quoting_a_card_or_another_quote_keeps_only_its_title(self):
        inner = "wxid_a:\n&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;原话&lt;/title&gt;&lt;type&gt;57&lt;/type&gt;&lt;/appmsg&gt;&lt;/msg&gt;"
        xml = f"<msg><appmsg><title>好</title><refermsg><displayname>李四</displayname><content>{inner}</content></refermsg></appmsg></msg>"
        self.assertEqual(render(49, xml), "好 〔引用 李四: 原话〕")

    def test_media_becomes_placeholder(self):
        self.assertEqual(render(3, "<msg><img aeskey='x'/></msg>"), "[图片]")
        self.assertEqual(render(47, "<msg><emoji md5='x'/></msg>"), "[表情]")


class TranscriptTests(unittest.TestCase):
    def test_only_that_local_day_oldest_first(self):
        day = date(2026, 3, 2)
        start = int(time.mktime(day.timetuple()))
        source = FakeSource([
            row(start - 60, "昨天的"), row(start + 3600, "早上好"),
            row(start + 7200, "收到", me=True), row(start + 86400 + 5, "明天的"),
        ])
        lines = transcript(source, "读书会@chatroom", day)
        self.assertEqual(lines, ["01:00 张三: 早上好", "02:00 我: 收到"])

    def test_keeps_asking_for_more_until_the_day_is_covered(self):
        day = date.today() - timedelta(days=1)
        start = int(time.mktime(day.timetuple()))
        rows = [row(start - 10, "更早")] + [row(start + i, f"第{i}条") for i in range(1500)]
        source = FakeSource(rows)
        self.assertEqual(len(transcript(source, "读书会@chatroom", day)), 1500)
        self.assertEqual(source.limits, [1000, 4000])

    def test_day_must_be_iso(self):
        with self.assertRaises(ValueError):
            parse_day("3月2日")


class DigestStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = DigestStore(self.root)

    def test_same_day_overwrites_and_newest_day_lists_first(self):
        self.store.save("读书会@chatroom", date(2026, 3, 1), "## 一句话\n旧")
        self.store.save("读书会@chatroom", date(2026, 3, 2), "## 一句话\n初稿")
        self.store.save("读书会@chatroom", date(2026, 3, 2), "## 一句话\n定稿")
        found = self.store.list()
        self.assertEqual([(d.talker, d.day, d.content) for d in found], [
            ("读书会@chatroom", "2026-03-02", "## 一句话\n定稿"),
            ("读书会@chatroom", "2026-03-01", "## 一句话\n旧"),
        ])

    def test_talker_cannot_escape_the_digest_folder(self):
        self.store.save("../../evil", date(2026, 3, 2), "内容")
        self.assertEqual([p.parent.parent for p in self.root.rglob("*.md")], [self.root])
        with self.assertRaises(ValueError):
            self.store.save("..", date(2026, 3, 2), "内容")

    def test_empty_or_oversized_is_refused(self):
        for content in ("  \n", "字" * 20001):
            with self.assertRaises(ValueError):
                self.store.save("读书会@chatroom", date(2026, 3, 2), content)


class DigestApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = create_app(keys_path=root / "keys.json", tickets_dir=root / "tickets", poll_timeout=1)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")
        )

    async def test_transcript_then_saved_digest_shows_up_and_bumps_version(self):
        talker = "demo_market@chatroom"
        taken = (await self.client.get("/api/transcript", params={"talker": talker})).json()
        self.assertEqual(taken["display_name"], "周末市集筹备群")
        # 演示消息是 5 分钟前和 2 分钟前的；刚过零点时较早那条算昨天。
        midnight = time.mktime(date.today().timetuple())
        self.assertEqual(len(taken["lines"]), sum(time.time() - ago >= midnight for ago in (300, 120)))
        self.assertRegex(taken["lines"][-1], r"^\d\d:\d\d 陈姐: 收到，我再带几个夹子")

        before = (await self.client.get("/api/digests")).json()
        self.assertEqual(before["digests"], [])
        saved = await self.client.post("/api/digest", json={"talker": talker, "content": "## 一句话\n在备市集"})
        self.assertEqual(saved.status_code, 200)
        after = (await self.client.get("/api/digests")).json()
        self.assertGreater(after["version"], before["version"])
        self.assertEqual(after["digests"][0]["content"], "## 一句话\n在备市集")
        self.assertEqual(after["digests"][0]["day"], taken["day"])

    async def test_bad_day_is_rejected(self):
        for call in (
            self.client.get("/api/transcript", params={"talker": "filehelper", "day": "昨天"}),
            self.client.post("/api/digest", json={"talker": "filehelper", "day": "2026-13-40", "content": "x"}),
        ):
            self.assertEqual((await call).status_code, 422)
        self.assertEqual((await self.client.get("/api/digests")).json()["digests"], [])


if __name__ == "__main__":
    unittest.main()
