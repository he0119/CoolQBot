"""用真实消息分发验证续聊、续画与机器人命令可以同时使用。"""

import asyncio
from copy import deepcopy
from dataclasses import replace

import pytest
from nonebot import get_adapter, on_command
from nonebot.adapters.onebot.v11 import Adapter, Bot, GroupMessageEvent, Message
from nonebot.message import handle_event
from nonebot.rule import TrieRule
from nonebug import App

from tests.fake import fake_group_message_event_v11, fake_private_message_event_v11


@pytest.mark.parametrize("mode", ["chat", "draw"])
async def test_pending_turn_routes_commands_and_keeps_the_same_session(
    app: App, mocker, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from arclet.alconna import command_manager
    from nonebot_plugin_alconna import Alconna, Args, UniMessage, on_alconna
    from nonebot_plugin_uninfo.adapters import INFO_FETCHER_MAPPING
    from pydantic_ai.messages import ModelRequest

    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.plugins import chat, draw
    from src.plugins.llm.shared.drawing import command as drawing

    waiting = asyncio.Queue()

    async def send(_bot, event, message, **_kwargs):
        if str(message).startswith(("继续对话吧", "继续绘图吧")):
            waiting.put_nowait(True)

    mocker.patch.object(Bot, "send", autospec=True, side_effect=send)
    mocker.patch.object(Bot, "call_api", autospec=True, side_effect=AssertionError("本地测试不能访问机器人接口"))
    mocker.patch.object(UniMessage, "send", autospec=True)
    mocker.patch.object(plugin_config, "context_timeout", 3)
    cache = INFO_FETCHER_MAPPING["OneBot V11"].session_cache
    own_group = cache["group_10000_10"]
    monkeypatch.setitem(cache, "group_20000_10", replace(own_group, scene=replace(own_group.scene, id="20000")))
    if mode == "chat":
        entry = chat.chat_cmd
        ask = mocker.AsyncMock(return_value=object())
        dialogue = chat.Dialogue(mocker.Mock(ask=ask), mocker.Mock(send=mocker.AsyncMock()))
        mocker.patch.object(chat, "_create_dialogue", return_value=dialogue)
        mocker.patch.object(chat, "send_reaction")
    else:
        entry = draw.draw_cmd
        ask = mocker.AsyncMock(return_value=(object(), ModelRequest([])))
        task = mocker.Mock(run=ask)
        mocker.patch.object(drawing, "select_image_task", return_value=task)
        mocker.patch.object(drawing, "prepare_image", return_value=task)
        mocker.patch.object(drawing, "send_image_result")
        mocker.patch.object(drawing, "send_reaction")

    bot = Bot(get_adapter(Adapter), "123456")

    def event(text: str, message_id: int, **kwargs) -> GroupMessageEvent:
        return fake_group_message_event_v11(self_id=123456, message=Message(text), message_id=message_id, **kwargs)

    # 定义仅在本测试中生效的命令，保留 NoneBot 的分隔符、别名和匹配规则。
    mocker.patch.object(TrieRule, "prefix", deepcopy(TrieRule.prefix))
    with app.provider.context({entry.priority: [entry], chat.llm_mention.priority: [chat.llm_mention]}):
        normal = on_command("entry-normal", aliases={"entry-alias"}, force_whitespace=True, block=False)
        name = f"entry-alconna-{mode}"
        alconna = on_alconna(Alconna(name, Args["content?", str]), aliases={"entry-ac-alias"}, use_cmd_start=True)
        shortcut_calls = []

        def shortcut_wrapper(slot: int | str, content: str | None, context: object) -> str | None:
            shortcut_calls.append(content)
            return content

        alconna.shortcut(r"entry\s+(shortcut)", command=f"{name} {{0}}", prefix=True, wrapper=shortcut_wrapper)
        command_calls = []

        @normal.handle()
        @alconna.handle()
        async def record_command(event: GroupMessageEvent):
            command_calls.append(event.get_plaintext())

        first = asyncio.create_task(handle_event(bot, event(f"/{mode} -c 开始", 1)))
        commands = ("/entry-normal", "/entry-alias 参数", f"/{name}", "/entry-ac-alias 参数", "/entry shortcut")
        try:
            async with asyncio.timeout(8):
                await waiting.get()
                for message_id, text in enumerate(commands, start=2):
                    await handle_event(bot, event(text, message_id, to_me=True))
                await handle_event(bot, event("其他人发言", 10, user_id=10000))
                await handle_event(bot, event("其他群发言", 11, group_id=20000))
                assert command_calls == list(commands)
                assert ask.await_count == 1
                assert shortcut_calls == ["shortcut"]

                # 路径和没有满足命令空白分隔要求的文本仍是普通会话输入。
                for message_id, text in enumerate(("/usr/bin/python 在哪", "/entry-normal是普通文本"), start=12):
                    await handle_event(bot, event(text, message_id, to_me=True))
                    await waiting.get()
                await handle_event(bot, event("结束", 14))
                await first
        finally:
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            command_manager.delete_shortcut(alconna.command())
            alconna.clean()

    assert [request.args[0] for request in ask.await_args_list] == [
        "开始",
        "/usr/bin/python 在哪",
        "/entry-normal是普通文本",
    ]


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
