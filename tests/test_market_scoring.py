import unittest

from pipeline.market_scoring import (
    compute_scores,
    decorate_scores,
    describe_state,
    grade_metric,
    market_risk_gate,
)


class MarketScoringTests(unittest.TestCase):
    def test_missing_percentiles_fall_back_to_legacy_50(self):
        scores = compute_scores({})
        self.assertEqual(scores, {"T": 50.0, "H": 50.0, "F": 50.0, "V": 50.0, "R": 50.0})

    def test_all_high_pct(self):
        p = {k: 100 for k in ("1.1", "1.2", "1.3", "1.4", "2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "2.7",
                              "3.1d", "3.1l", "3.2", "4.1", "4.2a", "4.2f", "4.3", "4.4", "4.5a",
                              "5.1", "5.2", "5.3r", "5.3t", "5.4", "6.1pe", "6.1pb")}
        scores = compute_scores(p)
        self.assertEqual(scores["T"], 100.0)
        self.assertEqual(scores["H"], 25.0)
        self.assertEqual(scores["F"], 100.0)
        self.assertEqual(scores["V"], 0.0)
        self.assertEqual(scores["R"], 100.0)

    def test_all_low_pct_and_health_inversion(self):
        p = {k: 0 for k in ("1.1", "1.2", "1.3", "1.4", "2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "2.7",
                            "3.1d", "3.1l", "3.2", "4.1", "4.2a", "4.2f", "4.3", "4.4", "4.5a",
                            "5.1", "5.2", "5.3r", "5.3t", "5.4", "6.1pe", "6.1pb")}
        scores = compute_scores(p)
        self.assertEqual(scores["T"], 0.0)
        self.assertEqual(scores["H"], 75.0)
        self.assertEqual(scores["F"], 0.0)
        self.assertEqual(scores["V"], 100.0)
        self.assertEqual(scores["R"], 0.0)

    def test_legacy_state_boundaries(self):
        self.assertEqual(describe_state(60, 60)["quadrant"], "highT_highH")
        self.assertEqual(describe_state(60, 50)["quadrant"], "highT_midH")
        self.assertEqual(describe_state(60, 40)["quadrant"], "highT_lowH")
        self.assertEqual(describe_state(40, 60)["quadrant"], "lowT_highH")
        self.assertEqual(describe_state(40, 50)["quadrant"], "lowT_midH")
        self.assertEqual(describe_state(40, 40)["quadrant"], "lowT_lowH")
        self.assertEqual(describe_state(50, 50)["quadrant"], "mid")

    def test_grade_metric(self):
        self.assertEqual(grade_metric("T", 80)["state"], "过热")
        self.assertEqual(grade_metric("F", 60)["state"], "脆弱偏高")
        self.assertEqual(grade_metric("V", 20)["state"], "安全垫偏薄")
        self.assertEqual(grade_metric("R", 39.9)["state"], "低波/自满")

    def test_decorate_keeps_five_scores(self):
        out = decorate_scores({"T": 60, "H": 40, "F": 20, "V": 70, "R": 50})
        self.assertEqual(list(out), ["T", "H", "F", "V", "R"])
        self.assertEqual(out["T"]["label"], "情绪温度")

    def test_prototype_risk_gate_does_not_sum_into_stock_score(self):
        perms = {
            "allow_mid": market_risk_gate({"T": 50, "H": 50, "F": 50})["permission"],
            "allow_strong": market_risk_gate({"T": 70, "H": 70, "F": 50})["permission"],
            "watch_hot_narrow": market_risk_gate({"T": 70, "H": 30, "F": 50})["permission"],
            "watch_cold_mid": market_risk_gate({"T": 30, "H": 50, "F": 50})["permission"],
            "avoid_bottom": market_risk_gate({"T": 30, "H": 30, "F": 50})["permission"],
            "avoid_extreme_fragility": market_risk_gate({"T": 70, "H": 70, "F": 80})["permission"],
            "watch_high_fragility": market_risk_gate({"T": 70, "H": 70, "F": 75})["permission"],
        }
        self.assertEqual(perms["allow_mid"], "可执行")
        self.assertEqual(perms["allow_strong"], "可执行")
        self.assertEqual(perms["watch_hot_narrow"], "仅观察")
        self.assertEqual(perms["watch_cold_mid"], "仅观察")
        self.assertEqual(perms["avoid_bottom"], "回避")
        self.assertEqual(perms["avoid_extreme_fragility"], "回避")
        self.assertEqual(perms["watch_high_fragility"], "仅观察")


if __name__ == "__main__":
    unittest.main()
