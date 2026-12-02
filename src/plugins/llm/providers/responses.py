"""OpenAI Responses 对话与原生绘图。"""

from __future__ import annotations

import base64
import binascii
import copy
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from openai import AsyncOpenAI
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText
from openai.types.responses.response_output_item import ImageGenerationCall
from pydantic_ai.messages import FilePart, InstructionPart, ModelRequest, ToolCallPart, UserPromptPart
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider

from ..schemas import Completion, ForceTool, ImageContent, Message, Usage
from ._common import ImageResponseError, ProviderError
from .base import Provider, _initial_system_parts, model_messages, wrap_event_stream
from .image_options import (
    ANIMATION_FIELDS,
    GeneratedImages,
    ImageCapabilities,
    ImageRequestOptions,
    configured_image_defaults,
    declared_options_error,
)
from .openai_image_limits import supports_official_image_edits, uses_official_image_api

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import httpx2
    from openai.types.responses import EasyInputMessageParam, Response
    from pydantic_ai import RunContext
    from pydantic_ai.messages import ModelMessage, ModelResponse
    from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
    from pydantic_ai.models.openai import OpenAIResponsesModelSettings
    from pydantic_ai.settings import ModelSettings

    from ..config import ModelConfig
    from ..schemas import ToolChoice, ToolParam


_IMAGE_TOOL_TYPE = "image_generation"
_LEGACY_IMAGE_FIELDS = frozenset(
    {
        "action",
        "background",
        "complexity",
        "input_fidelity",
        "input_image_mask",
        "moderation",
        "output_compression",
        "output_format",
        "partial_images",
        "quality",
        "size",
    }
)
_NATIVE_IMAGE_FIELDS = _LEGACY_IMAGE_FIELDS | {"model"}


def _is_image_tool(tool: object) -> bool:
    return isinstance(tool, dict) and tool.get("type") == _IMAGE_TOOL_TYPE


def _legacy_image_options(body: dict[str, Any]) -> dict[str, Any]:
    # Responses 顶层的 background 是后台执行开关，旧配置用字符串表示图片背景。
    return {
        key: value
        for key, value in body.items()
        if key in _LEGACY_IMAGE_FIELDS and (key != "background" or isinstance(value, str))
    }


def _image_tool_options(model: ModelConfig) -> dict[str, Any]:
    """读取图片工具参数，并兼容优先级更高的旧顶层图片参数。"""
    body = model.extra_body
    options: dict[str, Any] = {}
    tools = body.get("tools", [])
    if isinstance(tools, list):
        for tool in tools:
            if _is_image_tool(tool):
                options.update({key: value for key, value in tool.items() if key in _NATIVE_IMAGE_FIELDS})
    options.update(_legacy_image_options(body))
    return options


def prepare_responses_chat_model(model: ModelConfig) -> ModelConfig:
    """从一次普通对话的配置副本中移除原生绘图设置。"""
    model = model.model_copy(deep=True)
    body = model.extra_body
    for key in _legacy_image_options(body).keys() | ANIMATION_FIELDS:
        body.pop(key, None)

    native_tools = body.get("tools")
    only_image_tools = False
    if isinstance(native_tools, list) and native_tools:
        remaining = [tool for tool in native_tools if not _is_image_tool(tool)]
        body["tools"] = remaining
        only_image_tools = not remaining

    choice = body.get("tool_choice")
    if _is_image_tool(choice) or (choice == "required" and only_image_tools):
        body.pop("tool_choice")
    elif isinstance(choice, dict) and choice.get("type") == "allowed_tools":
        allowed = choice.get("tools")
        if isinstance(allowed, list):
            remaining = [tool for tool in allowed if not _is_image_tool(tool)]
            if remaining:
                choice["tools"] = remaining
            else:
                body.pop("tool_choice")
    return model


@dataclass
class ResponsesCompletion(Completion):
    usage_reported: bool = False


def _reported_usage(response: Response) -> Usage | None:
    usage = response.usage
    if usage is None or not {"input_tokens", "output_tokens"} & usage.model_fields_set:
        return None
    return Usage(
        input_tokens=usage.input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        cache_read_tokens=usage.input_tokens_details.cached_tokens or 0 if usage.input_tokens_details else 0,
        reasoning_tokens=usage.output_tokens_details.reasoning_tokens or 0 if usage.output_tokens_details else 0,
    )


def _decode_image(result: str, usage: Usage | None) -> ImageContent:
    try:
        return ImageContent.from_bytes(base64.b64decode(result, validate=True))
    except (binascii.Error, TypeError, ValueError) as error:
        raise ImageResponseError("生成图片的数据无效或格式不受支持", usage) from error


@dataclass
class _StreamSnapshot:
    model: _ResponsesModel
    response: Response | None = None


_stream_snapshot: ContextVar[_StreamSnapshot | None] = ContextVar("responses_stream_snapshot", default=None)


class _ResponsesModel(OpenAIResponsesModel):
    """记录结束事件，补足网关回包中省略的可选字段。"""

    @property
    def terminal_response(self) -> Response | None:
        snapshot = _stream_snapshot.get()
        if snapshot is not None and snapshot.model is self:
            return snapshot.response
        return None

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        # 快照随流请求创建和释放，同一个模型可以同时读取多个流。
        token = _stream_snapshot.set(_StreamSnapshot(model=self))
        try:
            async with super().request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as stream:
                yield stream
        finally:
            _stream_snapshot.reset(token)

    async def _map_user_prompt(self, part: UserPromptPart) -> EasyInputMessageParam:
        if isinstance(part.content, str):
            part = replace(part, content=[part.content] if part.content else [])
        item = await super()._map_user_prompt(part)
        item["type"] = "message"
        return item

    def _process_provider_details(self, response: Response) -> dict[str, Any]:
        snapshot = _stream_snapshot.get()
        if snapshot is not None and snapshot.model is self:
            snapshot.response = response
        return {
            "usage_reported": _reported_usage(response) is not None,
            "streamed_images": getattr(response, "coolqbot_streamed_images", []),
        }

    def _process_response(
        self,
        response: Response,
        model_settings: OpenAIResponsesModelSettings,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        if response.status in ("failed", "cancelled"):
            raise ProviderError(response.error.message if response.error else "响应生成失败或已取消")
        response.output = response.output or []
        if response.status == "incomplete" and any(
            isinstance(item, ResponseFunctionToolCall) for item in response.output
        ):
            raise ProviderError("工具调用尚未完成，请增加 max_tokens 或重试")
        for item in response.output:
            if isinstance(item, ResponseOutputMessage):
                for part in item.content:
                    if isinstance(part, ResponseOutputText) and part.annotations is None:
                        part.annotations = []
            elif isinstance(item, ImageGenerationCall) and item.result:
                _decode_image(item.result, _reported_usage(response))
        result = super()._process_response(response, model_settings, model_request_parameters)
        records = [
            item.model_dump(exclude_unset=True, warnings=False)
            for item in response.output
            if isinstance(item, ImageGenerationCall) and item.result and item.id
        ]
        if records:
            result.provider_details = {**(result.provider_details or {}), "image_records": records}
        return result


class ResponsesProvider(Provider):
    """使用框架维护对话元数据并读取 Responses 的绘图结果。"""

    def create_model(self, client: httpx2.AsyncClient) -> Model:
        sdk = AsyncOpenAI(
            base_url=self.config.base_url,
            api_key=self.config.api_key or "unused",
            max_retries=0,
            http_client=client,
        )
        return _ResponsesModel(
            self.config.model,
            provider=OpenAIProvider(openai_client=sdk),
            profile=OpenAIModelProfile(
                openai_supports_encrypted_reasoning_content=True,
                openai_supports_phase=True,
            ),
        )

    def request_messages(self, messages: list[Message]) -> list[ModelMessage]:
        instructions = "\n".join(
            message.content for message in messages if message.role == "system" and message.content
        )
        history = model_messages([message for message in messages if message.role != "system"])
        if instructions:
            if history and isinstance(history[-1], ModelRequest):
                history[-1] = replace(history[-1], instructions=instructions)
            else:
                history.append(ModelRequest([], instructions=instructions))
        return history

    def _shape_agent_request(
        self, messages: list[ModelMessage], params: ModelRequestParameters
    ) -> tuple[list[ModelMessage], ModelRequestParameters]:
        if not messages or not isinstance(first := messages[0], ModelRequest):
            return messages, params
        prompts = _initial_system_parts(first)
        if not prompts:
            return messages, params
        # Responses 兼容网关从顶层 instructions 读取开场提示，历史本身仍保留原来的消息。
        messages = [replace(first, parts=first.parts[len(prompts) :]), *messages[1:]]
        if instructions := "\n".join(part.content for part in prompts if part.content):
            params = replace(
                params, instruction_parts=[InstructionPart(instructions), *(params.instruction_parts or [])]
            )
        return messages, params

    def settings(self, tools: list[ToolParam] | None, tool_choice: ToolChoice) -> OpenAIResponsesModelSettings:
        settings = cast("OpenAIResponsesModelSettings", super().settings(tools, tool_choice))
        settings["openai_store"] = False
        settings["openai_send_reasoning_ids"] = True
        body = dict(self.config.extra_body)
        body.setdefault("include", ["reasoning.encrypted_content"])
        body.setdefault("stream", bool(self.config.stream))
        native_tools = body.pop("tools", [])
        if not isinstance(native_tools, list):
            raise ProviderError("Responses extra_body.tools 必须为工具数组")
        if native_tools:
            # extra_body 可以配置尚未加入框架的原生工具，合并时保留本地工具。
            body["tools"] = [
                *(
                    {
                        "type": "function",
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                        "strict": False,
                    }
                    for tool in tools or []
                ),
                *native_tools,
            ]
        if (tools or native_tools) and tool_choice == "none":
            body["tool_choice"] = "none"
        elif tools and isinstance(tool_choice, ForceTool):
            body["tool_choice"] = {"type": "function", "name": tool_choice.name}
        settings["extra_body"] = body
        return settings

    async def inspect_response(self, response: httpx2.Response) -> None:
        await super().inspect_response(response)
        if not self.config.stream:
            return
        sequence = 0
        image_items: dict[str | int, dict[str, Any]] = {}

        def normalize(event: str, data: dict[str, Any]) -> None:
            nonlocal sequence
            kind = data.get("type") or event
            data["type"] = kind
            data.setdefault("sequence_number", sequence)
            sequence += 1
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "image_generation_call" and item.get("result"):
                image_items[item.get("id") or data.get("output_index", sequence)] = item
                # 结束事件才会提供绘图用量。先收集图片结果，再统一校验。
                data["item"] = {**item, "result": None}
            if isinstance(snapshot := data.get("response"), dict):
                status = kind.removeprefix("response.")
                snapshot.setdefault("status", "in_progress" if status == "created" else status)
                if snapshot.get("output") is None:
                    snapshot["output"] = []
                if status == "completed" and not snapshot["output"] and image_items:
                    snapshot["coolqbot_streamed_images"] = list(image_items.values())

        wrap_event_stream(response, normalize)

    def finalize_stream(
        self, model: Model, response: ModelResponse, settings: ModelSettings, params: ModelRequestParameters
    ) -> ModelResponse:
        assert isinstance(model, _ResponsesModel)
        snapshot = model.terminal_response
        if snapshot is None:
            raise ProviderError("流式响应中断，未收到结束事件，请重试")
        if snapshot.status in ("failed", "cancelled"):
            raise ProviderError("响应生成失败或已取消")
        if snapshot.output:
            # 完整快照包含加密推理、拒绝说明、消息阶段与绘图记录。
            return model._process_response(snapshot, cast("OpenAIResponsesModelSettings", settings), params)
        if snapshot.status == "incomplete" and any(isinstance(part, ToolCallPart) for part in response.parts):
            raise ProviderError("工具调用尚未完成，请增加 max_tokens 或重试")
        return response

    def completion(self, response: ModelResponse) -> ResponsesCompletion:
        reply = super().completion(response)
        details = response.provider_details or {}
        records = details.get("image_records", [])
        streamed_images = details.get("streamed_images", [])
        usage_reported = bool(details.get("usage_reported"))
        image_usage = reply.usage if usage_reported else None
        images = [_decode_image(item["result"], image_usage) for item in streamed_images]
        for part in response.parts:
            if isinstance(part, FilePart) and part.content.media_type.startswith("image/"):
                try:
                    images.append(ImageContent.from_bytes(part.content.data))
                except ValueError as error:
                    raise ImageResponseError("生成图片的数据无效或格式不受支持", image_usage) from error
        reply.message.provider_data["responses_output"] = copy.deepcopy(
            [*records, *(item for item in streamed_images if item.get("id"))]
        )
        return ResponsesCompletion(
            message=reply.message,
            usage=reply.usage,
            model=reply.model,
            finish_reason=reply.finish_reason,
            images=images,
            usage_reported=usage_reported,
        )

    def image_capabilities(self) -> ImageCapabilities:
        return self._image_capabilities(_image_tool_options(self.config))

    def _image_capabilities(self, parameters: dict[str, Any]) -> ImageCapabilities:
        model_id = parameters.get("model")
        model_id = model_id if isinstance(model_id, str) else ""
        return ImageCapabilities(
            references="vision" in self.config.capabilities,
            continuation=True,
            gif=False,
            explicit_frames=False,
            auto_size=supports_official_image_edits(self.config.base_url, model_id),
            official_geometry=uses_official_image_api(self.config.base_url, model_id),
            defaults=configured_image_defaults(parameters),
        )

    def image_options_error(self, options: ImageRequestOptions) -> str:
        return self._image_options_error(options, _image_tool_options(self.config))

    def _image_options_error(self, options: ImageRequestOptions, parameters: dict[str, Any]) -> str:
        if not isinstance(self.config.extra_body.get("tools", []), list):
            return "extra_body.tools 必须为工具数组"
        effective = options.apply(parameters)
        if effective.get("output_format") == "gif":
            return "此接口不支持动态 GIF"
        if options.frame_count is not None:
            return "--frames 仅适用于 GIF"
        capabilities = self._image_capabilities(parameters)
        return declared_options_error(
            self.config, options, effective, capabilities, native_static=capabilities.auto_size
        )

    async def generate_images(
        self,
        prompt: str,
        *,
        options: ImageRequestOptions,
        images: list[ImageContent] | None = None,
        history: Sequence[Message] = (),
    ) -> GeneratedImages:
        if images and "vision" not in self.config.capabilities:
            raise ProviderError("未声明 vision 能力，不能使用参考图")
        parameters = _image_tool_options(self.config)
        if error := self._image_options_error(options, parameters):
            raise ProviderError(error)
        body = copy.deepcopy(self.config.extra_body)
        native_tools = body.pop("tools", [])
        for key in _legacy_image_options(body).keys() | ANIMATION_FIELDS | {"model", "input", "stream"}:
            body.pop(key, None)
        body["tools"] = [
            *(tool for tool in native_tools if not _is_image_tool(tool)),
            {"type": _IMAGE_TOOL_TYPE, **options.apply(parameters)},
        ]
        body["tool_choice"] = {"type": _IMAGE_TOOL_TYPE}
        model = self.config.model_copy(update={"extra_body": body})
        if history:
            # 兼容把上一轮图片结果随请求一并回传的续画接口。
            body["input"] = [
                item for message in (*history, Message.user(prompt, images)) for item in _draw_items(message)
            ]
            model = self.config.model_copy(update={"extra_body": body})
        completion = await ResponsesProvider(model, session_affinity=self.session_affinity).chat(
            [Message.user(prompt, images)]
        )
        usage = completion.usage if isinstance(completion, ResponsesCompletion) and completion.usage_reported else None
        if not completion.images:
            raise ImageResponseError(f"模型 {model.name} 没有生成图片", usage)
        reusable = completion.message.provider_data.get("responses_output", [])
        continuation = Message.assistant(provider_data={"responses_output": reusable}) if reusable else None
        return GeneratedImages(images=completion.images, usage=usage, continuation=continuation)


def _draw_items(message: Message) -> list[dict[str, Any]]:
    if message.role == "assistant":
        return message.provider_data.get("responses_output", [])
    content = [{"type": "input_text", "text": message.content}] if message.content else []
    content.extend({"type": "input_image", "image_url": image.to_data_uri()} for image in message.images)
    return [{"type": "message", "role": "user", "content": content}]
