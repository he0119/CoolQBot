"""测试三种 API 格式的请求构造与响应解析"""

import json
import tomllib
from pathlib import Path

import httpx
import pytest
import respx
from nonebug import App
from respx import MockRouter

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


def make_messages():
    """构造一段带 system 的对话"""
    from src.plugins.llm.schemas import Message

    return [
        Message(role="system", content="你是一个助手"),
        Message.user("你好"),
    ]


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


def responses_text(text: str) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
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
        "usage": usage if usage is not None else {"input_tokens": 2, "output_tokens": 1},
    }


def mock_chat_reply(respx_mock: MockRouter, provider_name: str, *, base_url: str = "https://api.example.com"):
    match provider_name:
        case "openai_chat_completions":
            path, payload = "/chat/completions", make_chat_reply()
        case "openai_responses":
            path, payload = "/responses", make_responses_reply()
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


def chat_chunk(delta: dict | None, *, finish_reason: str | None = None, usage: dict | None = None) -> str:
    return sse_event(
        {
            "id": "chatcmpl_test",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "test-model",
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
    from src.plugins.llm.providers import get_provider
    from src.plugins.llm.schemas import ToolParam

    tools = [ToolParam(name="get_weather", description="查询天气", parameters={"type": "object"})]
    provider = get_provider(provider_name)(
        make_config(provider_name, extra_body={"tool_choice": "required"}),
    )
    route = mock_chat_reply(respx_mock, provider_name)

    await provider.chat(make_messages(), tools, tool_choice="none")

    payload = json.loads(route.calls.last.request.content)
    assert payload["tools"]
    assert payload["tool_choice"] == expected


# ---------------------------------------------------------------- chat 格式


@respx.mock(assert_all_called=True)
async def test_chat_request_and_response(app: App, respx_mock: MockRouter):
    """chat 格式：system 是一条消息，用量字段为 prompt/completion_tokens"""
    from src.plugins.llm.providers import ChatProvider

    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json=make_chat_reply(
                "你好呀",
                reasoning_content="在想",
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            ),
        )
    )

    provider = ChatProvider(
        make_config(
            OPENAI_CHAT_COMPLETIONS,
            max_tokens=12,
            temperature=0.3,
            extra_body={"tool_choice": "auto", "provider_option": True},
        )
    )
    completion = await provider.chat(make_messages())

    request = route.calls[0].request
    payload = json.loads(request.content)
    assert request.headers["authorization"] == "Bearer sk-test"
    assert request.headers["user-agent"] == f"CoolQBot/{PROJECT_VERSION}"
    assert "x-session-affinity" not in request.headers
    # system 作为普通消息留在 messages 里
    assert payload["messages"][0] == {"role": "system", "content": "你是一个助手"}
    assert payload["messages"][1] == {"role": "user", "content": "你好"}
    assert payload["model"] == "test-model"
    assert payload["max_tokens"] == 12
    assert payload["temperature"] == 0.3
    assert payload["tool_choice"] == "auto"
    assert payload["provider_option"] is True

    assert completion.content == "你好呀"
    assert completion.reasoning == "在想"
    assert completion.finish_reason == "stop"
    assert completion.usage.input_tokens == 10
    assert completion.usage.output_tokens == 5


@respx.mock(assert_all_called=True)
async def test_provider_logs_metadata_without_payload(app: App, respx_mock: MockRouter, mocker):
    """Provider 日志只记录请求元数据，不记录提示词或密钥。"""
    from src.plugins.llm.providers import ChatProvider
    from src.plugins.llm.schemas import Message

    logger_debug = mocker.patch("src.plugins.llm.providers.base.logger.debug")
    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(200, json=make_chat_reply("private-output", model="actual-model"))
    )

    provider = ChatProvider(
        make_config(OPENAI_CHAT_COMPLETIONS, api_key="secret-key"),
        session_affinity="abcdef1234567890",
    )
    await provider.chat([Message.user("private-prompt")])

    log_text = " ".join(str(item) for item in logger_debug.call_args_list)
    assert "abcdef12" in log_text
    assert "test-model" in log_text
    assert "actual-model" in log_text
    assert "private-prompt" not in log_text
    assert "private-output" not in log_text
    assert "secret-key" not in log_text


@respx.mock(assert_all_called=True)
async def test_provider_reports_non_json_response_without_body(app: App, respx_mock: MockRouter, mocker):
    """非 JSON 响应转换为可诊断的 ProviderError，但日志不包含响应正文。"""
    from src.plugins.llm.providers import ChatProvider, ProviderError

    body = "<html>private gateway failure</html>"
    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(502, headers={"content-type": "text/html; charset=utf-8"}, text=body)
    )
    logger_warning = mocker.patch("src.plugins.llm.providers.base.logger.warning")

    provider = ChatProvider(make_config(OPENAI_CHAT_COMPLETIONS), session_affinity="abcdef1234567890")
    with pytest.raises(ProviderError, match=r"无效 JSON.*HTTP 502.*Content-Type=text/html.*位置=1:1"):
        await provider.chat(make_messages())

    log_text = " ".join(str(item) for item in logger_warning.call_args_list)
    assert "abcdef12" in log_text
    assert "HTTP 502" in log_text
    assert "Content-Type=text/html" in log_text
    assert body not in log_text


@respx.mock(assert_all_called=True)
async def test_chat_tools_and_images(app: App, respx_mock: MockRouter):
    """chat 格式：工具嵌套在 function 下，图片用 image_url + data URI"""
    from src.plugins.llm.providers import ChatProvider
    from src.plugins.llm.schemas import ImageContent, Message, ToolParam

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

    tools = [ToolParam(name="get_weather", description="查询天气", parameters={"type": "object", "properties": {}})]
    messages = [Message.user("天气", [ImageContent(data=b"fakeimage", mimetype="image/png")])]

    provider = ChatProvider(make_config(OPENAI_CHAT_COMPLETIONS))
    completion = await provider.chat(messages, tools)

    payload = json.loads(route.calls[0].request.content)
    assert payload["tools"][0]["function"]["name"] == "get_weather"
    content = payload["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "天气"}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")

    assert completion.tool_calls[0].name == "get_weather"
    assert completion.tool_calls[0].arguments == {"city": "成都"}


@pytest.mark.parametrize("reasoning_field", ["reasoning_content", "reasoning"])
async def test_chat_reasoning_content_round_trip(app: App, respx_mock: MockRouter, reasoning_field: str):
    """兼容接口回传的推理字段在工具回合中统一写回 reasoning_content。"""
    from src.plugins.llm.providers import ChatProvider
    from src.plugins.llm.schemas import Message

    reply = make_chat_reply(
        None,
        finish_reason="tool_calls",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city":"成都"}'},
            }
        ],
        **{reasoning_field: "需要查询天气"},
    )
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[httpx.Response(200, json=reply), httpx.Response(200, json=make_chat_reply("晴"))]
    )

    provider = ChatProvider(make_config(OPENAI_CHAT_COMPLETIONS))
    messages = [Message.user("天气")]
    completion = await provider.chat(messages)
    assert completion.reasoning == "需要查询天气"
    followup = await provider.chat([*messages, completion.message, Message.tool("call_1", "晴")])

    assert followup.content == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    assert payload["messages"][1]["reasoning_content"] == "需要查询天气"
    assert payload["messages"][1]["tool_calls"][0]["id"] == "call_1"
    assert payload["messages"][2]["tool_call_id"] == "call_1"


@respx.mock(assert_all_called=True)
async def test_chat_stream(app: App, respx_mock: MockRouter):
    """chat 格式：流式分片按 index 拼接，[DONE] 结束"""
    from src.plugins.llm.providers import ChatProvider

    chunks = [
        chat_chunk({"role": "assistant", "reasoning_content": "想"}),
        chat_chunk({"content": "你"}),
        chat_chunk({"content": "好"}, finish_reason="stop"),
        chat_chunk(None, usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
        "data: [DONE]\n\n",
    ]
    route = respx_mock.post("https://api.example.com/chat/completions").mock(return_value=sse_response(*chunks))

    provider = ChatProvider(make_config(OPENAI_CHAT_COMPLETIONS, stream=True), session_affinity="test-affinity")
    completion = await provider.chat(make_messages())

    request = route.calls[0].request
    assert request.headers["user-agent"] == f"CoolQBot/{PROJECT_VERSION}"
    assert request.headers["x-session-affinity"] == "test-affinity"
    assert completion.content == "你好"
    assert completion.reasoning == "想"
    assert completion.finish_reason == "stop"
    assert completion.usage.output_tokens == 2


# ----------------------------------------------------------- responses 格式


@respx.mock(assert_all_called=True)
async def test_responses_request_and_response(app: App, respx_mock: MockRouter):
    """responses 格式：system 走 instructions，工具定义扁平，用量为 input/output_tokens"""
    from src.plugins.llm.providers import ResponsesProvider
    from src.plugins.llm.schemas import ToolParam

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

    tools = [ToolParam(name="get_weather", description="查询天气", parameters={"type": "object", "properties": {}})]
    provider = ResponsesProvider(make_config(OPENAI_RESPONSES))
    completion = await provider.chat(make_messages(), tools)

    payload = json.loads(route.calls[0].request.content)
    # system 不在 input 里，而是提到顶层 instructions
    assert payload["instructions"] == "你是一个助手"
    assert payload["input"][0]["content"][0] == {"type": "input_text", "text": "你好"}
    # 工具定义是扁平结构，没有 function 嵌套
    assert payload["tools"][0]["name"] == "get_weather"
    assert "function" not in payload["tools"][0]

    assert completion.content == "你好呀"
    assert completion.reasoning == "在想"
    assert completion.finish_reason == "stop"
    assert completion.usage.input_tokens == 10
    assert completion.usage.reasoning_tokens == 3
    assert completion.usage.cache_read_tokens == 2


@respx.mock(assert_all_called=True)
async def test_responses_tool_call_and_result(app: App, respx_mock: MockRouter):
    """responses 格式：工具结果作为 function_call_output 回传"""
    from src.plugins.llm.providers import ResponsesProvider
    from src.plugins.llm.schemas import Message, ToolCall

    route = respx_mock.post("https://api.example.com/responses").mock(
        return_value=httpx.Response(
            200,
            json=make_responses_reply([responses_function_call('{"city": "成都"}')]),
        )
    )

    messages = [
        Message.user("天气"),
        Message.assistant(tool_calls=[ToolCall(id="call_0", name="get_weather", arguments={"city": "成都"})]),
        Message.tool("call_0", "晴"),
    ]
    provider = ResponsesProvider(make_config(OPENAI_RESPONSES))
    completion = await provider.chat(messages)

    payload = json.loads(route.calls[0].request.content)
    assert payload["input"][-1] == {"type": "function_call_output", "call_id": "call_0", "output": "晴"}

    assert completion.tool_calls[0].id == "call_1"
    assert completion.tool_calls[0].arguments == {"city": "成都"}
    assert completion.finish_reason == "tool_calls"


async def test_responses_output_items_round_trip(app: App, respx_mock: MockRouter):
    """Responses 工具回合应把原始 output items 作为顶层 input items 回传。"""
    from src.plugins.llm.providers import ResponsesProvider
    from src.plugins.llm.schemas import Message

    output = [
        {
            "id": "rs_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "需要查询天气"}],
        },
        responses_function_call('{"city":"成都"}'),
    ]
    route = respx_mock.post("https://api.example.com/responses").mock(
        side_effect=[
            httpx.Response(200, json=make_responses_reply(output)),
            httpx.Response(200, json=make_responses_reply([responses_text("晴")])),
        ]
    )
    provider = ResponsesProvider(make_config(OPENAI_RESPONSES))
    messages = [Message.user("天气")]
    completion = await provider.chat(messages)
    followup = await provider.chat([*messages, completion.message, Message.tool("call_1", "晴")])

    assert followup.content == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    user, reasoning, function, result = payload["input"]
    assert user == {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "天气"}]}
    assert reasoning["type"] == "reasoning"
    assert reasoning["id"] == "rs_1"
    assert reasoning["summary"] == output[0]["summary"]
    assert (function["type"], function["id"], function["call_id"]) == ("function_call", "fc_1", "call_1")
    assert function["name"] == "get_weather"
    assert json.loads(function["arguments"]) == {"city": "成都"}
    assert result == {"type": "function_call_output", "call_id": "call_1", "output": "晴"}


@respx.mock(assert_all_called=True)
async def test_responses_stream(app: App, respx_mock: MockRouter):
    """工具参数按事件累积，网关省略终止快照的 output 时保留已收到的输出。"""
    from src.plugins.llm.providers import ResponsesProvider
    from src.plugins.llm.schemas import Message

    reasoning = {"id": "rs_1", "type": "reasoning", "summary": []}
    message = {**responses_text(""), "status": "in_progress", "content": [], "phase": "commentary"}
    function = responses_function_call("", status="in_progress")
    response = responses_stream(
        ("response.created", {"response": make_responses_reply(status="in_progress")}),
        ("response.output_item.added", {"output_index": 0, "item": reasoning}),
        (
            "response.reasoning_summary_text.delta",
            {"item_id": "rs_1", "output_index": 0, "summary_index": 0, "delta": "想"},
        ),
        (
            "response.output_item.done",
            {
                "output_index": 0,
                "item": {
                    **reasoning,
                    "summary": [{"type": "summary_text", "text": "想"}],
                    "encrypted_content": "encrypted",
                },
            },
        ),
        ("response.output_item.added", {"output_index": 1, "item": message}),
        ("response.output_text.delta", {"item_id": "msg_1", "output_index": 1, "content_index": 0, "delta": "你"}),
        ("response.output_text.delta", {"item_id": "msg_1", "output_index": 1, "content_index": 0, "delta": "好"}),
        ("response.output_item.done", {"output_index": 1, "item": {**responses_text("你好"), "phase": "commentary"}}),
        ("response.output_item.added", {"output_index": 2, "item": function}),
        (
            "response.function_call_arguments.delta",
            {"item_id": "fc_1", "output_index": 2, "delta": '{"city":'},
        ),
        (
            "response.function_call_arguments.done",
            {"item_id": "fc_1", "output_index": 2, "name": "get_weather", "arguments": '{"city": "成都"}'},
        ),
        ("response.output_item.done", {"output_index": 2, "item": responses_function_call('{"city": "成都"}')}),
        ("response.completed", {"response": {"model": "test-model", "usage": responses_usage(3, 2)}}),
    )
    final = responses_stream(
        ("response.created", {"response": make_responses_reply(status="in_progress")}),
        ("response.completed", {"response": make_responses_reply([responses_text("晴")])}),
    )
    route = respx_mock.post("https://api.example.com/responses").mock(side_effect=[response, final])

    provider = ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True))
    completion = await provider.chat(make_messages())

    assert completion.content == "你好"
    assert completion.reasoning == "想"
    assert completion.tool_calls[0].id == "call_1"
    assert completion.tool_calls[0].name == "get_weather"
    assert completion.tool_calls[0].arguments == {"city": "成都"}
    assert completion.usage.output_tokens == 2

    followup = await provider.chat([Message.user("天气"), completion.message, Message.tool("call_1", "晴")])
    assert followup.content == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    assert [item["type"] for item in payload["input"]] == [
        "message",
        "reasoning",
        "message",
        "function_call",
        "function_call_output",
    ]
    assert payload["input"][1]["id"] == "rs_1"
    assert payload["input"][1]["encrypted_content"] == "encrypted"
    assert payload["input"][2]["id"] == "msg_1"
    assert payload["input"][2]["phase"] == "commentary"
    assert payload["input"][3]["id"] == "fc_1"
    assert payload["input"][3]["call_id"] == "call_1"
    assert json.loads(payload["input"][3]["arguments"]) == {"city": "成都"}


# ----------------------------------------------------------- anthropic 格式


@respx.mock(assert_all_called=True)
async def test_anthropic_request_and_response(app: App, respx_mock: MockRouter):
    """anthropic 格式：x-api-key 认证，system 提到顶层，工具用 input_schema"""
    from src.plugins.llm.providers import AnthropicProvider
    from src.plugins.llm.schemas import ToolParam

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

    tools = [ToolParam(name="get_weather", description="查询天气", parameters={"type": "object", "properties": {}})]
    provider = AnthropicProvider(make_config(ANTHROPIC_MESSAGES))
    completion = await provider.chat(make_messages(), tools)

    request = route.calls[0].request
    payload = json.loads(request.content)
    # Anthropic 用 x-api-key 而非 Bearer
    assert request.headers["x-api-key"] == "sk-test"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert payload["system"] == "你是一个助手"
    assert payload["messages"][0] == {"role": "user", "content": [{"type": "text", "text": "你好"}]}
    # max_tokens 是必填项
    assert payload["max_tokens"] > 0
    assert payload["tools"][0]["input_schema"] == {"type": "object", "properties": {}}

    assert completion.content == "你好呀"
    assert completion.reasoning == "在想"
    # stop_reason 已归一化
    assert completion.finish_reason == "stop"
    assert completion.usage.cache_read_tokens == 2
    assert completion.usage.cache_write_tokens == 1


@respx.mock(assert_all_called=True)
async def test_anthropic_tool_result_folds_into_user(app: App, respx_mock: MockRouter):
    """anthropic 格式：tool 角色不存在，工具结果折叠进 user 消息的 tool_result 块"""
    from src.plugins.llm.providers import AnthropicProvider
    from src.plugins.llm.schemas import Message, ToolCall

    route = respx_mock.post("https://api.example.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json=make_anthropic_reply(
                [{"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "成都"}}],
                stop_reason="tool_use",
            ),
        )
    )

    messages = [
        Message.user("天气"),
        Message.assistant(tool_calls=[ToolCall(id="toolu_0", name="get_weather", arguments={"city": "成都"})]),
        Message.tool("toolu_0", "晴"),
        Message.tool("toolu_x", "26 度"),
    ]
    provider = AnthropicProvider(make_config(ANTHROPIC_MESSAGES))
    completion = await provider.chat(messages)

    payload = json.loads(route.calls[0].request.content)
    # 两条工具结果被合并进同一条 user 消息，避免出现连续 user 消息
    assert payload["messages"][-1]["role"] == "user"
    assert [b["type"] for b in payload["messages"][-1]["content"]] == ["tool_result", "tool_result"]
    assert payload["messages"][1]["content"][0]["type"] == "tool_use"

    assert completion.tool_calls[0].id == "toolu_1"
    assert completion.tool_calls[0].arguments == {"city": "成都"}
    assert completion.finish_reason == "tool_calls"


async def test_anthropic_thinking_blocks_round_trip(app: App, respx_mock: MockRouter):
    """Anthropic 工具回合应原样回传 thinking、signature 与 redacted_thinking。"""
    from src.plugins.llm.providers import AnthropicProvider
    from src.plugins.llm.schemas import Message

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
    provider = AnthropicProvider(make_config(ANTHROPIC_MESSAGES))
    messages = [Message.user("天气")]
    completion = await provider.chat(messages)
    followup = await provider.chat([*messages, completion.message, Message.tool("toolu_1", "晴")])

    assert followup.content == "晴"
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)

    assert payload["messages"][1] == {"role": "assistant", "content": content}


@respx.mock(assert_all_called=True)
async def test_anthropic_image_uses_base64_source(app: App, respx_mock: MockRouter):
    """anthropic 格式：图片用 source.base64，不带 data URI 前缀"""
    from src.plugins.llm.providers import AnthropicProvider
    from src.plugins.llm.schemas import ImageContent, Message

    route = respx_mock.post("https://api.example.com/v1/messages").mock(
        return_value=httpx.Response(200, json=make_anthropic_reply([{"type": "text", "text": "好"}]))
    )

    messages = [Message.user("这是什么", [ImageContent(data=b"fakeimage", mimetype="image/jpeg")])]
    provider = AnthropicProvider(make_config(ANTHROPIC_MESSAGES))
    await provider.chat(messages)

    payload = json.loads(route.calls[0].request.content)
    source = payload["messages"][0]["content"][0]["source"]
    assert source["type"] == "base64"
    assert source["media_type"] == "image/jpeg"
    assert not source["data"].startswith("data:")


@respx.mock(assert_all_called=True)
async def test_anthropic_stream(app: App, respx_mock: MockRouter):
    """anthropic 格式：内容块按 index 累积，工具入参是 partial_json 分片"""
    from src.plugins.llm.providers import AnthropicProvider
    from src.plugins.llm.schemas import Message

    chunks = [
        sse_event(
            {
                "type": "message_start",
                "message": make_anthropic_reply([], stop_reason=None, usage={"input_tokens": 10, "output_tokens": 0}),
            },
            event="message_start",
        ),
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,'
        '"content_block":{"type":"thinking","thinking":"","signature":""}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
        '"delta":{"type":"thinking_delta","thinking":"想"}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
        '"delta":{"type":"signature_delta","signature":"sig_1"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":1,'
        '"content_block":{"type":"redacted_thinking","data":"encrypted"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":2,'
        '"content_block":{"type":"text","text":""}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,'
        '"delta":{"type":"text_delta","text":"你好"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":2}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":3,'
        '"content_block":{"type":"tool_use","id":"toolu_1","name":"get_weather","input":{}}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":3,'
        '"delta":{"type":"input_json_delta","partial_json":"{\\"city\\":"}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":3,'
        '"delta":{"type":"input_json_delta","partial_json":" \\"成都\\"}"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":3}\n\n',
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},'
        '"usage":{"output_tokens":7}}\n\n',
        'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]
    route = respx_mock.post("https://api.example.com/v1/messages").mock(
        side_effect=[sse_response(*chunks), sse_response(*chunks)]
    )

    provider = AnthropicProvider(make_config(ANTHROPIC_MESSAGES, stream=True))
    completion = await provider.chat(make_messages())

    assert completion.content == "你好"
    assert completion.reasoning == "想"
    assert completion.tool_calls[0].name == "get_weather"
    assert completion.tool_calls[0].arguments == {"city": "成都"}
    assert completion.finish_reason == "tool_calls"
    assert completion.usage.input_tokens == 10
    assert completion.usage.output_tokens == 7
    assert completion.model == "claude-opus-5"

    await provider.chat([Message.user("天气"), completion.message, Message.tool("toolu_1", "晴")])
    assert route.call_count == 2
    payload = json.loads(route.calls.last.request.content)
    assistant_content = payload["messages"][1]["content"]
    assert assistant_content[0] == {"type": "thinking", "thinking": "想", "signature": "sig_1"}
    assert assistant_content[1] == {"type": "redacted_thinking", "data": "encrypted"}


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
    from src.plugins.llm.schemas import ImageContent

    assert ImageContent.from_bytes(data).mimetype == mimetype


def test_image_content_rejects_unknown_format(app: App):
    """不支持的附件不能伪装成 PNG 发送给供应商"""
    from src.plugins.llm.schemas import ImageContent

    with pytest.raises(ValueError, match="不支持的图片格式"):
        ImageContent.from_bytes(b"not-an-image")


@respx.mock(assert_all_called=True)
async def test_stream_request_keeps_timeout(app: App, respx_mock: MockRouter):
    """流式请求的读取超时配置能传到实际的请求。"""
    from src.plugins.llm.providers import ChatProvider

    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=sse_response(chat_chunk({"content": "好"}, finish_reason="stop"), "data: [DONE]\n\n")
    )

    provider = ChatProvider(make_config(OPENAI_CHAT_COMPLETIONS, stream=True, timeout=7))
    completion = await provider.chat(make_messages())

    assert completion.content == "好"
    assert route.calls.last.request.extensions["timeout"] == {"connect": 7, "read": 7, "write": 7, "pool": 7}


@pytest.mark.parametrize(("data", "match"), [("not-json", "无效 JSON"), ("[]", "顶层不是对象")])
async def test_invalid_sse_payload_raises(app: App, respx_mock: MockRouter, data: str, match: str):
    """有损坏内容的流式响应应给出可读错误。"""
    from src.plugins.llm.providers import ChatProvider, ProviderError

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=sse_response(chat_chunk({"content": "半截"}), f"data: {data}\n\n", "data: [DONE]\n\n")
    )

    with pytest.raises(ProviderError, match=match):
        await ChatProvider(make_config(OPENAI_CHAT_COMPLETIONS, stream=True)).chat(make_messages())


@respx.mock(assert_all_called=True)
async def test_responses_stream_error_raises(app: App, respx_mock: MockRouter):
    """Responses 流中 error 事件不能返回此前累积的部分文本。"""
    from src.plugins.llm.providers import ProviderError, ResponsesProvider

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            ("response.created", {"response": make_responses_reply(status="in_progress")}),
            (
                "response.output_text.delta",
                {"item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "部分内容"},
            ),
            ("error", {"code": "server_error", "message": "上游流失败", "param": None}),
        )
    )

    provider = ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True))
    with pytest.raises(ProviderError, match="上游流失败"):
        await provider.chat(make_messages())


@respx.mock(assert_all_called=True)
async def test_responses_failed_event_raises(app: App, respx_mock: MockRouter):
    """Responses 的 response.failed 事件应转换为 ProviderError。"""
    from src.plugins.llm.providers import ProviderError, ResponsesProvider

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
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

    provider = ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True))
    with pytest.raises(ProviderError, match="响应生成失败"):
        await provider.chat(make_messages())


@respx.mock(assert_all_called=True)
async def test_responses_incomplete_event_marks_length(app: App, respx_mock: MockRouter):
    """Responses 因输出 token 上限中止时应保留文本并标记 length。"""
    from src.plugins.llm.providers import ResponsesProvider

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            ("response.created", {"response": make_responses_reply(status="in_progress")}),
            (
                "response.output_text.delta",
                {"item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "部分内容"},
            ),
            (
                "response.incomplete",
                {"response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}},
            ),
        )
    )

    provider = ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True))
    completion = await provider.chat(make_messages())

    assert completion.content == "部分内容"
    assert completion.finish_reason == "length"


@respx.mock(assert_all_called=True)
async def test_error_response_raises(app: App, respx_mock: MockRouter):
    """错误响应转换成 ProviderError"""
    from src.plugins.llm.providers import ChatProvider, ProviderError

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(401, json={"error": {"message": "无效的密钥"}})
    )

    provider = ChatProvider(make_config(OPENAI_CHAT_COMPLETIONS))
    with pytest.raises(ProviderError, match="无效的密钥"):
        await provider.chat(make_messages())


async def test_get_provider_unknown(app: App):
    """未知格式给出明确提示"""
    from src.plugins.llm.providers import ProviderError, get_provider

    with pytest.raises(ProviderError, match="不支持的 API 格式"):
        get_provider("gemini")


def test_provider_names_use_explicit_enum(app: App):
    """配置和注册表共享完整的 API 协议枚举。"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.providers import PROVIDERS, ChatProvider, ProviderName, get_provider

    assert [item.value for item in ProviderName] == [
        OPENAI_CHAT_COMPLETIONS,
        OPENAI_RESPONSES,
        ANTHROPIC_MESSAGES,
        "openai_images",
    ]
    # openai_images 只能生图，不注册为对话接口
    assert set(PROVIDERS) == set(ProviderName) - {ProviderName.OPENAI_IMAGES}
    assert ModelConfig(name="default").provider is ProviderName.OPENAI_CHAT_COMPLETIONS
    assert get_provider(ProviderName.OPENAI_CHAT_COMPLETIONS) is ChatProvider


@pytest.mark.parametrize(
    ("legacy_name", "provider_name"),
    [
        ("chat", OPENAI_CHAT_COMPLETIONS),
        ("responses", OPENAI_RESPONSES),
        ("anthropic", ANTHROPIC_MESSAGES),
    ],
)
def test_legacy_provider_names_are_temporarily_supported(
    app: App,
    mocker,
    legacy_name: str,
    provider_name: str,
):
    """旧名称当前仍可用，但会提示在下个版本前迁移。"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.providers import get_provider

    logger_warning = mocker.patch("src.plugins.llm.config.logger.warning")

    model = ModelConfig.model_validate({"name": "legacy", "provider": legacy_name})

    assert model.provider.value == provider_name
    assert get_provider(legacy_name) is get_provider(provider_name)
    logger_warning.assert_called_once_with(
        "模型 Provider 配置已弃用（模型={}，旧值={}，新值={}，将在下个版本移除）",
        "legacy",
        legacy_name,
        provider_name,
    )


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
    from src.plugins.llm.providers import get_provider

    base_url = "https://api.example.com/gateway/"
    route = mock_chat_reply(respx_mock, provider_name, base_url=base_url)
    provider = get_provider(provider_name)(make_config(provider_name, base_url=base_url))

    await provider.chat(make_messages())

    assert str(route.calls.last.request.url) == base_url + path


@respx.mock(assert_all_called=True)
async def test_images_provider_generates(app: App, respx_mock: MockRouter):
    """生图模型通过 Image API 生成图片，请求体带上模型和输出参数。"""
    import base64

    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.providers import ImagesClient, ProviderName

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    route = respx_mock.post("https://api.example.com/images/generations").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [{"b64_json": base64.b64encode(png).decode()}],
                "usage": {"input_tokens": 3, "output_tokens": 4},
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
    assert result.images[0].mimetype == "image/png"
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
    from src.plugins.llm.providers import get_provider
    from src.plugins.llm.schemas import ForceTool, Message, ToolParam

    tools = [ToolParam(name="generate_image", description="画图", parameters={"type": "object", "properties": {}})]
    provider = get_provider(provider_name)(make_config(provider_name))
    route = mock_chat_reply(respx_mock, provider_name)
    await provider.chat([Message.user("画猫")], tools, tool_choice=ForceTool("generate_image"))
    assert json.loads(route.calls.last.request.content)["tool_choice"] == expected


async def test_responses_extra_body_tools_validation_and_merge(app: App, respx_mock: MockRouter):
    """extra_body.tools 必须是数组，并和函数工具合并下发。"""
    from src.plugins.llm.providers import ProviderError, ResponsesProvider
    from src.plugins.llm.schemas import Message, ToolParam

    invalid = ResponsesProvider(make_config(OPENAI_RESPONSES, extra_body={"tools": {}}))
    with pytest.raises(ProviderError, match="工具数组"):
        await invalid.chat([Message.user("你好")])
    assert not respx_mock.calls

    tools = [ToolParam(name="get_weather", description="天气", parameters={"type": "object"})]
    provider = ResponsesProvider(make_config(OPENAI_RESPONSES, extra_body={"tools": [{"type": "web_search"}]}))
    route = mock_chat_reply(respx_mock, OPENAI_RESPONSES)
    await provider.chat([Message.user("你好")], tools)
    payload = json.loads(route.calls.last.request.content)
    assert [item["type"] for item in payload["tools"]] == ["function", "web_search"]


@pytest.mark.parametrize(
    ("status", "output", "match"),
    [
        ("failed", [], "失败或已取消"),
        ("cancelled", [], "失败或已取消"),
        ("incomplete", [responses_function_call("{}", status="in_progress")], "工具调用尚未完成"),
    ],
)
async def test_responses_terminal_status_raises(
    app: App, respx_mock: MockRouter, status: str, output: list, match: str
):
    """失败、取消和工具调用未完成的响应要明确报错。"""
    from src.plugins.llm.providers import ProviderError, ResponsesProvider

    respx_mock.post("https://api.example.com/responses").respond(200, json=make_responses_reply(output, status=status))
    with pytest.raises(ProviderError, match=match):
        await ResponsesProvider(make_config(OPENAI_RESPONSES)).chat(make_messages())


@respx.mock(assert_all_called=True)
async def test_responses_stream_terminal_snapshot_with_refusal(app: App, respx_mock: MockRouter):
    """结束事件带完整快照时以快照为准，拒绝内容并入正文。"""
    from src.plugins.llm.providers import ResponsesProvider

    output = [{**responses_text(""), "content": [{"type": "refusal", "refusal": "不能"}]}]
    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            ("response.created", {"response": make_responses_reply(status="in_progress")}),
            (
                "response.refusal.delta",
                {"item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "先前片段"},
            ),
            ("response.completed", {"response": make_responses_reply(output)}),
        )
    )

    completion = await ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True)).chat(make_messages())
    assert completion.content == "不能"


@respx.mock(assert_all_called=True)
async def test_responses_stream_without_terminal_event_raises(app: App, respx_mock: MockRouter):
    """只收到分片、没有结束事件时不能把半截内容当成功。"""
    from src.plugins.llm.providers import ProviderError, ResponsesProvider

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            ("response.created", {"response": make_responses_reply(status="in_progress")}),
            (
                "response.output_text.delta",
                {"item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "半截"},
            ),
        )
    )

    with pytest.raises(ProviderError, match="流式响应中断"):
        await ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True)).chat(make_messages())


@respx.mock(assert_all_called=True)
async def test_responses_incomplete_with_tool_calls_raises(app: App, respx_mock: MockRouter):
    """不完整响应里出现工具调用时整轮报错，避免执行半截参数。"""
    from src.plugins.llm.providers import ProviderError, ResponsesProvider

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=responses_stream(
            ("response.created", {"response": make_responses_reply(status="in_progress")}),
            ("response.output_item.done", {"output_index": 0, "item": responses_function_call("{}")}),
            ("response.incomplete", {"response": {"status": "incomplete"}}),
        )
    )

    with pytest.raises(ProviderError, match="工具调用尚未完成"):
        await ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True)).chat(make_messages())


async def test_responses_image_generation_call_parses_and_rejects(app: App, respx_mock: MockRouter):
    """解析图片生成结果，损坏的 base64 要转成明确的错误。"""
    import base64

    from src.plugins.llm.providers import ProviderError, ResponsesProvider

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    image = {"type": "image_generation_call", "id": "ig_1", "status": "completed"}
    respx_mock.post("https://api.example.com/responses").mock(
        side_effect=[
            httpx.Response(200, json=make_responses_reply([{**image, "result": base64.b64encode(png).decode()}])),
            httpx.Response(200, json=make_responses_reply([{**image, "result": "@@@"}])),
        ]
    )
    provider = ResponsesProvider(make_config(OPENAI_RESPONSES))
    completion = await provider.chat(make_messages())
    assert completion.images[0].data == png
    with pytest.raises(ProviderError, match="数据无效"):
        await provider.chat(make_messages())


@pytest.mark.parametrize(("arguments", "match"), [("oops", "无效 JSON"), ("[]", "JSON 对象")])
async def test_responses_invalid_tool_arguments_raise(app: App, respx_mock: MockRouter, arguments: str, match: str):
    """工具参数不是 JSON 对象时直接报错。"""
    from src.plugins.llm.providers import ProviderError, ResponsesProvider

    respx_mock.post("https://api.example.com/responses").respond(
        200, json=make_responses_reply([responses_function_call(arguments)])
    )
    with pytest.raises(ProviderError, match=match):
        await ResponsesProvider(make_config(OPENAI_RESPONSES)).chat(make_messages())


async def test_responses_stream_flushes_terminal_event_without_trailing_blank_line(app: App, respx_mock: MockRouter):
    """连接关闭时，仍应处理末尾缺少空行的最终事件。"""
    from src.plugins.llm.providers import ResponsesProvider

    terminal = sse_event(
        {
            "type": "response.completed",
            "sequence_number": 1,
            "response": make_responses_reply([responses_text("好")]),
        },
        event="response.completed",
    ).rstrip("\n")
    created = sse_event(
        {"type": "response.created", "sequence_number": 0, "response": make_responses_reply(status="in_progress")},
        event="response.created",
    )
    respx_mock.post("https://api.example.com/responses").mock(return_value=sse_response(created, terminal))

    completion = await ResponsesProvider(make_config(OPENAI_RESPONSES, stream=True)).chat(make_messages())
    assert completion.content == "好"
    assert completion.finish_reason == "stop"


def test_images_provider_is_not_chat_provider(app: App):
    """openai_images 只能生图，按对话接口取用时直接报错。"""
    from src.plugins.llm.providers import ProviderError, get_provider

    with pytest.raises(ProviderError, match="只能生图，不能对话"):
        get_provider(OPENAI_IMAGES)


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
    import base64

    from src.plugins.llm.providers import generate_images

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    route = respx_mock.post("https://api.example.com/responses").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [{"type": "image_generation_call", "result": base64.b64encode(png).decode()}],
                "usage": {"input_tokens": 5, "output_tokens": 6},
            },
        )
    )
    config = make_config(
        OPENAI_RESPONSES,
        capabilities={"text", "image_generation"},
        extra_body={"tools": [{"type": "web_search"}]},
    )
    result = await generate_images(config, "一只猫")

    payload = json.loads(route.calls[0].request.content)
    assert payload["tools"] == [{"type": "web_search"}, {"type": "image_generation"}]
    assert payload["tool_choice"] == {"type": "image_generation"}
    assert [image.data for image in result.images] == [png]
    assert result.usage.output_tokens == 6
    # 不修改原配置
    assert config.extra_body == {"tools": [{"type": "web_search"}]}


@respx.mock(assert_all_called=True)
async def test_generate_images_requires_image_output(app: App, respx_mock: MockRouter):
    """Responses 模型只回了文字、没有图片时报错。"""
    from src.plugins.llm.providers import ProviderError, generate_images

    respx_mock.post("https://api.example.com/responses").mock(
        return_value=httpx.Response(200, json={"status": "completed", "output": []})
    )
    config = make_config(OPENAI_RESPONSES, capabilities={"text", "image_generation"})
    with pytest.raises(ProviderError, match="没有生成图片"):
        await generate_images(config, "一只猫")


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"data": []}, "没有返回图片数据"),
        ({"data": [{}]}, "没有返回 base64"),
        ({"data": [{"b64_json": "@@@"}]}, "数据无效"),
    ],
)
@respx.mock(assert_all_called=True)
async def test_images_provider_generation_errors(app: App, respx_mock: MockRouter, payload: dict, match: str):
    """图片接口返回异常数据时给出可读的错误。"""
    from src.plugins.llm.providers import ImagesClient, ProviderError

    respx_mock.post("https://api.example.com/images/generations").mock(return_value=httpx.Response(200, json=payload))
    with pytest.raises(ProviderError, match=match):
        await ImagesClient(make_config(OPENAI_IMAGES)).generate("一只猫")


@respx.mock(assert_all_called=True)
async def test_images_provider_without_usage_and_session_affinity(app: App, respx_mock: MockRouter):
    """区分未返回用量与明确的零用量，并发送会话头。"""
    import base64

    from src.plugins.llm.providers import ImagesClient

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    route = respx_mock.post("https://api.example.com/images/generations").mock(
        return_value=httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]})
    )
    provider = ImagesClient(make_config(OPENAI_IMAGES), session_affinity="test-affinity")
    result = await provider.generate("一只猫")
    assert result.usage is None
    assert route.calls[0].request.headers["x-session-affinity"] == "test-affinity"


async def test_images_provider_network_errors(app: App, respx_mock: MockRouter):
    """超时和连接错误都要转成 ProviderError。"""
    from src.plugins.llm.providers import ImagesClient, ProviderError

    respx_mock.post("https://api.example.com/images/generations").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ProviderError, match="超时"):
        await ImagesClient(make_config(OPENAI_IMAGES)).generate("一只猫")

    respx_mock.post("https://api.example.com/images/generations").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(ProviderError, match="请求失败"):
        await ImagesClient(make_config(OPENAI_IMAGES)).generate("一只猫")
