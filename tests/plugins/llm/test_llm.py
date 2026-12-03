"""测试 /chat 对话与 /llm 管理命令。"""

import asyncio
import json
from io import BytesIO
from itertools import count
from typing import Any
from unittest.mock import call
from uuid import UUID

import httpx
import pytest
import respx
from nonebot import get_adapter
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebug import App
from PIL import Image as PILImage
from pydantic_ai import Tool
from respx import MockRouter

from tests.fake import fake_group_message_event_v11, fake_private_message_event_v11
from tests.plugins.llm.test_providers import (
    chat_chunk,
    chat_usage,
    make_chat_reply,
    make_responses_reply,
    sse_response,
)


def _attachment(image_format: str = "PNG") -> bytes:
    image_file = BytesIO()
    PILImage.new("RGB", (2, 2)).save(image_file, format=image_format)
    return image_file.getvalue()


@pytest.fixture
def mock_models(mocker):
    """配置一个测试用的模型列表，避免污染全局配置"""
    from src.plugins.llm.config import ModelConfig, plugin_config

    config = ModelConfig(
        name="test-model",
        provider="openai_chat_completions",
        base_url="https://api.example.com",
        api_key="sk-test",
    )
    mocker.patch.object(plugin_config, "models", [config])
    mocker.patch("src.plugins.llm.plugins.chat.get_available_model_names", return_value=["test-model"])
    mocker.patch("src.plugins.llm.plugins.chat.get_model_name", return_value="test-model")
    mocker.patch("src.plugins.llm.shared.chat.handler.perf_counter", side_effect=count(10.0, 5.1))
    reaction = mocker.patch("src.plugins.llm.plugins.chat.send_reaction")
    return config, reaction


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


def test_dialogue_command_is_separate_from_management(app: App):
    """管理关键字在普通与工具增强对话中仍作为普通正文。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.plugins.chat import chat_command

    result = chat_command.parse("/chat model tts quota")
    assert result.matched
    assert result.query("content").extract_plain_text() == "model tts quota"
    result = chat_command.parse("/chat -a model tts quota")
    assert result.matched
    assert result.query("agent.value") is True
    assert result.query("content").extract_plain_text() == "model tts quota"
    assert not llm_cmd.command().parse("/llm 你好").matched


@pytest.mark.parametrize("flag", ["-s", "--search"])
def test_removed_search_flags_are_plain_dialogue_content(app: App, flag: str):
    """已移除的搜索参数不再保留特殊语义。"""
    from src.plugins.llm.plugins.chat import chat_command

    result = chat_command.parse(f"/chat {flag} 查询")

    assert result.matched
    assert result.query("content").extract_plain_text() == f"{flag} 查询"


@pytest.mark.parametrize(
    ("current_count", "replied_count", "expected"),
    [
        (1, 0, "随请求提供的 1 张图片均属于用户本次发送的消息。"),
        (1, 2, "随请求提供的前 1 张图片属于用户本次发送的消息，后 2 张属于用户正在回复或引用的消息。"),
    ],
)
def test_reply_context_describes_image_ownership(
    app: App,
    current_count: int,
    replied_count: int,
    expected: str,
):
    """图片归属说明覆盖当前消息独有及双方均有图片的情况。"""
    from src.plugins.llm.shared.chat.content import format_reply_context

    result = format_reply_context(
        "当前消息",
        "原消息",
        current_image_count=current_count,
        replied_image_count=replied_count,
    )

    assert result.endswith(expected)


def test_reply_context_defines_reply_target_without_negative_constraints(app: App):
    """自指问题使用明确的回复对象关系，不再加入诱发元分析的否定指令。"""
    from src.plugins.llm.shared.chat.content import format_reply_context

    result = format_reply_context(
        "我回复了什么？",
        "你好",
        current_image_count=0,
        replied_image_count=0,
    )

    assert result.startswith("【用户正在回复或引用的消息】\n你好")
    assert "【用户本次发送的消息】\n我回复了什么？" in result
    assert "不要" not in result
    assert "请" not in result


def test_session_affinity_is_per_conversation(app: App, mock_models):
    """每个 LLM 对话上下文使用独立的随机亲和键"""
    from src.plugins.llm.shared.chat.handler import LLMHandler

    first = LLMHandler("test-model")
    second = LLMHandler("test-model")

    assert UUID(first.session_affinity).version == 4
    assert UUID(second.session_affinity).version == 4
    assert first.session_affinity != second.session_affinity


def test_extract_context_reply_keeps_message_id(app: App, mocker):
    """续聊消息保留消息 ID 与下载图片所需的事件上下文。"""
    from src.plugins.llm.shared.chat.content import extract_follow_up

    event = fake_group_message_event_v11(message=Message("继续聊"), message_id=42)
    bot = mocker.Mock()
    state = {}
    message = mocker.Mock()
    message_of = mocker.patch("src.plugins.llm.plugins.chat.UniMessage.of", return_value=message)
    get_message_id = mocker.patch("src.plugins.llm.shared.chat.content.get_message_id", return_value="42")

    result = extract_follow_up(event, bot, state)

    assert result == (message, "42", event, bot, state)
    message_of.assert_called_once_with(event.get_message(), bot=bot)
    get_message_id.assert_called_once_with(event, bot)


async def test_context_reply_reacts_to_current_message(app: App, mocker):
    """多轮续聊把当前消息 ID 传给模型响应流程"""
    from src.plugins.llm.plugins.chat import _handle_with_context

    class StopConversation(Exception):
        pass

    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    first_completion = object()
    ask = mocker.patch(
        "src.plugins.llm.plugins.chat._ask",
        side_effect=[first_completion, StopConversation],
    )
    mocker.patch(
        "nonebot_plugin_waiter.prompt",
        return_value=(
            mocker.Mock(extract_plain_text=mocker.Mock(return_value="继续聊"), get=mocker.Mock(return_value=[])),
            "42",
            fake_group_message_event_v11(message=Message()),
            Bot(get_adapter(Adapter), "123456"),
            {},
        ),
    )

    with pytest.raises(StopConversation):
        await _handle_with_context(mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)), "开始", None)

    assert ask.await_args_list == [
        call(handler, "开始", None, message_id=None),
        call(handler, "继续聊", None, message_id="42"),
    ]
    handler.send.assert_awaited_once_with(first_completion, reply_to=False)


@pytest.mark.parametrize("reply_text", ["", "继续聊"])
async def test_context_reply_supports_images(app: App, mocker, reply_text: str):
    """多轮续聊保留仅图片和图文混合消息中的图片。"""
    from nonebot_plugin_alconna import Image, UniMessage

    from src.plugins.llm.plugins.chat import _handle_with_context

    class StopConversation(Exception):
        pass

    png = _attachment()
    reply = UniMessage.text(reply_text) + Image(raw=png)
    reply_event = fake_group_message_event_v11(message=Message())
    reply_bot = Bot(get_adapter(Adapter), "123456")
    reply_state = {}
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    first_completion = object()
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", side_effect=[first_completion, StopConversation])
    mocker.patch(
        "nonebot_plugin_waiter.prompt",
        return_value=(reply, "42", reply_event, reply_bot, reply_state),
    )
    image_fetch = mocker.patch("src.plugins.llm.shared.chat.content.image_fetch", return_value=png)

    with pytest.raises(StopConversation):
        await _handle_with_context(mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)), "开始", None)

    assert ask.await_args_list[0] == call(handler, "开始", None, message_id=None)
    assert ask.await_args_list[1].args[:2] == (handler, reply_text)
    images = ask.await_args_list[1].args[2]
    assert len(images) == 1
    assert images[0].data == png
    assert ask.await_args_list[1].kwargs == {"message_id": "42"}
    image_fetch.assert_awaited_once_with(reply_event, reply_bot, reply_state, reply.get(Image)[0])
    handler.send.assert_awaited_once_with(first_completion, reply_to=False)


async def test_chat_continues_after_bad_attachment_and_failed_request(app: App, mock_models, mocker, respx_mock):
    from nonebot_plugin_alconna import Image, UniMessage

    from src.plugins.llm.plugins.chat import chat_cmd

    send = mocker.patch.object(UniMessage, "send", autospec=True)
    mocker.patch("src.plugins.llm.shared.chat.content.image_fetch", side_effect=OSError("图片下载超时"))
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            _chat_wire_reply(content="已经记住"),
            httpx.Response(400, json={"error": {"message": "本轮请求失败"}}),
            _chat_wire_reply(content="继续回答"),
        ]
    )
    async with app.test_matcher(chat_cmd) as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter), self_id="123456")
        event = fake_group_message_event_v11(message=Message("/chat -c 初次提问"))
        follow_ups = [
            UniMessage(Image(id="missing")),
            UniMessage.text("失败的问题"),
            UniMessage.text("新问题"),
            UniMessage.text("结束"),
        ]
        wait = mocker.patch(
            "nonebot_plugin_waiter.prompt",
            side_effect=[(text, str(index), event, bot, {}) for index, text in enumerate(follow_ups, start=42)],
        )
        ctx.receive_event(bot, event)
        ctx.should_finished(chat_cmd)

    assert wait.await_count == 4
    assert route.call_count == 3
    first, failed, recovered = [json.loads(call.request.content)["messages"] for call in route.calls]
    assert failed[-1] == {"role": "user", "content": "失败的问题"}
    assert recovered == [
        *first,
        {"role": "assistant", "content": "已经记住"},
        {"role": "user", "content": "新问题"},
    ]
    (first_reply, attachment_error, request_error, answer, ended) = send.await_args_list
    assert "已经记住" in first_reply.args[0].extract_plain_text()
    assert attachment_error.args[0].extract_plain_text() == "本次消息有 1 张图片读取失败"
    assert attachment_error.kwargs["reply_to"] == "42"
    assert request_error.args[0].extract_plain_text() == "调用失败：本轮请求失败"
    assert request_error.kwargs["reply_to"] == "43"
    assert "继续回答" in answer.args[0].extract_plain_text()
    assert ended.args[0].extract_plain_text() == "已结束对话"


@pytest.mark.asyncio
async def test_llm_not_configured(app: App):
    """未配置任何模型时的提示"""
    from src.plugins.llm.config import plugin_config

    plugin_config.models = []

    from src.plugins.llm.plugins.chat import chat_cmd

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "未配置任何模型，请先在 .env 中配置 LLM__MODELS",
            True,
        )
        ctx.should_finished(chat_cmd)


async def test_llm_denies_group_without_available_models(app: App, mocker):
    """全局存在模型时，未启用模型的群仍默认拒绝调用。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.chat import chat_cmd

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="test-model")])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群未启用任何模型，请联系超级管理员配置", True, at_sender=True)
        ctx.should_finished(chat_cmd)


@respx.mock(assert_all_called=True)
async def test_llm_chat(app: App, respx_mock: MockRouter, mock_models):
    """发送 /chat 你好得到模型回复。"""

    route = respx_mock.post("https://api.example.com/chat/completions").respond(
        200,
        json=make_chat_reply(
            "你好呀",
            model="deepseek-v4-flash",
            usage={**chat_usage(1967, 410), "prompt_tokens_details": {"cached_tokens": 1152}},
        ),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(
                "你好呀\n\n---\n模型　deepseek-v4-flash  \n统计　5.1s · 输入 1,967 · 输出 410 · 缓存 1,152 · 共 2,377"
            ),
            True,
        )

    _, reaction = mock_models
    assert reaction.await_args_list == [
        call("thinking", message_id=None),
        call("done", message_id=None),
    ]

    request = route.calls[0].request
    assert UUID(request.headers["x-session-affinity"]).version == 4
    payload = json.loads(request.content)
    assert "tools" not in payload
    assert "tool_choice" not in payload


async def test_responses_refusal_is_sent_and_can_be_rolled_back(app: App, mock_models, mocker, respx_mock: MockRouter):
    """Responses 只返回拒绝说明时，聊天会发出说明，续聊和回滚也按普通回复处理。"""
    from nonebot_plugin_alconna import UniMessage

    from src.plugins.llm.config import ProviderName
    from src.plugins.llm.plugins.chat import chat_cmd

    model, _ = mock_models
    model.provider = ProviderName.OPENAI_RESPONSES
    refusal = "抱歉，我不能回答这个问题。"

    def response(number: int, part: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            json=make_responses_reply(
                [
                    {
                        "id": f"msg_{number}",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [part],
                    }
                ],
                id=f"resp_{number}",
                created_at=number,
            ),
        )

    route = respx_mock.post("https://api.example.com/responses").mock(
        side_effect=[
            response(1, {"type": "refusal", "refusal": refusal}),
            response(2, {"type": "output_text", "text": "可以换个话题。", "annotations": [], "logprobs": []}),
            response(3, {"type": "output_text", "text": "我们从头聊吧。", "annotations": [], "logprobs": []}),
        ],
    )
    statistics = "\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0"
    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(message=Message("/chat -c 初次提问"))
        mocker.patch(
            "nonebot_plugin_waiter.prompt",
            side_effect=[
                (UniMessage.text(text), str(message_id), event, bot, {})
                for message_id, text in enumerate(("那可以聊什么？", "回滚", "回滚", "从头聊吧", "结束"), start=2)
            ],
        )
        ctx.receive_event(bot, event)
        ctx.should_call_send(event, Message(refusal + statistics), True)
        ctx.should_call_send(event, Message("可以换个话题。" + statistics), True)
        ctx.should_call_send(event, Message("已回滚上一轮对话"), True)
        ctx.should_call_send(event, Message("已回滚上一轮对话"), True)
        ctx.should_call_send(event, Message("我们从头聊吧。" + statistics), True)
        ctx.should_call_send(event, Message("已结束对话"), True)
        ctx.should_finished(chat_cmd)

    assert route.call_count == 3
    follow_up = json.loads(route.calls[1].request.content)["input"]
    assistant = next(item for item in follow_up if item.get("role") == "assistant")
    assert assistant["content"] == refusal
    after_rollback = json.loads(route.calls[2].request.content)["input"]
    assert after_rollback == [{"role": "user", "content": "从头聊吧"}]


@pytest.mark.parametrize("message", ["/chat -a 你好", "/agent 你好"])
@respx.mock(assert_all_called=True)
async def test_chat_agent_option_and_shortcut_enable_all_tools(
    app: App,
    respx_mock: MockRouter,
    mock_models,
    mocker,
    message: str,
):
    """-a 及其 /agent 快捷入口都发送包括网页搜索在内的全部工具。"""
    from src.plugins.ff14.plugins.ff14_fflogs.api import plugin_config

    mocker.patch.object(plugin_config, "fflogs_token", "test-token")
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="你好呀"),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message(message))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message("你好呀\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0"),
            True,
        )

    payload = json.loads(route.calls[0].request.content)
    assert payload.get("tool_choice", "auto") == "auto"
    tool_names = {tool["function"]["name"] for tool in payload["tools"]}
    assert {"web_search", "web_fetch"} <= tool_names
    assert {
        "query_weather",
        "query_holiday_status",
        "query_ff14_item_price",
        "query_ff14_fashion_report",
        "query_fflogs_character_ranking",
    } <= tool_names
    assert "generate_image" not in tool_names


@pytest.mark.parametrize(
    ("message", "enable_tools"),
    [("/chat 这句话什么意思？", False), ("/agent 这句话什么意思？", True)],
)
async def test_chat_and_agent_share_structured_reply_context(
    app: App,
    mock_models,
    mocker,
    message: str,
    enable_tools: bool,
):
    """/chat 与 /agent 都分别保留当前消息、被回复消息及图片归属。"""
    from nonebot.adapters.onebot.v11 import MessageSegment
    from nonebot.adapters.onebot.v11.event import Reply, Sender

    from src.plugins.llm.plugins.chat import chat_cmd
    from src.plugins.llm.shared.drawing.command import ImageOptions

    png = _attachment()
    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message("测试协议啊") + MessageSegment.image(png),
    )
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    completion = object()
    create_handler = mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=completion)
    fetch_image = mocker.patch("src.plugins.llm.shared.chat.content.image_fetch", return_value=png)

    async with app.test_matcher(chat_cmd) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message(message),
            reply=reply,
        )

        ctx.receive_event(bot, event)

    create_handler.assert_awaited_once_with(
        mocker.ANY,
        selected_model="",
        render=False,
        use_tts=False,
        enable_tools=enable_tools,
        allow_image=False,
        image_options=ImageOptions(),
    )
    ask.assert_awaited_once()
    assert ask.await_args.args[0] is handler
    assert ask.await_args.args[1] == (
        "【用户正在回复或引用的消息】\n测试协议啊\n\n"
        "【用户本次发送的消息】\n这句话什么意思？\n\n"
        "【图片归属】\n随请求提供的 1 张图片均属于用户正在回复或引用的消息。"
    )
    images = ask.await_args.args[2]
    assert len(images) == 1
    assert images[0].data == png
    fetch_image.assert_awaited_once()
    handler.send.assert_awaited_once_with(completion)


@pytest.mark.parametrize("supplement", ["", "解释原理"])
async def test_chat_reports_reply_without_content(app: App, mock_models, mocker, supplement: str):
    """平台未提供引用消息时仍保留当前可用的正文。"""
    from nonebot.adapters.onebot.v11.event import Reply, Sender
    from nonebot_plugin_alconna import UniMessage

    from src.plugins.llm.plugins.chat import chat_cmd

    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message(),
    )
    handler = mocker.Mock()
    sender = mocker.Mock(send=mocker.AsyncMock())
    mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue", return_value=mocker.Mock(handler=handler, sender=sender)
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=object())
    send = mocker.patch.object(UniMessage, "send", autospec=True)
    async with app.test_matcher(chat_cmd) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message(f"/chat {supplement}"),
            reply=reply,
        )

        ctx.receive_event(bot, event)
        if not supplement:
            ctx.should_call_send(event, "上一条消息内容为空", True, at_sender=True)
            ctx.should_finished(chat_cmd)

    if supplement:
        ask.assert_awaited_once_with(handler, supplement, None)
        assert send.await_args.args[0].extract_plain_text() == "上一条消息内容为空。将继续使用已读取的内容。"
        assert send.await_args.kwargs["reply_to"] == "42"
    else:
        ask.assert_not_awaited()
        send.assert_not_awaited()


async def test_chat_counts_only_readable_current_and_quoted_images(app: App, mock_models, mocker):
    from nonebot.adapters.onebot.v11 import MessageSegment
    from nonebot.adapters.onebot.v11.event import Reply, Sender
    from nonebot_plugin_alconna import UniMessage

    from src.plugins.llm.plugins.chat import chat_cmd

    current_image = _attachment()
    quoted_image = _attachment("JPEG")
    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message("原文") + MessageSegment.image("missing.png") + MessageSegment.image("quoted.jpg"),
    )
    mocker.patch(
        "src.plugins.llm.shared.chat.content.image_fetch",
        side_effect=[current_image[:16], current_image, OSError("图片下载超时"), quoted_image],
    )
    mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(sender=mocker.Mock(send=mocker.AsyncMock())),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=object())
    send = mocker.patch.object(UniMessage, "send", autospec=True)
    async with app.test_matcher(chat_cmd) as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter), self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message("/chat 查看这两条消息")
            + MessageSegment.image("bad.png")
            + MessageSegment.image("current.png"),
            reply=reply,
        )
        ctx.receive_event(bot, event)

    ask.assert_awaited_once()
    _, text, images = ask.await_args.args
    assert "【用户正在回复或引用的消息】\n原文" in text
    assert "【用户本次发送的消息】\n查看这两条消息" in text
    assert text.endswith("随请求提供的前 1 张图片属于用户本次发送的消息，后 1 张属于用户正在回复或引用的消息。")
    assert [image.data for image in images] == [current_image, quoted_image]
    assert send.await_args.args[0].extract_plain_text() == (
        "本次消息有 1 张图片读取失败。引用消息有 1 张图片读取失败。将继续使用已读取的内容。"
    )
    assert send.await_args.kwargs["reply_to"] == "42"


@pytest.mark.parametrize(
    ("message", "enable_tools"),
    [("/chat", False), ("/agent", True)],
)
async def test_chat_reply_without_supplement_uses_replied_message_as_request(
    app: App,
    mock_models,
    mocker,
    message: str,
    enable_tools: bool,
):
    """只回复并发送命令时，直接把被回复内容作为实际请求。"""
    from nonebot.adapters.onebot.v11.event import Reply, Sender

    from src.plugins.llm.plugins.chat import chat_cmd
    from src.plugins.llm.shared.drawing.command import ImageOptions

    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message("测试协议啊"),
    )
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    completion = object()
    create_handler = mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=completion)

    async with app.test_matcher(chat_cmd) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message(message),
            reply=reply,
        )

        ctx.receive_event(bot, event)

    create_handler.assert_awaited_once_with(
        mocker.ANY,
        selected_model="",
        render=False,
        use_tts=False,
        enable_tools=enable_tools,
        allow_image=False,
        image_options=ImageOptions(),
    )
    ask.assert_awaited_once_with(handler, "测试协议啊", None)
    handler.send.assert_awaited_once_with(completion)


async def test_llm_group_mention_uses_default_chat_flow(app: App, mock_models, mocker):
    """群聊明确 @ 机器人时复用默认模型与标准问答流程。"""
    from src.plugins.llm.plugins.chat import llm_mention
    from src.plugins.llm.shared.drawing.command import ImageOptions

    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    completion = object()
    create_handler = mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=completion)
    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message("你好"),
            to_me=True,
        )

        ctx.receive_event(bot, event)

    create_handler.assert_awaited_once()
    assert create_handler.await_args.kwargs == {
        "selected_model": "",
        "render": False,
        "use_tts": False,
        "enable_tools": False,
        "allow_image": False,
        "image_options": ImageOptions(),
    }
    ask.assert_awaited_once_with(handler, "你好", None, message_id="42")
    handler.send.assert_awaited_once_with(completion, reply_to="42")


async def test_llm_group_mention_supports_chat_options(app: App, mock_models, mocker):
    """@ 对话支持按次启用 agent 及常用对话选项。"""
    from src.plugins.llm.plugins.chat import llm_mention
    from src.plugins.llm.shared.drawing.command import ImageOptions

    handler = mocker.Mock()
    create_handler = mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    handle_with_context = mocker.patch("src.plugins.llm.plugins.chat._handle_with_context")
    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message("-a --model temporary -c -r -t 你好"),
            to_me=True,
        )

        ctx.receive_event(bot, event)

    create_handler.assert_awaited_once_with(
        mocker.ANY,
        selected_model="temporary",
        render=True,
        use_tts=True,
        enable_tools=True,
        allow_image=False,
        image_options=ImageOptions(),
    )
    handle_with_context.assert_awaited_once_with(create_handler.return_value, "你好", None, message_id="42")


async def test_llm_group_mention_labels_replied_text(app: App, mock_models, mocker):
    """回复文字与当前问题使用明确标记分隔，避免模型误认为连续正文。"""
    from nonebot.adapters.onebot.v11.event import Reply, Sender

    from src.plugins.llm.plugins.chat import llm_mention

    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message("测试协议啊"),
    )
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    completion = object()
    mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=completion)

    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message("这句话什么意思？"),
            reply=reply,
            to_me=True,
        )

        ctx.receive_event(bot, event)

    ask.assert_awaited_once_with(
        handler,
        "【用户正在回复或引用的消息】\n测试协议啊\n\n【用户本次发送的消息】\n这句话什么意思？",
        None,
        message_id="42",
    )
    handler.send.assert_awaited_once_with(completion, reply_to="42")


async def test_llm_group_mention_reply_without_supplement_uses_replied_message(
    app: App,
    mock_models,
    mocker,
):
    """只回复并 @ 机器人时，被回复内容直接成为当前请求。"""
    from nonebot.adapters.onebot.v11.event import Reply, Sender

    from src.plugins.llm.plugins.chat import llm_mention

    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message("测试协议啊"),
    )
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    completion = object()
    mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=completion)

    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message(),
            reply=reply,
            to_me=True,
        )

        ctx.receive_event(bot, event)

    ask.assert_awaited_once_with(handler, "测试协议啊", None, message_id="42")
    handler.send.assert_awaited_once_with(completion, reply_to="42")


async def test_llm_group_mention_reply_only_image_uses_image_as_request(app: App, mock_models, mocker):
    """只回复图片并 @ 机器人时，直接把该图片作为当前请求。"""
    from nonebot.adapters.onebot.v11 import MessageSegment
    from nonebot.adapters.onebot.v11.event import Reply, Sender

    from src.plugins.llm.plugins.chat import llm_mention

    png = _attachment()
    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message(MessageSegment.image(png)),
    )
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    completion = object()
    mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=completion)
    image_fetch = mocker.patch("src.plugins.llm.shared.chat.content.image_fetch", return_value=png)

    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message(),
            reply=reply,
            to_me=True,
        )

        ctx.receive_event(bot, event)

    ask.assert_awaited_once()
    assert ask.await_args.args[:2] == (handler, "")
    images = ask.await_args.args[2]
    assert len(images) == 1
    assert images[0].data == png
    assert ask.await_args.kwargs == {"message_id": "42"}
    image_fetch.assert_awaited_once()
    handler.send.assert_awaited_once_with(completion, reply_to="42")


async def test_llm_group_mention_merges_replied_image(app: App, mock_models, mocker):
    """@ 对话会读取被回复消息中的图片。"""
    from nonebot.adapters.onebot.v11 import MessageSegment
    from nonebot.adapters.onebot.v11.event import Reply, Sender

    from src.plugins.llm.plugins.chat import llm_mention

    png = _attachment()
    reply = Reply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message(MessageSegment.image(png)),
    )
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    completion = object()
    mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=completion)
    fetch_image = mocker.patch("src.plugins.llm.shared.chat.content.image_fetch", return_value=png)

    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message_id=42,
            message=Message("请结合图片里的文字回答"),
            reply=reply,
            to_me=True,
        )

        ctx.receive_event(bot, event)

    ask.assert_awaited_once()
    assert ask.await_args.args[0] is handler
    assert ask.await_args.args[1] == (
        "【用户正在回复或引用的消息】\n（无文字）\n\n"
        "【用户本次发送的消息】\n请结合图片里的文字回答\n\n"
        "【图片归属】\n随请求提供的 1 张图片均属于用户正在回复或引用的消息。"
    )
    images = ask.await_args.args[2]
    assert len(images) == 1
    assert images[0].data == png
    assert ask.await_args.kwargs == {"message_id": "42"}
    fetch_image.assert_awaited_once()
    handler.send.assert_awaited_once_with(completion, reply_to="42")


async def test_create_handler_prefers_markdown_unless_render_is_explicit(app: App, mock_models, mocker):
    """全局 Markdown 偏好生效，但显式 -r 仍强制渲染图片。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.plugins.chat import _create_dialogue

    mocker.patch.object(plugin_config, "prefer_markdown", True)
    mocker.patch.object(plugin_config, "md_to_pic", False)
    user = mocker.Mock(session_id="QQClient_10000")

    dialogue = await _create_dialogue(user)
    assert dialogue.sender.send_markdown is True
    assert dialogue.sender.send_md_pic is False
    assert not dialogue.handler.enable_tools

    rendered = await _create_dialogue(user, render=True)
    assert rendered.sender.send_markdown is False
    assert rendered.sender.send_md_pic is True

    agent = await _create_dialogue(user, enable_tools=True)
    assert agent.handler.enable_tools
    assert agent.handler.image_tool is None


async def test_llm_mention_requires_to_me_message(app: App, mock_models):
    """普通消息不会触发快捷对话。"""
    from src.plugins.llm.plugins.chat import llm_mention

    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message=Message("你好"),
            to_me=False,
        )

        ctx.receive_event(bot, event)
        ctx.should_not_pass_rule(llm_mention)


async def test_llm_mention_rule_ignores_events_without_message(app: App, mocker):
    """Alconna matcher 收到通知等非消息事件时不应读取消息正文。"""
    from src.plugins.llm.rules import should_handle_mention

    event = mocker.Mock()
    event.get_type.return_value = "notice"

    assert await should_handle_mention(mocker.Mock(), event, {}) is False
    event.get_plaintext.assert_not_called()


async def test_llm_mention_rule_checks_config_before_event(app: App, mocker):
    """关闭 @ 响应时直接短路，不再读取事件类型。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.rules import should_handle_mention

    mocker.patch.object(plugin_config, "respond_to_mention", False)
    event = mocker.Mock()

    assert await should_handle_mention(mocker.Mock(), event, {}) is False
    event.get_type.assert_not_called()


@pytest.fixture
def llm_entrypoints(app: App):
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.plugins.chat import chat_cmd, llm_mention
    from src.plugins.llm.plugins.draw import draw_cmd

    return {"llm_cmd": llm_cmd, "chat_cmd": chat_cmd, "llm_mention": llm_mention, "draw_cmd": draw_cmd}


@pytest.mark.parametrize("matcher_name", ["llm_cmd", "chat_cmd", "llm_mention", "draw_cmd"])
async def test_llm_entrypoints_reject_non_message_events_before_rules(llm_entrypoints, mocker, matcher_name: str):
    """管理、对话和绘图入口都在执行命令规则前拒绝非消息事件。"""
    matcher = llm_entrypoints[matcher_name]
    event = mocker.Mock()
    event.get_type.return_value = "notice"

    assert await matcher.check_perm(mocker.Mock(), event) is False


@pytest.mark.parametrize(
    ("matcher_name", "message"),
    [
        ("chat_cmd", "/chat 你好"),
        ("chat_cmd", "/agent 你好"),
        ("draw_cmd", "/draw 画猫"),
        ("llm_cmd", "/llm model list"),
    ],
)
async def test_llm_commands_ignore_private_messages(app: App, llm_entrypoints, matcher_name: str, message: str):
    """对话、绘图与管理命令共享同一条非私聊规则。"""
    matcher = llm_entrypoints[matcher_name]
    async with app.test_matcher(matcher) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_private_message_event_v11(
            self_id=123456,
            message=Message(message),
            to_me=True,
        )

        ctx.receive_event(bot, event)
        ctx.should_not_pass_rule(matcher)


async def test_llm_mention_ignores_private_messages(app: App, mock_models):
    """私聊默认具有 to_me 状态时也不能触发快捷对话。"""
    from src.plugins.llm.plugins.chat import llm_mention

    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_private_message_event_v11(
            self_id=123456,
            message=Message("你好"),
            to_me=True,
        )

        ctx.receive_event(bot, event)
        ctx.should_not_pass_rule(llm_mention)


@pytest.mark.parametrize(
    ("scene_type", "expected"),
    [
        ("PRIVATE", False),
        ("GROUP", True),
        ("GUILD", True),
        ("CHANNEL_TEXT", True),
    ],
)
async def test_llm_rule_rejects_only_private_scenes(app: App, mocker, scene_type: str, expected: bool):
    """私聊不能复用群级配置，群聊、频道和子频道保持可用。"""
    from nonebot_plugin_uninfo import Scene, SceneType

    from src.plugins.llm.rules import is_non_private

    session = mocker.Mock()
    session.scene = Scene(id="scene", type=SceneType[scene_type])

    assert await is_non_private(session) is expected


async def test_llm_mention_ignores_commands(app: App, mock_models, mocker):
    """@机器人执行带非空前缀的命令时不再同时触发 LLM 对话。"""
    import nonebot

    from src.plugins.llm.plugins.chat import llm_mention

    mocker.patch.object(nonebot.get_driver().config, "command_start", {"/", ""})
    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message=Message("/chat -h"),
            to_me=True,
        )

        ctx.receive_event(bot, event)
        ctx.should_not_pass_rule(llm_mention)


@pytest.mark.parametrize("text", ["你好", "/usr/bin/python 在哪里？"])
async def test_llm_mention_allows_plain_text_with_empty_command_start(app: App, mock_models, mocker, text: str):
    """空前缀和斜杠开头的普通文本都能进入快捷对话。"""
    import nonebot

    from src.plugins.llm.plugins.chat import llm_mention

    mocker.patch.object(nonebot.get_driver().config, "command_start", {"/", ""})
    handler = mocker.Mock()
    handler.send = mocker.AsyncMock()
    create_handler = mocker.patch(
        "src.plugins.llm.plugins.chat._create_dialogue",
        return_value=mocker.Mock(handler=handler, sender=mocker.Mock(send=handler.send)),
    )
    ask = mocker.patch("src.plugins.llm.plugins.chat._ask", return_value=object())
    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message=Message(text),
            to_me=True,
        )

        ctx.receive_event(bot, event)

    create_handler.assert_awaited_once()
    ask.assert_awaited_once_with(handler, text, None, message_id=str(event.message_id))
    handler.send.assert_awaited_once()


async def test_llm_mention_can_be_disabled(app: App, mock_models, mocker):
    """关闭配置后不响应 @ 机器人消息。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.plugins.chat import llm_mention

    mocker.patch.object(plugin_config, "respond_to_mention", False)
    async with app.test_matcher(llm_mention) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_group_message_event_v11(
            self_id=123456,
            message=Message("你好"),
            to_me=True,
        )

        ctx.receive_event(bot, event)
        ctx.should_not_pass_rule(llm_mention)


async def test_llm_handler_logs_metadata_without_content(app: App, mock_models, mocker, respx_mock: MockRouter):
    """会话日志使用随机关联 ID 和长度，不记录输入输出正文。"""
    from src.plugins.llm.shared.chat.handler import LLMHandler

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="private-output", model="actual-model"),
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


async def test_llm_rejects_unknown_model(app: App, mock_models):
    """单次指定未启用模型时给出明确提示"""
    from src.plugins.llm.plugins.chat import chat_cmd

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat --model missing 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群未启用的模型：missing，可用：test-model", True, at_sender=True)
        ctx.should_finished(chat_cmd)


@respx.mock(assert_all_called=True)
async def test_llm_with_thinking(app: App, respx_mock: MockRouter, mock_models, mocker):
    """开启推理内容展示时附带思考过程"""
    from src.plugins.llm.config import plugin_config

    mocker.patch.object(plugin_config, "send_thinking", True)

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="<think>在想</think>你好呀"),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message("> 在想\n\n你好呀\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0"),
            True,
        )


@respx.mock(assert_all_called=True)
async def test_llm_with_tool(app: App, respx_mock: MockRouter, mock_models, mocker):
    """模型请求工具调用时自动执行并把结果交回模型"""

    async def get_weather(city: str) -> str:
        """查询天气

        Args:
            city: 城市名
        """
        return "晴，25 度"

    mocker.patch("src.plugins.llm.shared.chat.handler.collect_tools", return_value=[Tool(get_weather)])

    # 第一轮返回工具调用，第二轮返回最终答复
    respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            httpx.Response(
                200,
                json=make_chat_reply(
                    None,
                    finish_reason="tool_calls",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city": "成都"}',
                            },
                        }
                    ],
                    usage={**chat_usage(10, 1), "prompt_tokens_details": {"cached_tokens": 3}},
                ),
            ),
            httpx.Response(
                200,
                json=make_chat_reply(
                    "成都晴，25 度",
                    usage={**chat_usage(20, 5), "prompt_tokens_details": {"cached_tokens": 2}},
                ),
            ),
        ]
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/agent 成都天气"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message("成都晴，25 度\n\n---\n模型　test-model  \n统计　5.1s · 输入 30 · 输出 6 · 缓存 5 · 共 36"),
            True,
        )

    # 第二轮请求里应包含工具执行结果
    second = respx_mock.calls[1].request
    payload = json.loads(second.content)
    assert payload["messages"][-1]["role"] == "tool"
    assert payload["messages"][-1]["tool_call_id"] == "call_1"
    assert payload["messages"][-1]["content"] == "晴，25 度"
    affinities = {call.request.headers["x-session-affinity"] for call in respx_mock.calls}
    assert len(affinities) == 1
    assert UUID(affinities.pop()).version == 4


@pytest.mark.parametrize(
    ("count", "request_count", "tool_call_count", "message_id", "expected", "expected_reply"),
    [
        (1, 1, 0, None, "⏳ 模型正在处理（模型请求 1/10 次），请稍候……", True),
        (2, 3, 4, "42", "⏳ 处理仍在进行（模型请求 3/10 次，工具调用 4 次），请再稍候……", "42"),
    ],
)
async def test_request_wait_notice_replies_to_trigger_message(
    app: App,
    mocker,
    count: int,
    request_count: int,
    tool_call_count: int,
    message_id: str | None,
    expected: str,
    expected_reply: str | bool,
):
    """请求等待提示回复触发消息，并区分首次与后续心跳。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.plugins.chat import _send_request_wait_notice

    mocker.patch.object(plugin_config, "max_requests", 10)
    message = mocker.Mock()
    message.send = mocker.AsyncMock()
    text = mocker.patch("src.plugins.llm.plugins.chat.UniMessage.text", return_value=message)

    await _send_request_wait_notice(count, request_count, tool_call_count, message_id=message_id)

    text.assert_called_once_with(expected)
    message.send.assert_awaited_once_with(reply_to=expected_reply)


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

    async def first_reply(request: httpx.Request) -> httpx.Response:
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

    async def second_reply(request: httpx.Request) -> httpx.Response:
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
    respx_mock.post("https://api.example.com/chat/completions").mock(return_value=_chat_wire_reply(content="结果"))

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

    async def fail_request(_request: httpx.Request) -> httpx.Response:
        await notice_started.wait()
        return httpx.Response(502, json={"error": {"message": "请求失败"}})

    mocker.patch.object(plugin_config, "request_notice_delay", 0)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(side_effect=fail_request)
    handler = LLMHandler("test-model")

    with pytest.raises(ProviderError, match="请求失败"):
        async with asyncio.timeout(5):
            await handler.ask("查资料", on_request_wait=notify)

    assert route.call_count == 1
    assert notice_cancelled.is_set()
    weather_tool.assert_not_awaited()


def _chat_wire_reply(
    *,
    content: str | None = None,
    tools: tuple[str, ...] = (),
    tool_arguments: dict[str, dict[str, str]] | None = None,
    call_id_prefix: str = "call",
    model: str = "test-model",
    usage: dict[str, int] | None = None,
) -> httpx.Response:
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
    return httpx.Response(
        200,
        json=make_chat_reply(
            content, model=model, finish_reason="tool_calls" if tools else "stop", usage=usage, **fields
        ),
    )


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
            _chat_wire_reply(
                tools=("web_search", "generate_image"),
                tool_arguments={"web_search": {"query": "测试"}, "generate_image": {"prompt": "猫"}},
            ),
            _chat_wire_reply(content="完成"),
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
            _chat_wire_reply(content="保留回复"),
            _chat_wire_reply(tools=("get_weather",)),
            _chat_wire_reply(tools=("get_weather",), call_id_prefix="second_call"),
            _chat_wire_reply(content="旧收尾"),
            _chat_wire_reply(content="新回答"),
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
            _chat_wire_reply(
                tools=("get_weather",),
                model="first-model",
                usage=chat_usage(1, 2),
            ),
            _chat_wire_reply(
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
        "tool_calls": _chat_wire_reply(
            content="查到了，天气晴朗。", tools=("get_weather",), call_id_prefix="late_call"
        ),
        "http_error": httpx.Response(502, json={"error": {"message": "收尾请求失败"}}),
        "empty": _chat_wire_reply(content=""),
    }[final_kind]
    mocker.patch.object(plugin_config, "max_requests", 2)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=[
            _chat_wire_reply(tools=("get_weather",)),
            final_reply,
            _chat_wire_reply(content="继续回答"),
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
            _chat_wire_reply(tools=("get_weather",)),
            _chat_wire_reply(content="天气是晴。"),
            _chat_wire_reply(content="继续回答"),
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
            _chat_wire_reply(tools=("get_weather",)),
            _chat_wire_reply(content="文字解释"),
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


@respx.mock(assert_all_called=True)
async def test_declared_vision_model_uses_single_request(app: App, respx_mock: MockRouter, mock_models):
    """声明 vision 的模型直接接收图片，不经过额外模型调用。"""
    from src.plugins.llm.schemas import image_from_bytes
    from src.plugins.llm.shared.chat.handler import LLMHandler

    model, _ = mock_models
    model.capabilities.add("vision")
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="图片解释"),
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


async def test_vision_only_model_is_rejected_for_text_dialogue(app: App, mock_models, mocker):
    """仅视觉模型可以启用，但不能用于普通文本对话。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.chat import chat_cmd

    text_model, _ = mock_models
    vision_model = ModelConfig(name="vision-only", capabilities={"vision"})
    mocker.patch.object(plugin_config, "models", [text_model, vision_model])
    mocker.patch(
        "src.plugins.llm.plugins.chat.get_available_model_names",
        return_value=["test-model", "vision-only"],
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat --model vision-only 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "模型 vision-only 未声明 text 能力，不能用于文本对话", True, at_sender=True)
        ctx.should_finished(chat_cmd)


async def test_missing_base_url_raises_config_error(app: App, mocker):
    """模型和全局地址都为空时在发起 HTTP 请求前给出明确错误。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.shared.chat.handler import LLMHandler

    mocker.patch.object(plugin_config, "base_url", "")
    mocker.patch.object(plugin_config, "models", [ModelConfig(name="missing-url")])

    with pytest.raises(ValueError, match="模型 missing-url 未配置 base_url，且未设置 LLM__BASE_URL"):
        await LLMHandler("missing-url").ask("你好")


@respx.mock(assert_all_called=True)
async def test_llm_error_raises(app: App, respx_mock: MockRouter, mock_models):
    """API 返回错误时提示用户"""
    from src.plugins.llm.plugins.chat import chat_cmd

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(401, json={"error": {"message": "无效的密钥"}})
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "调用失败：无效的密钥", True, at_sender=True)
        ctx.should_finished(chat_cmd)

    _, reaction = mock_models
    assert reaction.await_args_list == [
        call("thinking", message_id=None),
        call("fail", message_id=None),
    ]


@respx.mock(assert_all_called=True)
async def test_llm_model_list_and_set(app: App, respx_mock: MockRouter, mock_models):
    """模型列表与群组默认模型设置"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.data_source import get_model_name, set_available_model_names

    await set_available_model_names("QQClient_10000", ["test-model"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model list"), user_id=10000)

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "本群已启用模型：\n- test-model（默认对话，zssm）\n\n"
            "对话：\n"
            "- 纯对话：/chat --model <模型名> <内容>\n"
            "- 工具增强：/agent --model <模型名> <内容>\n\n"
            "群组设置（管理员）：\n"
            "- 默认对话：/llm model set <模型名>\n"
            "- zssm：/llm model set-zssm <模型名>\n"
            "- zssm 跟随默认：/llm model clear-zssm\n"
            "- zssm 视觉：/llm model set-zssm-vision <模型名>\n"
            "- zssm 视觉自动选择：/llm model clear-zssm-vision\n"
            "- 生图：/llm model set-image <模型名>\n"
            "- 生图自动选择：/llm model clear-image",
            True,
        )
        ctx.should_finished(llm_cmd)

    assert await get_model_name("QQClient_10000") == "test-model"


async def test_llm_model_list_denies_group_without_available_models(app: App, mocker):
    """普通用户不能查看尚未启用模型的群组列表。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="test-model")])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model list"), user_id=10000)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群未启用任何模型，请联系超级管理员配置", True)
        ctx.should_finished(llm_cmd)


@respx.mock(assert_all_called=True)
async def test_superuser_enables_and_disables_group_models(app: App, respx_mock: MockRouter, mocker):
    """超级管理员可为本群增量启用或禁用模型。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import get_available_model_names
    from src.plugins.llm.plugins.chat import chat_cmd

    mocker.patch.object(
        plugin_config,
        "models",
        [ModelConfig(name="test-model"), ModelConfig(name="other"), ModelConfig(name="hidden")],
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model list --all"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "全部模型：\n"
            "- test-model（未启用）\n"
            "- other（未启用）\n"
            "- hidden（未启用）\n\n"
            "对话：\n"
            "- 纯对话：/chat --model <模型名> <内容>\n"
            "- 工具增强：/agent --model <模型名> <内容>\n\n"
            "群组设置（管理员）：\n"
            "- 默认对话：/llm model set <模型名>\n"
            "- zssm：/llm model set-zssm <模型名>\n"
            "- zssm 跟随默认：/llm model clear-zssm\n"
            "- zssm 视觉：/llm model set-zssm-vision <模型名>\n"
            "- zssm 视觉自动选择：/llm model clear-zssm-vision\n"
            "- 生图：/llm model set-image <模型名>\n"
            "- 生图自动选择：/llm model clear-image\n\n"
            "模型管理（超级管理员）：\n"
            "- 启用：/llm model enable <模型名...>\n"
            "- 全部启用：/llm model enable --all\n"
            "- 禁用：/llm model disable <模型名...>\n"
            "- 全部禁用：/llm model disable --all",
            True,
        )
        ctx.should_finished(llm_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(
            message=Message("/llm model enable test-model"),
            user_id=10,
        )

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已启用本群模型：test-model", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_available_model_names("QQClient_10000") == ["test-model"]

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model enable other"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已启用本群模型：other", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_available_model_names("QQClient_10000") == ["test-model", "other"]

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model list"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "本群已启用模型：\n"
            "- test-model（默认对话，zssm）\n"
            "- other\n\n"
            "对话：\n"
            "- 纯对话：/chat --model <模型名> <内容>\n"
            "- 工具增强：/agent --model <模型名> <内容>\n\n"
            "群组设置（管理员）：\n"
            "- 默认对话：/llm model set <模型名>\n"
            "- zssm：/llm model set-zssm <模型名>\n"
            "- zssm 跟随默认：/llm model clear-zssm\n"
            "- zssm 视觉：/llm model set-zssm-vision <模型名>\n"
            "- zssm 视觉自动选择：/llm model clear-zssm-vision\n"
            "- 生图：/llm model set-image <模型名>\n"
            "- 生图自动选择：/llm model clear-image",
            True,
        )
        ctx.should_finished(llm_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model list --all"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "全部模型：\n"
            "- test-model（已启用，默认对话，zssm）\n"
            "- other（已启用）\n"
            "- hidden（未启用）\n\n"
            "对话：\n"
            "- 纯对话：/chat --model <模型名> <内容>\n"
            "- 工具增强：/agent --model <模型名> <内容>\n\n"
            "群组设置（管理员）：\n"
            "- 默认对话：/llm model set <模型名>\n"
            "- zssm：/llm model set-zssm <模型名>\n"
            "- zssm 跟随默认：/llm model clear-zssm\n"
            "- zssm 视觉：/llm model set-zssm-vision <模型名>\n"
            "- zssm 视觉自动选择：/llm model clear-zssm-vision\n"
            "- 生图：/llm model set-image <模型名>\n"
            "- 生图自动选择：/llm model clear-image\n\n"
            "模型管理（超级管理员）：\n"
            "- 启用：/llm model enable <模型名...>\n"
            "- 全部启用：/llm model enable --all\n"
            "- 禁用：/llm model disable <模型名...>\n"
            "- 全部禁用：/llm model disable --all",
            True,
        )
        ctx.should_finished(llm_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model list --all"), user_id=10000)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "该参数仅超级管理员可用", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(
            message=Message("/llm model enable hidden"),
            user_id=10000,
        )

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "该指令仅超级管理员可用", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_available_model_names("QQClient_10000") == ["test-model", "other"]

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/chat --model hidden 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群未启用的模型：hidden，可用：test-model、other", True, at_sender=True)
        ctx.should_finished(chat_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model disable other"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已禁用本群模型：other", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_available_model_names("QQClient_10000") == ["test-model"]

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model enable --all"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已启用本群全部模型", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_available_model_names("QQClient_10000") == ["test-model", "other", "hidden"]

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model disable --all"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已禁用本群全部模型", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_available_model_names("QQClient_10000") == []


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/llm model enable test-model", "该指令仅超级管理员可用"),
        ("/llm model enable --all", "该指令仅超级管理员可用"),
        ("/llm model disable test-model", "该指令仅超级管理员可用"),
        ("/llm model disable --all", "该指令仅超级管理员可用"),
        ("/llm model set-zssm test-model", "该指令仅管理员可用"),
        ("/llm model clear-zssm", "该指令仅管理员可用"),
        ("/llm model set-zssm-vision test-model", "该指令仅管理员可用"),
        ("/llm model clear-zssm-vision", "该指令仅管理员可用"),
    ],
)
async def test_group_model_management_requires_permission(app: App, mocker, command: str, expected: str):
    """群组模型管理命令在执行数据操作前检查相应权限。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="test-model")])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message(command), user_id=10000)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, expected, True, at_sender=True)
        ctx.should_finished(llm_cmd)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/llm model set hidden", "本群未启用的模型：hidden，可用：default、text、vision"),
        ("/llm model enable", "请指定要启用的模型，或使用 --all 启用全部模型"),
        ("/llm model enable missing", "未配置的模型：missing"),
        ("/llm model enable default --all", "不能同时指定模型和 --all"),
        ("/llm model disable", "请指定要禁用的模型，或使用 --all 禁用全部模型"),
        ("/llm model disable missing", "未配置的模型：missing"),
        ("/llm model disable default --all", "不能同时指定模型和 --all"),
        ("/llm model set-zssm hidden", "本群未启用的模型：hidden"),
        ("/llm model set vision", "模型 vision 未声明 text 能力，不能用于文本对话"),
        ("/llm model set-zssm vision", "模型 vision 未声明 text 能力，不能用于文本解释"),
        ("/llm model set-zssm-vision text", "视觉模型 text 未声明 vision 能力"),
    ],
)
async def test_group_model_management_reports_validation_errors(app: App, mocker, command: str, expected: str):
    """群组模型管理命令把数据源校验错误返回给管理员。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="default"),
            ModelConfig(name="text"),
            ModelConfig(name="vision", capabilities={"vision"}),
            ModelConfig(name="hidden"),
        ],
    )
    await set_available_model_names("QQClient_10000", ["default", "text", "vision"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message(command), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, expected, True, at_sender=True)
        ctx.should_finished(llm_cmd)


async def test_admin_clears_group_zssm_models(app: App, mocker):
    """管理员可以恢复解释模型跟随默认值与视觉模型自动选择。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import (
        get_zssm_model_name,
        get_zssm_vision_model_name,
        set_available_model_names,
        set_zssm_model_name,
        set_zssm_vision_model_name,
    )

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="default"),
            ModelConfig(name="explain"),
            ModelConfig(name="vision", capabilities={"vision"}),
        ],
    )
    await set_available_model_names("QQClient_10000", ["default", "explain", "vision"])
    await set_zssm_model_name("QQClient_10000", "explain")
    await set_zssm_vision_model_name("QQClient_10000", "vision")

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model clear-zssm"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群解释模型已改为跟随默认模型", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model clear-zssm-vision"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群解释视觉模型已恢复自动选择", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_zssm_model_name("QQClient_10000") == "default"
    assert await get_zssm_vision_model_name("QQClient_10000") == "vision"


async def test_superuser_enables_models_with_provider_paths(app: App, mocker):
    """模型名中的斜杠不会导致群级可用模型列表丢失。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import get_available_model_names, set_tts_model

    names = [
        "deepseek-v4-flash",
        "deepseek-ai/DeepSeek-V4-Flash",
        "Qwen/Qwen3.6-35B-A3B",
    ]
    mocker.patch.object(plugin_config, "models", [ModelConfig(name=name) for name in names])
    await set_tts_model("QQClient_10000", "existing-voice")

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(
            message=Message("/llm model enable deepseek-v4-flash deepseek-ai/DeepSeek-V4-Flash Qwen/Qwen3.6-35B-A3B"),
            user_id=10,
        )

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "已启用本群模型：deepseek-v4-flash、deepseek-ai/DeepSeek-V4-Flash、Qwen/Qwen3.6-35B-A3B",
            True,
            at_sender=True,
        )
        ctx.should_finished(llm_cmd)

    assert await get_available_model_names("QQClient_10000") == names


@respx.mock(assert_all_called=True)
async def test_admin_sets_group_zssm_models(app: App, respx_mock: MockRouter, mocker):
    """群管理员可分别设置本群解释模型和视觉模型。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelCapability, ModelConfig, ProviderName, plugin_config
    from src.plugins.llm.data_source import get_zssm_model_name, get_zssm_vision_model_name

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="test-model"),
            ModelConfig(name="explain"),
            ModelConfig(name="vision", capabilities={"vision"}),
            ModelConfig(
                name="painter",
                provider=ProviderName.OPENAI_IMAGES,
                capabilities={ModelCapability.IMAGE_GENERATION},
            ),
        ],
    )
    from src.plugins.llm.data_source import set_available_model_names

    await set_available_model_names("QQClient_10000", ["test-model", "explain", "vision", "painter"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model set-zssm explain"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已设置本群解释模型为：explain", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model set-zssm-vision vision"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已设置本群解释视觉模型为：vision", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_zssm_model_name("QQClient_10000") == "explain"
    assert await get_zssm_vision_model_name("QQClient_10000") == "vision"

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model list"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "本群已启用模型：\n"
            "- test-model（默认对话）\n"
            "- explain（zssm）\n"
            "- vision（zssm 视觉）\n"
            "- painter（生图）\n\n"
            "对话：\n"
            "- 纯对话：/chat --model <模型名> <内容>\n"
            "- 工具增强：/agent --model <模型名> <内容>\n\n"
            "群组设置（管理员）：\n"
            "- 默认对话：/llm model set <模型名>\n"
            "- zssm：/llm model set-zssm <模型名>\n"
            "- zssm 跟随默认：/llm model clear-zssm\n"
            "- zssm 视觉：/llm model set-zssm-vision <模型名>\n"
            "- zssm 视觉自动选择：/llm model clear-zssm-vision\n"
            "- 生图：/llm model set-image <模型名>\n"
            "- 生图自动选择：/llm model clear-image",
            True,
        )
        ctx.should_finished(llm_cmd)

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(
            message=Message("/llm model list --capabilities"),
            user_id=10,
        )

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "本群已启用模型：\n"
            "- test-model（默认对话，能力：文本）\n"
            "- explain（zssm，能力：文本）\n"
            "- vision（zssm 视觉，能力：视觉）\n"
            "- painter（生图，能力：绘图）\n\n"
            "对话：\n"
            "- 纯对话：/chat --model <模型名> <内容>\n"
            "- 工具增强：/agent --model <模型名> <内容>\n\n"
            "群组设置（管理员）：\n"
            "- 默认对话：/llm model set <模型名>\n"
            "- zssm：/llm model set-zssm <模型名>\n"
            "- zssm 跟随默认：/llm model clear-zssm\n"
            "- zssm 视觉：/llm model set-zssm-vision <模型名>\n"
            "- zssm 视觉自动选择：/llm model clear-zssm-vision\n"
            "- 生图：/llm model set-image <模型名>\n"
            "- 生图自动选择：/llm model clear-image",
            True,
        )
        ctx.should_finished(llm_cmd)


@respx.mock(assert_all_called=True)
async def test_llm_model_set_by_admin(app: App, respx_mock: MockRouter, mocker):
    """管理员可以设置群组默认模型"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import get_model_name, set_available_model_names

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="test-model"), ModelConfig(name="other")])
    await set_available_model_names("QQClient_10000", ["test-model", "other"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        # user_id=10 是超级用户
        event = fake_group_message_event_v11(message=Message("/llm model set other"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已设置群组默认模型为：other", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_model_name("QQClient_10000") == "other"


@respx.mock(assert_all_called=True)
async def test_llm_model_set_by_normal_user(app: App, respx_mock: MockRouter, mocker):
    """普通用户不能修改群组默认模型"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import get_model_name, set_available_model_names

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="test-model"), ModelConfig(name="other")])
    await set_available_model_names("QQClient_10000", ["test-model", "other"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        # user_id=10000 是普通用户
        event = fake_group_message_event_v11(message=Message("/llm model set other"), user_id=10000)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "该指令仅管理员可用", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    # 设置未生效，仍是第一个模型
    assert await get_model_name("QQClient_10000") == "test-model"


@respx.mock(assert_all_called=True)
async def test_llm_send_md_pic_fallback(app: App, respx_mock: MockRouter, mock_models, mocker):
    """Markdown 渲染失败时退回文字回复"""

    # 直接让渲染函数失败，模拟 htmlrender 不可用
    mocker.patch("src.plugins.llm.shared.chat.reply.try_render_markdown", return_value=None)

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="**加粗**"),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        # -r 要求渲染图片，但渲染失败时应退回文字
        event = fake_group_message_event_v11(message=Message("/chat -r 你好"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message("**加粗**\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0"),
            True,
        )


async def test_try_send_markdown_uses_native_style_on_supported_adapter(app: App, mocker):
    """支持的平台使用 UniSeg 的原生 Markdown 样式发送。"""
    from nonebot_plugin_alconna import SupportAdapter, UniMessage

    from src.plugins.llm.shared.chat.reply import try_send_markdown

    mocker.patch(
        "src.plugins.llm.shared.chat.reply.get_target",
        return_value=mocker.Mock(adapter=SupportAdapter.qq),
    )
    send = mocker.patch.object(UniMessage, "send", autospec=True)

    assert await try_send_markdown("**加粗**", reply_to="42") is True

    message = send.await_args.args[0]
    assert message[0].text == "**加粗**"
    assert message[0].extract_most_style() == "markdown"
    assert send.await_args.kwargs == {"reply_to": "42"}


async def test_try_send_markdown_skips_unsupported_adapter(app: App, mocker):
    """非 QQ 平台不尝试发送原生 Markdown，以便继续图片或文本回退。"""
    from nonebot_plugin_alconna import SupportAdapter, UniMessage

    from src.plugins.llm.shared.chat.reply import try_send_markdown

    mocker.patch(
        "src.plugins.llm.shared.chat.reply.get_target",
        return_value=mocker.Mock(adapter=SupportAdapter.discord),
    )
    send = mocker.patch.object(UniMessage, "send", autospec=True)

    assert await try_send_markdown("**加粗**") is False
    send.assert_not_awaited()


async def test_try_send_markdown_falls_back_after_send_error(app: App, mocker):
    """平台拒绝原生 Markdown 时返回失败，让调用方继续回退。"""
    from nonebot_plugin_alconna import SupportAdapter, UniMessage

    from src.plugins.llm.shared.chat.reply import try_send_markdown

    mocker.patch(
        "src.plugins.llm.shared.chat.reply.get_target",
        return_value=mocker.Mock(adapter=SupportAdapter.qq),
    )
    mocker.patch.object(UniMessage, "send", autospec=True, side_effect=RuntimeError("send failed"))

    assert await try_send_markdown("**加粗**") is False


async def test_chat_with_no_discovered_tools_sends_no_tools(app: App, mock_models, mocker, respx_mock: MockRouter):
    """开启工具增强但没有找到工具时，仍可直接回答。"""
    from src.plugins.llm.shared.chat.handler import LLMHandler

    mocker.patch("src.plugins.llm.shared.chat.handler.collect_tools", return_value=[])
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="你好呀"),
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
            _chat_wire_reply(content="初次回答"),
            _chat_wire_reply(tools=("new_weather_tool",)),
            _chat_wire_reply(content="使用了新工具"),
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


async def test_send_image_only_sends_statistics(app: App, mock_models, mocker):
    """只有图片时，先发原图再补一条统计信息。"""
    from nonebot_plugin_alconna import UniMessage
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.schemas import Completion, image_from_bytes
    from src.plugins.llm.shared.chat.reply import ReplySender

    send = mocker.patch.object(UniMessage, "send", autospec=True)
    image = image_from_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    completion = Completion(
        content="",
        images=[image],
        usage=RequestUsage(input_tokens=1, output_tokens=2),
        model="test-model",
        elapsed_seconds=1.0,
    )
    await ReplySender().send(completion)

    assert send.await_count == 2


async def test_draw_command_requires_image_model(app: App, mock_models):
    """本群没有生图模型时 /draw 直接提示，不去请求对话模型。"""
    from src.plugins.llm.plugins.draw import draw_cmd

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/draw 画一只猫"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "本群未启用生图模型，请联系超级管理员启用并设置",
            True,
            at_sender=True,
        )
        ctx.should_finished(draw_cmd)


async def test_generate_image_tool_errors(app: App, mocker):
    """工具启用、群选型和服务错误分别在实际请求时检查。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.tool import ImageToolContext, ImageToolOptions, ImageToolTurn, generate_image
    from src.plugins.llm.tools import ToolContext

    text = ModelConfig(name="text-only", base_url="https://chat.example.com/v1")
    painter = ModelConfig(name="painter", provider="openai_images", base_url="https://images.example.com/v1")
    mocker.patch.object(plugin_config, "models", [text, painter])
    session_id = "QQClient_10000"
    await set_available_model_names(session_id, [text.name, painter.name])

    result = await generate_image(mocker.Mock(deps=ToolContext()), "一只猫")
    assert result == "错误：本轮未启用生图工具"

    def tool_context(model_name: str) -> ImageToolContext:
        turn = ImageToolTurn(session_id, "test-turn", ImageToolOptions(model_name))
        return ImageToolContext(session_id=session_id, image_turn=turn)

    result = await generate_image(mocker.Mock(deps=tool_context(text.name)), "一只猫")
    assert isinstance(result, str)
    assert "未声明 image_generation 能力" in result

    mocker.patch("src.plugins.llm.shared.drawing.service.generate_images", side_effect=ProviderError("boom"))
    result = await generate_image(mocker.Mock(deps=tool_context(painter.name)), "一只猫")
    assert result == "错误：生成图片失败：boom"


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
            _chat_wire_reply(tools=("generate_image",), tool_arguments={"generate_image": {"prompt": "一只猫"}}),
            _chat_wire_reply(content="画了一只猫。"),
            _chat_wire_reply(content="可以继续修改。"),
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


async def test_llm_model_set_and_clear_image(app: App, mocker):
    """管理员可以设置和清除本群生图模型。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.config import ModelCapability, ModelConfig, ProviderName, plugin_config
    from src.plugins.llm.data_source import get_image_model_name, set_available_model_names

    chat = ModelConfig(name="test-model")
    painter = ModelConfig(
        name="painter",
        provider=ProviderName.OPENAI_IMAGES,
        capabilities={ModelCapability.IMAGE_GENERATION},
    )
    mocker.patch.object(plugin_config, "models", [chat, painter])
    await set_available_model_names("QQClient_10000", ["test-model", "painter"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model set-image painter"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "已设置本群生图模型为：painter", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_image_model_name("QQClient_10000") == "painter"

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm model clear-image"), user_id=10)

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群生图模型已恢复自动选择", True, at_sender=True)
        ctx.should_finished(llm_cmd)

    assert await get_image_model_name("QQClient_10000") == "painter"


async def test_image_tool_requires_explicit_option(app: App, mocker, respx_mock: MockRouter):
    """生图会产生费用：/chat -a 不再自动带上生图工具，只有 -i/--image 显式要求时才开放。"""
    from src.plugins.llm.config import ModelConfig, ProviderName, plugin_config
    from src.plugins.llm.data_source import set_available_model_names
    from src.plugins.llm.plugins.chat import _create_dialogue

    chat_model = ModelConfig(name="test-model", base_url="https://chat.example.com")
    painter = ModelConfig(name="painter", provider=ProviderName.OPENAI_IMAGES, base_url="https://images.example.com")
    mocker.patch.object(plugin_config, "models", [chat_model, painter])
    await set_available_model_names("QQClient_10000", ["test-model", "painter"])
    user: Any = mocker.Mock(session_id="QQClient_10000")
    route = respx_mock.post("https://chat.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="你好"),
    )

    agent = (await _create_dialogue(user, enable_tools=True)).handler
    image_only = (await _create_dialogue(user, allow_image=True)).handler
    agent_with_image = (await _create_dialogue(user, enable_tools=True, allow_image=True)).handler
    for handler in (agent, image_only, agent_with_image):
        await handler.ask("你好")

    agent_tools, image_tools, combined_tools = [
        {tool["function"]["name"] for tool in json.loads(call.request.content)["tools"]} for call in route.calls
    ]
    assert "web_search" in agent_tools
    assert "generate_image" not in agent_tools
    assert image_tools == {"generate_image"}
    assert combined_tools == agent_tools | image_tools


async def test_optional_image_model_is_only_required_when_tool_is_called(app: App, mock_models, mocker, respx_mock):
    """本群只开聊天模型也可以使用 /chat -i 进行普通问答。"""
    from nonebot_plugin_alconna import UniMessage

    send = mocker.patch.object(UniMessage, "send", autospec=True)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=_chat_wire_reply(content="文字回答"),
    )
    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(message=Message("/chat -i 解释一下这个词"), user_id=10)
        ctx.receive_event(bot, event)

    assert route.call_count == 1
    assert "文字回答" in send.await_args.args[0].extract_plain_text()
