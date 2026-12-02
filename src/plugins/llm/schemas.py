"""机器人发送的回复和图片。模型历史、工具及用量使用 Pydantic AI 原生类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic_ai.messages import BinaryImage
    from pydantic_ai.usage import RequestUsage

    from .model_support import ProviderError


def image_from_bytes(data: bytes) -> BinaryImage:
    """检查签名并构造可以直接发给模型的图片。"""
    from pydantic_ai.messages import BinaryImage

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        media_type = "image/gif"
    elif len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        media_type = "image/webp"
    else:
        raise ValueError("不支持的图片格式，仅支持 PNG、JPEG、GIF 和 WebP")
    return BinaryImage(data, media_type=media_type)


def format_usage(usage: RequestUsage) -> str:
    parts = [f"输入 {usage.input_tokens}", f"输出 {usage.output_tokens}"]
    if usage.output_reasoning_tokens:
        parts.append(f"推理 {usage.output_reasoning_tokens}")
    if usage.cache_read_tokens:
        parts.append(f"缓存命中 {usage.cache_read_tokens}")
    if usage.cache_write_tokens:
        parts.append(f"缓存写入 {usage.cache_write_tokens}")
    return "，".join(parts)


@dataclass(frozen=True)
class ImageResult:
    model_name: str
    images: list[BinaryImage]
    usage: RequestUsage | None
    elapsed_seconds: float
    details: str = ""

    def summary(self) -> str:
        usage = format_usage(self.usage) if self.usage is not None else "服务未返回用量"
        details = f" · {self.details}" if self.details else ""
        return f"生图模型：{self.model_name} · {len(self.images)} 张{details} · {self.elapsed_seconds:.1f}s · {usage}"


@dataclass
class Completion:
    """本轮发送给用户的文字、计数和图片。"""

    content: str
    usage: RequestUsage
    reasoning: str = ""
    model: str = ""
    finish_reason: str = ""
    elapsed_seconds: float = 0.0
    images: list[BinaryImage] = field(default_factory=list)
    image_result: ImageResult | None = None
    image_error: ProviderError | None = None
