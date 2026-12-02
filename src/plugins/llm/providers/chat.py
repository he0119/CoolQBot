"""通过 Pydantic AI 调用 OpenAI Chat Completions 兼容服务。"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any

from openai import omit
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.completion_usage import CompletionUsage
from pydantic_ai.exceptions import ModelEmptyResponseError
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openai._model_response_streaming import ModelResponseStreamedResponse
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from ..schemas import ForceTool
from .base import Provider, wrap_event_stream

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    import httpx2
    from pydantic_ai import RunContext
    from pydantic_ai.messages import ModelMessage, ToolCallPart
    from pydantic_ai.models import ModelRequestParameters, StreamedResponse
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RequestUsage

    from ..schemas import ToolChoice, ToolParam, Usage


_CHAT_PROFILE = OpenAIModelProfile(
    supports_image_input=True,
    openai_system_prompt_role="system",
    openai_chat_supports_max_completion_tokens=False,
    # 框架识别 reasoning_content 和 reasoning，回放时统一使用旧接口的字段。
    openai_chat_thinking_field="reasoning_content",
    openai_chat_send_back_thinking_parts="field",
    # 兼容网关可以多次返回截至当时的总用量，保留最后一次报告。
    openai_chat_streaming_repeats_usage_totals=True,
)


class _CompatibleChatModel(OpenAIChatModel):
    """兼容省略响应元数据的网关。"""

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

            # OpenAI 客户端把省略的字段留空，框架随后按标准接口校验。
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


class ChatProvider(Provider):
    """OpenAI Chat Completions 客户端。"""

    def create_model(self, client: httpx2.AsyncClient) -> OpenAIChatModel:
        provider = OpenAICompatibleProvider(
            "openai-compatible",
            base_url=self.config.base_url,
            api_key=self.config.api_key,
            http_client=client,
            # 网关可以自由命名模型，所有模型统一使用旧接口的消息与参数格式。
            profile=lambda _: _CHAT_PROFILE,
        )
        return _CompatibleChatModel(self.config.model, provider=provider)

    async def inspect_response(self, response: httpx2.Response) -> None:
        await super().inspect_response(response)
        if self.config.stream:
            wrap_event_stream(response, _normalize_chunk)

    def settings(self, tools: list[ToolParam] | None, tool_choice: ToolChoice) -> ModelSettings:
        settings = super().settings(tools, tool_choice)
        if tools:
            extra_body = self.config.extra_body.copy()
            # OpenAI 客户端最后合并 extra_body，因此本次明确指定的工具选择写在这里。
            if isinstance(tool_choice, ForceTool):
                extra_body["tool_choice"] = {"type": "function", "function": {"name": tool_choice.name}}
            elif tool_choice == "none":
                extra_body["tool_choice"] = "none"
            else:
                extra_body.setdefault("tool_choice", omit)
            settings["extra_body"] = extra_body
        return settings

    def response_usage(self, usage: RequestUsage) -> Usage:
        result = super().response_usage(usage)
        result.cache_read_tokens = result.cache_read_tokens or usage.details.get("prompt_cache_hit_tokens", 0)
        return result

    def tool_arguments(self, part: ToolCallPart) -> dict[str, Any]:
        try:
            return part.args_as_dict(raise_if_invalid=True)
        except (ValueError, AssertionError, TypeError):
            # 保留原接口的行为，模型给出无效参数时交给工具按空参数处理。
            part.args = {}
            return {}


def _normalize_chunk(event: str, data: dict[str, Any]) -> None:
    # 部分网关的最后一块只含用量。
    data.setdefault("choices", [])
