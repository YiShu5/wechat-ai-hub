"""通过加密快照、真实 WAL 通知和 HTTP 入口验证 Agent 的发送与交权。"""

import asyncio
import json
import secrets
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import httpx

from src.agent.gate import SendingGate
from src.reader.wechat_reader import message_table_name
from src.server.app import create_app
from tests.test_wechat_reader import _create_encrypted_wal_db


class FixedModel:
    async def reply(self, context):
        return "西门集合。"


class LiveAgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.storage = self.root / "wxid_owner_1234" / "db_storage"
        self.room = "test@chatroom"
        self.table = message_table_name(self.room)
        self.keys = {
            name: secrets.token_hex(32) for name in
            ("session/session.db", "message/message_0.db", "message/message_1.db")
        }
        keys_path = self.root / "keys.json"
        keys_path.write_text(json.dumps(self.keys))
        session = self.database("session/session.db")
        session.execute("CREATE TABLE SessionTable (username TEXT, summary TEXT, last_timestamp INT)")
        session.execute("INSERT INTO SessionTable VALUES (?, '西门见', 1700000000)", (self.room,))
        session.commit()
        self.original = self.shard(0)
        self.insert(self.original, 41, "以前我说过的话", mine=True)
        self.original.commit()
        app = create_app(
            keys_path=keys_path, db_storage_dir=self.storage, tickets_dir=self.root / "tickets",
            sending_gate=SendingGate(delay_scale=0), agent_model=FixedModel(),
        )
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")
        )

    def database(self, name):
        return self.enterContext(closing(_create_encrypted_wal_db(self.storage / name, self.keys[name])))

    def shard(self, number):
        conn = self.database(f"message/message_{number}.db")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.executemany("INSERT INTO Name2Id VALUES (?)", [("wxid_peer",), ("wxid_owner",)])
        conn.execute(
            f'CREATE TABLE "{self.table}" (local_id INTEGER PRIMARY KEY, server_id INT, '
            'local_type INT, create_time INT, real_sender_id INT, message_content BLOB)'
        )
        return conn

    def insert(self, conn, local_id, content, *, mine=False, timestamp=1700000000):
        conn.execute(
            f'INSERT INTO "{self.table}" VALUES (?, 0, 1, ?, ?, ?)',
            (local_id, timestamp, 2 if mine else 1, content),
        )

    async def delegate(self):
        response = await self.client.post("/api/handoff", json={"talker": self.room, "mode": "no_send1"})
        response.raise_for_status()
        self.assertTrue(response.json()["ai_following"])

    async def wait_snapshot(self, path, predicate, **params):
        # 等待同一套版本通知，覆盖快照读取与唤醒之间发生的消息变化。
        async with asyncio.timeout(8):
            while True:
                response = await self.client.get(path, params=params)
                response.raise_for_status()
                snapshot = response.json()
                if predicate(snapshot):
                    return snapshot
                response = await self.client.get("/api/poll", params={"since": snapshot["version"]})
                response.raise_for_status()

    async def test_owner_writing_same_text_in_new_shard_cancels_ai_and_returns_group(self):
        await self.delegate()
        self.insert(self.original, 42, "哪里集合？")
        self.original.commit()
        page = await self.wait_snapshot(
            "/api/messages", lambda s: any(m["status"] == "proposed" for m in s["messages"]),
            talker=self.room,
        )
        queued = [m for m in page["messages"] if m["status"] == "proposed"]
        self.assertEqual([m["content"] for m in queued], ["西门集合。"])

        # 新分库可以从较小的 local_id 重新计数，时间戳也可能早于刚刚读过的来信。
        new = self.shard(1)
        self.insert(new, 1, queued[0]["content"], mine=True, timestamp=1699999999)
        new.commit()
        summary = await self.wait_snapshot("/api/agent/reports", lambda s: bool(s["reports"]))
        report, = summary["reports"]
        self.assertEqual(report["talker"], self.room)
        self.assertEqual(report["decisions"], [])
        self.assertEqual(report["replies"], ["西门集合。"])
        self.assertEqual(report["incoming_count"], 1)
        self.assertEqual((report["cancelled_count"], report["confirmed_count"]), (1, 0))
        sessions = (await self.client.get("/api/sessions")).json()["sessions"]
        self.assertFalse(sessions[0]["ai_following"])
        final = (await self.client.get("/api/messages", params={"talker": self.room})).json()
        self.assertTrue(all(m["status"] == "recorded" for m in final["messages"]))
        repeated = [m for m in final["messages"] if m["content"] == "西门集合。"]
        self.assertEqual(len(repeated), 1)
        self.assertTrue(repeated[0]["is_from_me"])

    async def test_sensitive_message_outside_chat_page_still_trips_gate(self):
        await self.delegate()
        original = "  帮我收款。\n这是原话。  "
        self.insert(self.original, 42, original)
        # 同一事务、同一秒到达，敏感消息在最近 200 条聊天记录的范围之外。
        for local_id in range(43, 245):
            self.insert(self.original, local_id, "普通跟帖")
        self.original.commit()
        summary = await self.wait_snapshot("/api/agent/reports", lambda s: bool(s["reports"]))
        report, = summary["reports"]
        self.assertEqual(report["decisions"], [original])
        self.assertEqual(report["replies"], [])
        self.assertEqual(report["confirmed_count"], 0)
        sessions = (await self.client.get("/api/sessions")).json()["sessions"]
        self.assertFalse(sessions[0]["ai_following"])
