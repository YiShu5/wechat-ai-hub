"""通过 FastAPI 的 HTTP 接口验证长轮询、乐观发送与转交。"""

import asyncio
import itertools
import json
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from src.server.app import create_app
from src.server.source import MockSource
from tests.test_wechat_reader import _create_encrypted_wal_db


class ServerApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def client(
        self, poll_timeout: float = 5, db_storage_dir: Path | None = None
    ) -> httpx.AsyncClient:
        app = create_app(
            keys_path=self.root / "keys.json",
            db_storage_dir=db_storage_dir,
            tickets_dir=self.root / "tickets",
            poll_timeout=poll_timeout,
        )
        await self.enterAsyncContext(app.router.lifespan_context(app))
        return await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")
        )

    async def test_root_serves_web_homepage_and_assets(self):
        client = await self.client()
        web = Path(__file__).resolve().parents[1] / "web"
        for url, filename in (("/", "index.html"), ("/app.js", "app.js")):
            with self.subTest(url=url):
                response = await client.get(url)
                response.raise_for_status()
                self.assertEqual(response.content, (web / filename).read_bytes())

    async def test_mock_message_updates_timeline_and_wakes_all_waiters(self):
        client = await self.client()
        before = (await client.get("/api/sessions")).json()
        self.assertEqual(before["mode"], "mock")
        self.assertLess(abs(before["version"] - time.time_ns() // 1_000_000), 60_000)
        session = next(row for row in before["sessions"] if row["username"] == "filehelper")
        self.assertFalse(session["ai_following"])

        polls = [
            asyncio.create_task(client.get("/api/poll", params={"since": before["version"]}))
            for _ in range(2)
        ]
        done, _ = await asyncio.wait(polls, timeout=0.04)
        self.assertFalse(done, "版本相同时，两个请求都应该挂起")
        body = {"talker": "filehelper", "content": "刚把明天的会议时间发过来了。"}
        result = await client.post("/api/mock/message", json=body)
        result.raise_for_status()
        after = result.json()
        self.assertGreater(after["version"], before["version"])
        for poll in await asyncio.wait_for(asyncio.gather(*polls), timeout=1.5):
            self.assertEqual(poll.json()["version"], after["version"])
            self.assertTrue(poll.json()["changed"])

        sessions = (await client.get("/api/sessions")).json()
        updated = next(row for row in sessions["sessions"] if row["username"] == "filehelper")
        self.assertEqual(updated["summary"], body["content"])
        self.assertEqual(updated["unread_count"], session["unread_count"] + 1)
        messages = (await client.get("/api/messages", params={"talker": "filehelper"})).json()
        self.assertEqual(messages["version"], sessions["version"])
        self.assertEqual(messages["messages"][-1]["content"], body["content"])
        self.assertFalse(messages["messages"][-1]["is_from_me"])

    async def test_poll_timeout_keeps_version_and_reconnect_resynchronizes(self):
        client = await self.client(poll_timeout=0.15)
        current = (await client.get("/api/sessions")).json()["version"]
        start = time.monotonic()
        unchanged = await asyncio.wait_for(client.get("/api/poll", params={"since": current}), 2)
        self.assertGreaterEqual(time.monotonic() - start, 0.12)
        self.assertEqual(unchanged.json()["version"], current)
        self.assertFalse(unchanged.json()["changed"])

        incoming = (await client.post("/api/mock/message")).json()
        self.assertEqual(incoming["message"]["talker"], "filehelper")
        self.assertTrue(incoming["message"]["content"])
        for since in (current, incoming["version"] + 1000):
            polled = (await client.get("/api/poll", params={"since": since})).json()
            self.assertEqual(polled["version"], incoming["version"])
            self.assertTrue(polled["changed"])

    async def test_live_wal_write_wakes_poll_and_snapshot_shows_change(self):
        db_storage = self.root / "db_storage"
        key = secrets.token_hex(32)
        (self.root / "keys.json").write_text(json.dumps({"session/session.db": key}))
        connection = _create_encrypted_wal_db(db_storage / "session" / "session.db", key)
        self.addCleanup(connection.close)
        connection.execute(
            "CREATE TABLE SessionTable (username TEXT, summary TEXT, last_timestamp INTEGER)"
        )
        connection.execute(
            "INSERT INTO SessionTable VALUES (?, ?, ?)", ("filehelper", "九点出发。", 1700000000)
        )
        connection.commit()
        client = await self.client(db_storage_dir=db_storage)
        before = (await client.get("/api/sessions")).json()
        self.assertEqual(before["mode"], "live")
        self.assertEqual(before["sessions"][0]["summary"], "九点出发。")
        injection = await client.post("/api/mock/message")
        self.assertIn(injection.status_code, (403, 404, 409))

        poll = asyncio.create_task(client.get("/api/poll", params={"since": before["version"]}))
        done, _ = await asyncio.wait([poll], timeout=0.04)
        self.assertFalse(done)
        connection.execute("UPDATE SessionTable SET summary = ?", ("已经到西门了。",))
        connection.commit()
        changed = (await asyncio.wait_for(poll, timeout=2)).json()
        self.assertTrue(changed["changed"])
        self.assertGreater(changed["version"], before["version"])
        after = (await client.get("/api/sessions")).json()
        self.assertEqual(after["sessions"][0]["summary"], "已经到西门了。")

    async def test_parallel_sends_and_retry_share_one_optimistic_message(self):
        client = await self.client()
        before = (await client.get("/api/sessions")).json()["version"]
        body = {"talker": "filehelper", "cid": "phone-8b23", "content": "我三点到现场。"}
        results = await asyncio.gather(*(client.post("/api/send", json=body) for _ in range(6)))
        for result in results:
            self.assertEqual(result.status_code, 200)
        tickets = [result.json()["ticket"] for result in results]
        self.assertEqual(len({ticket["ticket_id"] for ticket in tickets}), 1)
        self.assertEqual(tickets[0]["status"], "queued")
        version = results[0].json()["version"]
        self.assertEqual({result.json()["version"] for result in results}, {version})
        self.assertGreater(version, before)
        retry = (await client.post("/api/send", json=body)).json()
        self.assertEqual(retry["ticket"], tickets[0])
        self.assertEqual(retry["version"], version)

        conflict = await client.post("/api/send", json={**body, "content": "改成四点。"})
        self.assertEqual(conflict.status_code, 409)
        messages = (await client.get("/api/messages", params={"talker": body["talker"]})).json()
        self.assertEqual(messages["version"], version)
        matches = [row for row in messages["messages"] if row.get("cid") == body["cid"]]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["content"], body["content"])
        self.assertEqual(matches[0]["status"], "queued")
        self.assertTrue(matches[0]["is_from_me"])

    async def test_limit_one_tracks_interleaved_messages_within_one_millisecond(self):
        second = 1_700_000_000
        nanoseconds = itertools.count(second * 1_000_000_000, 1_000)
        self.enterContext(patch.object(time, "time", return_value=second))
        self.enterContext(patch.object(time, "time_ns", side_effect=nanoseconds))
        client = await self.client()
        query = {"talker": "filehelper", "limit": 1}
        previous = (await client.get("/api/messages", params=query)).json()["version"]
        steps = [
            ("/api/send", {"content": "明天几点集合？", "cid": "one"}),
            ("/api/mock/message", {"content": "九点在西门集合。"}),
            ("/api/send", {"content": "好，我会准时到。", "cid": "two"}),
        ]
        for path, fields in steps:
            with self.subTest(path=path, content=fields["content"]):
                response = await client.post(path, json={"talker": "filehelper", **fields})
                response.raise_for_status()
                version = response.json()["version"]
                self.assertGreater(version, previous)
                previous = version
                page = (await client.get("/api/messages", params=query)).json()
                self.assertEqual(page["version"], version)
                self.assertEqual([row["content"] for row in page["messages"]], [fields["content"]])
                self.assertEqual(page["messages"][0]["timestamp"], second)

    async def test_message_received_during_snapshot_keeps_old_cursor_refreshable(self):
        client = await self.client()
        query = {"talker": "filehelper"}
        before = (await client.get("/api/messages", params=query)).json()
        captured = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        read_messages = MockSource.get_recent_messages

        def pause_after_read(source, *args, **kwargs):
            rows = read_messages(source, *args, **kwargs)
            loop.call_soon_threadsafe(captured.set)
            if not release.wait(timeout=3):
                raise TimeoutError("测试未及时释放快照读取线程")
            return rows

        with patch.object(MockSource, "get_recent_messages", pause_after_read):
            read = asyncio.create_task(client.get("/api/messages", params=query))
            try:
                await asyncio.wait_for(captured.wait(), timeout=2)
                incoming = (await client.post("/api/mock/message")).json()
            finally:
                release.set()
            stale = (await read).json()

        self.assertEqual(stale["messages"], before["messages"])
        self.assertEqual(stale["version"], before["version"])
        result = await asyncio.wait_for(
            client.get("/api/poll", params={"since": stale["version"]}), timeout=1
        )
        self.assertTrue(result.json()["changed"])
        self.assertEqual(result.json()["version"], incoming["version"])
        fresh = (await client.get("/api/messages", params=query)).json()
        self.assertEqual(fresh["messages"][-1], incoming["message"])

    async def test_handoff_changes_mode_and_returns_to_manual_idempotently(self):
        client = await self.client()
        other = {"talker": "wxid_demo_xu", "mode": "send1"}
        previous = (await client.post("/api/handoff", json=other)).json()["version"]
        for mode in ("no_send1", "send1", "manual"):
            with self.subTest(mode=mode):
                expected_mode = None if mode == "manual" else mode
                body = {"talker": "filehelper", "mode": mode}
                handoff = (await client.post("/api/handoff", json=body)).json()
                self.assertEqual(handoff["ai_following"], expected_mode is not None)
                self.assertEqual(handoff["handoff_mode"], expected_mode)
                self.assertGreater(handoff["version"], previous)
                previous = handoff["version"]
                retry = (await client.post("/api/handoff", json=body)).json()
                self.assertEqual(retry["version"], previous)
                sessions = (await client.get("/api/sessions")).json()
                self.assertEqual(sessions["version"], previous)
                modes = {"filehelper": expected_mode, other["talker"]: other["mode"]}
                for row in sessions["sessions"]:
                    expected = modes.get(row["username"])
                    self.assertEqual(row["ai_following"], expected is not None)
                    self.assertEqual(row["handoff_mode"], expected)

    async def test_invalid_requests_leave_version_unchanged(self):
        client = await self.client()
        before = (await client.get("/api/sessions")).json()["version"]
        cases = [
            ("GET", "/api/messages", {}, 422),
            ("GET", "/api/poll", {"params": {"since": "昨天"}}, 422),
            ("POST", "/api/send", {"json": {"talker": "filehelper", "content": "到了"}}, 422),
            ("POST", "/api/handoff", {"json": {"talker": "filehelper", "mode": "later"}}, 422),
            ("POST", "/api/mock/message", {"json": {"talker": "不存在", "content": "到了"}}, 404),
        ]
        for method, path, options, expected_status in cases:
            with self.subTest(method=method, path=path):
                response = await client.request(method, path, **options)
                self.assertEqual(response.status_code, expected_status)
        self.assertEqual((await client.get("/api/sessions")).json()["version"], before)
