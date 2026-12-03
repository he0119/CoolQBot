"""llm 插件测试的公共配置

每个测试结束后清空群组配置表，避免会话 ID 在测试间互相污染。
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from itertools import count
from typing import TYPE_CHECKING

import httpx
import httpx2
import pytest
from respx.mocks import HTTPCoreMocker
from respx.models import AllMockedAssertionError, PassThrough
from sqlalchemy import delete

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from nonebug import App
    from pydantic_ai import Tool
    from pydantic_ai.models.function import FunctionDef

    from src.plugins.llm.schemas import Completion


@contextmanager
def _map_transport_errors() -> Iterator[None]:
    try:
        yield
    except httpx.TransportError as error:
        error_type = getattr(httpx2, type(error).__name__, httpx2.TransportError)
        raise error_type(str(error)) from error


class _RespxResponseStream(httpx2.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream | httpx.SyncByteStream):
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with _map_transport_errors():
            if isinstance(self._stream, httpx.AsyncByteStream):
                async for chunk in self._stream:
                    yield chunk
            else:
                for chunk in self._stream:
                    yield chunk

    async def aclose(self) -> None:
        with _map_transport_errors():
            if isinstance(self._stream, httpx.AsyncByteStream):
                await self._stream.aclose()
            else:
                self._stream.close()


@pytest.fixture(autouse=True)
def bridge_httpx2_respx(monkeypatch: pytest.MonkeyPatch):
    """让新版模型客户端使用 respx 模拟路由，同时保留 HTTPX 原有的拦截。"""

    async def handle_async_request(_transport: httpx2.AsyncHTTPTransport, request: httpx2.Request) -> httpx2.Response:
        mock_request = httpx.Request(
            request.method,
            str(request.url),
            headers=request.headers.raw,
            content=await request.aread(),
            extensions=request.extensions,
        )
        # respx 的装饰器和 fixture 都在发送请求时使用当前注册的路由。
        try:
            with _map_transport_errors():
                response = await HTTPCoreMocker.async_handler(mock_request)
        except (AllMockedAssertionError, PassThrough) as error:
            pytest.fail(str(error))
        if response is None:
            pytest.fail(f"RESPX: {mock_request!r} not mocked!")

        return httpx2.Response(
            response.status_code,
            headers=response.headers.raw,
            stream=_RespxResponseStream(response.stream),
            extensions=response.extensions,
        )

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", handle_async_request)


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
