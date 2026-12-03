"""测试共享的回复格式、图片统计与处理提示。"""

from types import SimpleNamespace

import pytest
from nonebug import App
from pydantic_ai.usage import RequestUsage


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


def test_usage_normalizes_across_formats(app: App):
    """三种格式的用量统计归一化后可以直接相加"""
    from src.plugins.llm.schemas import format_usage

    chat = RequestUsage(input_tokens=10, output_tokens=5)
    anthropic = RequestUsage(input_tokens=8, output_tokens=4, cache_read_tokens=2)

    total = chat + anthropic
    assert total.input_tokens == 18
    assert total.output_tokens == 9
    assert total.total_tokens == 27
    assert total.cache_read_tokens == 2
    assert format_usage(total) == "输入 18，输出 9，缓存命中 2"


def test_split_content_extracts_think_tags(app: App):
    """兼容把推理内容混在正文 think 标签里的服务商"""
    from src.plugins.llm.schemas import Completion
    from src.plugins.llm.shared.chat.reply import split_content

    completion = Completion("<think>在想</think>你好", RequestUsage())
    content, reasoning = split_content(completion)

    assert content == "你好"
    assert reasoning == "在想"


def test_format_output_quotes_multiline_thinking(app: App):
    """推理内容使用 Markdown 引用块，并保留段落结构"""
    from src.plugins.llm.schemas import Completion
    from src.plugins.llm.shared.chat.reply import format_output

    completion = Completion("回答", RequestUsage(), reasoning="第一段\n\n第二段")

    assert format_output(completion, with_thinking=True, with_statistics=False) == "> 第一段\n>\n> 第二段\n\n回答"


def test_format_statistics_splits_model_chain(app: App):
    """模型链分行显示，token 用量使用中文标签与千分位"""
    from src.plugins.llm.schemas import Completion
    from src.plugins.llm.shared.chat.reply import format_statistics

    completion = Completion(
        content="",
        model="Qwen/Qwen3.6-35B-A3B→x-ai/grok-4.5",
        usage=RequestUsage(input_tokens=1538, output_tokens=1396, cache_read_tokens=128),
        elapsed_seconds=32.4,
    )

    assert format_statistics(completion) == (
        "---\n"
        "模型　Qwen/Qwen3.6-35B-A3B  \n"
        "　　　↳ x-ai/grok-4.5  \n"
        "统计　32.4s · 输入 1,538 · 输出 1,396 · 缓存 128 · 共 2,934"
    )


@pytest.mark.parametrize(
    ("adapter", "status", "expected"),
    [
        ("OneBot V11", "thinking", "424"),
        ("Discord", "done", "🎉"),
    ],
)
async def test_send_reaction_uses_adapter_emoji(app: App, mocker, adapter, status, expected):
    """OneBot V11 使用 emoji ID，其他支持的平台使用 Unicode emoji"""
    from src.plugins.llm.shared.chat.reply import send_reaction

    get_target = mocker.patch(
        "src.plugins.llm.shared.chat.reply.get_target",
        return_value=SimpleNamespace(adapter=adapter, private=False),
    )
    reaction = mocker.patch("src.plugins.llm.shared.chat.reply.message_reaction")

    await send_reaction(status, message_id="42")

    get_target.assert_called_once_with()
    reaction.assert_awaited_once_with(expected, message_id="42")


@pytest.mark.parametrize(
    ("message_id", "expected_reply"),
    [(None, True), ("42", "42")],
)
async def test_send_reaction_sends_qq_thinking_notice(app: App, mocker, message_id, expected_reply):
    """QQ 适配器不支持 reaction，开始处理时改发普通消息。"""
    from nonebot_plugin_alconna import SupportAdapter

    from src.plugins.llm.shared.chat.reply import QQ_THINKING_NOTICE, send_reaction

    mocker.patch(
        "src.plugins.llm.shared.chat.reply.get_target",
        return_value=SimpleNamespace(adapter=SupportAdapter.qq, private=False),
    )
    reaction = mocker.patch("src.plugins.llm.shared.chat.reply.message_reaction")
    message = mocker.Mock()
    message.send = mocker.AsyncMock()
    text = mocker.patch("src.plugins.llm.shared.chat.reply.UniMessage.text", return_value=message)

    await send_reaction("thinking", message_id=message_id)

    text.assert_called_once_with(QQ_THINKING_NOTICE)
    message.send.assert_awaited_once_with(reply_to=expected_reply)
    reaction.assert_not_awaited()


@pytest.mark.parametrize("status", ["done", "fail"])
async def test_send_reaction_skips_qq_terminal_status(app: App, mocker, status):
    """QQ 普通消息只提示开始处理，完成和失败仍由最终回复说明。"""
    from nonebot_plugin_alconna import SupportAdapter

    from src.plugins.llm.shared.chat.reply import send_reaction

    mocker.patch(
        "src.plugins.llm.shared.chat.reply.get_target",
        return_value=SimpleNamespace(adapter=SupportAdapter.qq, private=False),
    )
    reaction = mocker.patch("src.plugins.llm.shared.chat.reply.message_reaction")
    text = mocker.patch("src.plugins.llm.shared.chat.reply.UniMessage.text")

    await send_reaction(status, message_id="42")

    text.assert_not_called()
    reaction.assert_not_awaited()


async def test_send_reaction_skips_qq_private_message(app: App, mocker):
    """OneBot V11 私聊不支持消息 reaction，直接跳过"""
    from nonebot_plugin_alconna import SupportAdapter

    from src.plugins.llm.shared.chat.reply import send_reaction

    mocker.patch(
        "src.plugins.llm.shared.chat.reply.get_target",
        return_value=SimpleNamespace(adapter=SupportAdapter.onebot11, private=True),
    )
    reaction = mocker.patch("src.plugins.llm.shared.chat.reply.message_reaction")

    await send_reaction("thinking")

    reaction.assert_not_awaited()


async def test_send_reaction_failure_does_not_interrupt_response(app: App, mocker):
    """reaction 不可用时不影响后续模型请求"""
    from src.plugins.llm.shared.chat.reply import send_reaction

    mocker.patch("src.plugins.llm.shared.chat.reply.get_target", side_effect=RuntimeError("unsupported"))

    await send_reaction("thinking")
