import copy
import math
import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

from pipeline.stock_layer import (
    DEFAULT_WEIGHTS,
    a3_evidence,
    announcement_group_key,
    classify_news_sentiment,
    classify_role,
    composite_score,
    compute_stock_layer,
    normalize_directions,
    product_purity,
    source_credibility,
)


def trading_dates(end, count):
    d = end
    out = []
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d -= timedelta(days=1)
    return list(reversed(out))


def make_rich_snapshot(n_stocks=25, n_days=70, with_events=True, with_financials=True):
    """All-in-one synthetic snapshot with enough history for every B/C/E rule.

    j (stock index) drives monotone growth/quality, alternating volume-price
    correlation, events for specific stocks, and risk overrides.
    """
    end = date(2026, 3, 31)
    dates = trading_dates(end, n_days)
    asof = dates[-1]
    common = [0.0]
    for i in range(1, n_days):
        if i < 30:
            r = 0.003
        elif i < 36:
            r = -0.012
        elif i < 48:
            r = 0.006
        else:
            r = 0.004 if i % 2 == 0 else -0.006
        common.append(r)

    codes = [f"60{j:04d}.SH" for j in range(n_stocks)]
    stock_info = {
        c: {"name": f"测试{j:02d}", "list_date": "20200101", "market": "主板", "industry": "测试行业"}
        for j, c in enumerate(codes)
    }
    market_days = {}
    paths = {}
    for i, day in enumerate(dates):
        block = {
            "codes": codes, "trade_date": day,
            "open": [], "high": [], "low": [], "close": [], "pre_close": [], "vol": [], "amount": [],
            "adj_factor": [], "turnover_rate_f": [], "free_share": [], "circ_mv": [], "pe_ttm": [],
            "pb": [], "moneyflow_net_large": [], "limits": {},
        }
        for j, code in enumerate(codes):
            drift = (j - (n_stocks - 1) / 2.0) * 0.0004
            amp = 0.02 if j == 5 else 0.0015
            base = 10.0 + 0.2 * j
            r = common[i] + drift + amp * math.sin(0.9 * i + 1.7 * j)
            if i == n_days - 1 and j == 2:
                r = 0.08  # E2: push this stock to a 20-day high on the last day
            prev = base if i == 0 else paths.get(code, base)
            close = prev if i == 0 else prev * math.exp(r)
            paths[code] = close
            open_ = close * 0.995 if i > 0 else close
            high = max(open_, close) * 1.02
            low = min(open_, close) * 0.98
            if i == n_days - 1 and j == 2:
                open_, high, low = close * 0.99, close * 1.15, close * 0.97
            sign = 1.0 if j % 2 == 0 else -1.0
            base_amount = 90000.0 + 2000.0 * j  # 千元
            amount = base_amount * (1.0 + sign * 20.0 * common[i])
            if i == n_days - 1 and j == 2:
                amount = base_amount * 4.0
            turnover = 1.0 + 0.05 * j + 0.2 * math.sin(0.5 * i + j)
            if j == n_stocks - 1 and i >= n_days - 5:
                turnover *= 3.0  # E1: hot turnover in the most recent five days
            flow_ratio = (j - (n_stocks - 1) / 2.0) * 0.002
            flow = flow_ratio * amount / 10.0  # 万元
            block["open"].append(open_)
            block["high"].append(high)
            block["low"].append(low)
            block["close"].append(close)
            block["pre_close"].append(prev)
            block["vol"].append(1000.0 + j)
            block["amount"].append(amount)
            block["adj_factor"].append(1.0)
            block["turnover_rate_f"].append(turnover)
            block["free_share"].append(50000.0)  # 万股 -> ffmc亿元 = close*5
            block["circ_mv"].append(close * 50000.0)
            block["pe_ttm"].append(10.0 + 0.5 * j + 0.2 * math.sin(0.3 * i + j))
            block["pb"].append(1.0 + 0.1 * j + 0.05 * math.sin(0.4 * i + j))
            block["moneyflow_net_large"].append(flow)
        market_days[day] = block

    # Event overrides: no event on as-of, so E4 limit streak remains clear.
    if with_events:
        if n_stocks >= 2:
            market_days[dates[-3]]["limits"]["600000.SH"] = [{"limit": "U", "limit_times": 1}]
            market_days[dates[-4]]["limits"]["600001.SH"] = [{"limit": "Z", "limit_times": 1}]
        top_list_date, top_inst_date, block_date = dates[-2], dates[-2], dates[-2]
        top_list = {top_list_date: {}}
        top_inst = {top_inst_date: {}}
        block_trade = {block_date: {}}
        if n_stocks > 3:
            c3, c4 = codes[3], codes[4]
            top_list[top_list_date][c3] = [{"net_amount": 5_000_000.0, "amount": 120_000_000.0}]
            top_list[top_list_date][c4] = [{"net_amount": 2_000_000.0, "amount": 120_000_000.0}]
            rows3 = [
                {"exalter": "机构专用", "net_buy": 1_500_000.0, "buy": 2_500_000.0, "sell": 1_000_000.0},
                {"exalter": "机构专用", "net_buy": 1_500_000.0, "buy": 2_500_000.0, "sell": 1_000_000.0},
                {"exalter": "某证券营业部", "net_buy": -200_000.0, "buy": 100_000.0, "sell": 300_000.0},
            ]
            rows4 = [
                {"exalter": "机构专用", "net_buy": 500_000.0, "buy": 1_000_000.0, "sell": 500_000.0},
                {"exalter": "某证券营业部", "net_buy": 100_000.0, "buy": 200_000.0, "sell": 100_000.0},
            ]
            top_inst[top_inst_date][c3] = rows3
            top_inst[top_inst_date][c4] = rows4
        if n_stocks > 5:
            c5 = codes[5]
            close5 = market_days[block_date]["close"][5]
            block_trade[block_date][c5] = [
                {"price": close5 * 1.03, "vol": 100.0, "amount": 1000.0},
                {"price": close5 * 1.01, "vol": 50.0, "amount": 500.0},
            ]
        cyq = {}
        for j, code in enumerate(codes):
            cyq[code] = {
                "cost_15pct": 8.0 + 0.1 * j, "cost_50pct": 10.0 + 0.15 * j,
                "cost_85pct": 12.0 + 0.2 * j, "weight_avg": 10.0 + 0.15 * j,
                "winner_rate": 30.0 + 2.0 * j,
            }
    else:
        top_list, top_inst, block_trade, cyq = {}, {}, {}, {}

    events = {
        "meta": {"asOf": asof, "eventDates": dates[-20:], "topInstDates": dates[-250:]},
        "topListByDate": top_list,
        "topInstByDate": top_inst,
        "blockTradeByDate": block_trade,
        "cyq": cyq,
    }

    financial, audit = None, {}
    announcements, major_news = {}, []
    if with_financials:
        ind_rows, income_rows, balance_rows, cash_rows = [], [], [], []
        forecast_rows, express_rows, rc_rows = [], [], []
        for j, code in enumerate(codes):
            revenue = 1_000_000_000.0 * (1.0 + 0.05 * j)
            net_profit = revenue * (0.10 + 0.001 * j)
            cash = net_profit * (0.70 + 0.02 * j)
            equity = 3_000_000_000.0 * (1.0 + 0.02 * j)
            debt_ratio = 30.0 - 0.3 * j
            for period, ann, growth_bump in (("20241231", "20250320", 0.0), ("20251231", "20260320", 2.0)):
                ind_rows.append({
                    "ts_code": code, "ann_date": ann, "end_date": period,
                    "or_yoy": 8.0 + 0.3 * j + growth_bump,
                    "tr_yoy": 8.0 + 0.3 * j + growth_bump,
                    "dt_netprofit_yoy": 7.0 + 0.35 * j + growth_bump,
                    "netprofit_yoy": 6.5 + 0.3 * j + growth_bump,
                    "grossprofit_margin": 18.0 + 0.15 * j + (2.0 if period == "20251231" else 0.0),
                    "roe": 7.0 + 0.05 * j + (1.0 if period == "20251231" else 0.0),
                    "debt_to_assets": debt_ratio,
                    "profit_dedt": net_profit * (0.85 + 0.005 * j),
                })
                income_rows.append({
                    "ts_code": code, "ann_date": ann, "end_date": period, "report_type": "1",
                    "revenue": revenue, "total_revenue": revenue,
                    "n_income": net_profit, "n_income_attr_p": net_profit,
                })
                balance_rows.append({
                    "ts_code": code, "ann_date": ann, "end_date": period, "report_type": "1",
                    "total_share": 50000.0,
                    "accounts_receiv": revenue * (0.15 - 0.002 * j),
                    "inventories": revenue * (0.10 - 0.001 * j),
                    "goodwill": equity * (0.02 - 0.0005 * j),
                    "total_cur_liab": 1_000_000_000.0,
                    "total_assets": 5_000_000_000.0 * (1.0 + 0.02 * j),
                    "total_hldr_eqy_exc_min_int": equity,
                })
                cash_rows.append({
                    "ts_code": code, "ann_date": ann, "end_date": period, "report_type": "1",
                    "n_cashflow_act": cash,
                })
            forecast_rows.append({
                "ts_code": code, "ann_date": "20260115", "end_date": "20251231", "type": "预增",
                "p_change_min": 15.0 + 0.6 * j, "p_change_max": 17.0 + 0.6 * j,
                "update_flag": "0",
            })
            rc_rows.extend([
                {"ts_code": code, "report_date": "20260310", "quarter": "2026Q1",
                 "eps": 1.00 + 0.02 * j, "rating": "买入", "tp": None, "org_name": "机构A"},
                {"ts_code": code, "report_date": "20260320", "quarter": "2026Q1",
                 "eps": 1.10 + 0.02 * j, "rating": "买入", "tp": None, "org_name": "机构B"},
                {"ts_code": code, "report_date": "20260210", "quarter": "2026Q1",
                 "eps": 0.80 + 0.01 * j, "rating": "增持", "tp": None, "org_name": "机构A"},
                {"ts_code": code, "report_date": "20260220", "quarter": "2026Q1",
                 "eps": 0.90 + 0.01 * j, "rating": "增持", "tp": None, "org_name": "机构B"},
            ])
            audit[code] = [{"ts_code": code, "ann_date": "20260320", "end_date": "20251231",
                            "audit_result": "标准无保留意见"}]
            announcements[code] = []
        financial = {
            "meta": {"asOf": asof, "periods": ["20241231", "20251231"], "mainbzPeriods": []},
            "finance": {
                "fina_indicator_vip": ind_rows, "income_vip": income_rows,
                "balancesheet_vip": balance_rows, "cashflow_vip": cash_rows,
                "forecast_vip": forecast_rows, "express_vip": express_rows,
                "mainbz": [], "report_rc": rc_rows, "audit": audit,
            },
        }
    else:
        financial = {"meta": {"asOf": asof, "periods": []}, "finance": {}}

    context = {
        "meta": {"cutoff": f"{asof[:4]}-{asof[4:6]}-{asof[6:8]}T15:00:00+08:00", "fetchedAt": None},
        "announcements": announcements,
        "majorNews": major_news,
        "audit": audit,
    }
    core = {
        "meta": {"asOf": asof, "generatedAt": "2026-04-01T07:00:00+08:00",
                 "dates": dates, "historyDays": len(dates), "moneyflowUnit": "万元", "amountUnit": "千元"},
        "stockInfo": stock_info,
        "marketDays": market_days,
    }
    return {
        "core_market": core, "events": events, "financial_raw": financial,
        "candidate_context": context, "directions": {"D1": codes},
    }


class MinimalMissingSemanticsTests(unittest.TestCase):
    def _three_day_snapshot(self, with_limits=True, with_events=False):
        dates = ["20260105", "20260106", "20260107"]
        codes = ["000001.SZ", "600000.SH", "300001.SZ"]
        market_days = {}
        for i, day in enumerate(dates):
            block = {
                "codes": codes, "open": [10.0, 20.0, 30.0], "high": [10.2, 20.4, 30.6],
                "low": [9.8, 19.6, 29.4], "close": [10.0 + i, 20.0 + i, 30.0 + i],
                "pre_close": [9.9, 19.8, 29.7], "vol": [100.0, 100.0, 100.0],
                "amount": [80000.0, 90000.0, 100000.0], "adj_factor": [1.0, 1.0, 1.0],
                "turnover_rate_f": [1.0, 1.0, 1.0], "free_share": [50000.0, 50000.0, 50000.0],
                "circ_mv": [500000.0, 1000000.0, 1500000.0],
                "pe_ttm": [10.0, 12.0, 14.0], "pb": [1.0, 1.2, 1.4],
                "moneyflow_net_large": [100.0, 200.0, 300.0],
            }
            if with_limits:
                block["limits"] = {}
            market_days[day] = block
        core = {
            "meta": {"asOf": dates[-1], "dates": dates},
            "stockInfo": {c: {"name": f"测试{i}", "list_date": "20200101", "industry": "测试行业",
                              "market": "主板"} for i, c in enumerate(codes)},
            "marketDays": market_days,
        }
        events = events if with_events else None
        return core, events, {"D1": codes}

    def test_three_day_snapshot_is_low_coverage_and_never_padded(self):
        core, events, directions = self._three_day_snapshot()
        out = compute_stock_layer(core_market=core, events=events, directions=directions)
        self.assertEqual(out["stock"]["final_top20"], [])
        self.assertEqual(len(out["stock"]["gate_failed"]), 3)
        rec = out["stock"]["candidates"][0]
        self.assertIsNone(rec["scores"]["trend"])
        self.assertIsNone(rec["scores"]["flow"])
        self.assertIsNone(rec["scores"]["sentiment"])
        self.assertIsNone(rec["scores"]["risk"])
        # C5 can still be scored from the PB cross-section alone; PE history
        # (needs 60 positives) remains missing and is reported as 50% coverage.
        self.assertEqual(rec["indicators"]["C5"]["status"], "scored")
        self.assertEqual(rec["indicators"]["C5"]["coverage"], 0.5)
        self.assertAlmostEqual(rec["scores"]["fundamental"],
                               rec["indicators"]["C5"]["score_0_100"])
        self.assertLess(rec["coverage"], 5.0)
        self.assertEqual(rec["hard_gates"]["e4_pass"], False)
        self.assertTrue(any("ADV中位数缺失" in r for r in rec["hard_gates"]["e4_reasons"]))
        self.assertTrue(any("上市交易日窗口不足" in r for r in rec["hard_gates"]["e4_reasons"]))
        # Historical-window indicators must be missing, not 50/0.
        for iid in ("B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B11", "E1", "E2", "E3"):
            self.assertEqual(rec["indicators"][iid]["status"], "missing", iid)
            self.assertIsNone(rec["indicators"][iid]["score_0_100"], iid)
        # limits source present + no events => not_applicable for B9; B10 source absent => missing.
        self.assertEqual(rec["indicators"]["B9"]["status"], "not_applicable")
        self.assertIsNone(rec["indicators"]["B9"]["score_0_100"])
        self.assertEqual(rec["indicators"]["B10"]["status"], "missing")
        self.assertIsNone(rec["indicators"]["B10"]["score_0_100"])
        # C1-C4/C6 have no financial input in this snapshot; C5 has PB only.
        for iid in ("C1", "C2", "C3", "C4", "C6"):
            self.assertEqual(rec["indicators"][iid]["status"], "missing", iid)
            self.assertIsNone(rec["indicators"][iid]["score_0_100"], iid)
        # A/D with no product segments and no announcement/news source:
        # A1/A2 unverified, A3 announcement source missing, D1-D5 uncovered.
        self.assertEqual(rec["indicators"]["A1"]["status"], "missing")
        self.assertEqual(rec["indicators"]["A1"]["display_value"], "未验证")
        self.assertEqual(rec["indicators"]["A2"]["status"], "missing")
        self.assertEqual(rec["indicators"]["A2"]["display_value"], "待研究")
        self.assertEqual(rec["indicators"]["A3"]["status"], "missing")
        self.assertEqual(rec["indicators"]["A3"]["display_value"], "公告源未覆盖")
        for iid in ("D1", "D2", "D3", "D4", "D5"):
            self.assertEqual(rec["indicators"][iid]["status"], "missing", iid)
            self.assertEqual(rec["indicators"][iid]["display_value"], "未覆盖", iid)
            self.assertIsNone(rec["indicators"][iid]["raw_value"], iid)
            self.assertEqual(rec["indicators"][iid]["coverage"], 0.0, iid)
        self.assertEqual(rec["indicators"]["A4"]["status"], "info")
        self.assertEqual(rec["indicators"]["A4"]["display_value"], "门槛外/人工复核")
        self.assertEqual(rec["not_applicable"], ["B9"])
        self.assertIn("B1", rec["unavailable"])
        self.assertIn("A1", rec["unavailable"])
        self.assertIn("D1", rec["unavailable"])
        self.assertEqual(out["quality"]["unavailable_indicators"], [])
        self.assertEqual(out["quality"]["placeholder_indicators"], [])
        self.assertEqual(len(out["quality"]["implemented_indicators"]), 31)

    def test_missing_limit_source_is_missing_not_not_applicable(self):
        core, events, directions = self._three_day_snapshot(with_limits=False)
        out = compute_stock_layer(core_market=core, events=events, directions=directions)
        rec = out["stock"]["candidates"][0]
        self.assertEqual(rec["indicators"]["B9"]["status"], "missing")
        self.assertIsNone(rec["indicators"]["B9"]["score_0_100"])
        self.assertEqual(rec["not_applicable"], [])

    def test_no_event_with_covered_sources_is_not_applicable_and_excluded(self):
        core, _, directions = self._three_day_snapshot()
        dates = ["20260105", "20260106", "20260107"]
        codes = ["000001.SZ", "600000.SH", "300001.SZ"]
        events = {
            "topListByDate": {d: {} for d in dates},
            "topInstByDate": {d: {} for d in dates},
            "blockTradeByDate": {d: {} for d in dates},
            "cyq": {c: {"cost_15pct": 8.0, "cost_85pct": 12.0, "winner_rate": 50.0,
                        "weight_avg": 10.0} for c in codes},
        }
        out = compute_stock_layer(core_market=core, events=events, directions=directions)
        rec = out["stock"]["candidates"][0]
        self.assertEqual(rec["indicators"]["B9"]["status"], "not_applicable")
        self.assertEqual(rec["indicators"]["B10"]["status"], "not_applicable")
        # No events should not lower sentiment coverage: the sentiment group is N/A.
        self.assertIsNone(rec["group_coverage"]["sentiment"])
        self.assertIsNone(rec["scores"]["sentiment"])
        # B11 is scored from cyq and contributes to flow coverage.
        self.assertEqual(rec["indicators"]["B11"]["status"], "scored")
        self.assertIsNotNone(rec["indicators"]["B11"]["score_0_100"])


class CompositeScoreTests(unittest.TestCase):
    def test_weights_renormalise_missing_group_and_risk_is_subtracted(self):
        scores = {"trend": 80.0, "flow": 60.0, "sentiment": None,
                  "fundamental": 70.0, "risk": 20.0}
        expected = (40 * 80 + 25 * 60 + 10 * 70 - 10 * 20) / (40 + 25 + 10 + 10)
        self.assertAlmostEqual(composite_score(scores, DEFAULT_WEIGHTS), expected, places=10)
        no_risk = dict(scores, risk=0.0)
        self.assertAlmostEqual(
            composite_score(no_risk, DEFAULT_WEIGHTS),
            (40 * 80 + 25 * 60 + 10 * 70) / (40 + 25 + 10 + 10), places=10,
        )
        self.assertIsNone(composite_score({}, DEFAULT_WEIGHTS))

    def test_all_groups_missing_returns_none(self):
        scores = {k: None for k in ("trend", "flow", "sentiment", "fundamental", "risk")}
        self.assertIsNone(composite_score(scores, DEFAULT_WEIGHTS))


class RichSyntheticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = make_rich_snapshot()
        cls.result = compute_stock_layer(**cls.snapshot)
        cls.by_code = {r["code"]: r for r in cls.result["stock"]["candidates"]}

    def test_rich_snapshot_all_core_indicators_scored(self):
        out = self.result
        self.assertEqual(out["parameters"]["top_n"], 20)
        self.assertAlmostEqual(out["parameters"]["stock_weights"]["trend"], 0.40)
        self.assertAlmostEqual(out["parameters"]["stock_weights"]["flow"], 0.25)
        self.assertAlmostEqual(out["parameters"]["stock_weights"]["sentiment"], 0.15)
        self.assertAlmostEqual(out["parameters"]["stock_weights"]["fundamental"], 0.10)
        self.assertAlmostEqual(out["parameters"]["stock_weights"]["risk"], 0.10)
        self.assertEqual(len(out["stock"]["candidates"]), 25)
        self.assertTrue(all(r["hard_gates"]["e4_pass"] for r in out["stock"]["candidates"]))
        self.assertTrue(all(r["hard_gates"]["e5_pass"] for r in out["stock"]["candidates"]))
        self.assertEqual(out["stock"]["gate_failed"], [])
        self.assertEqual(len(out["stock"]["final_top20"]), 20)
        self.assertEqual(out["stock"]["funnel"][-1], {"stage": "final_top20", "count": 20})
        # Ranking is exactly the eligible top20 sorted by composite score.
        ranked = sorted(out["stock"]["candidates"], key=lambda r: (-r["score"], r["code"]))
        self.assertEqual([r["code"] for r in out["stock"]["final_top20"]], [r["code"] for r in ranked[:20]])
        self.assertEqual([r["final_rank"] for r in out["stock"]["final_top20"]], list(range(1, 21)))
        self.assertTrue(all(r["is_final_top20"] for r in out["stock"]["final_top20"]))
        excluded = [r for r in out["stock"]["candidates"] if not r["is_final_top20"]]
        self.assertEqual(len(excluded), 5)
        self.assertTrue(all(r["final_rank"] is None for r in excluded))

    def test_rich_b_indicators_scored(self):
        rec = self.by_code["600010.SH"]
        for iid in ("B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B11"):
            self.assertEqual(rec["indicators"][iid]["status"], "scored", iid)
            self.assertIsNotNone(rec["indicators"][iid]["score_0_100"], iid)
        # Specific cross-sectional ordering from the synthetic construction.
        best, worst = self.by_code["600024.SH"], self.by_code["600000.SH"]
        self.assertGreater(best["indicators"]["B1"]["score_0_100"], worst["indicators"]["B1"]["score_0_100"])
        self.assertGreater(best["indicators"]["B3"]["score_0_100"], worst["indicators"]["B3"]["score_0_100"])
        self.assertGreater(best["indicators"]["B5"]["score_0_100"], worst["indicators"]["B5"]["score_0_100"])
        self.assertGreater(best["indicators"]["B7"]["score_0_100"], worst["indicators"]["B7"]["score_0_100"])
        self.assertGreater(best["indicators"]["B8"]["score_0_100"], worst["indicators"]["B8"]["score_0_100"])
        self.assertGreater(worst["indicators"]["B11"]["score_0_100"], best["indicators"]["B11"]["score_0_100"])
        # Even j has positive volume-price correlation; odd j negative.
        self.assertGreater(self.by_code["600000.SH"]["indicators"]["B6"]["score_0_100"],
                           self.by_code["600001.SH"]["indicators"]["B6"]["score_0_100"])

    def test_b9_b10_event_semantics_and_scores(self):
        event9 = self.by_code["600000.SH"]
        no_event = self.by_code["600010.SH"]
        self.assertEqual(event9["indicators"]["B9"]["status"], "scored")
        self.assertEqual(self.by_code["600003.SH"]["indicators"]["B10"]["status"], "scored")
        self.assertEqual(self.by_code["600005.SH"]["indicators"]["B10"]["status"], "scored")
        self.assertEqual(no_event["indicators"]["B9"]["status"], "not_applicable")
        self.assertEqual(no_event["indicators"]["B10"]["status"], "not_applicable")
        self.assertIsNone(no_event["indicators"]["B9"]["score_0_100"])
        self.assertIsNone(no_event["indicators"]["B10"]["score_0_100"])
        self.assertGreater(event9["indicators"]["B9"]["score_0_100"],
                           self.by_code["600001.SH"]["indicators"]["B9"]["score_0_100"])
        self.assertGreater(self.by_code["600003.SH"]["indicators"]["B10"]["score_0_100"],
                           self.by_code["600004.SH"]["indicators"]["B10"]["score_0_100"])
        # Event window coverage is explicit (all 20 dates covered in this snapshot).
        coverage_item = self.by_code["600000.SH"]["indicators"]["B9"]["subitems"][-1]
        self.assertEqual(coverage_item["key"], "window_coverage")
        self.assertEqual(coverage_item["raw_value"], 1.0)

    def test_rich_c_indicators_scored_and_ordered(self):
        rec = self.by_code["600010.SH"]
        for iid in ("C1", "C2", "C3", "C4", "C5", "C6"):
            self.assertEqual(rec["indicators"][iid]["status"], "scored", iid)
            self.assertIsNotNone(rec["indicators"][iid]["score_0_100"], iid)
        best, worst = self.by_code["600024.SH"], self.by_code["600000.SH"]
        for iid in ("C1", "C2", "C3", "C4", "C6"):
            self.assertGreater(best["indicators"][iid]["score_0_100"],
                               worst["indicators"][iid]["score_0_100"], iid)
        self.assertLess(best["indicators"]["C5"]["score_0_100"],
                        worst["indicators"]["C5"]["score_0_100"])
        # C1 uses the 4 subitems; C4 uses all 5 with no missing fill.
        self.assertEqual(self.by_code["600010.SH"]["indicators"]["C1"]["coverage"], 1.0)
        self.assertEqual(self.by_code["600010.SH"]["indicators"]["C4"]["coverage"], 1.0)

    def test_rich_e_risk_indicators_scored(self):
        rec = self.by_code["600010.SH"]
        for iid in ("E1", "E2", "E3"):
            self.assertEqual(rec["indicators"][iid]["status"], "scored", iid)
            self.assertIsNotNone(rec["indicators"][iid]["score_0_100"], iid)
        # Hot turnover on the strongest stock should raise E1.
        self.assertGreater(self.by_code["600024.SH"]["indicators"]["E1"]["score_0_100"],
                           self.by_code["600000.SH"]["indicators"]["E1"]["score_0_100"])
        # The E2 stock is at a 20-day high with a large upper shadow and volume spike.
        self.assertGreater(self.by_code["600002.SH"]["indicators"]["E2"]["score_0_100"],
                           self.by_code["600000.SH"]["indicators"]["E2"]["score_0_100"])
        # High-idio stock should have higher E3 risk than the calmest trend leader.
        self.assertGreater(self.by_code["600005.SH"]["indicators"]["E3"]["score_0_100"],
                           self.by_code["600024.SH"]["indicators"]["E3"]["score_0_100"])

    def test_adjusted_price_factor_invariance(self):
        changed = copy.deepcopy(self.snapshot)
        for day, block in changed["core_market"]["marketDays"].items():
            block["adj_factor"][0] = 2.5
        out = compute_stock_layer(**changed)
        base = self.by_code["600000.SH"]
        new = {r["code"]: r for r in out["stock"]["candidates"]}["600000.SH"]
        for iid in [f"B{i}" for i in range(1, 12)] + [f"C{i}" for i in range(1, 7)] + [f"E{i}" for i in range(1, 6)]:
            self.assertEqual(base["indicators"][iid]["status"], new["indicators"][iid]["status"], iid)
            if base["indicators"][iid]["score_0_100"] is not None:
                self.assertAlmostEqual(base["indicators"][iid]["score_0_100"],
                                       new["indicators"][iid]["score_0_100"], places=6, msg=iid)

    def test_c6_insufficient_coverage_is_missing_not_50(self):
        changed = copy.deepcopy(self.snapshot)
        code = "600007.SH"
        changed["financial_raw"]["finance"]["report_rc"] = [
            r for r in changed["financial_raw"]["finance"]["report_rc"] if r["ts_code"] != code
        ]
        out = compute_stock_layer(**changed)
        rec = {r["code"]: r for r in out["stock"]["candidates"]}[code]
        self.assertEqual(rec["indicators"]["C6"]["status"], "missing")
        self.assertIsNone(rec["indicators"]["C6"]["score_0_100"])
        self.assertEqual(rec["indicators"]["C6"]["coverage"], 0.0)
        self.assertIn("覆盖不足", rec["indicators"]["C6"]["display_value"])
        # Lower coverage than the same stock in the full snapshot.
        self.assertLess(rec["group_coverage"]["fundamental"],
                        self.by_code[code]["group_coverage"]["fundamental"])

    def test_c4_missing_goodwill_stays_missing(self):
        changed = copy.deepcopy(self.snapshot)
        code = "600006.SH"
        for row in changed["financial_raw"]["finance"]["balancesheet_vip"]:
            if row["ts_code"] == code:
                row["goodwill"] = None
        out = compute_stock_layer(**changed)
        rec = {r["code"]: r for r in out["stock"]["candidates"]}[code]
        gw = [s for s in rec["indicators"]["C4"]["subitems"] if s["key"] == "gw_ratio"][0]
        self.assertIsNone(gw["raw_value"])
        self.assertEqual(gw["status"], "missing")
        self.assertEqual(rec["indicators"]["C4"]["coverage"], 0.8)
        self.assertEqual(rec["indicators"]["C4"]["status"], "scored")

    def test_e5_failure_does_not_change_numeric_scores_and_filters_top20(self):
        changed = copy.deepcopy(self.snapshot)
        code = "600006.SH"
        changed["core_market"]["stockInfo"][code]["name"] = "ST测试06"
        out = compute_stock_layer(**changed)
        rec = {r["code"]: r for r in out["stock"]["candidates"]}[code]
        old = self.by_code[code]
        self.assertTrue(rec["hard_gates"]["e4_pass"])
        self.assertFalse(rec["hard_gates"]["e5_pass"])
        self.assertIn("ST/*ST/退市风险名称", rec["hard_gates"]["e5_reasons"])
        self.assertFalse(rec["hard_gates"]["hard_pass"])
        self.assertNotIn(code, out["stock"]["final_top20_codes"])
        for iid in ("B1", "B5", "C1", "C4", "E1", "E3"):
            self.assertAlmostEqual(rec["indicators"][iid]["score_0_100"],
                                   old["indicators"][iid]["score_0_100"], places=6, msg=iid)
        # Gate failure removes one eligible stock, so the top20 still has 20 from the remaining 24.
        self.assertEqual(len(out["stock"]["final_top20"]), 20)
        self.assertIn(code, out["stock"]["gate_failed"])

    def test_e5_nonstandard_audit_and_governance_announcement(self):
        changed = copy.deepcopy(self.snapshot)
        code = "600008.SH"
        changed["candidate_context"]["audit"][code] = [
            {"ts_code": code, "ann_date": "20260320", "end_date": "20251231",
             "audit_result": "无法表示意见"}
        ]
        other = "600009.SH"
        changed["candidate_context"]["announcements"][other] = [
            {"title": "关于公司收到中国证监会立案告知书的公告",
             "time": "2026-02-10T09:00:00+08:00", "url": "http://example.invalid/a"}
        ]
        # A routine anti-occupation policy is not an adverse event.
        changed["candidate_context"]["announcements"]["600011.SH"] = [
            {"title": "关于防范控股股东资金占用的管理制度",
             "time": "2026-02-10T09:00:00+08:00", "url": "http://example.invalid/b"}
        ]
        out = compute_stock_layer(**changed)
        by_code = {r["code"]: r for r in out["stock"]["candidates"]}
        self.assertFalse(by_code[code]["hard_gates"]["e5_pass"])
        self.assertTrue(any("非标审计" in r for r in by_code[code]["hard_gates"]["e5_reasons"]))
        self.assertFalse(by_code[other]["hard_gates"]["e5_pass"])
        self.assertTrue(any("近90日治理" in r for r in by_code[other]["hard_gates"]["e5_reasons"]))
        self.assertTrue(by_code["600011.SH"]["hard_gates"]["e5_pass"])

    def test_e5_news_hard_event(self):
        changed = copy.deepcopy(self.snapshot)
        code = "600012.SH"
        changed["candidate_context"]["majorNews"] = [
            {"title": "测试12因涉嫌信息披露违法违规被立案", "time": "2026-03-28T09:00:00+08:00",
             "url": "http://example.invalid/news", "source": "测试源"}
        ]
        out = compute_stock_layer(**changed)
        rec = {r["code"]: r for r in out["stock"]["candidates"]}[code]
        self.assertFalse(rec["hard_gates"]["e5_pass"])
        self.assertTrue(any("新闻层负面硬事件" in r for r in rec["hard_gates"]["e5_reasons"]))
        # Other names must not inherit a direct-mention event.
        other = {r["code"]: r for r in out["stock"]["candidates"]}["600013.SH"]
        self.assertTrue(other["hard_gates"]["e5_pass"])

    def test_top20_not_padded_when_fewer_eligible(self):
        snapshot = make_rich_snapshot(n_stocks=3, n_days=70, with_events=False)
        out = compute_stock_layer(**snapshot)
        self.assertEqual(len(out["stock"]["candidates"]), 3)
        self.assertTrue(all(r["hard_gates"]["hard_pass"] for r in out["stock"]["candidates"]))
        self.assertEqual(len(out["stock"]["final_top20"]), 3)
        self.assertEqual([r["final_rank"] for r in out["stock"]["final_top20"]], [1, 2, 3])
        self.assertEqual(out["stock"]["funnel"][-1], {"stage": "final_top20", "count": 3})


class ADLayerTests(unittest.TestCase):
    def _rich(self):
        snapshot = make_rich_snapshot(n_stocks=3, n_days=70, with_events=False)
        codes = ["600000.SH", "600001.SH", "600002.SH"]
        snapshot["directions"] = {"BK1145.DC": codes}
        return snapshot, codes

    def _by_code(self, result):
        return {r["code"]: r for r in result["stock"]["candidates"]}

    def test_a1_a2_product_purity_proxy_and_unverified(self):
        snapshot, codes = self._rich()
        c0, c1, c2 = codes
        snapshot["financial_raw"]["finance"]["mainbz"] = [
            {"ts_code": c0, "end_date": "20251231", "bz_code": "P", "bz_item": "产品", "bz_sales": 1000.0},
            {"ts_code": c0, "end_date": "20251231", "bz_code": "P", "bz_item": "机器人执行器", "bz_sales": 400.0},
            {"ts_code": c0, "end_date": "20251231", "bz_code": "P", "bz_item": "其他业务", "bz_sales": 600.0},
            {"ts_code": c1, "end_date": "20251231", "bz_code": "P", "bz_item": "产品", "bz_sales": 1000.0},
            {"ts_code": c1, "end_date": "20251231", "bz_code": "P", "bz_item": "纺织面料", "bz_sales": 1000.0},
        ]
        out = compute_stock_layer(**snapshot)
        by_code = self._by_code(out)
        r0 = by_code[c0]
        self.assertEqual(r0["indicators"]["A1"]["status"], "proxy")
        self.assertEqual(r0["indicators"]["A1"]["score_0_100"], 40.0)
        self.assertEqual(r0["indicators"]["A1"]["raw_value"], 0.4)
        self.assertEqual(r0["indicators"]["A1"]["coverage"], 1.0)
        self.assertEqual(r0["indicators"]["A1"]["display_value"], "40.0%")
        self.assertIn("机器人执行器", [s["label"] for s in r0["indicators"]["A1"]["subitems"]])
        self.assertEqual(r0["indicators"]["A2"]["status"], "proxy")
        self.assertEqual(r0["indicators"]["A2"]["score_0_100"], 66.67)
        self.assertEqual(r0["indicators"]["A2"]["display_value"], "关键环节（关键词初筛）")
        self.assertEqual(r0["indicators"]["A4"]["display_value"], r0["role"])
        self.assertTrue(any(s["key"] == "a1" for s in r0["indicators"]["A4"]["subitems"]))

        # Products exist but no direction keyword matches: unverified, not 0.
        r1 = by_code[c1]
        self.assertEqual(r1["indicators"]["A1"]["status"], "missing")
        self.assertEqual(r1["indicators"]["A1"]["display_value"], "未验证")
        self.assertIsNone(r1["indicators"]["A1"]["score_0_100"])
        self.assertIn("未匹配到方向产品标签", r1["indicators"]["A1"]["note"])
        self.assertEqual(r1["indicators"]["A2"]["status"], "missing")
        self.assertEqual(r1["indicators"]["A2"]["display_value"], "待研究")

        # No product segment disclosure at all.
        r2 = by_code[c2]
        self.assertEqual(r2["indicators"]["A1"]["status"], "missing")
        self.assertIn("无可用产品分项披露", r2["indicators"]["A1"]["note"])
        self.assertEqual(r2["indicators"]["A2"]["status"], "missing")

    def test_a1_a2_unknown_direction_does_not_invent_purity(self):
        snapshot, codes = self._rich()
        snapshot["directions"] = {"UNKNOWN.DC": codes}
        snapshot["financial_raw"]["finance"]["mainbz"] = [
            {"ts_code": codes[0], "end_date": "20251231", "bz_code": "P", "bz_item": "产品", "bz_sales": 1000.0},
            {"ts_code": codes[0], "end_date": "20251231", "bz_code": "P", "bz_item": "机器人执行器", "bz_sales": 400.0},
        ]
        out = compute_stock_layer(**snapshot)
        rec = self._by_code(out)[codes[0]]
        self.assertEqual(rec["indicators"]["A1"]["status"], "missing")
        self.assertEqual(rec["indicators"]["A1"]["display_value"], "未验证")
        self.assertIn("方向未配置 A1/A2 关键词", rec["indicators"]["A1"]["note"])
        self.assertEqual(rec["indicators"]["A2"]["status"], "missing")

        # A caller-supplied direction spec can supply the same keywords.
        out2 = compute_stock_layer(
            **snapshot,
            direction_specs={"UNKNOWN.DC": {"core": ["机器人"], "key": [], "related": [], "a3": []}},
        )
        rec2 = self._by_code(out2)[codes[0]]
        self.assertEqual(rec2["indicators"]["A1"]["status"], "proxy")
        self.assertEqual(rec2["indicators"]["A1"]["score_0_100"], 40.0)

    def test_a3_evidence_proxy_ignored_and_source_missing(self):
        snapshot, codes = self._rich()
        c0, c1, c2 = codes
        ann = snapshot["candidate_context"]["announcements"]
        ann[c0] = [
            {"title": "关于机器人执行器已实现收入的公告", "time": "2026-03-20T09:00:00+08:00",
             "url": "http://example.invalid/a3", "source": "巨潮资讯"},
            {"title": "关于召开年度股东大会的通知", "time": "2026-03-21T09:00:00+08:00",
             "url": "http://example.invalid/meeting", "source": "巨潮资讯"},
        ]
        ann[c1] = [
            {"title": "关于召开年度股东大会的通知", "time": "2026-03-21T09:00:00+08:00",
             "url": "http://example.invalid/meeting2", "source": "巨潮资讯"},
        ]
        del ann[c2]
        out = compute_stock_layer(**snapshot)
        by_code = self._by_code(out)
        r0 = by_code[c0]
        self.assertEqual(r0["indicators"]["A3"]["status"], "proxy")
        self.assertEqual(r0["indicators"]["A3"]["score_0_100"], 100.0)
        self.assertEqual(r0["indicators"]["A3"]["raw_value"], 1.0)
        self.assertEqual(r0["indicators"]["A3"]["coverage"], 1.0)
        self.assertIn("证据等级 1.00", r0["indicators"]["A3"]["display_value"])
        self.assertTrue(r0["indicators"]["A3"]["evidence"])
        self.assertEqual(r0["indicators"]["A3"]["evidence"][0]["title"], "关于机器人执行器已实现收入的公告")

        r1 = by_code[c1]
        self.assertEqual(r1["indicators"]["A3"]["status"], "ignored")
        self.assertIsNone(r1["indicators"]["A3"]["score_0_100"])
        self.assertIsNone(r1["indicators"]["A3"]["coverage"])
        self.assertIn("忽略", r1["indicators"]["A3"]["display_value"])

        r2 = by_code[c2]
        self.assertEqual(r2["indicators"]["A3"]["status"], "missing")
        self.assertEqual(r2["indicators"]["A3"]["display_value"], "公告源未覆盖")
        self.assertIsNone(r2["indicators"]["A3"]["score_0_100"])

    def test_role_helper_branches(self):
        self.assertEqual(classify_role(None, None, None, None, None, None, False)[0], "门槛外/人工复核")
        self.assertEqual(classify_role(None, 60, 0, 0, 75, 0, True)[0], "情绪先锋")
        self.assertEqual(classify_role(None, 75, 60, 55, None, 0, True)[0], "趋势核心/容量中军")
        self.assertEqual(classify_role(None, 62, None, None, None, 0, True)[0], "二线核心")
        self.assertEqual(classify_role(None, 50, None, None, None, 0.5, True)[0], "补涨")
        self.assertEqual(classify_role(5, 49, None, None, None, 0, True)[0], "跟风/待验证")
        self.assertEqual(classify_role(50, 30, None, None, None, None, True)[0], "待定")

    def test_d_announcement_formula_dedupe_cap_decay_and_hard_flag(self):
        snapshot, codes = self._rich()
        c0, c1, c2 = codes
        ann = snapshot["candidate_context"]["announcements"]
        ann[c0] = [
            {"title": "测试00签订重大合同", "time": "2026-03-31T09:00:00+08:00",
             "url": "http://example.invalid/1", "source": "巨潮资讯"},
            {"title": "测试00签订重大合同", "time": "2026-03-31T10:00:00+08:00",
             "url": "http://example.invalid/2", "source": "巨潮资讯"},
            {"title": "测试00收到监管警示函", "time": "2026-03-30T09:00:00+08:00",
             "url": "http://example.invalid/3", "source": "巨潮资讯"},
        ]
        ann[c1] = [
            {"title": "测试01关于公司被立案调查的公告", "time": "2026-03-29T09:00:00+08:00",
             "url": "http://example.invalid/4", "source": "巨潮资讯"},
        ]
        del ann[c2]
        out = compute_stock_layer(**snapshot)
        by_code = self._by_code(out)

        r0 = by_code[c0]
        decay1 = 2.0 ** (-0.5)
        negative_impact = -0.5 * decay1
        expected_d1 = 1.0 + negative_impact  # duplicate positives are one event capped at +1
        expected_d4 = math.log1p(2.0) + decay1 * math.log1p(1.0)
        self.assertAlmostEqual(r0["news"]["D1"], expected_d1, places=4)
        self.assertAlmostEqual(r0["indicators"]["D1"]["raw_value"], expected_d1, places=8)
        self.assertAlmostEqual(r0["news"]["D2_pos"], 1.0, places=4)
        self.assertAlmostEqual(r0["news"]["D2_neg"], negative_impact, places=4)
        self.assertAlmostEqual(r0["news"]["D4"], expected_d4, places=4)
        self.assertAlmostEqual(r0["news"]["D3"], 1.0, places=4)
        self.assertFalse(r0["news"]["D5"])
        self.assertEqual(r0["news"]["eventCount"], 2)
        self.assertEqual(r0["indicators"]["D1"]["status"], "info")  # announcements only, partial coverage
        self.assertEqual(r0["indicators"]["D1"]["coverage"], 0.5)
        self.assertEqual(r0["indicators"]["D2"]["status"], "info")
        self.assertEqual(r0["indicators"]["D3"]["status"], "info")
        self.assertEqual(r0["indicators"]["D4"]["status"], "info")
        self.assertEqual(r0["indicators"]["D5"]["status"], "info")
        self.assertEqual(r0["indicators"]["D5"]["raw_value"], 0.0)
        self.assertEqual(r0["news"]["status"], "partial")
        self.assertEqual(r0["news"]["sources"], {"announcements": True, "majorNews": False})

        r1 = by_code[c1]
        self.assertAlmostEqual(r1["news"]["D1"], -0.5, places=4)
        self.assertAlmostEqual(r1["news"]["D2_neg"], -0.5, places=4)
        self.assertAlmostEqual(r1["news"]["D4"], 0.5 * math.log1p(1.0), places=4)
        self.assertIsNone(r1["news"]["D3"])
        self.assertTrue(r1["news"]["D5"])
        self.assertEqual(r1["indicators"]["D5"]["status"], "fail")
        self.assertEqual(r1["indicators"]["D5"]["raw_value"], 1.0)
        self.assertEqual(r1["indicators"]["D3"]["status"], "not_applicable")
        self.assertTrue(any("立案" in e["title"] for e in r1["indicators"]["D5"]["evidence"]))
        # The announcement is visible to E5 as an independent governance gate.
        self.assertFalse(r1["hard_gates"]["e5_pass"])

        r2 = by_code[c2]
        for iid in ("D1", "D2", "D3", "D4", "D5"):
            self.assertEqual(r2["indicators"][iid]["status"], "missing", iid)
            self.assertIsNone(r2["indicators"][iid]["raw_value"], iid)
            self.assertEqual(r2["indicators"][iid]["coverage"], 0.0, iid)
        self.assertIsNone(r2["news"]["D5"])
        self.assertEqual(r2["news"]["status"], "missing")

    def test_d_news_only_source_credibility_and_direct_mention(self):
        snapshot, codes = self._rich()
        c2 = codes[2]
        snapshot["candidate_context"]["announcements"] = {}
        snapshot["candidate_context"]["majorNews"] = [
            {"title": "测试02获得重大合同", "time": "2026-03-31T09:00:00+08:00",
             "url": "http://example.invalid/news", "source": "证券时报"}
        ]
        out = compute_stock_layer(**snapshot)
        rec = self._by_code(out)[c2]
        self.assertEqual(rec["news"]["sources"], {"announcements": False, "majorNews": True})
        self.assertAlmostEqual(rec["news"]["D1"], 0.85, places=4)  # cred B 0.85 * strong +1 * decay 1
        self.assertAlmostEqual(rec["news"]["D2_pos"], 0.85, places=4)
        self.assertAlmostEqual(rec["news"]["D4"], math.log1p(0.85), places=4)
        self.assertAlmostEqual(rec["news"]["D3"], 0.85, places=4)
        self.assertEqual(rec["indicators"]["D1"]["status"], "info")
        self.assertEqual(rec["indicators"]["D1"]["coverage"], 0.5)
        # Other stocks have the news source covered but no direct mention: D1=0
        # is a legitimate covered-source zero (not the missing-source case).
        other = self._by_code(out)[codes[0]]
        self.assertEqual(other["indicators"]["D1"]["status"], "info")
        self.assertEqual(other["news"]["D1"], 0.0)
        self.assertFalse(other["news"]["sources"]["announcements"])
        self.assertTrue(other["news"]["sources"]["majorNews"])

    def test_reference_layers_do_not_change_composite_coverage_or_gates(self):
        snapshot, codes = self._rich()
        base = compute_stock_layer(**snapshot)
        base_by = self._by_code(base)
        changed = copy.deepcopy(snapshot)
        c0, c1 = codes[0], codes[1]
        changed["financial_raw"]["finance"]["mainbz"] = [
            {"ts_code": c0, "end_date": "20251231", "bz_code": "P", "bz_item": "产品", "bz_sales": 1000.0},
            {"ts_code": c0, "end_date": "20251231", "bz_code": "P", "bz_item": "机器人执行器", "bz_sales": 400.0},
        ]
        changed["candidate_context"]["announcements"][c0] = [
            {"title": "关于机器人执行器签订重大合同的公告", "time": "2026-03-30T09:00:00+08:00",
             "url": "http://example.invalid/a", "source": "巨潮资讯"},
        ]
        changed["candidate_context"]["announcements"][c1] = [
            {"title": "测试01关于公司被立案调查的公告", "time": "2026-03-29T09:00:00+08:00",
             "url": "http://example.invalid/b", "source": "巨潮资讯"},
        ]
        out = compute_stock_layer(**changed)
        by_code = self._by_code(out)
        for code in (c0, c1):
            self.assertEqual(by_code[code]["scores"], base_by[code]["scores"], code)
            self.assertEqual(by_code[code]["coverage"], base_by[code]["coverage"], code)
            self.assertEqual(by_code[code]["group_coverage"], base_by[code]["group_coverage"], code)
        # A1/A3/D actually changed as reference layers, but numeric B/C/E scores did not.
        self.assertEqual(by_code[c0]["indicators"]["A1"]["status"], "proxy")
        self.assertEqual(base_by[c0]["indicators"]["A1"]["status"], "missing")
        self.assertEqual(by_code[c0]["indicators"]["A3"]["status"], "proxy")
        self.assertNotEqual(by_code[c0]["news"]["D1"], base_by[c0]["news"]["D1"])
        # E5 is an independent gate: hard news can block the stock without moving its scores.
        self.assertTrue(by_code[c1]["hard_gates"]["e4_pass"])
        self.assertFalse(by_code[c1]["hard_gates"]["e5_pass"])
        self.assertNotIn(c1, out["stock"]["final_top20_codes"])

    def test_news_classification_and_source_credibility(self):
        self.assertEqual(classify_news_sentiment("关于公司被立案调查的公告"), -1.0)
        self.assertEqual(classify_news_sentiment("关于收到监管警示函的公告"), -0.5)
        self.assertEqual(classify_news_sentiment("关于获得注册证的公告"), 1.0)
        self.assertEqual(classify_news_sentiment("关于获得药品注册证书的公告"), 0.5)
        self.assertEqual(classify_news_sentiment("关于获得重大合同的公告"), 1.0)
        self.assertEqual(classify_news_sentiment("关于回购注销部分限制性股票的公告"), 0.0)
        self.assertEqual(source_credibility("巨潮资讯"), (1.0, "A"))
        self.assertEqual(source_credibility("证券时报"), (0.85, "B"))
        self.assertEqual(source_credibility("东方财富"), (0.60, "C"))
        self.assertEqual(source_credibility("雪球"), (0.25, "D"))
        self.assertEqual(announcement_group_key("关于召开2025年年度股东会的通知"), "__shareholder_meeting__")
        self.assertEqual(announcement_group_key("第七届董事会第五次会议决议公告"), "__board_resolution__")

    def test_product_purity_and_a3_helpers(self):
        spec = {"core": ["机器人"], "key": [], "related": [], "a3": ["机器人"]}
        rows = [
            {"bz_code": "P", "end_date": "20251231", "bz_item": "产品", "bz_sales": 1000.0},
            {"bz_code": "P", "end_date": "20251231", "bz_item": "机器人执行器", "bz_sales": 400.0},
            {"bz_code": "P", "end_date": "20251231", "bz_item": "其他业务", "bz_sales": 600.0},
        ]
        prod = product_purity(rows, spec)
        self.assertAlmostEqual(prod["purity"], 0.4)
        self.assertEqual(prod["positionLabel"], "关键环节（关键词初筛）")
        cutoff = datetime(2026, 3, 31, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        found = a3_evidence(
            [{"title": "关于机器人执行器已实现收入的公告", "time": "2026-03-20T09:00:00+08:00"}],
            spec, cutoff,
        )
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["level"], 1.0)


class DirectionInputTests(unittest.TestCase):
    def test_plain_mapping_and_old_json_agree_on_primary_direction(self):
        snapshot = make_rich_snapshot(n_stocks=3, n_days=70, with_events=False)
        codes = [r["code"] for r in compute_stock_layer(**snapshot)["stock"]["candidates"]]
        snapshot["directions"] = {"D1": [codes[0], codes[1]], "D2": [codes[1], codes[2]]}
        plain = compute_stock_layer(**snapshot)
        old_json = {
            "asOf": snapshot["core_market"]["meta"]["asOf"],
            "selected": [
                {"id": "D1", "fullName": "方向一", "rank": 2},
                {"id": "D2", "fullName": "方向二", "rank": 1},
            ],
            "directionMembers": {"D1": [codes[0], codes[1]], "D2": [codes[1], codes[2]]},
        }
        snapshot["directions"] = old_json
        ranked = compute_stock_layer(**snapshot)
        # Same memberships; with rank D2=1, the overlapping stock's primary direction is D2.
        by_code = {r["code"]: r for r in ranked["stock"]["candidates"]}
        self.assertEqual(by_code[codes[1]]["primary_direction_id"], "D2")
        self.assertEqual(by_code[codes[1]]["direction_memberships"], ["D2", "D1"])
        self.assertEqual(by_code[codes[0]]["primary_direction_id"], "D1")
        # Plain mapping order gives D1 rank 1, so the same stock is scored under D1.
        self.assertEqual(plain["stock"]["candidates"][0]["direction_memberships"], ["D1"])
        members, meta = normalize_directions(old_json, codes)
        self.assertEqual([m["id"] for m in meta], ["D2", "D1"])
        self.assertEqual(members["D2"], [codes[1], codes[2]])


if __name__ == "__main__":
    unittest.main()
