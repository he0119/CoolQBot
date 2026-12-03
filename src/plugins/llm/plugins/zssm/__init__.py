"""回复消息并发送 zssm，让现有 LLM 解释其中内容。"""

from pathlib import Path

from arclet.alconna import AllParam, store_true
from nonebot.adapters import Bot, Event
from nonebot.log import logger
from nonebot.permission import MESSAGE
from nonebot.plugin import PluginMetadata, inherit_supported_adapters
from nonebot.typing import T_State
from nonebot_plugin_alconna import Alconna, Args, CommandMeta, Match, MsgId, Option, Query, UniMessage, on_alconna
from nonebot_plugin_alconna.builtins.extensions.reply import ReplyRecordExtension
from nonebot_plugin_alconna.uniseg import Image
from nonebot_plugin_user import UserSession

from ...config import ModelCapability, plugin_config
from ...data_source import get_model_overview
from ...providers.support import ProviderError
from ...rules import NON_PRIVATE_RULE
from ...shared.chat.reply import ReplySender, send_reaction, split_content
from .data_source import (
    build_user_prompt,
    describe_images,
    extract_urls,
    fetch_images,
    format_explain_response,
    message_link_tool,
)

__plugin_meta__ = PluginMetadata(
    name="这是什么",
    description="使用大模型解释回复或输入的文字、图片、网页与 PDF",
    usage="回复一条消息并发送 zssm，可用 --model 临时指定模型、-r 渲染图片、-a 启用联网工具，并在后面补充关注点",
    supported_adapters=inherit_supported_adapters("nonebot_plugin_alconna", "nonebot_plugin_user"),
)

SYSTEM_PROMPT = Path(__file__).with_name("prompt.txt").read_text(encoding="utf-8")

zssm_cmd = on_alconna(
    Alconna(
        "zssm",
        Args["content?", AllParam],
        Option("--model", Args["model#模型名称", str], help_text="本次使用指定模型"),
        Option("-r|--render", default=False, action=store_true, help_text="渲染 Markdown 为图片"),
        Option("-a|--agent", default=False, action=store_true, help_text="启用联网搜索等工具"),
        meta=CommandMeta(
            description=__plugin_meta__.description,
            example=__plugin_meta__.usage,
        ),
    ),
    block=True,
    rule=NON_PRIVATE_RULE,
    permission=MESSAGE,
    extensions=[ReplyRecordExtension()],
)


@zssm_cmd.handle()
async def zssm_handle(
    msg_id: MsgId,
    ext: ReplyRecordExtension,
    event: Event,
    bot: Bot,
    state: T_State,
    user: UserSession,
    content: Match[UniMessage],
    selected_model: Query[str] = Query("model.model"),
    render: Query[bool] = Query("render.value", False),
    use_agent: Query[bool] = Query("agent.value", False),
) -> None:
    """收集被回复消息与关注点，并交给解释模式处理。"""
    current_message = content.result if content.available else UniMessage()
    reply = ext.get_reply(msg_id)
    target = current_message.extract_plain_text().strip()
    focus = ""
    images = [segment for segment in current_message if isinstance(segment, Image)]
    input_notices: list[str] = []
    if reply:
        quoted = UniMessage()
        if reply.msg:
            reply_message = reply.msg
            if isinstance(reply_message, str):
                reply_message = event.get_message().__class__(reply_message)
            quoted = UniMessage.of(reply_message, bot=bot)
        quoted_text = quoted.extract_plain_text().strip()
        quoted_images = [segment for segment in quoted if isinstance(segment, Image)]
        if quoted_text or quoted_images:
            target, focus = quoted_text, target
            images = [*quoted_images, *images]
        else:
            input_notices.append("引用的消息中没有可读取的文字或图片")

    if not target and not focus and not images:
        message = f"{input_notices[0]}。请输入需要解释的内容" if input_notices else "请回复或输入需要解释的内容"
        await UniMessage.text(message).finish(reply_to=msg_id)

    if not plugin_config.get_model_names():
        await UniMessage.text("未配置任何模型，请先在 .env 中配置 LLM__MODELS").finish(reply_to=msg_id)
    overview = await get_model_overview(user.session_id)
    names = overview.available_model_names
    if not names:
        await UniMessage.text("本群未启用任何模型，请联系超级管理员配置").finish(reply_to=msg_id)
    if not overview.zssm_model_name:
        await UniMessage.text("本群未启用支持文本的模型，请联系超级管理员配置").finish(reply_to=msg_id)
    model_name = selected_model.result if selected_model.available else overview.zssm_model_name
    if model_name not in names:
        await UniMessage.text(f"本群未启用解释模型：{model_name}，可用：{'、'.join(names)}").finish(reply_to=msg_id)
    capabilities = plugin_config.get_model(model_name).capabilities
    if selected_model.available and ModelCapability.TEXT not in capabilities:
        await UniMessage.text(f"解释模型 {model_name} 未声明 text 能力，不能用于文本解释").finish(reply_to=msg_id)

    logger.info(
        "解释模式开始（模型={}，目标字符={}，关注字符={}，图片={}）",
        model_name,
        len(target),
        len(focus),
        len(images),
    )
    await send_reaction("thinking", message_id=msg_id)
    stage = "输入准备"
    from ...shared.chat.handler import LLMHandler

    handler: LLMHandler | None = None
    try:
        image_contents, image_notices = await fetch_images(images, event, bot, state)
        input_notices.extend(image_notices)
        if not target and not focus and not image_contents:
            raise ValueError("。".join(input_notices))
        urls = extract_urls(target, focus)[: max(0, plugin_config.zssm_max_resources)]
        image_descriptions = ""
        vision_completion = None
        final_images = image_contents or None
        if image_contents and ModelCapability.VISION not in capabilities:
            stage = "视觉模型选择"
            vision_model = overview.zssm_vision_model_name
            if not vision_model:
                raise ValueError("解释模型未声明 vision 能力，且本群没有已启用并声明 vision 能力的模型")
            stage = "视觉模型请求"
            image_descriptions, vision_completion = await describe_images(vision_model, image_contents)
            final_images = None

        user_prompt = build_user_prompt(
            target,
            focus,
            len(image_contents),
            urls,
            image_descriptions,
        )
        stage = "解释模型请求"
        handler = LLMHandler(
            model_name,
            system_prompt=SYSTEM_PROMPT,
            enable_tools=use_agent.result,
        )
        logger.info(
            "解释模式调用模型（会话={}，模型={}，直传图片={}，候选链接={}）",
            handler.log_id,
            model_name,
            len(final_images or []),
            len(urls),
        )
        completion = await handler.ask(user_prompt, final_images, extra_tools=[message_link_tool(urls)] if urls else [])
        logger.info("解释模式模型调用完成（会话={}，模型={}）", handler.log_id, completion.model)
        stage = "响应解析"
        if vision_completion:
            completion.usage = vision_completion.usage + completion.usage
            completion.elapsed_seconds += vision_completion.elapsed_seconds
            completion.model = f"{vision_completion.model}→{completion.model}"
        content_text, _ = split_content(completion)
        completion.content = format_explain_response(content_text)
        if input_notices:
            completion.content = f"{'。'.join(input_notices)}。\n\n{completion.content}"
    except (ProviderError, ValueError) as e:
        logger.warning(
            "解释模式失败（会话={}，模型={}，阶段={}，错误类型={}，错误={}）",
            handler.log_id if handler else "-",
            model_name,
            stage,
            type(e).__name__,
            e,
        )
        await send_reaction("fail", message_id=msg_id)
        await UniMessage.text(f"解释失败：{e}").finish(reply_to=msg_id)
    except Exception as e:
        logger.opt(exception=e).error(
            "解释模式出现未预期的错误（会话={}，模型={}，阶段={}，错误类型={}）",
            handler.log_id if handler else "-",
            model_name,
            stage,
            type(e).__name__,
        )
        await send_reaction("fail", message_id=msg_id)
        await UniMessage.text("解释失败，请稍后重试").finish(reply_to=msg_id)
    else:
        await send_reaction("done", message_id=msg_id)
        await ReplySender(send_md_pic=render.result, log_id=handler.log_id).send(completion, reply_to=msg_id)
