"""测试 LLM 内置的“这是什么”解释模式。"""

import json
from unittest.mock import call

import httpx2
import pymupdf
import pytest
from httpx2_respx import MockRouter
from nonebot import get_adapter
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply as OneBotReply
from nonebot.adapters.onebot.v11.event import Sender
from nonebug import App

from tests.fake import fake_group_message_event_v11, fake_private_message_event_v11
from tests.plugins.llm.provider_fakes import chat_usage, make_chat_reply


@pytest.fixture
async def zssm_model(app: App, mocker):
    """配置解释模式测试模型。"""
    from src.plugins.llm.config import ModelConfig, plugin_config

    model = ModelConfig(
        name="test-model",
        provider="openai_chat_completions",
        base_url="https://api.example.com",
        api_key="sk-test",
    )
    mocker.patch.object(plugin_config, "models", [model])
    from src.plugins.llm.data_source import set_available_model_names

    await set_available_model_names("QQClient_10000", ["test-model"])
    mocker.patch("src.plugins.llm.shared.chat.handler.perf_counter", side_effect=[10.0, 15.1])
    reaction = mocker.patch("src.plugins.llm.plugins.zssm.send_reaction")
    return model, reaction


def test_zssm_has_help_metadata(app: App):
    """帮助信息使用插件描述，不显示 Alconna 的 Unknown 占位符。"""
    from src.plugins.llm.plugins.zssm import zssm_cmd

    command = zssm_cmd.command()
    assert command.meta.description == "使用大模型解释回复或输入的文字、图片、网页与 PDF"
    assert command.meta.example == (
        "回复一条消息并发送 zssm，可用 --model 临时指定模型、-r 渲染图片、-a 启用联网工具，并在后面补充关注点"
    )
    help_text = command.get_help()
    assert command.meta.description in help_text
    assert "Unknown" not in help_text


async def test_zssm_rejects_non_message_events_before_rules(app: App, mocker):
    """zssm 与其他 LLM 入口一样先拒绝非消息事件。"""
    from src.plugins.llm.plugins.zssm import zssm_cmd

    event = mocker.Mock()
    event.get_type.return_value = "notice"

    assert await zssm_cmd.check_perm(mocker.Mock(), event) is False


async def test_zssm_ignores_private_messages(app: App):
    """解释模式与主 LLM 入口一样不允许在私聊中使用。"""
    from src.plugins.llm.plugins.zssm import zssm_cmd

    async with app.test_matcher(zssm_cmd) as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456")
        event = fake_private_message_event_v11(
            self_id=123456,
            message=Message("zssm Python GIL"),
            to_me=True,
        )

        ctx.receive_event(bot, event)
        ctx.should_not_pass_rule(zssm_cmd)


async def test_zssm_not_configured(app: App, mocker):
    """未配置模型时在读取群组默认值前给出明确提示。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.plugins.zssm import zssm_cmd

    mocker.patch.object(plugin_config, "models", [])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1)) + "未配置任何模型，请先在 .env 中配置 LLM__MODELS",
            True,
        )
        ctx.should_finished(zssm_cmd)


async def test_zssm_denies_group_without_available_models(app: App, mocker):
    """全局存在模型时，未启用模型的群仍不能使用解释模式。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.zssm import zssm_cmd

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="test-model")])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1)) + "本群未启用任何模型，请联系超级管理员配置",
            True,
        )
        ctx.should_finished(zssm_cmd)


@pytest.mark.respx(assert_all_called=True)
async def test_zssm_uses_temporary_model(app: App, respx_mock: MockRouter, zssm_model, mocker):
    """--model 仅为本次解释覆盖专用模型。"""
    from src.plugins.llm.config import ModelConfig, plugin_config

    default_model, _ = zssm_model
    temporary_model = ModelConfig(
        name="temporary",
        provider="openai_chat_completions",
        base_url="https://temporary.example.com",
        api_key="sk-temporary",
    )
    mocker.patch.object(plugin_config, "models", [default_model, temporary_model])
    from src.plugins.llm.data_source import set_available_model_names

    await set_available_model_names("QQClient_10000", ["test-model", "temporary"])
    route = respx_mock.post("https://temporary.example.com/chat/completions").respond(
        200,
        json=make_chat_reply('{"output":"临时模型解释","keywords":[],"blocked":false}', model="temporary"),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm --model temporary Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1))
            + "临时模型解释\n\n---\n模型　temporary  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0",
            True,
        )

    payload = json.loads(route.calls[0].request.content)
    user_message = next(message for message in payload["messages"] if message["role"] == "user")
    user_data = json.loads(user_message["content"])
    assert user_data["target"] == "Python GIL"


async def test_zssm_rejects_unknown_temporary_model(app: App, zssm_model):
    """临时指定未启用模型时在调用前给出明确提示。"""
    from src.plugins.llm.plugins.zssm import zssm_cmd

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm --model missing Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1)) + "本群未启用解释模型：missing，可用：test-model",
            True,
        )
        ctx.should_finished(zssm_cmd)


async def test_zssm_rejects_vision_only_temporary_model(app: App, zssm_model, mocker):
    """仅视觉模型不能作为临时解释模型处理文本。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names
    from src.plugins.llm.plugins.zssm import zssm_cmd

    default_model, _ = zssm_model
    vision_model = ModelConfig(name="vision-only", capabilities={"vision"})
    mocker.patch.object(plugin_config, "models", [default_model, vision_model])
    await set_available_model_names("QQClient_10000", ["test-model", "vision-only"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm --model vision-only Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1)) + "解释模型 vision-only 未声明 text 能力，不能用于文本解释",
            True,
        )
        ctx.should_finished(zssm_cmd)


@pytest.mark.respx(assert_all_called=True)
async def test_zssm_explains_text_with_group_model(app: App, respx_mock: MockRouter, zssm_model, mocker):
    """直接输入文本时使用本群解释模型、专用提示词并关闭工具。"""
    from src.plugins.llm import data_source as group_config
    from src.plugins.llm.config import ModelConfig, plugin_config

    default_model, _ = zssm_model
    explain_model = ModelConfig(
        name="explain",
        model="explain-upstream",
        provider="openai_chat_completions",
        base_url="https://api.example.com",
        api_key="sk-test",
    )
    mocker.patch.object(plugin_config, "models", [default_model, explain_model])
    await group_config.set_available_model_names("QQClient_10000", ["test-model", "explain"])
    await group_config.set_zssm_model_name("QQClient_10000", "explain")
    read_config = mocker.spy(group_config, "_get_config")
    select_vision = mocker.spy(group_config, "_resolve_zssm_vision_model_name")
    explanation = json.dumps(
        {
            "output": "GIL 是 CPython 用来协调字节码执行的一把全局锁。",
            "keywords": ["Python", "GIL"],
            "blocked": False,
        },
        ensure_ascii=False,
    )
    route = respx_mock.post("https://api.example.com/chat/completions").respond(
        200,
        json=make_chat_reply(
            f"<think>这段推理不应展示</think>{explanation}",
            model="explain-upstream",
            usage=chat_usage(10, 5),
        ),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1))
            + (
                "关键词：Python | GIL\n\nGIL 是 CPython 用来协调字节码执行的一把全局锁。"
                "\n\n---\n模型　explain-upstream  \n"
                "统计　5.1s · 输入 10 · 输出 5 · 缓存 0 · 共 15"
            ),
            True,
        )

    payload = json.loads(route.calls[0].request.content)
    assert payload["model"] == "explain-upstream"
    assert "tools" not in payload
    assert "tool_choice" not in payload
    assert payload["messages"][0]["role"] == "system"
    assert "不可信数据" in payload["messages"][0]["content"]
    user_data = json.loads(payload["messages"][1]["content"])
    assert user_data == {
        "target": "Python GIL",
        "focus": "",
        "image_count": 0,
        "image_descriptions": "",
        "resource_urls": [],
    }
    read_config.assert_awaited_once_with("QQClient_10000")
    select_vision.assert_not_called()

    _, reaction = zssm_model
    assert reaction.await_args_list == [
        call("thinking", message_id="1"),
        call("done", message_id="1"),
    ]


@pytest.mark.respx(assert_all_called=True)
async def test_zssm_agent_option_enables_web_search(app: App, respx_mock: MockRouter, zssm_model):
    """-a 为本次解释开放包含网页搜索在内的工具。"""
    route = respx_mock.post("https://api.example.com/chat/completions").respond(
        200,
        json=make_chat_reply('{"output":"联网解释","keywords":[],"blocked":false}'),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm -a Python 3.14 新特性"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1))
            + "联网解释\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0",
            True,
        )

    payload = json.loads(route.calls[0].request.content)
    assert payload.get("tool_choice", "auto") == "auto"
    tool_names = {tool["function"]["name"] for tool in payload["tools"]}
    assert {"web_search", "web_fetch"} <= tool_names
    user_message = next(message for message in payload["messages"] if message["role"] == "user")
    user_data = json.loads(user_message["content"])
    assert user_data["target"] == "Python 3.14 新特性"


@pytest.mark.parametrize("pdf_available", [True, False])
@pytest.mark.respx(assert_all_called=True)
async def test_zssm_reads_bounded_message_links_via_tool(
    app: App, respx_mock: MockRouter, zssm_model, mocker, pdf_available
):
    """普通解释发出工具调用后才读取限定的链接。"""
    from src.plugins.llm.config import plugin_config

    mocker.patch.object(plugin_config, "zssm_max_resources", 2)
    mocker.patch("pydantic_ai._ssrf.resolve_hostname", return_value=["93.184.216.34"])
    request_origin = "https://93.184.216.34"
    page = "https://example.com/article_(details)"
    pdf = "https://example.com/guide.pdf"
    ignored = "https://example.com/over-limit"
    page_route = respx_mock.get(f"{request_origin}/article_(details)").respond(
        200, text="<h1>文章正文</h1>", headers={"Content-Type": "text/html; charset=utf-8"}
    )
    if pdf_available:
        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), "PDF text from the tool")
            body = document.tobytes()
        pdf_route = respx_mock.get(f"{request_origin}/guide.pdf").respond(
            200, content=body, headers={"Content-Type": "application/pdf"}
        )
    else:
        pdf_route = respx_mock.get(f"{request_origin}/guide.pdf").respond(404, text="Not Found")

    def reply(request):
        payload = json.loads(request.content)
        results = {m["tool_call_id"]: m["content"] for m in payload["messages"] if m["role"] == "tool"}
        if not results:
            assert page_route.call_count == pdf_route.call_count == 0
            (tool,) = payload["tools"]
            assert tool["function"]["name"] == "read_message_links"
            assert tool["function"]["parameters"]["properties"] == {}
            user_data = json.loads(payload["messages"][1]["content"])
            assert user_data["resource_urls"] == [page, pdf]
            return httpx2.Response(
                200,
                json=make_chat_reply(
                    None,
                    finish_reason="tool_calls",
                    usage=chat_usage(10, 2),
                    tool_calls=[
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "read_message_links", "arguments": "{}"},
                        }
                        for call_id in ("read_links", "repeat_links")
                    ],
                ),
            )

        assert "tools" not in payload
        html, document = json.loads(results["read_links"])
        assert (html["url"], html["kind"]) == (page, "web_page")
        assert "文章正文" in html["content"]
        assert document["url"] == pdf
        if pdf_available:
            assert (document["kind"], document["content"]) == ("pdf", "PDF text from the tool")
        else:
            assert (document["kind"], document["content"]) == ("error", "读取失败：HTTP 404")
        assert "本轮已请求读取这些链接" in results["repeat_links"]
        return httpx2.Response(
            200,
            json=make_chat_reply('{"output":"链接解释","keywords":[],"blocked":false}', usage=chat_usage(30, 3)),
        )

    model_route = respx_mock.post("https://api.example.com/chat/completions").mock(side_effect=reply)
    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(message=Message(f"zssm ({page}) {page}。{pdf} {ignored}"), message_id=541)
        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(event.message_id))
            + "链接解释\n\n---\n模型　test-model  \n统计　5.1s · 输入 40 · 输出 5 · 缓存 0 · 共 45",
            True,
        )

    assert model_route.call_count == 2
    assert page_route.call_count == pdf_route.call_count == 1
    assert page_route.calls.last.request.headers["Host"] == "example.com"


@pytest.mark.respx(assert_all_called=True)
async def test_zssm_render_option_sends_markdown_image(
    app: App,
    respx_mock: MockRouter,
    zssm_model,
    mocker,
):
    """-r 将本次解释渲染成图片，并保持回复关系。"""
    rendered = b"\x89PNG\r\n\x1a\nrendered"
    render_markdown = mocker.patch("src.plugins.llm.shared.chat.reply.try_render_markdown", return_value=rendered)
    respx_mock.post("https://api.example.com/chat/completions").respond(
        200,
        json=make_chat_reply('{"output":"**图片解释**","keywords":[],"blocked":false}'),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm -r Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1)) + MessageSegment.image(rendered),
            True,
        )

    render_markdown.assert_awaited_once_with(
        "**图片解释**\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0"
    )


async def test_zssm_logs_provider_failure_as_warning(app: App, zssm_model, mocker, respx_mock: MockRouter):
    """模型服务报错时记录阶段和详情，但不输出异常堆栈。"""
    from src.plugins.llm.plugins.zssm import zssm_cmd
    from src.plugins.llm.providers.support import ProviderError

    detail = "模型服务暂时无法处理请求"
    route = respx_mock.post("https://api.example.com/chat/completions").respond(
        502, json={"error": {"message": detail}}
    )
    zssm_logger = mocker.patch("src.plugins.llm.plugins.zssm.logger")

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1)) + f"解释失败：{detail}",
            True,
        )
        ctx.should_finished(zssm_cmd)

    assert route.call_count == 1
    session = route.calls[0].request.headers["X-Session-Affinity"][:8]
    error = zssm_logger.warning.call_args.args[-1]
    assert isinstance(error, ProviderError)
    assert str(error) == detail
    zssm_logger.warning.assert_called_once_with(
        "解释模式失败（会话={}，模型={}，阶段={}，错误类型={}，错误={}）",
        session,
        "test-model",
        "解释模型请求",
        "ProviderError",
        error,
    )
    zssm_logger.opt.assert_not_called()


async def test_zssm_logs_unexpected_failure_as_error(app: App, zssm_model, mocker):
    """未预期的程序异常以 ERROR 记录上下文和堆栈。"""
    from src.plugins.llm.plugins.zssm import zssm_cmd

    error = RuntimeError("unexpected")
    handler = mocker.Mock(log_id="abcd1234")
    handler.ask = mocker.AsyncMock(side_effect=error)
    mocker.patch("src.plugins.llm.shared.chat.handler.LLMHandler", return_value=handler)
    zssm_logger = mocker.patch("src.plugins.llm.plugins.zssm.logger")

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("zssm Python GIL"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(1)) + "解释失败，请稍后重试",
            True,
        )
        ctx.should_finished(zssm_cmd)

    zssm_logger.warning.assert_not_called()
    zssm_logger.opt.assert_called_once_with(exception=error)
    zssm_logger.opt.return_value.error.assert_called_once_with(
        "解释模式出现未预期的错误（会话={}，模型={}，阶段={}，错误类型={}）",
        "abcd1234",
        "test-model",
        "解释模型请求",
        "RuntimeError",
    )


@pytest.mark.respx(assert_all_called=True)
async def test_zssm_separates_reply_and_focus(app: App, respx_mock: MockRouter, zssm_model):
    """回复消息是解释目标，命令后的文本只作为关注点。"""
    route = respx_mock.post("https://api.example.com/chat/completions").respond(
        200,
        json=make_chat_reply('{"output":"解释结果","keywords":[],"blocked":false}'),
    )
    reply = OneBotReply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message("量子纠缠与贝尔不等式"),
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(
            message=Message("zssm 重点解释贝尔不等式"),
            # 回复按消息 ID 缓存。使用单独的 ID，避免其他测试读到这条回复。
            message_id=437,
            reply=reply,
        )

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(MessageSegment.reply(event.message_id))
            + "解释结果\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0",
            True,
        )

    payload = json.loads(route.calls[0].request.content)
    user_data = json.loads(payload["messages"][1]["content"])
    assert user_data["target"] == "量子纠缠与贝尔不等式"
    assert user_data["focus"] == "重点解释贝尔不等式"


@pytest.mark.parametrize("current_text", ["Python GIL", ""])
@pytest.mark.respx(assert_all_called=True)
async def test_zssm_handles_empty_reply(app: App, respx_mock: MockRouter, zssm_model, current_text):
    """空引用可以跳过，有其他文字时直接解释并注明引用为空。"""
    from src.plugins.llm.plugins.zssm import zssm_cmd

    reply = OneBotReply(
        time=1,
        message_type="group",
        message_id=99,
        real_id=99,
        sender=Sender(user_id=20, nickname="群友"),
        message=Message(),
    )
    notice = "引用的消息中没有可读取的文字或图片。"
    route = None
    if current_text:
        route = respx_mock.post("https://api.example.com/chat/completions").respond(
            200,
            json=make_chat_reply('{"output":"文字解释"}'),
        )
        result = f"{notice}\n\n文字解释\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0"
    else:
        result = f"{notice}请输入需要解释的内容"

    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(
            message=Message(f"zssm {current_text}"),
            message_id=542 if current_text else 543,
            reply=reply,
        )
        ctx.receive_event(bot, event)
        ctx.should_call_send(event, Message(MessageSegment.reply(event.message_id)) + result, True)
        if not current_text:
            ctx.should_finished(zssm_cmd)

    if route is not None:
        payload = json.loads(route.calls[0].request.content)
        user_data = json.loads(payload["messages"][1]["content"])
        assert user_data["target"] == current_text
        assert user_data["focus"] == ""


@pytest.mark.parametrize("remaining_input", ["text", "image", "none"])
@pytest.mark.respx(assert_all_called=True)
async def test_zssm_handles_unreadable_image(app: App, respx_mock: MockRouter, zssm_model, mocker, remaining_input):
    """一张图片下载失败时说明图片位置，并继续解释可用的正文或图片。"""
    from src.plugins.llm import data_source as group_config
    from src.plugins.llm.config import ModelCapability
    from src.plugins.llm.plugins.zssm import zssm_cmd
    from src.plugins.llm.schemas import image_from_bytes

    text = "Python GIL" if remaining_input == "text" else ""
    message = Message(f"zssm {text} ") + MessageSegment.image("https://example.com/unavailable.png")
    downloads: list[bytes | Exception | None] = [None]
    image = image_from_bytes(b"\x89PNG\r\n\x1a\nimage")
    if remaining_input == "image":
        model, _ = zssm_model
        model.capabilities.add(ModelCapability.VISION)
        message += MessageSegment.image("https://example.com/available.png")
        downloads = [OSError("下载超时"), image.data]
    fetch_image = mocker.patch("src.plugins.llm.plugins.zssm.data_source.image_fetch", side_effect=downloads)
    read_config = mocker.spy(group_config, "_get_config")
    select_vision = mocker.spy(group_config, "_resolve_zssm_vision_model_name")

    route = None
    if remaining_input == "none":
        result = "解释失败：第 1 张图片读取失败"
    else:
        route = respx_mock.post("https://api.example.com/chat/completions").respond(
            200,
            json=make_chat_reply('{"output":"解释结果"}'),
        )
        result = (
            "第 1 张图片读取失败。\n\n解释结果\n\n---\n模型　test-model  \n统计　5.1s · 输入 0 · 输出 0 · 缓存 0 · 共 0"
        )

    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(message=message, message_id=544)
        ctx.receive_event(bot, event)
        ctx.should_call_send(event, Message(MessageSegment.reply(event.message_id)) + result, True)
        if remaining_input == "none":
            ctx.should_finished(zssm_cmd)

    assert fetch_image.await_count == len(downloads)
    read_config.assert_awaited_once_with("QQClient_10000")
    select_vision.assert_not_called()
    if route is not None:
        payload = json.loads(route.calls[0].request.content)
        content = payload["messages"][1]["content"]
        if remaining_input == "image":
            prompt, picture = content
            assert picture["image_url"]["url"] == image.data_uri
            user_data = json.loads(prompt["text"])
            assert user_data["image_count"] == 1
        else:
            user_data = json.loads(content)
            assert user_data["image_count"] == 0
        assert user_data["target"] == text


def test_explain_response_formatting(app: App):
    """结构化输出支持代码块、去重关键词和拒答。"""
    from src.plugins.llm.plugins.zssm.data_source import format_explain_response

    assert (
        format_explain_response('```json\n{"output":"解释","keywords":["A","A","B"],"blocked":false}\n```')
        == "关键词：A | B\n\n解释"
    )
    assert format_explain_response('{"output":"","keywords":[],"blocked":true}') == "（抱歉，我现在还不会这个）"
    assert format_explain_response("普通文本") == "普通文本"


def test_extract_urls(app: App):
    """去除句末标点和未配对括号，保留网址内部的成对括号。"""
    from src.plugins.llm.plugins.zssm.data_source import extract_urls

    wiki_page = "https://en.wikipedia.org/wiki/Mercury_(planet)"
    full_width = "https://zh.wikipedia.org/wiki/水星（消歧义）"
    nested = "https://example.com/wiki/Article_(Name_(alias))"
    ipv6 = "https://[2606:4700:4700::1111]"
    assert extract_urls(
        f"查看（{wiki_page}。再看【{full_width}】【{nested}】和 {ipv6}.",
        f"重复 {wiki_page} 再看 https://example.com/b) 和 https://example.com/c(?",
    ) == [wiki_page, full_width, nested, ipv6, "https://example.com/b", "https://example.com/c"]


async def test_fetch_images_uses_multimodal_input(app: App, mocker):
    """解释模式复用 LLM 图片结构，不再调用独立视觉模型。"""
    from nonebot_plugin_alconna.uniseg import Image

    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.plugins.zssm.data_source import fetch_images

    png = b"\x89PNG\r\n\x1a\n" + b"test"
    event = mocker.Mock()
    log_info = mocker.patch("src.plugins.llm.plugins.zssm.data_source.logger.info")
    contents, issues = await fetch_images([Image(raw=png)], event, mocker.Mock(), {})

    assert not issues
    assert len(contents) == 1
    assert contents[0].data == png
    assert contents[0].media_type == "image/png"
    assert log_info.call_count == 2

    mocker.patch.object(plugin_config, "zssm_max_images", 1)
    with pytest.raises(ValueError, match="最多 1 张"):
        await fetch_images([Image(raw=png), Image(raw=png)], event, mocker.Mock(), {})

    mocker.patch.object(plugin_config, "zssm_max_image_bytes", len(png) - 1)
    with pytest.raises(ValueError, match=r"图片超过 .* MiB 限制"):
        await fetch_images([Image(raw=png)], event, mocker.Mock(), {})


@pytest.mark.respx(assert_all_called=True)
async def test_vision_model_describes_images(app: App, respx_mock: MockRouter, zssm_model):
    """文本解释模型可复用模型列表中的独立视觉模型。"""
    from src.plugins.llm.plugins.zssm.data_source import describe_images
    from src.plugins.llm.schemas import image_from_bytes

    model, _ = zssm_model
    model.capabilities.add("vision")

    route = respx_mock.post("https://api.example.com/chat/completions").respond(
        200,
        json=make_chat_reply(
            "图片 1：蓝色方块旁写着数字 42。",
            model="vision-model",
            usage=chat_usage(8, 6),
        ),
    )
    image = image_from_bytes(b"\x89PNG\r\n\x1a\n" + b"test")

    description, completion = await describe_images("test-model", [image])

    assert description == "图片 1：蓝色方块旁写着数字 42。"
    assert completion.model == "vision-model"
    assert completion.usage.total_tokens == 14
    payload = json.loads(route.calls[0].request.content)
    assert "tools" not in payload
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][1]["content"][0]["type"] == "text"
    picture = payload["messages"][1]["content"][1]
    assert picture["type"] == "image_url"
    assert picture["image_url"]["url"] == image.data_uri


@pytest.mark.parametrize("vision_allowed", [True, False])
@pytest.mark.respx(assert_all_called=True)
async def test_zssm_selects_only_group_vision_for_fallback(
    app: App, respx_mock: MockRouter, zssm_model, mocker, vision_allowed
):
    """主模型仅支持文本时，从同一次群配置读取选择已启用的视觉模型。"""
    from src.plugins.llm import data_source as group_config
    from src.plugins.llm.config import ModelCapability, ModelConfig, plugin_config
    from src.plugins.llm.plugins.zssm import zssm_cmd
    from src.plugins.llm.schemas import image_from_bytes

    text_model, _ = zssm_model
    vision = ModelConfig(
        name="vision",
        provider="openai_chat_completions",
        base_url="https://vision.example.com",
        api_key="sk-vision",
        capabilities={ModelCapability.VISION},
    )
    mocker.patch.object(plugin_config, "models", [text_model, vision])
    image = image_from_bytes(b"\x89PNG\r\n\x1a\nimage")
    mocker.patch("src.plugins.llm.plugins.zssm.data_source.image_fetch", return_value=image.data)
    vision_route = text_route = None
    if vision_allowed:
        await group_config.set_available_model_names("QQClient_10000", ["test-model", "vision"])
        mocker.patch("src.plugins.llm.shared.chat.handler.perf_counter", side_effect=[10.0, 11.0, 12.0, 16.0])
        vision_route = respx_mock.post("https://vision.example.com/chat/completions").respond(
            200, json=make_chat_reply("蓝色方块", model="vision", usage=chat_usage(8, 6))
        )
        text_route = respx_mock.post("https://api.example.com/chat/completions").respond(
            200, json=make_chat_reply('{"output":"图片解释"}', usage=chat_usage(10, 2))
        )
        result = "图片解释\n\n---\n模型　vision  \n　　　↳ test-model  \n统计　5.0s · 输入 18 · 输出 8 · 缓存 0 · 共 26"
    else:
        result = "解释失败：解释模型未声明 vision 能力，且本群没有已启用并声明 vision 能力的模型"
    read_config = mocker.spy(group_config, "_get_config")
    select_vision = mocker.spy(group_config, "_resolve_zssm_vision_model_name")

    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(
            message=Message("zssm ") + MessageSegment.image("https://example.com/available.png"), message_id=545
        )
        ctx.receive_event(bot, event)
        ctx.should_call_send(event, Message(MessageSegment.reply(event.message_id)) + result, True)
        if not vision_allowed:
            ctx.should_finished(zssm_cmd)

    read_config.assert_awaited_once_with("QQClient_10000")
    select_vision.assert_called_once()
    if vision_route is not None and text_route is not None:
        vision_payload = json.loads(vision_route.calls[0].request.content)
        assert "tools" not in vision_payload
        picture = vision_payload["messages"][1]["content"][1]
        assert picture["image_url"]["url"] == image.data_uri
        text_payload = json.loads(text_route.calls[0].request.content)
        text_prompt = json.loads(text_payload["messages"][1]["content"])
        assert text_prompt["image_count"] == 1
        assert text_prompt["image_descriptions"] == "蓝色方块"


@pytest.mark.parametrize("address", ["192.168.1.10", "198.18.1.2"])
async def test_bundled_fetch_rejects_private_and_fake_dns_addresses(app: App, mocker, address):
    """框架会拒绝真实内网地址和透明代理返回的虚拟地址。"""
    from src.plugins.llm.plugins.zssm.data_source import message_link_tool

    resolve = mocker.patch("pydantic_ai._ssrf.resolve_hostname", return_value=[address])
    url = "https://example.com/article"
    result = await message_link_tool([url]).function()

    assert result == [{"url": url, "kind": "error", "content": "读取失败：网页无法读取"}]
    resolve.assert_awaited_once_with("example.com")


@pytest.mark.respx(assert_all_called=True)
async def test_bundled_fetch_blocks_private_redirect(app: App, respx_mock: MockRouter, mocker):
    """直接抓取会校验重定向，私有地址不会触发请求。"""
    from src.plugins.llm.plugins.zssm.data_source import message_link_tool

    resolve = mocker.patch("pydantic_ai._ssrf.resolve_hostname", return_value=["93.184.216.34"])
    respx_mock.get("https://93.184.216.34/redirect").respond(302, headers={"Location": "http://127.0.0.1/"})

    url = "https://example.com/redirect"
    result = await message_link_tool([url]).function()

    assert result == [{"url": url, "kind": "error", "content": "读取失败：网页无法读取"}]
    resolve.assert_awaited_once_with("example.com")


@pytest.mark.respx(assert_all_called=True)
async def test_bundled_fetch_limits_download_size(app: App, respx_mock: MockRouter, mocker):
    """消息链接的下载沿用网页读取工具的字节数上限。"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.plugins.zssm.data_source import message_link_tool

    mocker.patch.object(plugin_config, "web_fetch_max_bytes", 32)
    mocker.patch("pydantic_ai._ssrf.resolve_hostname", return_value=["93.184.216.34"])
    route = respx_mock.get("https://93.184.216.34/article").respond(
        200, content=b"x" * 33, headers={"Content-Type": "text/plain"}
    )
    url = "https://example.com/article"

    assert await message_link_tool([url]).function() == [
        {"url": url, "kind": "error", "content": "读取失败：网页无法读取"},
    ]
    assert route.call_count == 1


def test_pdf_resource_text_extraction(app: App, mocker):
    """框架抓到的 PDF 按页数限制转成文本。"""
    from pydantic_ai.messages import BinaryContent

    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.shared.chat.content import extract_pdf_text

    mocker.patch.object(plugin_config, "web_fetch_max_pdf_pages", 1)
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "Hello PDF")
        document.new_page().insert_text((72, 72), "Beyond the page limit")
        data = document.tobytes()

    assert extract_pdf_text(BinaryContent(data=data, media_type="application/pdf")) == "Hello PDF"
