"""模型只起草文字。托管权、发送工单与交班记录由服务端掌控。"""

import os
from dataclasses import dataclass, field
from typing import Literal, Protocol

import httpx


_OPENING = {"role": "user", "content": "请为本次跟进起草一条开场消息。"}


class Model(Protocol):
    async def reply(self, context: list[dict[str, str]]) -> str: ...


class MockModel:
    async def reply(self, context: list[dict[str, str]]) -> str:
        if context and context[-1]["role"] == "user":
            return "收到，我看到了。"
        return "你好，有什么需要跟进的吗？"


class ModelError(RuntimeError):
    """适配器未取得可发送的文字。错误可交给主人，响应正文和密钥不写入战报。"""


@dataclass(frozen=True)
class APIModel:
    provider: Literal["openai", "claude"]
    base_url: str
    model: str
    key: str = field(repr=False)

    async def reply(self, context: list[dict[str, str]]) -> str:
        if self.provider == "openai":
            endpoint = self.base_url + "/chat/completions"
            headers = {"Authorization": f"Bearer {self.key}"}
            messages = context if any(m["role"] == "user" for m in context) else [*context, _OPENING]
            payload = {"model": self.model, "messages": messages}
        else:
            # Claude 把 system 单独放在顶层；首条为我方历史消息时补上阅读说明。
            suffix = "/messages" if self.base_url.endswith("/v1") else "/v1/messages"
            endpoint = self.base_url + suffix
            headers = {"x-api-key": self.key, "anthropic-version": "2023-06-01"}
            messages = [m for m in context if m["role"] != "system"]
            if messages and messages[0]["role"] == "assistant":
                messages.insert(0, {"role": "user", "content": "下面是已有聊天记录。"})
            if not messages or messages[-1]["role"] == "assistant":
                messages.append(_OPENING)
            payload = {"model": self.model, "messages": messages, "max_tokens": 512}
            system = "\n\n".join(m["content"] for m in context if m["role"] == "system")
            if system:
                payload["system"] = system

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(endpoint, json=payload, headers=headers)
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ModelError(f"模型服务返回 HTTP {exc.response.status_code}") from None
        except httpx.RequestError:
            raise ModelError("无法连接模型服务") from None

        try:
            data = response.json()
            if self.provider == "openai":
                draft = data["choices"][0]["message"]["content"]
            else:
                draft = "\n".join(
                    block["text"] for block in data["content"] if block["type"] == "text"
                )
            if not isinstance(draft, str) or not draft.strip():
                raise ValueError
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelError("模型未返回可用的文字回复") from None
        return draft.strip()


def model_from_env(default: str = "mock") -> Model | None:
    """none：服务不自动起草，草稿由主人叫 Claude Code 写好后经 /api/draft 交来。"""
    provider = os.getenv("AGENT_MODEL_PROVIDER", default).strip().lower()
    if provider == "none":
        return None
    if provider == "mock":
        return MockModel()
    if provider == "openai":
        prefix, url, model = "OPENAI", "https://api.openai.com/v1", "gpt-4o-mini"
    elif provider in {"anthropic", "claude"}:
        provider = "claude"
        prefix, url, model = "ANTHROPIC", "https://api.anthropic.com", "claude-haiku-4-5"
    else:
        raise ValueError("AGENT_MODEL_PROVIDER 应为 none、mock、openai 或 claude")
    key = os.getenv(f"{prefix}_API_KEY", "").strip()
    if not key:
        raise ValueError(f"请设置 {prefix}_API_KEY")
    return APIModel(
        provider, os.getenv(f"{prefix}_BASE_URL", url).rstrip("/"),
        os.getenv(f"{prefix}_MODEL", model), key,
    )
