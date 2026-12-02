"""OpenAI Responses 网关兼容及绘图请求。"""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from openai import AsyncOpenAI
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText
from openai.types.responses.response_output_item import ImageGenerationCall
from pydantic_ai.messages import FilePart, InstructionPart, ModelRequest, ToolCallPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RequestUsage

from .drawing_options import (
    ANIMATION_FIELDS,
    GeneratedImages,
    ImageCapabilities,
    configured_image_defaults,
    declared_options_error,
)
from .model_support import ImageResponseError, ProviderError, wrap_event_stream
from .openai_image_limits import supports_official_image_edits, uses_official_image_api
from .schemas import image_from_bytes

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import httpx2
    from openai.types.responses import EasyInputMessageParam, Response, ResponseInputItemParam
    from pydantic_ai import RunContext
    from pydantic_ai.messages import BinaryImage, ModelMessage, ModelResponse
    from pydantic_ai.models import Model, StreamedResponse
    from pydantic_ai.models.openai import OpenAIResponsesModelSettings
    from pydantic_ai.models.openai._responses_model import _ResponsesMapMessagesContext
    from pydantic_ai.settings import ModelSettings

    from .config import ModelConfig
    from .drawing_options import ImageRequestOptions


_IMAGE_TOOL = "image_generation"
_IMAGE_RECORDS = "image_records"
_INVALID_IMAGE = "生成图片的数据无效或格式不受支持"
_INCOMPLETE_TOOL = "工具调用尚未完成，请增加 max_tokens 或重试"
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


def _is_image_tool(tool: object) -> bool:
    return isinstance(tool, dict) and tool.get("type") == _IMAGE_TOOL


def _legacy_image_options(body: dict[str, Any]) -> dict[str, Any]:
    # Responses 顶层的 background 是后台执行开关；旧配置用字符串表示图片背景。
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


def responses_settings(settings: ModelSettings, params: ModelRequestParameters) -> ModelSettings:
    result = cast("OpenAIResponsesModelSettings", settings.copy())
    result.setdefault("openai_store", False)
    result.setdefault("openai_send_reasoning_ids", True)
    extra_body = settings.get("extra_body")
    body = extra_body.copy() if isinstance(extra_body, dict) else {}
    native_tools = body.pop("tools", [])
    if not isinstance(native_tools, list):
        raise ProviderError("Responses extra_body.tools 必须为工具数组")
    if native_tools:
        # SDK 会用 extra_body.tools 覆盖工具列表。保留原有网关工具与本轮的本地工具。
        body["tools"] = [
            *(
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": tool.parameters_json_schema,
                    "strict": bool(tool.strict),
                }
                for tool in (*params.function_tools, *params.output_tools)
            ),
            *native_tools,
        ]
    if settings.get("tool_choice") == "none":
        if native_tools:
            body["tool_choice"] = "none"
        else:
            body.pop("tool_choice", None)
    result["extra_body"] = body
    return result


def shape_responses_request(
    messages: list[ModelMessage], params: ModelRequestParameters
) -> tuple[list[ModelMessage], ModelRequestParameters]:
    from .model import initial_system_parts

    if not messages or not isinstance(first := messages[0], ModelRequest):
        return messages, params
    if not (prompts := initial_system_parts(first)):
        return messages, params
    # 兼容网关从顶层 instructions 读取开场提示。只调整发出的请求。
    messages = [replace(first, parts=first.parts[len(prompts) :]), *messages[1:]]
    if instructions := "\n".join(part.content for part in prompts if part.content):
        params = replace(params, instruction_parts=[InstructionPart(instructions), *(params.instruction_parts or [])])
    return messages, params


def _usage_reported(response: Response) -> bool:
    return response.usage is not None and bool({"input_tokens", "output_tokens"} & response.usage.model_fields_set)


def _check_failed(response: Response) -> None:
    if response.status in ("failed", "cancelled"):
        raise ProviderError(response.error.message if response.error else "响应生成失败或已取消")


@dataclass
class _StreamSnapshot:
    model: _ResponsesModel
    response: Response | None = None
    image_items: dict[str | int, dict[str, Any]] = field(default_factory=dict)


_stream_snapshot: ContextVar[_StreamSnapshot | None] = ContextVar("responses_stream_snapshot", default=None)


class _ResponsesModel(OpenAIResponsesModel):
    """适配网关省略的字段及续画需要的原始图片记录。"""

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        # 每个并行请求单独保存结束事件，退出后立即释放。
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
        result = await super()._map_user_prompt(part)
        result["type"] = "message"
        return result

    def _map_model_response(
        self, message_index: int, message: ModelResponse, context: _ResponsesMapMessagesContext
    ) -> None:
        records = (message.provider_details or {}).get(_IMAGE_RECORDS)
        if not message.parts and records and (message.provider_url is None or self.accepts_server_state(message)):
            # 续画网关要求内联上一轮图片结果，原生模型只会发送服务端保存的图片编号。
            context.openai_messages.extend(cast("list[ResponseInputItemParam]", records))
        else:
            super()._map_model_response(message_index, message, context)

    def _process_provider_details(self, response: Response) -> dict[str, Any]:
        snapshot = _stream_snapshot.get()
        if snapshot is not None and snapshot.model is self:
            snapshot.response = response
        return {"usage_reported": _usage_reported(response)}

    def _process_response(
        self,
        response: Response,
        model_settings: OpenAIResponsesModelSettings,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        _check_failed(response)
        response.output = response.output or []
        if response.status == "incomplete" and any(
            isinstance(item, ResponseFunctionToolCall) for item in response.output
        ):
            raise ProviderError(_INCOMPLETE_TOOL)

        records = []
        for item in response.output:
            if isinstance(item, ResponseOutputMessage):
                for part in item.content:
                    if isinstance(part, ResponseOutputText) and part.annotations is None:
                        part.annotations = []
            elif isinstance(item, ImageGenerationCall) and item.result:
                try:
                    image_from_bytes(base64.b64decode(item.result, validate=True))
                except (TypeError, ValueError) as error:
                    usage = None
                    if response.usage is not None and _usage_reported(response):
                        usage = RequestUsage.extract(
                            {
                                "model": response.model or self.model_name,
                                "usage": response.usage.model_dump(exclude_none=True),
                            },
                            provider=self.system,
                            provider_url=self.base_url,
                            provider_fallback="openai",
                            api_flavor="responses",
                        )
                    raise ImageResponseError(_INVALID_IMAGE, usage) from error
                if item.id:
                    records.append(item.model_dump(exclude_unset=True, warnings=False))
        result = super()._process_response(response, model_settings, model_request_parameters)
        if records:
            result.provider_details = {**(result.provider_details or {}), _IMAGE_RECORDS: records}
        return result


def build_responses_model(config: ModelConfig, client: httpx2.AsyncClient) -> Model:
    sdk = AsyncOpenAI(base_url=config.base_url, api_key=config.api_key or "unused", max_retries=0, http_client=client)
    return _ResponsesModel(
        config.model,
        provider=OpenAIProvider(openai_client=sdk),
        profile=OpenAIModelProfile(openai_supports_encrypted_reasoning_content=True, openai_supports_phase=True),
    )


def inspect_responses_stream(response: httpx2.Response) -> None:
    sequence = 0
    snapshot = _stream_snapshot.get()

    def normalize(event: str, data: dict[str, Any]) -> None:
        nonlocal sequence
        kind = data.get("type") or event
        data["type"] = "response.failed" if kind == "response.cancelled" else kind
        data.setdefault("sequence_number", sequence)
        sequence += 1
        item = data.get("item")
        if (
            snapshot is not None
            and isinstance(item, dict)
            and item.get("type") == "image_generation_call"
            and item.get("result")
        ):
            snapshot.image_items[item.get("id") or data.get("output_index", sequence)] = item
            # 在结束事件报告用量后，统一校验图片。
            data["item"] = {**item, "result": None}
        if isinstance(payload := data.get("response"), dict):
            status = kind.removeprefix("response.")
            payload.setdefault("status", "in_progress" if status == "created" else status)
            if payload.get("output") is None:
                payload["output"] = []

    wrap_event_stream(response, normalize)


def finalize_responses_stream(
    model: Model, response: ModelResponse, settings: ModelSettings, params: ModelRequestParameters
) -> ModelResponse:
    assert isinstance(model, _ResponsesModel)
    snapshot = _stream_snapshot.get()
    if snapshot is None or snapshot.model is not model or snapshot.response is None:
        raise ProviderError("流式响应中断，未收到结束事件，请重试")
    terminal = snapshot.response
    _check_failed(terminal)
    if terminal.status == "incomplete" and any(isinstance(part, ToolCallPart) for part in response.parts):
        raise ProviderError(_INCOMPLETE_TOOL)
    if terminal.output:
        # 完整快照包含加密推理、拒绝说明、消息阶段以及最终文本。
        response = model._process_response(terminal, cast("OpenAIResponsesModelSettings", settings), params)
    details = response.provider_details or {}
    if not snapshot.image_items or terminal.status != "completed" or details.get("refusal"):
        return response

    records = list(details.get(_IMAGE_RECORDS, ()))
    reported = response.usage if details.get("usage_reported") else None
    complete_ids = {record["id"] for record in records}
    parts = list(response.parts)
    for item in snapshot.image_items.values():
        image_id = item.get("id")
        if image_id in complete_ids:
            continue
        try:
            image = image_from_bytes(base64.b64decode(item["result"], validate=True))
        except (TypeError, ValueError) as error:
            raise ImageResponseError(_INVALID_IMAGE, reported) from error
        parts.append(FilePart(image, id=image_id))
        if image_id:
            records.append(item)
    return replace(response, parts=parts, provider_details={**details, _IMAGE_RECORDS: records})


def responses_images(response: ModelResponse) -> GeneratedImages:
    details = response.provider_details or {}
    usage = response.usage if details.get("usage_reported") else None
    try:
        images = [
            image_from_bytes(part.content.data)
            for part in response.parts
            if isinstance(part, FilePart) and part.content.media_type.startswith("image/")
        ]
    except ValueError as error:
        raise ImageResponseError(_INVALID_IMAGE, usage) from error
    # 续画只回放原始图片记录，省去上一轮的其它工具和解释文字。
    continuation = replace(response, parts=[]) if details.get(_IMAGE_RECORDS) else None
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
    body = deepcopy(config.extra_body)
    native_tools = body.pop("tools", [])
    for key in _legacy_image_options(body).keys() | ANIMATION_FIELDS | {"model", "input", "stream"}:
        body.pop(key, None)
    body["tools"] = [
        *(tool for tool in native_tools if not _is_image_tool(tool)),
        {"type": _IMAGE_TOOL, **options.apply(_image_tool_options(config))},
    ]
    body["tool_choice"] = {"type": _IMAGE_TOOL}
    config = config.model_copy(update={"extra_body": body})
    async with open_model(config, session_affinity=session_affinity, drawing=True) as model:
        messages = [*history, ModelRequest([UserPromptPart(user_prompt(prompt, images))])]
        response = await model.request(messages, None, ModelRequestParameters())
    result = responses_images(response)
    if not result.images:
        raise ImageResponseError(f"模型 {config.name} 没有生成图片", result.usage)
    return result
