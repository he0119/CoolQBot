"""测试工具参数的结构，以及 Agent 工具集的执行与返回。"""

from typing import Annotated

from nonebug import App
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel


async def test_tool_registry_validates_nested_parameters(app: App):
    from src.plugins.llm.schemas import ToolCall
    from src.plugins.llm.tools import ToolContext, ToolRegistry

    class Scores(BaseModel):
        values: list[Annotated[int, Field(gt=0)]]

    registry = ToolRegistry()
    received = []
    context = ToolContext(session_id="trusted-session")

    @registry.register("total", "计算分数总和", needs_context=True)
    def total(scores: Scores, *, context: ToolContext) -> int:
        """计算分数总和。

        参数:
            scores: 正整数分数
        """
        received.append((scores, context))
        return sum(scores.values)

    schema = registry.to_params()[0].parameters
    assert schema["required"] == ["scores"]
    assert list(schema["properties"]) == ["scores"]
    scores = schema["properties"]["scores"]
    assert scores["description"] == "正整数分数"
    definition = scores["$ref"].rsplit("/", 1)[-1]
    assert schema["$defs"][definition]["properties"]["values"]["items"] == {"type": "integer", "exclusiveMinimum": 0}

    error = await registry.execute(
        ToolCall(id="bad", name="total", arguments={"scores": {"values": ["0"]}}), context=context
    )
    assert isinstance(error, str)
    assert error.startswith("错误：工具 total 执行失败：")
    assert received == []

    result = await registry.execute(
        ToolCall(
            id="ok",
            name="total",
            arguments={"scores": {"values": ["2", 3]}, "context": {"session_id": "untrusted-session"}},
        ),
        context=context,
    )
    assert result == "5"
    assert received == [(Scores(values=[2, 3]), context)]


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
    def total(scores: Scores, detailed: bool = True, *, context: ToolContext) -> str:
        received.append((scores, detailed, context))
        return "计算成功"

    unauthorized = mocker.Mock()

    @registry.register("forbidden", "未授权工具")
    def forbidden() -> str:
        unauthorized()
        return "未授权"

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert [tool.name for tool in info.function_tools] == ["total"]
        schema = info.function_tools[0].parameters_json_schema
        assert schema == registry.to_params({"total"})[0].parameters
        assert list(schema["properties"]) == ["scores", "detailed"]
        if len(messages) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "total",
                        '{"scores": {"values": ["2", 3]}, "detailed": "否", "context": {"session_id": "forged"}}',
                        tool_call_id="allowed",
                    ),
                    ToolCallPart("forbidden", {}, tool_call_id="disallowed"),
                ]
            )
        assert _latest_tool_returns(messages)["allowed"].content == "计算成功"
        return ModelResponse(parts=[TextPart("回答")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({"total", "unknown"})])
    result = await agent.run("请计算分数", deps=context)

    assert result.output == "回答"
    assert received == [(Scores(values=[2, 3]), False, context)]
    unauthorized.assert_not_called()
    log_text = " ".join(map(str, logger_info.call_args_list))
    assert "scores、detailed" in log_text
    for private_value in ("trusted-session", "forged", "计算成功"):
        assert private_value not in log_text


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
                ]
            )
        returns = _latest_tool_returns(messages)
        assert returns["missing"].content == "错误：缺少必填参数 score"
        assert returns["invalid"].model_response_str().startswith("错误：工具 check 执行失败：")
        assert returns["exception"].content == "错误：工具 check 执行失败：暂时无法检查"
        assert returns["invalid-shape"].outcome == "retried"
        return ModelResponse(parts=[TextPart("无法检查")])

    agent = Agent(FunctionModel(model), deps_type=ToolContext, toolsets=[registry.toolset({"check"})])
    assert (await agent.run("检查分数", deps=ToolContext())).output == "无法检查"
    assert received == [2]


async def test_agent_toolset_keeps_generated_image_in_metadata(app: App, mocker):
    from src.plugins.llm.schemas import ImageContent, ImageResult
    from src.plugins.llm.tools import ToolContext, ToolResult, registry
    from src.plugins.llm.tools.image import IMAGE_TOOL_NAME, ImageToolContext, ImageToolOptions, ImageToolTurn

    image_result = ImageResult("本地画图", [ImageContent(b"\xff\xd8\xffimage", "image/jpeg")], None, 0.5)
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
