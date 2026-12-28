"""
合并转发工具模块

把消息链包装为 QQ 合并转发节点。仅在 aiocqhttp 平台且配置开启时生效，
其余情况原样返回普通消息链。
"""

from __future__ import annotations

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain


def is_forward_platform(event) -> bool:
    """判断当前事件是否来自支持合并转发的 aiocqhttp（QQ）平台。"""
    try:
        return event.get_platform_name() == "aiocqhttp"
    except Exception:
        return False


def can_forward(event, config_manager) -> bool:
    """配置开关打开且平台支持时才允许合并转发。"""
    return bool(getattr(config_manager, "forward_enabled", False)) and is_forward_platform(
        event
    )


def wrap_forward(event, chain) -> MessageChain:
    """把消息链包装成单节点合并转发（不做开关判断）。"""
    components = list(chain.chain) if isinstance(chain, MessageChain) else list(chain)
    node = Comp.Node(
        content=components,
        uin=str(event.get_self_id() or "0"),
        name="",
    )
    return MessageChain([node])


def maybe_wrap_forward(event, chain, config_manager) -> MessageChain:
    """按配置决定是否包装成合并转发；不满足条件时原样返回 MessageChain。"""
    if isinstance(chain, MessageChain):
        mc = chain
    else:
        mc = MessageChain(list(chain))
    if not mc.chain or not can_forward(event, config_manager):
        return mc
    if any(isinstance(comp, (Comp.Node, Comp.Nodes)) for comp in mc.chain):
        return mc
    try:
        return wrap_forward(event, mc)
    except Exception as e:
        logger.warning(f"构建合并转发失败，回退普通消息: {e}")
        return mc
