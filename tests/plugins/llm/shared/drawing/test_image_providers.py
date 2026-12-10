"""用模拟服务检查绘图接口的能力、请求参数和结果。"""

import base64
import json
from copy import deepcopy
from io import BytesIO

import httpx2
import pytest
from httpx2_respx import MockRouter
from nonebug import App
from PIL import Image

from tests.plugins.llm.image_fakes import (
    image_response,
    images_usage,
    make_image,
    make_images_reply,
    openai_image_error,
)
from tests.plugins.llm.provider_fakes import make_responses_reply, responses_image, responses_stream, responses_usage

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16
JPEG = b"\xff\xd8\xff" + b"1" * 16
GIF = b"GIF89a" + b"0" * 16
ENCODED_PNG = base64.b64encode(PNG).decode()
OFFICIAL_URL = "https://api.openai.com/v1"
GATEWAY_URL = "https://gateway.example"
IMAGE_TOOL = {"type": "image_generation"}
WEB_TOOL = {"type": "web_search"}


def make_png(size: tuple[int, int]) -> bytes:
    with BytesIO() as buf:
        Image.new("RGB", size).save(buf, format="PNG")
        return buf.getvalue()


@pytest.mark.parametrize("provider", ["openai_images", "openai_responses"])
@pytest.mark.parametrize(
    ("size", "accepted"),
    [((1824, 1024), True), ((1024, 592), True), ((64, 32), True), ((960, 960), False), ((32, 32), False)],
)
async def test_declared_auto_size_uses_gateway_and_verifies_the_ratio(app, respx_mock, provider, size, accepted):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.shared.drawing.providers import ImageResponseError
    from src.plugins.llm.shared.drawing.requirements import ImageRequirements
    from src.plugins.llm.shared.drawing.service import prepare_image

    is_images = provider == "openai_images"
    png = make_png(size)
    model = ModelConfig(
        name="painter",
        provider=provider,
        base_url=GATEWAY_URL,
        capabilities={"image_generation"},
        image_output_formats={"png"},
        extra_body={"size": "auto"} if is_images else {"tools": [{**IMAGE_TOOL, "size": "auto"}]},
    )
    if is_images:
        route = respx_mock.post(f"{GATEWAY_URL}/images/generations").respond(200, json=make_images_reply(png))
    else:
        record = responses_image(base64.b64encode(png).decode())
        route = respx_mock.post(f"{GATEWAY_URL}/responses").respond(200, json=make_responses_reply([record]))

    prompt = "输出一张 16:9 的 PNG 风景图"
    task = prepare_image(model, ImageRequirements.from_options(size="auto").with_prompt(prompt))
    pixels = f"{size[0]}x{size[1]}"
    if not accepted:
        with pytest.raises(ImageResponseError, match=f"要求宽高比 16:9，服务返回 {pixels}"):
            await task.run(prompt, session_affinity="drawing")
    else:
        result, _ = await task.run(prompt, session_affinity="drawing")
        assert result.images[0].data == png
        assert result.details == f"PNG {pixels}"

    assert route.call_count == 1
    body = json.loads(route.calls.last.request.content)
    options = body if is_images else body["tools"][0]
    assert options["size"] == "auto"
    assert options["output_format"] == "png"


@pytest.mark.parametrize("provider", ["openai_images", "openai_responses"])
def test_gateway_requires_declaration_for_explicit_auto_size(app, provider):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.shared.drawing.providers import ImageRequestOptions, image_options_error

    model = ModelConfig(name="painter", provider=provider, base_url=GATEWAY_URL, capabilities={"image_generation"})
    assert not image_options_error(model, ImageRequestOptions())
    assert "此模型不支持 --size auto" in image_options_error(model, ImageRequestOptions(size="auto"))


@pytest.mark.parametrize(
    ("default", "global_sizes", "format_sizes", "selected"),
    [
        ({}, {"1024x1536", "1536x1024"}, {}, "1024x1536"),
        ({"size": "auto"}, {"1024x1024"}, {"png": {"1024x1440", "1280x1024"}}, "1024x1440"),
        ({"size": "1536x1024"}, set(), {"png": {"1024x1536", "1536x1024"}}, ""),
        ({"size": "2880x2880"}, set(), {"png": {"1600x900", "1024x1536"}}, "1024x1536"),
        ({}, {"1537x1024", "1600x1200"}, {}, "1600x1200"),
    ],
)
def test_chooses_a_usable_size_when_the_prompt_omits_dimensions(app, default, global_sizes, format_sizes, selected):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.shared.drawing.requirements import ImageRequirements
    from src.plugins.llm.shared.drawing.service import prepare_image

    model = ModelConfig(
        name="painter",
        model="gpt-image-2.5-sunburst",
        provider="openai_images",
        base_url=OFFICIAL_URL,
        image_sizes=global_sizes,
        image_sizes_by_format=format_sizes,
        extra_body=default,
    )
    task = prepare_image(model, ImageRequirements().with_prompt("画个圆"))
    assert task.options.size == selected


@pytest.mark.parametrize(
    ("base_url", "default", "ratio", "global_sizes", "format_sizes", "selected"),
    [
        (GATEWAY_URL, "auto", "16:9", {"1280x720", "1024x1024"}, {}, "1280x720"),
        (GATEWAY_URL, "auto", "16:9", {"1280x720", "1600x900", "1024x1024"}, {}, "1600x900"),
        (OFFICIAL_URL, "auto", "16:9", {"1824x1024"}, {"png": {"1024x1024", "1828x1024", "1920x1088"}}, "1920x1088"),
        (OFFICIAL_URL, "256x256", "7:3", {"1264x544", "1248x528"}, {}, "1248x528"),
    ],
)
def test_ratio_selects_the_closest_declared_legal_size(
    app, base_url, default, ratio, global_sizes, format_sizes, selected
):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.requirements import ImageRequirements
    from src.plugins.llm.shared.drawing.service import prepare_image

    model = ModelConfig(
        name="painter",
        model="gpt-image-2.5-sunburst",
        provider="openai_images",
        base_url=base_url,
        image_sizes=global_sizes,
        image_sizes_by_format=format_sizes,
        extra_body={"size": default},
    )
    prompt = f"画一张 {ratio} 的横幅"
    assert prepare_image(model, ImageRequirements().with_prompt(prompt)).options.size == selected
    with pytest.raises(ProviderError, match="未声明支持 1536x1024"):
        prepare_image(model, ImageRequirements.from_options(size="1536x1024").with_prompt(prompt))


@pytest.mark.parametrize(
    ("default", "description", "selected"),
    [
        ("2880x2880", "画一张 16:9 的 PNG", "3840x2160"),
        ("2880x2880", "画一张 9:16 的 PNG", "2160x3840"),
        ("256x256", "画一张 1:1 的 PNG", "816x816"),
        ("2880x2880", "画一张 16:9 的 GIF", "3840x2160"),
        ("256x256", "画一张 1:1 的 GIF", "256x256"),
    ],
)
def test_official_ratio_fits_within_the_requested_formats_limits(app, default, description, selected):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.shared.drawing.requirements import ImageRequirements
    from src.plugins.llm.shared.drawing.service import prepare_image

    model = ModelConfig(
        name="painter",
        model="gpt-image-2.6-sunburst",
        provider="openai_images",
        base_url=OFFICIAL_URL,
        image_output_formats={"png", "gif"},
        extra_body={"size": default},
    )
    task = prepare_image(model, ImageRequirements().with_prompt(description))
    assert task.options.size == selected


@pytest.mark.parametrize("model_id", ["gpt-image-2.5-sunburst", "gpt-image-2.5-flare-2026-09-08"])
async def test_official_static_model_edits_references(app, respx_mock, model_id):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.schemas import image_from_bytes
    from src.plugins.llm.shared.drawing.providers import (
        ImageRequestOptions,
        generate_images,
        get_image_capabilities,
        image_options_error,
    )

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
        return_value=httpx2.Response(200, json=make_images_reply(PNG, usage=images_usage(3, 5)))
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
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.providers import ImageRequestOptions, generate_images, image_options_error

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
    from src.plugins.llm.shared.drawing.providers import ImageRequestOptions, generate_images, get_image_capabilities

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
        return_value=httpx2.Response(200, json=make_images_reply(GIF, output_format="gif"))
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
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.schemas import image_from_bytes
    from src.plugins.llm.shared.drawing.providers import (
        ImageRequestOptions,
        generate_images,
        get_image_capabilities,
        image_options_error,
    )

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
        return_value=httpx2.Response(200, json=make_images_reply(GIF, output_format="gif"))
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
async def test_images_keeps_precise_size_quality_and_reported_usage(app, respx_mock, reported):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.shared.drawing.providers import ImageRequestOptions, generate_images

    model = ModelConfig(
        name="painter",
        model="gpt-image-2.6-flare",
        provider=ProviderName.OPENAI_IMAGES,
        base_url=OFFICIAL_URL,
        extra_body={"size": "1024x1024", "quality": "xhigh", "complexity": "high", "output_compression": 0},
    )
    route = respx_mock.post(f"{OFFICIAL_URL}/images/generations").respond(
        200, json=make_images_reply(JPEG, usage=images_usage(0, 0) if reported else None, output_format="jpeg")
    )

    result = await generate_images(model, "画水彩山脉", options=ImageRequestOptions("jpeg", "1536x864"))

    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {
        **model.extra_body,
        "model": model.model,
        "prompt": "画水彩山脉",
        "output_format": "jpeg",
        "size": "1536x864",
    }
    assert [(image.data, image.media_type) for image in result.images] == [(JPEG, "image/jpeg")]
    if reported:
        assert result.usage is not None
        assert (result.usage.input_tokens, result.usage.output_tokens) == (0, 0)
    else:
        assert result.usage is None


async def test_images_uses_the_actual_image_format(app, respx_mock):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.shared.drawing.providers import generate_images

    model = ModelConfig(name="painter", model="gpt-image-2", provider=ProviderName.OPENAI_IMAGES, base_url=OFFICIAL_URL)
    route = respx_mock.post(f"{OFFICIAL_URL}/images/generations").respond(
        200, json=make_images_reply(JPEG, output_format="png")
    )

    result = await generate_images(model, "画山")

    assert route.call_count == 1
    assert [(image.data, image.media_type) for image in result.images] == [(JPEG, "image/jpeg")]


@pytest.mark.parametrize("api_key", ["", "configured-key"])
async def test_images_keeps_configured_request_and_zero_usage(app, respx_mock, mocker, monkeypatch, api_key):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.providers.support import USER_AGENT
    from src.plugins.llm.shared.drawing.providers import generate_images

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
        return_value=httpx2.Response(200, json=make_images_reply(JPEG, usage=images_usage(0, 0), output_format="jpeg"))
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
    assert [(image.data, image.media_type) for image in result.images] == [(JPEG, "image/jpeg")]
    assert result.usage is not None
    assert (result.usage.input_tokens, result.usage.output_tokens) == (0, 0)


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (400, {"json": openai_image_error("请求被拒绝")}, "请求被拒绝"),
        (429, {"json": openai_image_error("请求太多", kind="rate_limit_error")}, "请求太多"),
        (
            502,
            {"text": "private response body", "headers": {"Content-Type": "text/html"}},
            "HTTP 502",
        ),
    ],
)
async def test_images_preserves_service_errors_without_retrying(app, respx_mock, status, body, message):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.providers.support import ProviderError
    from src.plugins.llm.shared.drawing.providers import generate_images

    model = ModelConfig(name="painter", provider=ProviderName.OPENAI_IMAGES, base_url=GATEWAY_URL)
    route = respx_mock.post(f"{GATEWAY_URL}/images/generations").mock(return_value=httpx2.Response(status, **body))

    with pytest.raises(ProviderError, match=message) as error:
        await generate_images(model, "画山")

    assert route.call_count == 1
    assert "private response body" not in str(error.value)


@pytest.mark.parametrize("usage", [None, images_usage(0, 0), images_usage(3, 5)])
async def test_images_keeps_usage_when_rejecting_empty_image_response(app, respx_mock, usage):
    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.shared.drawing.providers import ImageResponseError, generate_images

    model = ModelConfig(name="painter", provider=ProviderName.OPENAI_IMAGES, base_url=GATEWAY_URL)
    route = respx_mock.post(f"{GATEWAY_URL}/images/generations").respond(
        200, json={"created": 1, "data": [], "usage": usage}
    )

    with pytest.raises(ImageResponseError) as error:
        await generate_images(model, "画山")

    assert route.call_count == 1
    if usage is None:
        assert error.value.usage is None
    else:
        assert error.value.usage is not None
        assert (error.value.usage.input_tokens, error.value.usage.output_tokens) == (
            usage["input_tokens"],
            usage["output_tokens"],
        )


async def test_images_rejects_invalid_base64_and_keeps_usage(app, respx_mock):
    from pydantic_ai.usage import RequestUsage

    from src.plugins.llm.config import ModelConfig, ProviderName
    from src.plugins.llm.shared.drawing.providers import ImageResponseError, generate_images

    model = ModelConfig(name="painter", model="gpt-image-2", provider=ProviderName.OPENAI_IMAGES, base_url=OFFICIAL_URL)
    encoded = f"{ENCODED_PNG[:4]}!{ENCODED_PNG[4:]}"
    route = respx_mock.post(f"{OFFICIAL_URL}/images/generations").respond(
        200,
        json={
            "created": 1,
            "data": [{"b64_json": encoded}],
            "usage": images_usage(3, 5),
        },
    )

    with pytest.raises(ImageResponseError, match="数据无效") as error:
        await generate_images(model, "画山")

    assert route.call_count == 1
    assert error.value.usage == RequestUsage(input_tokens=3, output_tokens=5)


@pytest.mark.parametrize(
    ("background", "tool_background", "store"), [(True, "transparent", True), ("opaque", "opaque", False)]
)
async def test_responses_drawing_builds_native_image_tool_and_preserves_usage(
    app, respx_mock, background, tool_background, store
):
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.schemas import image_from_bytes
    from src.plugins.llm.shared.drawing.providers import ImageRequestOptions, generate_images, get_image_capabilities

    image_options = {
        "model": "gpt-image-2.5-sunburst",
        "background": "transparent",
        "size": "1024x1024",
        "quality": "high",
        "action": "auto",
    }
    model = ModelConfig(
        name="assistant",
        model="gpt-6.1-terra",
        provider="openai_responses",
        base_url=OFFICIAL_URL,
        capabilities={"text", "vision", "image_generation"},
        extra_body={
            "model": "ignored-top-level-model",
            "input": "ignored-input",
            "background": background,
            **({"store": True} if store else {}),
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
    prior_image = responses_image(ENCODED_PNG)
    new_image = {**prior_image, "id": "ig_2"}
    route = respx_mock.post(f"{OFFICIAL_URL}/responses").mock(
        side_effect=[
            httpx2.Response(200, json=make_responses_reply([prior_image], model=model.model)),
            httpx2.Response(
                200, json=make_responses_reply([new_image], model=model.model, usage=responses_usage(8, 11, cached=2))
            ),
        ]
    )

    prior = await generate_images(model, "画山")
    assert prior.usage is None
    assert isinstance(prior.continuation, ModelRequest)
    result = await generate_images(
        model,
        "换色",
        options=ImageRequestOptions("png", "1536x1024"),
        images=[image_from_bytes(PNG)],
        history=(ModelRequest([UserPromptPart("画山")]), prior.continuation),
    )

    payload = json.loads(route.calls.last.request.content)
    assert payload["model"] == model.model
    if isinstance(background, bool):
        assert payload["background"] is background
    else:
        assert "background" not in payload
    assert payload["store"] is store
    assert payload["stream"] is False
    assert payload["reasoning"] == {"effort": "low"}
    tools = {tool["type"]: tool for tool in payload["tools"]}
    assert tools["web_search"] == WEB_TOOL
    assert tools["image_generation"] == {
        **IMAGE_TOOL,
        **image_options,
        "background": tool_background,
        "moderation": "auto",
        "partial_images": 0,
        "quality": "medium",
        "output_compression": 100,
        "output_format": "png",
        "size": "1536x1024",
    }
    assert payload["tool_choice"] == IMAGE_TOOL
    assert not {"quality", "output_format", "frame_duration_ms"} & payload.keys()
    assert payload["input"][1]["role"] == "user"
    assert payload["input"][1]["content"][0]["type"] == "input_image"
    assert payload["input"][1]["content"][0]["image_url"] == f"data:image/png;base64,{ENCODED_PNG}"
    assert [item["type"] for item in payload["input"][2]["content"]] == ["input_text", "input_image"]
    assert isinstance(result.continuation, ModelRequest)
    assert result.images == [image_from_bytes(PNG)]
    assert result.usage is not None
    assert result.usage.cache_read_tokens == 2
    assert model.extra_body == original


@pytest.mark.parametrize(
    "options", [{"size": "1536x864"}, {"complexity": "high"}, {"input_image_mask": {"file_id": "file_mask"}}]
)
async def test_responses_preserves_official_image_options_missing_from_the_native_tool(app, respx_mock, options):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.schemas import image_from_bytes
    from src.plugins.llm.shared.drawing.providers import generate_images

    image_tool = {**IMAGE_TOOL, "model": "gpt-image-2.5-sunburst", "action": "edit", **options}
    model = ModelConfig(
        name="assistant",
        provider="openai_responses",
        base_url=OFFICIAL_URL,
        capabilities={"vision", "image_generation"},
        extra_body={"tools": [image_tool]},
    )
    route = respx_mock.post(f"{OFFICIAL_URL}/responses").respond(
        200, json=make_responses_reply([responses_image(ENCODED_PNG)], model=model.model)
    )

    await generate_images(model, "换色", images=[image_from_bytes(PNG)])

    payload = json.loads(route.calls.last.request.content)
    assert payload["tools"] == [image_tool]
    assert payload["tool_choice"] == IMAGE_TOOL
    assert payload["store"] is False


@pytest.mark.parametrize(
    ("other_tools", "choice", "expected"),
    [
        ([], IMAGE_TOOL, None),
        ([], "required", None),
        ([WEB_TOOL], "required", "required"),
        ([WEB_TOOL], {"type": "allowed_tools", "mode": "auto", "tools": [IMAGE_TOOL]}, "auto"),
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
    from src.plugins.llm.providers.model import open_model
    from src.plugins.llm.shared.drawing.responses import prepare_responses_chat_model

    model = ModelConfig(
        name="assistant",
        provider="openai_responses",
        base_url=GATEWAY_URL,
        extra_body={
            "tools": [{**IMAGE_TOOL, "background": "transparent"}, *other_tools],
            "tool_choice": choice,
            "background": background,
            **({"store": True} if background is True else {}),
            "output_format": "png",
            "size": "1024x1024",
            "frame_count": 7,
            "reasoning": {"effort": "low"},
        },
    )
    before = deepcopy(model.extra_body)

    route = respx_mock.post(f"{GATEWAY_URL}/responses").respond(200, json=make_responses_reply())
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


@pytest.mark.parametrize("output", [[], [responses_image(base64.b64encode(b"not an image").decode())]])
async def test_responses_preserves_reported_usage_for_undeliverable_images(app, respx_mock, output):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.shared.drawing.providers import ImageResponseError, generate_images

    model = ModelConfig(
        name="assistant", provider="openai_responses", base_url=GATEWAY_URL, capabilities={"image_generation"}
    )
    respx_mock.post(f"{GATEWAY_URL}/responses").respond(
        200, json=make_responses_reply(output, usage=responses_usage(0, 0))
    )

    with pytest.raises(ImageResponseError) as error:
        await generate_images(model, "画山")

    assert error.value.usage is not None
    assert error.value.usage.output_tokens == 0


@pytest.mark.parametrize("result", [ENCODED_PNG, base64.b64encode(b"not an image").decode()])
@pytest.mark.parametrize("usage", [None, responses_usage(0, 0), responses_usage(3, 5)])
async def test_responses_streamed_drawing_keeps_final_image_and_usage(app, respx_mock, result, usage):
    from pydantic_ai.messages import ModelRequest

    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.shared.drawing.providers import ImageResponseError, generate_images

    model = ModelConfig(
        name="assistant",
        provider="openai_responses",
        base_url=GATEWAY_URL,
        stream=True,
        capabilities={"image_generation"},
        extra_body={"tools": [{**IMAGE_TOOL, "partial_images": 1}]},
    )
    record = responses_image(result)
    stream = responses_stream(
        ("response.created", {"response": make_responses_reply(status="in_progress", model=model.model)}),
        (
            "response.output_item.added",
            {"item": {**record, "status": "in_progress", "result": None}, "output_index": 0},
        ),
        (
            "response.image_generation_call.partial_image",
            {"item_id": record["id"], "output_index": 0, "partial_image_index": 0, "partial_image_b64": ENCODED_PNG},
        ),
        ("response.output_item.done", {"item": record, "output_index": 0}),
        ("response.completed", {"response": make_responses_reply([record], model=model.model, usage=usage)}),
    )
    respx_mock.post(f"{GATEWAY_URL}/responses").mock(return_value=stream)

    if result != ENCODED_PNG:
        with pytest.raises(ImageResponseError, match="数据无效") as error:
            await generate_images(model, "画山")
        reported = error.value.usage
    else:
        drawn = await generate_images(model, "画山")
        assert [image.data for image in drawn.images] == [PNG]
        assert isinstance(drawn.continuation, ModelRequest)
        reported = drawn.usage

    if usage is None:
        assert reported is None
    else:
        assert reported is not None
        assert reported.output_tokens == usage["output_tokens"]


@pytest.mark.parametrize(
    ("requested_format", "requested_size", "image", "error"),
    [
        ("gif", "16x12", make_image("PNG"), "要求 gif，服务返回 png"),
        ("gif", "16x12", make_image("GIF"), "要求多帧 GIF，服务返回 1 帧"),
        ("png", "16x12", make_image("PNG", size=(32, 12)), "要求 16x12，服务返回 32x12"),
    ],
)
async def test_bad_output_does_not_retry_and_records_returned_usage(
    app: App,
    mocker,
    respx_mock: MockRouter,
    requested_format,
    requested_size,
    image,
    error,
):
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.shared.drawing.providers import ImageResponseError
    from src.plugins.llm.shared.drawing.requirements import ImageRequirements
    from src.plugins.llm.shared.drawing.service import format_image_failure, prepare_image

    model = ModelConfig(
        name="painter",
        provider="openai_images",
        base_url="https://image.example.com/v1",
        image_output_formats={"gif", "png"},
        image_sizes={"16x12"},
    )
    route = respx_mock.post("https://image.example.com/v1/images/generations").mock(return_value=image_response(image))
    log = mocker.patch("src.plugins.llm.shared.drawing.service.logger.info")
    task = prepare_image(model, ImageRequirements.from_options(requested_format, requested_size))
    with pytest.raises(ImageResponseError, match=error) as caught:
        await task.run("画猫", session_affinity="session")
    assert "生图用量：输入 7" in format_image_failure(caught.value)
    assert route.call_count == 1
    log.assert_called_once()
    assert "输入 7" in log.call_args.args[1]
