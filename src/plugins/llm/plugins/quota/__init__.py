"""查询本群已启用的大模型额度。"""

from arclet.alconna import store_true
from nonebot.permission import MESSAGE
from nonebot.plugin import PluginMetadata, inherit_supported_adapters
from nonebot_plugin_alconna import Alconna, Args, CommandMeta, Option, Query, on_alconna
from nonebot_plugin_alconna.builtins.extensions.telegram import TelegramSlashExtension
from nonebot_plugin_user import UserSession

from ...config import plugin_config
from ...data_source import get_model_overview
from ...rules import NON_PRIVATE_RULE
from .base import QuotaError
from .data_source import get_quota, get_quotas

__plugin_meta__ = PluginMetadata(
    name="大模型额度查询",
    description="查询本群已启用的大模型的剩余额度",
    usage="使用 /quota [模型名] 查询剩余额度，或使用 /quota --all 查询本群已启用的全部模型",
    supported_adapters=inherit_supported_adapters("nonebot_plugin_alconna", "nonebot_plugin_user"),
)

quota_cmd = on_alconna(
    Alconna(
        "quota",
        Args["model?#模型名称", str],
        Option("-a|--all", default=False, action=store_true, help_text="查询本群全部模型额度"),
        meta=CommandMeta(
            description=__plugin_meta__.description,
            example=__plugin_meta__.usage,
            compact=True,  # 保留 /额度模型名 等原有快捷写法。
        ),
    ),
    aliases={"额度"},
    use_cmd_start=True,
    block=True,
    rule=NON_PRIVATE_RULE,
    permission=MESSAGE,
    extensions=[TelegramSlashExtension()],
)

# 旧入口的 quota 必须是完整的命令词，后面的模型名和选项交给额度命令。
quota_cmd.shortcut(r"llm\s+quota(?=\s|$)", command="quota", prefix=True, humanized="llm quota [模型名|--all]")


async def _get_default_quota(names: list[str], default_name: str) -> str:
    if default_name in names and plugin_config.get_model(default_name).quota is not None:
        return await get_quota(plugin_config.resolve(default_name))

    enabled = [plugin_config.get_model(name) for name in names]
    candidates = [model.name for model in enabled if model.quota is not None]
    if len(candidates) == 1:
        return await get_quota(plugin_config.resolve(candidates[0]))
    if candidates:
        raise QuotaError(f"本群有多个模型配置了额度查询：{'、'.join(candidates)}。请指定模型名，或使用 /quota --all")

    invalid = [model for model in enabled if model.quota_config_error]
    if invalid:
        return await get_quotas(invalid)
    raise QuotaError("本群已启用的模型均未配置额度查询")


@quota_cmd.handle()
async def quota_handle(
    user: UserSession,
    model: Query[str] = Query("model"),
    query_all: Query[bool] = Query("all.value", False),
):
    if not plugin_config.get_model_names():
        await quota_cmd.finish("未配置任何模型，请先在 .env 中配置 LLM__MODELS")
    overview = await get_model_overview(user.session_id)
    names = overview.available_model_names
    if not names:
        await quota_cmd.finish("本群未启用任何模型，请联系超级管理员配置", at_sender=True)

    if query_all.result and model.available:
        await quota_cmd.finish("不能同时指定模型和 --all", at_sender=True)
    if model.available and model.result not in names:
        await quota_cmd.finish(f"本群未启用的模型：{model.result}，可用：{'、'.join(names)}", at_sender=True)

    try:
        if query_all.result:
            result = await get_quotas([plugin_config.resolve(name) for name in names])
        elif model.available:
            result = await get_quota(plugin_config.resolve(model.result))
        else:
            result = await _get_default_quota(names, overview.model_name)
    except (QuotaError, ValueError) as e:
        await quota_cmd.finish(str(e), at_sender=True)
    await quota_cmd.finish(result, at_sender=True)
