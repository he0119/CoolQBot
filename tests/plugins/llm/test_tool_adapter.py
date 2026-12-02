"""测试工具参数的结构，以及 Agent 工具集的执行与返回。"""

from typing import Annotated

from nonebug import App
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel


def _latest_tool_returns(messages: list[ModelMessage]) -> dict[str, ToolReturnPart]:
    request = messages[-1]
    assert isinstance(request, ModelRequest)
    return {part.tool_call_id: part for part in request.parts if isinstance(part, ToolReturnPart)}


async def test_agent_dispatches_only_authorized_registry_tools(app: App, mocker):
    from src.plugins.llm.tools import ToolContext, ToolRegistry

    logger_info = mocker.patch("src.plugins.llm.tools.logger.info")
    registry = ToolRegistry()
    received = []
    context = ToolContext(session_id="trusted-session")

    class Scores(BaseModel):
        values: list[Annotated[int, Field(gt=0)]]

    @registry.register("total", "计算分数总和", needs_context=True)
    def total(scores: Scores, detailed: bool = True, *, context: ToolContext) -> int:
        """计算分数总和。

        参数:
            scores: 正整数分数
        """
        received.append((scores, detailed, context))
        return sum(scores.values)

    unauthorized = mocker.Mock()

    @registry.register("forbidden", "未授权工具")
    def forbidden() -> str:
        unauthorized()
        return "未授权"

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert [tool.name for tool in info.function_tools] == ["total"]
        if len(messages) == 1:
            schema = info.function_tools[0].parameters_json_schema
            assert schema["required"] == ["scores"]
            assert list(schema["properties"]) == ["scores", "detailed"]
            scores = schema["properties"]["scores"]
            assert scores["description"] == "正整数分数"
            definition = scores["$ref"].rsplit("/", 1)[-1]
            assert schema["$defs"][definition]["properties"]["values"]["items"] == {
                "type": "integer",
                "exclusiveMinimum": 0,
            }
            return ModelResponse(
                parts=[
                    ToolCallPart("total", {"scores": {"values": ["0"]}}, tool_call_id="invalid"),
                    ToolCallPart(
                        "total",
                        '{"scores": {"values": ["2", 3]}, "detailed": "否", "context": {"session_id": "forged"}}',
                        tool_call_id="allowed",
                    ),
                    ToolCallPart("forbidden", {}, tool_call_id="disallowed"),
                ]
            )
        returns = _latest_tool_returns(messages)
        assert returns["invalid"].model_response_str().startswith("错误：工具 total 执行失败：")
        assert returns["allowed"].content == "5"
        assert returns["disallowed"].outcome == "retried"
        return ModelResponse(parts=[TextPart("回答")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({"total", "unknown"})])
    result = await agent.run("请计算分数", deps=context)

    assert result.output == "回答"
    assert received == [(Scores(values=[2, 3]), False, context)]
    unauthorized.assert_not_called()
    log_text = " ".join(map(str, logger_info.call_args_list))
    assert "scores、detailed" in log_text
    for private_value in ("trusted-session", "forged"):
        assert private_value not in log_text


async def test_agent_toolset_resolves_postponed_annotations(app: App):
    from src.plugins.llm.tools import ToolContext, ToolRegistry

    registry = ToolRegistry()

    @registry.register("add", "计算两数之和")
    def add(a: "int", b: "int", enabled: "bool" = True) -> str:
        """计算两数之和。

        Args:
            a: 第一个数
            b: 第二个数
        """
        return str(a + b) if enabled else "未启用计算"

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            (tool,) = info.function_tools
            assert tool.name == "add"
            schema = tool.parameters_json_schema
            assert schema["properties"]["a"] == {"type": "integer", "description": "第一个数"}
            assert schema["properties"]["enabled"]["type"] == "boolean"
            assert schema["required"] == ["a", "b"]
            return ModelResponse(parts=[ToolCallPart("add", {"a": "1", "b": 2}, tool_call_id="sum")])
        assert _latest_tool_returns(messages)["sum"].content == "3"
        return ModelResponse(parts=[TextPart("计算完毕")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({"add"})])
    await agent.run("求和", deps=ToolContext())


async def test_agent_toolset_returns_chinese_errors_without_repeating_side_effects(app: App):
    from src.plugins.llm.tools import ToolContext, ToolRegistry

    registry = ToolRegistry()
    received = []

    @registry.register("check", "检查分数")
    async def check(score: Annotated[int, Field(gt=0)]) -> str:
        received.append(score)
        raise ValueError("暂时无法检查")

    def model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart("check", {}, tool_call_id="missing"),
                    ToolCallPart("check", {"score": "0"}, tool_call_id="invalid"),
                    ToolCallPart("check", {"score": "2"}, tool_call_id="exception"),
                    ToolCallPart("check", "[]", tool_call_id="invalid-shape"),
                    ToolCallPart("unknown", {}, tool_call_id="unknown"),
                ]
            )
        returns = _latest_tool_returns(messages)
        assert returns["missing"].content == "错误：缺少必填参数 score"
        assert returns["invalid"].model_response_str().startswith("错误：工具 check 执行失败：")
        assert returns["exception"].content == "错误：工具 check 执行失败：暂时无法检查"
        assert returns["invalid-shape"].outcome == "retried"
        assert returns["unknown"].outcome == "retried"
        return ModelResponse(parts=[TextPart("无法检查")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({"check"})])
    assert (await agent.run("检查分数", deps=ToolContext())).output == "无法检查"
    assert received == [2]


async def test_agent_toolset_logs_metadata_without_values(app: App, mocker):
    from src.plugins.llm.tools import ToolContext, ToolRegistry

    logger_info = mocker.patch("src.plugins.llm.tools.logger.info")
    registry = ToolRegistry()

    @registry.register("lookup", "查询数据")
    def lookup(query: str, api_key: str) -> str:
        return "private-result"

    def model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart("lookup", {"query": "private-query", "api_key": "secret-key"}, tool_call_id="query")
                ]
            )
        assert _latest_tool_returns(messages)["query"].content == "private-result"
        return ModelResponse(parts=[TextPart("查询完毕")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({"lookup"})])
    await agent.run("查询数据", deps=ToolContext())

    log_text = " ".join(map(str, logger_info.call_args_list))
    for value in ("lookup", "query", "api_key"):
        assert value in log_text
    for value in ("private-query", "secret-key", "private-result"):
        assert value not in log_text


async def test_agent_toolset_requires_draw_context(app: App):
    from src.plugins.llm.tools import ToolContext, registry
    from src.plugins.llm.tools.image import IMAGE_TOOL_NAME

    def model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(IMAGE_TOOL_NAME, {"prompt": "猫"}, tool_call_id="draw")])
        assert _latest_tool_returns(messages)["draw"].content == f"错误：工具 {IMAGE_TOOL_NAME} 缺少运行上下文"
        return ModelResponse(parts=[TextPart("无法生成图片")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({IMAGE_TOOL_NAME})])
    await agent.run("画一只猫")


async def test_agent_toolset_keeps_generated_image_in_metadata(app: App, mocker):
    from src.plugins.llm.schemas import ImageResult, image_from_bytes
    from src.plugins.llm.tools import ToolContext, ToolResult, registry
    from src.plugins.llm.tools.image import IMAGE_TOOL_NAME, ImageToolContext, ImageToolOptions, ImageToolTurn

    image = image_from_bytes(b"\xff\xd8\xffimage")
    assert image.media_type == "image/jpeg"
    image_result = ImageResult("本地画图", [image], None, 0.5)
    image_task = mocker.Mock(run=mocker.AsyncMock(return_value=(image_result, None)))
    select_image_task = mocker.patch("src.plugins.llm.tools.image.select_image_task", return_value=image_task)
    turn = ImageToolTurn("session", "affinity", ImageToolOptions())

    def model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(IMAGE_TOOL_NAME, {"prompt": "猫"}, tool_call_id="draw-a"),
                    ToolCallPart(IMAGE_TOOL_NAME, {"prompt": "猫"}, tool_call_id="draw-b"),
                ]
            )
        texts = set()
        for part in _latest_tool_returns(messages).values():
            text, files = part.model_response_str_and_user_content()
            assert not files
            texts.add(text)
        assert texts == {
            "使用生图模型 本地画图 生成了 1 张图片，将随回复发送给用户。",
            "错误：生成图片失败：本轮绘图次数已用完，不会再次生成",
        }
        return ModelResponse(parts=[TextPart("画好了")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({IMAGE_TOOL_NAME})])
    result = await agent.run("请画一只猫", deps=ImageToolContext(session_id="session", image_turn=turn))

    metadata = [
        part.metadata
        for part in _latest_tool_returns(result.new_messages()[:-1]).values()
        if isinstance(part.metadata, ToolResult) and part.metadata.images
    ]
    assert [item.images for item in metadata] == [image_result.images]
    assert result.output == "画好了"
    assert turn.result is image_result
    select_image_task.assert_awaited_once()
    image_task.run.assert_awaited_once_with("猫", session_affinity="affinity", images=None)
