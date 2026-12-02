"""绘图接口入口，支持独立 Images 生成和编辑，以及 Responses 内置生图。"""

from __future__ import annotations

import base64
import binascii
from typing import TYPE_CHECKING, Any

from .config import IMAGE_GENERATION_PROVIDERS, ModelCapability, ProviderName
from .drawing_options import (
    ANIMATION_FIELDS,
    FRAME_COUNT_ERROR,
    GeneratedImages,
    ImageCapabilities,
    ImageRequestOptions,
    configured_image_defaults,
    declared_options_error,
)
from .model_support import USER_AGENT, ImageResponseError, ProviderError, decode_json_response, raise_for_error
from .openai_image_limits import (
    is_official_endpoint,
    supports_official_gif,
    supports_official_image_edits,
    uses_official_image_api,
)
from .schemas import image_from_bytes

if TYPE_CHECKING:
    from collections.abc import Sequence

    import httpx2
    from pydantic_ai import ImageGenerationResult
    from pydantic_ai.images.openai import OpenAIImageGenerationSettings
    from pydantic_ai.messages import BinaryImage, ModelMessage
    from pydantic_ai.usage import RequestUsage

    from .config import ModelConfig

__all__ = [
    "GeneratedImages",
    "ImageCapabilities",
    "ImageRequestOptions",
    "ImageResponseError",
    "ImagesClient",
    "generate_images",
    "get_image_capabilities",
    "image_options_error",
]


_EDIT_INPUTS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
_LEGACY_GENERATION_MODELS = frozenset({"dall-e-2", "dall-e-3"})
_EDIT_FIELDS = frozenset(
    {
        "background",
        "complexity",
        "frame_count",
        "frame_duration_ms",
        "input_fidelity",
        "moderation",
        "n",
        "output_compression",
        "output_format",
        "quality",
        "safety_identifier",
        "size",
        "user",
    }
)


_NO_IMAGE_CAPABILITIES = ImageCapabilities(
    references=False,
    continuation=False,
    gif=False,
    explicit_frames=False,
    auto_size=False,
    official_geometry=False,
    defaults=ImageRequestOptions(),
)


def _image_model_error(model: ModelConfig) -> str:
    if model.provider not in IMAGE_GENERATION_PROVIDERS:
        return f"使用 {model.provider} 接口，暂不支持生图"
    if ModelCapability.IMAGE_GENERATION not in model.capabilities:
        return "未声明 image_generation 能力，不能生成图片"
    if not model.base_url:
        return "未配置 base_url，且未设置 LLM__BASE_URL"
    return ""


def get_image_capabilities(model: ModelConfig) -> ImageCapabilities:
    """查询所选模型的绘图能力和默认参数。"""
    if model.provider not in IMAGE_GENERATION_PROVIDERS or ModelCapability.IMAGE_GENERATION not in model.capabilities:
        return _NO_IMAGE_CAPABILITIES
    if model.provider == ProviderName.OPENAI_RESPONSES:
        from .responses_model import responses_image_capabilities

        return responses_image_capabilities(model)
    return ImagesClient(model).image_capabilities()


def image_options_error(model: ModelConfig, options: ImageRequestOptions) -> str:
    """检查本轮覆盖与模型默认值合并后的参数，返回可读的错误原因。"""
    if error := _image_model_error(model):
        return error
    if model.provider == ProviderName.OPENAI_RESPONSES:
        from .responses_model import responses_image_options_error

        return responses_image_options_error(model, options)
    return ImagesClient(model).image_options_error(options)


async def generate_images(
    model: ModelConfig,
    prompt: str,
    *,
    options: ImageRequestOptions = ImageRequestOptions(),
    session_affinity: str = "",
    images: list[BinaryImage] | None = None,
    history: Sequence[ModelMessage] = (),
) -> GeneratedImages:
    """使用所选模型的绘图接口完成一次生成或编辑。"""
    if error := _image_model_error(model):
        raise ProviderError(f"生图模型 {model.name} {error}")
    if model.provider == ProviderName.OPENAI_RESPONSES:
        from .responses_model import generate_responses_images

        return await generate_responses_images(
            model, prompt, options=options, session_affinity=session_affinity, images=images, history=history
        )
    return await ImagesClient(model, session_affinity=session_affinity).generate_images(
        prompt, options=options, images=images, history=history
    )


class ImagesClient:
    """OpenAI Image API 客户端。"""

    def __init__(self, config: ModelConfig, *, session_affinity: str = "") -> None:
        self.config = config
        self.session_affinity = session_affinity

    def build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        if self.session_affinity:
            headers["X-Session-Affinity"] = self.session_affinity
        return headers

    def image_capabilities(self) -> ImageCapabilities:
        model, body = self.config, self.config.extra_body
        references = supports_official_image_edits(model.base_url, model.model)
        native_gif = supports_official_gif(model.base_url, model.model)
        gif_declared = "gif" in model.image_output_formats or body.get("output_format") == "gif"
        gif = gif_declared and (native_gif or not is_official_endpoint(model.base_url))
        return ImageCapabilities(
            references=references,
            continuation=False,
            gif=gif,
            explicit_frames=gif and native_gif,
            auto_size=references,
            official_geometry=uses_official_image_api(model.base_url, model.model),
            defaults=configured_image_defaults(body, animated=gif),
        )

    def image_options_error(self, options: ImageRequestOptions) -> str:
        return self._options_error(options, options.apply(self.config.extra_body))

    def _options_error(self, options: ImageRequestOptions, effective: dict[str, Any]) -> str:
        capabilities = self.image_capabilities()
        animated = effective.get("output_format") == "gif"
        if animated and not capabilities.gif:
            if is_official_endpoint(self.config.base_url) and not supports_official_gif(
                self.config.base_url, self.config.model
            ):
                return "此官方 Images 模型不支持动态 GIF"
            return "未声明支持 gif 格式"
        if options.frame_count is not None:
            if not animated:
                return "--frames 仅适用于 GIF"
            if not capabilities.explicit_frames:
                return "指定 GIF 帧数仅支持官方 Images 直连"
        if error := declared_options_error(
            self.config, options, effective, capabilities, native_static=capabilities.references
        ):
            return error
        if animated and capabilities.explicit_frames:
            frames = effective.get("frame_count")
            if frames is not None and (type(frames) is not int or not 2 <= frames <= 16):
                return FRAME_COUNT_ERROR
            duration = effective.get("frame_duration_ms")
            if duration is not None and (type(duration) is not int or not 20 <= duration <= 2000):
                return "官方 GIF 每帧时长必须是 20 至 2000 毫秒的整数"
            if (
                effective.get("stream")
                or effective.get("partial_images")
                or effective.get("output_compression") is not None
            ):
                return "官方 GIF 不支持流式、部分图片或自定义压缩"
        return ""

    def _request_parameters(self, options: ImageRequestOptions) -> dict[str, Any]:
        parameters = options.apply(self.config.extra_body)
        if error := self._options_error(options, parameters):
            raise ProviderError(error)
        if parameters.get("output_format") != "gif":
            for key in ANIMATION_FIELDS:
                parameters.pop(key, None)
        return parameters

    async def generate_images(
        self,
        prompt: str,
        *,
        options: ImageRequestOptions,
        images: list[BinaryImage] | None = None,
        history: Sequence[ModelMessage] = (),
    ) -> GeneratedImages:
        if history:
            raise ProviderError("此生图模型不支持多轮续画，请回复具体图片改图")
        if images:
            return await self.edit(prompt, images, options=options)
        return await self.generate(prompt, options=options)

    async def generate(self, prompt: str, *, options: ImageRequestOptions = ImageRequestOptions()) -> GeneratedImages:
        """按提示词生成图片。"""
        payload = self._request_parameters(options)
        payload.pop("model", None)
        payload.pop("prompt", None)
        return await self._request_images(prompt, payload)

    async def edit(
        self, prompt: str, references: Sequence[BinaryImage], *, options: ImageRequestOptions = ImageRequestOptions()
    ) -> GeneratedImages:
        """以多部分表单上传本轮参考图及官方改图参数。"""
        if not self.image_capabilities().references:
            raise ProviderError("此生图模型仅支持生成，不能使用参考图")
        parameters = self._request_parameters(options)
        if not 1 <= len(references) <= 16:
            raise ProviderError("官方改图请求须包含 1 至 16 张参考图")
        files = []
        for index, reference in enumerate(references, 1):
            extension = _EDIT_INPUTS.get(reference.media_type)
            if not extension:
                raise ProviderError(f"第 {index} 张参考图格式不受支持；请使用 PNG、JPEG 或 WebP 静态图片")
            if len(reference.data) >= 50_000_000:
                raise ProviderError(f"第 {index} 张参考图须小于 50 MB")
            files.append((f"reference-{index}.{extension}", reference.data, reference.media_type))
        form = {key: value for key, value in parameters.items() if key in _EDIT_FIELDS and value is not None}
        return await self._request_images(prompt, form, files=files)

    def _native_settings(self, parameters: dict[str, Any]) -> OpenAIImageGenerationSettings:
        remaining = parameters.copy()
        settings: OpenAIImageGenerationSettings = {"extra_body": remaining}
        size = remaining.get("size")
        if isinstance(size, str):
            remaining.pop("size")
            if size and size != "auto" and uses_official_image_api(self.config.base_url, self.config.model):
                width, height = size.split("x", 1)
                settings["dimensions"] = (int(width), int(height))
            else:
                settings["openai_size"] = size
        if (output_format := remaining.get("output_format")) in ("png", "jpeg", "webp"):
            settings["openai_output_format"] = output_format
            remaining.pop("output_format")
        if (quality := remaining.get("quality")) in ("auto", "low", "medium", "high", "xhigh", "max"):
            settings["openai_quality"] = quality
            remaining.pop("quality")
        if type(compression := remaining.get("output_compression")) is int:
            settings["openai_output_compression"] = compression
            remaining.pop("output_compression")
        return settings

    async def _request_images(
        self, prompt: str, parameters: dict[str, Any], *, files: list[tuple[str, bytes, str]] | None = None
    ) -> GeneratedImages:
        import httpx2
        from openai import APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError, AsyncOpenAI
        from pydantic_ai import ImageGenerator
        from pydantic_ai.exceptions import (
            ModelAPIError,
            ModelConnectionError,
            ModelTimeoutError,
            UnexpectedModelBehavior,
        )
        from pydantic_ai.images.openai import OpenAIImageGenerationModel
        from pydantic_ai.models import check_allow_model_requests
        from pydantic_ai.providers.openai import OpenAIProvider

        check_allow_model_requests()
        # 框架不识别 GIF，不支持 DALL·E，并且改图的 multipart 文件名不可配置。
        native = (
            files is None
            and parameters.get("output_format") != "gif"
            and self.config.model not in _LEGACY_GENERATION_MODELS
            and bool(prompt.strip())
        )
        operation = "图片编辑" if files else "图片生成"
        headers = self.build_headers()
        if files:
            headers.pop("Content-Type")  # SDK 为改图表单设置 multipart 边界。

        async def prepare_request(request: httpx2.Request) -> None:
            for name in ("Authorization", "OpenAI-Organization", "OpenAI-Project", "X-Session-Affinity"):
                request.headers.pop(name, None)
            request.headers.update(headers)

        data: dict[str, Any] | None = None
        result: ImageGenerationResult | None = None

        async def inspect_response(response: httpx2.Response) -> None:
            nonlocal data
            await response.aread()
            # 保留框架结果中没有的用量报告状态，以及兼容网关的 HTTP 200 错误。
            data = self._read_response(response)

        hooks = {"request": [prepare_request], "response": [inspect_response] if native else []}
        try:
            async with httpx2.AsyncClient(proxy=self.config.proxy, event_hooks=hooks) as http_client:
                sdk = AsyncOpenAI(
                    # 密钥留空的网关仍可调用，实际请求不带占位密钥。
                    api_key=self.config.api_key or "api-key-not-set",
                    base_url=self.config.base_url.rstrip("/"),
                    http_client=http_client,
                    max_retries=0,
                    timeout=self.config.timeout,
                    # SDK 默认可能把缺少必填字段的响应交给框架，导致它读取不存在的属性。
                    _strict_response_validation=native,
                )
                if native:
                    generator = ImageGenerator(
                        OpenAIImageGenerationModel(self.config.model, provider=OpenAIProvider(openai_client=sdk))
                    )
                    result = await generator.generate(prompt, settings=self._native_settings(parameters))
                else:
                    images = sdk.images.with_raw_response
                    if files:
                        raw = await images.edit(
                            image=files, model=self.config.model, prompt=prompt, extra_body=parameters
                        )
                    else:
                        raw = await images.generate(model=self.config.model, prompt=prompt, extra_body=parameters)
                    data = self._read_response(raw.http_response)
        except APIStatusError as e:
            data = self._read_response(e.response)
        except (APITimeoutError, ModelTimeoutError, httpx2.TimeoutException) as e:
            raise ProviderError(f"{operation}请求超时，请稍后重试") from e
        except (APIConnectionError, ModelConnectionError, httpx2.HTTPError) as e:
            error = (e.__cause__ or e) if isinstance(e, ModelConnectionError) else e
            cause = error.__cause__
            if isinstance(cause, ProviderError):
                raise cause from None
            raise ProviderError(f"{operation}请求失败：{cause or error}") from e
        except (APIResponseValidationError, ModelAPIError, UnexpectedModelBehavior) as e:
            if data is None:
                raise ProviderError(f"{operation}请求失败") from e
            # 部分网关省略标准字段，服务也可能返回未预期的 GIF。只解析已收到的响应。

        assert data is not None
        if result is None:
            return self._parse_images(data)
        usage = self._parse_usage(data.get("usage"))
        try:
            output = [image_from_bytes(image.content.data) for image in result.images]
        except ValueError as e:
            raise ImageResponseError("生成图片的数据无效或格式不受支持", usage) from e
        return GeneratedImages(images=output, usage=usage)

    def _read_response(self, response: httpx2.Response) -> dict[str, Any]:
        data = decode_json_response(response)
        try:
            raise_for_error(data, response.status_code)
        except ProviderError as error:
            if (usage := self._parse_usage(data.get("usage"))) is not None:
                raise ImageResponseError(str(error), usage) from error
            raise
        return data

    def _parse_images(self, data: dict[str, Any]) -> GeneratedImages:
        usage = self._parse_usage(data.get("usage"))
        items = data.get("data")
        if not isinstance(items, list) or not items:
            raise ImageResponseError("图片接口没有返回图片数据", usage)
        images: list[BinaryImage] = []
        for item in items:
            encoded = item.get("b64_json") if isinstance(item, dict) else None
            if not encoded:
                raise ImageResponseError("图片接口没有返回 base64 数据", usage)
            try:
                raw = base64.b64decode(encoded, validate=True)
                images.append(image_from_bytes(raw))
            except (binascii.Error, TypeError, ValueError) as e:
                raise ImageResponseError("生成图片的数据无效或格式不受支持", usage) from e
        return GeneratedImages(images=images, usage=usage)

    @staticmethod
    def _parse_usage(raw: object) -> RequestUsage | None:
        if not isinstance(raw, dict) or not raw.keys() & {"input_tokens", "output_tokens"}:
            return None
        from pydantic_ai.usage import RequestUsage

        return RequestUsage(
            input_tokens=int(raw.get("input_tokens") or 0),
            output_tokens=int(raw.get("output_tokens") or 0),
        )
