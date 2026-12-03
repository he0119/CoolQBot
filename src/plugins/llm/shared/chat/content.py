"""从聊天消息和文件中提取发给模型的内容

把当前消息和被回复的消息拆成文字与图片，并标明两者的关系，避免模型混淆。
"""

from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING

from nonebot.adapters import Bot, Event
from nonebot.log import logger
from nonebot.typing import T_State
from nonebot_plugin_alconna import Image, Reply, UniMessage, get_message_id, image_fetch
from nonebot_plugin_alconna.uniseg import reply_fetch
from PIL import Image as PILImage

from ...config import plugin_config
from ...schemas import image_from_bytes

if TYPE_CHECKING:
    from pydantic_ai.messages import BinaryContent, BinaryImage


@dataclass(frozen=True)
class DialogueContent:
    text: str
    images: "list[BinaryImage]"
    warning: str

    @property
    def available(self) -> bool:
        return bool(self.text or self.images)


def extract_follow_up(event: Event, bot: Bot, state: T_State) -> tuple[UniMessage, str, Event, Bot, T_State]:
    """提取续聊消息及下载其中媒体所需的事件上下文。"""
    return UniMessage.of(event.get_message(), bot=bot), get_message_id(event, bot), event, bot, state


async def extract_dialogue_content(
    current_message: UniMessage,
    event: Event,
    bot: Bot,
    state: T_State,
) -> DialogueContent:
    """分别提取当前消息与引用消息，记录缺失内容。"""
    warnings = []
    reply_message = UniMessage()
    has_reply = False
    try:
        reply = await reply_fetch(event, bot)
        if reply is None:
            reply = next(iter(current_message.get(Reply)), None)
        if reply is not None:
            has_reply = True
            if isinstance(reply.msg, str):
                reply_message = UniMessage.text(reply.msg)
            elif reply.msg:
                reply_message = UniMessage.of(reply.msg, bot=bot)
    except Exception as error:
        logger.warning("引用消息读取失败（错误类型={}）", type(error).__name__)
        warnings.append("引用消息读取失败")
        has_reply = False

    current_text = current_message.extract_plain_text().strip()
    replied_text = reply_message.extract_plain_text().strip()
    current_segments = current_message.get(Image)
    replied_segments = [segment for segment in reply_message if isinstance(segment, Image)]
    current_images = await _fetch_message_images(current_segments, event, bot, state)
    replied_images = await _fetch_message_images(replied_segments, event, bot, state)

    if has_reply and not (replied_text or replied_segments):
        warnings.append("上一条消息内容为空")
    if missing := len(current_segments) - len(current_images):
        warnings.append(f"本次消息有 {missing} 张图片读取失败")
    if missing := len(replied_segments) - len(replied_images):
        warnings.append(f"引用消息有 {missing} 张图片读取失败")

    if (current_text or current_images) and (replied_text or replied_images):
        text = format_reply_context(
            current_text,
            replied_text,
            current_image_count=len(current_images),
            replied_image_count=len(replied_images),
        )
    else:
        text = current_text or replied_text
    return DialogueContent(text, [*current_images, *replied_images], "。".join(warnings))


def format_reply_context(
    current_text: str,
    replied_text: str,
    *,
    current_image_count: int,
    replied_image_count: int,
) -> str:
    """明确标记回复目标与当前请求，避免模型把结构本身当成待处理数据。"""
    parts = [
        "【用户正在回复或引用的消息】",
        replied_text or "（无文字）",
        "",
        "【用户本次发送的消息】",
        current_text or "（无文字）",
    ]
    if current_image_count or replied_image_count:
        parts.extend(["", "【图片归属】"])
        if current_image_count and replied_image_count:
            parts.append(
                f"随请求提供的前 {current_image_count} 张图片属于用户本次发送的消息，"
                f"后 {replied_image_count} 张属于用户正在回复或引用的消息。"
            )
        elif current_image_count:
            parts.append(f"随请求提供的 {current_image_count} 张图片均属于用户本次发送的消息。")
        else:
            parts.append(f"随请求提供的 {replied_image_count} 张图片均属于用户正在回复或引用的消息。")
    return "\n".join(parts)


async def _fetch_message_images(
    image_segments: list[Image],
    event: Event,
    bot: Bot,
    state: T_State,
) -> "list[BinaryImage]":
    """逐张读取图片，某张下载或格式检查失败时仍读取其余图片。"""
    images: list[BinaryImage] = []
    for image in image_segments:
        try:
            if data := await image_fetch(event, bot, state, image):
                binary = image_from_bytes(data)
                with PILImage.open(BytesIO(data)) as decoded:
                    decoded.verify()
                images.append(binary)
        except Exception as error:
            logger.warning("图片读取失败（错误类型={}）", type(error).__name__)
    return images


def extract_pdf_text(content: "BinaryContent") -> str:
    """把抓取工具返回的 PDF 转为文字，供纯文本模型使用。"""
    import pymupdf

    if content.media_type != "application/pdf" and not content.data.startswith(b"%PDF-"):
        raise ValueError("链接内容不是网页或 PDF")
    text_parts: list[str] = []
    limit = plugin_config.web_fetch_max_chars
    remaining = limit + 1
    try:
        with pymupdf.open(stream=content.data, filetype="pdf") as document:
            if document.needs_pass:
                raise ValueError("PDF 需要密码")
            for index in range(min(len(document), plugin_config.web_fetch_max_pdf_pages)):
                text = document.load_page(index).get_text("text")
                if isinstance(text, str):
                    text_parts.append(text[:remaining])
                    remaining -= len(text_parts[-1])
                    if remaining <= 0:
                        break
    except RuntimeError as error:
        raise ValueError("PDF 解析失败") from error
    text = "\n".join(line.strip() for part in text_parts for line in part.splitlines() if line.strip())
    if not text:
        raise ValueError("PDF 没有可提取的文字")
    return text if len(text) <= limit else f"{text[:limit]}\n……（内容过长，已截断）"
