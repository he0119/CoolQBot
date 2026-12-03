"""测试按需绘图工具的错误提示和调用次数。"""

import pytest
from nonebug import App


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


@pytest.mark.parametrize(
    ("bad_prompt", "use_reference", "reason"),
    [
        ("  ", False, "请提供绘图描述"),
        ("改图", True, "本轮没有可用于改图的参考图"),
        ("输出 PNG 和 JPEG", False, "包含多个格式要求"),
        ("画一张 GIF", False, "本群没有满足绘图要求的模型"),
    ],
)
async def test_image_tool_can_retry_after_preflight_failure(app, mocker, bad_prompt, use_reference, reason):
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.schemas import ImageResult, image_from_bytes
    from src.plugins.llm.shared.drawing.tool import ImageToolOptions, ImageToolTurn

    image_result = ImageResult("本地画图", [image_from_bytes(b"\xff\xd8\xffimage")], None, 0.5)
    run = mocker.AsyncMock(return_value=(image_result, None))

    async def select(_session, requirements, **_kwargs):
        if requirements.output_format == "gif":
            raise ProviderError("本群没有满足绘图要求的模型")
        return mocker.Mock(run=run)

    mocker.patch("src.plugins.llm.shared.drawing.tool.select_image_task", side_effect=select)
    turn = ImageToolTurn("session", "affinity", ImageToolOptions())
    with pytest.raises(ProviderError, match=reason):
        await turn.run(bad_prompt, use_reference=use_reference)
    assert not turn.attempted
    assert turn.error is not None
    run.assert_not_awaited()

    assert await turn.run("画一只猫", use_reference=False) is image_result
    run.assert_awaited_once_with("画一只猫", session_affinity="affinity", images=None)
    assert turn.attempted
    assert turn.error is None
