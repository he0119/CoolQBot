"""使用本群的生图模型直接绘图。"""

from arclet.alconna import AllParam, store_true
from nonebot.adapters import Bot, Event
from nonebot.permission import MESSAGE
from nonebot.plugin import PluginMetadata, inherit_supported_adapters
from nonebot.typing import T_State
from nonebot_plugin_alconna import Alconna, Args, CommandMeta, Match, MsgId, Option, Query, UniMessage, on_alconna
from nonebot_plugin_alconna.builtins.extensions.telegram import TelegramSlashExtension
from nonebot_plugin_user import UserSession

from src.utils.permission import SuperUserShortcutExtension

from ...rules import NON_PRIVATE_RULE
from ...shared.drawing.command import ImageOptions, draw_options, handle_draw

__plugin_meta__ = PluginMetadata(
    name="大模型绘图",
    description="直接使用本群生图模型，识别描述中的格式、尺寸和宽高比",
    usage="使用 /draw 加绘图描述，或用 /draw -c 开始多轮续画",
    supported_adapters=inherit_supported_adapters("nonebot_plugin_alconna", "nonebot_plugin_user"),
)

draw_command = Alconna(
    "draw",
    Args["content?#描述", AllParam],
    Option("-c|--context", default=False, action=store_true, help_text="使用同一 Responses 生图模型续画"),
    Option("--model", Args["model#生图配置名", str], help_text="旧选项已改义，现为 --image-model 的别名"),
    *draw_options(),
    meta=CommandMeta(
        description=__plugin_meta__.description,
        example="/draw 画一张 1024 像素见方的动态贴纸",
    ),
)

draw_cmd = on_alconna(
    draw_command,
    use_cmd_start=True,
    block=True,
    rule=NON_PRIVATE_RULE,
    permission=MESSAGE,
    extensions=[TelegramSlashExtension(), SuperUserShortcutExtension()],
)


@draw_cmd.handle()
async def draw_handle(
    bot: Bot,
    event: Event,
    state: T_State,
    msg_id: MsgId,
    user: UserSession,
    content: Match[UniMessage],
    use_context: Query[bool] = Query("context.value", False),
    model_name: Query[str] = Query("model.model", ""),
    image_name: Query[str] = Query("image_model.name", ""),
    image_format: Query[str] = Query("format.type", ""),
    image_size: Query[str] = Query("size.size", ""),
    image_hd: Query[bool] = Query("hd.value", False),
    image_frames: Query[str] = Query("frames.count", ""),
) -> None:
    await handle_draw(
        draw_cmd,
        bot,
        event,
        state,
        msg_id,
        user,
        content,
        use_context=use_context.result,
        legacy_name=model_name.result,
        image_options=ImageOptions(
            image_name.result, image_format.result, image_size.result, image_hd.result, image_frames.result
        ),
    )
