"""管理群组模型配置，加载对话、绘图、解释和额度查询子插件。"""

from pathlib import Path

import nonebot
from nonebot import require
from nonebot.plugin import PluginMetadata, inherit_supported_adapters

require("nonebot_plugin_orm")
require("nonebot_plugin_user")
require("nonebot_plugin_waiter")
require("nonebot_plugin_alconna")

from .management import llm_cmd

__plugin_meta__ = PluginMetadata(
    name="大模型",
    description="管理群组模型配置，加载对话、绘图、解释与额度查询",
    usage="使用 /llm 管理本群的模型和语音设置",
    supported_adapters=inherit_supported_adapters("nonebot_plugin_alconna", "nonebot_plugin_user"),
)

__all__ = ["llm_cmd"]

_sub_plugins = nonebot.load_plugins(str((Path(__file__).parent / "plugins").resolve()))
