"""为当前提问收集原生工具，并传入机器人的会话信息。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from nonebot import get_loaded_plugins

from ..config import plugin_config
from ..providers.support import USER_AGENT, ProviderError

if TYPE_CHECKING:
    from pydantic_ai import Tool


IMAGE_TOOL_NAME = "generate_image"


@dataclass(frozen=True)
class ToolContext:
    """由机器人提供的会话信息。"""

    session_id: str = ""


def configured_web_fetch_tool() -> Tool[ToolContext]:
    from pydantic_ai.common_tools.web_fetch import web_fetch_tool

    return web_fetch_tool(
        max_content_length=plugin_config.web_fetch_max_chars,
        max_download_bytes=plugin_config.web_fetch_max_bytes,
        timeout=plugin_config.web_fetch_timeout,
        headers={"User-Agent": USER_AGENT},
    )


def collect_tools(*, enable_tools: bool, allow_image: bool) -> list[Tool[ToolContext]]:
    """只在当前提问允许工具时读取插件声明。"""
    if not enable_tools and not allow_image:
        return []

    from pydantic_ai import Tool

    tools: list[Tool[ToolContext]] = []
    if allow_image:
        from ..shared.drawing.tool import generate_image

        tools.append(Tool(generate_image, name=IMAGE_TOOL_NAME, docstring_format="google"))
    if not enable_tools:
        return tools

    from ddgs.ddgs import DDGS
    from pydantic_ai.common_tools.duckduckgo import duckduckgo_search_tool

    search = duckduckgo_search_tool(
        duckduckgo_client=DDGS(proxy=plugin_config.web_proxy, timeout=plugin_config.web_search_timeout),
        max_results=plugin_config.web_search_max_results,
    )
    search.name = "web_search"
    tools.extend([configured_web_fetch_tool(), search])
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
