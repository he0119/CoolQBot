"""模型接口测试使用的请求与响应替身。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx2
from pydantic_ai.messages import ModelRequest, SystemPromptPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition

if TYPE_CHECKING:
    from httpx2_respx import MockRouter
    from pydantic_ai.messages import ModelMessage, ModelResponse
    from pydantic_ai.settings import ModelSettings

    from src.plugins.llm.config import ModelConfig


OPENAI_CHAT_COMPLETIONS = "openai_chat_completions"
OPENAI_RESPONSES = "openai_responses"
ANTHROPIC_MESSAGES = "anthropic_messages"
OPENAI_IMAGES = "openai_images"


def make_config(provider: str, **kwargs):
    """构造一个测试用的模型配置"""
    from src.plugins.llm.config import ModelConfig

    defaults = {
        "name": "test-model",
        "provider": provider,
        "base_url": "https://api.example.com",
        "api_key": "sk-test",
        "stream": False,
    }
    defaults.update(kwargs)
    return ModelConfig(**defaults)


def make_messages() -> list[ModelMessage]:
    """构造一段带 system 的对话"""
    return [
        ModelRequest([SystemPromptPart("你是一个助手"), UserPromptPart("你好")]),
    ]


def weather_tool() -> ToolDefinition:
    return ToolDefinition(
        name="get_weather",
        description="查询天气",
        parameters_json_schema={"type": "object", "properties": {}},
    )


def weather_result(call_id: str, text: str = "晴") -> ModelRequest:
    return ModelRequest([ToolReturnPart("get_weather", text, tool_call_id=call_id)])


async def request_model(
    config: ModelConfig,
    messages: list[ModelMessage] | None = None,
    *,
    tools: list[ToolDefinition] | None = None,
    settings: ModelSettings | None = None,
    session_affinity: str = "",
) -> ModelResponse:
    from src.plugins.llm.providers.model import open_model

    async with open_model(config, session_affinity=session_affinity) as model:
        return await model.request(
            make_messages() if messages is None else messages,
            settings,
            ModelRequestParameters(function_tools=tools or []),
        )


def make_chat_reply(
    content: str | None = "好",
    *,
    model: str = "test-model",
    finish_reason: str = "stop",
    usage: dict | None = None,
    **message_fields,
) -> dict:
    return {
        "id": "chatcmpl_test",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content, **message_fields},
            }
        ],
        "usage": usage,
    }


def chat_usage(prompt_tokens: int, completion_tokens: int) -> dict:
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def make_responses_reply(output: list[dict] | None = None, *, status: str = "completed", **fields) -> dict:
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 1,
        "model": "test-model",
        "status": status,
        "output": [] if output is None else output,
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "metadata": None,
        "parallel_tool_calls": True,
        "temperature": 1,
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1,
        "usage": None,
        **fields,
    }


def responses_text(text: str, *, status: str = "completed", phase: str | None = None) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "status": status,
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": [], "logprobs": []}],
        **({"phase": phase} if phase else {}),
    }


def responses_function_call(arguments: str, *, status: str = "completed") -> dict:
    return {
        "id": "fc_1",
        "type": "function_call",
        "status": status,
        "call_id": "call_1",
        "name": "get_weather",
        "arguments": arguments,
    }


def responses_image(encoded: str) -> dict:
    return {"id": "ig_1", "type": "image_generation_call", "status": "completed", "result": encoded}


def responses_usage(input_tokens: int, output_tokens: int, *, cached: int = 0, reasoning: int = 0) -> dict:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens_details": {"reasoning_tokens": reasoning},
    }


def make_anthropic_reply(
    content: list[dict], *, stop_reason: str | None = "end_turn", usage: dict | None = None
) -> dict:
    return {
        "id": "msg_test",
        "model": "claude-opus-5",
        "type": "message",
        "role": "assistant",
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "content": content,
        "usage": {"input_tokens": 2, "output_tokens": 1, **(usage or {})},
    }


def mock_chat_reply(respx_mock: MockRouter, provider_name: str, *, base_url: str = "https://api.example.com"):
    match provider_name:
        case "openai_chat_completions":
            path, payload = "/chat/completions", make_chat_reply()
        case "openai_responses":
            path, payload = "/responses", make_responses_reply([responses_text("好")])
        case "anthropic_messages":
            path, payload = "/v1/messages", make_anthropic_reply([{"type": "text", "text": "好"}])
        case _:
            raise AssertionError(f"未知测试协议 {provider_name}")
    return respx_mock.post(f"{base_url.rstrip('/')}{path}").mock(return_value=httpx2.Response(200, json=payload))


class SSEByteStream(httpx2.AsyncByteStream):
    def __init__(self, chunks: tuple[str, ...]):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk.encode("utf-8")


def sse_response(*chunks: str) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=SSEByteStream(chunks))


def sse_event(data: dict, *, event: str | None = None) -> str:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(data, ensure_ascii=False)}\n\n"


def responses_stream(*events: tuple[str, dict]) -> httpx2.Response:
    return sse_response(
        *(
            sse_event({"type": event, "sequence_number": index, **data}, event=event)
            for index, (event, data) in enumerate(events)
        )
    )


def responses_created(**fields) -> tuple[str, dict]:
    return "response.created", {"response": make_responses_reply(status="in_progress", **fields)}


def responses_text_events(
    *deltas: str,
    output_index: int = 0,
    phase: str | None = None,
    done: bool = True,
) -> list[tuple[str, dict]]:
    """构造同一条 Responses 文本消息的内容事件。"""
    item = responses_text("".join(deltas), phase=phase)
    block = {"item_id": item["id"], "output_index": output_index, "content_index": 0}
    events = [
        (
            "response.output_item.added",
            {"output_index": output_index, "item": {**item, "status": "in_progress", "content": []}},
        ),
        ("response.content_part.added", {**block, "part": {**item["content"][0], "text": ""}}),
        *(("response.output_text.delta", {**block, "delta": delta, "logprobs": []}) for delta in deltas),
    ]
    if done:
        events.extend(
            [
                ("response.output_text.done", {**block, "text": "".join(deltas), "logprobs": []}),
                ("response.content_part.done", {**block, "part": item["content"][0]}),
                ("response.output_item.done", {"output_index": output_index, "item": item}),
            ]
        )
    return events


def anthropic_stream(*events: tuple[str, dict]) -> httpx2.Response:
    return sse_response(*(sse_event({"type": event, **fields}, event=event) for event, fields in events))


def chat_chunk(
    delta: dict | None,
    *,
    finish_reason: str | None = None,
    usage: dict | None = None,
    model: str = "test-model",
) -> str:
    return sse_event(
        {
            "id": "chatcmpl_test",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model,
            "choices": [] if delta is None else [{"index": 0, "finish_reason": finish_reason, "delta": delta}],
            "usage": usage,
        }
    )


def chat_wire_reply(
    *,
    content: str | None = None,
    tools: tuple[str, ...] = (),
    tool_arguments: dict[str, dict[str, str]] | None = None,
    call_id_prefix: str = "call",
    model: str = "test-model",
    usage: dict[str, int] | None = None,
) -> httpx2.Response:
    fields = {}
    if tools:
        tool_arguments = tool_arguments or {}
        fields["tool_calls"] = [
            {
                "id": f"{call_id_prefix}_{index}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(tool_arguments.get(name, {}), ensure_ascii=False)},
            }
            for index, name in enumerate(tools)
        ]
    return httpx2.Response(
        200,
        json=make_chat_reply(
            content, model=model, finish_reason="tool_calls" if tools else "stop", usage=usage, **fields
        ),
    )
