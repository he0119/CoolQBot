"""测试主插件的群组模型与语音管理命令。"""

import pytest
import respx
from nonebot import get_adapter
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebug import App
from respx import MockRouter

from tests.fake import fake_group_message_event_v11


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


def test_tts_management_uses_subcommands(app: App):
    """TTS 管理使用与模型管理一致的 list/set 子命令。"""
    from src.plugins.llm import llm_cmd

    command = llm_cmd.command()
    assert command.parse("/llm tts list").matched
    assert command.parse("/llm tts set voice-model").matched
    assert not command.parse("/llm tts --list").matched
    assert not command.parse("/llm tts --set voice-model").matched
