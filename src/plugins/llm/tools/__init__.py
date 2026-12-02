"""大模型工具调用

通过 `@registry.register(name, description)` 装饰器注册工具，运行时根据模型
请求的参数自动转换并执行，执行结果作为下一轮对话的上下文交回模型。

业务插件按需向注册表登记工具。当前内置天气与节假日查询，也可以继续在自己的模块中注册：

```python
from src.plugins.llm.tools import registry

@registry.register("get_weather", "查询指定城市的天气")
async def get_weather(city: str) -> str:
    \"\"\"查询天气

    Args:
        city: 城市名称
    \"\"\"
    return "晴，25 度"
```
"""

import inspect
import json
import re
from collections.abc import Callable, Collection
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import cached_property, wraps
from time import perf_counter
from typing import TYPE_CHECKING, Annotated, Any, get_type_hints

from nonebot.log import logger
from pydantic import BeforeValidator, Field

from ..schemas import ImageContent, ToolParam

if TYPE_CHECKING:
    from pydantic_ai import Tool
    from pydantic_ai.toolsets import AbstractToolset

    from ..schemas import ToolCall


@dataclass(frozen=True)
class ToolContext:
    """工具执行时的会话上下文，不暴露给模型。"""

    session_id: str = ""
    """群组会话 ID"""


@dataclass
class ToolResult:
    """工具执行结果：交回模型的文本，以及直接发送给用户的图片。"""

    text: str
    """交回模型的文本结果"""
    images: list[ImageContent] = field(default_factory=list)
    """生成后直接发送给用户的图片"""


@dataclass(frozen=True)
class _RegisteredTool:
    function: Callable[..., Any]
    name: str
    description: str
    needs_context: bool

    @cached_property
    def tool(self) -> "Tool[None]":
        from pydantic_ai import Tool

        return Tool(
            _parameter_signature(self.function, self.needs_context),
            name=self.name,
            description=self.description,
            takes_ctx=False,
        )


class ToolRegistry:
    """工具注册表"""

    def __init__(self) -> None:
        self._registry: dict[str, _RegisteredTool] = {}

    def __len__(self) -> int:
        return len(self._registry)

    def register(
        self,
        name: str,
        description: str,
        *,
        needs_context: bool = False,
    ) -> Callable[[Callable], Callable]:
        """注册工具

        Pydantic AI 按函数签名生成参数定义和校验器，无默认值的参数为必填。
        """

        def decorator(func: Callable) -> Callable:
            self._registry[name] = _RegisteredTool(func, name, description, needs_context)
            return func

        return decorator

    def names(self) -> list[str]:
        """已注册的全部工具名"""
        return list(self._registry)

    def to_params(self, names: Collection[str] | None = None) -> list[ToolParam]:
        """转换为与格式无关的工具定义列表；传入 names 时只保留这些工具"""
        params = []
        for name, info in self._registry.items():
            if names is not None and name not in names:
                continue
            definition = info.tool.tool_def
            params.append(
                ToolParam(
                    name=name,
                    description=definition.description or "",
                    parameters=_model_parameters(definition.parameters_json_schema),
                )
            )
        return params

    def toolset(self, names: Collection[str]) -> "AbstractToolset[ToolContext]":
        """为本轮对话提供授权的工具，由 Agent 调用并注入运行上下文。"""
        from pydantic_ai import FunctionToolset, RunContext, Tool, ToolReturn
        from pydantic_ai.tools import ToolDefinition

        def as_tool(info: _RegisteredTool) -> Tool[ToolContext]:
            definition = info.tool.tool_def
            parameters = _model_parameters(definition.parameters_json_schema)

            def prepare(_ctx: RunContext[ToolContext], tool: ToolDefinition) -> ToolDefinition:
                return replace(tool, parameters_json_schema=parameters)

            # 框架接收参数对象，再用现有校验器校验各字段，保留中文错误结果。
            async def run(ctx: RunContext[ToolContext], /, **arguments: Any) -> str | ToolReturn[str]:
                result = await self._execute(info, arguments, ctx.deps)
                if isinstance(result, ToolResult):
                    return ToolReturn(result.text, metadata=result)
                return result

            return Tool(run, name=definition.name, description=definition.description, prepare=prepare)

        return FunctionToolset([as_tool(info) for name, info in self._registry.items() if name in names])

    async def execute(self, call: "ToolCall", context: ToolContext | None = None) -> str | ToolResult:
        """执行一次工具调用，返回交回模型的结果

        执行失败时返回错误描述而非抛出异常，让模型有机会自行调整。
        """
        info = self._registry.get(call.name)
        if not info:
            logger.warning("LLM 请求了未注册的工具")
            return f"错误：未注册的工具 {call.name}"
        return await self._execute(info, call.arguments, context)

    @staticmethod
    async def _execute(
        info: _RegisteredTool, model_arguments: dict[str, Any], context: ToolContext | None
    ) -> str | ToolResult:
        started_at = perf_counter()
        definition = info.tool.tool_def
        name = definition.name
        schema = definition.parameters_json_schema
        # 继续忽略模型发来的未知字段。运行上下文也不在这个参数列表里。
        arguments = {key: model_arguments[key] for key in schema.get("properties", {}) if key in model_arguments}
        logger.info(
            "LLM 工具开始执行（工具={}，参数={}）",
            name,
            "、".join(arguments) or "无",
        )
        try:
            missing = [key for key in schema.get("required", []) if key not in arguments]
            if missing:
                logger.warning(
                    "LLM 工具缺少必填参数（工具={}，缺少={}，耗时={:.3f}s）",
                    name,
                    "、".join(missing),
                    perf_counter() - started_at,
                )
                return f"错误：缺少必填参数 {'、'.join(missing)}"

            arguments = info.tool.function_schema.validator.validate_python(arguments)
            if info.needs_context:
                if context is None:
                    return f"错误：工具 {name} 缺少运行上下文"
                arguments["context"] = context

            result = info.function(**arguments)
            if inspect.isawaitable(result):
                result = await result
        except Exception as e:
            logger.warning(
                "LLM 工具执行失败（工具={}，错误类型={}，耗时={:.3f}s）",
                name,
                type(e).__name__,
                perf_counter() - started_at,
            )
            return f"错误：工具 {name} 执行失败：{e}"

        output = (
            result.text
            if isinstance(result, ToolResult)
            else (result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))
        )
        logger.info(
            "LLM 工具执行完成（工具={}，结果字符={}，图片={}，耗时={:.3f}s）",
            name,
            len(output),
            len(result.images) if isinstance(result, ToolResult) else 0,
            perf_counter() - started_at,
        )
        return result if isinstance(result, ToolResult) else output


def _parameter_signature(func: Callable[..., Any], needs_context: bool) -> Callable[..., Any]:
    """提供给 Pydantic AI 的函数签名只含模型可以填写的参数。"""
    signature = inspect.signature(func)
    try:
        annotations = get_type_hints(func, include_extras=True)
    except (NameError, TypeError):
        annotations = {}
    docs = _parse_param_docs(func.__doc__ or "")
    parameters = []
    hints = {}
    for param in signature.parameters.values():
        if needs_context and param.name == "context":
            continue
        annotation = annotations.get(param.name, param.annotation)
        if annotation is inspect.Parameter.empty or isinstance(annotation, str):
            annotation = str
        if annotation is bool:
            annotation = Annotated[bool, BeforeValidator(_parse_chinese_bool)]
        # 保留中文参数说明，并让单个对象参数也保留自己的参数名。
        metadata = Field(description=docs[param.name]) if param.name in docs else Field()
        annotation = Annotated[annotation, metadata]  # pyright: ignore[reportInvalidTypeForm]
        parameters.append(param.replace(kind=inspect.Parameter.KEYWORD_ONLY, annotation=annotation))
        hints[param.name] = annotation

    @wraps(func)
    def wrapper(**kwargs: Any) -> Any:
        return func(**kwargs)

    wrapper.__annotations__ = hints
    public_signature = signature.replace(parameters=parameters, return_annotation=inspect.Signature.empty)
    setattr(wrapper, "__signature__", public_signature)
    return wrapper


def _parse_chinese_bool(value: Any) -> Any:
    if isinstance(value, str):
        return {"是": True, "否": False}.get(value, value)
    return value


def _model_parameters(schema: dict[str, Any]) -> dict[str, Any]:
    """保留原来发给模型的参数格式，包括可以省略的参数。"""
    schema = deepcopy(schema)
    schema.pop("additionalProperties", None)
    schema.setdefault("required", [])
    for prop in schema["properties"].values():
        prop.pop("default", None)
        prop.setdefault("description", "")
        if prop.get("anyOf") == [{"type": "string"}, {"type": "null"}]:
            del prop["anyOf"]
            prop["type"] = "string"
    return schema


def _parse_param_docs(docstring: str) -> dict[str, str]:
    """从 docstring 的 Args 小节中提取参数说明"""
    param_docs: dict[str, str] = {}
    in_args = False

    for line in docstring.splitlines():
        stripped = line.strip()
        if stripped.lower() in ("args:", "参数:"):
            in_args = True
            continue
        if not in_args:
            continue
        if not stripped:
            continue
        if match := re.match(r"^(\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$", stripped):
            param_docs[match.group(1)] = match.group(2).strip()
        else:
            in_args = False

    return param_docs


registry = ToolRegistry()
"""全局工具注册表"""

# 内置工具在注册表创建后导入，避免模块初始化时的循环依赖。
from . import image as image
from . import web as web
