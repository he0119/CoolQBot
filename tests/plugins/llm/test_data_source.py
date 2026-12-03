"""测试群组配置、模型用量和消息回复。"""

from types import SimpleNamespace

import pytest
from nonebug import App
from pydantic_ai.usage import RequestUsage


async def test_get_model_name_denies_unconfigured_group(app: App, mocker):
    """未设置群级准入列表时默认拒绝所有模型。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import get_model_name

    mocker.patch.object(
        plugin_config,
        "models",
        [ModelConfig(name="first"), ModelConfig(name="second")],
    )

    with pytest.raises(ValueError, match="本群未启用任何模型"):
        await get_model_name("QQClient_10000")


async def test_set_and_get_model_name(app: App, mocker):
    """设置后读取到群组自己的模型"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import get_model_name, set_available_model_names, set_model_name

    mocker.patch.object(
        plugin_config,
        "models",
        [ModelConfig(name="first"), ModelConfig(name="second")],
    )

    await set_available_model_names("QQClient_10000", ["first", "second"])
    await set_model_name("QQClient_10000", "second")

    assert await get_model_name("QQClient_10000") == "second"
    # 其他群组仍保持默认拒绝
    with pytest.raises(ValueError, match="本群未启用任何模型"):
        await get_model_name("QQClient_20000")


async def test_get_model_name_falls_back_when_removed(app: App, mocker):
    """所设模型下线后回退到第一个可用模型"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import get_model_name, set_available_model_names, set_model_name

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="first"), ModelConfig(name="second")])
    await set_available_model_names("QQClient_10000", ["first", "second"])
    await set_model_name("QQClient_10000", "second")

    # 模型列表变更，second 不再可用
    mocker.patch.object(plugin_config, "models", [ModelConfig(name="first")])

    assert await get_model_name("QQClient_10000") == "first"


async def test_get_model_name_without_models(app: App, mocker):
    """未配置模型时给出明确错误"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.data_source import get_model_name

    mocker.patch.object(plugin_config, "models", [])

    with pytest.raises(ValueError, match="未配置任何模型"):
        await get_model_name("QQClient_10000")


async def test_available_models_are_scoped_by_group(app: App, mocker):
    """超级管理员设置的模型准入只影响目标群，并限制默认模型选择。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import (
        clear_available_model_names,
        get_available_model_names,
        get_model_name,
        set_available_model_names,
        set_model_name,
    )

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="first"),
            ModelConfig(name="second"),
            ModelConfig(name="vision", capabilities={"vision"}),
        ],
    )

    assert await get_available_model_names("QQClient_10000") == []
    await set_available_model_names("QQClient_10000", ["vision", "second"])

    assert await get_available_model_names("QQClient_10000") == ["second", "vision"]
    assert await get_model_name("QQClient_10000") == "second"
    assert await get_available_model_names("QQClient_20000") == []
    with pytest.raises(ValueError, match="本群未启用的模型：first"):
        await set_model_name("QQClient_10000", "first")

    await clear_available_model_names("QQClient_10000")
    assert await get_available_model_names("QQClient_10000") == []


async def test_models_can_be_enabled_and_disabled_incrementally(app: App, mocker):
    """增量启用保留现有列表，增量禁用会修正失效的默认模型。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import (
        disable_model_names,
        enable_model_names,
        get_available_model_names,
        get_model_name,
        set_model_name,
    )

    mocker.patch.object(
        plugin_config,
        "models",
        [ModelConfig(name="first"), ModelConfig(name="second"), ModelConfig(name="vision")],
    )

    await enable_model_names("QQClient_10000", ["vision", "second"])
    assert await get_available_model_names("QQClient_10000") == ["second", "vision"]

    await enable_model_names("QQClient_10000", ["first", "second"])
    assert await get_available_model_names("QQClient_10000") == ["first", "second", "vision"]

    await set_model_name("QQClient_10000", "second")
    await disable_model_names("QQClient_10000", ["second"])
    assert await get_available_model_names("QQClient_10000") == ["first", "vision"]
    assert await get_model_name("QQClient_10000") == "first"

    await disable_model_names("QQClient_10000", ["first", "vision"])
    assert await get_available_model_names("QQClient_10000") == []


@pytest.mark.parametrize("keep_fallback", [False, True])
async def test_revoking_a_retired_model_clears_saved_access_and_choices(app: App, mocker, keep_fallback: bool):
    """模型下线期间仍可撤销授权，恢复上线后需要重新启用。"""
    from src.plugins.llm import data_source
    from src.plugins.llm.config import ModelCapability, ModelConfig, ProviderName, plugin_config

    session_id = "QQClient_10000"
    capabilities = {ModelCapability.TEXT, ModelCapability.VISION, ModelCapability.IMAGE_GENERATION}
    retired = ModelConfig(name="retired", provider=ProviderName.OPENAI_RESPONSES, capabilities=capabilities)
    fallback = ModelConfig(name="fallback", provider=ProviderName.OPENAI_RESPONSES, capabilities=capabilities)
    remaining = [fallback] if keep_fallback else []
    remaining_names = [model.name for model in remaining]
    mocker.patch.object(plugin_config, "models", [*remaining, retired])
    await data_source.set_available_model_names(session_id, [*remaining_names, retired.name])
    await data_source.set_model_name(session_id, retired.name)
    await data_source.set_zssm_model_name(session_id, retired.name)
    await data_source.set_zssm_vision_model_name(session_id, retired.name)
    await data_source.set_image_model_name(session_id, retired.name)

    mocker.patch.object(plugin_config, "models", remaining)
    with pytest.raises(ValueError, match="未配置的模型：retired"):
        await data_source.enable_model_names(session_id, [retired.name])
    with pytest.raises(ValueError, match="未配置的模型：retired"):
        await data_source.disable_model_names("QQClient_20000", [retired.name])
    with pytest.raises(ValueError, match=r"^未配置的模型：unknown$"):
        await data_source.disable_model_names(session_id, [retired.name, "unknown", "unknown"])

    load_config = mocker.spy(data_source, "_load_config")
    assert await data_source.disable_model_names(session_id, [retired.name]) == remaining_names
    load_config.assert_awaited_once()

    mocker.patch.object(plugin_config, "models", [*remaining, retired])
    config = await data_source._get_config(session_id)
    assert config is not None
    assert config.available_models == (remaining_names or None)
    assert config.model_name == (fallback.name if keep_fallback else None)
    assert config.zssm_model is None
    assert config.zssm_vision_model is None
    assert config.image_model is None

    overview = await data_source.get_model_overview(session_id)
    expected = fallback.name if keep_fallback else ""
    assert overview.available_model_names == remaining_names
    assert overview.model_name == expected
    assert overview.zssm_model_name == expected
    assert overview.zssm_vision_model_name == expected
    assert overview.image_model_name == expected
    assert await data_source.enable_model_names(session_id, [retired.name]) == [*remaining_names, retired.name]


async def test_text_capability_controls_default_and_zssm_models(app: App, mocker):
    """仅视觉模型可启用，但不会承担默认对话或解释文本。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import (
        get_model_name,
        get_model_overview,
        get_zssm_model_name,
        set_available_model_names,
        set_model_name,
        set_zssm_model_name,
    )

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="vision", capabilities={"vision"}),
            ModelConfig(name="text"),
            ModelConfig(name="multimodal", capabilities={"text", "vision"}),
        ],
    )
    await set_available_model_names("QQClient_10000", ["vision", "text", "multimodal"])

    overview = await get_model_overview("QQClient_10000")
    assert overview.model_name == "text"
    assert overview.zssm_model_name == "text"
    assert overview.zssm_vision_model_name == "vision"

    with pytest.raises(ValueError, match="模型 vision 未声明 text 能力，不能用于文本对话"):
        await set_model_name("QQClient_10000", "vision")
    with pytest.raises(ValueError, match="模型 vision 未声明 text 能力，不能用于文本解释"):
        await set_zssm_model_name("QQClient_10000", "vision")

    await set_model_name("QQClient_10000", "multimodal")
    await set_zssm_model_name("QQClient_10000", "multimodal")
    assert await get_model_name("QQClient_10000") == "multimodal"
    assert await get_zssm_model_name("QQClient_10000") == "multimodal"

    await set_available_model_names("QQClient_10000", ["vision"])
    overview = await get_model_overview("QQClient_10000")
    assert overview.model_name == ""
    assert overview.zssm_model_name == ""
    assert overview.zssm_vision_model_name == "vision"
    with pytest.raises(ValueError, match="本群未启用支持文本的模型"):
        await get_model_name("QQClient_10000")
    with pytest.raises(ValueError, match="本群未启用支持文本的模型"):
        await get_zssm_model_name("QQClient_10000")


async def test_set_available_models_rejects_unknown_and_empty_lists(app: App, mocker):
    """群组准入列表拒绝未配置模型和空列表。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import disable_model_names, enable_model_names, set_available_model_names

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="first")])

    with pytest.raises(ValueError, match="未配置的模型：missing"):
        await set_available_model_names("QQClient_10000", ["missing", "missing"])
    with pytest.raises(ValueError, match="至少需要为本群启用一个模型"):
        await set_available_model_names("QQClient_10000", [])

    with pytest.raises(ValueError, match="未配置的模型：missing"):
        await enable_model_names("QQClient_10000", ["missing", "missing"])
    with pytest.raises(ValueError, match="未配置的模型：missing"):
        await disable_model_names("QQClient_10000", ["missing", "missing"])


async def test_model_overview_reads_group_config_once(app: App, mocker):
    """查询一次群配置，读取视觉模型属性时才选择视觉模型。"""
    from src.plugins.llm import data_source
    from src.plugins.llm.config import ModelConfig, plugin_config

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="default"),
            ModelConfig(name="explain"),
            ModelConfig(name="vision", capabilities={"vision"}),
        ],
    )
    await data_source.set_available_model_names("QQClient_10000", ["default", "explain", "vision"])
    await data_source.set_model_name("QQClient_10000", "explain")
    await data_source.set_zssm_model_name("QQClient_10000", "default")
    await data_source.set_zssm_vision_model_name("QQClient_10000", "vision")
    get_config = mocker.spy(data_source, "_get_config")
    resolve_vision = mocker.spy(data_source, "_resolve_zssm_vision_model_name")

    overview = await data_source.get_model_overview("QQClient_10000")

    resolve_vision.assert_not_called()
    assert overview.available_model_names == ["default", "explain", "vision"]
    assert overview.model_name == "explain"
    assert overview.zssm_model_name == "default"
    assert overview.image_model_name == ""
    assert overview.zssm_vision_model_name == "vision"
    resolve_vision.assert_called_once_with("vision", ["default", "explain", "vision"])
    get_config.assert_awaited_once_with("QQClient_10000")


async def test_zssm_model_follows_default_from_the_same_group_config(app: App, mocker):
    """解释模型回退到群组的默认对话模型时只查一次群组设置。"""
    from src.plugins.llm import data_source
    from src.plugins.llm.config import ModelConfig, plugin_config

    session_id = "QQClient_10000"
    mocker.patch.object(plugin_config, "models", [ModelConfig(name="first"), ModelConfig(name="second")])
    await data_source.set_available_model_names(session_id, ["first", "second"])
    await data_source.set_model_name(session_id, "second")
    get_config = mocker.spy(data_source, "_get_config")

    assert await data_source.get_zssm_model_name(session_id) == "second"
    get_config.assert_awaited_once_with(session_id)


async def test_group_zssm_models_are_independent(app: App, mocker):
    """解释模型与视觉模型按群保存，视觉模型清除后恢复自动选择。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import (
        clear_zssm_model_name,
        clear_zssm_vision_model_name,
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
    await set_available_model_names("QQClient_10000", ["explain", "vision"])
    await set_zssm_model_name("QQClient_10000", "explain")
    await set_zssm_vision_model_name("QQClient_10000", "vision")

    assert await get_zssm_model_name("QQClient_10000") == "explain"
    assert await get_zssm_vision_model_name("QQClient_10000") == "vision"
    with pytest.raises(ValueError, match="本群未启用任何模型"):
        await get_zssm_model_name("QQClient_20000")
    assert await get_zssm_vision_model_name("QQClient_20000") == ""

    with pytest.raises(ValueError, match="未声明 vision 能力"):
        await set_zssm_vision_model_name("QQClient_10000", "explain")
    with pytest.raises(ValueError, match="本群未启用的模型：default"):
        await set_zssm_vision_model_name("QQClient_10000", "default")
    with pytest.raises(ValueError, match="本群未启用的模型：default"):
        await set_zssm_model_name("QQClient_10000", "default")

    await clear_zssm_model_name("QQClient_10000")
    assert await get_zssm_model_name("QQClient_10000") == "explain"

    await clear_zssm_vision_model_name("QQClient_10000")
    assert await get_zssm_vision_model_name("QQClient_10000") == "vision"
    await set_zssm_vision_model_name("QQClient_10000", "vision")

    await set_available_model_names("QQClient_10000", ["explain"])
    assert await get_zssm_vision_model_name("QQClient_10000") == ""


async def test_zssm_vision_model_prefers_explicit_selection_over_automatic_fallback(app: App, mocker):
    """未设置时按开放顺序自动选视觉模型，显式选择仍有更高优先级。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import (
        clear_zssm_vision_model_name,
        get_zssm_vision_model_name,
        set_available_model_names,
        set_zssm_vision_model_name,
    )

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="text"),
            ModelConfig(name="automatic", capabilities={"vision"}),
            ModelConfig(name="explicit", capabilities={"vision"}),
        ],
    )
    await set_available_model_names("QQClient_10000", ["text", "automatic", "explicit"])

    assert await get_zssm_vision_model_name("QQClient_10000") == "automatic"
    await set_zssm_vision_model_name("QQClient_10000", "explicit")
    assert await get_zssm_vision_model_name("QQClient_10000") == "explicit"

    await clear_zssm_vision_model_name("QQClient_10000")
    assert await get_zssm_vision_model_name("QQClient_10000") == "automatic"


async def test_set_and_get_tts_model(app: App, mocker):
    """TTS 模型的设置与读取"""
    from src.plugins.llm.config import plugin_config
    from src.plugins.llm.data_source import get_tts_model, set_tts_model

    mocker.patch.object(plugin_config, "tts_model", "default-tts")

    assert await get_tts_model("QQClient_10000") == "default-tts"

    await set_tts_model("QQClient_10000", "custom-tts")
    assert await get_tts_model("QQClient_10000") == "custom-tts"


def test_model_config_defaults(app: App):
    """模型配置的默认值：模型名、服务地址和请求上限。"""
    from src.plugins.llm.config import ModelCapability, ModelConfig, ProviderName, ScopedConfig

    chat = ModelConfig(name="deepseek-chat")
    assert chat.model == "deepseek-chat"
    assert chat.capabilities == {ModelCapability.TEXT}

    anthropic = ModelConfig(
        name="claude",
        provider="anthropic_messages",
        model="claude-opus-5",
        capabilities={"vision"},
    )
    assert anthropic.model == "claude-opus-5"
    assert anthropic.capabilities == {ModelCapability.VISION}

    multimodal = ModelConfig(name="multimodal", capabilities={"text", "vision"})
    assert multimodal.capabilities == {ModelCapability.TEXT, ModelCapability.VISION}

    painter = ModelConfig(
        name="painter",
        provider=ProviderName.OPENAI_RESPONSES,
        capabilities={ModelCapability.TEXT, ModelCapability.IMAGE_GENERATION},
    )
    assert painter.capabilities == {ModelCapability.TEXT, ModelCapability.IMAGE_GENERATION}

    config = ScopedConfig(base_url="https://global.example.com", models=[chat, anthropic])
    assert config.prefer_markdown is False
    assert config.max_requests == 10
    assert config.request_notice_delay == 20.0
    assert config.request_notice_interval == 60.0
    assert config.resolve("deepseek-chat").base_url == "https://global.example.com"
    assert config.resolve("claude").base_url == "https://global.example.com"

    assert ScopedConfig(models=[chat]).resolve("deepseek-chat").base_url == ""

    assert ScopedConfig.model_validate({"prefer_markdown": True}).prefer_markdown is True


def test_legacy_zssm_resource_config_aliases(app: App):
    """旧版解释模式设置仍可配置正文读取限制和网页搜索代理。"""
    from src.plugins.llm.config import ScopedConfig

    config = ScopedConfig.model_validate(
        {
            "zssm_max_resource_bytes": 1024,
            "zssm_max_resource_chars": 2048,
            "zssm_max_pdf_pages": 3,
            "zssm_resource_timeout": 4,
            "zssm_resource_proxy": "http://proxy.example.com",
        }
    )

    assert config.web_fetch_max_bytes == 1024
    assert config.web_fetch_max_chars == 2048
    assert config.web_fetch_max_pdf_pages == 3
    assert config.web_fetch_timeout == 4
    assert config.web_proxy == "http://proxy.example.com"


def test_retired_web_config_is_ignored(app: App):
    """旧搜索选项及抓取虚拟地址设置不再生效。"""
    from src.plugins.llm.config import ScopedConfig

    config = ScopedConfig.model_validate(
        {
            "web_search_region": "us-en",
            "web_search_safesearch": "off",
            "web_search_backend": "bing",
            "web_fetch_fake_ip_ranges": ["198.18.0.0/15"],
            "zssm_resource_fake_ip_ranges": ["198.18.0.0/15"],
        }
    )

    assert config == ScopedConfig()


def test_resolve_falls_back_to_global(app: App, mocker):
    """模型未单独配置时回退到全局服务地址、密钥与人设"""
    from src.plugins.llm.config import ModelConfig, plugin_config

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="a"),
            ModelConfig(name="b", base_url="https://model.example.com", api_key="sk-own"),
        ],
    )
    mocker.patch.object(plugin_config, "base_url", "https://global.example.com")
    mocker.patch.object(plugin_config, "api_key", "sk-global")
    mocker.patch.object(plugin_config, "prompt", "你是助手")

    assert plugin_config.resolve("a").base_url == "https://global.example.com"
    assert plugin_config.resolve("a").api_key == "sk-global"
    assert plugin_config.resolve("a").prompt == "你是助手"
    # 已单独配置的服务地址与密钥不被覆盖
    assert plugin_config.resolve("b").base_url == "https://model.example.com"
    assert plugin_config.resolve("b").api_key == "sk-own"
    # resolve 返回副本，不污染原配置
    assert plugin_config.get_model("a").base_url == ""
    assert plugin_config.get_model("a").api_key == ""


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


async def test_group_image_model_setting(app: App, mocker):
    """生图模型需要显式能力，可按群设置和恢复自动选择。"""
    from src.plugins.llm.config import ModelCapability, ModelConfig, ProviderName, plugin_config
    from src.plugins.llm.data_source import (
        clear_image_model_name,
        get_image_model_name,
        set_available_model_names,
        set_image_model_name,
    )

    chat = ModelConfig(name="deepseek")
    painter = ModelConfig(
        name="painter",
        provider=ProviderName.OPENAI_IMAGES,
        capabilities={ModelCapability.IMAGE_GENERATION},
    )
    mocker.patch.object(plugin_config, "models", [chat, painter])
    await set_available_model_names("QQClient_10000", ["deepseek", "painter"])

    assert await get_image_model_name("QQClient_10000") == "painter"
    with pytest.raises(ValueError, match="未声明 image_generation 能力"):
        await set_image_model_name("QQClient_10000", "deepseek")

    await set_image_model_name("QQClient_10000", "painter")
    assert await get_image_model_name("QQClient_10000") == "painter"

    await clear_image_model_name("QQClient_10000")
    assert await get_image_model_name("QQClient_10000") == "painter"


async def test_group_image_model_validation(app: App, mocker):
    """生图模型必须已启用；能否生图只看声明的能力，Responses 模型也可以。"""
    from src.plugins.llm.config import ModelCapability, ModelConfig, ProviderName, plugin_config
    from src.plugins.llm.data_source import (
        get_image_model_name,
        set_available_model_names,
        set_image_model_name,
        set_model_name,
    )

    chat = ModelConfig(name="deepseek")
    painter = ModelConfig(
        name="gpt-painter",
        provider=ProviderName.OPENAI_RESPONSES,
        capabilities={ModelCapability.TEXT, ModelCapability.IMAGE_GENERATION},
    )
    mocker.patch.object(plugin_config, "models", [chat, painter])
    await set_available_model_names("QQClient_10000", ["deepseek", "gpt-painter"])

    with pytest.raises(ValueError, match="本群未启用的模型"):
        await set_image_model_name("QQClient_10000", "missing")
    with pytest.raises(ValueError, match="未声明 image_generation 能力"):
        await set_image_model_name("QQClient_10000", "deepseek")
    # 同时声明 text 和 image_generation 的模型既能作为生图模型，也能对话
    assert await get_image_model_name("QQClient_10000") == "gpt-painter"
    await set_image_model_name("QQClient_10000", "gpt-painter")
    await set_model_name("QQClient_10000", "gpt-painter")
