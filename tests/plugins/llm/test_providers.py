"""测试三种 API 格式的请求构造与响应解析"""

from __future__ import annotations

import base64
import json
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
import respx
from pydantic_ai.messages import (
    BinaryContent,
    FilePart,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import ToolDefinition
from respx import MockRouter

if TYPE_CHECKING:
    from nonebug import App
    from pydantic_ai.messages import ModelMessage

    from src.plugins.llm.config import ModelConfig

PROJECT_VERSION = tomllib.loads((Path(__file__).parents[3] / "pyproject.toml").read_text(encoding="utf-8"))["project"][
    "version"
]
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
    return respx_mock.post(f"{base_url.rstrip('/')}{path}").mock(return_value=httpx.Response(200, json=payload))


class SSEByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[str, ...]):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk.encode("utf-8")


def sse_response(*chunks: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SSEByteStream(chunks))


def sse_event(data: dict, *, event: str | None = None) -> str:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(data, ensure_ascii=False)}\n\n"


def responses_stream(*events: tuple[str, dict]) -> httpx.Response:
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


def anthropic_stream(*events: tuple[str, dict]) -> httpx.Response:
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


@pytest.mark.parametrize(
    ("provider_name", "expected"),
    [
        (OPENAI_CHAT_COMPLETIONS, "none"),
        (OPENAI_RESPONSES, "none"),
        (ANTHROPIC_MESSAGES, {"type": "none"}),
    ],
)
async def test_tool_choice_none_keeps_tools_and_overrides_extra_body(
    app: App, respx_mock: MockRouter, provider_name: str, expected: object
):
    """收尾请求保留工具定义，并强制覆盖模型配置中的工具选择。"""
    config = make_config(provider_name, extra_body={"tool_choice": "required"})
    route = mock_chat_reply(respx_mock, provider_name)

    await request_model(config, tools=[weather_tool()], settings=ModelSettings(tool_choice="none"))

    payload = json.loads(route.calls.last.request.content)
    assert payload["tools"]
    assert payload["tool_choice"] == expected


async def test_tool_choice_none_returns_text_with_truncated_tool_call(app: App, respx_mock: MockRouter):
    """模型响应完整时，收尾层可以保留正文并丢弃意外的半截工具调用。"""
    arguments = '{"city":'
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": arguments},
    }
    respx_mock.post("https://api.example.com/chat/completions").respond(
        200, json=make_chat_reply("成都晴", finish_reason="length", tool_calls=[tool_call])
    )

    response = await request_model(
        make_config(OPENAI_CHAT_COMPLETIONS), tools=[weather_tool()], settings=ModelSettings(tool_choice="none")
    )
    assert response.state == "complete"
    assert response.text == "成都晴"
    assert response.tool_calls[0].args == arguments


# ---------------------------------------------------------------- chat 格式


@respx.mock(assert_all_called=True)
async def test_chat_request_and_response(app: App, respx_mock: MockRouter):
    """chat 格式：system 是一条消息，用量字段为 prompt/completion_tokens"""
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json=make_chat_reply(
                "你好呀",
                model="gpt-4o-mini",
                usage=chat_usage(10, 5),
            ),
        )
    )

    config = make_config(
        OPENAI_CHAT_COMPLETIONS,
        model="gpt-4o-mini",
        max_tokens=12,
        temperature=0.3,
        extra_body={"tool_choice": "auto", "provider_option": True},
    )
    response = await request_model(config)

    request = route.calls[0].request
    payload = json.loads(request.content)
    assert request.headers["authorization"] == "Bearer sk-test"
    assert request.headers["user-agent"] == f"CoolQBot/{PROJECT_VERSION}"
    assert "x-session-affinity" not in request.headers
    # system 作为普通消息留在 messages 里
    assert payload["messages"][0] == {"role": "system", "content": "你是一个助手"}
    assert payload["messages"][1] == {"role": "user", "content": "你好"}
    assert payload["model"] == "gpt-4o-mini"
    assert payload["max_completion_tokens"] == 12
    assert payload["temperature"] == 0.3
    assert payload["tool_choice"] == "auto"
    assert payload["provider_option"] is True

    assert response.text == "你好呀"
    assert response.finish_reason == "stop"
    assert response.usage.input_tokens == 10
    assert response.usage.output_tokens == 5


@respx.mock(assert_all_called=True)
async def test_provider_logs_metadata_without_payload(app: App, respx_mock: MockRouter, mocker):
    """Provider 日志只记录请求元数据，不记录提示词或密钥。"""
    logger_debug = mocker.patch("src.plugins.llm.providers.model.logger.debug")
    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(200, json=make_chat_reply("private-output", model="actual-model"))
    )

    await request_model(
        make_config(OPENAI_CHAT_COMPLETIONS, api_key="secret-key"),
        [ModelRequest([UserPromptPart("private-prompt")])],
        session_affinity="abcdef1234567890",
    )

    log_text = " ".join(str(item) for item in logger_debug.call_args_list)
    assert "abcdef12" in log_text
    assert "test-model" in log_text
    assert "actual-model" in log_text
    assert "private-prompt" not in log_text
    assert "private-output" not in log_text
    assert "secret-key" not in log_text


@respx.mock(assert_all_called=True)
async def test_provider_reports_non_json_response_without_body(app: App, respx_mock: MockRouter, mocker):
    """网关的 HTTP 错误保留状态，日志隐藏正文。"""
    from src.plugins.llm.providers.support import ProviderError

    body = "<html>private gateway failure</html>"
    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(502, headers={"content-type": "text/html; charset=utf-8"}, text=body)
    )
    logger_warning = mocker.patch("src.plugins.llm.providers.support.logger.warning")

    config = make_config(OPENAI_CHAT_COMPLETIONS)
    with pytest.raises(ProviderError, match="502"):
        await request_model(config, session_affinity="abcdef1234567890")

    log_text = " ".join(str(item) for item in logger_warning.call_args_list)
    assert "502" in log_text
    assert body not in log_text


@respx.mock(assert_all_called=True)
async def test_chat_tools_and_images(app: App, respx_mock: MockRouter):
    """chat 格式：工具嵌套在 function 下，图片用 image_url + data URI"""
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json=make_chat_reply(
                None,
                finish_reason="tool_calls",
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city": "成都"}'},
                    }
                ],
            ),
        )
    )

    messages = [ModelRequest([UserPromptPart(["天气", BinaryContent(b"fakeimage", media_type="image/png")])])]
    response = await request_model(make_config(OPENAI_CHAT_COMPLETIONS), messages, tools=[weather_tool()])

    payload = json.loads(route.calls[0].request.content)
    assert payload["tools"][0]["function"]["name"] == "get_weather"
    content = payload["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "天气"}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")

    (call,) = response.tool_calls
    assert call.tool_name == "get_weather"
    assert call.args_as_dict() == {"city": "成都"}


@pytest.mark.parametrize("stream", [False, True], ids=["单次回复", "流式回复"])
async def test_deepseek_reasoning_content_round_trip(app: App, respx_mock: MockRouter, stream: bool):
    """DeepSeek 的推理和工具结果按其原生协议回传。"""
    from src.plugins.llm.providers.model import open_model

    model_name = "deepseek-reasoner"
    usage = {**chat_usage(10, 3), "prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 4}
    tool = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city":"成都"}'},
    }
    if stream:
        first = sse_response(
            chat_chunk({"role": "assistant", "reasoning_content": "需要查询"}, model=model_name),
            chat_chunk({"reasoning_content": "天气"}, model=model_name),
            chat_chunk({"tool_calls": [{"index": 0, **tool}]}, model=model_name),
            chat_chunk({}, finish_reason="tool_calls", model=model_name),
            chat_chunk(None, usage=usage, model=model_name),
            "data: [DONE]\n\n",
        )
        final = sse_response(
            chat_chunk({"role": "assistant", "content": "晴"}, model=model_name),
            chat_chunk({}, finish_reason="stop", model=model_name),
            "data: [DONE]\n\n",
        )
    else:
        first = httpx.Response(
            200,
            json=make_chat_reply(
                None,
                model=model_name,
                finish_reason="tool_calls",
                reasoning_content="需要查询天气",
                tool_calls=[tool],
                usage=usage,
            ),
        )
        final = httpx.Response(200, json=make_chat_reply("晴", model=model_name))
    route = respx_mock.post("https://api.deepseek.com/chat/completions").mock(side_effect=[first, final])

    config = make_config(
        OPENAI_CHAT_COMPLETIONS, base_url="https://api.deepseek.com", model=model_name, max_tokens=50, stream=stream
    )
    messages: list[ModelMessage] = [ModelRequest([UserPromptPart("天气")])]
    params = ModelRequestParameters(function_tools=[weather_tool()])
    async with open_model(config) as model:
        response = await model.request(messages, None, params)
        assert response.thinking == "需要查询天气"
        assert response.provider_name == "deepseek"
        assert response.usage.input_tokens == 10
        assert response.usage.output_tokens == 3
        assert response.usage.cache_read_tokens == 6
        followup = await model.request([*messages, response, weather_result("call_1")], None, params)

    assert followup.text == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    assert payload["max_tokens"] == 50
    assert payload["messages"][1]["reasoning_content"] == "需要查询天气"
    assert payload["messages"][1]["tool_calls"][0]["id"] == "call_1"
    assert payload["messages"][2]["tool_call_id"] == "call_1"


@respx.mock(assert_all_called=True)
async def test_chat_stream(app: App, respx_mock: MockRouter):
    """chat 格式：流式分片按 index 拼接，[DONE] 结束"""
    chunks = [
        chat_chunk({"role": "assistant", "content": ""}),
        chat_chunk({"content": "你"}),
        chat_chunk({"content": "好"}),
        chat_chunk({}, finish_reason="stop"),
        chat_chunk(None, usage=chat_usage(3, 2)),
        "data: [DONE]\n\n",
    ]
    route = respx_mock.post("https://api.example.com/chat/completions").mock(return_value=sse_response(*chunks))

    response = await request_model(make_config(OPENAI_CHAT_COMPLETIONS, stream=True), session_affinity="test-affinity")

    request = route.calls[0].request
    assert request.headers["user-agent"] == f"CoolQBot/{PROJECT_VERSION}"
    assert request.headers["x-session-affinity"] == "test-affinity"
    payload = json.loads(request.content)
    assert payload["stream"] is True
    assert payload["stream_options"]["include_usage"] is True
    assert response.text == "你好"
    assert response.finish_reason == "stop"
    assert response.usage.output_tokens == 2


# ----------------------------------------------------------- responses 格式


@respx.mock(assert_all_called=True)
async def test_responses_request_and_response(app: App, respx_mock: MockRouter):
    """Responses 使用标准消息、工具定义和用量字段。"""
    route = respx_mock.post("https://api.example.com/responses").mock(
        return_value=httpx.Response(
            200,
            json=make_responses_reply(
                [
                    {"id": "rs_1", "type": "reasoning", "summary": [{"type": "summary_text", "text": "在想"}]},
                    responses_text("你好呀"),
                ],
                usage=responses_usage(10, 5, cached=2, reasoning=3),
            ),
        )
    )

    response = await request_model(make_config(OPENAI_RESPONSES), tools=[weather_tool()])

    payload = json.loads(route.calls[0].request.content)
    assert payload["input"] == [{"role": "system", "content": "你是一个助手"}, {"role": "user", "content": "你好"}]
    assert payload["store"] is False
    # 工具定义是扁平结构，没有 function 嵌套
    assert payload["tools"][0]["name"] == "get_weather"
    assert "function" not in payload["tools"][0]

    assert response.text == "你好呀"
    assert response.thinking == "在想"
    assert response.finish_reason == "stop"
    assert response.usage.input_tokens == 10
    assert response.usage.output_reasoning_tokens == 3
    assert response.usage.cache_read_tokens == 2


@respx.mock(assert_all_called=True)
async def test_responses_tool_call_and_result(app: App, respx_mock: MockRouter):
    """responses 格式：工具结果作为 function_call_output 回传"""
    route = respx_mock.post("https://api.example.com/responses").mock(
        return_value=httpx.Response(
            200,
            json=make_responses_reply([responses_function_call('{"city": "成都"}')]),
        )
    )

    messages: list[ModelMessage] = [
        ModelRequest([UserPromptPart("天气")]),
        ModelResponse([ToolCallPart("get_weather", {"city": "成都"}, tool_call_id="call_0")]),
        weather_result("call_0"),
    ]
    response = await request_model(make_config(OPENAI_RESPONSES), messages, tools=[weather_tool()])

    payload = json.loads(route.calls[0].request.content)
    assert payload["input"][-1] == {"type": "function_call_output", "call_id": "call_0", "output": "晴"}

    (call,) = response.tool_calls
    assert call.tool_call_id == "call_1"
    assert call.args_as_dict() == {"city": "成都"}


async def test_responses_output_items_round_trip(app: App, respx_mock: MockRouter):
    """Responses 工具回合续传推理项目、函数调用和相应结果。"""
    from src.plugins.llm.providers.model import open_model

    model_name = "gpt-5.4"
    output = [
        {
            "id": "rs_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "需要查询天气"}],
            "encrypted_content": "encrypted",
        },
        responses_function_call('{"city":"成都"}'),
    ]
    route = respx_mock.post("https://api.example.com/responses").mock(
        side_effect=[
            httpx.Response(200, json=make_responses_reply(output, model=model_name)),
            httpx.Response(200, json=make_responses_reply([responses_text("晴")], model=model_name)),
        ]
    )
    messages: list[ModelMessage] = [ModelRequest([UserPromptPart("天气")])]
    params = ModelRequestParameters(function_tools=[weather_tool()])
    async with open_model(make_config(OPENAI_RESPONSES, model=model_name)) as model:
        response = await model.request(messages, None, params)
        followup = await model.request([*messages, response, weather_result("call_1")], None, params)

    assert followup.text == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    user, reasoning, function, result = payload["input"]
    assert user["role"] == "user"
    assert user["content"] == "天气"
    assert payload["store"] is False
    assert reasoning["type"] == "reasoning"
    assert reasoning["id"] == "rs_1"
    assert reasoning["summary"] == output[0]["summary"]
    assert reasoning["encrypted_content"] == "encrypted"
    assert (function["type"], function["id"], function["call_id"]) == ("function_call", "fc_1", "call_1")
    assert function["name"] == "get_weather"
    assert json.loads(function["arguments"]) == {"city": "成都"}
    assert result == {"type": "function_call_output", "call_id": "call_1", "output": "晴"}


@respx.mock(assert_all_called=True)
async def test_responses_stream(app: App, respx_mock: MockRouter):
    """Responses 流式事件累积文字、推理摘要和函数参数。"""
    from src.plugins.llm.providers.model import open_model

    model_name = "gpt-5.4"
    reasoning = {"id": "rs_1", "type": "reasoning", "summary": [], "status": "in_progress"}
    summary_part = {"type": "summary_text", "text": "想"}
    finished_reasoning = {
        **reasoning,
        "status": "completed",
        "summary": [summary_part],
        "encrypted_content": "encrypted",
    }
    summary_event = {"item_id": "rs_1", "output_index": 0, "summary_index": 0}
    arguments = '{"city":"成都"}'
    function = responses_function_call(arguments)
    function_event = {"item_id": "fc_1", "output_index": 2}
    message = responses_text("你好", phase="commentary")
    initial = responses_stream(
        responses_created(model=model_name),
        ("response.output_item.added", {"output_index": 0, "item": reasoning}),
        ("response.reasoning_summary_part.added", {**summary_event, "part": {**summary_part, "text": ""}}),
        ("response.reasoning_summary_text.delta", {**summary_event, "delta": "想"}),
        ("response.reasoning_summary_text.done", {**summary_event, "text": "想"}),
        ("response.reasoning_summary_part.done", {**summary_event, "part": summary_part}),
        ("response.output_item.done", {"output_index": 0, "item": finished_reasoning}),
        *responses_text_events("你", "好", output_index=1, phase="commentary"),
        (
            "response.output_item.added",
            {"output_index": 2, "item": responses_function_call("", status="in_progress")},
        ),
        ("response.function_call_arguments.delta", {**function_event, "delta": '{"city":'}),
        ("response.function_call_arguments.delta", {**function_event, "delta": '"成都"}'}),
        ("response.function_call_arguments.done", {**function_event, "arguments": arguments}),
        ("response.output_item.done", {"output_index": 2, "item": function}),
        (
            "response.completed",
            {
                "response": make_responses_reply(
                    [finished_reasoning, message, function], model=model_name, usage=responses_usage(3, 2)
                )
            },
        ),
    )
    final = responses_stream(
        responses_created(model=model_name, id="resp_followup"),
        *responses_text_events("晴"),
        (
            "response.completed",
            {"response": make_responses_reply([responses_text("晴")], model=model_name, id="resp_followup")},
        ),
    )
    route = respx_mock.post("https://api.example.com/responses").mock(side_effect=[initial, final])

    messages = make_messages()
    params = ModelRequestParameters(function_tools=[weather_tool()])
    async with open_model(make_config(OPENAI_RESPONSES, stream=True, model=model_name)) as model:
        response = await model.request(messages, None, params)
        followup = await model.request([*messages, response, weather_result("call_1")], None, params)

    assert response.text == "你好"
    assert response.thinking == "想"
    (call,) = response.tool_calls
    assert call.tool_call_id == "call_1"
    assert call.tool_name == "get_weather"
    assert call.args_as_dict() == {"city": "成都"}
    assert response.usage.output_tokens == 2

    assert followup.text == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    assert payload["stream"] is True
    assert payload["store"] is False
    system, user, prior_reasoning, prior_message, prior_call, result = payload["input"]
    assert system["role"] == "system"
    assert user["role"] == "user"
    assert (prior_reasoning["type"], prior_reasoning["id"]) == ("reasoning", "rs_1")
    assert prior_reasoning["encrypted_content"] == "encrypted"
    assert (prior_message["role"], prior_message["phase"]) == ("assistant", "commentary")
    assert (prior_call["type"], prior_call["call_id"]) == ("function_call", "call_1")
    assert json.loads(prior_call["arguments"]) == {"city": "成都"}
    assert result == {"type": "function_call_output", "call_id": "call_1", "output": "晴"}


# ----------------------------------------------------------- anthropic 格式


@respx.mock(assert_all_called=True)
async def test_anthropic_request_and_response(app: App, respx_mock: MockRouter):
    """Anthropic 请求使用 SDK 的鉴权和版本，系统提示与工具定义走各自的标准字段。"""
    from anthropic import AsyncAnthropic

    from src.plugins.llm.providers.model import response_completion

    route = respx_mock.post("https://api.example.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json=make_anthropic_reply(
                [
                    {"type": "thinking", "thinking": "在想", "signature": "sig_test"},
                    {"type": "text", "text": "你好呀"},
                ],
                usage={
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 2,
                    "cache_creation_input_tokens": 1,
                },
            ),
        )
    )

    response = await request_model(make_config(ANTHROPIC_MESSAGES), tools=[weather_tool()])

    request = route.calls[0].request
    payload = json.loads(request.content)
    assert request.headers["authorization"] == "Bearer sk-test"
    assert "x-api-key" not in request.headers
    async with AsyncAnthropic(api_key="sk-test") as sdk:
        assert request.headers["anthropic-version"] == sdk.default_headers["anthropic-version"]
    assert payload["system"] == "你是一个助手"
    assert payload["messages"][0] == {"role": "user", "content": [{"type": "text", "text": "你好"}]}
    # 未配置时，Pydantic AI 为未知模型填写 Anthropic 必填的 max_tokens。
    assert payload["max_tokens"] == 16_384
    assert payload["tools"][0]["input_schema"] == {"type": "object", "properties": {}}

    assert response.text == "你好呀"
    assert response.thinking == "在想"
    # stop_reason 已归一化
    assert response.finish_reason == "stop"
    assert response.usage.cache_read_tokens == 2
    assert response.usage.cache_write_tokens == 1
    assert response.usage.input_tokens == 13
    assert response_completion(response).usage.input_tokens == 10


@respx.mock(assert_all_called=True)
async def test_anthropic_tool_result_folds_into_user(app: App, respx_mock: MockRouter):
    """anthropic 格式：tool 角色不存在，工具结果折叠进 user 消息的 tool_result 块"""
    route = respx_mock.post("https://api.example.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json=make_anthropic_reply(
                [{"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "成都"}}],
                stop_reason="tool_use",
            ),
        )
    )

    messages: list[ModelMessage] = [
        ModelRequest([UserPromptPart("天气")]),
        ModelResponse(
            [
                ToolCallPart("get_weather", {"city": "成都"}, tool_call_id="toolu_0"),
                ToolCallPart("get_weather", {"city": "重庆"}, tool_call_id="toolu_x"),
            ]
        ),
        ModelRequest(
            [
                ToolReturnPart("get_weather", "晴", tool_call_id="toolu_0"),
                ToolReturnPart("get_weather", "26 度", tool_call_id="toolu_x"),
            ]
        ),
    ]
    response = await request_model(make_config(ANTHROPIC_MESSAGES), messages, tools=[weather_tool()])

    payload = json.loads(route.calls[0].request.content)
    # 两条工具结果被合并进同一条 user 消息，避免出现连续 user 消息
    assert payload["messages"][-1]["role"] == "user"
    assert [(block["type"], block["tool_use_id"]) for block in payload["messages"][-1]["content"]] == [
        ("tool_result", "toolu_0"),
        ("tool_result", "toolu_x"),
    ]
    assert payload["messages"][1]["content"][0]["type"] == "tool_use"

    (call,) = response.tool_calls
    assert call.tool_call_id == "toolu_1"
    assert call.args_as_dict() == {"city": "成都"}
    assert response.finish_reason == "tool_call"


async def test_anthropic_thinking_blocks_round_trip(app: App, respx_mock: MockRouter):
    """Anthropic 工具回合应原样回传 thinking、signature 与 redacted_thinking。"""
    from src.plugins.llm.providers.model import open_model

    content = [
        {"type": "thinking", "thinking": "需要查询天气", "signature": "sig_1"},
        {"type": "redacted_thinking", "data": "encrypted"},
        {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "成都"}},
    ]
    route = respx_mock.post("https://api.example.com/v1/messages").mock(
        side_effect=[
            httpx.Response(200, json=make_anthropic_reply(content, stop_reason="tool_use")),
            httpx.Response(200, json=make_anthropic_reply([{"type": "text", "text": "晴"}])),
        ]
    )
    messages: list[ModelMessage] = [ModelRequest([UserPromptPart("天气")])]
    params = ModelRequestParameters(function_tools=[weather_tool()])
    async with open_model(make_config(ANTHROPIC_MESSAGES)) as model:
        response = await model.request(messages, None, params)
        followup = await model.request([*messages, response, weather_result("toolu_1")], None, params)

    assert followup.text == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)

    assert payload["messages"][1] == {"role": "assistant", "content": content}


@respx.mock(assert_all_called=True)
async def test_anthropic_image_uses_base64_source(app: App, respx_mock: MockRouter):
    """anthropic 格式：图片用 source.base64，不带 data URI 前缀"""
    route = respx_mock.post("https://api.example.com/v1/messages").mock(
        return_value=httpx.Response(200, json=make_anthropic_reply([{"type": "text", "text": "好"}]))
    )

    messages = [ModelRequest([UserPromptPart(["这是什么", BinaryContent(b"fakeimage", media_type="image/jpeg")])])]
    await request_model(make_config(ANTHROPIC_MESSAGES), messages)

    payload = json.loads(route.calls[0].request.content)
    blocks = payload["messages"][0]["content"]
    source = next(part["source"] for part in blocks if part["type"] == "image")
    assert source["type"] == "base64"
    assert source["media_type"] == "image/jpeg"
    assert source["data"] == base64.b64encode(b"fakeimage").decode()


@respx.mock(assert_all_called=True)
async def test_anthropic_stream(app: App, respx_mock: MockRouter):
    """Anthropic 流累积文字、签名推理和工具参数分片。"""
    from src.plugins.llm.providers.model import open_model, response_completion

    start = (
        "message_start",
        {"message": make_anthropic_reply([], stop_reason=None, usage={"input_tokens": 10, "output_tokens": 0})},
    )
    thinking = {"type": "thinking", "thinking": "", "signature": ""}
    redacted = {"type": "redacted_thinking", "data": "encrypted"}
    text = {"type": "text", "text": "", "citations": None}
    tool = {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}}
    initial = anthropic_stream(
        start,
        ("content_block_start", {"index": 0, "content_block": thinking}),
        ("content_block_delta", {"index": 0, "delta": {"type": "thinking_delta", "thinking": "想"}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "signature_delta", "signature": "sig_1"}}),
        ("content_block_stop", {"index": 0}),
        ("content_block_start", {"index": 1, "content_block": redacted}),
        ("content_block_stop", {"index": 1}),
        ("content_block_start", {"index": 2, "content_block": text}),
        ("content_block_delta", {"index": 2, "delta": {"type": "text_delta", "text": "你"}}),
        ("content_block_delta", {"index": 2, "delta": {"type": "text_delta", "text": "好"}}),
        ("content_block_stop", {"index": 2}),
        ("content_block_start", {"index": 3, "content_block": tool}),
        ("content_block_delta", {"index": 3, "delta": {"type": "input_json_delta", "partial_json": '{"city":'}}),
        ("content_block_delta", {"index": 3, "delta": {"type": "input_json_delta", "partial_json": '"成都"}'}}),
        ("content_block_stop", {"index": 3}),
        ("message_delta", {"delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 7}}),
        ("message_stop", {}),
    )
    final = anthropic_stream(
        start,
        ("content_block_start", {"index": 0, "content_block": text}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "晴"}}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}}),
        ("message_stop", {}),
    )
    route = respx_mock.post("https://api.example.com/v1/messages").mock(side_effect=[initial, final])

    messages = make_messages()
    params = ModelRequestParameters(function_tools=[weather_tool()])
    async with open_model(make_config(ANTHROPIC_MESSAGES, stream=True)) as model:
        response = await model.request(messages, None, params)
        followup = await model.request([*messages, response, weather_result("toolu_1")], None, params)

    assert response.text == "你好"
    assert response_completion(response).reasoning == "想"
    (call,) = response.tool_calls
    assert call.tool_name == "get_weather"
    assert call.args_as_dict() == {"city": "成都"}
    assert response.finish_reason == "tool_call"
    assert response.usage.input_tokens == 10
    assert response.usage.output_tokens == 7
    assert response.model_name == "claude-opus-5"
    assert followup.text == "晴"
    assert followup.finish_reason == "stop"

    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    assert payload["stream"] is True
    assistant_content = payload["messages"][1]["content"]
    assert assistant_content[0] == {"type": "thinking", "thinking": "想", "signature": "sig_1"}
    assert assistant_content[1] == redacted


# ------------------------------------------------------------------ 其他


@pytest.mark.parametrize(
    ("data", "mimetype"),
    [
        (b"\x89PNG\r\n\x1a\nrest", "image/png"),
        (b"\xff\xd8\xffrest", "image/jpeg"),
        (b"GIF89arest", "image/gif"),
        (b"RIFF\x04\x00\x00\x00WEBPrest", "image/webp"),
    ],
)
def test_image_content_detects_mimetype(app: App, data: bytes, mimetype: str):
    """命令入口取得原始字节后应按文件签名识别媒体类型"""
    from src.plugins.llm.schemas import image_from_bytes

    assert image_from_bytes(data).media_type == mimetype


def test_image_content_rejects_unknown_format(app: App):
    """不支持的附件不能伪装成 PNG 发送给供应商"""
    from src.plugins.llm.schemas import image_from_bytes

    with pytest.raises(ValueError, match="不支持的图片格式"):
        image_from_bytes(b"not-an-image")


@respx.mock(assert_all_called=True)
async def test_stream_request_keeps_timeout(app: App, respx_mock: MockRouter):
    """流式请求的读取超时配置能传到实际的请求。"""
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=sse_response(
            chat_chunk({"role": "assistant", "content": "好"}),
            chat_chunk({}, finish_reason="stop"),
            "data: [DONE]\n\n",
        )
    )

    response = await request_model(make_config(OPENAI_CHAT_COMPLETIONS, stream=True, timeout=7))

    assert response.text == "好"
    assert route.calls.last.request.extensions["timeout"] == {"connect": 7, "read": 7, "write": 7, "pool": 7}


async def test_chat_invalid_json_in_stream_raises(app: App, respx_mock: MockRouter):
    """传输中损坏的事件不能让半段回复成功返回。"""
    from src.plugins.llm.providers.support import ProviderError

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=sse_response(chat_chunk({"role": "assistant", "content": "半截"}), "data: not-json\n\n")
    )

    with pytest.raises(ProviderError):
        await request_model(make_config(OPENAI_CHAT_COMPLETIONS, stream=True))


@respx.mock(assert_all_called=True)
async def test_responses_stream_error_raises(app: App, respx_mock: MockRouter):
    """Responses 流中 error 事件不能返回此前累积的部分文本。"""
    from src.plugins.llm.providers.support import ProviderError

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            responses_created(),
            *responses_text_events("部分内容", done=False),
            ("error", {"code": "server_error", "message": "上游流失败", "param": None}),
        )
    )

    with pytest.raises(ProviderError, match="上游流失败"):
        await request_model(make_config(OPENAI_RESPONSES, stream=True))


@respx.mock(assert_all_called=True)
async def test_responses_failed_event_raises(app: App, respx_mock: MockRouter):
    """Responses 的 response.failed 事件应转换为 ProviderError。"""
    from src.plugins.llm.providers.support import ProviderError

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            responses_created(),
            *responses_text_events("部分内容", done=False),
            (
                "response.failed",
                {
                    "response": make_responses_reply(
                        status="failed", error={"code": "server_error", "message": "响应生成失败"}
                    )
                },
            ),
        )
    )

    with pytest.raises(ProviderError, match="响应生成失败"):
        await request_model(make_config(OPENAI_RESPONSES, stream=True))


@respx.mock(assert_all_called=True)
async def test_responses_incomplete_event_marks_length(app: App, respx_mock: MockRouter):
    """Responses 达到输出长度上限时保留已有文本和结束原因。"""
    incomplete = make_responses_reply(
        [responses_text("部分内容", status="incomplete")],
        status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
    )
    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            responses_created(),
            *responses_text_events("部分内容", done=False),
            ("response.incomplete", {"response": incomplete}),
        )
    )

    response = await request_model(make_config(OPENAI_RESPONSES, stream=True))

    assert response.text == "部分内容"
    assert response.finish_reason == "length"


@pytest.mark.parametrize(
    ("protocol", "path"),
    [
        (OPENAI_CHAT_COMPLETIONS, "/chat/completions"),
        (OPENAI_RESPONSES, "/responses"),
        (ANTHROPIC_MESSAGES, "/v1/messages"),
    ],
)
async def test_error_response_raises(app: App, respx_mock: MockRouter, mocker, protocol: str, path: str):
    """标准 HTTP 错误保留供应商的提示，并且只请求一次。"""
    from src.plugins.llm.providers.support import ProviderError

    logger_warning = mocker.patch("src.plugins.llm.providers.support.logger.warning")
    message = "请求过于频繁"
    if protocol == ANTHROPIC_MESSAGES:
        payload = {
            "type": "error",
            "error": {"type": "rate_limit_error", "message": message},
            "request_id": "req_test",
        }
    else:
        payload = {
            "error": {"type": "rate_limit_error", "message": message, "code": "rate_limit_exceeded", "param": None}
        }
    route = respx_mock.post(f"https://api.example.com{path}").respond(429, json=payload)

    with pytest.raises(ProviderError, match=message):
        await request_model(make_config(protocol))

    assert route.call_count == 1
    log_text = " ".join(str(item) for item in logger_warning.call_args_list)
    assert "429" in log_text
    assert message not in log_text


@pytest.mark.parametrize("provider_name", ["gemini", "chat", "responses", "anthropic"])
def test_model_config_rejects_unknown_and_retired_providers(app: App, provider_name: str):
    """配置拒绝未知接口和已移除的旧协议名。"""
    from pydantic import ValidationError

    from src.plugins.llm.config import ModelConfig

    with pytest.raises(ValidationError, match="provider") as error:
        ModelConfig.model_validate({"name": "test-model", "provider": provider_name})
    assert error.value.errors()[0]["type"] == "enum"


def test_provider_names_use_explicit_enum(app: App):
    """配置使用完整的 API 协议枚举，默认走 Chat Completions。"""
    from src.plugins.llm.config import ModelConfig, ProviderName

    assert [item.value for item in ProviderName] == [
        OPENAI_CHAT_COMPLETIONS,
        OPENAI_RESPONSES,
        ANTHROPIC_MESSAGES,
        OPENAI_IMAGES,
    ]
    assert ModelConfig(name="default").provider is ProviderName.OPENAI_CHAT_COMPLETIONS


@pytest.mark.parametrize(
    ("provider_name", "path"),
    [
        (OPENAI_CHAT_COMPLETIONS, "chat/completions"),
        (OPENAI_RESPONSES, "responses"),
        (ANTHROPIC_MESSAGES, "v1/messages"),
    ],
)
async def test_endpoints(app: App, respx_mock: MockRouter, provider_name: str, path: str):
    """实际发送请求时保留代理服务的地址前缀。"""
    base_url = "https://api.example.com/gateway/"
    route = mock_chat_reply(respx_mock, provider_name, base_url=base_url)

    await request_model(make_config(provider_name, base_url=base_url))

    assert str(route.calls.last.request.url) == base_url + path


@respx.mock(assert_all_called=True)
async def test_images_provider_generates(app: App, respx_mock: MockRouter):
    """生图模型通过 Image API 生成图片，请求体带上模型和输出参数。"""
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.shared.drawing.providers import ImagesClient

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    route = respx_mock.post("https://api.example.com/images/generations").mock(
        return_value=httpx.Response(
            200,
            json={
                "created": 1,
                "data": [{"b64_json": base64.b64encode(png).decode()}],
                "usage": {
                    "input_tokens": 3,
                    "input_tokens_details": {"image_tokens": 0, "text_tokens": 3},
                    "output_tokens": 4,
                    "total_tokens": 7,
                },
            },
        )
    )
    config = ModelConfig(
        name="painter",
        provider=ProviderName.OPENAI_IMAGES,
        model="gpt-image-2.5-sunburst",
        base_url="https://api.example.com",
        api_key="sk-test",
        extra_body={"size": "1024x1024"},
    )
    result = await ImagesClient(config).generate("一只猫")

    payload = json.loads(route.calls[0].request.content)
    assert payload == {"model": "gpt-image-2.5-sunburst", "prompt": "一只猫", "size": "1024x1024"}
    assert result.images[0].data == png
    assert result.images[0].media_type == "image/png"
    assert result.usage is not None
    assert result.usage.input_tokens == 3
    assert result.usage.output_tokens == 4


@pytest.mark.parametrize(
    ("provider_name", "expected"),
    [
        (OPENAI_CHAT_COMPLETIONS, {"type": "function", "function": {"name": "generate_image"}}),
        (OPENAI_RESPONSES, {"type": "function", "name": "generate_image"}),
        (ANTHROPIC_MESSAGES, {"type": "tool", "name": "generate_image"}),
    ],
)
async def test_force_tool_choice_payload(app: App, respx_mock: MockRouter, provider_name: str, expected: object):
    """三种对话协议都能把工具选择强制到指定函数。"""
    tool = ToolDefinition(
        name="generate_image", description="画图", parameters_json_schema={"type": "object", "properties": {}}
    )
    route = mock_chat_reply(respx_mock, provider_name)
    await request_model(
        make_config(provider_name),
        [ModelRequest([UserPromptPart("画猫")])],
        tools=[tool, weather_tool()],
        settings=ModelSettings(tool_choice=["generate_image"]),
    )
    assert json.loads(route.calls.last.request.content)["tool_choice"] == expected


async def test_responses_extra_body_tools_validation_and_merge(app: App, respx_mock: MockRouter):
    """extra_body.tools 必须是数组，并和函数工具合并下发。"""
    from src.plugins.llm.providers.support import ProviderError

    invalid = make_config(OPENAI_RESPONSES, extra_body={"tools": {}})
    with pytest.raises(ProviderError, match="工具数组"):
        await request_model(invalid)
    assert not respx_mock.calls

    config = make_config(OPENAI_RESPONSES, extra_body={"tools": [{"type": "web_search"}]})
    route = mock_chat_reply(respx_mock, OPENAI_RESPONSES)
    await request_model(config, tools=[weather_tool()])
    payload = json.loads(route.calls.last.request.content)
    assert {item["type"] for item in payload["tools"]} == {"function", "web_search"}


@pytest.mark.parametrize(
    ("status", "fields", "match"),
    [
        ("failed", {"error": {"code": "server_error", "message": "响应生成失败"}}, "响应生成失败"),
        ("cancelled", {}, "取消|失败"),
        (
            "incomplete",
            {
                "output": [responses_function_call('{"city":"成都"}', status="incomplete")],
                "incomplete_details": {"reason": "max_output_tokens"},
            },
            "工具调用尚未完成",
        ),
    ],
)
async def test_responses_terminal_status_raises(
    app: App, respx_mock: MockRouter, status: str, fields: dict, match: str
):
    """失败、取消或未完成的工具调用不能作为正常回复返回。"""
    from src.plugins.llm.providers.support import ProviderError

    payload = make_responses_reply(status=status, **fields)
    respx_mock.post("https://api.example.com/responses").respond(200, json=payload)
    with pytest.raises(ProviderError, match=match):
        await request_model(make_config(OPENAI_RESPONSES))


@respx.mock(assert_all_called=True)
async def test_responses_stream_returns_refusal(app: App, respx_mock: MockRouter):
    """Responses 流式拒绝提供可显示的文本与标准结束原因。"""
    from src.plugins.llm.providers.model import response_completion

    part = {"type": "refusal", "refusal": "不能"}
    item = {**responses_text(""), "content": [part]}
    block = {"item_id": "msg_1", "output_index": 0, "content_index": 0}
    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            responses_created(),
            (
                "response.output_item.added",
                {"output_index": 0, "item": {**item, "status": "in_progress", "content": []}},
            ),
            ("response.content_part.added", {**block, "part": {**part, "refusal": ""}}),
            ("response.refusal.delta", {**block, "delta": "不"}),
            ("response.refusal.delta", {**block, "delta": "能"}),
            ("response.refusal.done", {**block, "refusal": "不能"}),
            ("response.content_part.done", {**block, "part": part}),
            ("response.output_item.done", {"output_index": 0, "item": item}),
            ("response.completed", {"response": make_responses_reply([item])}),
        )
    )

    response = await request_model(make_config(OPENAI_RESPONSES, stream=True))
    assert response_completion(response).content == "不能"
    assert response.finish_reason == "content_filter"


@pytest.mark.parametrize("settings", [None, ModelSettings(tool_choice="none")], ids=["默认", "禁用工具"])
@respx.mock(assert_all_called=True)
async def test_responses_stream_without_terminal_event_raises(
    app: App, respx_mock: MockRouter, settings: ModelSettings | None
):
    """只收到分片、没有结束事件时不能把半截内容当成功。"""
    from src.plugins.llm.providers.support import ProviderError

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(responses_created(), *responses_text_events("半截", done=False))
    )

    with pytest.raises(ProviderError, match="未完成"):
        await request_model(make_config(OPENAI_RESPONSES, stream=True), settings=settings)


async def test_responses_image_generation_call_parses_and_validates_image(app: App, respx_mock: MockRouter):
    """Responses 的图片结果保留图片字节，图片格式异常会报错。"""
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.responses import responses_images

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    valid = make_responses_reply([responses_image(base64.b64encode(png).decode())])
    corrupt = make_responses_reply([responses_image(base64.b64encode(b"not-an-image").decode())])
    respx_mock.post("https://api.example.com/responses").mock(
        side_effect=[httpx.Response(200, json=valid), httpx.Response(200, json=corrupt)]
    )

    config = make_config(OPENAI_RESPONSES)
    response = await request_model(config)
    assert any(isinstance(part, FilePart) and part.content.data == png for part in response.parts)
    assert responses_images(response).images[0].data == png
    with pytest.raises(ProviderError, match="数据无效"):
        responses_images(await request_model(config))


async def test_images_provider_is_not_chat_provider(app: App):
    """openai_images 只能生图，按对话接口取用时直接报错。"""
    from src.plugins.llm.providers.support import ProviderError

    with pytest.raises(ProviderError, match="只能生图，不能对话"):
        await request_model(make_config(OPENAI_IMAGES))


def test_capabilities_must_match_provider(app: App):
    """能力声明必须是接口做得到的：Image API 只能生图，生图只支持 Image API 与 Responses。"""
    from pydantic import ValidationError

    from src.plugins.llm.config import ModelCapability, ModelConfig

    # openai_images 省略 capabilities 时默认只生图，不会被当成对话模型
    assert ModelConfig(name="painter", provider=OPENAI_IMAGES).capabilities == {ModelCapability.IMAGE_GENERATION}
    with pytest.raises(ValidationError, match="只能生图"):
        ModelConfig(name="painter", provider=OPENAI_IMAGES, capabilities={"text", "image_generation"})
    with pytest.raises(ValidationError, match="暂不支持生图"):
        ModelConfig(name="painter", provider=OPENAI_CHAT_COMPLETIONS, capabilities={"text", "image_generation"})
    # Responses 模型可以同时对话和生图
    both = ModelConfig(name="painter", provider=OPENAI_RESPONSES, capabilities={"text", "image_generation"})
    assert both.capabilities == {ModelCapability.TEXT, ModelCapability.IMAGE_GENERATION}


@respx.mock(assert_all_called=True)
async def test_generate_images_with_responses_model(app: App, respx_mock: MockRouter):
    """既能对话又能生图的 Responses 模型，通过强制原生 image_generation 工具生图。"""
    from src.plugins.llm.shared.drawing.providers import generate_images

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    route = respx_mock.post("https://api.example.com/responses").mock(
        return_value=httpx.Response(
            200,
            json=make_responses_reply([responses_image(base64.b64encode(png).decode())], usage=responses_usage(5, 6)),
        )
    )
    config = make_config(
        OPENAI_RESPONSES,
        capabilities={"text", "image_generation"},
        extra_body={"tools": [{"type": "web_search"}]},
    )
    result = await generate_images(config, "一只猫")

    payload = json.loads(route.calls[0].request.content)
    assert {tool["type"] for tool in payload["tools"]} == {"web_search", "image_generation"}
    assert payload["tool_choice"] == {"type": "image_generation"}
    assert payload["store"] is False
    assert [image.data for image in result.images] == [png]
    assert result.usage is not None
    assert result.usage.output_tokens == 6
    # 不修改原配置
    assert config.extra_body == {"tools": [{"type": "web_search"}]}


@respx.mock(assert_all_called=True)
async def test_generate_images_requires_image_output(app: App, respx_mock: MockRouter):
    """Responses 模型只回了文字、没有图片时报错。"""
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.providers import generate_images

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=httpx.Response(200, json=make_responses_reply([responses_text("这里只回复了文字")]))
    )
    config = make_config(OPENAI_RESPONSES, capabilities={"text", "image_generation"})
    with pytest.raises(ProviderError, match="没有生成图片"):
        await generate_images(config, "一只猫")


async def test_generate_images_rejects_suspended_response(app: App, respx_mock: MockRouter):
    """独立绘图只发一次请求，后台任务还没结束时不能交付图片。"""
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.providers import generate_images

    background = {"background": True, "store": True}
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    create = respx_mock.post("https://api.example.com/responses").respond(
        200,
        json=make_responses_reply(
            [responses_image(base64.b64encode(png).decode())], status="in_progress", **background
        ),
    )
    config = make_config(OPENAI_RESPONSES, capabilities={"text", "image_generation"}, extra_body=background)

    with pytest.raises(ProviderError, match="未完成"):
        await generate_images(config, "一只猫")
    assert create.call_count == 1


@respx.mock(assert_all_called=True)
async def test_images_provider_generation_error(app: App, respx_mock: MockRouter):
    """图片接口报告的标准 HTTP 错误提示会保留下来。"""
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.providers import ImagesClient

    respx_mock.post("https://api.example.com/images/generations").respond(
        400,
        json={"error": {"message": "不支持的尺寸", "type": "invalid_request_error", "param": "size", "code": None}},
    )
    with pytest.raises(ProviderError, match="不支持的尺寸"):
        await ImagesClient(make_config(OPENAI_IMAGES)).generate("一只猫")


@respx.mock(assert_all_called=True)
async def test_images_provider_without_usage_and_session_affinity(app: App, respx_mock: MockRouter):
    """区分未返回用量与明确的零用量，并发送会话头。"""
    from src.plugins.llm.shared.drawing.providers import ImagesClient

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    route = respx_mock.post("https://api.example.com/images/generations").mock(
        return_value=httpx.Response(200, json={"created": 1, "data": [{"b64_json": base64.b64encode(png).decode()}]})
    )
    provider = ImagesClient(make_config(OPENAI_IMAGES), session_affinity="test-affinity")
    result = await provider.generate("一只猫")
    assert result.usage is None
    assert route.calls[0].request.headers["x-session-affinity"] == "test-affinity"


async def test_images_provider_network_errors(app: App, respx_mock: MockRouter):
    """超时和连接错误都要转成 ProviderError。"""
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.providers import ImagesClient

    respx_mock.post("https://api.example.com/images/generations").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ProviderError, match="超时"):
        await ImagesClient(make_config(OPENAI_IMAGES)).generate("一只猫")

    respx_mock.post("https://api.example.com/images/generations").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(ProviderError, match="无法连接图片生成服务"):
        await ImagesClient(make_config(OPENAI_IMAGES)).generate("一只猫")
