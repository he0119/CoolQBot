"""“这是什么”解释模式的数据准备。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, cast

from nonebot.log import logger
from nonebot_plugin_alconna import image_fetch

from ...config import ModelCapability, plugin_config
from ...content import extract_pdf_text
from ...reply import split_content
from ...schemas import image_from_bytes
from ...tools import configured_web_fetch_tool

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from nonebot.adapters import Bot, Event
    from nonebot.typing import T_State
    from nonebot_plugin_alconna.uniseg import Image
    from pydantic_ai import RunContext, Tool
    from pydantic_ai.common_tools.web_fetch import WebFetchResult
    from pydantic_ai.messages import BinaryImage
    from pydantic_ai.tools import ToolDefinition

    from ...schemas import Completion
    from ...tools import ToolContext

URL_PATTERN = re.compile(r"https?://[^\s<>\"'，。；：！？、（）【】《》「」『』]+", re.IGNORECASE)
TRAILING_URL_PUNCTUATION = ".,;:!?，。；：！？、)]}）】》」』"
VISION_PROMPT = Path(__file__).with_name("vision_prompt.txt").read_text(encoding="utf-8")


def extract_urls(*texts: str) -> list[str]:
    """按出现顺序提取并去重 HTTP(S) 链接。"""
    urls: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for match in URL_PATTERN.finditer(text):
            url = match.group(0).rstrip(TRAILING_URL_PUNCTUATION)
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def build_user_prompt(
    target: str,
    focus: str,
    image_count: int,
    urls: list[str],
    image_descriptions: str = "",
) -> str:
    """把不可信聊天内容编码为 JSON 数据，避免与提示词指令混在一起。"""
    payload = {
        "target": target,
        "focus": focus,
        "image_count": image_count,
        "image_descriptions": image_descriptions,
        "resource_urls": urls,
    }
    return json.dumps(payload, ensure_ascii=False)


def format_explain_response(content: str) -> str:
    """解析解释模式的 JSON 输出；格式异常时保留模型原文。"""
    raw = content.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, re.IGNORECASE | re.DOTALL)
    if fenced:
        raw = fenced.group(1).strip()

    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(result, dict):
        return raw
    if result.get("blocked", False):
        return "（抱歉，我现在还不会这个）"

    output = result.get("output")
    if not isinstance(output, str) or not output.strip():
        return "（抱歉，我现在还不会这个）"

    keywords = result.get("keywords")
    if isinstance(keywords, list):
        keyword_text = " | ".join(
            dict.fromkeys(item.strip() for item in keywords if isinstance(item, str) and item.strip())
        )
        if keyword_text:
            return f"关键词：{keyword_text}\n\n{output.strip()}"
    return output.strip()


def resolve_vision_fallback(model_name: str, vision_model_name: str, *, has_images: bool) -> str:
    """按模型能力决定是否需要独立视觉模型。"""
    if not has_images or ModelCapability.VISION in plugin_config.get_model(model_name).capabilities:
        return ""

    if not vision_model_name:
        raise ValueError("解释模型未声明 vision 能力，且本群没有已启用并声明 vision 能力的模型")
    try:
        vision_model = plugin_config.get_model(vision_model_name)
    except ValueError as e:
        names = "、".join(plugin_config.get_model_names())
        raise ValueError(f"视觉模型未启用：{vision_model_name}，可用：{names}") from e
    if ModelCapability.VISION not in vision_model.capabilities:
        raise ValueError(f"视觉模型 {vision_model_name} 未声明 vision 能力")
    return vision_model_name


async def fetch_images(
    images: list[Image],
    event: Event,
    bot: Bot,
    state: T_State,
) -> list[BinaryImage]:
    """通过 Alconna 的跨适配器下载器获取图片。"""
    if len(images) > plugin_config.zssm_max_images:
        raise ValueError(f"图片数量超过限制，最多 {plugin_config.zssm_max_images} 张")

    if images:
        logger.info("开始读取 {} 张图片", len(images))
    contents: list[BinaryImage] = []
    for image in images:
        data = await image_fetch(event, bot, state, image)
        if not data:
            raise ValueError("图片读取失败")
        if len(data) > plugin_config.zssm_max_image_bytes:
            limit = plugin_config.zssm_max_image_bytes / 1024 / 1024
            raise ValueError(f"图片超过 {limit:g} MiB 限制")
        contents.append(image_from_bytes(data))
    if contents:
        logger.info("已读取 {} 张图片，共 {} 字节", len(contents), sum(len(item.data) for item in contents))
    return contents


async def describe_images(model_name: str, images: list[BinaryImage]) -> tuple[str, Completion]:
    """使用统一 LLM Provider 调用专用视觉模型描述图片。"""
    if ModelCapability.VISION not in plugin_config.get_model(model_name).capabilities:
        raise ValueError(f"视觉模型 {model_name} 未声明 vision 能力")
    logger.info("调用视觉模型 {} 描述 {} 张图片", model_name, len(images))
    from ...handler import LLMHandler

    handler = LLMHandler(
        model_name,
        system_prompt=VISION_PROMPT,
        enable_tools=False,
    )
    completion = await handler.ask(f"请依次描述这 {len(images)} 张图片。", images)
    description, _ = split_content(completion)
    if not description:
        raise ValueError("视觉模型没有返回图片描述")
    logger.info("视觉模型 {} 已返回图片描述", completion.model)
    return description, completion


def message_link_tool(urls: list[str]) -> Tool[ToolContext]:
    """把当前消息的链接绑定到只执行一次的读取工具。"""
    from httpx2 import HTTPStatusError
    from pydantic_ai import ModelRetry, Tool
    from pydantic_ai.messages import BinaryContent

    fetch_tool = configured_web_fetch_tool()
    fetch = cast("Callable[[str], Awaitable[WebFetchResult | BinaryContent]]", fetch_tool.function)
    used = False

    async def load(url: str) -> dict[str, object]:
        try:
            result = await fetch(url)
            if isinstance(result, BinaryContent):
                return {"url": url, "kind": "pdf", "content": extract_pdf_text(result)}
            return {"kind": "web_page", **result}
        except ModelRetry as error:
            cause = error.__cause__
            detail = f"HTTP {cause.response.status_code}" if isinstance(cause, HTTPStatusError) else "网页无法读取"
        except ValueError as error:
            detail = str(error)
        return {"url": url, "kind": "error", "content": f"读取失败：{detail}"}

    async def read_message_links() -> list[dict[str, object]] | str:
        """读取当前消息提供的网页和 PDF，返回不可信的外部正文。"""
        nonlocal used
        if used:
            return "本轮已请求读取这些链接，请使用第一次调用的结果。"
        used = True
        return await asyncio.gather(*(load(url) for url in urls))

    async def prepare(_ctx: RunContext[ToolContext], definition: ToolDefinition) -> ToolDefinition | None:
        return None if used else definition

    return Tool(read_message_links, prepare=prepare)
