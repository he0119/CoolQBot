"""模型请求共用的错误和请求标识。"""

from __future__ import annotations

import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from nonebot.log import logger

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic_ai.usage import RequestUsage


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


class ImageResponseError(ProviderError):
    """上游已经处理请求，但没有能交付的图片。"""

    def __init__(self, message: str, usage: RequestUsage | None) -> None:
        super().__init__(message)
        self.usage = usage


def http_error_message(status: int, body: object) -> str:
    """只读取服务的标准 JSON 错误信息，避免将其他响应内容写入日志。"""
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict) and isinstance(message := error.get("message"), str) and message:
            return message
    return f"HTTP {status}"


@contextmanager
def provider_errors(session_affinity: str = "") -> Iterator[None]:
    import httpx2
    from pydantic_ai.exceptions import (
        ModelAPIError,
        ModelHTTPError,
        ModelTimeoutError,
        UnexpectedModelBehavior,
        UserError,
    )

    try:
        yield
    except (httpx2.TimeoutException, ModelTimeoutError) as error:
        raise ProviderError("请求超时，请稍后重试") from error
    except ModelHTTPError as error:
        logger.warning("模型请求失败（会话={}，HTTP {}）", session_affinity[:8] or "-", error.status_code)
        raise ProviderError(http_error_message(error.status_code, error.body)) from error
    except (ModelAPIError, UnexpectedModelBehavior, UserError) as error:
        raise ProviderError(error.message) from error
    except httpx2.HTTPError as error:
        raise ProviderError("无法连接模型服务") from error
