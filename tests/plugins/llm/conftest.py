"""llm 插件测试的公共配置

每个测试结束后清空群组配置表，避免会话 ID 在测试间互相污染。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from itertools import count
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete

if TYPE_CHECKING:
    from httpx2_respx import MockRouter
    from nonebug import App
    from pydantic_ai import Tool
    from pydantic_ai.models.function import FunctionDef

    from src.plugins.llm.schemas import Completion


@pytest.fixture(autouse=True)
def mock_httpx2_requests(respx_mock: MockRouter):
    """只依赖 respx_mock：本目录的每个测试都在 respx_mock 下运行，和原来的桥接一样，httpx2 请求不会发到真实网络，没有路由匹配的请求直接让测试失败。"""


@pytest.fixture
def ask_with_function_model(monkeypatch: pytest.MonkeyPatch):
    """让实际会话处理器使用本地函数模拟模型回复。"""
    from pydantic_ai.models.function import FunctionModel

    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.shared.chat import handler

    async def ask(model: FunctionDef, *, tools: list[Tool] | None = None, session_id: str = "") -> Completion:
        @asynccontextmanager
        async def open_function_model(_config: ModelConfig, *, session_affinity: str):
            yield FunctionModel(model)

        config = ModelConfig(name="tool-test", base_url="https://example.com")
        with monkeypatch.context() as patch:
            patch.setattr(plugin_config, "models", [config])
            patch.setattr(handler, "open_model", open_function_model)
            if tools is not None:
                patch.setattr(handler, "collect_tools", lambda **_: tools)
            return await handler.LLMHandler(config.name, session_id=session_id).ask("测试工具")

    return ask


@pytest.fixture
async def app(app: App):
    yield app
    from nonebot_plugin_orm import get_session

    from src.plugins.llm.models import GroupLLMConfig

    async with get_session() as session, session.begin():
        await session.execute(delete(GroupLLMConfig))


@pytest.fixture
def mock_models(mocker):
    """配置一个测试用的模型列表，避免污染全局配置"""
    from src.plugins.llm.config import ModelConfig, plugin_config

    config = ModelConfig(
        name="test-model",
        provider="openai_chat_completions",
        base_url="https://api.example.com",
        api_key="sk-test",
    )
    mocker.patch.object(plugin_config, "models", [config])
    mocker.patch("src.plugins.llm.plugins.chat.get_available_model_names", return_value=["test-model"])
    mocker.patch("src.plugins.llm.plugins.chat.get_model_name", return_value="test-model")
    mocker.patch("src.plugins.llm.shared.chat.handler.perf_counter", side_effect=count(10.0, 5.1))
    reaction = mocker.patch("src.plugins.llm.plugins.chat.send_reaction")
    return config, reaction
