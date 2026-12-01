"""HTTP 入队、独立 worker 连接、SQLCipher 快照回执与客户端长轮询的联调。"""

import asyncio
import json
import secrets
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import httpx

from src.reader import WeChatReader, message_table_name
from src.rpa.desktop import MacDesktop
from src.rpa.idle_gate import IdleGate
from src.rpa.sender import Sender
from src.rpa.ticket import TicketQueue
from src.server.app import create_app
from src.server.store import Store
from tests.test_wechat_reader import _create_encrypted_wal_db


class RpaFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        storage = root / "wxid_flow_1234" / "db_storage"
        self.tickets = root / "tickets"
        keys = root / "keys.json"
        key = secrets.token_hex(32)
        keys.write_text(json.dumps({"default": key}), encoding="utf-8")

        def database(relative):
            return self.enterContext(closing(_create_encrypted_wal_db(storage / relative, key)))

        contact = database("contact/contact.db")
        contact.execute("CREATE TABLE contact (username TEXT, nick_name TEXT)")
        contact.execute("INSERT INTO contact VALUES ('filehelper', '文件传输助手')")
        contact.commit()
        session = database("session/session.db")
        session.execute("CREATE TABLE SessionTable (username TEXT, last_timestamp INT)")
        session.execute("INSERT INTO SessionTable VALUES ('filehelper', 0)")
        session.commit()
        self.message_db = database("message/message_0.db")
        self.table = message_table_name("filehelper")
        self.message_db.execute(
            f'CREATE TABLE "{self.table}" (local_id INTEGER PRIMARY KEY, local_type INT, '
            'create_time INT, is_sender INT, message_content TEXT)'
        )
        self.message_db.commit()
        self.reader = WeChatReader(storage, keys)
        self.desktop = Mock(spec=MacDesktop)
        self.gate = Mock(spec=IdleGate)
        self.app = create_app(keys_path=keys, db_storage_dir=storage, tickets_dir=self.tickets)

    async def asyncSetUp(self):
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1"
        ))
        path = Store.account_path(self.tickets, self.reader.db_storage_dir)
        self.queue = TicketQueue(self.enterContext(closing(Store(path))))

    async def post_ticket(self, body):
        response = await self.client.post("/api/send", json=body)
        response.raise_for_status()
        return response.json()

    async def timeline(self, talker):
        response = await self.client.get("/api/messages", params={"talker": talker})
        response.raise_for_status()
        return response.json()["messages"]

    async def test_click_stays_taken_until_own_message_is_in_encrypted_wal(self):
        body = {"talker": "filehelper", "content": "下午三点到", "cid": "flow-once"}
        first = (await self.post_ticket(body))["ticket"]
        self.assertEqual(first["status"], "queued")
        clicked = asyncio.Event()
        loop = asyncio.get_running_loop()

        def click(window, title, content, checkpoint, before_click):
            checkpoint()
            before_click()
            loop.call_soon_threadsafe(clicked.set)

        self.desktop.send.side_effect = click
        sender = Sender(self.reader, self.desktop, self.gate, dry_run=False, receipt_timeout=5)
        worker = asyncio.create_task(asyncio.to_thread(self.queue.run_one, sender.execute))
        try:
            await asyncio.wait_for(clicked.wait(), timeout=5)
            self.assertEqual((await self.timeline("filehelper"))[0]["status"], "taken")
            self.message_db.execute(
                f'INSERT INTO "{self.table}" VALUES (1, 1, ?, 1, ?)',
                (int(time.time()), body["content"]),
            )
            self.message_db.commit()
        finally:
            result = await worker
        self.assertEqual(result["status"], "delivered")
        retry = (await self.post_ticket(body))["ticket"]
        self.assertEqual(retry["ticket_id"], first["ticket_id"])
        self.assertEqual(retry["status"], "delivered")
        self.assertIsNone(self.queue.run_one(sender.execute))
        self.desktop.send.assert_called_once()
        [recorded] = await self.timeline("filehelper")
        self.assertEqual(recorded["status"], "recorded")
        self.assertEqual(recorded["content"], body["content"])
        self.assertTrue(recorded["is_from_me"])

    async def test_blocked_worker_wakes_poll_without_wechat_wal_change(self):
        body = {"talker": "wxid_friend", "content": "这一条应被拦截", "cid": "flow-blocked"}
        queued = await self.post_ticket(body)
        sender = Sender(self.reader, self.desktop, self.gate, dry_run=False)
        poll = asyncio.create_task(self.client.get("/api/poll", params={"since": queued["version"]}))
        done, _ = await asyncio.wait([poll], timeout=0.08)
        self.assertFalse(done)
        result = await asyncio.to_thread(self.queue.run_one, sender.execute)
        self.assertEqual(result["status"], "blocked")
        response = await asyncio.wait_for(poll, timeout=3)
        response.raise_for_status()
        self.assertTrue(response.json()["changed"])
        self.assertGreater(response.json()["version"], queued["version"])
        [ticket] = await self.timeline(body["talker"])
        self.assertEqual((ticket["cid"], ticket["status"]), (body["cid"], "blocked"))
        self.assertEqual(self.desktop.mock_calls, [])
        self.gate.wait.assert_not_called()
