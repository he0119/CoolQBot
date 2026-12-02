"""把插件的消息和请求选项交给 Pydantic AI 模型。"""

from __future__ import annotations

import json
import tomllib
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any

import httpx2
from nonebot.log import logger
from pydantic_ai.exceptions import ModelAPIError, ModelTimeoutError, UnexpectedModelBehavior, UserError
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.tools import ToolDefinition

from ..schemas import Completion, Message, ToolCall, ToolParam, Usage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

    import httpx
    from pydantic_ai.messages import ModelMessage, ModelResponsePart, UserContent
    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RequestUsage

    from ..config import ModelConfig
    from ..schemas import ToolChoice


def _get_bot_version() -> str:
    pyproject = Path(__file__).resolve().parents[4] / "pyproject.toml"
    try:
        with pyproject.open("rb") as file:
            return str(tomllib.load(file)["project"]["version"])
    except (KeyError, OSError, tomllib.TOMLDecodeError):
        return "unknown"


USER_AGENT = f"CoolQBot/{_get_bot_version()}"


class ProviderError(Exception):
    """调用大模型失败。"""


class _UnreadableResponse(ProviderError):
    """只含 HTTP 和解析错误的元数据，可以安全写入日志。"""


class ImageResponseError(ProviderError):
    """上游已经处理请求，但没有能交付的图片。"""

    def __init__(self, message: str, usage: Usage | None) -> None:
        super().__init__(message)
        self.usage = usage


def _decode_json_response(response: httpx.Response | httpx2.Response) -> dict[str, Any]:
    """报告解析失败的位置和响应类型，避免把响应正文写到日志。"""
    content_type = response.headers.get("content-type", "").partition(";")[0] or "unknown"
    metadata = f"HTTP {response.status_code}，Content-Type={content_type}，响应 {len(response.content)} 字节"
    try:
        data = response.json()
    except json.JSONDecodeError as error:
        raise _UnreadableResponse(
            f"服务返回无效 JSON（{metadata}，解析错误={error.msg}，位置={error.lineno}:{error.colno}）"
        ) from error
    except UnicodeDecodeError as error:
        raise _UnreadableResponse(f"服务返回无法解码的 JSON（{metadata}，编码错误={error.reason}）") from error
    if not isinstance(data, dict):
        raise _UnreadableResponse(f"服务返回的 JSON 顶层不是对象（{metadata}，实际类型={type(data).__name__}）")
    return data


def raise_for_error(data: dict[str, Any], status_code: int = 200) -> None:
    """兼容使用 HTTP 200 包装错误的网关。"""
    error = data.get("error")
    if isinstance(error, dict):
        raise ProviderError(str(error.get("message") or error))
    if isinstance(error, str):
        raise ProviderError(error)
    if status_code != 200:
        raise ProviderError(str(data.get("message") or f"HTTP {status_code}"))


@contextmanager
def _provider_errors() -> Iterator[None]:
    try:
        yield
    except (httpx2.TimeoutException, ModelTimeoutError) as error:
        raise ProviderError("请求超时，请稍后重试") from error
    except (ModelAPIError, UnexpectedModelBehavior, UserError, httpx2.HTTPError) as error:
        # 部分 SDK 把 HTTP 响应钩子抛出的错误包装成连接错误。
        cause = error.__cause__
        while cause is not None:
            if isinstance(cause, ProviderError):
                raise cause from None
            cause = cause.__cause__
        message = (
            error.message
            if isinstance(error, (ModelAPIError, UnexpectedModelBehavior, UserError))
            else type(error).__name__
        )
        raise ProviderError(message) from error


def _prompt_part(message: Message) -> UserPromptPart:
    if not message.images:
        return UserPromptPart(message.content)
    content: list[UserContent] = [message.content] if message.content else []
    content.extend(BinaryContent(image.data, media_type=image.mimetype) for image in message.images)
    return UserPromptPart(content)


def _assistant_response(message: Message) -> ModelResponse:
    if message.model_response is not None:
        return message.model_response
    parts: list[ModelResponsePart] = []
    if message.reasoning:
        parts.append(ThinkingPart(message.reasoning))
    if message.content:
        parts.append(TextPart(message.content))
    parts.extend(ToolCallPart(call.name, call.arguments_json(), tool_call_id=call.id) for call in message.tool_calls)
    return ModelResponse(parts)


def model_messages(messages: list[Message]) -> list[ModelMessage]:
    """回放框架原始消息，保留工具标识、推理签名和服务商元数据。"""
    history: list[ModelMessage] = []
    tool_names: dict[str, str] = {}
    tool_returns: list[ToolReturnPart] = []
    for message in messages:
        if message.role == "tool":
            tool_returns.append(
                ToolReturnPart(
                    tool_names.get(message.tool_call_id, "unknown"), message.content, tool_call_id=message.tool_call_id
                )
            )
            continue
        if tool_returns:
            history.append(ModelRequest(tool_returns))
            tool_returns = []
        if message.role == "system":
            history.append(ModelRequest([SystemPromptPart(message.content)]))
        elif message.role == "user":
            history.append(ModelRequest([_prompt_part(message)]))
        else:
            tool_names.update((call.id, call.name) for call in message.tool_calls)
            history.append(_assistant_response(message))
    if tool_returns:
        history.append(ModelRequest(tool_returns))
    return history


def _initial_system_parts(request: ModelRequest) -> list[SystemPromptPart]:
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


class _TurnModel(WrapperModel):
    """将 Agent 的每次模型请求交给当前对话所用的供应商。"""

    def __init__(self, model: Model, chat_provider: Provider) -> None:
        super().__init__(model)
        self._chat_provider = chat_provider

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        tools = [
            ToolParam(tool.name, tool.description or "", tool.parameters_json_schema)
            for tool in model_request_parameters.function_tools
        ]
        overrides = model_settings or {}
        choice: ToolChoice = "none" if overrides.get("tool_choice") == "none" else "auto"
        settings = self._chat_provider.settings(tools, choice) | overrides
        if choice == "none" and isinstance(body := settings.get("extra_body"), dict):
            # SDK 最后才合并 extra_body。保留工具定义以复用缓存，但不能让配置重新启用工具。
            body = body.copy()
            if body.get("tools"):
                body["tool_choice"] = self._chat_provider._disabled_tool_choice()
            else:
                body.pop("tool_choice", None)
            settings["extra_body"] = body
        messages, params = self._chat_provider._shape_agent_request(messages, model_request_parameters)
        with _provider_errors():
            return await self._chat_provider._request_model(self.wrapped, messages, settings, params)


class Provider(ABC):
    """一次会话中的模型请求和回复转换。工具权限及请求预算由对话层控制。"""

    def __init__(self, config: ModelConfig, *, session_affinity: str = "") -> None:
        self.config = config
        self.session_affinity = session_affinity

    @abstractmethod
    def create_model(self, client: httpx2.AsyncClient) -> Model:
        """使用本次请求的连接与认证设置构造模型。"""

    def settings(self, tools: list[ToolParam] | None, tool_choice: ToolChoice) -> ModelSettings:
        headers = {"User-Agent": USER_AGENT}
        if self.session_affinity:
            headers["X-Session-Affinity"] = self.session_affinity
        settings: ModelSettings = {
            "extra_headers": headers,
            "extra_body": dict(self.config.extra_body),
            "timeout": self.config.timeout,
            "max_retries": 0,
        }
        if self.config.max_tokens is not None:
            settings["max_tokens"] = self.config.max_tokens
        if self.config.temperature is not None:
            settings["temperature"] = self.config.temperature
        return settings

    def request_messages(self, messages: list[Message]) -> list[ModelMessage]:
        return model_messages(messages)

    @staticmethod
    def _disabled_tool_choice() -> str | dict[str, str]:
        return "none"

    def _shape_agent_request(
        self, messages: list[ModelMessage], params: ModelRequestParameters
    ) -> tuple[list[ModelMessage], ModelRequestParameters]:
        return messages, params

    async def _prepare_http_request(self, request: httpx2.Request) -> None:
        # 模型配置没有组织或项目字段，避免 SDK 把环境变量中的标识发给自定义网关。
        request.headers.pop("openai-organization", None)
        request.headers.pop("openai-project", None)
        if not self.config.api_key:
            request.headers.pop("authorization", None)
        if not self.session_affinity:
            request.headers.pop("x-session-affinity", None)

    async def inspect_response(self, response: httpx2.Response) -> None:
        """保留兼容服务的错误信息，流式正文由框架处理。"""
        media_type = response.headers.get("content-type", "").partition(";")[0].lower()
        if response.is_success and (
            media_type == "text/event-stream"
            or (self.config.stream and media_type != "application/json" and not media_type.endswith("+json"))
        ):
            return
        await response.aread()
        try:
            data = _decode_json_response(response)
        except _UnreadableResponse as error:
            logger.warning(
                "LLM 无法读取响应（会话={}，模型={}，错误={}）",
                self.session_affinity[:8] or "-",
                self.config.name,
                error,
            )
            raise
        raise_for_error(data, response.status_code)

    def response_usage(self, usage: RequestUsage) -> Usage:
        return Usage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.output_reasoning_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
        )

    def tool_arguments(self, part: ToolCallPart) -> dict[str, Any]:
        try:
            return part.args_as_dict(raise_if_invalid=True)
        except ValueError as error:
            raise ProviderError("工具参数包含无效 JSON") from error
        except (AssertionError, TypeError) as error:
            raise ProviderError("工具参数必须是 JSON 对象") from error

    def completion(self, response: ModelResponse) -> Completion:
        text = "".join(part.content for part in response.parts if isinstance(part, TextPart))
        reasoning = "".join(part.content for part in response.parts if isinstance(part, ThinkingPart))
        # 兼容接口会把无效的工具参数整理为空对象，只在插件用于回放的副本中整理。
        parts = [replace(part) if isinstance(part, ToolCallPart) else part for part in response.parts]
        calls = [
            ToolCall(part.tool_call_id, part.tool_name, self.tool_arguments(part))
            for part in parts
            if isinstance(part, ToolCallPart) and part.tool_name
        ]
        if parts != list(response.parts):
            response = replace(response, parts=parts)
        if refusal := (response.provider_details or {}).get("refusal"):
            text = text or str(refusal)
        return Completion(
            message=Message.assistant(text, reasoning, calls, model_response=response),
            usage=self.response_usage(response.usage),
            model=response.model_name or "",
            finish_reason="tool_calls" if calls else (response.finish_reason or ""),
        )

    def finalize_stream(
        self, model: Model, response: ModelResponse, settings: ModelSettings, params: ModelRequestParameters
    ) -> ModelResponse:
        return response

    @asynccontextmanager
    async def _open_http_model(self) -> AsyncIterator[Model]:
        async with httpx2.AsyncClient(
            proxy=self.config.proxy,
            timeout=self.config.timeout,
            event_hooks={"request": [self._prepare_http_request], "response": [self.inspect_response]},
        ) as client:
            yield self.create_model(client)

    @asynccontextmanager
    async def open_model(self) -> AsyncIterator[Model]:
        """为本轮对话打开模型，同一轮的工具往返共用一个 HTTP 客户端。"""
        async with self._open_http_model() as model:
            yield _TurnModel(model, self)

    async def _request_model(
        self, model: Model, messages: list[ModelMessage], settings: ModelSettings, params: ModelRequestParameters
    ) -> ModelResponse:
        if not self.config.stream:
            return await model.request(messages, settings, params)
        async with model.request_stream(messages, settings, params) as stream:
            async for _ in stream:
                pass
            return self.finalize_stream(model, stream.get(), settings, params)

    async def chat(
        self,
        messages: list[Message],
        tools: list[ToolParam] | None = None,
        *,
        tool_choice: ToolChoice = "auto",
    ) -> Completion:
        settings = self.settings(tools, tool_choice)
        history = self.request_messages(messages)
        params = ModelRequestParameters(
            function_tools=[
                ToolDefinition(
                    name=tool.name, description=tool.description, parameters_json_schema=tool.parameters, strict=False
                )
                for tool in tools or []
            ],
        )
        started_at = perf_counter()
        with _provider_errors():
            async with self._open_http_model() as model:
                response = await self._request_model(model, history, settings, params)
            completion = self.completion(response)
        logger.debug(
            "LLM 请求完成（会话={}，配置模型={}，实际模型={}，结束原因={}，工具调用={}，I={}，O={}，耗时={:.3f}s）",
            self.session_affinity[:8] or "-",
            self.config.name,
            completion.model or "unknown",
            completion.finish_reason,
            len(completion.tool_calls),
            completion.usage.input_tokens,
            completion.usage.output_tokens,
            perf_counter() - started_at,
        )
        return completion


def _decode_sse_data(value: str) -> dict[str, Any]:
    try:
        data = json.loads(value)
    except json.JSONDecodeError as e:
        raise ProviderError("流式响应包含无效 JSON") from e
    if not isinstance(data, dict):
        raise ProviderError("流式响应的 JSON 顶层不是对象")
    return data


async def _iter_sse(response: httpx2.Response) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """读取服务器发送事件的边界，兼容连接关闭前缺少空行的网关。"""
    event = ""
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        line = line.rstrip("\r")
        # 空行结束事件；同一事件的多个 data 行以换行拼接。
        if not line:
            if data_lines:
                value = "\n".join(data_lines)
                if value == "[DONE]":
                    return
                yield event, _decode_sse_data(value)
            event = ""
            data_lines.clear()
            continue
        # 以冒号开头的是注释（心跳），直接忽略
        if line.startswith(":"):
            continue
        if ":" not in line:
            continue

        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)

    # 部分兼容服务在最后一个事件后直接关闭连接，不发送额外空行。
    if data_lines:
        value = "\n".join(data_lines)
        if value != "[DONE]":
            yield event, _decode_sse_data(value)


class _GatewayEventStream(httpx2.AsyncByteStream):
    """补足事件封装，再由 SDK 和模型框架解析增量内容。"""

    def __init__(self, source: httpx2.Response, normalize: Callable[[str, dict[str, Any]], None]) -> None:
        self.source = source
        self.normalize = normalize

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for event, data in _iter_sse(self.source):
            raise_for_error(data, 500 if (data.get("type") or event) == "error" else 200)
            self.normalize(event, data)
            yield ("data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode()

    async def aclose(self) -> None:
        await self.source.aclose()


def wrap_event_stream(response: httpx2.Response, normalize: Callable[[str, dict[str, Any]], None]) -> None:
    if response.is_stream_consumed:
        return
    source = httpx2.Response(response.status_code, headers=response.headers, stream=response.stream)
    response.stream = _GatewayEventStream(source, normalize)
    # 源负责解压，外层读取转换后的事件。
    response.headers.pop("content-encoding", None)
    response.headers.pop("content-length", None)
