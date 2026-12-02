"""验证 Pydantic AI Agent 通过模型连接完成工具往返。"""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING

import httpx
import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.capabilities import Hooks
from pydantic_ai.messages import BinaryContent, FilePart, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from tests.plugins.llm.test_providers import (
    ANTHROPIC_MESSAGES,
    OPENAI_CHAT_COMPLETIONS,
    OPENAI_RESPONSES,
    make_anthropic_reply,
    make_chat_reply,
    make_config,
    make_responses_reply,
    responses_function_call,
    responses_stream,
    responses_text,
    responses_usage,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from nonebug import App
    from pydantic_ai import RunContext
    from pydantic_ai.messages import ModelMessage
    from pydantic_ai.models import ModelRequestContext
    from pytest_mock import MockerFixture
    from respx import MockRouter


def test_plugin_startup_defers_model_packages():
    """命令注册不导入模型包，首次选模型只加载对应的实现。"""
    script = dedent(
        """
        import asyncio
        import sys

        import nonebot
        from nonebot.adapters.onebot.v11 import Adapter

        nonebot.init(driver="~fastapi")
        nonebot.get_driver().register_adapter(Adapter)
        assert nonebot.load_plugin("src.plugins.llm")
        assert {"pydantic_ai", "openai", "anthropic"}.isdisjoint(sys.modules)

        from src.plugins.llm.config import ModelConfig
        from src.plugins.llm.model import open_model

        async def run():
            config = ModelConfig(
                name="test-model", provider="openai_chat_completions",
                base_url="https://api.example.com", api_key="sk-test",
            )
            async with open_model(config) as model:
                assert model.model_name == "test-model"
                assert {"pydantic_ai.models.openai", "openai"} <= sys.modules.keys()
                assert {"pydantic_ai.models.anthropic", "anthropic"}.isdisjoint(sys.modules)

        asyncio.run(run())
        """
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16
_PROMPTS = ("你是一个助手", "请用中文回答")


class _PauseBeforeStreamCloses(httpx.AsyncByteStream):
    def __init__(self, source: httpx.AsyncByteStream, received: asyncio.Event, release: asyncio.Event):
        self.source = source
        self.received = received
        self.release = release

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self.source:
            yield chunk
        self.received.set()
        await self.release.wait()


def _close_with_text(ctx: RunContext[None], request: ModelRequestContext) -> ModelRequestContext:
    if ctx.usage.requests:
        request.model_settings = ModelSettings(**(request.model_settings or {}))
        request.model_settings["tool_choice"] = "none"
        ctx.enqueue("请总结")
    return request


@pytest.mark.parametrize("protocol", [OPENAI_CHAT_COMPLETIONS, OPENAI_RESPONSES, ANTHROPIC_MESSAGES])
async def test_agent_model_round_trip(app: App, respx_mock: MockRouter, mocker: MockerFixture, protocol: str):
    from src.plugins.llm.model import open_model

    arguments = '{"city":"成都"}'
    if protocol == OPENAI_CHAT_COMPLETIONS:
        path = "/chat/completions"
        extra = {"tool_choice": "required"}
        first = make_chat_reply(
            None,
            finish_reason="tool_calls",
            reasoning_content="需要查询",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": arguments},
                }
            ],
            usage={"prompt_tokens": 2, "completion_tokens": 1},
        )
        final = make_chat_reply("成都晴", usage={"prompt_tokens": 3, "completion_tokens": 2})
    elif protocol == OPENAI_RESPONSES:
        path = "/responses"
        extra = {"tool_choice": "required", "tools": [{"type": "web_search"}]}
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "encrypted"}
        first = make_responses_reply([reasoning, responses_function_call(arguments)], usage=responses_usage(2, 1))
        final = make_responses_reply([responses_text("成都晴")], usage=responses_usage(3, 2))
    else:
        path = "/v1/messages"
        extra = {"tool_choice": {"type": "tool", "name": "get_weather"}}
        first = make_anthropic_reply(
            [
                {"type": "thinking", "thinking": "需要查询", "signature": "sig_1"},
                {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {"city": "成都"}},
            ],
            stop_reason="tool_use",
        )
        final = make_anthropic_reply(
            [{"type": "text", "text": "成都晴"}], usage={"input_tokens": 3, "output_tokens": 2}
        )
    route = respx_mock.post(f"https://api.example.com{path}").mock(
        side_effect=[httpx.Response(200, json=first), httpx.Response(200, json=final)]
    )
    config = make_config(protocol, extra_body=extra, max_tokens=150)
    create_client = mocker.spy(httpx2.AsyncClient, "__init__")
    cities = []

    def get_weather(city: str) -> str:
        """查询天气。"""
        cities.append(city)
        return "晴"

    async with open_model(config, session_affinity="session") as model:
        agent = Agent(
            model,
            system_prompt=_PROMPTS,
            tools=[get_weather],
            capabilities=[Hooks(before_model_request=_close_with_text)],
        )
        result = await agent.run(
            ["天气怎么样", BinaryContent(_PNG, media_type="image/png")],
            usage_limits=UsageLimits(request_limit=2, tool_calls_limit=1),
        )
        create_client.assert_called_once()
        client = create_client.call_args.args[0]
        assert not client.is_closed
    assert client.is_closed
    assert cities == ["成都"]
    assert result.output == "成都晴"
    assert result.usage.requests == 2
    assert (result.usage.input_tokens, result.usage.output_tokens) == (5, 3)
    assert route.call_count == 2
    assert all(call.request.headers["x-session-affinity"] == "session" for call in route.calls)
    first_payload, final_payload = (json.loads(call.request.content) for call in route.calls)
    assert final_payload["tools"] == first_payload["tools"]
    assert first_payload["tool_choice"] == extra["tool_choice"]

    if protocol == OPENAI_CHAT_COMPLETIONS:
        assert final_payload["tool_choice"] == "none"
        assert final_payload["max_tokens"] == 150
        messages = final_payload["messages"]
        assert messages[:2] == [{"role": "system", "content": prompt} for prompt in _PROMPTS]
        assert messages[2]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
        assert messages[3]["reasoning_content"] == "需要查询"
        assert messages[4] == {"role": "tool", "tool_call_id": "call_1", "content": "晴"}
        assert messages[-1] == {"role": "user", "content": "请总结"}
    elif protocol == OPENAI_RESPONSES:
        assert final_payload["tool_choice"] == "none"
        assert final_payload["max_output_tokens"] == 150
        assert final_payload["instructions"] == "\n".join(_PROMPTS)
        user, thinking, call, returned, closing = final_payload["input"]
        assert user["content"][1]["image_url"].startswith("data:image/png;base64,")
        assert thinking["encrypted_content"] == "encrypted"
        assert call["id"] == "fc_1"
        assert returned == {"type": "function_call_output", "call_id": "call_1", "output": "晴"}
        assert closing["content"] == [{"type": "input_text", "text": "请总结"}]
        assert [tool["type"] for tool in final_payload["tools"]] == ["function", "web_search"]
    else:
        assert final_payload["tool_choice"] == {"type": "none"}
        assert final_payload["max_tokens"] == 150
        assert final_payload["system"] == "\n".join(_PROMPTS)
        user, assistant, *tail = final_payload["messages"]
        assert [part["type"] for part in user["content"]] == ["image", "text"]
        assert user["content"][0]["source"]["data"] == base64.b64encode(_PNG).decode()
        assert assistant["content"][0]["signature"] == "sig_1"
        tail_parts = [part for message in tail for part in message["content"]]
        assert tail_parts[0]["tool_use_id"] == "call_1"
        assert tail_parts[-1] == {"type": "text", "text": "请总结"}


async def test_responses_model_consumes_each_terminal_snapshot(app: App, respx_mock: MockRouter):
    from src.plugins.llm.model import open_model, response_completion
    from src.plugins.llm.model_support import ProviderError
    from src.plugins.llm.responses_model import responses_images

    record = {
        "type": "image_generation_call",
        "id": "ig_1",
        "status": "completed",
        "result": base64.b64encode(_PNG).decode(),
    }
    start = ("response.created", {"response": make_responses_reply(status="in_progress")})
    complete = (
        "response.completed",
        {"response": make_responses_reply([responses_text("整段"), record], usage=responses_usage(0, 0))},
    )
    delta = (
        "response.output_text.delta",
        {"item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "半段"},
    )
    received, release = asyncio.Event(), asyncio.Event()
    first = responses_stream(start, delta, complete)
    assert isinstance(first.stream, httpx.AsyncByteStream)
    first.stream = _PauseBeforeStreamCloses(first.stream, received, release)
    route = respx_mock.post("https://api.example.com/responses").mock(
        side_effect=[first, responses_stream(start, delta)]
    )
    config = make_config(OPENAI_RESPONSES, stream=True)
    messages: list[ModelMessage] = [ModelRequest([SystemPromptPart("系统提示"), UserPromptPart("你好")])]
    async with open_model(config) as model:
        params = ModelRequestParameters()
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            complete_request = tasks.create_task(model.request(messages, None, params))
            await received.wait()
            with pytest.raises(ProviderError, match="流式响应中断"):
                await model.request(messages, None, params)
            release.set()
        response = complete_request.result()

    assert route.call_count == 2
    assert isinstance(messages[0], ModelRequest)
    assert isinstance(messages[0].parts[0], SystemPromptPart)
    assert any(isinstance(part, FilePart) and part.content.data == _PNG for part in response.parts)
    assert response.provider_details is not None
    assert response.provider_details["image_records"] == [record]
    for _ in range(2):
        completion = response_completion(response)
        images = responses_images(response)
        assert completion.content == "整段"
        assert completion.usage.total_tokens == 0
        assert completion.images[0].data == _PNG
        assert images.usage is not None
        assert images.usage.total_tokens == 0
        assert images.continuation is not None
        assert images.continuation.provider_details is not None
        assert images.continuation.provider_details["image_records"] == [record]
