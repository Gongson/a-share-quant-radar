import math
import unittest

import numpy as np
import pandas as pd

from pipeline.base_panel import build_daily_panel, panel_from_theme_snapshot


def sample_raw():
    rows = []
    for code, start in (("000001.SZ", 10.0), ("600000.SH", 100.0)):
        for i, close in enumerate([start, start * 1.1, start * 1.21, start * 1.331]):
            rows.append({
                "ts_code": code, "trade_date": f"2026010{i + 1}", "close": close,
                "open": close, "high": close * 1.02, "low": close * 0.98, "pre_close": close,
                "vol": 100.0, "amount": 1000.0 + i, "adj_factor": 1.0 if code.endswith("SZ") else 2.0,
                "free_share": 100.0, "turnover_rate_f": 2.0, "pb": 1.0, "pe_ttm": 10.0,
            })
    return pd.DataFrame(rows)


class BasePanelTests(unittest.TestCase):
    def test_adjusted_log_return_and_ffmc_units(self):
        panel = build_daily_panel(sample_raw())
        a = panel[panel.ts_code == "000001.SZ"].reset_index(drop=True)
        b = panel[panel.ts_code == "600000.SH"].reset_index(drop=True)
        self.assertTrue(pd.isna(a.loc[0, "ret_1d"]))
        self.assertAlmostEqual(a.loc[1, "ret_1d"], math.log(1.1), places=12)
        self.assertAlmostEqual(a.loc[3, "ret_3"], math.log(1.331), places=12)
        # B has a 2x adjustment factor; returns must be invariant to that factor.
        self.assertAlmostEqual(b.loc[3, "ret_3"], math.log(1.331), places=12)
        self.assertEqual(a.loc[0, "ffmc"], 0.1)
        self.assertEqual(a.loc[0, "adj_close"], 10.0)
        self.assertEqual(b.loc[0, "adj_close"], 200.0)

    def test_no_cross_security_shift(self):
        panel = build_daily_panel(sample_raw())
        for code in ("000001.SZ", "600000.SH"):
            first = panel[panel.ts_code == code].iloc[0]
            self.assertTrue(pd.isna(first["ret_1d"]))
            self.assertTrue(pd.isna(first["ret_3"]))

    def test_explicit_suspension_invalidates_spanning_returns(self):
        raw = sample_raw()
        raw.loc[(raw.ts_code == "000001.SZ") & (raw.trade_date == "20260103"), "amount"] = 0.0
        panel = build_daily_panel(raw)
        a = panel[panel.ts_code == "000001.SZ"].reset_index(drop=True)
        self.assertTrue(a.loc[2, "is_suspended"])
        self.assertTrue(pd.isna(a.loc[2, "ret_1d"]))
        self.assertTrue(pd.isna(a.loc[3, "ret_1d"]))
        self.assertTrue(a[["ret_3", "ret_5", "ret_10", "ret_20", "ret_60"]].iloc[-1].isna().all())
        b = panel[panel.ts_code == "600000.SH"].reset_index(drop=True)
        self.assertAlmostEqual(b.loc[3, "ret_3"], math.log(1.331), places=12)

    def test_missing_fields_are_not_filled_and_duplicates_are_removed(self):
        raw = sample_raw()
        raw["turnover_rate_f"] = np.nan
        raw.loc[len(raw)] = raw.iloc[-1].to_dict()
        panel = build_daily_panel(raw)
        self.assertEqual(len(panel), 8)
        self.assertTrue(panel["turnover_rate_f"].isna().all())
        self.assertTrue(panel["turnover_5"].isna().all())
        self.assertTrue(panel["adv_med_20"].isna().all())

    def test_twenty_day_shared_factors(self):
        rows = []
        for i in range(21):
            close = 10.0 * (1.01 ** i)
            rows.append({
                "ts_code": "000001.SZ", "trade_date": f"2026{i:04d}"[-8:], "close": close,
                "high": close * 1.01, "low": close * 0.99, "open": close,
                "amount": float(i + 1), "adj_factor": 1.0, "free_share": 1000.0,
                "turnover_rate_f": 2.0,
            })
        panel = build_daily_panel(pd.DataFrame(rows))
        last = panel.iloc[-1]
        self.assertAlmostEqual(last["adv_med_20"], 11.5)
        self.assertAlmostEqual(last["er_20"], 1.0, places=10)
        self.assertAlmostEqual(last["dd_20"], 0.0, places=12)
        self.assertFalse(pd.isna(last["rv_20"]))
        self.assertAlmostEqual(last["ret_20"], 20 * math.log(1.01), places=10)

    def test_theme_adapter_preserves_columns(self):
        snapshot = {"marketDays": {
            "20260102": {
                "codes": ["000001.SZ"], "close": np.array([10.0]), "amount": np.array([1000.0]),
                "free_share": np.array([1000.0]), "adj_factor": np.array([1.0]),
            }
        }}
        raw = panel_from_theme_snapshot(snapshot)
        panel = build_daily_panel(raw)
        self.assertEqual(len(panel), 1)
        self.assertEqual(panel.loc[0, "ts_code"], "000001.SZ")
        self.assertAlmostEqual(panel.loc[0, "adj_close"], 10.0)


if __name__ == "__main__":
    unittest.main()
