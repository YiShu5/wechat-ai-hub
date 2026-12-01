"""本机单进程 FastAPI 服务。所有客户端共享同一个版本号。"""

import asyncio
import time
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from src.reader import WeChatReader
from src.server.models import (
    HandoffRequest,
    HandoffResult,
    Identifier,
    Message,
    MessagesResult,
    MockRequest,
    MockResult,
    PollResult,
    SendRequest,
    SendResult,
    Session,
    SessionsResult,
)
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
    writes: asyncio.Lock = field(default_factory=asyncio.Lock)


def create_app(
    *,
    keys_path: Path = PROJECT_ROOT / "keys.json",
    db_storage_dir: Path | None = None,
    tickets_dir: Path = PROJECT_ROOT / "tickets",
    poll_timeout: float = 25.0,
) -> FastAPI:
    if not 0 < poll_timeout <= 25:
        raise ValueError("长轮询超时必须大于 0 秒且不超过 25 秒")
    hub: Hub

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal hub
        clock = VersionClock()
        with open_source(Path(keys_path), db_storage_dir, clock.bump) as source:
            path: str | Path = ":memory:"
            if isinstance(source, WeChatReader):
                path = Store.account_path(tickets_dir, source.db_storage_dir)
            with closing(Store(path)) as store:
                hub = Hub(source, store, clock)
                if path == ":memory:":
                    yield
                    return

                # SQLite 的 data_version 仅因其他连接提交而变化，能看到独立 RPA 进程的回执。
                async def watch_tickets(version: int) -> None:
                    while True:
                        await asyncio.sleep(0.25)
                        current = await run_in_threadpool(store.data_version)
                        if current != version:
                            version = current
                            clock.bump()

                watcher = asyncio.create_task(watch_tickets(store.data_version()))
                try:
                    yield
                finally:
                    watcher.cancel()
                    with suppress(asyncio.CancelledError):
                        await watcher

    app = FastAPI(title="WeChat AI Hub", lifespan=lifespan)

    @app.get("/api/sessions")
    async def sessions(limit: PageSize = 50) -> SessionsResult:
        # 快照读取期间可能又收到新消息。用读之前的游标，下一轮 poll 才能发现它。
        version = hub.clock.version
        rows = await run_in_threadpool(hub.source.get_sessions, limit=limit)
        following = await run_in_threadpool(hub.store.following)
        return SessionsResult(
            version=version,
            mode="mock" if isinstance(hub.source, MockSource) else "live",
            sessions=[
                Session(
                    **asdict(row),
                    ai_following=row.username in following,
                    handoff_mode=following.get(row.username),
                )
                for row in rows
            ],
        )

    @app.get("/api/messages")
    async def messages(talker: Identifier, limit: PageSize = 30) -> MessagesResult:
        version = hub.clock.version
        rows = await run_in_threadpool(
            hub.source.get_recent_messages, talker, limit=limit, ascending=True
        )
        timeline: list[tuple[int, Message]] = []
        for row in rows:
            # 真实快照只有秒精度，同秒时保留 Reader 顺序，并排在该秒的待发工单前。
            timestamp_ns = row.timestamp_ns if isinstance(row, MockMessage) else row.timestamp * 10**9
            timeline.append((timestamp_ns, Message.model_validate(row, from_attributes=True)))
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

    @app.get("/api/poll")
    async def poll(since: Annotated[int, Query(ge=0)]) -> PollResult:
        return await hub.clock.poll(since, poll_timeout)

    @app.post("/api/send")
    async def send(body: SendRequest) -> SendResult:
        # 将提交与通知排在一起，确保并发重试拿到同一张工单和已更新的版本。
        async with hub.writes:
            try:
                ticket, created = await run_in_threadpool(
                    hub.store.enqueue, body.talker, body.content, body.cid
                )
            except CidConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            if created:
                hub.clock.bump()
            return SendResult(version=hub.clock.version, ticket=ticket)

    @app.post("/api/handoff")
    async def handoff(body: HandoffRequest) -> HandoffResult:
        mode = None if body.mode == "manual" else body.mode
        async with hub.writes:
            if await run_in_threadpool(hub.store.handoff, body.talker, mode):
                hub.clock.bump()
            return HandoffResult(
                version=hub.clock.version, ai_following=mode is not None, handoff_mode=mode
            )

    @app.post("/api/mock/message")
    async def mock_message(body: MockRequest = MockRequest()) -> MockResult:
        if not isinstance(hub.source, MockSource):
            raise HTTPException(404, "模拟来信仅在 Mock 模式下可用")
        try:
            message = hub.source.receive(body.talker, body.content)
        except KeyError as exc:
            raise HTTPException(404, "未找到该演示会话") from exc
        hub.clock.bump()
        return MockResult(
            version=hub.clock.version,
            message=Message.model_validate(message, from_attributes=True),
        )

    app.mount("/", StaticFiles(directory=PROJECT_ROOT / "web", html=True), name="web")
    return app


app = create_app()
