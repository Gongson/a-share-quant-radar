import math
import unittest

import numpy as np
import pandas as pd

from pipeline.preprocess import (
    group_percentile,
    group_zscore,
    log_return,
    mad_winsorize,
    neutralize_by_group,
    percentile_rank,
    rolling_percentile_rank,
    zscore,
)


class LogReturnTests(unittest.TestCase):
    def test_single_period_log_return(self):
        out = log_return([100, 110, 121], 1)
        self.assertTrue(math.isclose(out.iloc[1], math.log(1.10), rel_tol=1e-12))
        self.assertTrue(math.isclose(out.iloc[2], math.log(1.10), rel_tol=1e-12))
        self.assertTrue(pd.isna(out.iloc[0]))

    def test_multi_period_return_does_not_fill_missing(self):
        out = log_return([100, 105, 121, 127.05], 2)
        self.assertTrue(pd.isna(out.iloc[0]))
        self.assertTrue(pd.isna(out.iloc[1]))
        self.assertTrue(math.isclose(out.iloc[2], math.log(1.21), rel_tol=1e-12))
        self.assertTrue(math.isclose(out.iloc[3], math.log(1.21), rel_tol=1e-12))
        missing_two_back = log_return([100, np.nan, 121, 127.05], 2)
        self.assertTrue(pd.isna(missing_two_back.iloc[3]))

    def test_future_change_does_not_alter_past(self):
        a = log_return([100, 105, 110, 115], 1)
        b = log_return([100, 105, 110, 999], 1)
        self.assertTrue(np.allclose(a.iloc[:3], b.iloc[:3], equal_nan=True))


class CrossSectionTests(unittest.TestCase):
    def test_midrank_and_missing(self):
        out = percentile_rank([10, 10, 20, np.nan], higher_is_better=True)
        self.assertAlmostEqual(out.iloc[0], 100 / 3)
        self.assertAlmostEqual(out.iloc[1], 100 / 3)
        self.assertAlmostEqual(out.iloc[2], 250 / 3)
        self.assertTrue(pd.isna(out.iloc[3]))

    def test_inverse_and_single_value(self):
        out = percentile_rank([10, 20, 30], higher_is_better=False)
        self.assertAlmostEqual(out.iloc[0], 250 / 3)
        self.assertEqual(out.iloc[1], 50.0)
        self.assertAlmostEqual(out.iloc[2], 50 / 3)
        self.assertEqual(percentile_rank([1], min_count=1).iloc[0], 50.0)

    def test_group_percentile_isolated_by_date(self):
        frame = pd.DataFrame({
            "date": ["d1"] * 3 + ["d2"] * 3,
            "value": [1, 2, 3, 100, 200, 300],
        })
        out = group_percentile(frame, "value", ["date"])
        self.assertAlmostEqual(out.iloc[2], 250 / 3)
        self.assertAlmostEqual(out.iloc[5], 250 / 3)
        self.assertAlmostEqual(out.iloc[0], 50 / 3)

    def test_mad_winsorizes_tail(self):
        x = list(range(0, 21)) + [1000]
        out = mad_winsorize(x, k=3, min_count=5)
        self.assertLess(out.max(), 1000)
        self.assertGreaterEqual(out.min(), 0)
        self.assertEqual(out.iloc[:21].tolist(), x[:21])

    def test_constant_zscore_is_missing(self):
        out = zscore([5, 5, 5, 5])
        self.assertTrue(out.isna().all())

    def test_group_zscore(self):
        frame = pd.DataFrame({"g": ["a", "a", "a", "b", "b", "b"], "v": [1, 2, 3, 10, 20, 30]})
        out = group_zscore(frame, "v", ["g"])
        self.assertTrue(math.isclose(out.iloc[0], out.iloc[3], rel_tol=1e-12))


class HistoryTests(unittest.TestCase):
    def test_rolling_percentile_includes_current_only(self):
        s = pd.Series([1, 2, 3, 4, 5, 6], dtype=float)
        out = rolling_percentile_rank(s, window=3, min_periods=3)
        self.assertTrue(out.iloc[:2].isna().all())
        self.assertAlmostEqual(out.iloc[2], 250 / 3)
        self.assertAlmostEqual(out.iloc[3], 250 / 3)
        low = rolling_percentile_rank(pd.Series([5, 4, 3, 2, 1], dtype=float), window=3, min_periods=3)
        self.assertAlmostEqual(low.iloc[2], 50 / 3)
        self.assertAlmostEqual(low.iloc[3], 50 / 3)


class NeutralizationTests(unittest.TestCase):
    def test_group_demean(self):
        values = pd.Series([1, 2, 3, 10, 12])
        groups = pd.Series(["a", "a", "a", "b", "b"])
        resid = neutralize_by_group(values, groups, min_count=3)
        self.assertAlmostEqual(resid[:3].mean(), 0.0)
        self.assertTrue(pd.isna(resid.iloc[4]))  # b has only 2 valid rows

    def test_ols_residual_orthogonal_to_control(self):
        x = np.array([0, 1, 2, 3, 4, 5, 6, 7], dtype=float)
        y = 2.0 * x + 1.0 + np.array([0.1, -0.1, 0.05, -0.05, 0.1, -0.1, 0.05, -0.05])
        values = pd.Series(y)
        groups = pd.Series(["a"] * 8)
        controls = pd.DataFrame({"x": x})
        resid = neutralize_by_group(values, groups, controls=controls, min_count=3)
        self.assertLess(abs(float(np.dot(resid, x))), 1e-10)
        self.assertLess(abs(float(resid.mean())), 1e-10)

    def test_isolated_by_group(self):
        values = pd.Series([1, 2, 10, 14])
        groups = pd.Series(["a", "a", "b", "b"])
        resid = neutralize_by_group(values, groups, min_count=2)
        self.assertAlmostEqual(resid.iloc[0], -0.5)
        self.assertAlmostEqual(resid.iloc[2], -2.0)


if __name__ == "__main__":
    unittest.main()
