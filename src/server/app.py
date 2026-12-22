"""本机单进程 FastAPI 服务。所有客户端共享同一个版本号。"""

import asyncio
import time
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated
from weakref import WeakValueDictionary

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from src.agent.gate import SendingGate
from src.agent.handoff import DraftRejected, HandoffAgent
from src.agent.model import Model, model_from_env
from src.agent.reporter import Reporter
from src.reader import SessionSummary, WeChatReader
from src.server.models import (
    Digest,
    DigestRequest,
    DigestsResult,
    DraftDecision,
    DraftRequest,
    HandoffRequest,
    HandoffResult,
    Identifier,
    Message,
    MessagesResult,
    MockRequest,
    MockResult,
    PollResult,
    ReportsResult,
    SendRequest,
    SendResult,
    Session,
    SessionsResult,
    TranscriptResult,
)
from src.server.digest import DigestStore, parse_day, transcript
from src.server.emoji import MD5, EmojiStore, media_type, parse_emoji
from src.server.images import ImageStore, image_size, load_image_key
from src.server.source import MockMessage, MockSource, open_source
from src.server.store import CidConflict, Store

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PageSize = Annotated[int, Query(ge=1, le=200)]


class VersionClock:
    """只在事件循环线程操作。每个事件负责唤醒等候同一代版本的全部请求。"""

    def __init__(self) -> None:
        self.version = time.time_ns() // 1_000_000
        self._event = asyncio.Event()

    def bump(self) -> None:
        self.version = max(self.version + 1, time.time_ns() // 1_000_000)
        self._event.set()
        self._event = asyncio.Event()

    async def poll(self, since: int, timeout: float) -> PollResult:
        if since == self.version:
            # 等待之前没有让出事件循环，即使下一刻收到通知也不会漏掉。
            try:
                async with asyncio.timeout(timeout):
                    await self._event.wait()
            except TimeoutError:
                pass
        return PollResult(version=self.version, changed=since != self.version)


@dataclass
class Hub:
    source: MockSource | WeChatReader
    store: Store
    clock: VersionClock
    agent: HandoffAgent
    emoji: EmojiStore
    images: ImageStore
    digests: DigestStore
    writes: WeakValueDictionary[str, asyncio.Lock] = field(default_factory=WeakValueDictionary)

    def write_lock(self, talker: str) -> asyncio.Lock:
        # 只有同一会话的 HTTP 操作需要排序，读取其他群的交接快照不阻塞主人接手。
        return self.writes.setdefault(talker, asyncio.Lock())


def create_app(
    *,
    keys_path: Path = PROJECT_ROOT / "keys.json",
    db_storage_dir: Path | None = None,
    tickets_dir: Path = PROJECT_ROOT / "tickets",
    archive_dir: Path | None = None,
    sending_gate: SendingGate | None = None,
    agent_model: Model | None = None,
    poll_timeout: float = 25.0,
) -> FastAPI:
    if not 0 < poll_timeout <= 25:
        raise ValueError("长轮询超时必须大于 0 秒且不超过 25 秒")
    hub: Hub

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal hub
        clock = VersionClock()
        agent = None

        def on_source_change() -> None:
            clock.bump()
            if agent is not None:
                agent.notify()

        with open_source(Path(keys_path), db_storage_dir, on_source_change) as source:
            path: str | Path = ":memory:"
            account = "mock"
            images = ImageStore(None, None)
            if isinstance(source, WeChatReader):
                path = Store.account_path(tickets_dir, source.db_storage_dir)
                account = path.stem
                images = ImageStore(source.db_storage_dir.parent / "msg" / "attach",
                                    load_image_key(tickets_dir / "image_key.json"))
            with closing(Store(path)) as store:
                reporter = Reporter((archive_dir or tickets_dir / "archives") / account)
                agent = HandoffAgent(
                    # 真实账号默认不自动起草（不写假回复），草稿由主人叫 Claude Code 交来。
                    source, store,
                    agent_model or model_from_env("mock" if isinstance(source, MockSource) else "none"),
                    sending_gate or SendingGate.from_env(),
                    reporter, clock.bump, source.record_self if isinstance(source, MockSource) else None,
                )
                hub = Hub(source, store, clock, agent, EmojiStore(tickets_dir / "media" / "emoji"), images,
                          DigestStore(tickets_dir / "digests" / account))
                agent.start()

                # SQLite 的 data_version 仅因其他连接提交而变化，能看到独立 RPA 进程的回执。
                async def watch_tickets(version: int) -> None:
                    while True:
                        await asyncio.sleep(0.25)
                        current = await run_in_threadpool(store.data_version)
                        if current != version:
                            version = current
                            clock.bump()

                watcher = (
                    None
                    if path == ":memory:"
                    else asyncio.create_task(watch_tickets(store.data_version()))
                )
                try:
                    yield
                finally:
                    if watcher is not None:
                        watcher.cancel()
                        with suppress(asyncio.CancelledError):
                            await watcher
                    await agent.close()

    app = FastAPI(title="WeChat AI Hub", lifespan=lifespan)

    @app.get("/api/sessions")
    async def sessions(limit: PageSize = 50, talker: Identifier | None = None) -> SessionsResult:
        # 快照读取期间可能又收到新消息。用读之前的游标，下一轮 poll 才能发现它。
        version = hub.clock.version
        rows = await run_in_threadpool(
            hub.source.get_sessions, limit=limit, talkers=[talker] if talker else None
        )
        following = hub.store.following()

        def session(row: SessionSummary) -> Session:
            return Session(**asdict(row), ai_following=row.username in following,
                           handoff_mode=following.get(row.username))

        recent = [session(row) for row in rows]
        managed = [row for row in recent if row.ai_following]
        missing = list(following.keys() - {row.username for row in managed})
        if missing:
            older = await run_in_threadpool(hub.source.get_sessions, limit=len(missing), talkers=missing)
            managed.extend(session(row) for row in older)
            # 微信会话即使被移出列表，主人仍能从 Agent 页收回托管权。
            for username in set(missing) - {row.username for row in older}:
                managed.append(session(SessionSummary(
                    username, username, "", 0, 0, username.endswith("@chatroom")
                )))
        return SessionsResult(
            version=version,
            mode="mock" if isinstance(hub.source, MockSource) else "live",
            sessions=recent, following_sessions=managed,
        )

    @app.get("/api/messages")
    async def messages(talker: Identifier, limit: PageSize = 30) -> MessagesResult:
        version = hub.clock.version
        rows = await run_in_threadpool(
            hub.source.get_recent_messages, talker, limit=limit, ascending=True
        )
        # 查找附件要碰磁盘，放到线程里做。
        references = await run_in_threadpool(lambda: [hub.images.reference(row) for row in rows])
        timeline: list[tuple[int, Message]] = []
        for row, image_id in zip(rows, references):
            # 真实快照只有秒精度，同秒时保留 Reader 顺序，并排在该秒的待发工单前。
            timestamp_ns = row.timestamp_ns if isinstance(row, MockMessage) else row.timestamp * 10**9
            message = Message.model_validate(row, from_attributes=True)
            if row.msg_type == 47 and (emoji := parse_emoji(row.content)):
                hub.emoji.remember(emoji)
                # 表情只给前端 md5 与尺寸；原始 XML 不再下发。
                message = message.model_copy(update={
                    "content": f"[表情] {emoji.desc}" if emoji.desc else "[表情]",
                    "emoji_md5": emoji.md5, "emoji_width": emoji.width, "emoji_height": emoji.height,
                })
            elif row.msg_type & 0xFFFFFFFF == 3:
                # 图片 XML 带着 CDN 地址和密钥，同样不下发。
                width, height = image_size(row.content) or (None, None)
                message = message.model_copy(update={
                    "content": "[图片]", "image_id": image_id,
                    "image_width": width, "image_height": height,
                })
            timeline.append((timestamp_ns, message))
        tickets = await run_in_threadpool(hub.store.pending, talker, limit)
        for ticket in tickets:
            queued = Message(
                **ticket,
                sender=hub.source.self_wxid or "",
                sender_name="我",
                is_from_me=True,
                msg_type=1,
            )
            timeline.append((ticket["created_ns"], queued))
        # 两端各取最近 limit 条，归并后再截取。
        timeline.sort(key=lambda entry: entry[0])
        return MessagesResult(version=version, messages=[msg for _, msg in timeline[-limit:]])

    @app.get("/api/emoji/{md5}")
    async def emoji(md5: str) -> Response:
        if not MD5.fullmatch(md5):
            raise HTTPException(404, "无效的表情编号")
        data = await run_in_threadpool(hub.emoji.get, md5)
        if data is None:
            raise HTTPException(404, "表情暂不可用")
        return Response(data, media_type=media_type(data),
                        headers={"Cache-Control": "private, max-age=31536000, immutable"})

    @app.get("/api/image/{chat}/{month}/{name}")
    async def image(chat: str, month: str, name: str, full: bool = False) -> Response:
        found = await run_in_threadpool(hub.images.get, chat, month, name, full)
        if found is None:
            raise HTTPException(404, "图片暂不可用")
        data, exact = found
        # 退回的那一档不能缓存：之后在微信里点开原图，网页就该换成大图。
        cache = "private, max-age=31536000, immutable" if exact else "no-store"
        return Response(data, media_type=media_type(data),
                        headers={"Cache-Control": cache, "X-Image-Exact": str(int(exact))})

    @app.get("/api/poll")
    async def poll(since: Annotated[int, Query(ge=0)]) -> PollResult:
        return await hub.clock.poll(since, poll_timeout)

    @app.post("/api/send")
    async def send(body: SendRequest) -> SendResult:
        # 将提交与通知排在一起，确保并发重试拿到同一张工单和已更新的版本。
        async with hub.write_lock(body.talker):
            try:
                ticket = hub.agent.submit_manual(body.talker, body.content, body.cid)
            except CidConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            return SendResult(version=hub.clock.version, ticket=ticket)

    @app.post("/api/draft")
    async def draft(body: DraftRequest) -> SendResult:
        async with hub.write_lock(body.talker):
            try:
                ticket = hub.agent.submit_draft(body.talker, body.content)
            except DraftRejected as exc:
                raise HTTPException(409, str(exc)) from exc
            return SendResult(version=hub.clock.version, ticket=ticket)

    @app.post("/api/draft/approve")
    async def approve_draft(body: DraftDecision) -> SendResult:
        ticket = hub.agent.approve(body.ticket_id)
        if ticket is None:
            raise HTTPException(409, "这条草稿已处理过，或托管已结束")
        return SendResult(version=hub.clock.version, ticket=ticket)

    @app.post("/api/draft/reject")
    async def reject_draft(body: DraftDecision) -> SendResult:
        ticket = hub.agent.reject(body.ticket_id)
        if ticket is None:
            raise HTTPException(409, "这条草稿已处理过")
        return SendResult(version=hub.clock.version, ticket=ticket)

    @app.post("/api/handoff")
    async def handoff(body: HandoffRequest) -> HandoffResult:
        async with hub.write_lock(body.talker):
            try:
                mode = await hub.agent.set_mode(body.talker, body.mode)
            except KeyError as exc:
                raise HTTPException(404, "未找到该会话") from exc
            return HandoffResult(
                version=hub.clock.version, ai_following=mode is not None, handoff_mode=mode
            )

    @app.get("/api/agent/reports")
    async def reports() -> ReportsResult:
        version = hub.clock.version
        return ReportsResult(version=version, reports=await run_in_threadpool(hub.agent.reports))

    @app.get("/api/transcript")
    async def day_transcript(talker: Identifier, day: str | None = None) -> TranscriptResult:
        """某会话某一天（本机时区，默认今天）的全部消息，压成一行一条，供 AI 写日报。"""
        try:
            which = parse_day(day)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        lines = await run_in_threadpool(transcript, hub.source, talker, which)
        named = await run_in_threadpool(hub.source.get_sessions, 1, talkers=[talker])
        return TranscriptResult(
            talker=talker, display_name=named[0].display_name if named else talker,
            day=which.isoformat(), lines=lines,
        )

    @app.get("/api/digests")
    async def digests() -> DigestsResult:
        version = hub.clock.version
        rows = await run_in_threadpool(hub.digests.list)
        return DigestsResult(version=version, digests=[Digest(**asdict(row)) for row in rows])

    @app.post("/api/digest")
    async def save_digest(body: DigestRequest) -> Digest:
        try:
            saved = await run_in_threadpool(
                hub.digests.save, body.talker, parse_day(body.day), body.content
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        hub.clock.bump()
        return Digest(**asdict(saved))

    @app.post("/api/mock/message")
    async def mock_message(body: MockRequest = MockRequest()) -> MockResult:
        if not isinstance(hub.source, MockSource):
            raise HTTPException(404, "模拟来信仅在 Mock 模式下可用")
        try:
            append = hub.source.record_self if body.is_from_me else hub.source.receive
            message = append(body.talker, body.content)
        except KeyError as exc:
            raise HTTPException(404, "未找到该演示会话") from exc
        run = hub.agent.runs.get(body.talker)
        if run:
            hub.agent.notify()
            await hub.agent.refresh(run)
        hub.clock.bump()
        return MockResult(
            version=hub.clock.version,
            message=Message.model_validate(message, from_attributes=True),
        )

    app.mount("/", StaticFiles(directory=PROJECT_ROOT / "web", html=True), name="web")
    return app


app = create_app()
