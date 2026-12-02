"""原生 OpenAI Responses 模型和生图工具。"""

from __future__ import annotations

from binascii import Error as Base64Error
from typing import TYPE_CHECKING, Any, cast

from openai import AsyncOpenAI
from pydantic_ai.messages import FilePart, ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.native_tools import ImageGenerationTool
from pydantic_ai.providers.openai import OpenAIProvider

from .drawing_options import (
    ANIMATION_FIELDS,
    GeneratedImages,
    ImageCapabilities,
    configured_image_defaults,
    declared_options_error,
)
from .model_support import ImageResponseError, ProviderError
from .openai_image_limits import supports_official_image_edits, uses_official_image_api
from .schemas import image_from_bytes

if TYPE_CHECKING:
    from collections.abc import Sequence

    import httpx2
    from pydantic_ai.messages import BinaryImage, ModelMessage, ModelResponse
    from pydantic_ai.models.openai import OpenAIResponsesModelSettings
    from pydantic_ai.native_tools import OpenAIImageGenerationToolSettings
    from pydantic_ai.settings import ModelSettings

    from .config import ModelConfig
    from .drawing_options import ImageRequestOptions


_IMAGE_TOOL = "image_generation"
_INVALID_IMAGE = "生成图片的数据无效或格式不受支持"
_NATIVE_IMAGE_SIZES = ("auto", "1024x1024", "1024x1536", "1536x1024")
_PROVIDER_IMAGE_FIELDS = frozenset(
    {"action", "background", "input_fidelity", "model", "moderation", "partial_images", "quality"}
)
_LEGACY_IMAGE_FIELDS = (_PROVIDER_IMAGE_FIELDS - {"model"}) | {
    "complexity",
    "input_image_mask",
    "output_compression",
    "output_format",
    "size",
}


def _is_image_tool(tool: object) -> bool:
    return isinstance(tool, dict) and tool.get("type") == _IMAGE_TOOL


def _legacy_image_options(body: dict[str, Any]) -> dict[str, Any]:
    # 顶层的布尔值 background 控制后台执行；旧配置用字符串表示图片背景。
    return {
        key: value
        for key, value in body.items()
        if key in _LEGACY_IMAGE_FIELDS and (key != "background" or isinstance(value, str))
    }


def prepare_responses_chat_model(config: ModelConfig) -> ModelConfig:
    """从普通对话的配置副本中移除绘图工具及其参数。"""
    config = config.model_copy(deep=True)
    body = config.extra_body
    for key in _legacy_image_options(body).keys() | ANIMATION_FIELDS:
        body.pop(key, None)

    native_tools = body.get("tools")
    only_image_tools = False
    if isinstance(native_tools, list) and native_tools:
        body["tools"] = remaining = [tool for tool in native_tools if not _is_image_tool(tool)]
        only_image_tools = not remaining

    choice = body.get("tool_choice")
    if _is_image_tool(choice) or (choice == "required" and only_image_tools):
        body.pop("tool_choice")
    elif isinstance(choice, dict) and choice.get("type") == "allowed_tools":
        if isinstance(allowed := choice.get("tools"), list):
            remaining = [tool for tool in allowed if not _is_image_tool(tool)]
            if remaining:
                choice["tools"] = remaining
            else:
                body.pop("tool_choice")
    return config


def responses_settings(settings: ModelSettings, _params: ModelRequestParameters) -> ModelSettings:
    result = cast("OpenAIResponsesModelSettings", settings.copy())
    result.setdefault("openai_store", False)
    extra_body = settings.get("extra_body")
    body = extra_body.copy() if isinstance(extra_body, dict) else {}
    if isinstance(store := body.get("store"), bool):
        result["openai_store"] = store
        del body["store"]
    if isinstance(background := body.get("background"), bool):
        result["openai_background"] = background
        del body["background"]
    native_tools = body.pop("tools", [])
    if not isinstance(native_tools, list):
        raise ProviderError("Responses extra_body.tools 必须为工具数组")
    if native_tools:
        # 这里是服务商的标准工具声明，模型会把它们和原生函数工具一起发送。
        result["openai_native_tools"] = [*result.get("openai_native_tools", ()), *native_tools]
    result["extra_body"] = body
    return result


def build_responses_model(config: ModelConfig, client: httpx2.AsyncClient) -> OpenAIResponsesModel:
    sdk = AsyncOpenAI(base_url=config.base_url, api_key=config.api_key or "unused", max_retries=0, http_client=client)
    return OpenAIResponsesModel(config.model, provider=OpenAIProvider(openai_client=sdk))


def responses_images(response: ModelResponse) -> GeneratedImages:
    usage = None if response.usage.unmeasured_requests else response.usage
    try:
        images = [
            image_from_bytes(part.content.data)
            for part in response.parts
            if isinstance(part, FilePart) and part.content.media_type.startswith("image/")
        ]
    except ValueError as error:
        raise ImageResponseError(_INVALID_IMAGE, usage) from error
    # 在本地保留图片，续画时按标准图片输入发送。
    continuation = ModelRequest([UserPromptPart(images)]) if images else None
    return GeneratedImages(images=images, usage=usage, continuation=continuation)


def _image_tool_options(config: ModelConfig) -> dict[str, Any]:
    body = config.extra_body
    options: dict[str, Any] = {}
    if isinstance(tools := body.get("tools"), list):
        allowed = _LEGACY_IMAGE_FIELDS | {"model"}
        for tool in tools:
            if _is_image_tool(tool):
                options.update({key: value for key, value in tool.items() if key in allowed})
    options.update(_legacy_image_options(body))
    return options


def _native_image_tool(options: dict[str, Any]) -> ImageGenerationTool:
    provider_settings = cast(
        "OpenAIImageGenerationToolSettings", {key: options[key] for key in _PROVIDER_IMAGE_FIELDS if key in options}
    )
    return ImageGenerationTool(
        size=options.get("size") or None,
        output_format=options.get("output_format") or None,
        output_compression=options.get("output_compression"),
        provider_settings={"openai": provider_settings},
    )


def responses_image_capabilities(config: ModelConfig) -> ImageCapabilities:
    parameters = _image_tool_options(config)
    model_id = parameters.get("model")
    model_id = model_id if isinstance(model_id, str) else ""
    return ImageCapabilities(
        references="vision" in config.capabilities,
        continuation=True,
        gif=False,
        explicit_frames=False,
        auto_size=supports_official_image_edits(config.base_url, model_id),
        official_geometry=uses_official_image_api(config.base_url, model_id),
        defaults=configured_image_defaults(parameters),
    )


def responses_image_options_error(config: ModelConfig, options: ImageRequestOptions) -> str:
    if not isinstance(config.extra_body.get("tools", []), list):
        return "extra_body.tools 必须为工具数组"
    effective = options.apply(_image_tool_options(config))
    if effective.get("output_format") == "gif":
        return "此接口不支持动态 GIF"
    if options.frame_count is not None:
        return "--frames 仅适用于 GIF"
    capabilities = responses_image_capabilities(config)
    return declared_options_error(config, options, effective, capabilities, native_static=capabilities.auto_size)


async def generate_responses_images(
    config: ModelConfig,
    prompt: str,
    *,
    options: ImageRequestOptions,
    session_affinity: str = "",
    images: list[BinaryImage] | None = None,
    history: Sequence[ModelMessage] = (),
) -> GeneratedImages:
    from .model import open_model, user_prompt

    if images and "vision" not in config.capabilities:
        raise ProviderError("未声明 vision 能力，不能使用参考图")
    if error := responses_image_options_error(config, options):
        raise ProviderError(error)
    body = config.extra_body.copy()
    native_tools = [tool for tool in body.pop("tools", []) if not _is_image_tool(tool)]
    for key in _legacy_image_options(body).keys() | ANIMATION_FIELDS | {"model", "input", "stream"}:
        body.pop(key, None)

    image_options = options.apply(_image_tool_options(config))
    params = ModelRequestParameters()
    size = image_options.get("size")
    if (size and size not in _NATIVE_IMAGE_SIZES) or {"complexity", "input_image_mask"} & image_options.keys():
        # Pydantic AI 的图片工具只接受四种尺寸，还不能表达复杂度和蒙版。
        native_tools.append({"type": _IMAGE_TOOL, **image_options})
    else:
        params = ModelRequestParameters(native_tools=[_native_image_tool(image_options)])
    body["tools"] = native_tools
    # 通用工具选择只能指定函数工具名，这里使用 OpenAI 的原生工具选择格式。
    body["tool_choice"] = {"type": _IMAGE_TOOL}
    config = config.model_copy(update={"extra_body": body})
    async with open_model(config, session_affinity=session_affinity, drawing=True) as model:
        messages = [*history, ModelRequest([UserPromptPart(user_prompt(prompt, images))])]
        try:
            response = await model.request(messages, None, params)
        except Base64Error as error:
            raise ImageResponseError(_INVALID_IMAGE, None) from error
    result = responses_images(response)
    if not result.images:
        raise ImageResponseError(f"模型 {config.name} 没有生成图片", result.usage)
    return result
