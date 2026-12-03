"""测试工具参数的结构，以及 Agent 工具集的执行与返回。"""

from asyncio import sleep
from typing import Annotated

import pytest
from nonebug import App
from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset
from pytest_mock import MockerFixture


def _latest_tool_returns(messages: list[ModelMessage]) -> dict[str, ToolReturnPart]:
    request = messages[-1]
    assert isinstance(request, ModelRequest)
    return {part.tool_call_id: part for part in request.parts if isinstance(part, ToolReturnPart)}


def _retry_errors(part: ToolReturnPart) -> list[tuple[str, list[str | int]]]:
    assert part.outcome == "retried"
    assert isinstance(part.content, list)
    return [(error["type"], error["loc"]) for error in part.content]


async def test_tool_context_comes_from_the_session(app: App, mocker: MockerFixture, ask_with_function_model):
    from src.plugins.llm.tools import ToolContext

    logger_info = mocker.patch("src.plugins.llm.shared.chat.handler.logger.info")
    received = []

    class Scores(BaseModel):
        values: list[Annotated[int, Field(gt=0)]]

    def total(ctx: RunContext[ToolContext], scores: Scores, detailed: bool = True) -> int:
        """计算分数总和。

        Args:
            scores: 正整数分数
        """
        received.append((scores, detailed, ctx.deps))
        return sum(scores.values)

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert [tool.name for tool in info.function_tools] == ["total"]
        if len(messages) == 1:
            schema = info.function_tools[0].parameters_json_schema
            assert schema["required"] == ["scores"]
            assert list(schema["properties"]) == ["scores", "detailed"]
            assert schema["additionalProperties"] is False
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
                        '{"scores": {"values": ["2", 3]}, "detailed": "false"}',
                        tool_call_id="allowed",
                    ),
                    ToolCallPart(
                        "total",
                        {"scores": {"values": [2, 3]}, "ctx": {"session_id": "forged"}},
                        tool_call_id="forged",
                    ),
                ]
            )
        returns = _latest_tool_returns(messages)
        assert _retry_errors(returns["invalid"]) == [("greater_than", ["scores", "values", 0])]
        assert _retry_errors(returns["forged"]) == [("extra_forbidden", ["ctx"])]
        assert returns["allowed"].content == 5
        return ModelResponse(parts=[TextPart("回答")])

    completion = await ask_with_function_model(model, tools=[Tool(total)], session_id="trusted-session")

    assert completion.content == "回答"
    assert received == [(Scores(values=[2, 3]), False, ToolContext(session_id="trusted-session"))]
    log_text = " ".join(map(str, logger_info.call_args_list))
    assert "scores、detailed" in log_text
    for private_value in ("trusted-session", "forged"):
        assert private_value not in log_text


async def test_agent_toolset_resolves_postponed_annotations(app: App, ask_with_function_model):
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

    assert (await ask_with_function_model(model, tools=[Tool(add)])).content == "计算完毕"


async def test_agent_retries_invalid_arguments_without_running_the_tool(app: App, ask_with_function_model):
    received = []

    async def check(score: Annotated[int, Field(gt=0)]) -> str:
        received.append(score)
        if score == 2:
            raise ValueError("private-service-details")
        return "有效分数"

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
        if "fixed" in returns:
            assert returns["fixed"].content == "有效分数"
            return ModelResponse(parts=[TextPart("检查完毕")])
        assert _retry_errors(returns["missing"]) == [("missing", ["score"])]
        assert _retry_errors(returns["invalid"]) == [("greater_than", ["score"])]
        assert _retry_errors(returns["invalid-shape"]) == [("dict_type", [])]
        assert returns["exception"].content == "错误：工具 check 执行失败"
        assert returns["unknown"].outcome == "retried"
        assert "Unknown tool name: 'unknown'" in returns["unknown"].model_response_str()
        return ModelResponse(parts=[ToolCallPart("check", {"score": 3}, tool_call_id="fixed")])

    assert (await ask_with_function_model(model, tools=[Tool(check)])).content == "检查完毕"
    assert received == [2, 3]


async def test_agent_toolset_logs_metadata_without_values(app: App, mocker: MockerFixture, ask_with_function_model):
    logger_info = mocker.patch("src.plugins.llm.shared.chat.handler.logger.info")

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

    await ask_with_function_model(model, tools=[Tool(lookup)])

    log_text = " ".join(map(str, logger_info.call_args_list))
    for value in ("lookup", "query", "api_key"):
        assert value in log_text
    for value in ("private-query", "secret-key", "private-result"):
        assert value not in log_text


async def test_agent_toolset_requires_draw_context(app: App):
    from src.plugins.llm.tools import IMAGE_TOOL_NAME, ToolContext, collect_tools

    def model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(IMAGE_TOOL_NAME, {"prompt": "猫"}, tool_call_id="draw")])
        assert _latest_tool_returns(messages)["draw"].content == "错误：本轮未启用生图工具"
        return ModelResponse(parts=[TextPart("无法生成图片")])

    toolset = FunctionToolset(collect_tools(enable_tools=False, allow_image=True))
    agent = Agent(FunctionModel(model), deps_type=ToolContext)
    await agent.run("画一只猫", toolsets=[toolset])


async def test_agent_toolset_keeps_generated_image_in_metadata(app: App, mocker: MockerFixture):
    from src.plugins.llm.schemas import ImageResult, image_from_bytes
    from src.plugins.llm.shared.drawing.tool import ImageToolContext, ImageToolOptions, ImageToolTurn
    from src.plugins.llm.tools import IMAGE_TOOL_NAME, ToolContext, collect_tools

    image = image_from_bytes(b"\xff\xd8\xffimage")
    assert image.media_type == "image/jpeg"
    image_result = ImageResult("本地画图", [image], None, 0.5)
    image_task = mocker.Mock(run=mocker.AsyncMock(return_value=(image_result, None)))

    async def select(*_args, **_kwargs):
        await sleep(0)
        return image_task

    select_image_task = mocker.patch("src.plugins.llm.shared.drawing.tool.select_image_task", side_effect=select)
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

    toolset = FunctionToolset(collect_tools(enable_tools=False, allow_image=True))
    agent = Agent(FunctionModel(model), deps_type=ToolContext)
    result = await agent.run(
        "请画一只猫", deps=ImageToolContext(session_id="session", image_turn=turn), toolsets=[toolset]
    )

    metadata = [part.metadata for part in _latest_tool_returns(result.new_messages()[:-1]).values() if part.metadata]
    assert metadata == [image_result]
    assert result.output == "画好了"
    assert turn.result is image_result
    select_image_task.assert_awaited_once()
    image_task.run.assert_awaited_once_with("猫", session_affinity="affinity", images=None)


@pytest.mark.parametrize(
    ("bad_prompt", "use_reference", "reason"),
    [
        ("  ", False, "请提供绘图描述"),
        ("改图", True, "本轮没有可用于改图的参考图"),
        ("输出 PNG 和 JPEG", False, "包含多个格式要求"),
        ("画一张 GIF", False, "本群没有满足绘图要求的模型"),
    ],
)
async def test_image_tool_can_retry_after_preflight_failure(app, mocker, bad_prompt, use_reference, reason):
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.schemas import ImageResult, image_from_bytes
    from src.plugins.llm.shared.drawing.tool import ImageToolOptions, ImageToolTurn

    image_result = ImageResult("本地画图", [image_from_bytes(b"\xff\xd8\xffimage")], None, 0.5)
    run = mocker.AsyncMock(return_value=(image_result, None))

    async def select(_session, requirements, **_kwargs):
        if requirements.output_format == "gif":
            raise ProviderError("本群没有满足绘图要求的模型")
        return mocker.Mock(run=run)

    mocker.patch("src.plugins.llm.shared.drawing.tool.select_image_task", side_effect=select)
    turn = ImageToolTurn("session", "affinity", ImageToolOptions())
    with pytest.raises(ProviderError, match=reason):
        await turn.run(bad_prompt, use_reference=use_reference)
    assert not turn.attempted
    assert turn.error is not None
    run.assert_not_awaited()

    assert await turn.run("画一只猫", use_reference=False) is image_result
    run.assert_awaited_once_with("画一只猫", session_affinity="affinity", images=None)
    assert turn.attempted
    assert turn.error is None
