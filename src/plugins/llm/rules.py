"""大模型入口的共用匹配规则。"""

from copy import copy
from typing import TYPE_CHECKING

from arclet.alconna import command_manager
from arclet.alconna.exceptions import InvalidParam, NullMessage
from nonebot.adapters import Bot, Event
from nonebot.consts import CMD_ARG_KEY, CMD_KEY, CMD_WHITESPACE_KEY, PREFIX_KEY
from nonebot.matcher import matchers
from nonebot.rule import CommandRule, Rule, ShellCommandRule, TrieRule, to_me
from nonebot.typing import T_State
from nonebot_plugin_alconna import UniMessage
from nonebot_plugin_alconna.rule import AlconnaRule
from nonebot_plugin_alconna.uniseg.constraint import SerializeFailed
from nonebot_plugin_uninfo import Uninfo

from .config import plugin_config

if TYPE_CHECKING:
    from arclet.alconna import Alconna


async def is_non_private(session: Uninfo) -> bool:
    """拒绝私聊，允许群聊、频道和子频道事件。"""
    return not session.scene.is_private


NON_PRIVATE_RULE = Rule(is_non_private)
_TO_ME_RULE = to_me()


def _matches_alconna_head(command: "Alconna", message: UniMessage) -> bool:
    """检查命令头或快捷词，跳过参数解析、快捷词回调和输出。"""
    analyser = command_manager.require(command)
    argv = copy(command_manager.resolve(command))
    argv.context = {}
    argv.message_cache = False
    try:
        argv.build(message)
        return analyser.header_handler(analyser.command_header, argv).matched
    except InvalidParam as error:
        head = error.args[1] if len(error.args) > 1 else None
        if not isinstance(head, str) or not head:
            return False
        try:
            command_manager.find_shortcut(command, [head, *argv.release(no_split=True)])
        except ValueError:
            return False
        return True
    except (NullMessage, RuntimeError):
        return False


async def _is_registered_command(bot: Bot, event: Event, state: T_State) -> bool:
    try:
        message = event.get_message()
    except (NotImplementedError, ValueError):
        return False
    if not message:
        return False

    # NoneBot 在调用匹配器前已经查过命令前缀表。直接调用规则的测试没有这份状态。
    prefix = state.get(PREFIX_KEY)
    if prefix is None:
        prefix = TrieRule.get_value(bot, event, {})
    cmd = prefix[CMD_KEY]
    try:
        uni_message = UniMessage.of(message, bot=bot)
    except SerializeFailed:
        uni_message = None

    checked_alconna = set()
    for priority_matchers in matchers.values():
        for matcher in priority_matchers:
            if matcher.type not in ("", "message"):
                continue
            for checker in matcher.rule.checkers:
                rule = checker.call
                if isinstance(rule, CommandRule) and cmd in rule.cmds:
                    # 内置 CommandRule 只检查命令名与空白分隔符。
                    if await rule(cmd, prefix[CMD_ARG_KEY], prefix[CMD_WHITESPACE_KEY]):
                        return True
                elif isinstance(rule, ShellCommandRule) and cmd in rule.cmds:
                    return True
                elif isinstance(rule, AlconnaRule) and uni_message is not None:
                    command = rule.command()
                    if command is None or command in checked_alconna or command_manager.is_disable(command):
                        continue
                    checked_alconna.add(command)
                    if _matches_alconna_head(command, uni_message):
                        return True
    return False


async def is_follow_up_message(bot: Bot, event: Event, state: T_State) -> bool:
    """等待下一轮时，将已登记的命令留给原来的机器人响应器。"""
    return not await _is_registered_command(bot, event, state)


async def should_handle_mention(bot: Bot, event: Event, state: T_State) -> bool:
    """按配置处理群聊里的 @ 消息。"""
    if not plugin_config.respond_to_mention or event.get_type() != "message":
        return False
    if not await _TO_ME_RULE(bot, event, state):
        return False
    if await _is_registered_command(bot, event, state):
        return False
    return await NON_PRIVATE_RULE(bot, event, state)


MENTION_RULE = Rule(should_handle_mention)
