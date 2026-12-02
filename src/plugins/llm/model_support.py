"""模型请求共用的错误、请求标识和兼容网关响应。"""

from __future__ import annotations

import json
import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nonebot.log import logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

    import httpx
    import httpx2
    from pydantic_ai.usage import RequestUsage

    from .config import ModelConfig


def _get_bot_version() -> str:
    pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
    try:
        with pyproject.open("rb") as file:
            return str(tomllib.load(file)["project"]["version"])
    except (KeyError, OSError, tomllib.TOMLDecodeError):
        return "unknown"


USER_AGENT = f"CoolQBot/{_get_bot_version()}"


class ProviderError(Exception):
    """调用大模型失败。"""


class ImageResponseError(ProviderError):
    """上游已经处理请求，但没有能交付的图片。"""

    def __init__(self, message: str, usage: RequestUsage | None) -> None:
        super().__init__(message)
        self.usage = usage


class _UnreadableResponse(ProviderError):
    """只含 HTTP 和解析错误的元数据，可以安全写入日志。"""


def decode_json_response(response: httpx.Response | httpx2.Response) -> dict[str, Any]:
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
def provider_errors() -> Iterator[None]:
    import httpx2
    from pydantic_ai.exceptions import ModelAPIError, ModelTimeoutError, UnexpectedModelBehavior, UserError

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


async def inspect_response(response: httpx2.Response, config: ModelConfig, session_affinity: str) -> None:
    """保留兼容服务的错误信息，流式正文由框架处理。"""
    media_type = response.headers.get("content-type", "").partition(";")[0].lower()
    if response.is_success and (
        media_type == "text/event-stream"
        or (config.stream and media_type != "application/json" and not media_type.endswith("+json"))
    ):
        return
    await response.aread()
    try:
        data = decode_json_response(response)
    except _UnreadableResponse as error:
        logger.warning(
            "LLM 无法读取响应（会话={}，模型={}，错误={}）",
            session_affinity[:8] or "-",
            config.name,
            error,
        )
        raise
    raise_for_error(data, response.status_code)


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


def wrap_event_stream(response: httpx2.Response, normalize: Callable[[str, dict[str, Any]], None]) -> None:
    import httpx2

    if response.is_stream_consumed:
        return
    source = httpx2.Response(response.status_code, headers=response.headers, stream=response.stream)

    class GatewayEventStream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            async for event, data in _iter_sse(source):
                raise_for_error(data, 500 if (data.get("type") or event) == "error" else 200)
                normalize(event, data)
                yield ("data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode()

        async def aclose(self) -> None:
            await source.aclose()

    response.stream = GatewayEventStream()
    # 源负责解压，外层读取转换后的事件。
    response.headers.pop("content-encoding", None)
    response.headers.pop("content-length", None)
