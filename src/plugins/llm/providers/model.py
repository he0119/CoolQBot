"""根据机器人配置打开 Pydantic AI 原生模型。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from copy import copy
from typing import TYPE_CHECKING

import httpx2
from nonebot.log import logger
from pydantic_ai.messages import BinaryImage, ModelResponse, TextPart, ThinkingPart
from pydantic_ai.models.wrapper import WrapperModel

from ..config import ProviderName
from ..schemas import Completion
from .support import USER_AGENT, ProviderError, provider_errors

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pydantic_ai.messages import ModelMessage, UserContent
    from pydantic_ai.models import Model, ModelRequestParameters
    from pydantic_ai.settings import ModelSettings

    from ..config import ModelConfig


def user_prompt(content: str, images: list[BinaryImage] | None) -> str | list[UserContent]:
    if not images:
        return content
    parts: list[UserContent] = [content] if content else []
    parts.extend(images)
    return parts


def _request_defaults(config: ModelConfig, session_affinity: str) -> ModelSettings:
    headers = {"User-Agent": USER_AGENT}
    if session_affinity:
        headers["X-Session-Affinity"] = session_affinity
    settings: ModelSettings = {
        "extra_headers": headers,
        "extra_body": dict(config.extra_body),
        "timeout": config.timeout,
        "max_retries": 0,
    }
    if config.max_tokens is not None:
        settings["max_tokens"] = config.max_tokens
    if config.temperature is not None:
        settings["temperature"] = config.temperature
    return settings


def _disable_raw_tool_choice(settings: ModelSettings, protocol: ProviderName) -> None:
    """收尾请求的工具禁用优先于用户配置的原始请求参数。"""
    if settings.get("tool_choice") != "none" or not isinstance(body := settings.get("extra_body"), dict):
        return
    body = body.copy()
    if body.get("tools"):
        body["tool_choice"] = {"type": "none"} if protocol == ProviderName.ANTHROPIC_MESSAGES else "none"
    else:
        body.pop("tool_choice", None)
    settings["extra_body"] = body


def _check_response(response: ModelResponse, *, allow_suspended: bool, tools_allowed: bool) -> None:
    if response.finish_reason == "error":
        raise ProviderError("模型请求失败或已取消")
    if allow_suspended and response.state == "suspended":
        return
    if response.state != "complete":
        raise ProviderError("模型响应未完成，请重试")
    # 已禁止工具的收尾请求会在对话层丢弃意外的调用，保留正文和图片。
    if tools_allowed and response.tool_calls and response.finish_reason not in {"stop", "tool_call"}:
        raise ProviderError("工具调用尚未完成，请增加 max_tokens 或重试")


class _ConfiguredModel(WrapperModel):
    """保留机器人的请求配置、流式消费和错误提示。"""

    def __init__(self, model: Model, config: ModelConfig, session_affinity: str, *, allow_suspended: bool) -> None:
        super().__init__(model)
        self.config = config
        self.session_affinity = session_affinity
        self.defaults = _request_defaults(config, session_affinity)
        self._allow_suspended = allow_suspended

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        settings = self.defaults | (model_settings or {})
        stream = self.config.stream
        if self.config.provider == ProviderName.OPENAI_RESPONSES:
            from .responses import responses_settings

            settings = responses_settings(settings, model_request_parameters)
            # Agent 会用同一响应编号的新结果替换旧结果，继续时取完整内容。
            if messages and isinstance(previous := messages[-1], ModelResponse) and previous.state == "suspended":
                stream = False
        _disable_raw_tool_choice(settings, self.config.provider)
        with provider_errors(self.session_affinity):
            if stream:
                async with self.wrapped.request_stream(messages, settings, model_request_parameters) as response_stream:
                    async for _ in response_stream:
                        pass
                    response = response_stream.get()
            else:
                response = await self.wrapped.request(messages, settings, model_request_parameters)
        _check_response(
            response, allow_suspended=self._allow_suspended, tools_allowed=settings.get("tool_choice") != "none"
        )
        if response.provider_name == "deepseek" and not response.usage.cache_read_tokens:
            # 原生模型已读取 DeepSeek 的用量字段，合并到机器人显示的缓存计数。
            response.usage.cache_read_tokens = response.usage.details.get("prompt_cache_hit_tokens", 0)
        logger.debug(
            "LLM 请求完成（会话={}，配置模型={}，实际模型={}，结束原因={}，工具调用={}，I={}，O={}）",
            self.session_affinity[:8] or "-",
            self.config.name,
            response.model_name or "unknown",
            response.finish_reason,
            len(response.tool_calls),
            response.usage.input_tokens,
            response.usage.output_tokens,
        )
        return response


def _build_model(config: ModelConfig, client: httpx2.AsyncClient) -> Model:
    if config.provider == ProviderName.OPENAI_RESPONSES:
        from .responses import build_responses_model

        return build_responses_model(config, client)
    if config.provider == ProviderName.ANTHROPIC_MESSAGES:
        from anthropic import AsyncAnthropic
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        sdk = AsyncAnthropic(
            api_key=config.api_key or "unused", base_url=config.base_url, max_retries=0, http_client=client
        )
        return AnthropicModel(config.model, provider=AnthropicProvider(anthropic_client=sdk))
    if config.provider == ProviderName.OPENAI_CHAT_COMPLETIONS:
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.profiles.openai import OpenAIModelProfile

        if config.model.startswith("deepseek-"):
            from pydantic_ai.providers.deepseek import DeepSeekProvider

            provider = DeepSeekProvider(
                api_key=config.api_key or "unused", base_url=config.base_url, http_client=client
            )
        else:
            from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

            provider = OpenAICompatibleProvider(
                "openai-compatible", api_key=config.api_key, base_url=config.base_url, http_client=client
            )
        return OpenAIChatModel(
            config.model,
            provider=provider,
            profile=OpenAIModelProfile(openai_chat_streaming_requires_finish_reason=True),
        )
    raise ProviderError(f"{config.provider} 接口只能生图，不能对话")


@asynccontextmanager
async def open_model(config: ModelConfig, *, session_affinity: str = "", drawing: bool = False) -> AsyncIterator[Model]:
    """同一轮对话中的模型和工具请求共用一个客户端。"""
    if config.provider == ProviderName.OPENAI_RESPONSES and not drawing:
        from ..shared.drawing.responses import prepare_responses_chat_model

        config = prepare_responses_chat_model(config)

    async def prepare_http_request(request: httpx2.Request) -> None:
        request.headers.pop("openai-organization", None)
        request.headers.pop("openai-project", None)
        if not config.api_key:
            request.headers.pop("authorization", None)
        if not session_affinity:
            request.headers.pop("x-session-affinity", None)

    async with httpx2.AsyncClient(
        proxy=config.proxy, timeout=config.timeout, event_hooks={"request": [prepare_http_request]}
    ) as client:
        with provider_errors(session_affinity):
            model = _build_model(config, client)
        # 对话由 Agent 继续暂停的响应，直接绘图只消费完整响应。
        yield _ConfiguredModel(model, config, session_affinity, allow_suspended=not drawing)


def response_completion(response: ModelResponse) -> Completion:
    """从原生响应提取机器人要显示的文字、用量和图片。"""
    details = response.provider_details or {}
    text = "".join(part.content for part in response.parts if isinstance(part, TextPart))
    reasoning = "".join(part.content for part in response.parts if isinstance(part, ThinkingPart))
    usage = response.usage
    if response.provider_name == "anthropic":
        usage = copy(usage)
        usage.input_tokens = max(0, usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens)
    return Completion(
        content=text or str(details.get("refusal") or ""),
        reasoning=reasoning,
        usage=usage,
        model=response.model_name or "",
        images=[image for image in response.files if isinstance(image, BinaryImage)],
    )
