"""聊天模型按需调用绘图时的一轮状态。"""

from __future__ import annotations

from asyncio import Lock
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from nonebot.log import logger
from pydantic_ai import RunContext, ToolReturn

from ...providers.support import ProviderError
from ...tools import ToolContext
from .requirements import ImageRequirements
from .service import select_image_task

if TYPE_CHECKING:
    from pydantic_ai.messages import BinaryImage

    from ...schemas import ImageResult


@dataclass(frozen=True)
class ImageToolOptions:
    model_name: str = ""
    requirements: ImageRequirements = field(default_factory=ImageRequirements)


@dataclass
class ImageToolTurn:
    session_id: str
    session_affinity: str
    options: ImageToolOptions
    attachments: list[BinaryImage] | None = None
    attempted: bool = False
    result: ImageResult | None = None
    error: ProviderError | None = None
    _lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    async def run(self, prompt: str, *, use_reference: bool) -> ImageResult:
        async with self._lock:
            if self.attempted:
                raise ProviderError("本轮绘图次数已用完，不会再次生成")
            try:
                if not prompt.strip():
                    raise ProviderError("请提供绘图描述")
                references = self.attachments if use_reference else None
                if use_reference and not references:
                    raise ProviderError("本轮没有可用于改图的参考图")
                requirements = self.options.requirements.with_prompt(prompt)
                task = await select_image_task(
                    self.session_id, requirements, selected_name=self.options.model_name, references=bool(references)
                )
            except ProviderError as error:
                self.error = error
                raise
            # 选模成功后再占用次数，并在请求前释放锁。
            self.attempted = True
            self.error = None
        try:
            self.result, _ = await task.run(prompt, session_affinity=self.session_affinity, images=references)
        except ProviderError as error:
            self.error = error
            raise
        return self.result


@dataclass(frozen=True, kw_only=True)
class ImageToolContext(ToolContext):
    image_turn: ImageToolTurn


async def generate_image(
    ctx: RunContext[ToolContext], /, prompt: str, use_reference: bool = False
) -> str | ToolReturn[str]:
    """按描述生成图片或编辑附件，每轮最多调用一次。成功图片会随回复发给用户。

    Args:
        prompt: 图片描述，尽量写清主体、风格和构图
        use_reference: 仅在用户要求以本轮附件为参考或编辑附件时设为 true
    """
    if not isinstance(ctx.deps, ImageToolContext):
        return "错误：本轮未启用生图工具"
    try:
        result = await ctx.deps.image_turn.run(prompt, use_reference=use_reference)
    except ProviderError as error:
        logger.warning("LLM 图片生成失败（错误={}）", error)
        return f"错误：生成图片失败：{error}"
    return ToolReturn(
        f"使用生图模型 {result.model_name} 生成了 {len(result.images)} 张图片，将随回复发送给用户。",
        metadata=result,
    )
