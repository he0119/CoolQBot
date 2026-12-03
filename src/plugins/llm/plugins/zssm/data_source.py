"""“这是什么”解释模式的数据准备。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, cast

from nonebot.log import logger
from nonebot_plugin_alconna import image_fetch

from ...config import plugin_config
from ...schemas import image_from_bytes
from ...shared.chat.content import extract_pdf_text
from ...shared.chat.reply import split_content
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

URL_START = re.compile(r"https?://", re.IGNORECASE)
URL_DELIMITERS = frozenset("<>\"'，。；：！？、")
URL_BRACKETS = {"(": ")", "[": "]", "{": "}", "（": "）", "【": "】", "《": "》", "「": "」", "『": "』"}
URL_CLOSING_BRACKETS = frozenset(URL_BRACKETS.values())
# 去掉网址末尾的常见标点和未配对左括号。
URL_TRAILING_CHARS = ".,;:!?" + "".join(URL_BRACKETS)
VISION_PROMPT = Path(__file__).with_name("vision_prompt.txt").read_text(encoding="utf-8")


def _url_end(text: str, start: int) -> int:
    """将未配对的右括号视为网址边界。"""
    expected_closings: list[str] = []
    for index in range(start, len(text)):
        char = text[index]
        if char.isspace() or char in URL_DELIMITERS:
            return index
        if char in URL_BRACKETS:
            expected_closings.append(URL_BRACKETS[char])
        elif char in URL_CLOSING_BRACKETS:
            if not expected_closings or char != expected_closings[-1]:
                return index
            expected_closings.pop()
    return len(text)


def extract_urls(*texts: str) -> list[str]:
    """按出现顺序提取并去重 HTTP(S) 链接。"""
    urls: list[str] = []
    seen: set[str] = set()
    for text in texts:
        end = 0
        for match in URL_START.finditer(text):
            if match.start() < end:
                continue
            end = _url_end(text, match.end())
            url = text[match.start() : end].rstrip(URL_TRAILING_CHARS)
            if len(url) > len(match[0]) and url not in seen:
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


async def fetch_images(
    images: list[Image],
    event: Event,
    bot: Bot,
    state: T_State,
) -> tuple[list[BinaryImage], list[str]]:
    """下载可用的图片，按原顺序记录无法读取的图片。"""
    if len(images) > plugin_config.zssm_max_images:
        raise ValueError(f"图片数量超过限制，最多 {plugin_config.zssm_max_images} 张")

    if images:
        logger.info("开始读取 {} 张图片", len(images))
    contents: list[BinaryImage] = []
    issues: list[str] = []
    for index, image in enumerate(images, start=1):
        try:
            data = await image_fetch(event, bot, state, image)
        except Exception as error:
            # 各适配器可能抛出不同的下载错误，继续处理其余图片。
            logger.warning("第 {} 张图片下载失败（错误类型={}）", index, type(error).__name__)
            data = None
        if not data:
            issues.append(f"第 {index} 张图片读取失败")
            continue
        if len(data) > plugin_config.zssm_max_image_bytes:
            limit = plugin_config.zssm_max_image_bytes / 1024 / 1024
            raise ValueError(f"图片超过 {limit:g} MiB 限制")
        try:
            contents.append(image_from_bytes(data))
        except ValueError as error:
            issues.append(f"第 {index} 张图片无法读取：{error}")
    if contents:
        logger.info("已读取 {} 张图片，共 {} 字节", len(contents), sum(len(item.data) for item in contents))
    return contents, issues


async def describe_images(model_name: str, images: list[BinaryImage]) -> tuple[str, Completion]:
    """让已经选定的视觉模型描述读到的图片。"""
    logger.info("调用视觉模型 {} 描述 {} 张图片", model_name, len(images))
    from ...shared.chat.handler import LLMHandler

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
