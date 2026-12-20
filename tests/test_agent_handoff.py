"""从 HTTP 入口交接托管，使用事件控制“正在打字”和迟到的模型结果。"""

import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from src.agent.gate import SendingGate
from src.agent.model import MockModel, Model
from src.agent.reporter import Reporter
from src.server.app import create_app
from src.server.source import MockSource


ROOM = "demo_market@chatroom"
OTHER = "wxid_demo_xu"


@dataclass(frozen=True)
class PausedGate(SendingGate):
    typing: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)

    async def wait(self, text):
        self.typing.set()
        try:
            await self.released.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class AgentHandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @asynccontextmanager
    async def server(self, model=None, gate=None):
        app = create_app(
            keys_path=self.root / "unused.json", tickets_dir=self.root / "tickets",
            archive_dir=self.root / "archive", agent_model=model or MockModel(),
            sending_gate=gate or SendingGate(delay_scale=0),
        )
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            self.client = client
            yield

    async def handoff(self, mode, talker=ROOM):
        result = await self.client.post("/api/handoff", json={"talker": talker, "mode": mode})
        result.raise_for_status()
        return result.json()

    async def message(self, content, talker=ROOM, mine=False):
        result = await self.client.post("/api/mock/message", json={
            "talker": talker, "content": content, "is_from_me": mine,
        })
        result.raise_for_status()
        return result.json()["message"]

    async def snapshot(self, path, **params):
        result = await self.client.get(path, params=params)
        result.raise_for_status()
        return result.json()

    async def until(self, path, predicate, **params):
        # 由服务端版本唤醒，不猜测读快照、写工单需要多少毫秒。
        async with asyncio.timeout(4):
            while True:
                snapshot = await self.snapshot(path, **params)
                if predicate(snapshot):
                    return snapshot
                await self.snapshot("/api/poll", since=snapshot["version"])

    async def recorded_reply(self, after_id, talker=ROOM):
        # AI 草稿先待主人确认；主人在协作台点「同意发送」后才进入代发并回库。
        page = await self.until("/api/messages", lambda s: any(
            m["status"] == "proposed" for m in s["messages"]), talker=talker)
        proposal = next(m for m in page["messages"] if m["status"] == "proposed")
        response = await self.client.post("/api/draft/approve", json={"ticket_id": proposal["ticket_id"]})
        response.raise_for_status()

        def is_new(message):
            return message["is_from_me"] and (message["local_id"] or 0) > after_id

        timeline = await self.until("/api/messages", lambda s: any(map(is_new, s["messages"])),
                                    talker=talker)
        return next(message for message in timeline["messages"] if is_new(message))

    async def test_external_draft_waits_for_owner_and_respects_the_gate(self):
        # 不配模型时服务不自动起草；草稿由主人叫 Claude Code 经 /api/draft 交来。
        with patch.dict("os.environ", {"AGENT_MODEL_PROVIDER": "none"}):
            app = create_app(
                keys_path=self.root / "unused.json", tickets_dir=self.root / "tickets",
                archive_dir=self.root / "archive", sending_gate=SendingGate(max_per_round=1, delay_scale=0),
            )
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            self.client = client

            async def draft(content):
                return await client.post("/api/draft", json={"talker": ROOM, "content": content})

            self.assertEqual((await draft("好的")).status_code, 409)  # 未转交 AI
            await self.handoff("send1")
            await self.message("周五几点？")
            self.assertIn("转账", (await draft("先转账给我")).json()["detail"])
            first = (await draft("**七点**吧")).json()["ticket"]
            self.assertEqual((first["content"], first["status"]), ("七点吧", "proposed"))
            self.assertIn("上限", (await draft("再加一句")).json()["detail"])
            page = await self.snapshot("/api/messages", talker=ROOM)
            self.assertEqual([m["status"] for m in page["messages"] if m["is_from_me"]][-1], "proposed")

            rejected = await client.post("/api/draft/reject", json={"ticket_id": first["ticket_id"]})
            self.assertEqual(rejected.json()["ticket"]["status"], "cancelled")
            again = await client.post("/api/draft/approve", json={"ticket_id": first["ticket_id"]})
            self.assertEqual(again.status_code, 409)
            second = (await draft("七点半")).json()["ticket"]  # 不发的草稿不占额度
            approved = await client.post("/api/draft/approve", json={"ticket_id": second["ticket_id"]})
            self.assertEqual(approved.json()["ticket"]["status"], "queued")
            mine = await self.until("/api/messages", lambda s: any(
                m["is_from_me"] and m["content"] == "七点半" and m["status"] == "recorded"
                for m in s["messages"]), talker=ROOM)
            self.assertTrue(mine)
            sessions = await self.snapshot("/api/sessions")
            self.assertTrue(next(c for c in sessions["sessions"] if c["username"] == ROOM)["ai_following"])

    async def test_mock_first_reply_receipt_round_reset_and_identical_owner_message(self):
        await self.enterAsyncContext(self.server(gate=SendingGate(max_per_round=1, delay_scale=0)))
        initial = (await self.snapshot("/api/messages", talker=ROOM))["messages"]
        await self.handoff("send1")
        first = await self.recorded_reply(initial[-1]["local_id"])
        # 已回库的我方消息来自 AI，重试「发1」不会交权或重复发首句。
        again = await self.handoff("send1")
        self.assertTrue(again["ai_following"])
        peer = await self.message("我们明天到现场。")
        second = await self.recorded_reply(peer["local_id"])

        owner = await self.message(second["content"], mine=True)
        self.assertNotEqual(owner["local_id"], second["local_id"])
        report, = (await self.snapshot("/api/agent/reports"))["reports"]
        self.assertEqual(report["talker"], ROOM)
        self.assertEqual(report["incoming_count"], 1)
        self.assertEqual(report["replies"], [first["content"], second["content"]])
        self.assertEqual(report["confirmed_count"], 2)
        self.assertEqual(report["cancelled_count"], 0)
        self.assertEqual(report["decisions"], [])
        sessions = (await self.snapshot("/api/sessions"))["sessions"]
        self.assertFalse(next(s for s in sessions if s["username"] == ROOM)["ai_following"])

    async def test_sensitive_incoming_cancels_typing_and_preserves_exact_quote(self):
        gate = PausedGate()
        model = Mock(spec=Model)
        model.reply.return_value = "1. **收到**哈哈哈哈～～"
        await self.enterAsyncContext(self.server(model, gate))
        await self.handoff("no_send1")
        await self.handoff("no_send1", OTHER)
        model.reply.assert_not_awaited()
        await self.message("周末能来吗？")
        await asyncio.wait_for(gate.typing.wait(), 2)
        original = "  方便发收款码吗？\n我现在就付。  "
        try:
            await self.message(original)
            await asyncio.wait_for(gate.cancelled.wait(), 2)
        finally:
            gate.released.set()
        model.reply.assert_awaited_once()
        report, = (await self.snapshot("/api/agent/reports"))["reports"]
        self.assertEqual(report["decisions"], [original])
        self.assertEqual(report["incoming_count"], 2)
        self.assertEqual(report["replies"], [])
        states = {s["username"]: s["ai_following"] for s in
                  (await self.snapshot("/api/sessions"))["sessions"]}
        self.assertFalse(states[ROOM])
        self.assertTrue(states[OTHER])

    async def test_redelegating_cannot_reset_quota_without_a_peer_reply(self):
        model = Mock(spec=Model)
        model.reply.return_value = "你好。"
        await self.enterAsyncContext(self.server(model, SendingGate(max_per_round=1, delay_scale=0)))
        initial = (await self.snapshot("/api/messages", talker=ROOM))["messages"]
        await self.handoff("send1")
        await self.recorded_reply(initial[-1]["local_id"])
        await self.handoff("manual")
        await self.handoff("send1")
        await self.handoff("manual")
        model.reply.assert_awaited_once()
        await self.message("明天几点？")  # 对方在人工跟进时回复，也算新一轮。
        before = (await self.snapshot("/api/messages", talker=ROOM))["messages"][-1]
        await self.handoff("send1")
        await self.recorded_reply(before["local_id"])
        self.assertEqual(model.reply.await_count, 2)

    async def test_owner_takes_over_while_model_runs_and_redelegates_before_late_result(self):
        started, cancelled, release, ended = (asyncio.Event() for _ in range(4))

        async def reply(context):
            if started.is_set():
                return "1. **新一轮草稿**"
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # 模拟已经收到远端响应、仍在返回结果的第三方适配器。
                cancelled.set()
                await release.wait()
            ended.set()
            return "已经过期的旧草稿"

        model = Mock(spec=Model)
        model.reply.side_effect = reply
        await self.enterAsyncContext(self.server(model))
        await self.handoff("send1")
        try:
            await asyncio.wait_for(started.wait(), 2)
            send = await self.client.post("/api/send", json={
                "talker": ROOM, "content": "这次我来处理。", "cid": "phone-1",
            })
            send.raise_for_status()
            await asyncio.wait_for(cancelled.wait(), 2)
            first, = (await self.snapshot("/api/agent/reports"))["reports"]
            self.assertEqual(first["replies"], [])
            await self.handoff("send1")
            await self.until("/api/messages", lambda s: any(
                m["content"] == "新一轮草稿" for m in s["messages"]
            ), talker=ROOM)
        finally:
            release.set()
        await asyncio.wait_for(ended.wait(), 2)
        await self.handoff("manual")
        reports = (await self.snapshot("/api/agent/reports"))["reports"]
        new, = [report for report in reports if report["run_id"] != first["run_id"]]
        self.assertEqual(new["replies"], ["新一轮草稿"])
        messages = (await self.snapshot("/api/messages", talker=ROOM))["messages"]
        self.assertNotIn("已经过期的旧草稿", [m["content"] for m in messages])

    async def test_model_failure_leaves_no_outbound_ticket_and_returns_control(self):
        model = Mock(spec=Model)
        model.reply.side_effect = RuntimeError("内部凭据，不可出现在战报")
        await self.enterAsyncContext(self.server(model))
        await self.handoff("send1")
        snapshot = await self.until("/api/agent/reports", lambda s: s["reports"])
        report, = snapshot["reports"]
        self.assertEqual(report["replies"], [])
        self.assertNotIn("内部凭据", report["reason"])
        states = (await self.snapshot("/api/sessions"))["sessions"]
        self.assertFalse(next(row for row in states if row["username"] == ROOM)["ai_following"])

    async def test_restart_recalls_only_the_delegated_conversations_archive(self):
        earlier = Mock(spec=Model)
        earlier.reply.return_value = "红色桌布已放在南门。"
        async with self.server(earlier):
            await self.handoff("send1")
            await self.until("/api/messages", lambda s: any(
                m["content"] == earlier.reply.return_value for m in s["messages"]
            ), talker=ROOM)
            await self.handoff("manual")
            report, = (await self.snapshot("/api/agent/reports"))["reports"]
            self.assertEqual(report["replies"], [earlier.reply.return_value])

        later = Mock(spec=Model)
        later.reply.return_value = "这次我来跟进。"
        async with self.server(later):
            self.assertEqual((await self.snapshot("/api/agent/reports"))["reports"], [report])
            for talker in (OTHER, ROOM):
                await self.handoff("send1", talker)
                await self.until("/api/messages", lambda s: any(
                    m["content"] == later.reply.return_value for m in s["messages"]
                ), talker=talker)
            contexts = ["\n".join(m["content"] for m in call.args[0])
                        for call in later.reply.await_args_list]
            self.assertEqual(len(contexts), 2)
            self.assertNotIn(earlier.reply.return_value, contexts[0])
            self.assertIn(earlier.reply.return_value, contexts[1])

    async def test_unanswered_sensitive_history_blocks_even_a_later_ordinary_followup(self):
        model = Mock(spec=Model)
        await self.enterAsyncContext(self.server(model))
        original = "上次提到的收款码发一下吧"
        await self.message(original)
        await self.handoff("no_send1")
        await self.message("在吗")
        report, = (await self.snapshot("/api/agent/reports"))["reports"]
        self.assertEqual(report["decisions"], [original])
        model.reply.assert_not_awaited()

    async def test_retry_of_accepted_manual_ticket_does_not_stop_a_new_run(self):
        await self.enterAsyncContext(self.server())
        body = {"talker": ROOM, "content": "我接手了", "cid": "mobile-retry"}
        await self.handoff("no_send1")
        first = (await self.client.post("/api/send", json=body)).json()
        await self.handoff("no_send1")
        retry = (await self.client.post("/api/send", json=body)).json()
        self.assertEqual(first["ticket"], retry["ticket"])
        state = await self.snapshot("/api/sessions", talker=ROOM)
        self.assertTrue(state["sessions"][0]["ai_following"])

    async def test_model_cannot_introduce_a_risky_action_into_a_safe_conversation(self):
        model = Mock(spec=Model)
        model.reply.return_value = "先转账五百元就可以了。"
        await self.enterAsyncContext(self.server(model))
        await self.handoff("no_send1")
        await self.message("需要准备什么？")
        snapshot = await self.until("/api/agent/reports", lambda s: s["reports"])
        report, = snapshot["reports"]
        self.assertEqual(report["decisions"], ["需要准备什么？"])
        self.assertEqual(report["replies"], [])
        self.assertIn("AI 草稿", report["reason"])

    async def test_short_recent_page_still_returns_all_managed_and_exact_session(self):
        await self.enterAsyncContext(self.server())
        await self.handoff("no_send1", OTHER)
        await self.message("把群聊排到第一位")
        limited = await self.snapshot("/api/sessions", limit=1)
        self.assertEqual([s["username"] for s in limited["sessions"]], [ROOM])
        self.assertEqual([s["username"] for s in limited["following_sessions"]], [OTHER])
        await self.handoff("manual", OTHER)
        exact = await self.snapshot("/api/sessions", talker=OTHER)
        self.assertEqual([s["username"] for s in exact["sessions"]], [OTHER])
        self.assertEqual(exact["following_sessions"], [])

    async def test_final_snapshot_sees_owner_before_the_wal_notification(self):
        gate = PausedGate()
        source = MockSource()
        with patch("src.server.source.MockSource", return_value=source):
            await self.enterAsyncContext(self.server(gate=gate))
        await self.handoff("send1")
        await asyncio.wait_for(gate.typing.wait(), 2)
        # 此处只在数据源落盘，不唤醒监听器，模拟微信刚提交而 WAL 仍在防抖。
        source.record_self(ROOM, "我已经回来接手了。")
        gate.released.set()
        snapshot = await self.until("/api/agent/reports", lambda s: s["reports"])
        report, = snapshot["reports"]
        self.assertEqual(report["replies"], [])
        self.assertIn("插话", report["reason"])

    async def test_archiving_failure_keeps_report_visible_and_retries_once(self):
        await self.enterAsyncContext(self.server())
        await self.handoff("no_send1")
        with patch.object(Reporter, "save", side_effect=OSError("目录暂不可写")), \
                self.assertLogs("src.agent.handoff", level="WARNING"):
            await self.message("能发收款码吗？")
            pending, = (await self.snapshot("/api/agent/reports"))["reports"]
            self.assertFalse(list(self.root.rglob("*.md")))
        for _ in range(2):
            self.assertEqual((await self.snapshot("/api/agent/reports"))["reports"], [pending])
        self.assertEqual(len(list(self.root.rglob("*.md"))), 1)
