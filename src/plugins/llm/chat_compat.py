"""聊天兼容网关和 Anthropic Messages 的请求差异。"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from openai import omit
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.completion_usage import CompletionUsage
from pydantic_ai.exceptions import ModelEmptyResponseError
from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openai._model_response_streaming import ModelResponseStreamedResponse
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from .model_support import ProviderError, wrap_event_stream

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    import httpx2
    from anthropic import APIRequest, AsyncAPIResponse, AsyncCallNext
    from pydantic_ai import RunContext
    from pydantic_ai.messages import ModelMessage, ModelRequestPart
    from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
    from pydantic_ai.settings import ModelSettings

    from .config import ModelConfig

_CHAT_PROFILE = OpenAIModelProfile(
    supports_image_input=True,
    openai_system_prompt_role="system",
    openai_chat_supports_max_completion_tokens=False,
    # DeepSeek 等兼容服务把推理写入 reasoning_content，工具回合也用该字段回放。
    openai_chat_thinking_field="reasoning_content",
    openai_chat_send_back_thinking_parts="field",
    openai_chat_streaming_repeats_usage_totals=True,
)


class _CompatibleChatModel(OpenAIChatModel):
    """兼容省略响应元数据和空回复的网关。"""

    def _process_response(
        self,
        response: ChatCompletion | str,
        *,
        include_raw_annotations: bool = False,
        include_unmapped_response_data: bool = False,
    ) -> ModelResponse:
        if isinstance(response, ChatCompletion):
            if not response.choices:
                return ModelResponse(parts=[], model_name=response.model)

            # OpenAI 客户端允许省略这些字段，但框架随后会按标准接口校验。
            if "id" not in response.model_fields_set:
                response.id = ""
            if "model" not in response.model_fields_set:
                response.model = ""
            if "object" not in response.model_fields_set:
                response.object = "chat.completion"
            for index, choice in enumerate(response.choices):
                if "index" not in choice.model_fields_set:
                    choice.index = index
                if choice.message is None:
                    choice.message = ChatCompletionMessage(role="assistant")
                elif "role" not in choice.message.model_fields_set:
                    choice.message.role = "assistant"
            if isinstance(usage := response.usage, CompletionUsage):
                if "prompt_tokens" not in usage.model_fields_set:
                    usage.prompt_tokens = 0
                if "completion_tokens" not in usage.model_fields_set:
                    usage.completion_tokens = 0
                if "total_tokens" not in usage.model_fields_set:
                    usage.total_tokens = sum(
                        count for count in (usage.prompt_tokens, usage.completion_tokens) if isinstance(count, int)
                    )

        return super()._process_response(
            response,
            include_raw_annotations=include_raw_annotations,
            include_unmapped_response_data=include_unmapped_response_data,
        )

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        async with AsyncExitStack() as stack:
            try:
                stream = await stack.enter_async_context(
                    super().request_stream(messages, model_settings, model_request_parameters, run_context)
                )
            except ModelEmptyResponseError:
                stream = ModelResponseStreamedResponse(
                    model_request_parameters=model_request_parameters,
                    _model_response=ModelResponse(parts=[], model_name=""),
                )
            yield stream


def build_chat_model(config: ModelConfig, client: httpx2.AsyncClient) -> Model:
    provider = OpenAICompatibleProvider(
        "openai-compatible",
        base_url=config.base_url,
        api_key=config.api_key,
        http_client=client,
        profile=lambda _: _CHAT_PROFILE,
    )
    return _CompatibleChatModel(config.model, provider=provider)


def build_anthropic_model(config: ModelConfig, client: httpx2.AsyncClient) -> Model:
    from anthropic import AsyncAnthropic
    from anthropic import omit as anthropic_omit
    from anthropic.types.beta import BetaMessage, BetaUsage
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    async def gateway_compatibility(request: APIRequest, call_next: AsyncCallNext) -> AsyncAPIResponse[object]:
        # 网关要求 x-api-key，Anthropic 工具包默认使用 Bearer 请求头。
        headers = {**request.headers, "Authorization": anthropic_omit, "x-api-key": config.api_key}
        response = await call_next(request.copy(headers=headers))
        if response.status_code == 200 and not request.stream:
            # 工具包会复用这条已解析的消息，补零后仍由框架转换。
            message = await response.parse()
            if isinstance(message, BetaMessage) and getattr(message, "usage", None) is None:
                message.usage = BetaUsage(input_tokens=0, output_tokens=0)
        return response

    sdk = AsyncAnthropic(
        api_key=config.api_key,
        base_url=config.base_url.rstrip("/"),
        http_client=client,
        max_retries=0,
        default_headers={"anthropic-version": "2023-06-01"},
        middleware=[gateway_compatibility],
    )
    return AnthropicModel(config.model, provider=AnthropicProvider(anthropic_client=sdk))


def _apply_native_tool_choice(
    settings: ModelSettings, params: ModelRequestParameters, *, disabled_choice: str | dict[str, str]
) -> ModelSettings:
    choice = settings.get("tool_choice")
    extra_body = settings.get("extra_body")
    if choice in (None, "auto") or not isinstance(extra_body, dict):
        return settings

    # 工具包最后合并 extra_body，清掉配置中的同名值才能应用本次原生工具选择。
    body = extra_body.copy()
    body.pop("tool_choice", None)
    if choice in ("none", []) and body.get("tools") and not params.declared_tool_defs:
        # 框架没看到配置里的工具，不会生成禁止选择工具的参数。
        body["tool_choice"] = disabled_choice
    return {**settings, "extra_body": body}


def chat_settings(settings: ModelSettings, params: ModelRequestParameters) -> ModelSettings:
    if settings.get("tool_choice") in (None, "auto") and params.function_tools and params.allow_text_output:
        body = settings.get("extra_body", {})
        if isinstance(body, dict) and "tool_choice" not in body:
            # 一些网关只接受默认自动选择，显式的 auto 会被拒绝。
            return {**settings, "extra_body": {**body, "tool_choice": omit}}
    return _apply_native_tool_choice(settings, params, disabled_choice="none")


def anthropic_settings(settings: ModelSettings, params: ModelRequestParameters) -> ModelSettings:
    settings = {**settings, "max_tokens": settings.get("max_tokens") or 4096}
    return _apply_native_tool_choice(settings, params, disabled_choice={"type": "none"})


def _images_first(part: ModelRequestPart) -> ModelRequestPart:
    if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
        if all(
            isinstance(item, str) or (isinstance(item, BinaryContent) and item.media_type.startswith("image/"))
            for item in part.content
        ):
            return replace(part, content=sorted(part.content, key=lambda item: isinstance(item, str)))
    return part


def shape_anthropic_request(
    messages: list[ModelMessage], params: ModelRequestParameters
) -> tuple[list[ModelMessage], ModelRequestParameters]:
    from .model import initial_system_parts

    # 旧接口使用一个换行连接开场提示，并先发送二进制图片块。
    if messages and isinstance(first := messages[0], ModelRequest) and (prompts := initial_system_parts(first)):
        prompt = "\n".join(part.content for part in prompts if part.content)
        parts = [replace(prompts[0], content=prompt)] if prompt else []
        messages = [replace(first, parts=[*parts, *first.parts[len(prompts) :]]), *messages[1:]]
    return [
        replace(message, parts=[_images_first(part) for part in message.parts])
        if isinstance(message, ModelRequest)
        else message
        for message in messages
    ], params


def _normalize_chat_chunk(_event: str, data: dict[str, Any]) -> None:
    # 部分网关的最后一块只含用量。
    choices = data.setdefault("choices", [])
    if choices is not None and (not isinstance(choices, list) or any(not isinstance(item, dict) for item in choices)):
        raise ProviderError("流式响应的 choices 字段必须是对象列表")


def inspect_chat_stream(response: httpx2.Response) -> None:
    wrap_event_stream(response, _normalize_chat_chunk)


def normalize_chat_response(response: ModelResponse) -> ModelResponse:
    """保留无效工具参数和 DeepSeek 缓存用量的兼容行为。"""
    parts = list(response.parts)
    changed = False
    for index, part in enumerate(parts):
        if not isinstance(part, ToolCallPart) or not part.tool_name:
            continue
        try:
            part.args_as_dict(raise_if_invalid=True)
        except (ValueError, AssertionError, TypeError):
            # 无效参数交给工具按空对象处理。
            parts[index] = replace(part, args={})
            changed = True

    usage = response.usage
    if not usage.cache_read_tokens and (cache_read := usage.details.get("prompt_cache_hit_tokens", 0)):
        usage = copy(usage)
        usage.cache_read_tokens = cache_read
        changed = True
    return replace(response, parts=parts, usage=usage) if changed else response
