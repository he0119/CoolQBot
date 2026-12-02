"""OpenAI Responses 的请求设置和客户端。"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.openai import OpenAIProvider

from .support import ProviderError

if TYPE_CHECKING:
    import httpx2
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.models.openai import OpenAIResponsesModelSettings
    from pydantic_ai.settings import ModelSettings

    from ..config import ModelConfig


def responses_settings(settings: ModelSettings, _params: ModelRequestParameters) -> ModelSettings:
    result = cast("OpenAIResponsesModelSettings", settings.copy())
    result.setdefault("openai_store", False)
    extra_body = settings.get("extra_body")
    body = extra_body.copy() if isinstance(extra_body, dict) else {}
    if isinstance(store := body.get("store"), bool):
        result["openai_store"] = store
        del body["store"]
    if isinstance(background := body.get("background"), bool):
        result["openai_background"] = background
        del body["background"]
    native_tools = body.pop("tools", [])
    if not isinstance(native_tools, list):
        raise ProviderError("Responses extra_body.tools 必须为工具数组")
    if native_tools:
        # 这里是服务商的标准工具声明，模型会把它们和原生函数工具一起发送。
        result["openai_native_tools"] = [*result.get("openai_native_tools", ()), *native_tools]
    result["extra_body"] = body
    return result


def build_responses_model(config: ModelConfig, client: httpx2.AsyncClient) -> OpenAIResponsesModel:
    sdk = AsyncOpenAI(base_url=config.base_url, api_key=config.api_key or "unused", max_retries=0, http_client=client)
    return OpenAIResponsesModel(config.model, provider=OpenAIProvider(openai_client=sdk))
