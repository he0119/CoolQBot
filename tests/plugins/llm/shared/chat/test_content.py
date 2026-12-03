"""测试引用内容和续聊消息的提取。"""

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebug import App

from tests.fake import fake_group_message_event_v11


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


def test_extract_context_reply_keeps_message_id(app: App, mocker):
    """续聊消息保留消息 ID 与下载图片所需的事件上下文。"""
    from src.plugins.llm.shared.chat.content import extract_follow_up

    event = fake_group_message_event_v11(message=Message("继续聊"), message_id=42)
    bot = mocker.Mock()
    state = {}
    message = mocker.Mock()
    message_of = mocker.patch("src.plugins.llm.shared.chat.content.UniMessage.of", return_value=message)
    get_message_id = mocker.patch("src.plugins.llm.shared.chat.content.get_message_id", return_value="42")

    result = extract_follow_up(event, bot, state)

    assert result == (message, "42", event, bot, state)
    message_of.assert_called_once_with(event.get_message(), bot=bot)
    get_message_id.assert_called_once_with(event, bot)
