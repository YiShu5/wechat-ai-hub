"""HTTP 接口的数据格式，时间戳沿用 Reader 的秒，version 使用毫秒。"""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from src.agent.reporter import RunReport
from src.reader import SessionSummary
from src.rpa.ticket import TicketStatus

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Content = Annotated[str, Field(pattern=r"\S")]
HandoffMode = Literal["send1", "no_send1"]


class SendRequest(BaseModel):
    talker: Identifier
    content: Content
    cid: Identifier


class DraftRequest(BaseModel):
    talker: Identifier
    content: Content


class DraftDecision(BaseModel):
    ticket_id: int


class DigestRequest(BaseModel):
    talker: Identifier
    day: str | None = None
    content: Content


class HandoffRequest(BaseModel):
    talker: Identifier
    mode: HandoffMode | Literal["manual"]


class MockRequest(BaseModel):
    talker: Identifier = "filehelper"
    content: Content = "刚确认好了，明天九点在西门碰面。"
    is_from_me: bool = False


@dataclass(frozen=True)
class Session(SessionSummary):
    ai_following: bool
    handoff_mode: HandoffMode | None


class Ticket(BaseModel):
    ticket_id: int
    talker: str
    content: str
    cid: str
    status: TicketStatus | Literal["cancelled", "recorded"]
    timestamp: int


class Message(BaseModel):
    talker: str
    sender: str
    sender_name: str
    content: str
    timestamp: int
    is_from_me: bool
    msg_type: int
    local_id: int | None = None
    server_id: int | None = None
    source_db: str | None = None
    cid: str | None = None
    ticket_id: int | None = None
    status: Literal["recorded"] | TicketStatus = "recorded"
    emoji_md5: str | None = None
    emoji_width: int | None = None
    emoji_height: int | None = None
    image_id: str | None = None
    image_width: int | None = None
    image_height: int | None = None


class PollResult(BaseModel):
    version: int
    changed: bool


class SessionsResult(BaseModel):
    version: int
    mode: Literal["mock", "live"]
    sessions: list[Session]
    following_sessions: list[Session]


class MessagesResult(BaseModel):
    version: int
    messages: list[Message]


class ReportsResult(BaseModel):
    version: int
    reports: list[RunReport]


class SendResult(BaseModel):
    version: int
    ticket: Ticket


class HandoffResult(BaseModel):
    version: int
    ai_following: bool
    handoff_mode: HandoffMode | None


class MockResult(BaseModel):
    version: int
    message: Message


class Digest(BaseModel):
    talker: str
    day: str
    content: str
    updated_at: int


class DigestsResult(BaseModel):
    version: int
    digests: list[Digest]


class TranscriptResult(BaseModel):
    talker: str
    display_name: str
    day: str
    lines: list[str]
