"""
排行榜定时推送测试

覆盖周期 key 计算、触发窗口、月末日期、开关/去重过滤以及目标会话登记持久化。
全部为纯同步测试，不联网、不需要事件循环。
"""

from datetime import datetime
from types import SimpleNamespace

from core.ranking_push import (
    BEIJING_TZ,
    RankingPushManager,
    compute_period_keys,
    last_day_of_month,
    pending_periods,
    period_due,
    to_beijing,
)


ALL_ENABLED = {"day": True, "week": True, "month": True}


def beijing(y, m, d, hour=20, minute=0):
    return datetime(y, m, d, hour, minute, tzinfo=BEIJING_TZ)


def make_config(**overrides):
    values = {
        "ranking_push_day_enabled": True,
        "ranking_push_week_enabled": True,
        "ranking_push_month_enabled": True,
        "ranking_push_hour": 20,
        "ranking_push_count": 10,
        "ranking_push_category": "all",
        "ranking_push_groups": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_manager(tmp_path, config=None):
    async def get_ranking(kind, page, category):
        return []

    async def send_text(umo, text):
        pass

    def format_results(results, kind, page, category):
        return "榜单内容"

    return RankingPushManager(
        config_manager=config or make_config(),
        get_ranking=get_ranking,
        send_text=send_text,
        format_results=format_results,
        state_path=tmp_path / "ranking_push_state.json",
        logger=None,
    )


class TestPeriodCalculation:
    """周期 key 与触发时机计算"""

    def test_last_day_of_month_handles_leap_year(self):
        assert last_day_of_month(2024, 2) == 29
        assert last_day_of_month(2026, 2) == 28
        assert last_day_of_month(2026, 4) == 30
        assert last_day_of_month(2026, 12) == 31

    def test_period_keys_on_normal_weekday(self):
        # 2026-12-14 是周一，本周日为 12-20
        keys = compute_period_keys(beijing(2026, 12, 14, 13, 24))
        assert keys == {
            "day": "2026-12-14",
            "week": "2026-12-20",
            "month": "2026-12",
        }

    def test_naive_datetime_treated_as_beijing(self):
        naive = datetime(2026, 12, 14, 20, 0)
        assert to_beijing(naive).hour == 20
        assert compute_period_keys(naive)["day"] == "2026-12-14"

    def test_utc_datetime_converted_to_beijing(self):
        from datetime import timezone

        # UTC 16:00 = 北京时间次日 00:00
        utc = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
        assert compute_period_keys(utc)["day"] == "2026-12-15"
        assert to_beijing(utc).hour == 0

    def test_due_only_day_on_ordinary_day(self):
        assert period_due(beijing(2026, 12, 14, 20)) == {"day": "2026-12-14"}

    def test_due_includes_week_on_sunday(self):
        # 2026-12-20 是周日
        due = period_due(beijing(2026, 12, 20, 20))
        assert due["day"] == "2026-12-20"
        assert due["week"] == "2026-12-20"
        assert "month" not in due

    def test_due_includes_month_on_month_end(self):
        due = period_due(beijing(2026, 2, 28, 20))  # 2026 非闰年
        assert due["month"] == "2026-02"
        assert "week" not in due

    def test_due_all_three_when_sunday_is_month_end(self):
        target = None
        for year in range(2024, 2031):
            for month in range(1, 13):
                last = last_day_of_month(year, month)
                candidate = beijing(year, month, last)
                if candidate.weekday() == 6:
                    target = candidate
                    break
            if target:
                break
        assert target is not None, "应能找到某月最后一天恰为周日"
        due = period_due(target)
        assert set(due) == {"day", "week", "month"}

    def test_outside_fire_window_returns_nothing(self):
        assert period_due(beijing(2026, 12, 14, 19, 59)) == {}
        assert period_due(beijing(2026, 12, 14, 20, 6)) == {}
        assert period_due(beijing(2026, 12, 14, 21, 0)) == {}

    def test_configurable_hour(self):
        assert period_due(beijing(2026, 12, 14, 9), 9) == {"day": "2026-12-14"}
        assert period_due(beijing(2026, 12, 14, 20), 9) == {}


class TestPendingPeriods:
    """开关与去重过滤"""

    def test_disabled_kinds_are_excluded(self):
        now = beijing(2026, 12, 20, 20)  # 周日，日榜+周榜到期
        pending = pending_periods(now, 20, {"day": True, "week": False, "month": True}, {})
        assert pending == {"day": "2026-12-20"}

    def test_already_fired_key_is_excluded(self):
        now = beijing(2026, 12, 14, 20)
        key = compute_period_keys(now)["day"]
        assert pending_periods(now, 20, ALL_ENABLED, {"day": key}) == {}
        assert pending_periods(now, 20, ALL_ENABLED, {"day": "2026-12-13"}) == {
            "day": key
        }

    def test_stale_other_kind_does_not_block(self):
        now = beijing(2026, 12, 14, 20)
        pending = pending_periods(
            now, 20, ALL_ENABLED, {"week": "2026-12-13", "month": "2026-11"}
        )
        assert "day" in pending


class TestRankingPushState:
    """群会话学习、目标解析与状态持久化"""

    def test_remember_group_is_idempotent_and_persisted(self, tmp_path):
        manager = make_manager(tmp_path)
        assert manager.remember_group("111", "aiocqhttp:group:111") is True
        assert manager.remember_group("111", "aiocqhttp:group:111") is False
        assert manager.remember_group("222", "aiocqhttp:group:222") is True
        assert manager.known_groups == {
            "111": "aiocqhttp:group:111",
            "222": "aiocqhttp:group:222",
        }

        reloaded = make_manager(tmp_path)
        assert reloaded.known_groups == manager.known_groups

    def test_remember_group_updates_existing_umo(self, tmp_path):
        manager = make_manager(tmp_path)
        manager.remember_group("111", "aiocqhttp:group:111")
        assert manager.remember_group("111", "qq_official:group:111") is True
        assert manager.known_groups["111"] == "qq_official:group:111"

    def test_empty_group_or_umo_not_remembered(self, tmp_path):
        manager = make_manager(tmp_path)
        assert manager.remember_group("  ", "aiocqhttp:group:111") is False
        assert manager.remember_group("111", "") is False

    def test_resolve_targets_empty_config_returns_all_known(self, tmp_path):
        manager = make_manager(tmp_path)
        manager.remember_group("111", "aiocqhttp:group:111")
        manager.remember_group("222", "aiocqhttp:group:222")
        # 配置留空 -> 全部已知群
        assert manager.resolve_targets("") == [
            "aiocqhttp:group:111",
            "aiocqhttp:group:222",
        ]

    def test_resolve_targets_filters_by_group(self, tmp_path):
        manager = make_manager(tmp_path)
        manager.remember_group("111", "aiocqhttp:group:111")
        manager.remember_group("222", "aiocqhttp:group:222")
        assert manager.resolve_targets("222, 333") == ["aiocqhttp:group:222"]

    def test_resolve_targets_reads_config_when_none(self, tmp_path):
        config = make_config(ranking_push_groups="111")
        manager = make_manager(tmp_path, config)
        manager.remember_group("111", "aiocqhttp:group:111")
        manager.remember_group("222", "aiocqhttp:group:222")
        assert manager.resolve_targets() == ["aiocqhttp:group:111"]

    def test_legacy_targets_migrated_to_known_groups(self, tmp_path):
        import json

        state_path = tmp_path / "ranking_push_state.json"
        state_path.write_text(
            json.dumps(
                {
                    "targets": ["aiocqhttp:group:999"],
                    "last_fired": {"day": "2026-12-14"},
                }
            ),
            encoding="utf-8",
        )
        manager = make_manager(tmp_path)
        assert manager.known_groups == {"999": "aiocqhttp:group:999"}
        assert manager.resolve_targets("999") == ["aiocqhttp:group:999"]

    def test_any_enabled_reflects_switches(self, tmp_path):
        assert make_manager(tmp_path, make_config()).any_enabled() is True
        off = make_config(
            ranking_push_day_enabled=False,
            ranking_push_week_enabled=False,
            ranking_push_month_enabled=False,
        )
        assert make_manager(tmp_path, off).any_enabled() is False
        one_on = make_config(
            ranking_push_day_enabled=False,
            ranking_push_week_enabled=True,
            ranking_push_month_enabled=False,
        )
        assert make_manager(tmp_path, one_on).any_enabled() is True

    def test_missing_config_keys_default_to_enabled(self, tmp_path):
        # 旧配置缺少新增字段时，默认全开，保证升级后行为可用
        assert make_manager(tmp_path, SimpleNamespace()).any_enabled() is True


class TestManualPush:
    """手动推送：不受触发窗口/开关/去重限制，走同一发送链路"""

    def test_manual_push_sends_to_given_umo_without_state(self, tmp_path):
        import asyncio

        sent = []

        async def get_ranking(kind, page, category):
            return [{"id": "1", "title": "标题"}]

        async def send_text(umo, text):
            sent.append((umo, text))

        def format_results(results, kind, page, category):
            return "榜单内容"

        manager = RankingPushManager(
            config_manager=make_config(ranking_push_day_enabled=False),  # 开关关闭也应能手动推
            get_ranking=get_ranking,
            send_text=send_text,
            format_results=format_results,
            state_path=tmp_path / "state.json",
        )
        # 故意把时间设到非触发窗口（单测不依赖真实时钟：手动入口根本不看时间）
        count = asyncio.run(manager.push_manually("day", "aiocqhttp:group:111"))
        assert count == 1
        assert len(sent) == 1
        assert sent[0][0] == "aiocqhttp:group:111"
        assert "📢 定时排行榜推送" in sent[0][1]
        # 不写去重标记，不影响定时任务
        assert manager._state["last_fired"] == {}

    def test_manual_push_invalid_kind_raises(self, tmp_path):
        import asyncio

        manager = make_manager(tmp_path)
        try:
            asyncio.run(manager.push_manually("invalid", "umo"))
        except ValueError:
            pass
        else:
            raise AssertionError("未知榜单类型应抛 ValueError")

    def test_manual_push_no_data_returns_zero(self, tmp_path):
        import asyncio

        manager = make_manager(tmp_path)  # get_ranking 返回空
        assert asyncio.run(manager.push_manually("week", "umo")) == 0
