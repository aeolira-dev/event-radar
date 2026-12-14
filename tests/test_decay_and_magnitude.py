"""Offline unit tests for holiday-aware trading calendar, continuous decay, priced-in digestion & magnitude."""

from __future__ import annotations

import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

from event_radar.magnitude import assess_event_magnitude
from event_radar.models import UTC_PLUS_8, L1Fact, RawFeedItem
from event_radar.sentiment import compute_market_sentiment
from event_radar.sessions import (
    compute_priced_in_factor,
    count_completed_closes,
    effective_info_timestamp,
    elapsed_trading_sessions,
    is_trading_day,
    next_trading_day,
    prev_trading_day,
    recommended_lookback_calendar_days,
)


def _mk_pair(
    idx: int,
    *,
    title: str,
    summary: str,
    captured_at: str,
    published_at: str | None = None,
    event_type: str = "earnings_surprise",
    polarity: str = "positive",
    sector: str = "电子",
    key_numbers: list[str] | None = None,
    confirm: str = "official",
    scope: str = "industry",
) -> tuple:
    ev = RawFeedItem(
        source="cninfo:announcements" if confirm == "official" else "flash:cls",
        url=f"https://example.com/decay/{idx}",
        title=title,
        snippet=summary,
        published_at=published_at or captured_at,
    ).to_l0_event(captured_at=captured_at)
    fact = L1Fact(
        event_id=ev.event_id,
        extracted_at=captured_at,
        model_version="deepseek-flash",
        schema_version="l1.v2",
        is_noise=False,
        event_type=event_type,
        is_unexpected=True,
        origin_market="A_share",
        entities=["测试龙头"],
        a_share_link_level="core_supply_chain",
        linked_targets=[sector],
        key_numbers=key_numbers or [],
        fact_summary=summary,
        sectors=[sector],
        tags=["测试"],
        fact_polarity=polarity,
        confirmation_level=confirm,
        impact_scope=scope,
    )
    return ev, fact


class TestTradingCalendarAndContinuousDecay(unittest.TestCase):
    def test_holiday_calendar_freezes_decay_during_spring_festival_and_national_day(self) -> None:
        # 2026 China National Day: Oct 1,2,5,6,7 are weekday holidays
        self.assertFalse(is_trading_day(date(2026, 10, 1), market="A_share"))
        self.assertFalse(is_trading_day(date(2026, 10, 7), market="A_share"))
        self.assertTrue(is_trading_day(date(2026, 9, 30), market="A_share"))
        self.assertTrue(is_trading_day(date(2026, 10, 8), market="A_share"))
        self.assertEqual(next_trading_day(date(2026, 9, 30), market="A_share"), date(2026, 10, 8))
        self.assertEqual(prev_trading_day(date(2026, 10, 8), market="A_share"), date(2026, 9, 30))

        # Event posted after close on Sep 30 -> still 0.0 elapsed on Oct 8 pre-open (8-day holiday completely frozen!)
        sep30_post = datetime(2026, 9, 30, 16, 0, 0, tzinfo=UTC_PLUS_8)
        oct08_pre = datetime(2026, 10, 8, 9, 20, 0, tzinfo=UTC_PLUS_8)
        self.assertEqual(count_completed_closes(sep30_post, oct08_pre, market="A_share"), 0)
        self.assertEqual(elapsed_trading_sessions(sep30_post, oct08_pre, market="A_share"), 0.0)

        # US Thanksgiving 2026-11-26 is a Thursday holiday -> frozen on US clock
        et = ZoneInfo("America/New_York")
        self.assertFalse(is_trading_day(date(2026, 11, 26), market="US"))
        wed_post = datetime(2026, 11, 25, 17, 0, 0, tzinfo=et)
        fri_pre = datetime(2026, 11, 27, 9, 15, 0, tzinfo=et)
        self.assertEqual(count_completed_closes(wed_post, fri_pre, market="US"), 0)
        self.assertEqual(elapsed_trading_sessions(wed_post, fri_pre, market="US"), 0.0)

    def test_continuous_clock_eliminates_close_cliff_and_is_strictly_additive(self) -> None:
        # 1. Pre-open -> close equals EXACTLY 1.000 trading session
        pre = datetime(2026, 12, 9, 8, 30, 0, tzinfo=UTC_PLUS_8)
        open_pulse = datetime(2026, 12, 9, 9, 30, 0, tzinfo=UTC_PLUS_8)
        lunch_start = datetime(2026, 12, 9, 11, 30, 0, tzinfo=UTC_PLUS_8)
        lunch_end = datetime(2026, 12, 9, 13, 0, 0, tzinfo=UTC_PLUS_8)
        close_dt = datetime(2026, 12, 9, 15, 0, 0, tzinfo=UTC_PLUS_8)
        eve_dt = datetime(2026, 12, 9, 21, 0, 0, tzinfo=UTC_PLUS_8)

        self.assertAlmostEqual(elapsed_trading_sessions(pre, open_pulse), 0.25, places=6)
        self.assertAlmostEqual(elapsed_trading_sessions(pre, lunch_start), 0.625, places=6)
        self.assertAlmostEqual(elapsed_trading_sessions(pre, lunch_end), 0.625, places=6)  # lunch freeze
        self.assertAlmostEqual(elapsed_trading_sessions(pre, close_dt), 1.000, places=6)
        self.assertAlmostEqual(elapsed_trading_sessions(pre, eve_dt), 1.000, places=6)  # evening freeze

        # 2. Strict additivity across arbitrary split point
        mid = datetime(2026, 12, 9, 10, 45, 0, tzinfo=UTC_PLUS_8)
        next_close = datetime(2026, 12, 10, 15, 0, 0, tzinfo=UTC_PLUS_8)
        whole = elapsed_trading_sessions(pre, next_close)
        parts = elapsed_trading_sessions(pre, mid) + elapsed_trading_sessions(mid, next_close)
        self.assertAlmostEqual(whole, 2.0, places=6)
        self.assertAlmostEqual(whole, parts, places=6)

        # 3. Eliminate 14:55 -> 15:01 cliff: 5 minutes before close barely decays!
        late = datetime(2026, 12, 9, 14, 55, 0, tzinfo=UTC_PLUS_8)
        after_close = datetime(2026, 12, 9, 15, 1, 0, tzinfo=UTC_PLUS_8)
        tau = elapsed_trading_sessions(late, after_close)
        self.assertLess(tau, 0.02)
        self.assertGreater(tau, 0.01)

    def test_dual_anchor_info_timestamp_and_auto_lookback(self) -> None:
        ev_late = RawFeedItem(
            source="rss:tech",
            url="https://example.com/late",
            title="Delayed crawl article",
            snippet="Published yesterday, crawled today",
            published_at="2026-12-09T08:00:00+08:00",
        ).to_l0_event(captured_at="2026-12-10T10:00:00+08:00")
        self.assertEqual(effective_info_timestamp(ev_late).isoformat(), "2026-12-09T08:00:00+08:00")

        # CNINFO evening filing dated next day (negative lag) clamps to captured_at
        ev_cninfo = RawFeedItem(
            source="cninfo:announcements",
            url="https://example.com/cninfo",
            title="盘后公告",
            snippet="次日日期公告",
            published_at="2026-12-11T00:00:00+08:00",
        ).to_l0_event(captured_at="2026-12-10T18:30:00+08:00")
        self.assertEqual(effective_info_timestamp(ev_cninfo).isoformat(), "2026-12-10T18:30:00+08:00")

        # Slow gamma=0.75 needs >7 calendar days to reach 0.10 smoothly
        self.assertGreater(recommended_lookback_calendar_days(0.75, 0.10), 12)

    def test_priced_in_factor_discounts_already_rallied_target_pit_safely(self) -> None:
        bars = [
            {"d": "2026-12-08", "o": 1.00, "h": 1.01, "l": 0.99, "c": 1.00},
            {"d": "2026-12-09", "o": 1.04, "h": 1.07, "l": 1.03, "c": 1.06},  # +6% rally already priced in
            {"d": "2026-12-10", "o": 1.06, "h": 1.12, "l": 1.05, "c": 1.11},  # future bar relative to 12-09
        ]
        # As of 12-09 after close: +6% positive move exceeds 1.5% threshold -> discounted!
        pi_bull = compute_priced_in_factor(
            "positive",
            date(2026, 12, 9),
            datetime(2026, 12, 9, 20, 0, 0, tzinfo=UTC_PLUS_8),
            bars,
        )
        self.assertLess(pi_bull, 0.60)
        self.assertGreaterEqual(pi_bull, 0.35)

        # Negative event while ETF rallied +6% -> NOT priced in -> stays 1.0!
        pi_bear = compute_priced_in_factor(
            "negative",
            date(2026, 12, 9),
            datetime(2026, 12, 9, 20, 0, 0, tzinfo=UTC_PLUS_8),
            bars,
        )
        self.assertEqual(pi_bear, 1.0)

        # PIT guard: as of 12-09 09:20 pre-open, 12-09 close bar MUST NOT be peeked!
        pi_pre = compute_priced_in_factor(
            "positive",
            date(2026, 12, 9),
            datetime(2026, 12, 9, 9, 20, 0, tzinfo=UTC_PLUS_8),
            bars,
        )
        self.assertEqual(pi_pre, 1.0)

    def test_magnitude_parser_differentiates_blockbuster_vs_minor(self) -> None:
        _, f_big = _mk_pair(
            1,
            title="某龙头业绩预告：净利润同比预增280%~320%",
            summary="公司预计全年净利润同比增长280%至320%",
            captured_at="2026-12-10T08:00:00+08:00",
            event_type="earnings_surprise",
            key_numbers=["预增280%", "320%"],
        )
        _, f_small = _mk_pair(
            2,
            title="某公司披露业绩快报：净利润同比增长4.2%",
            summary="公司全年净利润同比微增4.2%",
            captured_at="2026-12-10T08:00:00+08:00",
            event_type="earnings_surprise",
            key_numbers=["同比增长4.2%"],
        )
        _, f_order = _mk_pair(
            3,
            title="某公司签署35亿元算力服务器大单，占营收38%",
            summary="公司签署35亿元重大采购合同，占上年度营收38%",
            captured_at="2026-12-10T08:00:00+08:00",
            event_type="major_order",
            key_numbers=["35亿元", "38%"],
        )
        m_big = assess_event_magnitude(f_big, title="净利润预增280%")
        m_small = assess_event_magnitude(f_small, title="净利润同比增长4.2%")
        m_order = assess_event_magnitude(f_order, title="签署35亿元大单，占营收38%")

        self.assertEqual(m_big.tier, "blockbuster")
        self.assertEqual(m_small.tier, "minor")
        self.assertEqual(m_order.tier, "blockbuster")
        self.assertGreater(m_big.multiplier, m_small.multiplier)

    def test_sentiment_multi_horizon_and_cross_sectional_standardization(self) -> None:
        # Sector A: fresh blockbuster bullish earnings; Sector B: 2-day-old policy; Sector C: fresh bearish risk
        p_a = _mk_pair(
            10,
            title="电子龙头业绩预增260%",
            summary="半导体设备龙头全年净利润同比预增260%",
            captured_at="2026-12-11T16:30:00+08:00",
            event_type="earnings_surprise",
            polarity="positive",
            sector="电子",
            key_numbers=["预增260%"],
        )
        p_b = _mk_pair(
            11,
            title="工信部官宣能源装备三年升级政策",
            summary="工信部发布电网储能专项扶持政策，补贴规模800亿元",
            captured_at="2026-12-09T08:30:00+08:00",
            event_type="policy_macro",
            polarity="positive",
            sector="电力设备",
            key_numbers=["800亿元"],
        )
        p_c = _mk_pair(
            12,
            title="某药企核心产品临床受挫并遭立案调查",
            summary="医药公司核心管线失败且因信披问题遭证监会立案调查",
            captured_at="2026-12-11T17:00:00+08:00",
            event_type="risk_negative",
            polarity="negative",
            sector="医药生物",
        )
        snap = compute_market_sentiment([p_a, p_b, p_c], date_str="2026-12-11", window="rolling")
        by_s = {r.sector: r for r in snap.sectors}

        # 2-day-old policy in 电力设备 should have slow_index > fast_index (fast decayed much faster!)
        self.assertGreater(by_s["电力设备"].slow_index, by_s["电力设备"].fast_index)
        # Cross-sectional Z-score & rank: 电子 > 电力设备 > 医药生物
        self.assertGreater(by_s["电子"].cs_zscore, by_s["医药生物"].cs_zscore)
        self.assertGreater(by_s["电子"].cs_rank_pct, by_s["医药生物"].cs_rank_pct)
        self.assertEqual(by_s["电子"].events[0].magnitude_tier, "blockbuster")


if __name__ == "__main__":
    unittest.main()
