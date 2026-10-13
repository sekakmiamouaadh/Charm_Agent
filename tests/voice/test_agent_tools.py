"""Unit checks for the functions exposed to the local DeepSeek voice agent."""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, Mock, patch

import httpx
import openai

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend/apps/charm"))

from agent_tools import calculate, current_time, search_reference, search_web  # noqa: E402
from voice_worker import CharmAgent, CharmServerLLM, SPOKEN_REPLACEMENTS, agent_base_url, config, make_loopback_client, make_server_client, tts_options, turn_language  # noqa: E402
from livekit.agents import ChatMessage, llm, text_transforms  # noqa: E402


class VoiceToolTests(unittest.TestCase):
    def test_voice_language_follows_each_turn_without_forcing_one_language(self):
        self.assertEqual(turn_language("شغّل الضوء في الصالة", "en"), "ar")
        self.assertEqual(turn_language("Please switch the light off", "ar"), "en")
        self.assertEqual(turn_language("123?", "ar"), "ar")

    def test_agent_changes_local_voice_when_the_customer_changes_language(self):
        agent = CharmAgent("en", "http://127.0.0.1:8000/design-preview/charm/voice/local/agent/v1", "test-token")
        tts = Mock()
        with patch.object(CharmAgent, "session", new_callable=PropertyMock,
                          return_value=SimpleNamespace(tts=tts)):
            with patch("voice_worker.cancel_previous_turn", new_callable=AsyncMock):
                asyncio.run(agent.on_user_turn_completed(None,
                            ChatMessage(role="user", content=["شغّل الضوء في الصالة"])))
                tts.update_options.assert_called_once_with(**tts_options("ar"))
                tts.update_options.reset_mock()
                asyncio.run(agent.on_user_turn_completed(None,
                            ChatMessage(role="user", content=["Turn the light off"])))
                tts.update_options.assert_called_once_with(**tts_options("en"))

    def test_spoken_reply_does_not_read_markdown_or_ellipses(self):
        async def chunks():
            for part in ("Hello.", ".. **friend", "** • ready", "…"):
                yield part

        async def run():
            transform = text_transforms.replace(SPOKEN_REPLACEMENTS)
            return "".join([part async for part in transform(chunks())])

        spoken = asyncio.run(run())
        self.assertNotIn("...", spoken)
        self.assertNotIn("**", spoken)
        self.assertNotIn("•", spoken)

    def test_agent_delegates_all_tools_to_the_server_in_one_model_turn(self):
        agent = CharmAgent("en", "http://127.0.0.1:8000/design-preview/charm/voice/local/agent/v1", "test-token")
        self.assertEqual(agent.tools, [])

    def test_new_speech_invalidates_older_turn_before_model_continues(self):
        agent = CharmAgent("en", "http://127.0.0.1:8000/design-preview/charm/voice/local/agent/v1", "test-token")

        async def exercise():
            agent.on_user_speaking()
            await agent.on_user_turn_completed(None,
                ChatMessage(role="user", content=["Please check the hall light"]))

        with patch("voice_worker.cancel_previous_turn", new_callable=AsyncMock) as cancel:
            asyncio.run(exercise())
        cancel.assert_awaited_once_with(agent.base_url, agent.worker_token)

    def test_agent_bridge_must_be_loopback(self):
        with patch.dict(os.environ, {"CHARM_LOCAL_AGENT_URL": "https://example.com/voice/local/agent/v1"}):
            with self.assertRaises(RuntimeError):
                agent_base_url()

    def test_speech_url_rejects_userinfo_redirect_target_and_remote_hosts(self):
        env = {"LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "test",
               "LIVEKIT_API_SECRET": "test"}
        for url in ("http://localhost:8001@outside.example/v1",
                    "http://outside.example:8001/v1",
                    "http://localhost:8001/v1?redirect=outside.example"):
            with self.subTest(url=url), patch.dict(os.environ, {**env, "CHARM_SPEECH_URL": url}):
                with self.assertRaises(RuntimeError):
                    config()
        with patch.dict(os.environ, {**env, "CHARM_SPEECH_URL": "http://127.0.0.1:8001/v1"}):
            self.assertEqual(config(), "http://127.0.0.1:8001/v1")

    def test_server_client_disables_environment_proxies_and_redirects(self):
        with patch("voice_worker.httpx.AsyncClient") as transport:
            with patch("voice_worker.openai_sdk.AsyncClient") as sdk:
                make_server_client("http://127.0.0.1:8000/voice/local/agent/v1", "test-token")
        self.assertFalse(transport.call_args.kwargs["trust_env"])
        self.assertFalse(transport.call_args.kwargs["follow_redirects"])
        self.assertEqual(sdk.call_args.kwargs["api_key"], "test-token")
        self.assertIs(sdk.call_args.kwargs["http_client"], transport.return_value)

    def test_speech_client_also_disables_proxies_and_redirects(self):
        with patch("voice_worker.httpx.AsyncClient") as transport:
            with patch("voice_worker.openai_sdk.AsyncClient") as sdk:
                make_loopback_client("http://127.0.0.1:8001/v1", "local-speech")
        self.assertFalse(transport.call_args.kwargs["trust_env"])
        self.assertFalse(transport.call_args.kwargs["follow_redirects"])
        self.assertEqual(sdk.call_args.kwargs["api_key"], "local-speech")

    def test_livekit_adapter_sends_unique_turn_id_and_reads_proxy_stream(self):
        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            self.assertTrue(request.url.path.endswith("/voice/local/agent/v1/chat/completions"))

            def chunk(delta, finish=None):
                return "data: " + json.dumps({
                    "id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 1,
                    "model": "charm-agent", "choices": [{"index": 0, "delta": delta,
                                                      "finish_reason": finish}],
                }) + "\n\n"

            stream = (chunk({"role": "assistant"}) + chunk({"content": "Hello."})
                      + chunk({}, "stop") + "data: [DONE]\n\n")
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=stream)

        async def exercise():
            http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            client = openai.AsyncClient(api_key="signed-test-token",
                base_url="http://127.0.0.1:8000/design-preview/charm/voice/local/agent/v1",
                http_client=http_client)
            model = CharmServerLLM(model="charm-agent", client=client)
            context = llm.ChatContext()
            context.add_message(role="system", content="Worker context")
            customer_turn = context.add_message(role="user", content="Hello")
            chunks = []
            async with model.chat(chat_ctx=context) as response:
                async for event in response:
                    if event.delta and event.delta.content:
                        chunks.append(event.delta.content)
            await model.aclose()
            await client.close()
            await http_client.aclose()
            return customer_turn.id, "".join(chunks)

        turn_id, spoken = asyncio.run(exercise())
        self.assertEqual(spoken, "Hello.")
        self.assertEqual(seen[0]["user"], turn_id)

    def test_livekit_adapter_rejects_partial_stream_followed_by_error(self):
        def handler(_request):
            partial = {"id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 1,
                       "model": "charm-agent", "choices": [{"index": 0,
                       "delta": {"content": "Partial"}, "finish_reason": None}]}
            failure = {"error": {"type": "server_error", "code": "voice_turn_failed",
                                 "message": "Charm could not finish this voice turn."}}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="data: " + json.dumps(partial) + "\n\n"
                                          + "data: " + json.dumps(failure) + "\n\n")

        async def exercise():
            transport = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            client = openai.AsyncClient(api_key="test-token", base_url="http://127.0.0.1:8000/v1",
                                        http_client=transport)
            model = CharmServerLLM(model="charm-agent", client=client)
            context = llm.ChatContext()
            context.add_message(role="user", content="Hello")
            try:
                async with model.chat(chat_ctx=context) as response:
                    async for _event in response:
                        pass
            finally:
                await model.aclose()
                await client.close()
                await transport.aclose()

        with self.assertRaisesRegex(Exception, "voice turn"):
            asyncio.run(exercise())

    def test_calculator_accepts_arithmetic_but_never_executes_code(self):
        self.assertEqual(calculate("(45 * 12) / 3"), "180")
        self.assertEqual(calculate("2 ** 10"), "1024")
        for expression in ('__import__("os").system("id")', "[1, 2][0]", "2 ** 100000", "1 / 0"):
            self.assertIn("basic arithmetic", calculate(expression))

    def test_time_validates_the_zone(self):
        self.assertIn("202", current_time("Asia/Dubai"))
        self.assertIn("Unknown time zone", current_time("Not/AZone"))

    def test_reference_query_is_bounded(self):
        self.assertIn("1 to 300", asyncio.run(search_reference("x" * 301)))

    def test_live_web_without_key_reports_it_is_unavailable(self):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "", "BRAVE_SEARCH_API_KEY": ""}):
            self.assertIn("not configured", asyncio.run(search_web("latest news")))

    def test_tavily_takes_priority_while_brave_is_preserved(self):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "test-tavily", "BRAVE_SEARCH_API_KEY": "test-brave"}):
            with patch("agent_tools._search_tavily", new_callable=AsyncMock, return_value="Tavily result") as tavily:
                with patch("agent_tools._search_brave", new_callable=AsyncMock) as brave:
                    self.assertEqual(asyncio.run(search_web("current news")), "Tavily result")
                    tavily.assert_awaited_once_with("current news", "test-tavily")
                    brave.assert_not_awaited()

    def test_brave_is_used_only_when_configured_tavily_fails(self):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "test-tavily", "BRAVE_SEARCH_API_KEY": "test-brave"}):
            with patch("agent_tools._search_tavily", new_callable=AsyncMock,
                       return_value="Live web search is unavailable right now.") as tavily:
                with patch("agent_tools._search_brave", new_callable=AsyncMock,
                           return_value="Brave result") as brave:
                    self.assertEqual(asyncio.run(search_web("current news")), "Brave result")
                    tavily.assert_awaited_once_with("current news", "test-tavily")
                    brave.assert_awaited_once_with("current news", "test-brave")


if __name__ == "__main__":
    unittest.main()
