"""测试大模型配置解析与回退。"""

from nonebug import App


def test_model_config_defaults(app: App):
    """模型配置的默认值：模型名、服务地址和请求上限。"""
    from src.plugins.llm.config import ModelCapability, ModelConfig, ProviderName, ScopedConfig

    chat = ModelConfig(name="deepseek-chat")
    assert chat.model == "deepseek-chat"
    assert chat.capabilities == {ModelCapability.TEXT}

    anthropic = ModelConfig(
        name="claude",
        provider="anthropic_messages",
        model="claude-opus-5",
        capabilities={"vision"},
    )
    assert anthropic.model == "claude-opus-5"
    assert anthropic.capabilities == {ModelCapability.VISION}

    multimodal = ModelConfig(name="multimodal", capabilities={"text", "vision"})
    assert multimodal.capabilities == {ModelCapability.TEXT, ModelCapability.VISION}

    painter = ModelConfig(
        name="painter",
        provider=ProviderName.OPENAI_RESPONSES,
        capabilities={ModelCapability.TEXT, ModelCapability.IMAGE_GENERATION},
    )
    assert painter.capabilities == {ModelCapability.TEXT, ModelCapability.IMAGE_GENERATION}

    config = ScopedConfig(base_url="https://global.example.com", models=[chat, anthropic])
    assert config.prefer_markdown is False
    assert config.max_requests == 10
    assert config.request_notice_delay == 20.0
    assert config.request_notice_interval == 60.0
    assert config.resolve("deepseek-chat").base_url == "https://global.example.com"
    assert config.resolve("claude").base_url == "https://global.example.com"

    assert ScopedConfig(models=[chat]).resolve("deepseek-chat").base_url == ""

    assert ScopedConfig.model_validate({"prefer_markdown": True}).prefer_markdown is True


def test_legacy_zssm_resource_config_aliases(app: App):
    """旧版解释模式设置仍可配置正文读取限制和网页搜索代理。"""
    from src.plugins.llm.config import ScopedConfig

    config = ScopedConfig.model_validate(
        {
            "zssm_max_resource_bytes": 1024,
            "zssm_max_resource_chars": 2048,
            "zssm_max_pdf_pages": 3,
            "zssm_resource_timeout": 4,
            "zssm_resource_proxy": "http://proxy.example.com",
        }
    )

    assert config.web_fetch_max_bytes == 1024
    assert config.web_fetch_max_chars == 2048
    assert config.web_fetch_max_pdf_pages == 3
    assert config.web_fetch_timeout == 4
    assert config.web_proxy == "http://proxy.example.com"


def test_retired_web_config_is_ignored(app: App):
    """旧搜索选项及抓取虚拟地址设置不再生效。"""
    from src.plugins.llm.config import ScopedConfig

    config = ScopedConfig.model_validate(
        {
            "web_search_region": "us-en",
            "web_search_safesearch": "off",
            "web_search_backend": "bing",
            "web_fetch_fake_ip_ranges": ["198.18.0.0/15"],
            "zssm_resource_fake_ip_ranges": ["198.18.0.0/15"],
        }
    )

    assert config == ScopedConfig()


def test_resolve_falls_back_to_global(app: App, mocker):
    """模型未单独配置时回退到全局服务地址、密钥与人设"""
    from src.plugins.llm.config import ModelConfig, plugin_config

    mocker.patch.object(
        plugin_config,
        "models",
        [
            ModelConfig(name="a"),
            ModelConfig(name="b", base_url="https://model.example.com", api_key="sk-own"),
        ],
    )
    mocker.patch.object(plugin_config, "base_url", "https://global.example.com")
    mocker.patch.object(plugin_config, "api_key", "sk-global")
    mocker.patch.object(plugin_config, "prompt", "你是助手")

    assert plugin_config.resolve("a").base_url == "https://global.example.com"
    assert plugin_config.resolve("a").api_key == "sk-global"
    assert plugin_config.resolve("a").prompt == "你是助手"
    # 已单独配置的服务地址与密钥不被覆盖
    assert plugin_config.resolve("b").base_url == "https://model.example.com"
    assert plugin_config.resolve("b").api_key == "sk-own"
    # resolve 返回副本，不污染原配置
    assert plugin_config.get_model("a").base_url == ""
    assert plugin_config.get_model("a").api_key == ""
