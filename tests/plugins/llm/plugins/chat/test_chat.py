"""测试对话、快捷对话和多轮消息入口。"""

import json
from typing import Any
from unittest.mock import call
from uuid import UUID

import httpx2
import pytest
from httpx2_respx import MockRouter
from nonebot import get_adapter
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebug import App
from pydantic_ai import Tool

from tests.fake import fake_group_message_event_v11, fake_private_message_event_v11
from tests.plugins.llm.image_fakes import make_attachment
from tests.plugins.llm.provider_fakes import (
    chat_usage,
    chat_wire_reply,
    make_chat_reply,
    make_responses_reply,
)


@pytest.mark.parametrize("flag", ["-s", "--search"])
def test_removed_search_flags_are_plain_dialogue_content(app: App, flag: str):
    """已移除的搜索参数不再保留特殊语义。"""
    from src.plugins.llm.plugins.chat import chat_command

    result = chat_command.parse(f"/chat {flag} 查询")

    assert result.matched
    assert result.query("content").extract_plain_text() == f"{flag} 查询"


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

    png = make_attachment()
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
            chat_wire_reply(content="已经记住"),
            httpx2.Response(400, json={"error": {"message": "本轮请求失败"}}),
            chat_wire_reply(content="继续回答"),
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


@pytest.mark.respx(assert_all_called=True)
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

    def response(number: int, part: dict[str, Any]) -> httpx2.Response:
        return httpx2.Response(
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
@pytest.mark.respx(assert_all_called=True)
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
        return_value=chat_wire_reply(content="你好呀"),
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

    png = make_attachment()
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

    current_image = make_attachment()
    quoted_image = make_attachment("JPEG")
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

    png = make_attachment()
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

    png = make_attachment()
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


@pytest.mark.respx(assert_all_called=True)
async def test_llm_with_thinking(app: App, respx_mock: MockRouter, mock_models, mocker):
    """开启推理内容展示时附带思考过程"""
    from src.plugins.llm.config import plugin_config

    mocker.patch.object(plugin_config, "send_thinking", True)

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=chat_wire_reply(content="<think>在想</think>你好呀"),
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


@pytest.mark.respx(assert_all_called=True)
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
            httpx2.Response(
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
            httpx2.Response(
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


@pytest.mark.respx(assert_all_called=True)
async def test_llm_error_raises(app: App, respx_mock: MockRouter, mock_models):
    """API 返回错误时提示用户"""
    from src.plugins.llm.plugins.chat import chat_cmd

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx2.Response(401, json={"error": {"message": "无效的密钥"}})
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


@pytest.mark.respx(assert_all_called=True)
async def test_llm_send_md_pic_fallback(app: App, respx_mock: MockRouter, mock_models, mocker):
    """Markdown 渲染失败时退回文字回复"""

    # 直接让渲染函数失败，模拟 htmlrender 不可用
    mocker.patch("src.plugins.llm.shared.chat.reply.try_render_markdown", return_value=None)

    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=chat_wire_reply(content="**加粗**"),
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
