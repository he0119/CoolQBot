"""验证达到请求上限时的回复、工具执行与会话历史。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest
from pydantic_ai import Tool
from pydantic_ai.messages import BinaryImage, FilePart, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

if TYPE_CHECKING:
    from pydantic_ai.messages import ModelMessage, ModelResponsePart
    from pydantic_ai.models.function import AgentInfo


@pytest.fixture
def make_handler(monkeypatch: pytest.MonkeyPatch):
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.shared.chat import handler

    config = ModelConfig(name="test-final-reply", base_url="https://example.com")
    monkeypatch.setattr(plugin_config, "models", [config])
    monkeypatch.setattr(plugin_config, "max_requests", 2)

    def make(*replies: ModelResponse):
        requests: list[AgentInfo] = []

        def respond(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            assert len(requests) < len(replies), "模型发出了额外请求"
            response = replies[len(requests)]
            requests.append(info)
            return response

        @asynccontextmanager
        async def open_function_model(_config: ModelConfig, *, session_affinity: str):
            yield FunctionModel(respond)

        monkeypatch.setattr(handler, "open_model", open_function_model)
        return handler.LLMHandler(config.name, enable_tools=False), requests

    return make


@pytest.mark.parametrize(
    ("text", "with_image"),
    [("根据已有结果，今天是晴天。", False), ("根据已有结果，今天是晴天。", True), ("", True)],
    ids=["text", "text-and-image", "image-only"],
)
async def test_final_reply_keeps_usable_parts_and_drops_unexpected_call(make_handler, text: str, with_image: bool):
    image = BinaryImage(b"\x89PNG\r\n\x1a\n" + b"0" * 16, media_type="image/png")
    kept: list[ModelResponsePart] = []
    if text:
        kept.append(TextPart(text))
    if with_image:
        kept.append(FilePart(image))
    executed: list[str] = []

    def lookup(query: str) -> str:
        executed.append(query)
        return "晴"

    chat, requests = make_handler(
        ModelResponse(
            [ToolCallPart("lookup", {"query": "第一次"}, tool_call_id="completed")],
            usage=RequestUsage(input_tokens=2, output_tokens=3),
        ),
        ModelResponse(
            [*kept, ToolCallPart("lookup", {"query": "最后一次"}, tool_call_id="late")],
            finish_reason="tool_call",
            usage=RequestUsage(input_tokens=5, output_tokens=7),
            history_digest="服务保存的原始回复包含此次工具调用",
        ),
    )

    completion = await chat.ask("天气如何？", extra_tools=[Tool(lookup)])

    assert len(requests) == 2
    assert (requests[-1].model_settings or {}).get("tool_choice") == "none"
    assert executed == ["第一次"]
    assert completion.content == text
    assert completion.images == ([image] if with_image else [])
    assert completion.usage == RequestUsage(input_tokens=7, output_tokens=10)
    history_parts = [part for message in chat.message_history for part in message.parts]
    assert [part.tool_call_id for part in history_parts if isinstance(part, ToolCallPart)] == ["completed"]
    assert [part.tool_call_id for part in history_parts if isinstance(part, ToolReturnPart)] == ["completed"]
    final = chat.message_history[-1]
    assert isinstance(final, ModelResponse)
    assert final.parts == kept
    assert final.history_digest is None


@pytest.mark.parametrize(
    ("results", "truncated"),
    [(("晴",), False), (("晴" + "长" * 50_000 + "结果末尾",), True), (("甲" * 750, "乙" * 750 + "结果末尾"), True)],
    ids=["short", "one-long-result", "combined-results"],
)
async def test_empty_final_reply_shows_bounded_completed_results(
    make_handler, results: tuple[str, ...], truncated: bool
):
    def lookup(index: int) -> str:
        return results[index]

    chat, requests = make_handler(
        ModelResponse([ToolCallPart("lookup", {"index": i}, tool_call_id=f"result-{i}") for i in range(len(results))]),
        ModelResponse([]),
    )

    completion = await chat.ask("天气如何？", extra_tools=[Tool(lookup)])

    assert len(requests) == 2
    assert completion.content.startswith("模型请求已达到上限，无法继续查询")
    assert f'1. lookup（{{"index": 0}}）\n{results[0][:1]}' in completion.content
    assert len(completion.content) <= 1200
    if truncated:
        assert completion.content.endswith("……（结果过长，已截断）")
        assert "结果末尾" not in completion.content
    else:
        assert completion.content.endswith(results[-1])
