"""为当前提问收集原生工具，并传入机器人的会话信息。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from nonebot import get_loaded_plugins

from ..model_support import ProviderError

if TYPE_CHECKING:
    from pydantic_ai import Tool


IMAGE_TOOL_NAME = "generate_image"


@dataclass(frozen=True)
class ToolContext:
    """由机器人提供的会话信息。"""

    session_id: str = ""


def collect_tools(*, enable_tools: bool, allow_image: bool) -> list[Tool[ToolContext]]:
    """只在当前提问允许工具时读取插件声明。"""
    if not enable_tools and not allow_image:
        return []

    from pydantic_ai import Tool

    tools: list[Tool[ToolContext]] = []
    if allow_image:
        from .image import generate_image

        tools.append(Tool(generate_image, name=IMAGE_TOOL_NAME, docstring_format="google"))
    if not enable_tools:
        return tools

    from .search import web_search
    from .web import web_fetch

    tools.extend([Tool(web_fetch, docstring_format="google"), Tool(web_search, docstring_format="google")])
    sources = {tool.name: "大模型插件" for tool in tools}
    sources[IMAGE_TOOL_NAME] = "大模型插件"
    for plugin in sorted(get_loaded_plugins(), key=lambda plugin: plugin.id_):
        if plugin.metadata is None or "llm_tools" not in plugin.metadata.extra:
            continue
        factory = plugin.metadata.extra["llm_tools"]
        if not callable(factory):
            raise ProviderError(f"插件 {plugin.id_} 的 llm_tools 必须是可调用的函数")
        plugin_tools = factory()
        if not isinstance(plugin_tools, list):
            raise ProviderError(f"插件 {plugin.id_} 的 llm_tools 必须返回工具列表")
        for tool in plugin_tools:
            if not isinstance(tool, Tool):
                raise ProviderError(f"插件 {plugin.id_} 提供了无效的工具")
            if previous := sources.get(tool.name):
                raise ProviderError(f"工具 {tool.name} 重复注册（{previous}、{plugin.id_}）")
            tools.append(tool)
            sources[tool.name] = plugin.id_
    return tools
