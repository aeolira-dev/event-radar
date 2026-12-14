"""Offline unit tests for calibrated sentiment anti-saturation, story clustering, and supply-chain accuracy."""

from __future__ import annotations

import unittest

from event_radar.models import L1Fact, RawFeedItem
from event_radar.sentiment import compute_market_sentiment, dedupe_story_pairs
from event_radar.supply_chain import analyze_supply_chain_context


def _make_pair(
    idx: int,
    source: str,
    title: str,
    summary: str,
    *,
    event_type: str = "risk_negative",
    polarity: str = "negative",
    sector: str = "汽车",
    entities: list[str] | None = None,
    linked_targets: list[str] | None = None,
    captured_at: str = "2026-12-12T10:00:00+08:00",
    impact_scope: str = "industry",
) -> tuple:
    ev = RawFeedItem(
        source=source,
        url=f"https://example.com/item/{idx}",
        title=title,
        snippet=summary,
        published_at=captured_at,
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
        entities=entities or ["测试企业"],
        a_share_link_level="core_supply_chain",
        linked_targets=linked_targets or [sector],
        key_numbers=[],
        fact_summary=summary,
        sectors=[sector],
        tags=["测试催化"],
        fact_polarity=polarity,
        confirmation_level="media_reported",
        impact_scope=impact_scope,
    )
    return ev, fact


class TestSentimentCalibrationAndSupplyChain(unittest.TestCase):
    def test_dynamic_balance_scale_prevents_100_saturation(self) -> None:
        # 14 distinct bearish automotive topics + 3 distinct bullish topics should NOT saturate to -100.0
        bear_topics = [
            ("欧盟反补贴终裁关税落地", "欧盟宣布对进口新能源整车加征反补贴关税"),
            ("经销商库存预警指数攀升", "全国乘用车渠道库存系数创近两年新高"),
            ("北美卡车零部件工厂罢工", "海外核心变速箱装配厂工人停工影响交付"),
            ("某合资车企启动大规模召回", "因制动软件隐患召回超过十五万辆乘用车"),
            ("车规级功率芯片交期拉长", "功率半导体封装产能紧张拖累部分车型排产"),
            ("欧洲电动车购车补贴提前退坡", "德法多国下调纯电乘用车财政购置补贴"),
            ("碳酸锂与电解液价格波动加剧", "上游动力电池原材料报价震荡影响整车毛利"),
            ("汽车消费信贷违约率小幅抬头", "金融机构收紧部分低首付汽车按揭审批"),
            ("海运滚装船运力紧缺运费飙升", "中国整车出海航线滚装船租金同比大涨"),
            ("新能源车险赔付率持续走高", "多家财险公司上调新能源商用车续保费率"),
            ("国内传统燃油车终端价格战升级", "主流合资品牌多款燃油主力车型降价促销"),
            ("墨西哥汽车原产地规则审查趋严", "北美贸易协定零部件本地化比例门槛提高"),
            ("某造车新势力暂停新工厂建设", "因现金流承压推迟华中基地二期扩产计划"),
            ("冬季极寒天气引发续航投诉增多", "北方多地低温环境下纯电车型投诉量上升"),
        ]
        pairs = []
        for i, (title, summ) in enumerate(bear_topics):
            pairs.append(
                _make_pair(
                    i,
                    f"flash:src{i}",
                    title,
                    summ,
                    event_type="industry_supply",
                    polarity="negative",
                    sector="汽车",
                    entities=[f"车企样本{i}"],
                    captured_at=f"2026-12-12T{9 + (i % 6):02d}:{(i * 3) % 60:02d}:00+08:00",
                )
            )
        bull_topics = [
            ("高阶城市NOA智驾渗透率突破三成", "国内头部自主品牌智驾选装率显著提升"),
            ("全固态电池中试线顺利贯通", "新一代高能量密度电池样品通过装车验证"),
            ("东南亚右舵电动SUV月销创新高", "自主品牌在泰国与印尼市场交付量大幅攀升"),
        ]
        for j, (title, summ) in enumerate(bull_topics):
            pairs.append(
                _make_pair(
                    100 + j,
                    f"flash:bull{j}",
                    title,
                    summ,
                    event_type="major_order",
                    polarity="positive",
                    sector="汽车",
                    entities=[f"智驾厂{j}"],
                    captured_at=f"2026-12-12T14:{j * 10:02d}:00+08:00",
                )
            )

        snap = compute_market_sentiment(pairs, date_str="2026-12-12", window="rolling")
        auto_row = next(r for r in snap.sectors if r.sector == "汽车")
        # Must remain clearly negative, yet strictly off the -95/-100 saturation wall
        self.assertLess(auto_row.sentiment_index, -15.0)
        self.assertGreater(auto_row.sentiment_index, -90.0)
        self.assertGreater(snap.market_sentiment_index, -90.0)

    def test_same_story_entity_clustering_collapses_multi_source_reports(self) -> None:
        # 5 different outlets covering the same CSRC investigation on the exact same company & stock code
        headlines = [
            ("cninfo:announcements", "ST大唐公告：因涉嫌信披违法违规遭证监会立案调查", "ST大唐因信披违规遭证监会立案调查"),
            ("flash:cls", "财联社电：ST大唐收到证监会立案告知书，涉及历史财务信披", "ST大唐收到证监会立案告知书"),
            ("flash:eastmoney", "突发！ST大唐被证监会正式立案，公司称经营正常", "ST大唐遭证监会正式立案调查"),
            ("flash:wallstreetcn", "ST大唐晚间公告：证监会决定对公司涉嫌信披违规立案", "ST大唐公告证监会立案"),
            ("flash:sina", "新浪快讯：600198.SH ST大唐因涉嫌信息披露违法被立案", "ST大唐(600198.SH)被证监会立案"),
        ]
        pairs = [
            _make_pair(
                idx,
                src,
                title,
                summ,
                event_type="risk_negative",
                polarity="negative",
                sector="通信",
                entities=["ST大唐"],
                linked_targets=["600198.SH", "通信"],
                captured_at=f"2026-12-12T18:{idx * 5:02d}:00+08:00",
                impact_scope="company",
            )
            for idx, (src, title, summ) in enumerate(headlines)
        ]

        clustered = dedupe_story_pairs(pairs)
        self.assertEqual(len(clustered), 1)
        lead_ev, _lead_fact, count = clustered[0]
        self.assertEqual(count, 5)
        # Tier-1 official source (cninfo) must win as cluster lead
        self.assertEqual(lead_ev.source, "cninfo:announcements")

    def test_supply_chain_deepseek_split_and_coherent_false_positive_fix(self) -> None:
        # 1. DeepSeek routes to dedicated domestic_ai_labs (not US hyperscalers_labs)
        ds_ctx = analyze_supply_chain_context(
            "DeepSeek 发布新一代开源推理大模型，推理成本大幅下降",
            is_unexpected=True,
            event_type="product_launch",
        )
        self.assertIsNotNone(ds_ctx.primary_entity)
        assert ds_ctx.primary_entity is not None
        self.assertEqual(ds_ctx.primary_entity.id, "domestic_ai_labs")

        # 2. Robotics startup mentioning generic '光模块' must NOT mis-tag coherent_lumentum
        robo_ctx = analyze_supply_chain_context(
            "戴盟机器人完成亿元级天使轮融资，自研触觉传感器与微型光模块加速量产",
            is_unexpected=True,
            event_type="capital_action",
        )
        matched_ids = {e.id for e in robo_ctx.matched_entities}
        self.assertNotIn("coherent_lumentum", matched_ids)

        # 3. Genuine Coherent / Lumentum news still matches accurately via fast-path
        coh_ctx = analyze_supply_chain_context(
            "Coherent ramps 800G and 1.6T optical transceiver shipments for AI data centers",
            is_unexpected=True,
            event_type="industry_supply",
        )
        self.assertIn("coherent_lumentum", {e.id for e in coh_ctx.matched_entities})

    def test_non_financial_noise_geo_collision_it_recovery_and_overlap_dedup(self) -> None:
        from event_radar.dual_market import _match_us_keyword
        from event_radar.provenance import (
            is_non_financial_local_incident,
            is_routine_it_patch_or_recovery,
        )

        # 1. Battlefield dispatches, routine weather/earthquake alerts, and frontier-bank takeovers are filtered
        self.assertTrue(
            is_non_financial_local_incident("俄罗斯国防部通报，俄军使用无人机打击乌克兰交通、能源设施并拦截摧毁892架乌军无人机")
        )
        self.assertTrue(
            is_non_financial_local_incident("中央气象台12月14日06时发布冰冻黄色预警，局地冻雨量6毫米以上")
        )
        self.assertTrue(
            is_non_financial_local_incident("甘肃白银市会宁县发生5.8级地震，甘肃财政预拨2000万元用于抗震应急救灾")
        )
        self.assertTrue(
            is_non_financial_local_incident("肯尼亚央行指定KDIC为非洲银行公司接管人，期限12个月")
        )
        # Major central banks & genuine market shocks MUST NOT be filtered
        self.assertFalse(is_non_financial_local_incident("高盛将英国央行加息预期提前至2026年12月，预计加息25个基点"))
        self.assertFalse(is_non_financial_local_incident("鸿海精密公告部分信息系统遭暗网组织网络攻击，影响A股供应链"))

        # 2. Routine CVE patch advisories & outage recovery updates are flagged for damping
        self.assertTrue(is_routine_it_patch_or_recovery("微软称Azure存储问题恢复推进，超99.99%受影响虚拟机已恢复正常"))
        self.assertTrue(is_routine_it_patch_or_recovery("国家互联网应急中心提醒Microsoft .NET Framework存在远程代码执行漏洞"))
        self.assertFalse(is_routine_it_patch_or_recovery("英伟达转向海外GPU只租不卖模式，预计下财年营收减少约246亿美元"))

        # 3. Geographic & word-boundary collision guards in US sector matching
        quake_txt = "甘肃白银市会宁县发生5.8级地震"
        self.assertFalse(_match_us_keyword(quake_txt, quake_txt.lower(), "白银"))
        self.assertTrue(_match_us_keyword("COMEX现货白银大涨3%", "comex现货白银大涨3%", "白银"))
        self.assertFalse(_match_us_keyword("Global tech sector second quarter", "global tech sector second quarter", "sec"))
        self.assertTrue(_match_us_keyword("SEC approves spot ETF rule", "sec approves spot etf rule", "sec"))
        diplo_txt = "外交部回应美国限制汽车法案称该保护主义措施损害美国消费者利益"
        self.assertFalse(_match_us_keyword(diplo_txt, diplo_txt.lower(), "美国消费"))
        self.assertTrue(_match_us_keyword("美国消费零售销售超预期回暖", "美国消费零售销售超预期回暖", "美国消费"))

        # 4. Short-vs-long rephrased coverage of the exact same trade bill collapses via selective shingle overlap
        rephrased = [
            _make_pair(
                201,
                "flash:cls",
                "商务部反对美国限制中国网联汽车进口",
                "商务部表示反对美国众议院限制中国网联汽车进口法案措施",
                event_type="policy_macro",
                polarity="negative",
                sector="汽车",
                entities=["商务部"],
                captured_at="2026-12-12T18:00:00+08:00",
            ),
            _make_pair(
                202,
                "flash:eastmoney",
                "中国机电商会声明反对美国众议院通过网联汽车安全法案",
                "中国机电商会声明反对美国众议院通过2026年网联汽车安全法案，禁止中国网联汽车进口",
                event_type="policy_macro",
                polarity="negative",
                sector="汽车",
                entities=["中国机电商会"],
                captured_at="2026-12-12T20:00:00+08:00",
            ),
        ]
        clustered = dedupe_story_pairs(rephrased)
        self.assertEqual(len(clustered), 1)
        self.assertEqual(clustered[0][2], 2)

    def test_sparkline_excess_and_position_meta(self) -> None:
        from event_radar.path_tracker import build_sparkline_with_meta

        dates = [f"2026-11-{d:02d}" for d in range(1, 21)]
        price_history = {
            "CSI300": [{"d": d, "c": 4000.0 + i * 20.0} for i, d in enumerate(dates)],  # +9.5%
            "ETF_159997.SZ": [{"d": d, "c": 1.00 + i * 0.015} for i, d in enumerate(dates)],  # +28.5%
            "US_SPY": [{"d": d, "c": 500.0 + i * 2.0} for i, d in enumerate(dates)],  # +7.6%
            "US_SMH": [{"d": d, "c": 240.0 - i * 1.0} for i, d in enumerate(dates)],  # -7.92%
            "BRENT": [{"d": d, "c": 70.0 + (i % 5)} for i, d in enumerate(dates)],
        }

        cn_bars, cn_meta = build_sparkline_with_meta(price_history, etf_symbol="159997.SZ")
        self.assertEqual(len(cn_bars), 20)
        self.assertEqual(cn_meta["bench_key"], "CSI300")
        self.assertEqual(cn_meta["bench_label"], "沪深300")
        self.assertGreater(cn_meta["excess_pct"], 15.0)
        self.assertEqual(cn_meta["pos_pct"], 100.0)
        self.assertEqual(cn_meta["pos_label"], "高位区间")
        self.assertEqual(len(cn_meta["rel_series"]), 20)
        self.assertEqual(cn_meta["rel_series"][0], 100.0)
        self.assertGreater(cn_meta["rel_series"][-1], 110.0)

        us_bars, us_meta = build_sparkline_with_meta(price_history, quote_key="US_SMH")
        self.assertEqual(len(us_bars), 20)
        self.assertEqual(us_meta["bench_key"], "US_SPY")
        self.assertEqual(us_meta["bench_label"], "标普500")
        self.assertLess(us_meta["excess_pct"], -10.0)
        self.assertEqual(us_meta["pos_pct"], 0.0)
        self.assertEqual(us_meta["pos_label"], "低位区间")

        # Pure commodities & benchmarks themselves must not invent a forced equity benchmark
        _, brent_meta = build_sparkline_with_meta(price_history, quote_key="BRENT")
        self.assertNotIn("bench_key", brent_meta)
        _, csi_meta = build_sparkline_with_meta(price_history, quote_key="CSI300")
        self.assertNotIn("bench_key", csi_meta)

    def test_sector_heat_baselines_and_dashboard_sparks(self) -> None:
        from event_radar.briefing import build_sector_cloud_data
        from event_radar.dashboard import _build_dashboard_sector_sparks
        from event_radar.sentiment import compute_sector_heat_baselines

        pairs = []
        idx = 1
        # 5 prior days: 电子 is chronically noisy (6/day), 农林牧渔 is quiet (0/day), 煤炭 has 0/day
        for day_num in range(9, 14):
            d_str = f"2026-12-{day_num:02d}T10:00:00+08:00"
            for _ in range(6):
                pairs.append(
                    _make_pair(
                        idx,
                        "flash:cls",
                        f"半导体芯片动态{idx}",
                        f"电子芯片行业景气度跟踪报告{idx}",
                        event_type="industry_supply",
                        polarity="positive",
                        sector="电子",
                        captured_at=d_str,
                    )
                )
                idx += 1

        # Target day 2026-12-14:
        # - 电子 gets its usual 6 headlines -> normal (~1.0x, NOT falsely flagged!)
        for _ in range(6):
            pairs.append(
                _make_pair(
                    idx,
                    "flash:cls",
                    f"电子日常动态{idx}",
                    f"电子半导体当日常规行业动态{idx}",
                    event_type="industry_supply",
                    polarity="positive",
                    sector="电子",
                    captured_at="2026-12-14T10:30:00+08:00",
                )
            )
            idx += 1
        # - Quiet 农林牧渔 suddenly gets 4 official unexpected catalysts -> surge/burst!
        for _ in range(4):
            pairs.append(
                _make_pair(
                    idx,
                    "official:gov",
                    f"农业农村部重磅猪周期收储政策{idx}",
                    f"官方发布生猪产能调控与收储新政{idx}",
                    event_type="policy_macro",
                    polarity="positive",
                    sector="农林牧渔",
                    captured_at="2026-12-14T11:00:00+08:00",
                )
            )
            idx += 1
        # - Quiet 煤炭 gets just 1 routine headline -> shrinkage prevents false alarm
        pairs.append(
            _make_pair(
                idx,
                "flash:cls",
                "煤炭港口常规库存播报",
                "港口动力煤库存小幅变动",
                event_type="industry_supply",
                polarity="neutral",
                sector="煤炭",
                captured_at="2026-12-14T11:20:00+08:00",
            )
        )

        # Cold-start guard (< 3 prior days)
        cold = compute_sector_heat_baselines(pairs, target_date="2026-12-11")
        self.assertEqual(cold["cn"], {})

        # Normal run with 5 prior days
        base = compute_sector_heat_baselines(pairs, target_date="2026-12-14")
        self.assertEqual(base["prior_days"], 5)
        self.assertIn(base["cn"]["农林牧渔"]["status"], ("burst", "surge"))
        self.assertGreaterEqual(base["cn"]["农林牧渔"]["ratio"], 2.0)
        self.assertEqual(base["cn"]["电子"]["status"], "normal")
        self.assertEqual(base["cn"]["煤炭"]["status"], "normal")

        # Cloud builder forwards burst fields & dashboard spark builder populates bars + PIT dots
        dummy_dm = {
            "cn_market": {
                "groups": [
                    {
                        "name": "消费",
                        "sectors": [
                            {
                                "sector": "农林牧渔",
                                "total_count": 4,
                                "net_score": 40.0,
                                "sentiment_index": 55.0,
                                "events": [],
                            }
                        ],
                    }
                ]
            },
            "us_market": {"sectors": []},
        }
        cloud = build_sector_cloud_data(dummy_dm, heat_baselines=base)
        agri_item = cloud["cn"][0]
        self.assertGreaterEqual(agri_item["burst"], 2.0)
        self.assertIn(agri_item["b_st"], ("burst", "surge"))

        from event_radar.config import SectorMap

        dates = [f"2026-12-{d:02d}" for d in range(1, 15)]
        ph = {
            "CSI300": [{"d": d, "c": 4000.0 + i * 5.0} for i, d in enumerate(dates)],
            "ETF_159997.SZ": [{"d": d, "c": 1.10 + i * 0.01} for i, d in enumerate(dates)],
        }
        sparks = _build_dashboard_sector_sparks(pairs, ph, SectorMap.load())
        self.assertIn("电子", sparks)
        self.assertEqual(len(sparks["电子"]["bars"]), 14)
        self.assertEqual(sparks["电子"]["meta"]["bench_key"], "CSI300")
        self.assertGreaterEqual(len(sparks["电子"]["dots"]), 5)


if __name__ == "__main__":
    unittest.main()
