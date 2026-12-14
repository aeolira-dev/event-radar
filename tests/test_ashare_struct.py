"""Offline unit tests for A-share primary crawlers (SSE + Eastmoney) and Tushare structured adapters."""

from __future__ import annotations

import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from event_radar.models import now_utc8
from event_radar.sources.base import SourceConfig
from event_radar.sources.eastmoney_data import (
    EastmoneyBlockTradeAdapter,
    EastmoneyBuybackAdapter,
    EastmoneyEarningsAdapter,
    EastmoneyHolderTradeAdapter,
    EastmoneyMarginAdapter,
    EastmoneyNorthboundAdapter,
    EastmoneySurveyAdapter,
    EastmoneyTopListAdapter,
    EastmoneyUnlockAdapter,
)
from event_radar.sources.sse_data import SseBlockTradeAdapter, SseEtfShareAdapter
from event_radar.sources.tushare_struct import (
    TushareCapitalBackfillAdapter,
    TushareConsensusAdapter,
    TushareEtfFlowAdapter,
    TushareSectorFlowAdapter,
    TushareSentimentAdapter,
)


def _d(offset: int = 0) -> str:
    return (now_utc8().date() + timedelta(days=offset)).strftime("%Y-%m-%d")


def _d_compact(offset: int = 0) -> str:
    return (now_utc8().date() + timedelta(days=offset)).strftime("%Y%m%d")


def _json_bytes(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _ts_resp(fields: list[str], items: list[list[object]]) -> bytes:
    return _json_bytes({"code": 0, "data": {"fields": fields, "items": items}})


class TestAshareStructuredAdapters(unittest.TestCase):
    def test_sse_block_trade_and_etf_share(self) -> None:
        today = _d(0)
        prev = _d(-1)

        def fake_sse_block(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": [
                        {
                            "stockid": "600519",
                            "abbrname": "贵州茅台",
                            "tradedate": today,
                            "tradeprice": "1500.00",
                            "tradeamount": "60000.00",  # 6.0亿元 >= huge_amount_yuan (5亿)
                            "tradeqty": "40.00",
                            "branchbuy": "机构专用",
                            "branchsell": "某券商营业部",
                        }
                    ]
                }
            )

        items = SseBlockTradeAdapter(
            SourceConfig(id="sse:block_trade", type="sse_block_trade"),
            http_fetch=fake_sse_block,
        ).fetch()
        self.assertEqual(len(items), 1)
        self.assertIn("贵州茅台", items[0].title)
        self.assertIn("er_fact=block_trade", items[0].url)

        def fake_sse_etf(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            if f"STAT_DATE={prev}" in url:
                return _json_bytes({"result": [{"STAT_DATE": prev, "SEC_CODE": "512480", "SEC_NAME": "半导体ETF", "TOT_VOL": "1000000"}]})
            return _json_bytes({"result": [{"STAT_DATE": today, "SEC_CODE": "512480", "SEC_NAME": "半导体ETF", "TOT_VOL": "1120000"}]})

        etf_items = SseEtfShareAdapter(
            SourceConfig(id="sse:etf_share", type="sse_etf_share"),
            http_fetch=fake_sse_etf,
        ).fetch()
        self.assertEqual(len(etf_items), 1)
        self.assertIn("半导体ETF", etf_items[0].title)
        self.assertIn("er_fact=etf_share_change", etf_items[0].url)

    def test_eastmoney_adapters_and_cross_provider_url_dedupe(self) -> None:
        today = _d(0)
        prev = _d(-1)
        fut3 = _d(3)

        # 1. Earnings pre-announce
        def em_earn(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            if "RPT_PUBLIC_OP_NEWPREDICT" in url:
                return _json_bytes(
                    {
                        "result": {
                            "data": [
                                {
                                    "SECUCODE": "300308.SZ",
                                    "SECURITY_NAME_ABBR": "中际旭创",
                                    "NOTICE_DATE": f"{today} 00:00:00",
                                    "REPORT_DATE": "2026-12-31 00:00:00",
                                    "PREDICT_TYPE": "预增",
                                    "ADD_AMP_LOWER": 120.0,
                                    "ADD_AMP_UPPER": 150.0,
                                    "PREDICT_AMT_LOWER": 5_000_000_000.0,
                                    "PREDICT_AMT_UPPER": 5_800_000_000.0,
                                }
                            ]
                        }
                    }
                )
            return _json_bytes({"result": {"data": []}})

        earn_items = EastmoneyEarningsAdapter(SourceConfig(id="em:earnings", type="em_earnings"), http_fetch=em_earn).fetch()
        self.assertEqual(len(earn_items), 1)
        self.assertIn("中际旭创", earn_items[0].title)

        # 2. Block trade (same stock+date as SSE -> exact same canonical URL!)
        def em_bt(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": {
                        "data": [
                            {
                                "SECUCODE": "600519.SH",
                                "SECURITY_NAME_ABBR": "贵州茅台",
                                "TRADE_DATE": f"{today} 00:00:00",
                                "DEAL_PRICE": 1350.0,
                                "CLOSE_PRICE": 1500.0,
                                "DEAL_VOLUME": 111111,
                                "DEAL_AMT": 150_000_000.0,
                                "BUYER_NAME": "机构专用",
                                "SELLER_NAME": "某营业部",
                            }
                        ]
                    }
                }
            )

        bt_items = EastmoneyBlockTradeAdapter(SourceConfig(id="em:block_trade", type="em_block_trade"), http_fetch=em_bt).fetch()
        self.assertEqual(len(bt_items), 1)
        self.assertIn("er_fact=block_trade", bt_items[0].url)

        # 3. Holder trade
        def em_ht(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": {
                        "data": [
                            {
                                "SECURITY_CODE": "600188",
                                "SECURITY_NAME_ABBR": "兖矿能源",
                                "NOTICE_DATE": f"{today} 00:00:00",
                                "HOLDER_NAME": "山东能源集团",
                                "DIRECTION": "增持",
                                "CHANGE_NUM": 500.0,  # 500万股
                                "AFTER_CHANGE_RATE": 0.5,  # 0.5%
                                "TRADE_AVERAGE_PRICE": 16.8,
                            }
                        ]
                    }
                }
            )

        ht_items = EastmoneyHolderTradeAdapter(SourceConfig(id="em:holder", type="em_holder"), http_fetch=em_ht).fetch()
        self.assertEqual(len(ht_items), 1)
        self.assertIn("增持", ht_items[0].title)

        # 4. Buyback
        def em_bb(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": {
                        "data": [
                            {
                                "SECUCODE": "301509.SZ",
                                "SECURITYSHORTNAME": "金凯生科",
                                "NOTICEDATE": f"{today} 00:00:00",
                                "REPURPROGRESS": "001",
                                "REPURAMOUNTLIMIT": 260_000_000.0,
                                "REPURAMOUNTLOWER": 130_000_000.0,
                                "REPURPRICECAP": 36.0,
                            }
                        ]
                    }
                }
            )

        bb_items = EastmoneyBuybackAdapter(SourceConfig(id="em:buyback", type="em_buyback"), http_fetch=em_bb).fetch()
        self.assertEqual(len(bb_items), 1)
        self.assertIn("回购", bb_items[0].title)

        # 5. Unlock + 7d calendar
        def em_ul(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": {
                        "data": [
                            {
                                "SECUCODE": "688192.SH",
                                "SECURITY_NAME_ABBR": "迪哲医药",
                                "FREE_DATE": f"{fut3} 00:00:00",
                                "CURRENT_FREE_SHARES": 5000.0,  # 5000万股
                                "LIFT_MARKET_CAP": 200_000.0,  # 20亿元
                                "TOTAL_RATIO": 0.12,  # 12%
                                "FREE_SHARES_TYPE": "首发原股东限售股份",
                            }
                        ]
                    }
                }
            )

        ul_items = EastmoneyUnlockAdapter(SourceConfig(id="em:unlock", type="em_unlock"), http_fetch=em_ul).fetch()
        self.assertEqual(len(ul_items), 2)  # single unlock + forward calendar
        self.assertTrue(any("unlock_calendar" in it.url for it in ul_items))

        # 6. Top list inst
        def em_tl(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": {
                        "data": [
                            {
                                "SECUCODE": "002230.SZ",
                                "SECURITY_NAME_ABBR": "科大讯飞",
                                "TRADE_DATE": f"{today} 00:00:00",
                                "BUY_AMT": 180_000_000.0,
                                "SELL_AMT": 20_000_000.0,
                                "CHANGE_RATE": 10.0,
                                "EXPLANATION": "涨幅偏离值达7%",
                            }
                        ]
                    }
                }
            )

        tl_items = EastmoneyTopListAdapter(SourceConfig(id="em:toplist", type="em_toplist"), http_fetch=em_tl).fetch()
        self.assertEqual(len(tl_items), 1)
        self.assertIn("龙虎榜机构专用席位净买入", tl_items[0].title)

        # 7. Margin market
        def em_mg(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": {
                        "data": [
                            {"DIM_DATE": f"{today} 00:00:00", "RZYE": 2_220_000_000_000.0},
                            {"DIM_DATE": f"{prev} 00:00:00", "RZYE": 2_190_000_000_000.0},
                        ]
                    }
                }
            )

        mg_items = EastmoneyMarginAdapter(SourceConfig(id="em:margin", type="em_margin"), http_fetch=em_mg).fetch()
        self.assertEqual(len(mg_items), 1)
        self.assertIn("融资余额", mg_items[0].title)

        # 8. Survey (35 distinct orgs -> triggers >= 30)
        def em_sv(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            rows = [
                {
                    "SECUCODE": "300308.SZ",
                    "SECURITY_NAME_ABBR": "中际旭创",
                    "NOTICE_DATE": f"{today} 00:00:00",
                    "RECEIVE_START_DATE": f"{today} 00:00:00",
                    "RECEIVE_OBJECT": f"机构{i}",
                }
                for i in range(35)
            ]
            return _json_bytes({"result": {"data": rows}})

        sv_items = EastmoneySurveyAdapter(SourceConfig(id="em:survey", type="em_survey"), http_fetch=em_sv).fetch()
        self.assertEqual(len(sv_items), 1)
        self.assertIn("35家机构", sv_items[0].title)

        # 9. Northbound
        def em_nb(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            return _json_bytes(
                {
                    "result": {
                        "data": [
                            {"MUTUAL_TYPE": "005", "TRADE_DATE": f"{today} 00:00:00", "DEAL_AMT": 291860.43},
                        ]
                    }
                }
            )

        nb_items = EastmoneyNorthboundAdapter(SourceConfig(id="em:nb", type="em_nb"), http_fetch=em_nb).fetch()
        self.assertEqual(len(nb_items), 1)
        self.assertIn("2918.60亿元", nb_items[0].title)

    def test_tushare_struct_adapters(self) -> None:
        td0 = _d_compact(0)
        td1 = _d_compact(-1)

        def fake_ts(url: str, headers: dict, body: bytes | None, timeout: int) -> bytes:
            req = json.loads((body or b"{}").decode("utf-8"))
            api = req.get("api_name")
            params = req.get("params") or {}
            if api == "trade_cal":
                return _ts_resp(["cal_date", "pretrade_date"], [[td0, td1], [td1, _d_compact(-2)]])
            if api == "limit_list_d":
                return _ts_resp(
                    ["ts_code", "name", "limit", "open_times", "limit_times", "pct_chg"],
                    [
                        ["000001.SZ", "A", "U", 0, 4, 10.0],
                        ["000002.SZ", "B", "U", 0, 2, 10.0],
                        ["000003.SZ", "C", "D", 0, 1, -10.0],
                        ["000004.SZ", "D", "Z", 2, 0, 6.0],
                    ],
                )
            if api == "moneyflow_ind_ths":
                return _ts_resp(
                    ["ts_code", "industry", "pct_change", "net_amount"],
                    [
                        ["881101.TI", "半导体", 3.5, 45.2],
                        ["881102.TI", "通信设备", 2.8, 22.1],
                        ["881103.TI", "银行", -1.2, -31.5],
                    ],
                )
            if api == "report_rc":
                if "report_date" in params:
                    if params["report_date"] == td0:
                        return _ts_resp(
                            ["ts_code", "name", "report_date", "quarter", "eps", "np", "org_name"],
                            [
                                ["300308.SZ", "中际旭创", td0, "2026Q4", 8.5, 900000, "中信证券"],
                                ["300308.SZ", "中际旭创", td0, "2026Q4", 8.7, 920000, "中金公司"],
                            ],
                        )
                    return _ts_resp(["ts_code", "name", "report_date", "quarter", "eps", "np", "org_name"], [])
                return _ts_resp(
                    ["ts_code", "quarter", "eps", "org_name"],
                    [["300308.SZ", "2026Q4", 7.2, "华泰证券"]],
                )
            if api == "fund_share":
                if params.get("trade_date") == td0:
                    return _ts_resp(["ts_code", "fd_share"], [["510300.SH", 10_000_000.0]])  # 1000亿份
                return _ts_resp(["ts_code", "fd_share"], [["510300.SH", 9_800_000.0]])  # +20亿份
            if api == "fund_daily":
                return _ts_resp(["ts_code", "close"], [["510300.SH", 4.0]])  # +80亿元
            if api == "block_trade":
                return _ts_resp(
                    ["ts_code", "trade_date", "price", "vol", "amount", "buyer", "seller"],
                    [["600519.SH", td0, 1500.0, 40.0, 60000.0, "机构专用", "营业部"]],
                )
            if api == "moneyflow_hsgt":
                return _ts_resp(["trade_date", "north_money"], [[td0, 291860.43]])
            return _ts_resp([], [])

        with patch.dict(os.environ, {"TUSHARE_RAW_TOKEN": "test_dummy_tok"}, clear=False):
            s_items = TushareSentimentAdapter(SourceConfig(id="ts:sent", type="ts_sent"), http_fetch=fake_ts).fetch()
            self.assertEqual(len(s_items), 1)
            self.assertIn("最高4连板", s_items[0].title)

            f_items = TushareSectorFlowAdapter(SourceConfig(id="ts:sec", type="ts_sec"), http_fetch=fake_ts).fetch()
            self.assertEqual(len(f_items), 1)
            self.assertIn("半导体", f_items[0].title)

            c_items = TushareConsensusAdapter(
                SourceConfig(id="ts:cons", type="ts_cons", extra={"recent_days": 2}),
                http_fetch=fake_ts,
            ).fetch()
            self.assertEqual(len(c_items), 1)
            self.assertIn("上修", c_items[0].title)

            e_items = TushareEtfFlowAdapter(SourceConfig(id="ts:etf", type="ts_etf"), http_fetch=fake_ts).fetch()
            self.assertEqual(len(e_items), 2)  # single ETF + broad summary
            self.assertTrue(any("etf_flow_summary" in it.url for it in e_items))

            b_items = TushareCapitalBackfillAdapter(
                SourceConfig(id="ts:cap", type="ts_cap", extra={"kinds": ["block_trade", "northbound"]}),
                http_fetch=fake_ts,
            ).fetch()
            self.assertEqual(len(b_items), 2)


if __name__ == "__main__":
    unittest.main()
