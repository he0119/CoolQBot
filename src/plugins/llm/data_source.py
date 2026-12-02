"""群组大模型配置的读写"""

from __future__ import annotations

from asyncio import Lock
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import select

from .config import ModelCapability, plugin_config
from .models import GroupLLMConfig

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# 群模型授权和默认选择共用一行，先后执行修改，避免从同一份旧配置写回两个结果。
_config_write_lock = Lock()


@dataclass(frozen=True)
class GroupModelOverview:
    """群组已启用模型与各用途的默认选择。"""

    available_model_names: list[str]
    model_name: str
    zssm_model_name: str
    image_model_name: str = ""
    _preferred_vision_model_name: str | None = None

    @property
    def zssm_vision_model_name(self) -> str:
        return _resolve_zssm_vision_model_name(self._preferred_vision_model_name, self.available_model_names)


async def _load_config(session: AsyncSession, session_id: str) -> GroupLLMConfig | None:
    return (await session.scalars(select(GroupLLMConfig).where(GroupLLMConfig.session_id == session_id))).one_or_none()


async def _get_config(session_id: str) -> GroupLLMConfig | None:
    async with get_session() as session:
        return await _load_config(session, session_id)


def _available_names(config: GroupLLMConfig | None) -> list[str]:
    """按全局配置顺序筛出本群可用模型。"""
    names = plugin_config.get_model_names()
    if not config or config.available_models is None:
        return []
    allowed = set(config.available_models)
    return [name for name in names if name in allowed]


def _capable_names(names: list[str], capability: ModelCapability) -> list[str]:
    """按全局配置顺序筛出声明指定能力的模型。"""
    return [name for name in names if capability in plugin_config.get_model(name).capabilities]


def _require_text_names(names: list[str]) -> list[str]:
    if not names:
        if not plugin_config.get_model_names():
            raise ValueError("未配置任何模型，请先在 .env 中配置 LLM__MODELS")
        raise ValueError("本群未启用任何模型，请联系超级管理员配置")
    text_names = _capable_names(names, ModelCapability.TEXT)
    if not text_names:
        raise ValueError("本群未启用支持文本的模型，请联系超级管理员配置")
    return text_names


def _resolve_model_name(config: GroupLLMConfig | None, text_names: list[str]) -> str | None:
    if config and config.model_name in text_names:
        return config.model_name
    return text_names[0] if text_names else None


def _resolve_zssm_model_name(config: GroupLLMConfig | None, text_names: list[str], default: str) -> str:
    if config and config.zssm_model is not None and config.zssm_model in text_names:
        return config.zssm_model
    return default


def _is_image_model(name: str) -> bool:
    """声明了 image_generation 能力的模型才能作为生图模型；接口是否支持已在加载配置时校验。"""
    return ModelCapability.IMAGE_GENERATION in plugin_config.get_model(name).capabilities


def _resolve_image_model_name(config: GroupLLMConfig | None, names: list[str]) -> str:
    """优先使用群组显式设置，否则选择本群首个已启用的生图模型。"""
    if config and config.image_model in names and config.image_model and _is_image_model(config.image_model):
        return config.image_model
    return next((name for name in names if _is_image_model(name)), "")


def _resolve_zssm_vision_model_name(preferred: str | None, names: list[str]) -> str:
    """优先使用群组显式设置，否则选择首个已启用的视觉模型。"""
    if preferred and preferred in names and ModelCapability.VISION in plugin_config.get_model(preferred).capabilities:
        return preferred
    return next(
        (name for name in names if ModelCapability.VISION in plugin_config.get_model(name).capabilities),
        "",
    )


async def get_available_model_names(session_id: str) -> list[str]:
    """获取本群可用模型；未配置准入列表时默认拒绝。"""
    return _available_names(await _get_config(session_id))


async def get_model_overview(session_id: str) -> GroupModelOverview:
    """一次查询获取本群已启用模型和默认模型设置。"""
    config = await _get_config(session_id)
    names = _available_names(config)

    text_names = _capable_names(names, ModelCapability.TEXT)
    model_name = _resolve_model_name(config, text_names) or ""
    return GroupModelOverview(
        available_model_names=names,
        model_name=model_name,
        zssm_model_name=_resolve_zssm_model_name(config, text_names, model_name),
        image_model_name=_resolve_image_model_name(config, names),
        _preferred_vision_model_name=config.zssm_vision_model if config else None,
    )


async def get_model_name(session_id: str) -> str:
    """获取群组当前使用的模型名

    群组未设置或所设模型已下线时，回退到本群启用的第一个模型。
    """
    config = await _get_config(session_id)
    text_names = _require_text_names(_available_names(config))
    return _resolve_model_name(config, text_names) or ""


def _require_enabled_model(
    config: GroupLLMConfig | None, model_name: str, *, show_available: bool = False
) -> GroupLLMConfig:
    names = _available_names(config)
    if config is not None and model_name in names:
        return config
    message = f"本群未启用的模型：{model_name}"
    if show_available:
        message += f"，可用：{'、'.join(names)}"
    raise ValueError(message)


async def set_model_name(session_id: str, model_name: str) -> None:
    """设置群组默认模型"""
    async with _config_write_lock, get_session() as session:
        config = _require_enabled_model(await _load_config(session, session_id), model_name, show_available=True)
        if ModelCapability.TEXT not in plugin_config.get_model(model_name).capabilities:
            raise ValueError(f"模型 {model_name} 未声明 text 能力，不能用于文本对话")
        config.model_name = model_name
        await session.commit()
    logger.info("LLM 群组默认模型已更新（模型={}）", model_name)


def _require_known_model_names(model_names: list[str], known_names: set[str]) -> None:
    unknown = list(dict.fromkeys(name for name in model_names if name not in known_names))
    if unknown:
        raise ValueError(f"未配置的模型：{'、'.join(unknown)}")


def _update_available_models(config: GroupLLMConfig, available: list[str]) -> None:
    """写入启用列表并清理失效的群级模型选择。"""
    config.available_models = available or None
    text_available = _capable_names(available, ModelCapability.TEXT)
    config.model_name = _resolve_model_name(config, text_available)
    if config.zssm_model not in text_available:
        config.zssm_model = None
    if config.zssm_vision_model not in _capable_names(available, ModelCapability.VISION):
        config.zssm_vision_model = None
    if config.image_model not in _capable_names(available, ModelCapability.IMAGE_GENERATION):
        config.image_model = None


async def _set_available_model_names(session_id: str, model_names: list[str], *, extend: bool) -> list[str]:
    async with _config_write_lock, get_session() as session:
        config = await _load_config(session, session_id)
        configured_names = plugin_config.get_model_names()
        _require_known_model_names(model_names, set(configured_names))
        requested = set(model_names)
        if extend and config and config.available_models:
            requested.update(config.available_models)
        available = [name for name in configured_names if name in requested]
        if not available:
            raise ValueError("至少需要为本群启用一个模型")
        if config is None:
            config = GroupLLMConfig(session_id=session_id)
            session.add(config)
        _update_available_models(config, available)
        await session.commit()

    logger.info("LLM 群组可用模型已更新（数量={}）", len(available))
    return available


async def set_available_model_names(session_id: str, model_names: list[str]) -> list[str]:
    """替换本群启用模型，并清理不再可用的群级模型选择。"""
    return await _set_available_model_names(session_id, model_names, extend=False)


async def clear_available_model_names(session_id: str) -> None:
    """禁用本群全部模型。"""
    async with _config_write_lock, get_session() as session:
        config = await _load_config(session, session_id)
        if config:
            _update_available_models(config, [])
            await session.commit()
    logger.info("LLM 群组模型已全部禁用")


async def enable_model_names(session_id: str, model_names: list[str]) -> list[str]:
    """在本群现有列表上增量启用模型。"""
    return await _set_available_model_names(session_id, model_names, extend=True)


async def disable_model_names(session_id: str, model_names: list[str]) -> list[str]:
    """从本群现有列表中增量禁用模型，并清理失效的群级模型选择。"""
    async with _config_write_lock, get_session() as session:
        config = await _load_config(session, session_id)
        configured_names = plugin_config.get_model_names()
        # 即使模型已经下线，超级管理员也可以撤销本群仍保存的授权。
        saved_names = set(config.available_models or ()) if config else set()
        _require_known_model_names(model_names, saved_names.union(configured_names))
        disabled = set(model_names)
        remaining = [name for name in configured_names if name in saved_names and name not in disabled]
        if config:
            _update_available_models(config, remaining)
            await session.commit()
    logger.info("LLM 群组可用模型已更新（数量={}）", len(remaining))
    return remaining


async def get_zssm_model_name(session_id: str) -> str:
    """获取本群解释模型；未单独设置时跟随本群默认模型。"""
    config = await _get_config(session_id)
    text_names = _require_text_names(_available_names(config))
    return _resolve_zssm_model_name(config, text_names, _resolve_model_name(config, text_names) or "")


async def set_zssm_model_name(session_id: str, model_name: str) -> None:
    """设置本群解释模型。"""
    async with _config_write_lock, get_session() as session:
        config = _require_enabled_model(await _load_config(session, session_id), model_name)
        if ModelCapability.TEXT not in plugin_config.get_model(model_name).capabilities:
            raise ValueError(f"模型 {model_name} 未声明 text 能力，不能用于文本解释")
        config.zssm_model = model_name
        await session.commit()
    logger.info("LLM 群组解释模型已更新（模型={}）", model_name)


async def clear_zssm_model_name(session_id: str) -> None:
    """清除本群解释模型，使其跟随本群默认模型。"""
    async with _config_write_lock, get_session() as session:
        config = await _load_config(session, session_id)
        if config:
            config.zssm_model = None
            await session.commit()
    logger.info("LLM 群组解释模型已恢复为跟随默认模型")


async def get_zssm_vision_model_name(session_id: str) -> str:
    """获取本群解释模式使用的独立视觉模型；未设置时自动选择。"""
    config = await _get_config(session_id)
    preferred = config.zssm_vision_model if config else None
    return _resolve_zssm_vision_model_name(preferred, _available_names(config))


async def set_zssm_vision_model_name(session_id: str, model_name: str) -> None:
    """设置本群解释模式使用的独立视觉模型。"""
    async with _config_write_lock, get_session() as session:
        config = _require_enabled_model(await _load_config(session, session_id), model_name)
        if ModelCapability.VISION not in plugin_config.get_model(model_name).capabilities:
            raise ValueError(f"视觉模型 {model_name} 未声明 vision 能力")
        config.zssm_vision_model = model_name
        await session.commit()
    logger.info("LLM 群组视觉模型已更新（模型={}）", model_name)


async def clear_zssm_vision_model_name(session_id: str) -> None:
    """清除本群解释模式的显式视觉模型，使其恢复自动选择。"""
    async with _config_write_lock, get_session() as session:
        config = await _load_config(session, session_id)
        if config:
            config.zssm_vision_model = None
            await session.commit()
    logger.info("LLM 群组视觉模型已恢复自动选择")


async def get_tts_model(session_id: str) -> str:
    """获取群组当前使用的 TTS 模型名"""
    config = await _get_config(session_id)
    if config and config.tts_model:
        return config.tts_model
    return plugin_config.tts_model


async def set_tts_model(session_id: str, tts_model: str) -> None:
    """设置群组默认 TTS 模型"""
    async with _config_write_lock, get_session() as session:
        config = await _load_config(session, session_id)
        if config:
            config.tts_model = tts_model
        else:
            session.add(GroupLLMConfig(session_id=session_id, tts_model=tts_model))
        await session.commit()
    logger.info("LLM 群组默认 TTS 模型已更新（模型={}）", tts_model)


async def get_image_model_name(session_id: str) -> str:
    """获取本群生图模型；未设置时自动选择本群首个生图模型。"""
    config = await _get_config(session_id)
    return _resolve_image_model_name(config, _available_names(config))


async def get_image_model_candidates(session_id: str) -> tuple[list[str], list[str]]:
    """返回一次群准入快照及按默认优先级排序的生图候选。"""
    config = await _get_config(session_id)
    names = _available_names(config)
    preferred = _resolve_image_model_name(config, names)
    images = [name for name in names if _is_image_model(name)]
    if preferred:
        images.remove(preferred)
        images.insert(0, preferred)
    return names, images


async def set_image_model_name(session_id: str, model_name: str) -> None:
    """设置本群生图模型。"""
    async with _config_write_lock, get_session() as session:
        config = _require_enabled_model(await _load_config(session, session_id), model_name)
        model = plugin_config.get_model(model_name)
        if ModelCapability.IMAGE_GENERATION not in model.capabilities:
            raise ValueError(f"模型 {model_name} 未声明 image_generation 能力，不能用于生成图片")
        config.image_model = model_name
        await session.commit()
    logger.info("LLM 群组生图模型已更新（模型={}）", model_name)


async def clear_image_model_name(session_id: str) -> None:
    """清除本群显式设置的生图模型，使其恢复自动选择。"""
    async with _config_write_lock, get_session() as session:
        config = await _load_config(session, session_id)
        if config:
            config.image_model = None
            await session.commit()
    logger.info("LLM 群组生图模型已恢复自动选择")
