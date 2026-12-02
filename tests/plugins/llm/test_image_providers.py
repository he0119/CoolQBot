"""用模拟服务检查绘图接口的能力、请求参数和结果。"""

import base64
import json
from copy import deepcopy

import httpx
import httpx2
import pytest

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16
JPEG = b"\xff\xd8\xff" + b"1" * 16
GIF = b"GIF89a" + b"0" * 16
ENCODED_PNG = base64.b64encode(PNG).decode()
OFFICIAL_URL = "https://api.openai.com/v1"
GATEWAY_URL = "https://gateway.example"
IMAGE_TOOL = {"type": "image_generation"}
WEB_TOOL = {"type": "web_search"}


@pytest.mark.parametrize("model_id", ["gpt-image-2.5-sunburst", "gpt-image-2.5-flare-2026-09-08"])
async def test_official_static_model_edits_references(app, respx_mock, model_id):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import (
        ImageRequestOptions,
        generate_images,
        get_image_capabilities,
        image_options_error,
    )
    from src.plugins.llm.schemas import image_from_bytes

    extra_body = {
        "size": "1024x1024",
        "output_format": "jpeg",
        "quality": "high",
        "moderation": "low",
        "input_fidelity": "high",
        "safety_identifier": "test-user",
        "user": "",
        "output_compression": 0,
        "vendor_settings": {"debug": True},
        "frame_count": 9,
    }
    model = ModelConfig(
        name="painter",
        model=model_id,
        provider=ProviderName.OPENAI_IMAGES,
        base_url=OFFICIAL_URL,
        extra_body=extra_body,
    )
    caps = get_image_capabilities(model)
    assert caps.references
    assert caps.official_geometry
    assert caps.auto_size
    assert not caps.continuation
    assert not caps.gif
    assert not caps.explicit_frames
    assert caps.defaults == ImageRequestOptions("jpeg", "1024x1024")
    assert "不支持动态 GIF" in image_options_error(model, ImageRequestOptions(output_format="gif"))
    assert "16 的倍数" in image_options_error(model, ImageRequestOptions(size="1535x1024"))
    route = respx_mock.post(f"{OFFICIAL_URL}/images/edits").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"b64_json": ENCODED_PNG}], "usage": {"input_tokens": 3, "output_tokens": 5}},
        )
    )

    result = await generate_images(
        model,
        "改成红色",
        options=ImageRequestOptions("png", "1536x1024"),
        session_affinity="image-session",
        images=[image_from_bytes(PNG), image_from_bytes(JPEG)],
    )

    request = route.calls.last.request
    assert request.headers["x-session-affinity"] == "image-session"
    assert request.headers["content-type"].startswith("multipart/form-data;")
    assert b'name="image[]"; filename="reference-1.png"' in request.content
    assert b'name="image[]"; filename="reference-2.jpg"' in request.content
    assert b"Content-Type: image/png\r\n\r\n" + PNG in request.content
    assert b"Content-Type: image/jpeg\r\n\r\n" + JPEG in request.content
    assert b'name="size"\r\n\r\n1536x1024' in request.content
    assert b'name="output_format"\r\n\r\npng' in request.content
    assert b'name="quality"\r\n\r\nhigh' in request.content
    assert b'name="moderation"\r\n\r\nlow' in request.content
    assert b'name="input_fidelity"\r\n\r\nhigh' in request.content
    assert b'name="safety_identifier"\r\n\r\ntest-user' in request.content
    assert b'name="user"\r\n\r\n\r\n' in request.content
    assert b'name="output_compression"\r\n\r\n0' in request.content
    assert b"frame_count" not in request.content
    assert b"vendor_settings" not in request.content
    assert [image.data for image in result.images] == [PNG]
    assert result.usage is not None
    assert result.usage.output_tokens == 5
    assert model.extra_body == extra_body


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        ({"frame_count": 1}, "2 至 16"),
        ({"frame_count": True}, "2 至 16"),
        ({"frame_duration_ms": 2001}, "20 至 2000"),
        ({"stream": True}, "不支持流式"),
        ({"partial_images": 1}, "不支持流式"),
        ({"output_compression": 0}, "不支持流式"),
        ({"size": "4096x1536"}, "单边最多 3840"),
    ],
)
async def test_official_gif_rejects_invalid_configured_defaults(app, respx_mock, extra, error):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import ImageRequestOptions, generate_images, image_options_error
    from src.plugins.llm.model_support import ProviderError

    model = ModelConfig(
        name="animation",
        model="gpt-image-2.6-flare",
        provider=ProviderName.OPENAI_IMAGES,
        base_url=OFFICIAL_URL,
        extra_body={"output_format": "gif", **extra},
    )

    assert error in image_options_error(model, ImageRequestOptions())
    with pytest.raises(ProviderError, match=error):
        await generate_images(model, "画一个动画")
    assert not respx_mock.calls


async def test_official_gif_overrides_only_requested_fields(app, respx_mock):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import ImageRequestOptions, generate_images, get_image_capabilities

    extra_body = {
        "size": "320x320",
        "frame_count": 9,
        "frame_duration_ms": 500,
        "quality": "high",
        "complexity": "high",
    }
    model = ModelConfig(
        name="animation",
        model="gpt-image-2.6-sunburst",
        provider=ProviderName.OPENAI_IMAGES,
        base_url=OFFICIAL_URL,
        image_output_formats={"gif", "png"},
        extra_body=extra_body,
    )
    caps = get_image_capabilities(model)
    assert caps.gif
    assert caps.explicit_frames
    assert caps.defaults == ImageRequestOptions(size="320x320", frame_count=9)
    route = respx_mock.post(f"{OFFICIAL_URL}/images/generations").mock(
        return_value=httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(GIF).decode()}]})
    )

    result = await generate_images(
        model, "做一张动图", options=ImageRequestOptions(output_format="gif", frame_count=12)
    )

    assert [(image.data, image.media_type) for image in result.images] == [(GIF, "image/gif")]
    assert json.loads(route.calls.last.request.content) == {
        **extra_body,
        "model": model.model,
        "prompt": "做一张动图",
        "frame_count": 12,
        "output_format": "gif",
    }


async def test_gateway_keeps_declared_gif_and_private_fields(app, respx_mock):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import (
        ImageRequestOptions,
        generate_images,
        get_image_capabilities,
        image_options_error,
    )
    from src.plugins.llm.model_support import ProviderError
    from src.plugins.llm.schemas import image_from_bytes

    extra_body = {"size": "auto", "frame_count": 5, "vendor_settings": {"fast": True}}
    model = ModelConfig(
        name="gateway",
        model="gpt-image-2.6-flare",
        provider=ProviderName.OPENAI_IMAGES,
        base_url=GATEWAY_URL,
        image_output_formats={"gif"},
        image_sizes_by_format={"gif": {"500x300"}},
        extra_body=extra_body,
    )
    caps = get_image_capabilities(model)
    assert caps.gif
    assert not caps.explicit_frames
    assert not caps.references
    assert not caps.official_geometry
    assert "未声明支持 320x320" in image_options_error(model, ImageRequestOptions("gif", "320x320"))
    assert "仅支持官方" in image_options_error(model, ImageRequestOptions("gif", "500x300", 8))
    with pytest.raises(ProviderError, match="不能使用参考图"):
        await generate_images(model, "改色", images=[image_from_bytes(PNG)])
    assert not respx_mock.calls
    route = respx_mock.post(f"{GATEWAY_URL}/images/generations").mock(
        return_value=httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(GIF).decode()}]})
    )

    result = await generate_images(model, "画动图", options=ImageRequestOptions("gif", "500x300"))

    assert json.loads(route.calls.last.request.content) == {
        **extra_body,
        "size": "500x300",
        "output_format": "gif",
        "model": model.model,
        "prompt": "画动图",
    }
    assert result.usage is None


@pytest.mark.parametrize("reported", [False, True])
async def test_images_uses_native_model_for_static_generation(app, respx_mock, mocker, reported):
    from pydantic_ai import ImageGenerationResult
    from pydantic_ai.images.openai import OpenAIImageGenerationModel
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import ImageRequestOptions, generate_images

    model = ModelConfig(
        name="painter",
        model="gpt-image-2.6-flare",
        provider=ProviderName.OPENAI_IMAGES,
        base_url=OFFICIAL_URL,
        extra_body={"size": "1024x1024", "quality": "xhigh", "complexity": "high", "output_compression": 0},
    )
    data = {"created": 1, "data": [{"b64_json": ENCODED_PNG}], "output_format": "jpeg"}
    if reported:
        data["usage"] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "input_tokens_details": {"image_tokens": 0, "text_tokens": 0},
        }
    route = respx_mock.post(f"{OFFICIAL_URL}/images/generations").respond(200, json=data)
    generate = mocker.spy(OpenAIImageGenerationModel, "generate")

    result = await generate_images(model, "画水彩山脉", options=ImageRequestOptions("jpeg", "1536x864"))

    generate.assert_awaited_once()
    assert generate.call_args.kwargs["settings"]["dimensions"] == (1536, 864)
    assert isinstance(generated := generate.spy_return, ImageGenerationResult)
    assert (generated.image.data, generated.image.media_type) == (PNG, "image/png")
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {
        **model.extra_body,
        "model": model.model,
        "prompt": "画水彩山脉",
        "output_format": "jpeg",
        "size": "1536x864",
    }
    assert [(image.data, image.media_type) for image in result.images] == [(PNG, "image/png")]
    assert result.usage == (RequestUsage(input_tokens=0, output_tokens=0) if reported else None)


async def test_images_keeps_unexpected_gif_from_the_same_response(app, respx_mock):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import generate_images

    model = ModelConfig(name="painter", model="gpt-image-2", provider=ProviderName.OPENAI_IMAGES, base_url=OFFICIAL_URL)
    route = respx_mock.post(f"{OFFICIAL_URL}/images/generations").respond(
        200, json={"created": 1, "data": [{"b64_json": base64.b64encode(GIF).decode()}], "output_format": "png"}
    )

    result = await generate_images(model, "画山")

    assert route.call_count == 1
    assert [(image.data, image.media_type) for image in result.images] == [(GIF, "image/gif")]


@pytest.mark.parametrize("api_key", ["", "configured-key"])
async def test_images_keeps_configured_request_and_zero_usage(app, respx_mock, mocker, monkeypatch, api_key):
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import generate_images
    from src.plugins.llm.model_support import USER_AGENT

    monkeypatch.setenv("OPENAI_API_KEY", "environment-key")
    monkeypatch.setenv("OPENAI_ORG_ID", "environment-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "environment-project")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "Authorization: Bearer header-key\nX-Session-Affinity: other-session")
    proxy = "http://proxy.example:3128"
    model = ModelConfig(
        name="painter",
        provider=ProviderName.OPENAI_IMAGES,
        base_url=f"{GATEWAY_URL}/nested/v1///",
        api_key=api_key,
        proxy=proxy,
        timeout=17,
        extra_body={"model": "unused", "prompt": "unused", "output_format": "jpeg", "output_compression": 0},
    )
    route = respx_mock.post(f"{GATEWAY_URL}/nested/v1/images/generations").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [{"b64_json": ENCODED_PNG}],
                "output_format": "jpeg",
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        )
    )
    client_init = mocker.spy(httpx2.AsyncClient, "__init__")

    result = await generate_images(model, "画山", session_affinity="drawing-session" if api_key else "")

    assert route.call_count == 1
    request = route.calls.last.request
    assert request.headers.get("Authorization") == (f"Bearer {api_key}" if api_key else None)
    assert request.headers.get("X-Session-Affinity") == ("drawing-session" if api_key else None)
    assert request.headers["User-Agent"] == USER_AGENT
    assert "OpenAI-Organization" not in request.headers
    assert "OpenAI-Project" not in request.headers
    assert client_init.call_args.kwargs["proxy"] == proxy
    assert request.extensions["timeout"] == {"connect": 17, "read": 17, "write": 17, "pool": 17}
    assert json.loads(request.content) == {
        "model": "painter",
        "prompt": "画山",
        "output_format": "jpeg",
        "output_compression": 0,
    }
    assert [(image.data, image.media_type) for image in result.images] == [(PNG, "image/png")]
    assert result.usage == RequestUsage(input_tokens=0, output_tokens=0)


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (200, {"json": {"error": {"message": "请求被拒绝"}}}, "请求被拒绝"),
        (429, {"json": {"message": "请求太多"}}, "请求太多"),
        (
            502,
            {"text": "private response body", "headers": {"Content-Type": "text/html"}},
            "HTTP 502，Content-Type=text/html",
        ),
    ],
)
async def test_images_preserves_service_errors_without_retrying(app, respx_mock, status, body, message):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import generate_images
    from src.plugins.llm.model_support import ProviderError

    model = ModelConfig(name="painter", provider=ProviderName.OPENAI_IMAGES, base_url=GATEWAY_URL)
    route = respx_mock.post(f"{GATEWAY_URL}/images/generations").mock(return_value=httpx.Response(status, **body))

    with pytest.raises(ProviderError, match=message) as error:
        await generate_images(model, "画山")

    assert route.call_count == 1
    assert "private response body" not in str(error.value)


@pytest.mark.parametrize("wrap_error", [False, True])
async def test_images_preserves_reported_usage_when_service_reports_an_error(app, respx_mock, monkeypatch, wrap_error):
    from openai import APIConnectionError
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import ImageResponseError, generate_images

    if wrap_error:
        send = httpx2.AsyncClient.send

        async def send_with_wrapped_error(client, request, **kwargs):
            try:
                return await send(client, request, **kwargs)
            except ImageResponseError as error:
                raise APIConnectionError(request=request) from error

        monkeypatch.setattr(httpx2.AsyncClient, "send", send_with_wrapped_error)

    model = ModelConfig(name="painter", provider=ProviderName.OPENAI_IMAGES, base_url=GATEWAY_URL)
    route = respx_mock.post(f"{GATEWAY_URL}/images/generations").respond(
        200, json={"error": {"message": "绘图中止"}, "usage": {"input_tokens": 3, "output_tokens": 0}}
    )

    with pytest.raises(ImageResponseError, match="绘图中止") as error:
        await generate_images(model, "画山")

    assert route.call_count == 1
    assert error.value.usage == RequestUsage(input_tokens=3, output_tokens=0)


@pytest.mark.parametrize(
    ("usage", "reported"), [(None, False), ({"total_tokens": 0}, False), ({"output_tokens": 0}, True)]
)
async def test_images_keeps_reported_usage_when_no_image_is_deliverable(app, respx_mock, usage, reported):
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import ImageResponseError, generate_images

    model = ModelConfig(name="painter", provider=ProviderName.OPENAI_IMAGES, base_url=GATEWAY_URL)
    data = {"data": [{"b64_json": "@@@"}]}
    if usage is not None:
        data["usage"] = usage
    respx_mock.post(f"{GATEWAY_URL}/images/generations").mock(return_value=httpx.Response(200, json=data))

    with pytest.raises(ImageResponseError, match="数据无效") as error:
        await generate_images(model, "画山")

    assert error.value.usage == (RequestUsage(input_tokens=0, output_tokens=0) if reported else None)


async def test_images_rejects_invalid_base64_in_native_response_and_keeps_usage(app, respx_mock):
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.drawing import ImageResponseError, generate_images

    model = ModelConfig(name="painter", model="gpt-image-2", provider=ProviderName.OPENAI_IMAGES, base_url=OFFICIAL_URL)
    encoded = f"{ENCODED_PNG[:4]}!{ENCODED_PNG[4:]}"
    route = respx_mock.post(f"{OFFICIAL_URL}/images/generations").respond(
        200,
        json={
            "created": 1,
            "data": [{"b64_json": encoded}],
            "usage": {
                "input_tokens": 3,
                "output_tokens": 5,
                "total_tokens": 8,
                "input_tokens_details": {"text_tokens": 3, "image_tokens": 0},
            },
        },
    )

    with pytest.raises(ImageResponseError, match="数据无效") as error:
        await generate_images(model, "画山")

    assert route.call_count == 1
    assert error.value.usage == RequestUsage(input_tokens=3, output_tokens=5)


@pytest.mark.parametrize(("background", "tool_background"), [(True, "transparent"), ("opaque", "opaque")])
async def test_responses_drawing_builds_native_image_tool_and_preserves_usage(
    app, respx_mock, background, tool_background
):
    from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart

    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.drawing import ImageRequestOptions, generate_images, get_image_capabilities
    from src.plugins.llm.schemas import image_from_bytes

    image_options = {
        "model": "gpt-image-2.5-sunburst",
        "background": "transparent",
        "size": "1024x1024",
        "quality": "high",
        "action": "edit",
        "partial_images": 1,
        "input_image_mask": {"file_id": "mask_1"},
    }
    model = ModelConfig(
        name="assistant",
        provider="openai_responses",
        base_url=OFFICIAL_URL,
        capabilities={"text", "vision", "image_generation"},
        extra_body={
            "model": "ignored-top-level-model",
            "input": "ignored-input",
            "background": background,
            "store": True,
            "tools": [WEB_TOOL, {**IMAGE_TOOL, **image_options, "frame_count": 7}],
            "quality": "medium",
            "output_format": "webp",
            "stream": True,
            "frame_duration_ms": 500,
            "tool_choice": "none",
            "reasoning": {"effort": "low"},
        },
    )
    original = deepcopy(model.extra_body)
    caps = get_image_capabilities(model)
    assert caps.references
    assert caps.continuation
    assert not caps.gif
    assert caps.defaults == ImageRequestOptions("webp", "1024x1024")
    prior_image = {"type": "image_generation_call", "id": "ig_1", "result": ENCODED_PNG}
    new_image = {**prior_image, "id": "ig_2"}
    route = respx_mock.post(f"{OFFICIAL_URL}/responses").mock(
        side_effect=[
            httpx.Response(200, json={"status": "completed", "output": [prior_image]}),
            httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [{"type": "web_search_call", "id": "ws_1"}, new_image],
                    "usage": {"input_tokens": 8, "output_tokens": 11, "input_tokens_details": {"cached_tokens": 2}},
                },
            ),
        ]
    )

    prior = await generate_images(model, "画山")
    assert isinstance(prior.continuation, ModelResponse)
    result = await generate_images(
        model,
        "换色",
        options=ImageRequestOptions("png", "1536x864"),
        images=[image_from_bytes(PNG)],
        history=(ModelRequest([UserPromptPart("画山")]), prior.continuation),
    )

    payload = json.loads(route.calls.last.request.content)
    assert payload["model"] == model.model
    if isinstance(background, bool):
        assert payload["background"] is background
    else:
        assert "background" not in payload
    assert payload["store"] is True
    assert payload["stream"] is False
    assert payload["reasoning"] == {"effort": "low"}
    assert payload["tools"] == [
        WEB_TOOL,
        {
            **IMAGE_TOOL,
            **image_options,
            "background": tool_background,
            "quality": "medium",
            "output_format": "png",
            "size": "1536x864",
        },
    ]
    assert payload["tool_choice"] == IMAGE_TOOL
    assert not {"quality", "output_format", "frame_duration_ms"} & payload.keys()
    assert payload["input"][1] == prior_image
    assert [item["type"] for item in payload["input"][2]["content"]] == ["input_text", "input_image"]
    assert isinstance(result.continuation, ModelResponse)
    assert result.continuation.provider_details is not None
    assert result.continuation.provider_details["image_records"] == [new_image]
    assert result.usage is not None
    assert result.usage.cache_read_tokens == 2
    assert model.extra_body == original


@pytest.mark.parametrize(
    ("other_tools", "choice", "expected"),
    [
        ([], IMAGE_TOOL, None),
        ([], "required", None),
        ([WEB_TOOL], "required", "required"),
        ([WEB_TOOL], {"type": "allowed_tools", "mode": "auto", "tools": [IMAGE_TOOL]}, None),
        (
            [WEB_TOOL],
            {"type": "allowed_tools", "mode": "required", "tools": [IMAGE_TOOL, WEB_TOOL]},
            {"type": "allowed_tools", "mode": "required", "tools": [WEB_TOOL]},
        ),
    ],
)
@pytest.mark.parametrize("background", [True, False, "opaque"])
async def test_prepare_chat_model_removes_only_image_settings(
    app, respx_mock, other_tools, choice, expected, background
):
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from pydantic_ai.models import ModelRequestParameters

    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.model import open_model
    from src.plugins.llm.responses_model import prepare_responses_chat_model

    model = ModelConfig(
        name="assistant",
        provider="openai_responses",
        base_url=GATEWAY_URL,
        extra_body={
            "tools": [{**IMAGE_TOOL, "background": "transparent"}, *other_tools],
            "tool_choice": choice,
            "background": background,
            "output_format": "png",
            "size": "1024x1024",
            "frame_count": 7,
            "reasoning": {"effort": "low"},
        },
    )
    before = deepcopy(model.extra_body)

    route = respx_mock.post(f"{GATEWAY_URL}/responses").mock(
        return_value=httpx.Response(200, json={"status": "completed", "output": []})
    )
    async with open_model(model) as opened:
        await opened.request([ModelRequest([UserPromptPart("你好")])], None, ModelRequestParameters())
    payload = json.loads(route.calls.last.request.content)

    assert payload.get("tools", []) == other_tools
    assert payload.get("tool_choice") == expected
    assert payload.get("background") is (background if isinstance(background, bool) else None)
    assert not {"output_format", "size", "frame_count"} & payload.keys()
    prepared = prepare_responses_chat_model(model)
    prepared.extra_body["reasoning"]["effort"] = "high"
    assert model.extra_body == before


@pytest.mark.parametrize("output", [[], [{"type": "image_generation_call", "result": "@@@"}]])
async def test_responses_preserves_reported_usage_for_undeliverable_images(app, respx_mock, output):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.drawing import ImageResponseError, generate_images

    model = ModelConfig(
        name="assistant", provider="openai_responses", base_url=GATEWAY_URL, capabilities={"image_generation"}
    )
    respx_mock.post(f"{GATEWAY_URL}/responses").mock(
        return_value=httpx.Response(
            200, json={"status": "completed", "output": output, "usage": {"input_tokens": 0, "output_tokens": 0}}
        )
    )

    with pytest.raises(ImageResponseError) as error:
        await generate_images(model, "画山")

    assert error.value.usage is not None
    assert error.value.usage.output_tokens == 0


@pytest.mark.parametrize("result", [ENCODED_PNG, "ab!"])
async def test_responses_streamed_drawing_keeps_image_record_and_usage(app, respx_mock, result):
    from pydantic_ai.messages import ModelResponse

    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.drawing import ImageResponseError, generate_images

    model = ModelConfig(
        name="assistant",
        provider="openai_responses",
        base_url=GATEWAY_URL,
        stream=True,
        capabilities={"image_generation"},
    )
    record = {"type": "image_generation_call", "id": "ig_1", "status": "completed", "result": result}
    events = [
        ("response.created", {"response": {"model": "assistant"}}),
        ("response.output_item.done", {"item": record, "output_index": 0}),
        ("response.completed", {"response": {"usage": {"input_tokens": 3, "output_tokens": 5}}}),
    ]
    body = "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events)
    respx_mock.post(f"{GATEWAY_URL}/responses").respond(200, text=body, headers={"Content-Type": "text/event-stream"})

    if result != ENCODED_PNG:
        with pytest.raises(ImageResponseError, match="数据无效") as error:
            await generate_images(model, "画山")
        assert error.value.usage is not None
        assert error.value.usage.output_tokens == 5
        return

    drawn = await generate_images(model, "画山")
    assert drawn.images[0].data == PNG
    assert isinstance(drawn.continuation, ModelResponse)
    assert drawn.continuation.provider_details is not None
    assert drawn.continuation.provider_details["image_records"] == [record]
    assert drawn.usage is not None
    assert drawn.usage.output_tokens == 5
