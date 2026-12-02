"""验证 Pydantic AI Agent 通过模型连接完成工具往返。"""

from __future__ import annotations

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
from pydantic_ai.messages import BinaryContent
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from tests.plugins.llm.test_providers import (
    ANTHROPIC_MESSAGES,
    OPENAI_CHAT_COMPLETIONS,
    OPENAI_RESPONSES,
    anthropic_stream,
    chat_chunk,
    chat_usage,
    make_anthropic_reply,
    make_chat_reply,
    make_config,
    make_responses_reply,
    responses_created,
    responses_function_call,
    responses_stream,
    responses_text,
    responses_usage,
    sse_response,
)

if TYPE_CHECKING:
    from nonebug import App
    from pydantic_ai import RunContext
    from pydantic_ai.models import ModelRequestContext
    from pytest_mock import MockerFixture
    from respx import MockRouter


def test_plugin_startup_defers_model_packages():
    """业务插件独立加载，只有首次选用模型才导入对应服务的客户端。"""
    script = dedent(
        """
        import asyncio
        import sys

        import nonebot
        from nonebot.adapters.onebot.v11 import Adapter

        nonebot.init(driver="~fastapi")
        nonebot.get_driver().register_adapter(Adapter)
        for name in ("weather", "morning", "ff14"):
            assert nonebot.load_plugin("src.plugins." + name)
        assert {
            "src.plugins.morning.plugins.morning_greeting",
            "src.plugins.ff14.plugins.ff14_price",
            "src.plugins.ff14.plugins.ff14_nuannuan",
            "src.plugins.ff14.plugins.ff14_fflogs",
        } <= sys.modules.keys()
        assert {"src.plugins.llm", "pydantic_ai", "openai", "anthropic"}.isdisjoint(sys.modules)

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
    model_name = "test-model"
    if protocol == OPENAI_CHAT_COMPLETIONS:
        path = "/chat/completions"
        extra = {"tool_choice": "required"}
        first = make_chat_reply(
            None,
            finish_reason="tool_calls",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": arguments},
                }
            ],
            usage=chat_usage(2, 1),
        )
        final = make_chat_reply("成都晴", usage=chat_usage(3, 2))
    elif protocol == OPENAI_RESPONSES:
        path = "/responses"
        model_name = "gpt-5.4"
        extra = {"tool_choice": "required", "tools": [{"type": "web_search"}], "store": False}
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "encrypted"}
        first = make_responses_reply(
            [reasoning, responses_function_call(arguments)], model=model_name, usage=responses_usage(2, 1)
        )
        final = make_responses_reply([responses_text("成都晴")], model=model_name, usage=responses_usage(3, 2))
    else:
        path = "/v1/messages"
        extra = {"tool_choice": {"type": "tool", "name": "get_weather"}}
        first = make_anthropic_reply(
            [{"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "成都"}}],
            stop_reason="tool_use",
        )
        final = make_anthropic_reply(
            [{"type": "text", "text": "成都晴"}], usage={"input_tokens": 3, "output_tokens": 2}
        )
    route = respx_mock.post(f"https://api.example.com{path}").mock(
        side_effect=[httpx.Response(200, json=first), httpx.Response(200, json=final)]
    )
    config = make_config(protocol, model=model_name, extra_body=extra, max_tokens=150)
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
        assert final_payload["max_completion_tokens"] == 150
        messages = final_payload["messages"]
        assert messages[:2] == [{"role": "system", "content": prompt} for prompt in _PROMPTS]
        assert messages[2]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
        assert messages[3]["tool_calls"][0]["id"] == "call_1"
        assert messages[4] == {"role": "tool", "tool_call_id": "call_1", "content": "晴"}
        assert messages[-1] == {"role": "user", "content": "请总结"}
    elif protocol == OPENAI_RESPONSES:
        assert final_payload["tool_choice"] == "none"
        assert final_payload["max_output_tokens"] == 150
        assert final_payload["store"] is False
        assert final_payload["input"][:2] == [{"role": "system", "content": prompt} for prompt in _PROMPTS]
        user, thinking, call, returned, closing = final_payload["input"][2:]
        assert user["content"][1]["image_url"].startswith("data:image/png;base64,")
        assert thinking["encrypted_content"] == "encrypted"
        assert call["id"] == "fc_1"
        assert returned == {"type": "function_call_output", "call_id": "call_1", "output": "晴"}
        assert closing["content"] == "请总结"
        assert {tool["type"] for tool in final_payload["tools"]} == {"function", "web_search"}
    else:
        assert final_payload["tool_choice"] == {"type": "none"}
        assert final_payload["max_tokens"] == 150
        assert final_payload["system"] == "\n\n".join(_PROMPTS)
        user, assistant, *tail = final_payload["messages"]
        assert {part["type"] for part in user["content"]} == {"image", "text"}
        image = next(part for part in user["content"] if part["type"] == "image")
        assert image["source"]["data"] == base64.b64encode(_PNG).decode()
        assert assistant["content"][0]["id"] == "toolu_1"
        tail_parts = [part for message in tail for part in message["content"]]
        assert tail_parts[0]["tool_use_id"] == "toolu_1"
        assert tail_parts[-1] == {"type": "text", "text": "请总结"}


@pytest.mark.parametrize("protocol", [OPENAI_CHAT_COMPLETIONS, OPENAI_RESPONSES, ANTHROPIC_MESSAGES])
@pytest.mark.parametrize("limited", [False, True], ids=["断流", "达到长度限制"])
async def test_incomplete_stream_does_not_run_tool(app: App, respx_mock: MockRouter, protocol: str, limited: bool):
    """即使工具参数已收到，断流和达到长度限制都不能执行工具。"""
    from src.plugins.llm.model import open_model
    from src.plugins.llm.model_support import ProviderError

    arguments = '{"city":"成都"}'
    if protocol == OPENAI_CHAT_COMPLETIONS:
        path = "/chat/completions"
        call = {
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": arguments},
        }
        chunks = [chat_chunk({"role": "assistant", "tool_calls": [call]})]
        if limited:
            chunks.extend([chat_chunk({}, finish_reason="length"), "data: [DONE]\n\n"])
        reply = sse_response(*chunks)
    elif protocol == OPENAI_RESPONSES:
        path = "/responses"
        item = responses_function_call(arguments)
        events = [
            responses_created(),
            (
                "response.output_item.added",
                {"output_index": 0, "item": responses_function_call("", status="in_progress")},
            ),
            ("response.function_call_arguments.delta", {"item_id": "fc_1", "output_index": 0, "delta": arguments}),
            ("response.function_call_arguments.done", {"item_id": "fc_1", "output_index": 0, "arguments": arguments}),
            ("response.output_item.done", {"output_index": 0, "item": item}),
        ]
        if limited:
            terminal = make_responses_reply(
                [item], status="incomplete", incomplete_details={"reason": "max_output_tokens"}
            )
            events.append(("response.incomplete", {"response": terminal}))
        reply = responses_stream(*events)
    else:
        path = "/v1/messages"
        tool = {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}}
        events = [
            ("message_start", {"message": make_anthropic_reply([], stop_reason=None, usage={"output_tokens": 0})}),
            ("content_block_start", {"index": 0, "content_block": tool}),
            ("content_block_delta", {"index": 0, "delta": {"type": "input_json_delta", "partial_json": arguments}}),
            ("content_block_stop", {"index": 0}),
        ]
        if limited:
            events.extend(
                [
                    (
                        "message_delta",
                        {"delta": {"stop_reason": "max_tokens", "stop_sequence": None}, "usage": {"output_tokens": 7}},
                    ),
                    ("message_stop", {}),
                ]
            )
        reply = anthropic_stream(*events)
    route = respx_mock.post(f"https://api.example.com{path}").mock(return_value=reply)
    cities = []

    def get_weather(city: str) -> str:
        cities.append(city)
        return "晴"

    async with open_model(make_config(protocol, stream=True)) as model:
        agent = Agent(model, tools=[get_weather])
        with pytest.raises(ProviderError, match=r"未完成|finish_reason"):
            await agent.run("天气怎么样")
    assert route.call_count == 1
    assert cities == []


@pytest.mark.parametrize("arguments", ["oops", "[]"])
async def test_responses_invalid_tool_args_are_rejected_by_agent(app: App, respx_mock: MockRouter, arguments: str):
    """Agent 拒绝非 JSON 参数及非对象参数，并请模型改正。"""
    from src.plugins.llm.model import open_model

    route = respx_mock.post("https://api.example.com/responses").mock(
        side_effect=[
            httpx.Response(200, json=make_responses_reply([responses_function_call(arguments)])),
            httpx.Response(200, json=make_responses_reply([responses_text("参数有误")])),
        ]
    )
    cities = []

    def get_weather(city: str) -> str:
        cities.append(city)
        return "晴"

    async with open_model(make_config(OPENAI_RESPONSES)) as model:
        result = await Agent(model, tools=[get_weather]).run("天气怎么样")

    assert result.output == "参数有误"
    assert cities == []
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    retry = payload["input"][-1]
    assert (retry["type"], retry["call_id"]) == ("function_call_output", "call_1")
    assert retry["output"]
