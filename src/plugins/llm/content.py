"""从聊天消息和文件中提取发给模型的内容

把当前消息和被回复的消息拆成文字与图片，并标明两者的关系，避免模型混淆。
"""

from typing import TYPE_CHECKING

from nonebot.adapters import Bot, Event
from nonebot.typing import T_State
from nonebot_plugin_alconna import Image, Match, MsgId, UniMessage, get_message_id, image_fetch
from nonebot_plugin_alconna.builtins.extensions.reply import ReplyRecordExtension

from .config import plugin_config
from .schemas import image_from_bytes

if TYPE_CHECKING:
    from pydantic_ai.messages import BinaryContent, BinaryImage


def extract_follow_up(event: Event, bot: Bot, state: T_State) -> tuple[UniMessage, str, Event, Bot, T_State]:
    """提取续聊消息及下载其中媒体所需的事件上下文。"""
    return UniMessage.of(event.get_message(), bot=bot), get_message_id(event), event, bot, state


async def extract_dialogue_content(
    content: Match[UniMessage],
    msg_id: MsgId,
    ext: ReplyRecordExtension,
    bot: Bot,
    event: Event,
    state: T_State,
) -> "tuple[str, list[BinaryImage] | None]":
    """分别提取当前消息与被回复消息，并编码其回复关系。"""
    current_message = content.result if content.available else UniMessage()
    reply_message = UniMessage()
    reply = ext.get_reply(msg_id)
    has_reply = reply is not None
    if reply is not None:
        if not reply.msg:
            raise ValueError("上一条消息内容为空")
        raw_reply_message = reply.msg
        if isinstance(raw_reply_message, str):
            raw_reply_message = event.get_message().__class__(raw_reply_message)
        reply_message = UniMessage.of(raw_reply_message, bot=bot)

    current_text = current_message.extract_plain_text().strip()
    replied_text = reply_message.extract_plain_text().strip()
    current_images = current_message.get(Image)
    replied_images = reply_message.get(Image)
    images = await fetch_message_images([*current_images, *replied_images], event, bot, state)

    if has_reply and not current_text and not current_images:
        return replied_text, images or None
    if has_reply:
        text = format_reply_context(
            current_text,
            replied_text,
            current_image_count=len(current_images),
            replied_image_count=len(replied_images),
        )
    else:
        text = current_text
    return text, images or None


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


async def fetch_message_images(
    image_segments: list[Image],
    event: Event,
    bot: Bot,
    state: T_State,
) -> "list[BinaryImage]":
    """读取一条消息中的全部图片。"""
    images: list[BinaryImage] = []
    for image in image_segments:
        data = await image_fetch(event, bot, state, image)
        if not data:
            raise ValueError("图片读取失败")
        images.append(image_from_bytes(data))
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
