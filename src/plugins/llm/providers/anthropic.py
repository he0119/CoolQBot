"""通过 Pydantic AI 调用 Anthropic Messages 接口。"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from anthropic import AsyncAnthropic, omit
from anthropic.types.beta import BetaMessage, BetaUsage
from pydantic_ai.messages import BinaryContent, ModelRequest, UserPromptPart
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider as PydanticAnthropicProvider

from ..schemas import ForceTool, Message
from .base import Provider, _initial_system_parts

if TYPE_CHECKING:
    import httpx2
    from anthropic import APIRequest, AsyncAPIResponse, AsyncCallNext
    from pydantic_ai.messages import ModelMessage, ModelRequestPart
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RequestUsage

    from ..schemas import ToolChoice, ToolParam, Usage

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096


def _images_first(part: ModelRequestPart) -> ModelRequestPart:
    if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
        if all(
            isinstance(item, str) or (isinstance(item, BinaryContent) and item.media_type.startswith("image/"))
            for item in part.content
        ):
            return replace(part, content=sorted(part.content, key=lambda item: isinstance(item, str)))
    return part


class AnthropicProvider(Provider):
    """Anthropic Messages 客户端。"""

    @staticmethod
    def _disabled_tool_choice() -> dict[str, str]:
        return {"type": "none"}

    def create_model(self, client: httpx2.AsyncClient) -> AnthropicModel:
        sdk = AsyncAnthropic(
            api_key=self.config.api_key,
            base_url=self.config.base_url.rstrip("/"),
            http_client=client,
            max_retries=0,
            default_headers={"anthropic-version": ANTHROPIC_VERSION},
            middleware=[self._gateway_compatibility],
        )
        return AnthropicModel(self.config.model, provider=PydanticAnthropicProvider(anthropic_client=sdk))

    async def _gateway_compatibility(self, request: APIRequest, call_next: AsyncCallNext) -> AsyncAPIResponse[object]:
        # 兼容现有网关的 x-api-key 鉴权，移除 SDK 默认生成的 Bearer 请求头。
        headers = {**request.headers, "Authorization": omit, "x-api-key": self.config.api_key}
        response = await call_next(request.copy(headers=headers))
        if response.status_code == 200 and not request.stream:
            # 一些网关省略用量。SDK 会复用已解析的消息，补零后仍由框架转换。
            message = await response.parse()
            if isinstance(message, BetaMessage) and getattr(message, "usage", None) is None:
                message.usage = BetaUsage(input_tokens=0, output_tokens=0)
        return response

    def settings(self, tools: list[ToolParam] | None, tool_choice: ToolChoice) -> ModelSettings:
        settings = super().settings(tools, tool_choice)
        settings["max_tokens"] = self.config.max_tokens or DEFAULT_MAX_TOKENS
        extra_body = self.config.extra_body
        if tools or extra_body.get("tools"):
            # 框架允许 extra_body 覆盖同名请求字段，显式工具选择也在这一层设置。
            if tool_choice == "none":
                settings["extra_body"] = {**extra_body, "tool_choice": self._disabled_tool_choice()}
            elif isinstance(tool_choice, ForceTool):
                settings["extra_body"] = {**extra_body, "tool_choice": {"type": "tool", "name": tool_choice.name}}
        return settings

    def request_messages(self, messages: list[Message]) -> list[ModelMessage]:
        # 固定顶层系统提示词和用户图片块的顺序，使转发给网关的提示词保持一致。
        prompt = "\n".join(message.content for message in messages if message.role == "system" and message.content)
        conversation = [message for message in messages if message.role != "system"]
        if prompt:
            conversation.insert(0, Message(role="system", content=prompt))
        return self._order_image_parts(super().request_messages(conversation))

    @staticmethod
    def _order_image_parts(messages: list[ModelMessage]) -> list[ModelMessage]:
        return [
            replace(message, parts=[_images_first(part) for part in message.parts])
            if isinstance(message, ModelRequest)
            else message
            for message in messages
        ]

    def _shape_agent_request(
        self, messages: list[ModelMessage], params: ModelRequestParameters
    ) -> tuple[list[ModelMessage], ModelRequestParameters]:
        # 框架默认用两个换行连接开场提示，旧接口用一个。
        if messages and isinstance(first := messages[0], ModelRequest) and (prompts := _initial_system_parts(first)):
            prompt = "\n".join(part.content for part in prompts if part.content)
            parts = [replace(prompts[0], content=prompt)] if prompt else []
            messages = [replace(first, parts=[*parts, *first.parts[len(prompts) :]]), *messages[1:]]
        return self._order_image_parts(messages), params

    def response_usage(self, usage: RequestUsage) -> Usage:
        result = super().response_usage(usage)
        # 框架的输入用量包含缓存；项目按 Anthropic 原接口口径单独计入缓存。
        result.input_tokens = max(0, result.input_tokens - result.cache_read_tokens - result.cache_write_tokens)
        return result
