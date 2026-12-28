"""
排行榜定时推送管理器

按北京时间在固定时刻向配置的群推送日/周/月排行榜。

目标群来自面板配置项 ranking_push_groups（逗号分隔的群号）：
- 非空：只推送给这些群（需先由插件学习到群号对应的会话标识 umo）。
- 留空：推送给插件运行期间学习到的所有群会话。

设计要点：
- 一个后台协程每 30 秒 tick 一次，命中触发窗口后用“周期 key”去重；
  key 相同不再推送，重启也不会补发过期榜单。
- 状态（已知群会话 + 各周期最后推送 key）持久化到 JSON 原子写入。
- 本模块不直接导入 astrbot / jmcomic：数据获取、消息格式化、消息发送
  均以回调形式注入，便于在无外部依赖的环境下做单元测试。
"""

from __future__ import annotations

import asyncio
import calendar
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

try:
    from zoneinfo import ZoneInfo

    BEIJING_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - 极老的 Python 或缺少 tzdata 的精简镜像
    BEIJING_TZ = timezone(timedelta(hours=8))

# 每 30 秒唤醒一次，既能及时发现窗口，也便于任务取消和配置热更新
TICK_SECONDS = 30
# 触发窗口放宽到整点后 5 分钟：同一时刻三类榜单串行发送时，
# 即使某条耗时几分钟，后续 tick 仍能补推尚未发送的类型（不会重复）。
FIRE_WINDOW_MINUTES = 5
STATE_FILENAME = "ranking_push_state.json"


# ==================== 纯函数（便于单元测试） ====================


def to_beijing(now: datetime) -> datetime:
    """把 datetime 统一到北京时间；naive 时间按北京时间处理。"""
    if now.tzinfo is None:
        return now.replace(tzinfo=BEIJING_TZ)
    return now.astimezone(BEIJING_TZ)


def last_day_of_month(year: int, month: int) -> int:
    """返回指定年月的最后一天（自动处理闰年二月）。"""
    return calendar.monthrange(year, month)[1]


def compute_period_keys(now: datetime) -> dict[str, str]:
    """计算三个周期的标识 key。

    day   = 当天日期 YYYY-MM-DD
    week  = 本周周日日期 YYYY-MM-DD（周日为周榜的归属日）
    month = 当月 YYYY-MM
    """
    d = to_beijing(now)
    week_sunday = d.date() + timedelta(days=6 - d.weekday())
    return {
        "day": d.strftime("%Y-%m-%d"),
        "week": week_sunday.isoformat(),
        "month": d.strftime("%Y-%m"),
    }


def period_due(
    now: datetime, hour: int = 20, window_minutes: int = FIRE_WINDOW_MINUTES
) -> dict[str, str]:
    """返回此刻应该推送的 {类型: key}；不在触发窗口则为空。

    日榜每天触发；周榜仅在周日触发；月榜仅在当月最后一天触发。
    """
    d = to_beijing(now)
    if d.hour != hour or d.minute >= window_minutes:
        return {}

    keys = compute_period_keys(d)
    due = {"day": keys["day"]}
    if d.weekday() == 6:  # Monday=0 ... Sunday=6
        due["week"] = keys["week"]
    if d.day == last_day_of_month(d.year, d.month):
        due["month"] = keys["month"]
    return due


def pending_periods(
    now: datetime,
    hour: int,
    enabled: dict[str, bool],
    last_fired: dict[str, str],
    window_minutes: int = FIRE_WINDOW_MINUTES,
) -> dict[str, str]:
    """在 period_due 基础上过滤掉已推送过的周期和关闭的开关。"""
    return {
        kind: key
        for kind, key in period_due(now, hour, window_minutes).items()
        if enabled.get(kind, False) and last_fired.get(kind) != key
    }


def parse_group_ids(value: Any) -> set[str]:
    """把配置里的群号（逗号分隔字符串或可迭代对象）解析为去空的集合。"""
    if not value:
        return set()
    if isinstance(value, str):
        return {part.strip() for part in value.split(",") if part.strip()}
    return {str(item).strip() for item in value if str(item).strip()}


def group_id_from_umo(umo: str) -> str | None:
    """从会话标识中解析群号，例如 aiocqhttp:group:12345 -> 12345。"""
    parts = str(umo or "").split(":")
    if len(parts) >= 3 and parts[-2] == "group":
        return parts[-1]
    return None


class RankingPushManager:
    """排行榜定时推送管理器。

    Args:
        config_manager: 配置对象，需提供 ranking_push_* 与 ranking_push_groups 属性。
        get_ranking: async (kind, page, category) -> list[dict]，获取榜单数据。
        send_text: async (umo, text) -> None，向指定会话发送文本。
        format_results: (results, kind, page, category) -> str，格式化榜单文本。
        state_path: 状态文件路径。
        logger: 可选日志器（需有 info/warning/error/debug 方法）。
        tz: 时区，默认北京时间。
    """

    def __init__(
        self,
        config_manager: Any,
        get_ranking: Callable[[str, int, str], Awaitable[list[dict]]],
        send_text: Callable[[str, str], Awaitable[None]],
        format_results: Callable[[list[dict], str, int, str], str],
        state_path: Path | str,
        logger: Any = None,
        tz: Any = BEIJING_TZ,
    ):
        self.config_manager = config_manager
        self.get_ranking = get_ranking
        self.send_text = send_text
        self.format_results = format_results
        self.state_path = Path(state_path)
        self.logger = logger
        self.tz = tz

        self._state_lock = threading.RLock()
        self._state = self._load_state()
        self._task: asyncio.Task | None = None

    # ==================== 日志与配置 ====================

    def _log(self, msg: str, level: str = "info") -> None:
        if self.logger is None:
            return
        getattr(self.logger, level, self.logger.info)(msg)

    @staticmethod
    def _cfg(config_manager: Any, name: str, default: Any) -> Any:
        return getattr(config_manager, name, default)

    def _enabled(self) -> dict[str, bool]:
        return {
            "day": bool(self._cfg(self.config_manager, "ranking_push_day_enabled", True)),
            "week": bool(
                self._cfg(self.config_manager, "ranking_push_week_enabled", True)
            ),
            "month": bool(
                self._cfg(self.config_manager, "ranking_push_month_enabled", True)
            ),
        }

    def any_enabled(self) -> bool:
        """三个开关是否至少开启一个（全关则不启动后台任务）。"""
        return any(self._enabled().values())

    # ==================== 状态持久化 ====================

    def _load_state(self) -> dict:
        try:
            if self.state_path.exists():
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    known = dict(data.get("known_groups") or {})
                    # 兼容旧版本：把命令登记的 targets(umo) 迁移为已知群会话
                    for umo in data.get("targets") or []:
                        group_id = group_id_from_umo(umo)
                        if group_id and group_id not in known:
                            known[group_id] = umo
                    return {
                        "known_groups": known,
                        "last_fired": dict(data.get("last_fired") or {}),
                    }
        except Exception as e:
            self._log(f"读取排行榜推送状态失败，使用空状态: {e}", "warning")
        return {"known_groups": {}, "last_fired": {}}

    def _save_state(self) -> None:
        """原子写入状态文件，避免写入中途崩溃留下半截 JSON。"""
        with self._state_lock:
            try:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.state_path.with_name(self.state_path.name + ".tmp")
                tmp.write_text(
                    json.dumps(self._state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                tmp.replace(self.state_path)
            except Exception as e:
                self._log(f"保存排行榜推送状态失败: {e}", "error")

    # ==================== 群会话学习与目标解析 ====================

    def remember_group(self, group_id: str, umo: str) -> bool:
        """记录群号到会话标识的映射（每次命令触发时调用）。

        返回 True 表示新增了映射，False 表示已存在或参数无效。
        """
        gid = str(group_id or "").strip()
        session = str(umo or "").strip()
        if not gid or not session:
            return False
        with self._state_lock:
            known = self._state.setdefault("known_groups", {})
            if known.get(gid) == session:
                return False
            known[gid] = session
            self._save_state()
        return True

    @property
    def known_groups(self) -> dict[str, str]:
        return dict(self._state.get("known_groups", {}))

    def resolve_targets(self, configured_groups: Any = None) -> list[str]:
        """按配置的群号解析出推送目标 umo 列表。

        configured_groups 为 None 时从 config_manager.ranking_push_groups 读取。
        留空表示推送给所有已知群。
        """
        groups = parse_group_ids(
            self._cfg(self.config_manager, "ranking_push_groups", "")
            if configured_groups is None
            else configured_groups
        )
        known = self._state.get("known_groups", {})

        if not groups:
            # 去重但保持学习顺序
            return list(dict.fromkeys(known.values()))

        targets: list[str] = []
        missing: list[str] = []
        for gid in sorted(groups):
            umo = known.get(gid)
            if umo:
                if umo not in targets:
                    targets.append(umo)
            else:
                missing.append(gid)
        if missing:
            self._log(
                "以下群号尚未被插件学习到，本次跳过: " + ", ".join(missing), "warning"
            )
        return targets

    # ==================== 后台调度 ====================

    def start(self) -> asyncio.Task | None:
        """启动后台任务；无运行中的事件循环时返回 None。"""
        if self._task is not None and not self._task.done():
            return self._task
        try:
            self._task = asyncio.create_task(self.run())
        except RuntimeError:
            self._log("无法启动排行榜推送后台任务：当前没有运行中的事件循环", "warning")
            return None
        return self._task

    def stop(self) -> asyncio.Task | None:
        """请求取消后台任务，返回该任务供调用方 await。"""
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        return task

    async def run(self) -> None:
        """后台主循环。"""
        await asyncio.sleep(15)  # 启动缓冲，避免与插件初始化争抢
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._log(f"排行榜定时推送检查出错: {e}", "error")
            await asyncio.sleep(TICK_SECONDS)

    async def _tick(self) -> None:
        """单次检查：算出待推送周期并逐个推送。"""
        hour = self._cfg(self.config_manager, "ranking_push_hour", 20)
        try:
            hour = int(hour)
        except (TypeError, ValueError):
            hour = 20

        pending = pending_periods(
            datetime.now(self.tz),
            hour,
            self._enabled(),
            self._state.get("last_fired", {}),
        )
        if not pending:
            return

        target_list = self.resolve_targets()
        # 没有目标时不写入 last_fired：这样后来学习/配置了目标仍可在窗口内收到
        if not target_list:
            return

        for kind, key in pending.items():
            # 先落盘去重标记，避免同一周期被 30s 后的下一次 tick 重复推送
            self._state.setdefault("last_fired", {})[kind] = key
            self._save_state()
            try:
                await self._push_once(kind, target_list)
                self._log(f"已推送 {kind} 排行榜 ({key}) 至 {len(target_list)} 个群")
            except Exception as e:
                self._log(f"推送 {kind} 排行榜失败: {e}", "error")

    async def push_manually(self, kind: str, umo: str) -> int:
        """手动推送一次指定榜单到给定会话（用于测试，无需等到触发窗口）。

        与定时推送走完全相同的取数/截断/格式化/发送链路（_push_once），
        但绕开时间窗口与去重判断，且不写 last_fired：手动测试不影响
        真正的定时推送计划。

        Returns:
            成功发送的会话数（0 表示无数据或发送失败）。
        """
        if kind not in ("day", "week", "month"):
            raise ValueError(f"未知榜单类型: {kind}")
        return await self._push_once(kind, [umo])

    async def _push_once(self, kind: str, target_list: list[str]) -> int:
        """获取榜单、格式化并逐个群发送，返回成功发送的目标数。"""
        category = str(
            self._cfg(self.config_manager, "ranking_push_category", "all") or "all"
        )
        try:
            count = max(1, int(self._cfg(self.config_manager, "ranking_push_count", 10)))
        except (TypeError, ValueError):
            count = 10

        results = await self.get_ranking(kind, 1, category)
        results = list(results or [])[:count]
        if not results:
            self._log(f"{kind} 排行榜暂无数据，跳过推送", "debug")
            return 0

        text = self.format_results(results, kind, 1, category)
        text = f"📢 定时排行榜推送\n{text}"

        sent = 0
        for index, umo in enumerate(target_list):
            if index:
                await asyncio.sleep(2)  # 目标间限速，降低风控风险
            try:
                await self.send_text(umo, text)
                sent += 1
            except Exception as e:
                # 单个群失败不影响其他目标
                self._log(f"推送排行榜到 {umo} 失败: {e}", "warning")
        return sent
