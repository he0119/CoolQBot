"""请求标识和错误类型。读取模型配置时不需要载入模型客户端。"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..schemas import Usage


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

    def __init__(self, message: str, usage: Usage | None) -> None:
        super().__init__(message)
        self.usage = usage
