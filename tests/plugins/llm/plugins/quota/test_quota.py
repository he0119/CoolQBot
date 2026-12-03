"""测试模型额度查询"""

import httpx
import pytest
import respx
from nonebot import get_adapter, get_plugin
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebug import App
from respx import MockRouter

from tests.fake import fake_group_message_event_v11, fake_private_message_event_v11


async def _assert_quota_reply(app: App, message: str, expected: str) -> None:
    from src.plugins.llm.plugins.quota import quota_cmd

    async with app.test_matcher() as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter))
        event = fake_group_message_event_v11(message=Message(message))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, expected, True, at_sender=True)
        ctx.should_finished(quota_cmd)


def test_quota_command_belongs_to_subplugin(app: App):
    """额度命令和帮助信息由单独的子插件加载。"""
    from src.plugins.llm import llm_cmd
    from src.plugins.llm.plugins.quota import quota_cmd

    plugin = get_plugin("llm:quota")
    assert plugin is not None
    assert plugin.parent_plugin is get_plugin("llm")
    assert quota_cmd in plugin.matcher
    assert plugin.metadata is not None
    assert plugin.metadata.name == "大模型额度查询"
    assert not llm_cmd.command().parse("/llm quota").matched


async def test_quota_ignores_private_messages(app: App):
    """额度命令只响应群聊、频道等非私聊消息。"""
    from src.plugins.llm.plugins.quota import quota_cmd

    async with app.test_matcher(quota_cmd) as ctx:
        bot = ctx.create_bot(base=Bot, adapter=get_adapter(Adapter), self_id="123456")
        event = fake_private_message_event_v11(self_id=123456, message=Message("/quota"), to_me=True)

        ctx.receive_event(bot, event)
        ctx.should_not_pass_rule(quota_cmd)


@respx.mock(assert_all_called=True)
async def test_aperture_quota(app: App, respx_mock: MockRouter, mocker):
    """Aperture 使用显式接口地址和额度密钥，并按桶筛选余额。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.quota.data_source import get_quota

    mocker.patch.object(plugin_config, "base_url", "https://global.example.com/v1")
    route = respx_mock.get("https://ai.example.com/api/quotas").mock(
        return_value=httpx.Response(
            200,
            json={
                "buckets": [
                    {"name": "other", "current": 1000000000},
                    {"name": "deepseek", "current": 4820000000},
                ]
            },
        )
    )
    model = ModelConfig(
        name="deepseek-aperture",
        base_url="https://model.example.com/v1",
        api_key="sk-model",
        quota={
            "provider": "aperture",
            "api_url": "https://ai.example.com/api/quotas",
            "api_key": "sk-aperture",
            "bucket": "deepseek",
        },
    )

    result = await get_quota(model)

    assert result == "deepseek-aperture 剩余额度：\n  deepseek: 4.82 元"
    assert route.calls[0].request.headers["Authorization"] == "Bearer sk-aperture"
    assert route.calls[0].request.headers["User-Agent"].startswith("CoolQBot/")


@respx.mock(assert_all_called=True)
async def test_quota_api_url_falls_back_to_global_base_url(app: App, respx_mock: MockRouter, mocker):
    """未配置 api_url 时从带 API 版本的全局地址解析域名根路径。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.quota.data_source import get_quota

    route = respx_mock.get("https://global.example.com/api/quotas").mock(
        return_value=httpx.Response(200, json={"buckets": [{"name": "shared", "current": 1000000000}]})
    )
    model = ModelConfig(
        name="aperture",
        base_url="https://model.example.com",
        api_key="sk-model",
        quota={"provider": "aperture"},
    )
    mocker.patch.object(plugin_config, "base_url", "https://global.example.com/v1")

    result = await get_quota(model)

    assert result == "aperture 剩余额度：\n  shared: 1.00 元"
    assert route.call_count == 1
    assert "Authorization" not in route.calls[0].request.headers


@respx.mock(assert_all_called=True)
async def test_deepseek_quota(app: App, respx_mock: MockRouter, mocker):
    """DeepSeek 优先查询模型自己的地址，复用模型密钥并显示余额明细。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.quota.data_source import get_quota

    route = respx_mock.get("https://api.deepseek.com/user/balance").mock(
        return_value=httpx.Response(
            200,
            json={
                "is_available": True,
                "balance_infos": [
                    {
                        "currency": "CNY",
                        "total_balance": "110.00",
                        "granted_balance": "10.00",
                        "topped_up_balance": "100.00",
                    },
                    {
                        "currency": "USD",
                        "total_balance": "15.25",
                        "granted_balance": "1.25",
                        "topped_up_balance": "14.00",
                    },
                ],
            },
        )
    )
    model = ModelConfig(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-model",
        quota={"provider": "deepseek"},
    )
    mocker.patch.object(plugin_config, "base_url", "https://global.example.com/v1")
    logger_info = mocker.patch("src.plugins.llm.plugins.quota.data_source.logger.info")

    result = await get_quota(model)

    assert result == (
        "deepseek 剩余额度：\n"
        "  CNY: 110.00 元（赠金 10.00 元，充值 100.00 元）\n"
        "  USD: $15.25（赠金 $1.25，充值 $14.00）"
    )
    assert route.calls[0].request.headers["Authorization"] == "Bearer sk-model"
    log_text = " ".join(str(item) for item in logger_info.call_args_list)
    assert "deepseek" in log_text
    assert "sk-model" not in log_text


@pytest.mark.parametrize("quota_key", ["", "sk-quota"])
@respx.mock(assert_all_called=True)
async def test_deepseek_quota_uses_explicit_endpoint(app: App, respx_mock: MockRouter, mocker, quota_key: str):
    """显式额度地址优先，未配置额度密钥时仍可复用模型密钥。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.quota.data_source import get_quota

    mocker.patch.object(plugin_config, "base_url", "https://global.example.com/v1")
    url = "https://billing.example.com/deepseek/balance"
    route = respx_mock.get(url).mock(return_value=httpx.Response(200, json={"is_available": True, "balance_infos": []}))
    model = ModelConfig(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-model",
        quota={"provider": "deepseek", "api_url": url, "api_key": quota_key},
    )

    assert await get_quota(model) == "未找到 deepseek 的额度信息"
    assert route.calls[0].request.headers["Authorization"] == f"Bearer {quota_key or 'sk-model'}"


async def test_deepseek_quota_without_api_key(app: App):
    """DeepSeek 额度查询缺少密钥时给出明确错误"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.plugins.quota.base import QuotaError
    from src.plugins.llm.plugins.quota.data_source import get_quota

    model = ModelConfig(
        name="deepseek",
        quota={"provider": "deepseek", "api_url": "https://api.deepseek.com/user/balance"},
    )

    with pytest.raises(QuotaError, match="未配置 API 密钥"):
        await get_quota(model)


async def test_quota_without_api_url_or_base_url(app: App, mocker):
    """额度地址没有显式值或全局/模型回退时给出明确错误。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.quota.base import QuotaError
    from src.plugins.llm.plugins.quota.data_source import get_quota

    mocker.patch.object(plugin_config, "base_url", "")
    model = ModelConfig(name="aperture", quota={"provider": "aperture"})

    with pytest.raises(QuotaError, match="未配置 API 地址或 LLM__BASE_URL"):
        await get_quota(model)


@respx.mock(assert_all_called=True)
async def test_quota_http_error(app: App, respx_mock: MockRouter, mocker):
    """额度 API 出错时不向聊天消息泄露响应内容"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.plugins.quota.base import QuotaError
    from src.plugins.llm.plugins.quota.data_source import get_quota

    logger_warning = mocker.patch("src.plugins.llm.plugins.quota.data_source.logger.warning")
    respx_mock.get("https://ai.example.com/api/quotas").mock(
        return_value=httpx.Response(401, json={"error": "secret detail"})
    )
    model = ModelConfig(
        name="aperture",
        quota={"provider": "aperture", "api_url": "https://ai.example.com/api/quotas"},
    )

    with pytest.raises(QuotaError, match="获取额度信息失败，请稍后再试"):
        await get_quota(model)
    assert "secret detail" not in " ".join(str(item) for item in logger_warning.call_args_list)


async def test_quota_not_configured(app: App):
    """模型未配置额度 provider 时给出明确错误"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.plugins.quota.base import QuotaError
    from src.plugins.llm.plugins.quota.data_source import get_quota

    with pytest.raises(QuotaError, match="模型 test-model 未配置额度查询"):
        await get_quota(ModelConfig(name="test-model"))


@pytest.mark.parametrize(
    ("provider", "quota", "expected_capability", "reason"),
    [
        (
            "openai_chat_completions",
            {"provider": "sensitive-provider", "api_key": "sensitive-quota-key"},
            "text",
            "provider 必须是 aperture 或 deepseek",
        ),
        (
            "openai_images",
            {"provider": "aperture", "api_key": "sensitive-quota-key", "timeout": "sensitive-timeout"},
            "image_generation",
            "timeout 必须是整数",
        ),
        ("openai_images", "sensitive-quota-input", "image_generation", "quota 必须是包含 provider 的配置对象"),
    ],
    ids=["unknown-provider", "bad-field", "wrong-shape"],
)
async def test_invalid_quota_does_not_disable_model(
    app: App, mocker, provider: str, quota: dict[str, str] | str, expected_capability: str, reason: str
):
    """额度配置无效时模型仍可用，查询和日志只展示经过筛选的诊断信息。"""
    from src.plugins.llm.config import ScopedConfig
    from src.plugins.llm.plugins.quota.base import QuotaError
    from src.plugins.llm.plugins.quota.data_source import get_quota

    warning = mocker.patch("src.plugins.llm.config.logger.warning")
    config = ScopedConfig.model_validate(
        {
            "base_url": "https://model.example.com/v1",
            "models": [
                {"name": "working-model", "provider": provider, "api_key": "sensitive-model-key", "quota": quota},
            ],
        }
    )
    assert config.get_model_names() == ["working-model"]
    model = config.resolve("working-model")
    assert model.capabilities == {expected_capability}
    assert model.base_url == "https://model.example.com/v1"
    assert model.api_key == "sensitive-model-key"
    assert model.quota is None

    with pytest.raises(QuotaError, match=f"额度配置无效：{reason}") as error:
        await get_quota(model)
    warning_text = str(warning.call_args_list)
    assert "models[" in warning_text
    assert reason in warning_text
    assert "sensitive-" not in warning_text + str(error.value)


@respx.mock(assert_all_called=True)
async def test_get_quotas_merges_requests_and_result_views(app: App, respx_mock: MockRouter):
    """批量查询复用同一 Aperture 请求，并合并共享额度桶的模型。"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.plugins.quota.data_source import get_quotas

    route = respx_mock.get("https://ai.example.com/api/quotas").mock(
        return_value=httpx.Response(
            200,
            json={
                "buckets": [
                    {"name": "deepseek", "current": 4820000000},
                    {"name": "siliconflow", "current": 1250000000},
                ]
            },
        )
    )
    models = [
        ModelConfig(
            name="deepseek-flash",
            quota={
                "provider": "aperture",
                "api_url": "https://ai.example.com/api/quotas",
                "bucket": "deepseek",
            },
        ),
        ModelConfig(
            name="deepseek-pro",
            quota={
                "provider": "aperture",
                "api_url": "https://ai.example.com/api/quotas",
                "bucket": "deepseek",
            },
        ),
        ModelConfig(
            name="qwen",
            quota={
                "provider": "aperture",
                "api_url": "https://ai.example.com/api/quotas",
                "bucket": "siliconflow",
            },
        ),
        ModelConfig(name="without-quota"),
    ]

    result = await get_quotas(models)

    assert result == (
        "deepseek-flash、deepseek-pro 剩余额度：\n"
        "  deepseek: 4.82 元\n\n"
        "qwen 剩余额度：\n"
        "  siliconflow: 1.25 元\n\n"
        "without-quota：未配置额度查询"
    )
    assert route.call_count == 1


@respx.mock(assert_all_called=True)
async def test_get_quotas_keeps_other_results_when_one_request_fails(app: App, respx_mock: MockRouter):
    """批量查询中的单个接口失败不影响其他请求结果。"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.plugins.quota.data_source import get_quotas

    respx_mock.get("https://working.example.com/api/quotas").mock(
        return_value=httpx.Response(200, json={"buckets": [{"name": "working", "current": 2000000000}]})
    )
    respx_mock.get("https://failed.example.com/api/quotas").mock(
        return_value=httpx.Response(503, json={"error": "unavailable"})
    )
    models = [
        ModelConfig(
            name="working",
            quota={"provider": "aperture", "api_url": "https://working.example.com/api/quotas"},
        ),
        ModelConfig(
            name="failed",
            quota={"provider": "aperture", "api_url": "https://failed.example.com/api/quotas"},
        ),
    ]

    result = await get_quotas(models)

    assert result == ("working 剩余额度：\n  working: 2.00 元\n\nfailed：获取额度信息失败，请稍后再试")


@pytest.mark.parametrize(
    ("base_url", "quota_url", "proxy", "expected_error"),
    [
        ("", "https://broken.example.com:bad-port", None, "额度查询接口或代理地址无效"),
        ("https://[broken-ipv6.example.com/v1", "", None, "额度查询接口地址无效"),
        (
            "",
            "https://billing.example.com/user/balance",
            "https://proxy.example.com:bad-port",
            "额度查询接口或代理地址无效",
        ),
    ],
    ids=["explicit-url", "implicit-url", "proxy"],
)
@respx.mock(assert_all_called=True)
async def test_get_quotas_keeps_other_results_with_invalid_address(
    app: App, respx_mock: MockRouter, base_url: str, quota_url: str, proxy: str | None, expected_error: str
):
    """无效的额度接口、模型地址或代理地址只影响该模型，其他请求仍返回余额。"""
    from src.plugins.llm.config import ModelConfig
    from src.plugins.llm.plugins.quota.data_source import get_quotas

    respx_mock.get("https://working.example.com/api/quotas").mock(
        return_value=httpx.Response(200, json={"buckets": [{"name": "working", "current": 2000000000}]})
    )
    models = [
        ModelConfig(
            name="broken",
            base_url=base_url,
            api_key="sk-model",
            quota={"provider": "deepseek", "api_url": quota_url, "proxy": proxy},
        ),
        ModelConfig(
            name="working", quota={"provider": "aperture", "api_url": "https://working.example.com/api/quotas"}
        ),
    ]

    result = await get_quotas(models)

    assert result == f"broken：{expected_error}\n\nworking 剩余额度：\n  working: 2.00 元"
    assert len(respx_mock.calls) == 1


@pytest.mark.parametrize(
    "message", ["/llm quota deepseek", "/quota deepseek", "/额度 deepseek", "/quotadeepseek", "/额度deepseek"]
)
@respx.mock(assert_all_called=True)
async def test_llm_quota_command_uses_selected_model(
    app: App,
    respx_mock: MockRouter,
    mocker,
    message: str,
):
    """主命令和别名均可使用指定模型自己的额度接口。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names
    from src.plugins.llm.plugins.quota import quota_cmd

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="without-quota"),
            ModelConfig(
                name="deepseek",
                quota={"provider": "deepseek"},
            ),
        ],
    )

    await set_available_model_names("QQClient_10000", ["without-quota", "deepseek"])
    mocker.patch.object(plugin_config, "base_url", "https://api.deepseek.com")
    mocker.patch.object(plugin_config, "api_key", "sk-test")
    route = respx_mock.get("https://api.deepseek.com/user/balance").mock(
        return_value=httpx.Response(
            200,
            json={
                "is_available": False,
                "balance_infos": [
                    {
                        "currency": "CNY",
                        "total_balance": "0.00",
                        "granted_balance": "0.00",
                        "topped_up_balance": "0.00",
                    }
                ],
            },
        )
    )

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message(message))

        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            "deepseek 剩余额度：\n  当前账户无可用余额\n  CNY: 0.00 元（赠金 0.00 元，充值 0.00 元）",
            True,
            at_sender=True,
        )
        ctx.should_finished(quota_cmd)

    assert route.calls[0].request.headers["Authorization"] == "Bearer sk-test"


@pytest.mark.parametrize("message", ["/llm quota --all", "/quota --all", "/额度 --all", "/quota--all", "/额度--all"])
async def test_llm_quota_command_all_uses_available_models(app: App, mocker, message: str):
    """所有额度命令的 --all 都只查询本群已启用的模型。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names
    from src.plugins.llm.plugins.quota import quota_cmd

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="first", quota={"provider": "aperture"}),
            ModelConfig(name="second"),
            ModelConfig(name="hidden", quota={"provider": "aperture"}),
        ],
    )
    await set_available_model_names("QQClient_10000", ["first", "second"])
    get_quotas = mocker.patch("src.plugins.llm.plugins.quota.get_quotas", return_value="批量额度结果")

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message(message))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "批量额度结果", True, at_sender=True)
        ctx.should_finished(quota_cmd)

    queried_models = get_quotas.await_args.args[0]
    assert [model.name for model in queried_models] == ["first", "second"]


async def test_llm_quota_command_rejects_model_with_all(app: App, mocker):
    """额度查询不能同时指定模型和 --all。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names
    from src.plugins.llm.plugins.quota import quota_cmd

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="first")])
    await set_available_model_names("QQClient_10000", ["first"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm quota first --all"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "不能同时指定模型和 --all", True, at_sender=True)
        ctx.should_finished(quota_cmd)


@respx.mock(assert_all_called=True)
async def test_llm_quota_command_defaults_to_current_model(app: App, respx_mock: MockRouter, mocker):
    """只读取一次群配置，当前对话模型配置了额度时优先查询它。"""
    from src.plugins.llm import data_source
    from src.plugins.llm.config import ModelConfig, plugin_config

    url = "https://current.example.com/api/quotas"
    respx_mock.get(url).mock(
        return_value=httpx.Response(200, json={"buckets": [{"name": "chat", "current": 3000000000}]})
    )
    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(
                name="first", quota={"provider": "aperture", "api_url": "https://first.example.com/api/quotas"}
            ),
            ModelConfig(name="current", quota={"provider": "aperture", "api_url": url}),
        ],
    )
    await data_source.set_available_model_names("QQClient_10000", ["first", "current"])
    await data_source.set_model_name("QQClient_10000", "current")
    read_group = mocker.spy(data_source, "_get_config")

    await _assert_quota_reply(app, "/quota", "current 剩余额度：\n  chat: 3.00 元")

    read_group.assert_awaited_once_with("QQClient_10000")


@pytest.mark.parametrize("has_text_model", [True, False], ids=["drawing-and-chat", "drawing-only"])
@respx.mock(assert_all_called=True)
async def test_quota_command_falls_back_to_single_enabled_candidate(
    app: App, respx_mock: MockRouter, mocker, has_text_model: bool
):
    """唯一有额度配置的已启用模型可以是生图模型。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names

    url = "https://drawing.example.com/api/quotas"
    respx_mock.get(url).mock(
        return_value=httpx.Response(200, json={"buckets": [{"name": "draw", "current": 5000000000}]})
    )
    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="without-quota"),
            ModelConfig(name="drawing", provider="openai_images", quota={"provider": "aperture", "api_url": url}),
            ModelConfig.model_validate(
                {"name": "broken", "provider": "openai_images", "quota": {"provider": "unknown"}}
            ),
            ModelConfig(name="hidden", quota={"provider": "aperture"}),
        ],
    )
    names = ["without-quota", "drawing", "broken"] if has_text_model else ["drawing", "broken"]
    await set_available_model_names("QQClient_10000", names)

    await _assert_quota_reply(app, "/quota", "drawing 剩余额度：\n  draw: 5.00 元")


@respx.mock()
async def test_quota_command_lists_candidates_when_no_default_has_quota(app: App, mocker):
    """有多个额度候选时提示已启用的模型名和 --all。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="without-quota"),
            ModelConfig(name="chat", quota={"provider": "aperture"}),
            ModelConfig(name="drawing", provider="openai_images", quota={"provider": "aperture"}),
            ModelConfig(name="hidden", quota={"provider": "aperture"}),
        ],
    )
    await set_available_model_names("QQClient_10000", ["without-quota", "chat", "drawing"])

    await _assert_quota_reply(
        app, "/quota", "本群有多个模型配置了额度查询：chat、drawing。请指定模型名，或使用 /quota --all"
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("/quota", "broken：额度配置无效：provider 必须是 aperture 或 deepseek"),
        ("/quota broken", "模型 broken 额度配置无效：provider 必须是 aperture 或 deepseek"),
        ("/quota --all", "plain：未配置额度查询\n\nbroken：额度配置无效：provider 必须是 aperture 或 deepseek"),
    ],
)
@respx.mock()
async def test_quota_command_reports_invalid_config(app: App, mocker, message: str, expected: str):
    """默认、显式和批量查询均可看到额度配置错误。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="plain"),
            ModelConfig.model_validate({"name": "broken", "quota": {"provider": "sensitive-provider"}}),
            ModelConfig.model_validate({"name": "hidden", "quota": {"provider": "aperture", "timeout": "bad"}}),
        ],
    )
    await set_available_model_names("QQClient_10000", ["plain", "broken"])

    await _assert_quota_reply(app, message, expected)


async def test_quota_command_reports_when_no_model_configured_for_quota(app: App, mocker):
    """所有已启用模型都没有额度配置时给出提示。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="plain")])
    await set_available_model_names("QQClient_10000", ["plain"])

    await _assert_quota_reply(app, "/quota", "本群已启用的模型均未配置额度查询")


async def test_llm_quota_denies_group_without_available_models(app: App, mocker):
    """未配置群组准入列表时不允许查询额度。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.plugins.quota import quota_cmd

    mocker.patch.object(plugin_config, "models", [ModelConfig(name="first")])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm quota"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群未启用任何模型，请联系超级管理员配置", True, at_sender=True)
        ctx.should_finished(quota_cmd)


async def test_llm_quota_rejects_unavailable_model(app: App, mocker):
    """额度查询不能绕过群组模型准入列表。"""
    from src.plugins.llm.config import ModelConfig, plugin_config
    from src.plugins.llm.data_source import set_available_model_names
    from src.plugins.llm.plugins.quota import quota_cmd

    mocker.patch.object(
        plugin_config,
        "models",
        [ModelConfig(name="first"), ModelConfig(name="hidden")],
    )
    await set_available_model_names("QQClient_10000", ["first"])

    async with app.test_matcher() as ctx:
        adapter = get_adapter(Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter)
        event = fake_group_message_event_v11(message=Message("/llm quota hidden"))

        ctx.receive_event(bot, event)
        ctx.should_call_send(event, "本群未启用的模型：hidden，可用：first", True, at_sender=True)
        ctx.should_finished(quota_cmd)
