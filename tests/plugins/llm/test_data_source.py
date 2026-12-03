"""测试群组模型准入和各用途的默认设置。"""

import pytest
from nonebug import App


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
