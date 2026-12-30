import math
import unittest
from datetime import date, timedelta

import numpy as np

from pipeline.market_aggregation import (
    LEGACY_P_KEYS,
    compute_market_aggregation,
    rolling_percentile,
)
from pipeline.market_scoring import compute_scores

_DEFAULT_FIELDS = (
    "open", "high", "low", "close", "pre_close", "vol", "amount", "adj_factor",
    "turnover_rate_f", "free_share", "float_share", "circ_mv", "total_mv",
    "pe_ttm", "pb", "moneyflow_net_large",
)


def date_range(count, start=date(2025, 1, 1)):
    return [(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(count)]


def make_core(dates, stocks, info=None, limits_by_day=None):
    """Build a minimal unified core_market snapshot for isolated tests."""
    count = len(dates)
    codes = sorted(stocks)
    if info is None:
        info = {code: {"name": code, "industry": "行业"} for code in codes}
    defaults = {
        "vol": 1.0, "amount": 1.0, "adj_factor": 1.0, "turnover_rate_f": 0.0,
        "free_share": 100.0, "float_share": 100.0, "circ_mv": float("nan"),
        "total_mv": float("nan"), "pe_ttm": float("nan"), "pb": float("nan"),
        "moneyflow_net_large": 0.0,
    }
    market_days = {}
    for i, day in enumerate(dates):
        block = {"codes": list(codes), "trade_date": day}
        for field in _DEFAULT_FIELDS:
            values = []
            for code in codes:
                spec = stocks[code]
                if field in spec:
                    values.append(spec[field][i])
                elif field == "pre_close":
                    values.append(spec["close"][i])
                elif field in ("open", "high", "low"):
                    values.append(spec["close"][i])
                else:
                    values.append(defaults.get(field))
            block[field] = values
        if limits_by_day is not None:
            block["limits"] = {
                code: entries
                for code, entries in limits_by_day[i].items()
                if entries
            }
        else:
            block["limits"] = {}
        market_days[day] = block
    return {
        "meta": {"asOf": dates[-1], "dates": list(dates), "generatedAt": "test"},
        "stockInfo": info,
        "marketDays": market_days,
    }


def make_context(as_of, **kwargs):
    context = {"meta": {"asOf": as_of}}
    context.update(kwargs)
    return context


class MarketAggregationRawTests(unittest.TestCase):
    def test_small_sample_raw_quantities(self):
        dates = date_range(3)
        a = "000001.SZ"
        b = "000002.SZ"
        stocks = {
            a: {
                "close": [10.0, 11.0, 12.1],
                "pre_close": [10.0, 10.0, 11.0],
                "amount": [100.0, 200.0, 300.0],
                "free_share": [10.0, 10.0, 10.0],
                "adj_factor": [1.0, 1.0, 1.0],
                "moneyflow_net_large": [5.0, 10.0, 15.0],
            },
            b: {
                "close": [20.0, 19.0, 20.9],
                "pre_close": [20.0, 20.0, 19.0],
                "amount": [50.0, 60.0, 70.0],
                "free_share": [20.0, 20.0, 20.0],
                "adj_factor": [1.0, 1.0, 1.0],
                "moneyflow_net_large": [-1.0, -2.0, -3.0],
            },
        }
        info = {
            a: {"name": "甲", "industry": "行业A"},
            b: {"name": "乙", "industry": "行业B"},
        }
        result = compute_market_aggregation(
            make_core(dates, stocks, info=info), None
        )
        series = result["series"]

        self.assertEqual(series["amount"], [150.0, 260.0, 370.0])
        self.assertEqual(series["fmc"], [5000.0, 4900.0, 5390.0])
        self.assertAlmostEqual(series["TO"][-1], 370.0 / 5390.0, places=12)
        self.assertIsNone(series["adr"][0])
        self.assertAlmostEqual(series["adr"][1], 0.0)
        self.assertAlmostEqual(series["adr"][2], 1.0)
        for actual, expected in zip(series["ewRet"], [0.0, 2.5, 10.0]):
            self.assertAlmostEqual(actual, expected, places=12)
        for actual, expected in zip(series["medianRet"], [0.0, 2.5, 10.0]):
            self.assertAlmostEqual(actual, expected, places=12)
        for actual, expected in zip(series["cwRet"], [0.0, -2.0, 10.0]):
            self.assertAlmostEqual(actual, expected, places=12)
        self.assertAlmostEqual(series["csd"][0], 0.0)
        self.assertAlmostEqual(series["csd"][1], 7.5, places=12)
        self.assertAlmostEqual(series["csd"][2], 0.0)
        self.assertEqual(series["netLarge"], [4.0, 8.0, 12.0])
        self.assertAlmostEqual(series["cr10"][-1], 300.0 / 370.0, places=12)
        self.assertAlmostEqual(series["maxIndShare"][-1], 300.0 / 370.0, places=12)
        self.assertEqual(series["topIndustry"][-1], "行业A")
        # Legacy stock-history thresholds are not met on a three-day sample.
        self.assertEqual(series["nhnl"], [0.0, 0.0, 0.0])
        self.assertTrue(all(value is None for value in series["m20"]))
        self.assertTrue(all(value is None for value in series["br5"]))

        # No context -> no margin/index/valuation data; nothing is fabricated.
        self.assertTrue(all(value is None for value in series["marginTotal"]))
        self.assertTrue(all(value is None for value in series["pe"]))
        self.assertTrue(all(value is None for value in series["basisAvg"]))

        # No holdings -> legacy free-float top50 fallback still works.
        self.assertEqual(result["fund_basket"]["source"], "fallback_market_cap")
        self.assertEqual(result["fund_basket"]["codes"], [b, a])
        for actual, expected in zip(series["basketRet"], [0.0, 2.5, 10.0]):
            self.assertAlmostEqual(actual, expected, places=12)
        self.assertAlmostEqual(series["basketTO"][-1], 370.0 / 5390.0, places=12)
        self.assertAlmostEqual(series["basketIdx"][1], 1.025, places=12)
        self.assertAlmostEqual(series["basketIdx"][2], 1.1275, places=12)

        # Three observations cannot produce a 750-day/10-observation percentile.
        self.assertTrue(all(value is None for value in result["p"].values()))
        self.assertEqual(set(result["p_scoring"].values()), {50.0})
        self.assertEqual(result["scores"], {"T": 50.0, "H": 50.0, "F": 50.0, "V": 50.0, "R": 50.0})
        self.assertFalse(result["scores_reliable"])
        self.assertEqual(result["coverage"]["legacy_p"]["available"], 0)
        self.assertEqual(result["coverage"]["coverage_status"], "insufficient_history")
        self.assertEqual(len(result["indicators"]), 26)

    def test_percentile_direction(self):
        increasing = list(range(1, 11))
        decreasing = list(range(10, 0, -1))
        self.assertEqual(rolling_percentile(increasing, window=10, min_observations=10)[-1], 100.0)
        self.assertEqual(
            rolling_percentile(decreasing, window=10, min_observations=10)[-1], 10.0
        )
        # min_observations and non-finite values are respected.
        self.assertTrue(all(
            value is None
            for value in rolling_percentile(list(range(9)), window=9, min_observations=10)
        ))
        values = [float("nan")] * 20 + [5.0]
        self.assertTrue(all(
            value is None
            for value in rolling_percentile(values, window=750, min_observations=10)
        ))
        # The trailing window is inclusive of the current observation and
        # ignores values outside it.
        windowed = rolling_percentile([1000.0] + list(range(1, 11)), window=10, min_observations=10)
        self.assertEqual(windowed[-1], 100.0)
        # Higher percentile means risk/heat for 5.1/5.2, so the score layer
        # inverts them (H=25 when everything is at 100; V=0 when valuation is high).
        all_high = {key: 100 for key in LEGACY_P_KEYS}
        all_low = {key: 0 for key in LEGACY_P_KEYS}
        self.assertEqual(compute_scores(all_high), {"T": 100.0, "H": 25.0, "F": 100.0, "V": 0.0, "R": 100.0})
        self.assertEqual(compute_scores(all_low), {"T": 0.0, "H": 75.0, "F": 0.0, "V": 100.0, "R": 0.0})

    def test_short_history_is_missing_not_neutral(self):
        dates = date_range(3)
        stocks = {
            "000001.SZ": {
                "close": [10.0, 10.1, 10.2],
                "pre_close": [10.0, 10.0, 10.1],
                "amount": [100.0, 110.0, 120.0],
            }
        }
        result = compute_market_aggregation(make_core(dates, stocks), None)
        self.assertEqual(result["meta"]["history_days"], 3)
        self.assertFalse(result["meta"]["warmup_complete"])
        self.assertFalse(result["meta"]["percentile_window_complete"])
        self.assertTrue(all(value is None for value in result["p"].values()))
        self.assertEqual(set(result["p_scoring"].values()), {50.0})
        self.assertEqual(result["scores"], compute_scores(result["p_scoring"]))
        self.assertEqual(result["scores"], {"T": 50.0, "H": 50.0, "F": 50.0, "V": 50.0, "R": 50.0})
        self.assertTrue(result["coverage"]["low_coverage"])
        self.assertEqual(result["coverage"]["coverage_status"], "insufficient_history")
        self.assertEqual(result["coverage"]["indicators"]["total"], 26)
        self.assertEqual(result["coverage"]["indicators"]["scored"], 0)
        self.assertEqual(result["coverage"]["indicators"]["missing"], 26)
        self.assertTrue(all(item["percentile"] is None for item in result["indicators"]))
        self.assertFalse(result["scores_reliable"])
        self.assertFalse(result["risk_gate"]["scores_reliable"])
        # Raw amount is still computed even though percentiles are missing.
        self.assertEqual(result["series"]["amount"], [100.0, 110.0, 120.0])

    def test_suspension_rows_are_excluded_and_missing_flow_stays_none(self):
        dates = date_range(3)
        c = "000001.SZ"
        b = "000002.SZ"
        stocks = {
            c: {
                "close": [10.0, 10.5, 11.025],
                "pre_close": [10.0, 10.0, 10.5],
                "amount": [100.0, 100.0, 100.0],
                "moneyflow_net_large": [float("nan")] * 3,
            },
            b: {
                "close": [20.2, 20.2, 20.4],
                "pre_close": [20.0, 20.0, 20.0],
                "amount": [50.0, 0.0, 50.0],  # explicit suspension on day 2
                "moneyflow_net_large": [float("nan")] * 3,
            },
        }
        result = compute_market_aggregation(make_core(dates, stocks), None)
        series = result["series"]
        # Day index 1: only C traded. B's zero-amount suspension row must not
        # dilute equal-weight return or cross-sectional dispersion.
        self.assertEqual(series["amount"][1], 100.0)
        self.assertAlmostEqual(series["ewRet"][1], 5.0)
        self.assertAlmostEqual(series["medianRet"][1], 5.0)
        self.assertAlmostEqual(series["csd"][1], 0.0)
        self.assertAlmostEqual(series["adr"][1], 1.0)
        # No finite moneyflow value anywhere -> real missing, not 0.
        self.assertEqual(series["netLarge"], [None, None, None])
        self.assertTrue(all(value is None for value in series["mf20"]))


class MarketAggregationPortTests(unittest.TestCase):
    def test_limit_up_streak_and_st_filter(self):
        dates = date_range(3)
        a, b, st, down, broken = (
            "000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ",
        )
        stocks = {
            a: {  # +10% each day
                "close": [11.0, 12.1, 13.31],
                "pre_close": [10.0, 11.0, 12.1],
                "amount": [10.0] * 3,
            },
            b: {  # 0%, +5%, +5%
                "close": [5.0, 5.25, 5.5125],
                "pre_close": [5.0, 5.0, 5.25],
                "amount": [10.0] * 3,
            },
            st: {"close": [10.0] * 3, "pre_close": [10.0] * 3, "amount": [10.0] * 3},
            down: {"close": [10.0] * 3, "pre_close": [10.0] * 3, "amount": [10.0] * 3},
            broken: {"close": [10.0] * 3, "pre_close": [10.0] * 3, "amount": [10.0] * 3},
        }
        info = {
            a: {"name": "甲", "industry": "行业A"},
            b: {"name": "乙", "industry": "行业B"},
            st: {"name": "*ST样本", "industry": "行业C"},
            down: {"name": "丁", "industry": "行业D"},
            broken: {"name": "戊", "industry": "行业E"},
        }
        limits_by_day = [
            {a: [{"limit": "U", "limit_times": 1}],
             st: [{"limit": "U", "limit_times": 1}],
             down: [{"limit": "D", "limit_times": 1}],
             broken: [{"limit": "Z", "limit_times": 0}]},
            {a: [{"limit": "U", "limit_times": 2}],
             b: [{"limit": "U", "limit_times": 1}],
             st: [{"limit": "U", "limit_times": 1}],
             down: [{"limit": "D", "limit_times": 1}]},
            {a: [{"limit": "U", "limit_times": 3}],
             st: [{"limit": "U", "limit_times": 1}],
             broken: [{"limit": "Z", "limit_times": 0}]},
        ]
        result = compute_market_aggregation(
            make_core(dates, stocks, info=info, limits_by_day=limits_by_day), None
        )
        series = result["series"]
        self.assertEqual(series["zt"], [1.0, 2.0, 1.0])
        self.assertEqual(series["dt"], [1.0, 1.0, 0.0])
        self.assertEqual(series["zb"], [1.0, 0.0, 1.0])
        self.assertEqual(series["maxBoard"], [1.0, 2.0, 3.0])
        for actual, expected in zip(series["promotion"], [0.0, 1.0, 0.5]):
            self.assertAlmostEqual(actual, expected, places=12)
        for actual, expected in zip(series["zbRate"], [0.5, 0.0, 0.5]):
            self.assertAlmostEqual(actual, expected, places=12)
        for actual, expected in zip(series["premium"], [0.0, 10.0, 7.5]):
            self.assertAlmostEqual(actual, expected, places=12)
        self.assertEqual(series["net"], [0.0, 1.0, 1.0])
        # The ST limit-up rows are ignored, otherwise zt would be 2/3/2.
        self.assertEqual(series["zt"][0], 1.0)

    def test_margin_requires_both_exchanges_and_carries_forward(self):
        dates = date_range(4)
        d0, d1, d2, d3 = dates
        stocks = {
            "000001.SZ": {
                "close": [10.0] * 4,
                "pre_close": [10.0] * 4,
                "amount": [100.0] * 4,
                "free_share": [100.0] * 4,
            }
        }
        margin = [
            {"trade_date": d0, "exchange_id": "SSE", "rzye": 1.0, "rzmre": 10.0,
             "rzche": 5.0, "rqye": 1.0, "rzrqye": 100.0},
            {"trade_date": d0, "exchange_id": "SZSE", "rzye": 2.0, "rzmre": 20.0,
             "rzche": 10.0, "rqye": 2.0, "rzrqye": 200.0},
            # Day 2 only has SSE: incomplete, must carry day 1 totals.
            {"trade_date": d1, "exchange_id": "SSE", "rzye": 9.0, "rzmre": 99.0,
             "rzche": 99.0, "rqye": 9.0, "rzrqye": 999.0},
            {"trade_date": d2, "exchange_id": "SSE", "rzye": 1.0, "rzmre": 12.0,
             "rzche": 6.0, "rqye": 1.0, "rzrqye": 110.0},
            {"trade_date": d2, "exchange_id": "SZSE", "rzye": 2.0, "rzmre": 22.0,
             "rzche": 12.0, "rqye": 2.0, "rzrqye": 210.0},
            {"trade_date": d3, "exchange_id": "SSE", "rzye": 1.0, "rzmre": 14.0,
             "rzche": 7.0, "rqye": 1.0, "rzrqye": 120.0},
            {"trade_date": d3, "exchange_id": "SZSE", "rzye": 2.0, "rzmre": 24.0,
             "rzche": 13.0, "rqye": 2.0, "rzrqye": 220.0},
        ]
        result = compute_market_aggregation(
            make_core(dates, stocks), make_context(d3, margin=margin)
        )
        self.assertEqual(result["series"]["marginTotal"], [300.0, 300.0, 320.0, 340.0])
        self.assertEqual(result["series"]["marginRzmre"], [30.0, 30.0, 34.0, 38.0])
        self.assertEqual(result["series"]["marginRzche"], [15.0, 15.0, 18.0, 20.0])
        self.assertEqual(result["margin"]["lag"], [False, True, False, False])
        self.assertEqual(result["meta"]["margin"]["latest_complete"], d3)
        self.assertEqual(result["meta"]["margin"]["carry_days"], 1)
        # mbr = 30 / (100千元 * 1000) * 100 = 0.03%
        self.assertAlmostEqual(result["series"]["mbr"][0], 0.03, places=12)
        self.assertTrue(all(value is None for value in result["series"]["mbChg20"]))

    def test_valuation_percentile_uses_ten_year_window(self):
        today = "20261229"
        stocks = {
            "000001.SZ": {
                "close": [10.0], "pre_close": [10.0], "amount": [100.0],
                "free_share": [100.0],
            }
        }
        valuation = []
        start = date(2024, 1, 1)
        for i in range(60):
            day = (start + timedelta(days=10 * i)).strftime("%Y%m%d")
            valuation.append({
                "trade_date": day,
                "pe_ttm": 10.0 + 0.1 * i,
                "pb": 2.0 - 0.01 * i,
            })
        valuation.append({"trade_date": today, "pe_ttm": 100.0, "pb": 0.5})
        # Far outside the 10-year look-back; must not affect the percentile.
        valuation.append({"trade_date": "20100101", "pe_ttm": 10000.0, "pb": 10000.0})
        result = compute_market_aggregation(
            make_core([today], stocks),
            make_context(today, indexValuation=valuation),
        )
        self.assertEqual(result["series"]["pe"], [100.0])
        self.assertEqual(result["series"]["pb"], [0.5])
        self.assertAlmostEqual(result["p"]["6.1pe"], 100.0, places=12)
        self.assertAlmostEqual(result["p"]["6.1pb"], 100.0 / 61.0, places=9)
        self.assertAlmostEqual(result["p_scoring"]["6.1pe"], 100.0, places=12)
        self.assertAlmostEqual(result["p_scoring"]["6.1pb"], 100.0 / 61.0, places=9)
        expected_v = 100.0 - (100.0 + 100.0 / 61.0) / 2.0
        self.assertAlmostEqual(result["scores"]["V"], round(expected_v * 10) / 10, places=9)
        indicator = next(item for item in result["indicators"] if item["id"] == "6.1")
        self.assertEqual(indicator["status"], "scored")
        self.assertAlmostEqual(indicator["percentile"], (100.0 + 100.0 / 61.0) / 2.0, places=9)

    def test_futures_basis_and_optional_amplitude_fields(self):
        dates = ["20260101", "20260102"]
        stocks = {
            "000001.SZ": {
                "close": [10.0, 10.0], "pre_close": [10.0, 10.0],
                "amount": [100.0, 100.0],
            }
        }
        index_daily = {
            "000300.SH": [
                {"trade_date": dates[0], "close": 3900.0, "pct_chg": 0.0,
                 "high": 4000.0, "low": 3800.0},
                {"trade_date": dates[1], "close": 3900.0, "pct_chg": 0.0,
                 "high": 3900.0, "low": 3900.0},
            ]
        }
        futures = {
            "basic": [{
                "ts_code": "IF2602.CFX", "name": "IF2602", "list_date": "20251201",
                "delist_date": "20260201", "multiplier": 300.0,
            }],
            "mapping": {
                "IF": [
                    {"ts_code": "IF.CFX", "trade_date": dates[0], "mapping_ts_code": "IF2602.CFX"},
                    {"ts_code": "IF.CFX", "trade_date": dates[1], "mapping_ts_code": "IF2602.CFX"},
                ]
            },
            "daily": {
                "IF2602.CFX": [
                    {"trade_date": dates[0], "close": 3800.0, "oi": 1.0},
                    {"trade_date": dates[1], "close": 3850.0, "oi": 2.0},
                ]
            },
        }
        result = compute_market_aggregation(
            make_core(dates, stocks),
            make_context(dates[1], indexDaily=index_daily, futures=futures),
        )
        expected_day0 = (3800.0 / 3900.0 - 1.0) * (365.0 / 31.0) * 100.0
        expected_day1 = (3850.0 / 3900.0 - 1.0) * (365.0 / 30.0) * 100.0
        self.assertAlmostEqual(result["series"]["basisAvg"][0], expected_day0, places=10)
        self.assertAlmostEqual(result["series"]["basisAvg"][1], expected_day1, places=10)
        self.assertAlmostEqual(result["futures_basis"]["byProduct"]["IF"][0], expected_day0, places=10)
        self.assertTrue(all(value is None for value in result["futures_basis"]["byProduct"]["IH"]))
        # The module supports amplitude when a future context supplies high/low.
        self.assertAlmostEqual(result["series"]["amp"][0], 200.0 / 3900.0 * 100.0, places=10)
        self.assertAlmostEqual(result["series"]["amp"][1], 0.0, places=12)

    def test_250_day_warmup_new_high_low_and_percentile(self):
        count = 251
        dates = date_range(count)
        close = [10.0 + 0.01 * i for i in range(count)]
        stocks = {
            "000001.SZ": {
                "close": close,
                "pre_close": [close[0]] + close[:-1],
                "amount": [100.0] * count,
                "free_share": [100.0] * count,
                "adj_factor": [1.0] * count,
            }
        }
        result = compute_market_aggregation(make_core(dates, stocks), None)
        series = result["series"]
        self.assertAlmostEqual(series["m20"][-1], 1.0)
        self.assertAlmostEqual(series["m60"][-1], 1.0)
        self.assertAlmostEqual(series["br5"][-1], 1.0)
        self.assertAlmostEqual(series["br20"][-1], 1.0)
        self.assertAlmostEqual(series["nhnl"][-2], 1.0)
        self.assertAlmostEqual(series["nhnl"][-1], 1.0)
        self.assertAlmostEqual(series["nhnl20"][-1], 2.0)
        self.assertAlmostEqual(result["p"]["2.3"], 100.0)
        self.assertAlmostEqual(result["p_history"]["2.3"][-1], 100.0)
        self.assertTrue(result["meta"]["warmup_complete"])
        self.assertFalse(result["meta"]["percentile_window_complete"])
        self.assertFalse(result["meta"]["full_history_target_met"])
        self.assertEqual(result["scores"], compute_scores(result["p_scoring"]))

    def test_integration_with_market_scoring_and_fallback_isolation(self):
        count = 12
        dates = date_range(count)
        close = [10.0 * (1.01 ** i) for i in range(count)]
        stocks = {
            "000001.SZ": {
                "close": close,
                "pre_close": [close[0]] + close[:-1],
                "amount": [100.0 * (i + 1) for i in range(count)],
                "free_share": [100.0] * count,
                "adj_factor": [1.0] * count,
            }
        }
        result = compute_market_aggregation(make_core(dates, stocks), None)
        self.assertIsNone(result["p"]["1.1"])  # E needs 20 prior days
        self.assertEqual(result["p_scoring"]["1.1"], 50.0)  # legacy display fallback only
        self.assertIsNotNone(result["p"]["1.2"])
        self.assertAlmostEqual(result["p"]["1.2"], 100.0)
        self.assertAlmostEqual(result["p_scoring"]["1.2"], 100.0)
        self.assertAlmostEqual(result["p"]["2.5"], 75.0)
        self.assertEqual(result["scores"], compute_scores(result["p_scoring"]))
        self.assertAlmostEqual(result["scores"]["T"], 58.8)
        self.assertAlmostEqual(result["scores"]["F"], 58.3)
        self.assertIn("1.2", result["coverage"]["legacy_p"]["available_keys"])
        self.assertIn("1.1", result["coverage"]["legacy_p"]["missing"])
        score_inputs = result["coverage"]["score_inputs"]["T"]
        self.assertGreater(score_inputs["available"], 0)
        self.assertLess(score_inputs["available"], score_inputs["total"])
        self.assertFalse(result["scores_reliable"])
        self.assertTrue(result["coverage"]["low_coverage"])

    def test_lhb_5_5_rebuilds_node_sums_dedupe_and_percentile(self):
        count = 40
        dates = date_range(count)
        stocks = {
            "000001.SZ": {
                "close": [10.0] * count,
                "pre_close": [10.0] * count,
                "amount": [100.0] * count,
            }
        }
        payload = {
            "000001.SZ": [
                {"exalter": "机构专用", "net_buy": 100.0, "buy": 200.0, "sell": 100.0},
                # Exact duplicate must be removed by the legacy dedupe key.
                {"exalter": "机构专用", "net_buy": 100.0, "buy": 200.0, "sell": 100.0},
                {"exalter": "某营业部", "net_buy": -50.0, "buy": 50.0, "sell": 100.0},
            ],
            "000002.SZ": [
                {"exalter": "机构专用席位", "net_buy": 10.0, "buy": 20.0, "sell": 10.0},
            ],
            "000003.SZ": [
                # net_buy missing -> legacy falls back to buy - sell = 20.
                {"exalter": "某营业部", "buy": 30.0, "sell": 10.0},
            ],
            "830001.BJ": [
                # Non SH/SZ rows are ignored.
                {"exalter": "机构专用", "net_buy": 999999.0, "buy": 1000000.0, "sell": 1.0},
            ],
        }
        top_inst = {day: payload for day in dates}
        events = {
            "meta": {"asOf": dates[-1], "eventDates": list(dates)},
            "topInstByDate": top_inst,
        }
        core = make_core(dates, stocks)
        result = compute_market_aggregation(core, None, events=events)
        series = result["series"]
        # Per day: institution 100, all rows 100-50+10+20 = 80, unique 4 rows.
        self.assertTrue(all(value == 110.0 for value in series["lhbInstNet"]))
        self.assertTrue(all(value == 80.0 for value in series["lhbAllNet"]))
        self.assertTrue(all(value == 4.0 for value in series["lhbRows"]))
        self.assertAlmostEqual(series["inst20"][19], 2200.0)
        self.assertAlmostEqual(series["all20"][19], 1600.0)
        self.assertAlmostEqual(series["inst20"][-1], 2200.0)
        self.assertAlmostEqual(series["instDelta"][-1], 0.0)
        self.assertAlmostEqual(result["p_extended"]["5.5"], 100.0)
        self.assertAlmostEqual(result["indicator_percentiles"]["5.5"], 100.0)
        indicator = next(item for item in result["indicators"] if item["id"] == "5.5")
        self.assertEqual(indicator["status"], "scored")
        self.assertAlmostEqual(indicator["raw_value"], 2200.0)
        self.assertEqual(result["meta"]["lhb"]["provided"], True)
        self.assertEqual(result["meta"]["lhb"]["status"], "complete")
        self.assertEqual(result["meta"]["lhb"]["coveredDates"], count)
        self.assertEqual(result["meta"]["lhb"]["requiredDates"], count)
        self.assertEqual(result["meta"]["lhb"]["inst20Finite"], 21)
        self.assertTrue(result["meta"]["lhb"]["percentileAvailable"])
        # 5.5 is display-only and must not change T/H/F/V/R.
        no_events = compute_market_aggregation(core, None)
        self.assertEqual(result["scores"], no_events["scores"])
        self.assertNotIn("5.5", result["p_scoring"])

        # The same rows are also accepted via context.lhb.
        context = make_context(
            dates[-1],
            lhb={"topInstByDate": top_inst, "meta": {"asOf": dates[-1], "eventDates": list(dates)}},
        )
        via_context = compute_market_aggregation(core, context)
        self.assertEqual(via_context["series"]["inst20"], series["inst20"])
        self.assertEqual(via_context["meta"]["lhb"]["source"], "context.lhb")

    def test_lhb_missing_or_short_events_return_none_with_coverage(self):
        count = 40
        dates = date_range(count)
        stocks = {
            "000001.SZ": {
                "close": [10.0] * count,
                "pre_close": [10.0] * count,
                "amount": [100.0] * count,
            }
        }
        core = make_core(dates, stocks)
        payload = {
            "000001.SZ": [
                {"exalter": "机构专用", "net_buy": 100.0, "buy": 200.0, "sell": 100.0},
            ]
        }

        missing = compute_market_aggregation(core, None)
        self.assertTrue(all(value is None for value in missing["series"]["lhbInstNet"]))
        self.assertTrue(all(value is None for value in missing["series"]["inst20"]))
        self.assertIsNone(missing["p_extended"]["5.5"])
        self.assertFalse(missing["meta"]["lhb"]["provided"])
        self.assertEqual(missing["meta"]["lhb"]["status"], "missing")
        self.assertFalse(missing["meta"]["lhb"]["percentileAvailable"])
        self.assertIn("5.5", missing["coverage"]["extended_p"]["missing"])
        indicator = next(item for item in missing["indicators"] if item["id"] == "5.5")
        self.assertEqual(indicator["status"], "missing")
        self.assertIsNone(indicator["percentile"])
        self.assertIn("未提供 events", indicator["reason"])
        self.assertNotIn("5.5", missing["p_scoring"])

        # Only the last 25 of 40 core dates are covered.  inst20 becomes
        # available for 6 days (indices 34..39) but a percentile needs 10.
        partial_days = dates[-25:]
        partial = compute_market_aggregation(
            core,
            None,
            events={
                "meta": {"asOf": dates[-1], "eventDates": partial_days},
                "topInstByDate": {day: payload for day in partial_days},
            },
        )
        self.assertIsNone(partial["series"]["lhbInstNet"][0])
        self.assertIsNotNone(partial["series"]["lhbInstNet"][-1])
        self.assertEqual(partial["meta"]["lhb"]["status"], "partial")
        self.assertEqual(partial["meta"]["lhb"]["coveredDates"], 25)
        self.assertEqual(partial["meta"]["lhb"]["requiredDates"], 40)
        self.assertEqual(partial["meta"]["lhb"]["inst20Finite"], 6)
        self.assertFalse(partial["meta"]["lhb"]["percentileAvailable"])
        self.assertIsNone(partial["p_extended"]["5.5"])
        indicator = next(item for item in partial["indicators"] if item["id"] == "5.5")
        self.assertEqual(indicator["status"], "missing")
        self.assertIn("25/40", indicator["reason"])
        self.assertNotIn("5.5", partial["p_scoring"])

    def test_membership_industry_records_replace_proxy_at_asof(self):
        dates = date_range(3, start=date(2026, 12, 25))
        a, b = "000001.SZ", "000002.SZ"
        stocks = {
            a: {
                "close": [10.0, 11.0, 12.1],
                "pre_close": [10.0, 10.0, 11.0],
                "amount": [100.0, 200.0, 300.0],
                "free_share": [10.0, 10.0, 10.0],
            },
            b: {
                "close": [20.0, 19.0, 20.9],
                "pre_close": [20.0, 20.0, 19.0],
                "amount": [50.0, 60.0, 70.0],
                "free_share": [20.0, 20.0, 20.0],
            },
        }
        info = {
            a: {"name": "甲", "industry": "旧行业A"},
            b: {"name": "乙", "industry": "旧行业B"},
        }
        core = make_core(dates, stocks, info=info)
        membership = {
            "meta": {"asOf": dates[-1]},
            "industryRecords": [
                # Expired record for A must not win.
                {"ts_code": a, "l1_name": "旧申万", "l2_name": "", "in_date": "20200101",
                 "out_date": "20251231", "is_new": "N"},
                # Current A record at asOf 20261227.
                {"ts_code": a, "l1_name": "申万甲", "l2_name": "", "in_date": "20260101",
                 "out_date": "", "is_new": "Y"},
                # Future A record must not be selected at asOf 20261227.
                {"ts_code": a, "l1_name": "未来行业", "l2_name": "", "in_date": "20270101",
                 "out_date": "", "is_new": "Y"},
                {"ts_code": b, "l1_name": "申万乙", "l2_name": "", "in_date": "20240101",
                 "out_date": "", "is_new": "Y"},
            ],
            "conceptMembersRecent": {},
        }
        result = compute_market_aggregation(core, None, membership=membership)
        industry = result["meta"]["industry"]
        self.assertEqual(industry["source"], "membership.industryRecords")
        self.assertFalse(industry["degraded"])
        self.assertEqual(industry["asOf"], dates[-1])
        self.assertEqual(industry["activeStocks"], 2)
        self.assertEqual(industry["mappedStocks"], 2)
        # A has 300/370 of turnover and its membership L1 is 申万甲, not the
        # old stockInfo proxy 旧行业A and not the future record.
        self.assertEqual(result["series"]["topIndustry"][-1], "申万甲")
        self.assertAlmostEqual(result["series"]["maxIndShare"][-1], 300.0 / 370.0, places=12)
        indicator = next(item for item in result["indicators"] if item["id"] == "5.2")
        self.assertIn("membership.industryRecords", indicator["note"])

        # Without membership the legacy proxy is retained and flagged degraded.
        fallback = compute_market_aggregation(core, None)
        self.assertEqual(fallback["meta"]["industry"]["source"], "stockInfo.industry_fallback")
        self.assertTrue(fallback["meta"]["industry"]["degraded"])
        self.assertEqual(fallback["series"]["topIndustry"][-1], "旧行业A")

        # A membership file with no record active at asOf also degrades.
        inactive = {
            "meta": {"asOf": dates[-1]},
            "industryRecords": [
                {"ts_code": a, "l1_name": "旧申万", "in_date": "20200101",
                 "out_date": "20251231", "is_new": "N"},
                {"ts_code": b, "l1_name": "未来行业", "in_date": "20270101",
                 "out_date": "", "is_new": "Y"},
            ],
        }
        inactive_result = compute_market_aggregation(core, None, membership=inactive)
        self.assertEqual(inactive_result["meta"]["industry"]["source"], "stockInfo.industry_fallback")
        self.assertTrue(inactive_result["meta"]["industry"]["degraded"])
        self.assertEqual(inactive_result["series"]["topIndustry"][-1], "旧行业A")


if __name__ == "__main__":
    unittest.main()
