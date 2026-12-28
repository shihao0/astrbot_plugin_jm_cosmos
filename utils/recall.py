"""
自动撤回工具模块

提供消息发送后自动撤回的功能，仅支持 aiocqhttp 平台。
"""

import asyncio
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain


def _compress_image(image_path: str, quality: int = 60) -> str | None:
    """
    压缩图片以减小文件大小

    Args:
        image_path: 原始图片路径
        quality: 压缩质量 (1-100)

    Returns:
        压缩后的图片路径，失败返回 None
    """
    try:
        import time

        from PIL import Image

        path = Path(image_path)
        if not path.exists():
            return None

        # 生成唯一的压缩文件名（使用时间戳避免缓存问题）
        timestamp = int(time.time() * 1000)
        compressed_path = path.parent / f"{path.stem}_compressed_{timestamp}.jpg"

        with Image.open(path) as img:
            # 转换为 RGB（处理 RGBA 等格式）
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")

            # 如果图片太大，先缩小尺寸
            max_size = 1024
            if img.width > max_size or img.height > max_size:
                ratio = min(max_size / img.width, max_size / img.height)
                new_size = (int(img.width * ratio), int(img.height * ratio))
                img = img.resize(new_size, Image.Resampling.LANCZOS)

            # 保存压缩后的图片
            img.save(str(compressed_path), "JPEG", quality=quality, optimize=True)

        logger.debug(
            f"图片已压缩: {path.stat().st_size} -> {compressed_path.stat().st_size} bytes"
        )
        return str(compressed_path)

    except ImportError:
        logger.warning("PIL 未安装，无法压缩图片")
        return None
    except Exception as e:
        logger.warning(f"压缩图片失败: {e}")
        return None


def _get_text_only_chain(message_chain: MessageChain) -> MessageChain | None:
    """
    从消息链中提取纯文字内容（移除图片）

    Returns:
        纯文字消息链，如果没有文字返回 None
    """
    text_components = _strip_images(message_chain.chain)
    if text_components:
        return MessageChain(text_components)
    return None


def _strip_images(components) -> list:
    """递归移除组件中的图片（包括合并转发节点内部）"""
    result = []
    for comp in components:
        if isinstance(comp, Comp.Image):
            continue
        if isinstance(comp, dict) and comp.get("type") == "image":
            continue
        if isinstance(comp, Comp.Node):
            sub = _strip_images(comp.content)
            if sub:
                result.append(Comp.Node(content=sub, uin=comp.uin, name=comp.name))
            continue
        if isinstance(comp, Comp.Nodes):
            sub_nodes = []
            for node in comp.nodes:
                sub = _strip_images(node.content)
                if sub:
                    sub_nodes.append(
                        Comp.Node(content=sub, uin=node.uin, name=node.name)
                    )
            if sub_nodes:
                result.append(Comp.Nodes(sub_nodes))
            continue
        result.append(comp)
    return result


def _compress_components(components) -> tuple[list, list[str], bool]:
    """递归压缩组件中的图片（包括合并转发节点内部）"""
    new_components = []
    temp_files: list[str] = []
    changed = False
    for comp in components:
        if isinstance(comp, Comp.Image):
            image_path = getattr(comp, "file", None) or getattr(comp, "path", None)
            if image_path and not str(image_path).startswith(
                ("http://", "https://", "base64://")
            ):
                compressed_path = _compress_image(str(image_path))
                if compressed_path:
                    new_components.append(Comp.Image(file=compressed_path))
                    temp_files.append(compressed_path)
                    changed = True
                    continue
            new_components.append(comp)
        elif isinstance(comp, Comp.Node):
            sub, sub_temp, sub_changed = _compress_components(comp.content)
            temp_files.extend(sub_temp)
            if sub_changed:
                new_components.append(
                    Comp.Node(content=sub, uin=comp.uin, name=comp.name)
                )
                changed = True
            else:
                new_components.append(comp)
        elif isinstance(comp, Comp.Nodes):
            sub_nodes = []
            sub_changed_any = False
            for node in comp.nodes:
                sub, sub_temp, sub_changed = _compress_components(node.content)
                temp_files.extend(sub_temp)
                if sub_changed:
                    sub_nodes.append(
                        Comp.Node(content=sub, uin=node.uin, name=node.name)
                    )
                    sub_changed_any = True
                else:
                    sub_nodes.append(node)
            if sub_changed_any:
                new_components.append(Comp.Nodes(sub_nodes))
                changed = True
            else:
                new_components.append(comp)
        else:
            new_components.append(comp)
    return new_components, temp_files, changed


def _get_compressed_message_chain(
    message_chain: MessageChain,
) -> tuple[MessageChain | None, list[str]]:
    """
    尝试压缩消息链中的图片

    Returns:
        (压缩后的消息链, 需要清理的临时文件列表)
        如果没有图片或压缩失败返回 (None, [])
    """
    new_chain, temp_files, has_compressed = _compress_components(message_chain.chain)
    if has_compressed:
        return MessageChain(new_chain), temp_files
    return None, []


def _cleanup_temp_files(file_paths: list[str]) -> None:
    """清理临时文件"""
    for path in file_paths:
        try:
            Path(path).unlink(missing_ok=True)
        except Exception:
            pass


async def send_with_recall(
    event: AstrMessageEvent,
    message_chain: MessageChain,
    delay: int = 60,
) -> None:
    """
    发送消息并在指定时间后自动撤回

    Args:
        event: AstrBot消息事件
        message_chain: 要发送的消息链
        delay: 撤回延迟（秒），默认60秒

    Note:
        仅支持 aiocqhttp 平台（QQ/NapCat/Lagrange）
        其他平台会回退到普通发送，不执行撤回
        发送超时时会自动尝试压缩图片后重试
    """
    # 检查平台是否为 aiocqhttp
    if event.get_platform_name() != "aiocqhttp":
        # 其他平台回退到普通发送
        await event.send(message_chain)
        return

    # 导入平台特定的类
    try:
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
            AiocqhttpMessageEvent,
        )
    except ImportError:
        # 导入失败时回退到普通发送
        await event.send(message_chain)
        return

    # 获取 bot 实例
    if not hasattr(event, "bot"):
        await event.send(message_chain)
        return

    bot = event.bot
    is_group = bool(event.get_group_id())
    session_id_str = event.get_group_id() if is_group else event.get_sender_id()

    # 确保 session_id 是数字
    if not session_id_str or not str(session_id_str).isdigit():
        await event.send(message_chain)
        return

    session_id = int(session_id_str)

    async def do_send(chain: MessageChain) -> dict | None:
        """执行发送并返回结果"""
        segments = list(chain.chain)
        has_forward = any(
            isinstance(seg, (Comp.Node, Comp.Nodes)) for seg in segments
        )
        if not has_forward:
            messages = await AiocqhttpMessageEvent._parse_onebot_json(chain)
            if not messages:
                return None

            if is_group:
                return await bot.send_group_msg(group_id=session_id, message=messages)
            else:
                return await bot.send_private_msg(user_id=session_id, message=messages)

        # 合并转发消息需走 send_group_forward_msg / send_private_forward_msg，
        # 且不能与普通消息混在同一个请求里。
        result = None
        pending = []

        async def flush_pending() -> None:
            nonlocal result
            if not pending:
                return
            messages = await AiocqhttpMessageEvent._parse_onebot_json(
                MessageChain(pending)
            )
            pending.clear()
            if not messages:
                return
            if is_group:
                result = await bot.send_group_msg(
                    group_id=session_id, message=messages
                )
            else:
                result = await bot.send_private_msg(
                    user_id=session_id, message=messages
                )

        self_id = ""
        try:
            self_id = str(event.get_self_id() or "")
        except Exception:
            self_id = ""

        for seg in segments:
            if isinstance(seg, Comp.Node):
                seg = Comp.Nodes([seg])
            if isinstance(seg, Comp.Nodes):
                await flush_pending()
                payload = await seg.to_dict()
                if is_group:
                    payload["group_id"] = session_id
                else:
                    payload["user_id"] = session_id
                if self_id:
                    payload["self_id"] = self_id
                action = (
                    "send_group_forward_msg"
                    if is_group
                    else "send_private_forward_msg"
                )
                result = await bot.call_action(action, **payload)
            else:
                pending.append(seg)
        await flush_pending()
        return result

    try:
        # 第一次尝试发送
        result = await do_send(message_chain)

        message_id = result.get("message_id") if isinstance(result, dict) else None

        if message_id and delay > 0:
            # 创建后台任务延迟撤回
            asyncio.create_task(_delayed_recall(bot, message_id, delay))
            logger.debug(f"已安排消息 {message_id} 在 {delay} 秒后撤回")

    except Exception as e:
        error_str = str(e)
        is_timeout = "Timeout" in error_str or "timeout" in error_str.lower()
        temp_files = []

        # NapCat/NTQQ 的 sendMsg 超时常伴随 EventRet result:0：底层其实已经发出，
        # 只是客户端没在超时窗口内收到回执。此时重发只会产生重复消息（封面/文件被
        # 发两三次）并拖慢流程，故视为已送达、直接返回，不再压缩/纯文字重试。
        if is_timeout and '"result":0' in error_str.replace(" ", "").replace("\n", ""):
            logger.warning(
                "发送疑似超时但底层已送达 (result:0)，按已发送处理，跳过重试以避免重复"
            )
            return

        if is_timeout:
            logger.warning(f"发送超时，尝试压缩图片后重试: {e}")

            # 第一次回退：尝试压缩图片
            compressed_chain, temp_files = _get_compressed_message_chain(message_chain)
            if compressed_chain:
                try:
                    result = await do_send(compressed_chain)
                    message_id = (
                        result.get("message_id") if isinstance(result, dict) else None
                    )

                    if message_id and delay > 0:
                        asyncio.create_task(_delayed_recall(bot, message_id, delay))
                        logger.info(
                            f"压缩后发送成功，已安排消息 {message_id} 在 {delay} 秒后撤回"
                        )
                    _cleanup_temp_files(temp_files)
                    return
                except Exception as retry_e:
                    logger.warning(f"压缩后发送仍失败: {retry_e}")
                    _cleanup_temp_files(temp_files)

            # 第二次回退：只发送文字（不带图片）
            text_only_chain = _get_text_only_chain(message_chain)
            if text_only_chain:
                try:
                    result = await do_send(text_only_chain)
                    message_id = (
                        result.get("message_id") if isinstance(result, dict) else None
                    )

                    if message_id and delay > 0:
                        asyncio.create_task(_delayed_recall(bot, message_id, delay))
                    logger.info("图片发送失败，已发送纯文字信息")
                    return
                except Exception as text_e:
                    logger.warning(f"纯文字发送也失败: {text_e}")

        # 最后回退到普通发送
        logger.warning(f"send_with_recall 发送失败，回退到普通发送: {e}")
        try:
            await event.send(message_chain)
        except Exception as fallback_e:
            # 回退发送也失败，记录警告但不中断流程
            logger.warning(f"回退发送也失败，跳过此消息: {fallback_e}")


async def _delayed_recall(bot, message_id: int, delay: int) -> None:
    """
    延迟撤回消息

    Args:
        bot: CQHttp bot实例
        message_id: 消息ID
        delay: 延迟秒数
    """
    await asyncio.sleep(delay)
    try:
        await bot.call_action("delete_msg", message_id=message_id)
        logger.debug(f"已撤回消息 {message_id}")
    except Exception as e:
        # 撤回失败静默处理（消息可能已被手动删除或超时）
        logger.debug(f"撤回消息 {message_id} 失败: {e}")
