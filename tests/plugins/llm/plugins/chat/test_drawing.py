"""测试对话命令中的按需绘图与图片输入。"""

import json
from typing import Any

import httpx2
from httpx2_respx import MockRouter
from nonebot import get_adapter
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebug import App

from tests.fake import fake_group_message_event_v11
from tests.plugins.llm.image_fakes import PNG, image_response, openai_image_error
from tests.plugins.llm.provider_fakes import (
    chat_usage,
    chat_wire_reply,
    make_chat_reply,
)

SESSION = "QQClient_10000"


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
        return_value=chat_wire_reply(content="你好"),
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
        return_value=chat_wire_reply(content="文字回答"),
    )
    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(message=Message("/chat -i 解释一下这个词"), user_id=10)
        ctx.receive_event(bot, event)

    assert route.call_count == 1
    assert "文字回答" in send.await_args.args[0].extract_plain_text()


async def test_chat_can_read_attachment_with_generate_only_image_model(app: App, mocker, respx_mock):
    from nonebot.adapters.onebot.v11 import MessageSegment
    from nonebot_plugin_alconna import UniMessage

    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names

    text = ModelConfig(name="vision-chat", base_url="https://chat.example.com/v1", capabilities={"text", "vision"})
    image = ModelConfig(name="painter", provider="openai_images", base_url="https://gateway.example.com/v1")
    mocker.patch.object(plugin_config, "models", [text, image])
    await set_available_model_names(SESSION, [text.name, image.name])
    get_images = mocker.patch("src.plugins.llm.shared.chat.content.image_fetch", return_value=PNG)
    select_image = mocker.patch("src.plugins.llm.shared.drawing.service.get_image_model_candidates")
    mocker.patch("src.plugins.llm.plugins.chat.send_reaction")
    send = mocker.patch.object(UniMessage, "send", autospec=True)
    chat = respx_mock.post("https://chat.example.com/v1/chat/completions").mock(
        return_value=httpx2.Response(200, json=make_chat_reply("这是一只猫", model="vision-chat")),
    )
    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        message = Message("/chat -i 这张图是什么？") + MessageSegment.image("https://files.example.com/cat.png")
        ctx.receive_event(bot, fake_group_message_event_v11(message=message, user_id=10))

    get_images.assert_awaited_once()
    select_image.assert_not_awaited()
    assert chat.call_count == 1
    assert "这是一只猫" in send.await_args.args[0].extract_plain_text()
    content = json.loads(chat.calls.last.request.content)["messages"][-1]["content"]
    assert any(item["type"] == "image_url" for item in content)


async def test_chat_image_limit_and_failed_summary_preserve_image_and_history(app: App, mocker, respx_mock: MockRouter):
    from nonebot_plugin_alconna import Image, UniMessage

    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names

    text = ModelConfig(name="chat", base_url="https://chat.example.com/v1", api_key="chat-token")
    image = ModelConfig(
        name="painter", provider="openai_images", base_url="https://image.example.com/v1", api_key="image-token"
    )
    mocker.patch.object(plugin_config, "models", [text, image])
    await set_available_model_names(SESSION, ["chat", "painter"])
    mocker.patch("src.plugins.llm.plugins.chat.send_reaction")
    send = mocker.patch.object(UniMessage, "send", autospec=True)
    tool_calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": "generate_image", "arguments": '{"prompt":"画猫"}'},
        }
        for index in range(2)
    ]
    chat = respx_mock.post("https://chat.example.com/v1/chat/completions").mock(
        side_effect=[
            httpx2.Response(
                200,
                json=make_chat_reply(
                    None, model="chat", finish_reason="tool_calls", usage=chat_usage(2, 3), tool_calls=tool_calls
                ),
            ),
            httpx2.Response(500, json=openai_image_error("summary unavailable", kind="server_error")),
            httpx2.Response(200, json=make_chat_reply("刚才生成了一张猫图。", model="chat")),
        ]
    )
    painter = respx_mock.post("https://image.example.com/v1/images/generations").mock(return_value=image_response(PNG))

    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(message=Message("/chat -i -c --image-model painter 画猫"), user_id=10)
        mocker.patch(
            "nonebot_plugin_waiter.prompt",
            side_effect=[
                (UniMessage.text("刚才画了什么？"), "43", event, bot, {}),
                (UniMessage.text("结束"), "44", event, bot, {}),
            ],
        )
        ctx.receive_event(bot, event)

    assert painter.call_count == 1
    assert painter.calls.last.request.headers["Authorization"] == "Bearer image-token"
    assert chat.call_count == 3
    assert chat.calls.last.request.headers["Authorization"] == "Bearer chat-token"
    tool_outputs = [m["content"] for m in json.loads(chat.calls[1].request.content)["messages"] if m["role"] == "tool"]
    assert len(tool_outputs) == 2
    assert "本轮绘图次数已用完" in tool_outputs[1]
    assert send.await_args_list[0].args[0].get(Image)[0].raw == PNG
    assert "生图模型：painter" in send.await_args_list[1].args[0].extract_plain_text()
    assert "输入 7" in send.await_args_list[1].args[0].extract_plain_text()
    summary = send.await_args_list[2].args[0].extract_plain_text()
    assert "文字回复失败" in summary
    assert "输入 2" in summary
    assert "输入 9" not in summary
    follow_up = json.loads(chat.calls[2].request.content)["messages"]
    assert follow_up[-2]["role"] == "assistant"
    assert "使用生图模型 painter 生成了 1 张图片" in follow_up[-2]["content"]
