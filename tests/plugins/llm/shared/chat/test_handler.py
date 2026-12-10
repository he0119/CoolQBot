"""测试共用的模型调用、会话和工具预算。"""

import asyncio
import json
from uuid import UUID

import httpx2
import pytest
from httpx2_respx import MockRouter
from nonebug import App
from pydantic_ai import Tool

from tests.plugins.llm.provider_fakes import (
    chat_chunk,
    chat_usage,
    chat_wire_reply,
    sse_response,
)


@pytest.fixture
def weather_tool(mocker):
    """只提供一个本地工具，记录实际执行的次数。"""
    queried = mocker.AsyncMock(return_value="晴")

    async def get_weather() -> str:
        return await queried()

    tool = Tool(get_weather, description="查询天气")
    mocker.patch(
        "src.plugins.llm.shared.chat.handler.collect_tools",
        side_effect=lambda *, enable_tools, allow_image: [tool] if enable_tools else [],
    )
    return queried


def test_session_affinity_is_per_conversation(app: App, mock_models):
    """每个 LLM 对话上下文使用独立的随机亲和键"""
    from src.plugins.llm.shared.chat.handler import LLMHandler

    first = LLMHandler("test-model")
    second = LLMHandler("test-model")

    assert UUID(first.session_affinity).version == 4
    assert UUID(second.session_affinity).version == 4
    assert first.session_affinity != second.session_affinity


async def test_llm_handler_logs_metadata_without_content(app: App, mock_models, mocker, respx_mock: MockRouter):
    """会话日志使用随机关联 ID 和长度，不记录输入输出正文。"""
    from src.plugins.llm.shared.chat.handler import LLMHandler

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=chat_wire_reply(content="private-output", model="actual-model"),
    )
    logger_info = mocker.patch("src.plugins.llm.shared.chat.handler.logger.info")
    handler = LLMHandler("test-model", session_affinity="abcdef1234567890")

    await handler.ask("private-input")

    log_text = " ".join(str(item) for item in logger_info.call_args_list)
    assert "abcdef12" in log_text
    assert "test-model" in log_text
    assert "actual-model" in log_text
    assert "工具" in log_text
    assert "网页搜索" not in log_text
    assert "private-input" not in log_text
    assert "private-output" not in log_text


async def test_request_wait_notice_repeats_until_final_completion(
    app: App, mock_models, mocker, respx_mock: MockRouter, weather_tool
):
    """等待提示持续到回复完成，工具次数只统计成功执行的调用。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.shared.chat.handler import LLMHandler

    model, _ = mock_models
    model.stream = True
    first_notice_sent = asyncio.Event()
    second_request_started = asyncio.Event()
    second_notice_sent = asyncio.Event()
    second_notice_cancelled = asyncio.Event()
    notices: list[tuple[int, int, int]] = []

    async def first_reply(request: httpx2.Request) -> httpx2.Response:
        assert json.loads(request.content)["stream"] is True
        await first_notice_sent.wait()
        return sse_response(
            chat_chunk({"role": "assistant", "content": ""}),
            chat_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_0",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": "{}"},
                        },
                        {
                            "index": 1,
                            "id": "call_unknown",
                            "type": "function",
                            "function": {"name": "unknown", "arguments": "{}"},
                        },
                    ]
                },
            ),
            chat_chunk({}, finish_reason="tool_calls"),
            chat_chunk(None, usage=chat_usage(2, 1)),
            "data: [DONE]\n\n",
        )

    async def second_reply(request: httpx2.Request) -> httpx2.Response:
        assert json.loads(request.content)["stream"] is True
        second_request_started.set()
        await second_notice_sent.wait()
        return sse_response(
            chat_chunk({"role": "assistant", "content": ""}),
            chat_chunk({"content": "天气是"}),
            chat_chunk({"content": "晴。"}),
            chat_chunk({}, finish_reason="stop"),
            chat_chunk(None, usage=chat_usage(4, 3)),
            "data: [DONE]\n\n",
        )

    async def notify(count: int, request_count: int, tool_call_count: int) -> None:
        notices.append((count, request_count, tool_call_count))
        if count == 1:
            first_notice_sent.set()
            await second_request_started.wait()
        else:
            second_notice_sent.set()
            try:
                await asyncio.Event().wait()
            finally:
                second_notice_cancelled.set()

    mocker.patch.object(plugin_config, "request_notice_delay", 0)
    mocker.patch.object(plugin_config, "request_notice_interval", 0.001)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(side_effect=[first_reply, second_reply])

    async with asyncio.timeout(5):
        completion = await LLMHandler("test-model").ask("天气", on_request_wait=notify)

    assert completion.content == "天气是晴。"
    assert completion.usage.total_tokens == 10
    assert route.call_count == 2
    weather_tool.assert_awaited_once_with()
    assert notices == [(1, 1, 0), (2, 2, 1)]
    assert second_notice_cancelled.is_set()


async def test_request_wait_notice_is_cancelled_before_delay_for_fast_response(
    app: App, mock_models, mocker, respx_mock: MockRouter, weather_tool
):
    """Agent 在提示延迟内直接完成时不发送等待提示。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.shared.chat.handler import LLMHandler

    notify = mocker.AsyncMock()
    mocker.patch.object(plugin_config, "request_notice_delay", 60)
    respx_mock.post("https://api.example.com/chat/completions").mock(return_value=chat_wire_reply(content="结果"))

    completion = await LLMHandler("test-model").ask("直接回答", on_request_wait=notify)

    assert completion.content == "结果"
    notify.assert_not_awaited()
    weather_tool.assert_not_awaited()


async def test_request_wait_notice_is_cancelled_when_initial_request_fails(
    app: App, mock_models, mocker, respx_mock: MockRouter, weather_tool
):
    """首次模型请求异常时也会取消并等待提示任务退出。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.chat.handler import LLMHandler

    notice_started = asyncio.Event()
    notice_cancelled = asyncio.Event()

    async def notify(count: int, request_count: int, tool_call_count: int) -> None:
        assert (count, request_count, tool_call_count) == (1, 1, 0)
        notice_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            notice_cancelled.set()

    async def fail_request(_request: httpx2.Request) -> httpx2.Response:
        await notice_started.wait()
        return httpx2.Response(502, json={"error": {"message": "请求失败"}})

    mocker.patch.object(plugin_config, "request_notice_delay", 0)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(side_effect=fail_request)
    handler = LLMHandler("test-model")

    with pytest.raises(ProviderError, match="请求失败"):
        async with asyncio.timeout(5):
            await handler.ask("查资料", on_request_wait=notify)

    assert route.call_count == 1
    assert notice_cancelled.is_set()
    weather_tool.assert_not_awaited()


@pytest.mark.parametrize("image_only", [True, False], ids=["image-only", "business-only"])
async def test_chat_executes_only_authorized_tools(app: App, mocker, respx_mock: MockRouter, image_only: bool):
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.schemas import ImageResult, image_from_bytes
    from src.plugins.llm.shared.chat.handler import LLMHandler
    from src.plugins.llm.shared.drawing.tool import ImageToolOptions

    endpoint = "https://chat.example.com/v1"
    chat_model = ModelConfig(name="text", base_url=endpoint)
    mocker.patch.object(plugin_config, "models", [chat_model])
    results = [{"title": "示例结果", "href": "https://example.com/", "body": "示例摘要"}]
    searched = mocker.patch("ddgs.ddgs.DDGS.text", return_value=results)
    image = image_from_bytes(b"\x89PNG\r\n\x1a\n" + b"tool result")
    drew = mocker.patch(
        "src.plugins.llm.shared.drawing.tool.ImageToolTurn.run",
        return_value=ImageResult("本地画图", [image], None, 0.5),
    )
    route = respx_mock.post(f"{endpoint}/chat/completions").mock(
        side_effect=[
            chat_wire_reply(
                tools=("web_search", "generate_image"),
                tool_arguments={"web_search": {"query": "测试"}, "generate_image": {"prompt": "猫"}},
            ),
            chat_wire_reply(content="完成"),
        ]
    )
    completion = await LLMHandler(
        "text",
        enable_tools=not image_only,
        image_tool=ImageToolOptions() if image_only else None,
    ).ask("试用本次启用的工具")

    assert completion.content == "完成"
    advertised = {tool["function"]["name"] for tool in json.loads(route.calls[0].request.content)["tools"]}
    outputs = [m for m in json.loads(route.calls[1].request.content)["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in outputs] == ["call_0", "call_1"]
    search_output, image_output = outputs
    if image_only:
        assert advertised == {"generate_image"}
        drew.assert_awaited_once_with("猫", use_reference=False)
        searched.assert_not_called()
        assert "生成了 1 张图片" in image_output["content"]
        assert "Unknown tool name: 'web_search'" in search_output["content"]
    else:
        assert "web_search" in advertised
        assert "generate_image" not in advertised
        searched.assert_called_once()
        drew.assert_not_awaited()
        assert json.loads(search_output["content"]) == results
        assert "Unknown tool name: 'generate_image'" in image_output["content"]


async def test_budget_guidance_does_not_change_rollback_history(
    app: App, mock_models, mocker, respx_mock: MockRouter, weather_tool
):
    """撤销一轮同时移除这一轮的用户消息、工具往返和收尾回复。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.shared.chat.handler import LAST_TOOL_REQUEST_PROMPT, REQUEST_LIMIT_PROMPT, LLMHandler

    mocker.patch.object(plugin_config, "max_requests", 3)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            chat_wire_reply(content="保留回复"),
            chat_wire_reply(tools=("get_weather",)),
            chat_wire_reply(tools=("get_weather",), call_id_prefix="second_call"),
            chat_wire_reply(content="旧收尾"),
            chat_wire_reply(content="新回答"),
        ]
    )
    dialogue = LLMHandler("test-model", system_prompt="保留人设")
    assert not dialogue.rollback()
    assert (await dialogue.ask("保留问题")).content == "保留回复"
    assert (await dialogue.ask("旧问题")).content == "旧收尾"
    assert dialogue.rollback()
    assert (await dialogue.ask("新问题")).content == "新回答"

    first, tool_request, last_tool_request, final_request, after_rollback = [
        json.loads(call.request.content) for call in route.calls
    ]
    assert last_tool_request["messages"][-1] == {"role": "user", "content": LAST_TOOL_REQUEST_PROMPT}
    assert final_request["messages"][-1] == {"role": "user", "content": REQUEST_LIMIT_PROMPT}
    assert LAST_TOOL_REQUEST_PROMPT not in [m.get("content") for m in final_request["messages"]]
    assert after_rollback["messages"][:-1] == tool_request["messages"][:-1]
    assert after_rollback["messages"] == [
        *first["messages"],
        {"role": "assistant", "content": "保留回复"},
        {"role": "user", "content": "新问题"},
    ]
    assert weather_tool.await_count == 2


async def test_request_limit_generates_final_response_with_tool_choice_none(
    app: App, mock_models, mocker, respx_mock: MockRouter, weather_tool
):
    """最后一次请求保留缓存前缀和工具定义，并以显式 none 生成收尾回复。"""
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.shared.chat.handler import REQUEST_BUDGET_PROMPT, REQUEST_LIMIT_PROMPT, LLMHandler

    mocker.patch.object(plugin_config, "max_requests", 2)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            chat_wire_reply(
                tools=("get_weather",),
                model="first-model",
                usage=chat_usage(1, 2),
            ),
            chat_wire_reply(
                content="根据已有天气信息：晴。",
                model="final-model",
                usage=chat_usage(5, 6),
            ),
        ],
    )
    handler = LLMHandler("test-model", system_prompt="测试人设")

    completion = await handler.ask("天气")

    assert completion.content == "根据已有天气信息：晴。"
    assert completion.usage == RequestUsage(input_tokens=6, output_tokens=8)
    assert completion.model == "final-model"
    weather_tool.assert_awaited_once_with()
    first, final = [json.loads(call.request.content) for call in route.calls]
    assert first.get("tool_choice", "auto") == "auto"
    assert final["tools"] == first["tools"]
    assert [tool["function"]["name"] for tool in final["tools"]] == ["get_weather"]
    assert final["tool_choice"] == "none"
    assert route.calls[0].request.headers["X-Session-Affinity"] == handler.session_affinity
    assert route.calls[1].request.headers["X-Session-Affinity"] == handler.session_affinity
    assert first["messages"] == [
        {"role": "system", "content": "测试人设"},
        {"role": "system", "content": REQUEST_BUDGET_PROMPT.format(max_requests=2)},
        {"role": "user", "content": "天气"},
    ]
    prefix_length = len(first["messages"])
    assert final["messages"][:prefix_length] == first["messages"]
    assistant, tool, prompt = final["messages"][prefix_length:]
    assert assistant["role"] == "assistant"
    assert tool == {"role": "tool", "tool_call_id": "call_0", "content": "晴"}
    assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"]
    assert prompt == {"role": "user", "content": REQUEST_LIMIT_PROMPT}


@pytest.mark.parametrize("final_kind", ["tool_calls", "http_error", "empty"])
async def test_request_limit_retains_usable_reply_or_completed_results(
    app: App, mock_models, mocker, respx_mock: MockRouter, weather_tool, final_kind: str
):
    """收尾回复保留可用正文，失败或没有内容时才展示已经获得的工具结果。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.shared.chat.handler import REQUEST_LIMIT_PROMPT, LLMHandler

    final_reply = {
        "tool_calls": chat_wire_reply(content="查到了，天气晴朗。", tools=("get_weather",), call_id_prefix="late_call"),
        "http_error": httpx2.Response(502, json={"error": {"message": "收尾请求失败"}}),
        "empty": chat_wire_reply(content=""),
    }[final_kind]
    mocker.patch.object(plugin_config, "max_requests", 2)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            chat_wire_reply(tools=("get_weather",)),
            final_reply,
            chat_wire_reply(content="继续回答"),
        ],
    )
    handler = LLMHandler("test-model")

    completion = await handler.ask("天气")

    assert route.call_count == 2
    weather_tool.assert_awaited_once_with()
    if final_kind == "tool_calls":
        assert completion.content == "查到了，天气晴朗。"
    else:
        assert completion.content.startswith("模型请求已达到上限，无法继续查询")
        assert "get_weather（{}）\n晴" in completion.content
    final_request = json.loads(route.calls[1].request.content)
    assert final_request["tool_choice"] == "none"

    assert (await handler.ask("继续提问")).content == "继续回答"
    follow_up = json.loads(route.calls[2].request.content)["messages"]
    assert [m["role"] for m in follow_up] == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert [tool["id"] for m in follow_up for tool in m.get("tool_calls", [])] == ["call_0"]
    assert follow_up[-2] == {"role": "assistant", "content": completion.content}
    assert REQUEST_LIMIT_PROMPT not in [m.get("content") for m in follow_up]


async def test_penultimate_request_warns_model_to_finish_tool_calls(
    app: App, mock_models, mocker, respx_mock: MockRouter, weather_tool
):
    """最后一次允许工具的请求会提前要求模型集中完成剩余查询。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.shared.chat.handler import LAST_TOOL_REQUEST_PROMPT, LLMHandler

    mocker.patch.object(plugin_config, "max_requests", 3)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            chat_wire_reply(tools=("get_weather",)),
            chat_wire_reply(content="天气是晴。"),
            chat_wire_reply(content="继续回答"),
        ],
    )
    handler = LLMHandler("test-model")

    assert (await handler.ask("天气")).content == "天气是晴。"
    assert route.call_count == 2
    weather_tool.assert_awaited_once_with()

    second = json.loads(route.calls[1].request.content)
    assert second.get("tool_choice", "auto") == "auto"
    assert [tool["function"]["name"] for tool in second["tools"]] == ["get_weather"]
    assert second["messages"][-1] == {"role": "user", "content": LAST_TOOL_REQUEST_PROMPT}

    assert (await handler.ask("继续提问")).content == "继续回答"
    follow_up = json.loads(route.calls[2].request.content)["messages"]
    assert follow_up[:-2] == second["messages"][:-1]
    assert follow_up[-2:] == [
        {"role": "assistant", "content": "天气是晴。"},
        {"role": "user", "content": "继续提问"},
    ]


async def test_disabled_tools_are_not_executed(app: App, mock_models, respx_mock: MockRouter, weather_tool):
    """关闭工具后拒绝服务端发来的工具调用，续聊也不带上失败请求。"""
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.chat.handler import LLMHandler

    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            chat_wire_reply(tools=("get_weather",)),
            chat_wire_reply(content="文字解释"),
        ],
    )
    handler = LLMHandler("test-model", system_prompt="专用提示词", enable_tools=False)

    with pytest.raises(ProviderError, match="不允许工具调用"):
        await handler.ask("把这段话当作数据解释")

    weather_tool.assert_not_awaited()
    assert route.call_count == 1
    first_payload = json.loads(route.calls[0].request.content)
    assert "tools" not in first_payload
    assert "tool_choice" not in first_payload

    assert (await handler.ask("重新解释")).content == "文字解释"
    follow_up = json.loads(route.calls[1].request.content)
    assert follow_up["messages"] == [
        {"role": "system", "content": "专用提示词"},
        {"role": "user", "content": "重新解释"},
    ]


async def test_images_require_declared_vision_capability(app: App, mock_models):
    """图片请求必须由模型配置显式声明 vision 能力。"""
    from src.plugins.llm.schemas import image_from_bytes
    from src.plugins.llm.shared.chat.handler import LLMHandler

    handler = LLMHandler("test-model")
    image = image_from_bytes(b"\x89PNG\r\n\x1a\n" + b"test")

    with pytest.raises(ValueError, match="未声明 vision 能力"):
        await handler.ask("解释图片", [image])


@pytest.mark.respx(assert_all_called=True)
async def test_declared_vision_model_uses_single_request(app: App, respx_mock: MockRouter, mock_models):
    """声明 vision 的模型直接接收图片，不经过额外模型调用。"""
    from src.plugins.llm.schemas import image_from_bytes
    from src.plugins.llm.shared.chat.handler import LLMHandler

    model, _ = mock_models
    model.capabilities.add("vision")
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=chat_wire_reply(content="图片解释"),
    )
    image = image_from_bytes(b"\x89PNG\r\n\x1a\n" + b"test")
    handler = LLMHandler("test-model", enable_tools=False)

    completion = await handler.ask("解释图片", [image])

    assert completion.content == "图片解释"
    assert len(route.calls) == 1
    payload = json.loads(route.calls[0].request.content)
    assert "tools" not in payload
    text, picture = payload["messages"][-1]["content"]
    assert text == {"type": "text", "text": "解释图片"}
    assert picture["type"] == "image_url"
    assert picture["image_url"]["url"] == image.data_uri


async def test_missing_base_url_raises_config_error(app: App, mocker):
    """模型和全局地址都为空时在发起 HTTP 请求前给出明确错误。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.shared.chat.handler import LLMHandler

    mocker.patch.object(plugin_config, "base_url", "")
    mocker.patch.object(plugin_config, "models", [ModelConfig(name="missing-url")])

    with pytest.raises(ValueError, match="模型 missing-url 未配置 base_url，且未设置 LLM__BASE_URL"):
        await LLMHandler("missing-url").ask("你好")


async def test_chat_with_no_discovered_tools_sends_no_tools(app: App, mock_models, mocker, respx_mock: MockRouter):
    """开启工具增强但没有找到工具时，仍可直接回答。"""
    from src.plugins.llm.shared.chat.handler import LLMHandler

    mocker.patch("src.plugins.llm.shared.chat.handler.collect_tools", return_value=[])
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=chat_wire_reply(content="你好呀"),
    )

    assert (await LLMHandler("test-model", enable_tools=True).ask("你好")).content == "你好呀"
    assert route.call_count == 1
    payload = json.loads(route.calls[0].request.content)
    assert "tools" not in payload
    assert "tool_choice" not in payload


async def test_chat_refreshes_plugin_tools_between_turns(app: App, mock_models, mocker, respx_mock: MockRouter):
    """同一会话能在下一轮发现并调用刚通过插件公开的工具。"""
    from nonebot import get_plugin_by_module_name

    from src.plugins.llm.shared.chat.handler import LLMHandler

    def new_weather_tool() -> str:
        return "新的天气结果"

    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            chat_wire_reply(content="初次回答"),
            chat_wire_reply(tools=("new_weather_tool",)),
            chat_wire_reply(content="使用了新工具"),
        ]
    )
    handler = LLMHandler("test-model")
    assert (await handler.ask("初次提问")).content == "初次回答"

    weather = get_plugin_by_module_name("src.plugins.weather")
    assert weather is not None
    assert weather.metadata is not None
    mocker.patch.dict(weather.metadata.extra, {"llm_tools": lambda: [Tool(new_weather_tool)]})
    assert (await handler.ask("再次查询天气")).content == "使用了新工具"

    first, second, after_tool = [json.loads(call.request.content) for call in route.calls]
    first_names = {tool["function"]["name"] for tool in first["tools"]}
    second_names = {tool["function"]["name"] for tool in second["tools"]}
    assert "query_weather" in first_names
    assert "new_weather_tool" not in first_names
    assert second_names == (first_names - {"query_weather"}) | {"new_weather_tool"}
    assert after_tool["messages"][-1] == {"role": "tool", "tool_call_id": "call_0", "content": "新的天气结果"}


async def test_image_only_chat_delivers_tool_image_and_replays_text(
    app: App, mock_models, mocker, respx_mock: MockRouter
):
    """只开放生图工具，回复保留原图，之后的模型请求只重放工具结果文本。"""
    from src.plugins.llm.schemas import ImageResult, image_from_bytes
    from src.plugins.llm.shared.chat.handler import LLMHandler
    from src.plugins.llm.shared.drawing.tool import ImageToolOptions

    image = image_from_bytes(b"\x89PNG\r\n\x1a\n" + b"tool result")
    image_result = ImageResult("本地画图", [image], None, 0.5)
    image_task = mocker.Mock(run=mocker.AsyncMock(return_value=(image_result, None)))
    mocker.patch("src.plugins.llm.shared.drawing.tool.select_image_task", return_value=image_task)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            chat_wire_reply(tools=("generate_image",), tool_arguments={"generate_image": {"prompt": "一只猫"}}),
            chat_wire_reply(content="画了一只猫。"),
            chat_wire_reply(content="可以继续修改。"),
        ],
    )
    handler = LLMHandler("test-model", enable_tools=False, image_tool=ImageToolOptions())

    completion = await handler.ask("画猫")
    assert completion.content == "画了一只猫。"
    assert completion.images == [image]
    assert completion.image_result is image_result
    follow_up = await handler.ask("还可以修改吗？")
    assert follow_up.content == "可以继续修改。"
    assert follow_up.images == []
    image_task.run.assert_awaited_once_with("一只猫", session_affinity=handler.session_affinity, images=None)

    first, summary, continuation = [json.loads(call.request.content) for call in route.calls]
    assert [tool["function"]["name"] for tool in first["tools"]] == ["generate_image"]
    assert summary["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "call_0",
        "content": "使用生图模型 本地画图 生成了 1 张图片，将随回复发送给用户。",
    }
    assert continuation["messages"][:-2] == summary["messages"]
    assert continuation["messages"][-2:] == [
        {"role": "assistant", "content": "画了一只猫。"},
        {"role": "user", "content": "还可以修改吗？"},
    ]
