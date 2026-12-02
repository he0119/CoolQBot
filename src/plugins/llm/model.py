"""根据机器人配置打开原生模型，统一连接和网关请求选项。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from copy import copy
from typing import TYPE_CHECKING

import httpx2
from nonebot.log import logger
from pydantic_ai.messages import ModelRequest, SystemPromptPart, TextPart, ThinkingPart, ToolCallPart
from pydantic_ai.models.wrapper import WrapperModel

from .config import ProviderName
from .model_support import USER_AGENT, ProviderError, inspect_response, provider_errors
from .schemas import Completion

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from pydantic_ai.messages import BinaryImage, ModelMessage, ModelResponse, UserContent
    from pydantic_ai.models import Model, ModelRequestParameters
    from pydantic_ai.settings import ModelSettings

    from .config import ModelConfig


def user_prompt(content: str, images: list[BinaryImage] | None) -> str | list[UserContent]:
    if not images:
        return content
    parts: list[UserContent] = [content] if content else []
    parts.extend(images)
    return parts


def initial_system_parts(request: ModelRequest) -> list[SystemPromptPart]:
    """取出 Agent 保存的开场系统提示词。"""
    prompts: list[SystemPromptPart] = []
    for part in request.parts:
        if (
            not isinstance(part, SystemPromptPart)
            or part.scope != "conversation"
            or part.dynamic_ref is not None
            or part.context_id is not None
        ):
            break
        prompts.append(part)
    return prompts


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


def _validate_tool_calls(response: ModelResponse) -> None:
    for part in response.parts:
        if not isinstance(part, ToolCallPart) or not part.tool_name:
            continue
        try:
            part.args_as_dict(raise_if_invalid=True)
        except (ValueError, AssertionError, TypeError) as error:
            text = "工具参数包含无效 JSON" if isinstance(error, ValueError) else "工具参数必须是 JSON 对象"
            raise ProviderError(text) from error


class _ConfiguredModel(WrapperModel):
    """为原生模型应用机器人配置，读取完整的流式结果。"""

    def __init__(self, model: Model, config: ModelConfig, session_affinity: str) -> None:
        super().__init__(model)
        self.config = config
        self.session_affinity = session_affinity
        self.defaults = _request_defaults(config, session_affinity)

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        params = model_request_parameters
        settings = self.defaults | (model_settings or {})
        protocol = self.config.provider
        if protocol == ProviderName.OPENAI_RESPONSES:
            from .responses_model import responses_settings, shape_responses_request

            settings = responses_settings(settings, params)
            messages, params = shape_responses_request(messages, params)
        elif protocol == ProviderName.ANTHROPIC_MESSAGES:
            from .chat_compat import anthropic_settings, shape_anthropic_request

            settings = anthropic_settings(settings, params)
            messages, params = shape_anthropic_request(messages, params)
        else:
            from .chat_compat import chat_settings

            settings = chat_settings(settings, params)

        with provider_errors():
            if self.config.stream:
                async with self.wrapped.request_stream(messages, settings, params) as stream:
                    async for _ in stream:
                        pass
                    response = stream.get()
                    if protocol == ProviderName.OPENAI_RESPONSES:
                        from .responses_model import finalize_responses_stream

                        response = finalize_responses_stream(self.wrapped, response, settings, params)
            else:
                response = await self.wrapped.request(messages, settings, params)
            if protocol == ProviderName.OPENAI_CHAT_COMPLETIONS:
                from .chat_compat import normalize_chat_response

                response = normalize_chat_response(response)
            else:
                _validate_tool_calls(response)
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


@asynccontextmanager
async def open_model(config: ModelConfig, *, session_affinity: str = "", drawing: bool = False) -> AsyncIterator[Model]:
    """同一轮对话中的模型和工具请求共用一个客户端。"""
    build: Callable[[ModelConfig, httpx2.AsyncClient], Model]
    protocol = config.provider
    if protocol == ProviderName.OPENAI_RESPONSES:
        from .responses_model import build_responses_model, prepare_responses_chat_model

        build = build_responses_model
        if not drawing:
            config = prepare_responses_chat_model(config)
    elif protocol == ProviderName.ANTHROPIC_MESSAGES:
        from .chat_compat import build_anthropic_model

        build = build_anthropic_model
    elif protocol == ProviderName.OPENAI_CHAT_COMPLETIONS:
        from .chat_compat import build_chat_model

        build = build_chat_model
    else:
        raise ProviderError(f"{protocol} 接口只能生图，不能对话")

    async def prepare_http_request(request: httpx2.Request) -> None:
        request.headers.pop("openai-organization", None)
        request.headers.pop("openai-project", None)
        if not config.api_key:
            request.headers.pop("authorization", None)
        if not session_affinity:
            request.headers.pop("x-session-affinity", None)

    async def inspect_http_response(response: httpx2.Response) -> None:
        await inspect_response(response, config, session_affinity)
        if config.stream and protocol == ProviderName.OPENAI_RESPONSES:
            from .responses_model import inspect_responses_stream

            inspect_responses_stream(response)
        elif config.stream and protocol == ProviderName.OPENAI_CHAT_COMPLETIONS:
            from .chat_compat import inspect_chat_stream

            inspect_chat_stream(response)

    async with httpx2.AsyncClient(
        proxy=config.proxy,
        timeout=config.timeout,
        event_hooks={"request": [prepare_http_request], "response": [inspect_http_response]},
    ) as client:
        with provider_errors():
            model = build(config, client)
        yield _ConfiguredModel(model, config, session_affinity)


def response_completion(response: ModelResponse) -> Completion:
    """从原生响应提取机器人要显示的内容与计数。"""
    details = response.provider_details or {}
    text = "".join(part.content for part in response.parts if isinstance(part, TextPart))
    reasoning = "".join(part.content for part in response.parts if isinstance(part, ThinkingPart))
    usage = response.usage
    if response.provider_name == "anthropic":
        usage = copy(usage)
        usage.input_tokens = max(0, usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens)
    completion = Completion(
        content=text or str(details.get("refusal") or ""),
        reasoning=reasoning,
        usage=usage,
        model=response.model_name or "",
        finish_reason="tool_calls" if response.tool_calls else (response.finish_reason or ""),
    )
    if "usage_reported" in details and any(part.part_kind == "file" for part in response.parts):
        from .responses_model import responses_images

        completion.images = responses_images(response).images
    return completion
