import copy
import math
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from pipeline.base_panel import build_daily_panel, panel_from_unified_snapshot
from pipeline.industry_layer import (
    THEME_EXCLUDE_RE,
    _industry_maps_for_dates,
    compute_industry_layer,
    select_directions,
)


ROOT = Path(__file__).resolve().parent.parent
INDUSTRY_IDS = (
    [f"1.{i}" for i in range(1, 8)]
    + [f"2.{i}" for i in range(1, 8)]
    + [f"3.{i}" for i in range(1, 8)]
    + [f"4.{i}" for i in range(1, 10)]
    + [f"5.{i}" for i in range(1, 7)]
    + [f"6.{i}" for i in range(1, 8)]
)


def make_synthetic_snapshot(
    days=30,
    groups=10,
    per_group=20,
    include_flow=True,
    include_limits=True,
    duplicate_concept=False,
):
    """Deterministic synthetic core_market + membership snapshots.

    Group g has a higher drift than group g+1, and its amount share rises.
    Group 0 also gets a small limit-up pulse on the last two sessions so the
    relay / ecology branch is covered.  All fields use the unified columnar
    snapshot shape consumed by base_panel.panel_from_unified_snapshot.
    """
    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-01-05", periods=days)]
    codes = []
    group_of = []
    for g in range(groups):
        for j in range(per_group):
            codes.append(f"{g * 100 + j + 1:06d}.SZ")
            group_of.append(g)
    n = len(codes)

    prices = np.full(n, 10.0, dtype=float)
    market_days = {}
    for t, day in enumerate(dates):
        close = np.empty(n, dtype=float)
        pre_close = np.empty(n, dtype=float)
        for i, g in enumerate(group_of):
            pre_close[i] = prices[i]
            drift = 0.022 - 0.002 * g
            noise = 0.0005 * math.sin((t + 1) * 0.7 + i * 0.31)
            prices[i] = prices[i] * math.exp(drift + noise)
            close[i] = prices[i]
        # Stronger groups (lower g) also gain amount share and big-order inflow.
        amount = np.array([
            100000.0 * math.exp(0.01 * ((groups - 1) / 2.0 - g) * (t + 1))
            for g in group_of
        ], dtype=float)
        ratio = np.array([
            0.03 * ((groups - 1) / 2.0 - g) / ((groups - 1) / 2.0) for g in group_of
        ])
        flow = ratio * amount / 10.0  # amount is 千元, flow is 万元
        if not include_flow:
            flow = np.full(n, np.nan)
        adj_factor = np.array([2.0 if g == 0 else 1.0 for g in group_of], dtype=float)
        limits = {}
        if include_limits:
            if t == days - 1:
                for j in range(0, 3):
                    limits[codes[j]] = [{"limit": "U", "limit_times": 2.0}]
                limits[codes[3]] = [{"limit": "Z", "limit_times": 0.0}]
            elif t == days - 2:
                for j in range(0, 2):
                    limits[codes[j]] = [{"limit": "U", "limit_times": 1.0}]
        block = {
            "codes": list(codes),
            "trade_date": day,
            "open": close * 0.999,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "pre_close": pre_close,
            "vol": amount / 10.0,
            "amount": amount,
            "adj_factor": adj_factor,
            "turnover_rate_f": np.full(n, 2.0),
            "free_share": np.full(n, 1000.0),
            "circ_mv": close * 1000.0,
            "pe_ttm": np.full(n, 15.0),
            "pb": np.full(n, 2.0),
            "moneyflow_net_large": flow,
        }
        if include_limits:
            block["limits"] = limits
        market_days[day] = block

    stock_info = {}
    industry_records = []
    for i, code in enumerate(codes):
        g = group_of[i]
        stock_info[code] = {
            "name": f"G{g}S{i % per_group}", "list_date": "20200101",
            "market": "主板", "industry": f"行业{g}",
        }
        industry_records.append({
            "ts_code": code, "l1_name": f"行业{g}", "l2_name": f"子行业{g}",
            "in_date": "20200101", "out_date": "", "is_new": "Y",
        })
    concepts = [{"ts_code": f"BK{g:04d}.DC", "name": f"概念{g}"} for g in range(groups)]
    recent_dates = dates[-25:]
    concept_members = {day: {} for day in recent_dates}
    for g in range(groups):
        members = [codes[i] for i, gg in enumerate(group_of) if gg == g]
        for day in recent_dates:
            concept_members[day][f"BK{g:04d}.DC"] = list(members)
    if duplicate_concept:
        concepts.append({"ts_code": "BK9999.DC", "name": "概念0重复"})
        for day in recent_dates:
            concept_members[day]["BK9999.DC"] = list(concept_members[day]["BK0000.DC"])

    core = {
        "meta": {
            "asOf": dates[-1], "generatedAt": "2026-02-01T07:00:00+08:00",
            "dates": dates, "historyDays": len(dates),
            "amountUnit": "千元", "moneyflowUnit": "万元",
        },
        "stockInfo": stock_info,
        "marketDays": market_days,
    }
    membership = {
        "meta": {
            "asOf": dates[-1], "generatedAt": "2026-02-01T07:00:00+08:00",
            "recentDates": recent_dates, "conceptCount": len(concepts),
            "industryRecordCount": len(industry_records),
        },
        "conceptList": concepts,
        "industryRecords": industry_records,
        "conceptMembersRecent": concept_members,
    }
    return core, membership


class IndustryLayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core, cls.membership = make_synthetic_snapshot()
        cls.result = compute_industry_layer(
            cls.core, cls.membership, generated_at="2026-02-01T07:00:00+08:00"
        )

    def test_43_indicators_present_with_valid_status_and_no_fake_scores(self):
        self.assertEqual(len(INDUSTRY_IDS), 43)
        self.assertEqual(len(set(INDUSTRY_IDS)), 43)
        self.assertGreater(len(self.result["baskets"]), 0)
        for basket in self.result["baskets"]:
            inds = basket["indicators"]
            self.assertEqual(len(inds), 43)
            self.assertEqual([i["id"] for i in inds], INDUSTRY_IDS)
            counts = {}
            for ind in inds:
                counts[ind["cat"]] = counts.get(ind["cat"], 0) + 1
                self.assertIn(ind["status"], {"scored", "missing", "not_applicable", "info"})
                if ind["status"] in ("missing", "not_applicable"):
                    self.assertIsNone(ind["score"])
                    self.assertIsNone(ind["score_0_100"])
                if ind["status"] == "scored":
                    self.assertIsNotNone(ind["score"])
                if ind["theme_only"] and basket["type"] != "concept":
                    self.assertEqual(ind["status"], "not_applicable")
                    self.assertFalse(ind["applicable"])
                self.assertTrue(ind["note"])
                self.assertIn("raw_value", ind)
                self.assertIn("raw_values", ind)
            self.assertEqual(counts, {"relative": 7, "breadth": 7, "attention": 7,
                                      "leadership": 9, "persistence": 6, "risk": 7})

    def test_full_history_scores_and_direction_layer(self):
        result = self.result
        self.assertTrue(result["quality"]["history_sufficient"])
        self.assertEqual(result["summary"]["history_days"], 30)
        self.assertEqual(result["summary"]["recent_days"], 25)

        top = next(b for b in result["baskets"] if b["id"] == "l1:行业0")
        self.assertTrue(top["reliable"])
        self.assertEqual(top["state"], "确认热点")
        self.assertIsNotNone(top["Hot"])
        self.assertIsNotNone(top["C"])
        self.assertIsNotNone(top["DirScore100"])
        self.assertEqual(top["coverage"]["indicators"]["missing"], 0)
        self.assertEqual(top["coverage"]["indicators"]["ratio"], 1.0)
        self.assertEqual(top["coverage"]["indicators"]["total"], 43)
        for key in ("R", "B", "A", "L", "P"):
            self.assertIsNotNone(top["S"][key])
        self.assertTrue(all(
            ind["status"] in ("scored", "info") for ind in top["indicators"]
            if ind["applicable"]
        ))
        self.assertEqual(len(top["members"]), 20)
        self.assertEqual(top["n_eff"], 20)
        self.assertEqual(top["coverage"]["indicators"]["scored"] + top["coverage"]["indicators"]["info"], 36)

        # Direction selection respects every hard rule.
        selected = result["selected"]
        self.assertTrue(1 <= len(selected) <= 5)
        self.assertLess(len(selected), 5)  # only the three strongest groups qualify
        prev = math.inf
        for item in selected:
            self.assertIn(item["type"], {"industry_l1", "industry_l2", "concept"})
            self.assertIn(item["state"], ("确认热点", "观察 / 升温"))
            if item["type"] == "concept":
                self.assertTrue(item["is_primary"])
            self.assertGreaterEqual(item["n_eff"], 15)
            self.assertGreaterEqual(item["member_count"], 15)
            self.assertLessEqual(item["DirScore100"], prev)
            self.assertGreaterEqual(item["DirScore100"], 0.0)
            self.assertLessEqual(item["DirScore100"], 100.0)
            prev = item["DirScore100"]
            for comp_key in ("emotion", "funds", "concentration", "risk_safety"):
                self.assertGreaterEqual(item["components"][comp_key], 0.0)
                self.assertLessEqual(item["components"][comp_key], 1.0)
            self.assertEqual(item["admission"]["sentiment"], item["components"]["emotion"] * 100)
            self.assertGreaterEqual(item["admission"]["risk_safety"], 0.0)
        for entry in result["overlap_audit"]:
            if entry["selected"]:
                self.assertLess(entry["max_overlap"], 0.5)
            else:
                self.assertTrue(entry["exclusion_reasons"])
        self.assertEqual(
            {p["id"] for p in result["selected"]},
            set(result["direction_members"].keys()),
        )
        self.assertTrue(all(len(v) >= 15 for v in result["direction_members"].values()))
        # Every non-selected basket has an explicit exclusion reason.
        self.assertEqual(
            len(result["excluded"]),
            len(result["baskets"]) - len(result["selected"]),
        )
        for item in result["excluded"]:
            self.assertTrue(item["exclusion_reasons"])

    def test_direction_l1_l2_concept_overlap_dedup(self):
        # l1:行业0, l2:行业0|子行业0 and 概念0 share identical members.
        ids = {"l1:行业0", "l2:行业0|子行业0", "BK0000.DC"}
        group = [b for b in self.result["baskets"] if b["id"] in ids]
        self.assertEqual(len(group), 3)
        selected_in_group = [b for b in group if b["selected"]]
        self.assertEqual(len(selected_in_group), 1)
        for b in group:
            if not b["selected"]:
                self.assertIn("overlap>=0.5", ";".join(b["exclusion_reasons"]))
        self.assertTrue(self.result["overlapAudit"])
        self.assertEqual(self.result["overlapAudit"], self.result["overlap_audit"])
        # 0.5 overlap boundary: two concepts with 10 common out of 20 each.
        self.assertEqual(len(self.result["direction_members"]), len(self.result["selected"]))

    def test_scores_are_internal_consistent(self):
        top = next(b for b in self.result["baskets"] if b["id"] == "l1:行业0")
        s = top["S"]
        expected_hot = 0.35 * s["R"] + 0.25 * s["B"] + 0.20 * s["A"] + 0.10 * s["L"] + 0.10 * s["P"]
        self.assertAlmostEqual(top["Hot"], expected_hot, places=2)
        direction = top["direction"]
        self.assertEqual(direction["weights"], {"emotion": 0.25, "funds": 0.25,
                                                "concentration": 0.25, "risk_safety": 0.25})
        comp = direction["components"]
        expected = 0.25 * (comp["emotion"] + comp["funds"] + comp["concentration"] + comp["risk_safety"])
        self.assertAlmostEqual(direction["DirScore"], expected, places=5)
        # Confidence threshold metadata stays legacy.
        self.assertEqual(top["confirm"], top["state"] == "确认热点")
        # e5 history is present for a full 30-day snapshot (20 values at R=25).
        self.assertEqual(len(top["e5History"]), 20)

    def test_shared_log_returns_drive_basket_returns(self):
        # Independently rebuild the shared panel and compare R5 for l1:行业0.
        all_dates = sorted(self.core["marketDays"])
        subset = copy.copy(self.core)
        subset["marketDays"] = {d: self.core["marketDays"][d] for d in all_dates[-250:]}
        panel = build_daily_panel(panel_from_unified_snapshot(subset))
        p = panel.pivot(index="trade_date", columns="ts_code", values="ret_1d").reindex(index=all_dates)
        members = [c["ts_code"] for c in self.membership["industryRecords"] if c["l1_name"] == "行业0"]
        daily = p[members].mean(axis=1, skipna=True)
        expected_r5 = float(daily.iloc[-5:].sum())
        top = next(b for b in self.result["baskets"] if b["id"] == "l1:行业0")
        self.assertAlmostEqual(top["metrics"]["R5"], expected_r5, places=5)
        # adj_factor 2.0 in group 0 is carried into adj_close, so the shared
        # panel's ret_5 equals the log move of adjusted close.
        last = panel[(panel["trade_date"] == all_dates[-1]) & (panel["ts_code"] == members[0])].iloc[0]
        prev = panel[(panel["trade_date"] == all_dates[-6]) & (panel["ts_code"] == members[0])].iloc[0]
        expected_log_5 = math.log(last["adj_close"] / prev["adj_close"])
        self.assertAlmostEqual(last["ret_5"], expected_log_5, places=12)

    def test_short_history_keeps_missing_values_and_never_fakes_percentiles(self):
        core, membership = make_synthetic_snapshot(days=3)
        result = compute_industry_layer(core, membership, generated_at="fixed")
        self.assertFalse(result["quality"]["history_sufficient"])
        self.assertEqual(result["summary"]["history_days"], 3)
        self.assertEqual(result["summary"]["selected_count"], 0)
        self.assertEqual(result["summary"]["eligible_count"], 0)
        self.assertTrue(all(not b["reliable"] for b in result["baskets"]))
        for basket in result["baskets"]:
            self.assertEqual(len(basket["indicators"]), 43)
            self.assertIsNone(basket["S"]["R"])
            self.assertIsNone(basket["S"]["B"])
            self.assertIsNone(basket["S"]["A"])
            self.assertIsNone(basket["S"]["L"])
            self.assertIsNone(basket["S"]["P"])
            self.assertIsNone(basket["Hot"])
            self.assertIsNone(basket["C"])
            self.assertEqual(basket["state"], "数据不足")
            self.assertIsNone(basket["DirScore"])
            for ind in basket["indicators"]:
                if ind["status"] in ("missing", "not_applicable"):
                    self.assertIsNone(ind["score"])
                if ind["status"] == "missing":
                    self.assertNotEqual(ind["score"], 50.0)
            by_id = {i["id"]: i for i in basket["indicators"]}
            for missing_id in ("1.6", "2.7", "3.2", "3.4", "5.6", "6.7"):
                self.assertEqual(by_id[missing_id]["status"], "missing")
                self.assertIsNone(by_id[missing_id]["score"])
            # A short-window observations that do exist are still scored.
            self.assertEqual(by_id["3.1"]["status"], "scored")
            self.assertGreater(basket["coverage"]["indicators"]["missing"], 20)
            self.assertLess(basket["coverage"]["indicators"]["ratio"], 0.5)
            self.assertTrue(basket["exclusion_reasons"])
            self.assertIn("state_insufficient", basket["exclusion_reasons"])

    def test_full_history_but_missing_flow_is_not_zero(self):
        core, membership = make_synthetic_snapshot(days=30, include_flow=False)
        result = compute_industry_layer(core, membership, generated_at="fixed")
        top = next(b for b in result["baskets"] if b["id"] == "l1:行业0")
        self.assertIsNone(top["metrics"]["LFB5"])
        self.assertIsNone(top["direction"]["raw"]["funds_bigflow_ratio"])
        self.assertIsNone(top["DirScore"])
        self.assertIn("funds_bigflow", top["direction"]["missing_components"])
        by_id = {i["id"]: i for i in top["indicators"]}
        self.assertEqual(by_id["3.6"]["status"], "missing")
        self.assertIsNone(by_id["3.6"]["score"])
        self.assertIsNone(by_id["3.7"]["score"])
        self.assertTrue(any("funds_bigflow" in r for r in top["exclusion_reasons"]))
        self.assertEqual(result["summary"]["selected_count"], 0)

    def test_missing_limits_is_missing_not_zero_up(self):
        core, membership = make_synthetic_snapshot(days=30, include_limits=False)
        result = compute_industry_layer(core, membership, generated_at="fixed")
        concept = next(b for b in result["baskets"] if b["id"] == "BK0000.DC")
        self.assertIsNone(concept["metrics"]["H"])
        self.assertIsNone(concept["metrics"]["ZTShare"])
        by_id = {i["id"]: i for i in concept["indicators"]}
        self.assertEqual(by_id["6.3"]["status"], "missing")
        self.assertIsNone(by_id["6.3"]["score"])
        self.assertEqual(by_id["4.4"]["status"], "missing")
        self.assertIsNone(by_id["4.4"]["score"])

    def test_duplicate_concept_cluster_only_primary_is_eligible(self):
        core, membership = make_synthetic_snapshot(days=30, duplicate_concept=True)
        result = compute_industry_layer(core, membership, generated_at="fixed")
        dup = next(b for b in result["baskets"] if b["id"] == "BK9999.DC")
        original = next(b for b in result["baskets"] if b["id"] == "BK0000.DC")
        self.assertFalse(dup["is_primary"])
        self.assertTrue(original["is_primary"])
        self.assertEqual(dup["cluster"]["primaryId"], "BK0000.DC")
        self.assertIn("not_primary_cluster", dup["exclusion_reasons"])
        self.assertFalse(any(c["id"] == "BK9999.DC" for c in result["candidates"]))


class DirectionHelperTests(unittest.TestCase):
    @staticmethod
    def cand(cid, score, members, state="确认热点", n_eff=None, primary=True, ctype="concept"):
        return {
            "id": cid, "name": cid, "fullName": cid, "type": ctype,
            "typeLabel": ctype, "state": state,
            "nEff": len(members) if n_eff is None else n_eff,
            "memberCount": len(members), "isPrimary": primary,
            "DirScore": score, "members": list(members),
            "components": {"emotion": 1, "funds": 1, "concentration": 1, "risk_safety": 1},
            "direction_missing": [] if score is not None else ["emotion"],
        }

    def test_overlap_threshold_and_score_order(self):
        base = [f"C{i}" for i in range(20)]
        # B overlaps A by 12/20 = 0.60 >= 0.50; C overlaps A by 10/20 = 0.50.
        a = self.cand("A", 0.90, base)
        b = self.cand("B", 0.80, base[:12] + [f"X{i}" for i in range(8)])
        c = self.cand("C", 0.70, base[:10] + [f"Y{i}" for i in range(10)])
        d = self.cand("D", 0.60, [f"Z{i}" for i in range(20)])
        out = select_directions([a, b, c, d])
        self.assertEqual([x["id"] for x in out["selected"]], ["A", "D"])
        audit = {x["id"]: x for x in out["overlap_audit"]}
        self.assertEqual(audit["A"]["selected"], True)
        self.assertAlmostEqual(audit["B"]["max_overlap"], 0.6)
        self.assertEqual(audit["B"]["overlap_with"], "A")
        self.assertTrue(any("overlap>=0.5" in r for r in audit["B"]["exclusion_reasons"]))
        self.assertAlmostEqual(audit["C"]["max_overlap"], 0.5)
        self.assertFalse(audit["C"]["selected"])

    def test_filters_members_state_primary_and_missing_dirscore(self):
        base = lambda p: [f"{p}{i}" for i in range(20)]
        items = [
            self.cand("OK", 0.7, base("A"), state="观察 / 升温"),
            self.cand("BAD_STATE", 0.99, base("B"), state="落后 / 非热点"),
            self.cand("BAD_MEMBERS", 0.98, base("C"), n_eff=14),
            self.cand("BAD_PRIMARY", 0.97, base("D"), primary=False),
            self.cand("NO_SCORE", None, base("E")),
        ]
        out = select_directions(items)
        self.assertEqual([x["id"] for x in out["selected"]], ["OK"])
        reasons = {x["id"]: x["exclusion_reasons"] for x in out["excluded"]}
        self.assertIn("state_not_allowed:落后 / 非热点", reasons["BAD_STATE"])
        self.assertTrue(any(r.startswith("n_eff_below_min") for r in reasons["BAD_MEMBERS"]))
        self.assertIn("not_primary_cluster", reasons["BAD_PRIMARY"])
        self.assertTrue(any(r.startswith("dirscore_missing") for r in reasons["NO_SCORE"]))

    def test_max_five_and_no_padding(self):
        items = [self.cand(f"D{i}", 0.9 - i * 0.01, [f"{i}:{j}" for j in range(20)]) for i in range(8)]
        out = select_directions(items)
        self.assertEqual(len(out["selected"]), 5)
        self.assertEqual([x["rank"] for x in out["selected"]], [1, 2, 3, 4, 5])
        audit = {x["id"]: x for x in out["overlap_audit"]}
        for i in (5, 6, 7):
            self.assertTrue(any("max_directions_reached" in r for r in audit[f"D{i}"]["exclusion_reasons"]))
        # fewer than five eligible -> exactly that many, no padding.
        out2 = select_directions(items[:2])
        self.assertEqual(len(out2["selected"]), 2)
        out3 = select_directions([items[0]])
        self.assertEqual(len(out3["selected"]), 1)


class InputTests(unittest.TestCase):
    def test_asof_mismatch_raises(self):
        core, membership = make_synthetic_snapshot(days=10)
        bad = copy.deepcopy(membership)
        bad["meta"]["asOf"] = "19990101"
        with self.assertRaises(ValueError):
            compute_industry_layer(core, bad)

    def test_industry_point_in_time_membership(self):
        dates = ["20260105", "20260106", "20260107"]
        code_to_i = {"A.SZ": 0, "B.SZ": 1, "C.SZ": 2, "D.SZ": 3}
        records = [
            {"ts_code": "A.SZ", "l1_name": "旧行业", "l2_name": "旧子", "in_date": "20200101", "out_date": "20260106"},
            {"ts_code": "B.SZ", "l1_name": "新行业", "l2_name": "新子", "in_date": "20260107", "out_date": ""},
            {"ts_code": "C.SZ", "l1_name": "稳定", "l2_name": "稳定子", "in_date": "20200101", "out_date": ""},
            {"ts_code": "D.SZ", "l1_name": "稳定", "l2_name": "稳定子", "in_date": "20200101", "out_date": ""},
            {"ts_code": "ZZ.SH", "l1_name": "稳定", "l2_name": "稳定子", "in_date": "20200101", "out_date": ""},
        ]
        l1, l2 = _industry_maps_for_dates(records, dates, code_to_i)
        self.assertNotIn("旧行业", l1["20260106"])
        self.assertNotIn("新行业", l1["20260106"])
        self.assertIn("新行业", l1["20260107"])
        self.assertEqual(l1["20260107"]["新行业"], {1})
        self.assertEqual(l1["20260107"]["稳定"], {2, 3})
        self.assertEqual(l2["20260107"][("稳定", "稳定子")], {2, 3})
        self.assertNotIn("ZZ.SH", code_to_i)  # out-of-universe member is ignored

    def test_theme_exclusion_regex_matches_legacy_examples(self):
        for name in ("昨日涨停", "融资融券", "MSCI中国", "高股息", "破净股"):
            self.assertTrue(THEME_EXCLUDE_RE.search(name), name)
        for name in ("机器人概念", "人工智能", "低空经济"):
            self.assertFalse(THEME_EXCLUDE_RE.search(name), name)


class RealSmokeTests(unittest.TestCase):
    @unittest.skipUnless(
        (ROOT / "data" / "cache" / "core_market_smoke.pkl.gz").exists()
        and (ROOT / "data" / "cache" / "membership_smoke.pkl.gz").exists(),
        "local 3-day unified smoke snapshots not present",
    )
    def test_local_three_day_smoke_is_flagged_unreliable(self):
        import gzip
        import pickle

        with gzip.open(ROOT / "data" / "cache" / "core_market_smoke.pkl.gz", "rb") as f:
            core = pickle.load(f)
        with gzip.open(ROOT / "data" / "cache" / "membership_smoke.pkl.gz", "rb") as f:
            membership = pickle.load(f)
        result = compute_industry_layer(core, membership)
        self.assertEqual(result["asOf"], core["meta"]["asOf"])
        self.assertEqual(result["summary"]["history_days"], 3)
        self.assertFalse(result["quality"]["history_sufficient"])
        self.assertEqual(result["summary"]["selected_count"], 0)
        self.assertEqual(result["summary"]["reliable_basket_count"], 0)
        self.assertGreater(len(result["baskets"]), 100)
        for basket in result["baskets"]:
            self.assertEqual(len(basket["indicators"]), 43)
            self.assertFalse(basket["reliable"])
            self.assertEqual(basket["state"], "数据不足")
            self.assertIsNone(basket["DirScore"])
            for ind in basket["indicators"]:
                if ind["status"] in ("missing", "not_applicable"):
                    self.assertIsNone(ind["score"])


if __name__ == "__main__":
    unittest.main()
