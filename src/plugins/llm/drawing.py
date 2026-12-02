"""绘图接口入口，支持独立 Images 生成和编辑，以及 Responses 内置生图。"""

from __future__ import annotations

import base64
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
from .model_support import USER_AGENT, ImageResponseError, ProviderError, http_error_message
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
    from pydantic_ai.messages import BinaryImage, ModelMessage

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

    async def _request_images(
        self, prompt: str, parameters: dict[str, Any], *, files: list[tuple[str, bytes, str]] | None = None
    ) -> GeneratedImages:
        import httpx2
        from openai import APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError, AsyncOpenAI
        from pydantic_ai.models import check_allow_model_requests
        from pydantic_ai.usage import RequestUsage

        check_allow_model_requests()
        operation = "图片编辑" if files else "图片生成"

        async def prepare_request(request: httpx2.Request) -> None:
            # 只使用本模型配置的认证和会话标识。
            for name in ("OpenAI-Organization", "OpenAI-Project"):
                request.headers.pop(name, None)
            if self.config.api_key:
                request.headers["Authorization"] = f"Bearer {self.config.api_key}"
            else:
                request.headers.pop("Authorization", None)
            request.headers["User-Agent"] = USER_AGENT
            if self.session_affinity:
                request.headers["X-Session-Affinity"] = self.session_affinity
            else:
                request.headers.pop("X-Session-Affinity", None)

        try:
            async with httpx2.AsyncClient(
                proxy=self.config.proxy, event_hooks={"request": [prepare_request]}
            ) as client:
                sdk = AsyncOpenAI(
                    api_key=self.config.api_key or "unused",
                    base_url=self.config.base_url.rstrip("/"),
                    http_client=client,
                    max_retries=0,
                    timeout=self.config.timeout,
                    _strict_response_validation=True,
                )
                if files:
                    response = await sdk.images.edit(
                        image=files, model=self.config.model, prompt=prompt, extra_body=parameters
                    )
                else:
                    if self.config.model in _LEGACY_GENERATION_MODELS:
                        parameters = {"response_format": "b64_json", **parameters}
                    response = await sdk.images.generate(model=self.config.model, prompt=prompt, extra_body=parameters)
        except (APITimeoutError, httpx2.TimeoutException) as error:
            raise ProviderError(f"{operation}请求超时，请稍后重试") from error
        except APIStatusError as error:
            raise ProviderError(http_error_message(error.status_code, error.body)) from error
        except (APIResponseValidationError, ValueError) as error:
            raise ImageResponseError(f"{operation}返回的数据无效或格式不受支持", None) from error
        except (APIConnectionError, httpx2.HTTPError) as error:
            raise ProviderError(f"无法连接{operation}服务") from error

        usage = None
        if response.usage is not None:
            usage = RequestUsage(input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens)
        if not response.data:
            raise ImageResponseError("图片接口没有返回图片数据", usage)
        images = []
        for image in response.data:
            if not image.b64_json:
                raise ImageResponseError("图片接口没有返回图片数据", usage)
            try:
                images.append(image_from_bytes(base64.b64decode(image.b64_json, validate=True)))
            except ValueError as error:
                raise ImageResponseError("生成图片的数据无效或格式不受支持", usage) from error
        return GeneratedImages(images=images, usage=usage)
