import json
import os
import unittest
from unittest.mock import patch

import httpx

from src.agent.model import APIModel, MockModel, ModelError, model_from_env


class ModelTests(unittest.IsolatedAsyncioTestCase):
    def local_api(self, handler):
        """使用真实 HTTP 客户端编码与解码，经内存 transport 返回，不访问网络。"""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return patch("src.agent.model.httpx.AsyncClient", return_value=client)

    async def test_mock_needs_no_key_or_http(self):
        with patch.dict(os.environ, {}, clear=True), patch("src.agent.model.httpx.AsyncClient") as http:
            model = model_from_env()
            self.assertIsInstance(model, MockModel)
            self.assertTrue(await model.reply([]))
            self.assertTrue(await model.reply([{"role": "user", "content": "早上好"}]))
            http.assert_not_called()

    async def test_configured_openai_wire_contract(self):
        context = [{"role": "system", "content": "回一句"}, {"role": "user", "content": "明天见"}]
        env = dict(AGENT_MODEL_PROVIDER="openai", OPENAI_API_KEY="test-key",
                   OPENAI_BASE_URL="http://test.invalid/v1/", OPENAI_MODEL="local")

        def handler(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "http://test.invalid/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            self.assertEqual(json.loads(request.content), {"model": "local", "messages": context})
            return httpx.Response(200, json={"choices": [{"message": {"content": " 明天见。 "}}]})

        with patch.dict(os.environ, env, clear=True), self.local_api(handler):
            model = model_from_env()
            self.assertEqual(await model.reply(context), "明天见。")
            self.assertNotIn("test-key", repr(model))

    async def test_claude_system_history_and_text_blocks(self):
        context = [
            {"role": "system", "content": "只写一句"}, {"role": "assistant", "content": "你好"},
            {"role": "system", "content": "周末市集"}, {"role": "user", "content": "西门见"},
        ]
        env = dict(AGENT_MODEL_PROVIDER="claude", ANTHROPIC_API_KEY="test-key",
                   ANTHROPIC_BASE_URL="http://test.invalid/v1", ANTHROPIC_MODEL="local-claude")

        def handler(request):
            self.assertEqual(str(request.url), "http://test.invalid/v1/messages")
            self.assertEqual(request.headers["x-api-key"], "test-key")
            self.assertIn("anthropic-version", request.headers)
            data = json.loads(request.content)
            self.assertEqual(data["model"], "local-claude")
            self.assertEqual(data["system"], "只写一句\n\n周末市集")
            self.assertEqual(data["messages"][0]["role"], "user")
            self.assertEqual(data["messages"][1:], [context[1], context[3]])
            self.assertGreater(data["max_tokens"], 0)
            return httpx.Response(200, json={"content": [
                {"type": "thinking", "thinking": "内部分析"},
                {"type": "text", "text": "收到"}, {"type": "text", "text": "西门见。"},
            ]})

        with patch.dict(os.environ, env, clear=True), self.local_api(handler):
            self.assertEqual(await model_from_env().reply(context), "收到\n西门见。")
        self.assertEqual(len(context), 4)

    async def test_opening_with_no_user_message(self):
        responses = {
            "claude": {"content": [{"type": "text", "text": "早上好"}]},
            "openai": {"choices": [{"message": {"content": "早上好"}}]},
        }
        for provider, response in responses.items():
            def handler(request):
                self.assertEqual(json.loads(request.content)["messages"][-1]["role"], "user")
                return httpx.Response(200, json=response)

            model = APIModel(provider, "http://example.invalid", "local", "key")
            with self.subTest(provider=provider), self.local_api(handler):
                self.assertEqual(await model.reply([]), "早上好")

    async def test_errors_cannot_become_outbound_messages(self):
        model = APIModel("openai", "http://test.invalid/v1", "local", "key")
        for response in (
            httpx.Response(429, text="机密错误详情"), httpx.Response(200, content=b"oops"),
            httpx.Response(200, json={"choices": []}),
            httpx.Response(200, json={"choices": [{"message": {"content": " "}}]}),
        ):
            with self.subTest(response=response), self.local_api(lambda req: response):
                with self.assertRaises(ModelError) as error:
                    await model.reply([])
                self.assertNotIn("机密错误详情", str(error.exception))

    def test_invalid_provider_or_missing_key_reported(self):
        for provider, label in (("other", "AGENT_MODEL_PROVIDER"), ("openai", "OPENAI_API_KEY"),
                                ("anthropic", "ANTHROPIC_API_KEY")):
            with self.subTest(provider=provider), patch.dict(
                os.environ, {"AGENT_MODEL_PROVIDER": provider}, clear=True
            ), self.assertRaisesRegex(ValueError, label):
                model_from_env()
