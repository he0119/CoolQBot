"""额度查询 Provider 抽象与共用数据结构。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import httpx

from ...config import plugin_config
from ...providers.support import USER_AGENT

if TYPE_CHECKING:
    from collections.abc import Hashable
    from decimal import Decimal

    from ...config import BaseQuotaConfig, ModelConfig


class QuotaError(Exception):
    """额度查询失败。"""


@dataclass
class QuotaItem:
    """统一后的单项额度信息。"""

    name: str
    amount: Decimal
    currency: str
    details: list[tuple[str, Decimal]] = field(default_factory=list)


@dataclass
class QuotaResult:
    """统一后的额度查询结果。"""

    items: list[QuotaItem]
    available: bool | None = None


class QuotaProvider(ABC):
    """额度查询 Provider 基类。"""

    endpoint_path: str
    """未显式配置 API 地址时，相对于服务域名根目录的接口路径。"""

    def __init__(self, config: BaseQuotaConfig, model: ModelConfig) -> None:
        self.config = config
        self.model = model

    @property
    def default_base_url(self) -> str:
        """模型的实际服务地址，与自动复用的模型密钥配对。"""
        return self.model.base_url or plugin_config.base_url

    @property
    def api_url(self) -> str:
        """解析完整的额度查询地址。"""
        if self.config.api_url:
            return self.config.api_url

        base_url = self.default_base_url
        if not base_url:
            raise QuotaError("额度查询未配置 API 地址或 LLM__BASE_URL")
        try:
            return urljoin(base_url, self.endpoint_path)
        except ValueError:
            raise QuotaError("额度查询接口地址无效") from None

    def build_headers(self) -> dict[str, str]:
        """构造请求头。"""
        return {"User-Agent": USER_AGENT}

    @property
    def request_key(self) -> tuple[object, ...]:
        """标识可合并为同一次 HTTP 请求的配置。"""
        proxy = self.config.proxy if self.config.proxy is not None else self.model.proxy
        return (
            type(self),
            self.api_url,
            tuple(sorted(self.build_headers().items())),
            proxy,
            self.config.timeout,
        )

    @property
    def result_selector(self) -> Hashable:
        """标识同一请求结果中的模型视图；子类可按桶等筛选项覆盖。"""
        return None

    @abstractmethod
    def parse_response(self, data: object) -> QuotaResult:
        """解析服务商响应。"""

    def select_result(self, result: QuotaResult) -> QuotaResult:
        """从共享查询结果中选出当前模型需要的部分。"""
        return result

    async def query_shared(self) -> QuotaResult:
        """请求并解析可供同组模型共享的完整额度信息。"""
        proxy = self.config.proxy if self.config.proxy is not None else self.model.proxy
        try:
            async with httpx.AsyncClient(proxy=proxy) as client:
                response = await client.get(
                    self.api_url,
                    headers=self.build_headers(),
                    timeout=self.config.timeout,
                )
                response.raise_for_status()
                return self.parse_response(response.json())
        except httpx.TimeoutException:
            raise QuotaError("额度查询超时，请稍后再试") from None
        except (httpx.InvalidURL, httpx.UnsupportedProtocol):
            raise QuotaError("额度查询接口或代理地址无效") from None
        except (httpx.HTTPError, ValueError):
            raise QuotaError("获取额度信息失败，请稍后再试") from None

    async def query(self) -> QuotaResult:
        """查询并筛选当前模型的额度信息。"""
        return self.select_result(await self.query_shared())
