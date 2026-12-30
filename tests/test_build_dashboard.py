"""Tests for the unified dashboard aggregator (pipeline/build_dashboard.py).

The adapter/orchestration tests use small synthetic layer results shaped exactly
like the real module outputs, so they do not need the large local pickles.  A
separate integration test (skipped when the local smoke files are absent) runs
the real three layers on the stable local 3-day smoke snapshot and writes only
to a temporary directory.
"""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline import build_dashboard as bd
from pipeline import stock_layer as sl


def _market_result(scores_reliable=False, history_days=3):
    indicators = []
    for iid in bd.MARKET_IDS:
        meta = bd.MARKET_META[iid]
        if iid == "6.1":
            indicators.append({
                "id": iid, "category": meta["category"], "name": meta["name"],
                "raw_value": 13.168, "raw_values": {"pe": 13.168, "pb": 1.3564},
                "percentile": 42.5453, "percentile_keys": ["6.1pe", "6.1pb"],
                "sub_percentiles": {}, "coverage": {"components_total": 2, "components_available": 2},
                "status": "scored", "reason": None, "interpretation": "估值反向", "note": None,
            })
        else:
            indicators.append({
                "id": iid, "category": meta["category"], "name": meta["name"],
                "raw_value": None, "raw_values": {}, "percentile": None,
                "percentile_keys": [iid], "sub_percentiles": {},
                "coverage": {"components_total": 1, "components_available": 0},
                "status": "missing", "reason": "滚动窗口有效观测不足", "interpretation": "分位越高=正向", "note": None,
            })
    return {
        "schema_version": "market-aggregation-v0.1",
        "as_of": "20261229",
        "dates": [f"202612{d:02d}" for d in range(20, 30)][-max(history_days, 1):],
        "meta": {
            "schema_version": "market-aggregation-v0.1",
            "as_of": "20261229",
            "history_days": history_days,
            "limitations": ["测试：仅 3 个交易日，少于 250 日预热；滚动分位缺失。"],
        },
        "indicators": indicators,
        "coverage": {
            "history_days": history_days,
            "history_days_target": 1000,
            "warmup_days": 250,
            "warmup_complete": history_days >= 250,
            "full_history_target_met": history_days >= 1000,
            "scores_reliable": scores_reliable,
            "coverage_status": "low" if not scores_reliable else "ok",
            "low_coverage": not scores_reliable,
            "legacy_p": {"total": 27, "available": 2 if not scores_reliable else 27,
                         "coverage": 2 / 27 if not scores_reliable else 1.0},
            "extended_p": {"total": 30, "available": 2 if not scores_reliable else 30},
            "indicators": {"total": 26, "scored": 1, "partial": 0, "missing": 25,
                           "scored_ids": ["6.1"], "missing_ids": [i for i in bd.MARKET_IDS if i != "6.1"]},
        },
        "scores": {"T": 50.0, "H": 50.0, "F": 50.0, "V": 57.5, "R": 50.0},
        "scores_reliable": scores_reliable,
        "scores_source": "market_scoring.compute_scores(p_scoring)",
        "state": {"quadrant": "mid", "title": "中性过渡区", "tone": "neutral", "stance": "测试状态。"},
        "risk_gate": {
            "permission": "仅观察", "reasons": ["测试：原型闸门"], "prototype": True,
            "gate_thresholds": {}, "scores_reliable": scores_reliable,
        },
        "history": [],
        "alerts": [],
        "fund_basket": {}, "futures_basis": {}, "margin": {}, "valuation": {},
    }


def _industry_indicators():
    rows = []
    for idx in range(1, 44):
        rows.append({
            "id": f"1.{idx}", "cat": "relative", "group": "relative", "group_label": "相对强度",
            "name": f"测试指标{idx}", "status": "missing", "raw_value": None, "raw_values": {},
            "display_value": "—", "score": None, "score_0_100": None, "pct": None,
            "signal": "数据不足", "tone": "neutral", "tone_class": "neutral",
            "tone_label": "数据不足", "note": "测试：缺失不补 0。", "applicable": True,
            "subitems": {}, "evidence": {},
        })
    return rows


def _industry_basket(did, name, selected=False, rank=None):
    adm = {"sentiment": 60.0 if selected else 50.0, "flow": 70.0, "concentration": 55.0,
           "risk_safety": 65.0}
    return {
        "id": did, "name": name, "full_name": name, "fullName": name,
        "type": "concept", "type_label": "概念题材", "typeLabel": "概念题材",
        "group_label": "东方财富概念", "groupLabel": "东方财富概念",
        "n_eff": 20, "effective_members": 20, "n_total": 20, "member_count": 20,
        "reliable": False, "history_reliable": True, "is_primary": True,
        "primary_cluster": "测试主簇", "cluster": None,
        "S": {"R": 70.0, "B": 60.0, "A": 55.0, "L": 50.0, "P": 40.0},
        "structure": {"SR": 70.0, "SB": 60.0, "SA": 55.0, "SL": 50.0, "SP": 40.0},
        "Hot": 68.0, "hot": 68.0, "heat": 68.0, "C": 61.0, "c": 61.0,
        "state": "确认热点", "stateTone": "hot",
        "DirScore": 0.625, "DirScore100": 62.5, "dir_score": 62.5,
        "admission": adm, "selected": selected, "rank": rank,
        "exclusion_reasons": [] if selected else ["max_directions_reached:5"],
        "exclusion_reason": None if selected else "max_directions_reached:5",
        "max_overlap": 0.6 if not selected else 0.0,
        "overlap_with": "方向一" if not selected else None,
        "coverage": {"indicators": {"total": 43, "scored": 0, "missing": 43}},
        "indicators": _industry_indicators(),
        "members": ["S1", "S2"],
        "metrics": {}, "legacyMetrics": {}, "leaders": [], "e5History": [],
    }


def _industry_result(history_sufficient=False, selected=True):
    basket1 = _industry_basket("DIR1", "方向一", selected=selected, rank=1 if selected else None)
    basket2 = _industry_basket("DIR2", "方向二", selected=False, rank=None)
    selected_summary = {
        "id": "DIR1", "name": "方向一", "full_name": "方向一", "type": "concept",
        "type_label": "概念题材", "state": "确认热点", "Hot": 68.0, "C": 61.0,
        "S": basket1["S"], "n_eff": 20, "member_count": 20, "reliable": False,
        "DirScore": 0.625, "DirScore100": 62.5, "dir_score": 62.5,
        "admission": basket1["admission"], "selected": True, "rank": 1,
        "components": {"emotion": 0.6, "funds": 0.7, "concentration": 0.55, "risk": 0.65},
        "membership_stability_5d": 1.0,
    }
    candidate_summaries = []
    for basket in (basket1, basket2):
        candidate_summaries.append({
            "id": basket["id"], "name": basket["name"], "full_name": basket["full_name"],
            "type": basket["type"], "type_label": basket["type_label"], "state": basket["state"],
            "Hot": basket["Hot"], "C": basket["C"], "S": basket["S"], "n_eff": 20,
            "n_total": 20, "member_count": 20, "is_primary": True, "reliable": False,
            "DirScore": basket["DirScore"], "DirScore100": basket["DirScore100"],
            "admission": basket["admission"], "selected": basket["selected"], "rank": basket["rank"],
            "exclusion_reasons": basket["exclusion_reasons"],
            "exclusion_reason": basket["exclusion_reason"],
        })
    return {
        "schema_version": "industry-layer-v1.1-core43-dir-v0.2.1",
        "as_of": "2026-12-29", "asOf": "20261229", "generated_at": "2026-12-30T07:00:00+08:00",
        "summary": {
            "basket_count": 2, "reliable_basket_count": 0,
            "eligible_count": 2 if selected else 0,
            "selected_count": 1 if selected else 0,
            "history_days": 3, "required_history_days": 25,
            "history_sufficient": history_sufficient,
        },
        "quality": {
            "core_as_of": "20261229", "membership_as_of": "20261229", "aligned": True,
            "history_days": 3, "required_history_days": 25,
            "history_sufficient": history_sufficient,
            "reliable_basket_count": 0,
            "basket_counts": {"total": 2, "reliable": 0},
            "limitations": ["测试：仅 3 个交易日，长窗口指标缺失。"],
        },
        "candidates": candidate_summaries if selected else [],
        "selected": [selected_summary] if selected else [],
        "selected_directions": [selected_summary] if selected else [],
        "baskets": [basket1, basket2],
        "eligible_count": 2 if selected else 0,
        "max_selected": 5,
        "membership_as_of": "20261229",
        "selection": {"overlap_threshold": 0.5, "max_selected": 5},
        "selection_note": "当日方向由批处理锁定，前端只调整个股评分；本层最多5个方向，不补位。",
        "direction_members": {"DIR1": ["S1", "S2"]} if selected else {},
        "overlap_audit": [{
            "id": "DIR2", "name": "方向二", "max_overlap": 0.6, "overlap_with": "方向一",
            "selected": False, "rank": None, "exclusion_reasons": ["overlap>=0.5:方向一:0.6"],
        }] if selected else [],
    }


def _stock_indicators(code, e4_pass=True, e5_pass=True):
    indicators = {}
    for iid in bd.STOCK_KEYS:
        meta = sl.INDICATOR_CATALOG.get(iid, {})
        base = {
            "id": iid, "name": meta.get("name") or iid,
            "category": meta.get("category"), "score_group": meta.get("score_group"),
            "status": "missing", "raw_value": None, "display_value": "—",
            "score_0_100": None, "coverage": 0.0, "note": "测试：缺失不补 0。",
            "subitems": [], "evidence": [], "source": "",
        }
        if iid in ("A1", "A2", "A3", "D1", "D2", "D3", "D4", "D5"):
            base["status"] = "missing"
            base["note"] = "未迁移；不补 0。"
        elif iid == "A4":
            base["status"] = "info"
            base["display_value"] = "待定"
            base["note"] = "角色原型占位。"
        elif iid in ("B9", "B10"):
            base["status"] = "not_applicable"
            base["display_value"] = "无事件（不评分）"
            base["note"] = "无事件不评分，不扣覆盖率。"
        elif iid == "C6":
            base["status"] = "missing"
            base["display_value"] = "覆盖不足"
            base["note"] = "分析师覆盖不足，按缺失处理。"
        elif iid == "E4":
            base["status"] = "pass" if e4_pass else "fail"
            base["raw_value"] = 1.0 if e4_pass else 0.0
            base["display_value"] = "通过" if e4_pass else "不通过"
            base["note"] = "E4 硬门槛。"
            base["subitems"] = [{"key": "adv", "label": "ADVmed20", "raw_value": 10.0
                                if e4_pass else None, "display_value": "10亿元" if e4_pass else "—",
                                "score_0_100": None, "status": "info" if e4_pass else "missing", "note": ""}]
        elif iid == "E5":
            base["status"] = "pass" if e5_pass else "fail"
            base["raw_value"] = 1.0 if e5_pass else 0.0
            base["display_value"] = "通过" if e5_pass else "不通过"
            base["note"] = "E5 硬门槛。"
            base["subitems"] = [
                {"key": "name", "label": "ST/*ST/退市风险名称", "raw_value": None,
                 "display_value": "否", "score_0_100": None, "status": "info", "note": ""},
                {"key": "audit", "label": "最新审计意见", "raw_value": None,
                 "display_value": "标准无保留意见", "score_0_100": None, "status": "info", "note": ""},
                {"key": "governance", "label": "近90日治理/监管硬负面公告", "raw_value": 0.0,
                 "display_value": "0条", "score_0_100": None, "status": "info", "note": ""},
                {"key": "news_hard", "label": "近7日新闻层负面硬事件", "raw_value": 0.0,
                 "display_value": "0条", "score_0_100": None, "status": "info", "note": ""},
            ]
        elif iid in ("B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B11",
                     "C1", "C2", "C3", "C4", "C5", "E1", "E2", "E3"):
            base["status"] = "scored"
            base["score_0_100"] = 60.0 + (sum(ord(ch) for ch in iid) % 30)
            base["raw_value"] = 0.1
            base["display_value"] = "测试值"
            base["coverage"] = 1.0
            base["note"] = "测试：计分项。"
        indicators[iid] = base
    return indicators


def _stock_record(code, name, e4_pass=True, e5_pass=True, primary="DIR1", final_rank=None):
    hard = {
        "e4_pass": e4_pass, "e5_pass": e5_pass, "hard_pass": e4_pass and e5_pass,
        "e4_reasons": [] if e4_pass else ["ADV中位数缺失"],
        "e5_reasons": [] if e5_pass else ["审计意见非标准"],
        "listed_days": 200 if e4_pass else 3, "listed_known": True,
        "adv_yi": 10.0 if e4_pass else None, "adv_available": e4_pass,
        "ffmc_yi": 80.0, "ffmc_available": True,
        "suspended": False, "suspended_known": True,
        "limit_streak": False, "limit_source_present": True,
        "st": e5_pass, "audit_result": "标准无保留意见",
        "audit_nonstandard": False, "governance_evidence": [], "news_hard_events": 0,
    }
    return {
        "code": code, "name": name, "market": "主板", "industry": "电子",
        "primary_direction_id": primary, "primary_direction_name": "方向一",
        "direction_memberships": [primary],
        "role": "趋势核心" if (e4_pass and e5_pass) else "门槛外/人工复核",
        "role_reason": "测试角色。", "status": "观察" if (e4_pass and e5_pass) else "门槛拦截",
        "scores": {"trend": 70.0, "flow": 80.0, "sentiment": None, "fundamental": 60.0,
                   "risk": 30.0, "composite": 75.0 if (e4_pass and e5_pass) else 80.0},
        "score": 75.0, "score_valid": bool(e4_pass and e5_pass),
        "coverage": 70.0,
        "group_coverage": {"trend": 80.0, "flow": 75.0, "sentiment": None,
                           "fundamental": 66.7, "risk": 33.3},
        "hard_gates": hard,
        "indicators": _stock_indicators(code, e4_pass=e4_pass, e5_pass=e5_pass),
        "unavailable": ["A1", "A2", "A3", "C6", "D1", "D2", "D3", "D4", "D5"],
        "not_applicable": ["B9", "B10"],
        "price": {"close": 12.34, "ret_5": 0.03, "ret_20": 0.08, "adv_med_20": 10.0,
                  "ffmc": 80.0, "listed_days": 200 if e4_pass else 3},
        "news": {"D1": None, "D2_pos": None, "D2_neg": None, "D3": None, "D4": None,
                 "D5": None, "status": "missing", "note": "D 未迁移。"},
        "source": {"as_of": "2026-12-29", "financial_report": "20260930"},
        "baseline_rank": final_rank or 1,
        "baseline_rank_eligible": final_rank,
        "final_rank": final_rank, "is_final_top20": final_rank is not None,
    }


def _stock_result(n_passers=2, n_failed=1, final_count=2):
    records = []
    final_records = []
    rank = 0
    for idx in range(n_passers):
        rank += 1
        rec = _stock_record(f"P{idx + 1:03d}.SZ", f"通过股{idx + 1}", final_rank=rank if rank <= final_count else None)
        records.append(rec)
        if rank <= final_count:
            final_records.append(rec)
    for idx in range(n_failed):
        rec = _stock_record(f"F{idx + 1:03d}.SZ", f"门槛外{idx + 1}", e4_pass=False, final_rank=None)
        records.append(rec)
    final_records.sort(key=lambda r: r["final_rank"])
    return {
        "schema_version": "unified-v0.1", "layer": "stock", "version": "V0.2.1",
        "as_of": "2026-12-29", "as_of_compact": "20261229",
        "generated_at": "2026-12-30T07:00:00+08:00",
        "parameters": {
            "stock_weights": {"trend": 0.4, "flow": 0.25, "sentiment": 0.15,
                              "fundamental": 0.1, "risk": 0.1},
            "raw_weights": {"trend": 40.0, "flow": 25.0, "sentiment": 15.0,
                            "fundamental": 10.0, "risk": 10.0},
            "hard_gates": {"minAdv": 0.5, "minFfmc": 20.0, "minListed": 60},
            "top_n": 20, "prototype": True,
        },
        "quality": {
            "coverage_note": "coverage=可用指标得分/应适用指标；缺失不补 0/50。",
            "unavailable_indicators": ["A1", "A2", "A3", "D1", "D2", "D3", "D4", "D5"],
            "placeholder_indicators": ["A1", "A2", "A3", "A4", "D1", "D2", "D3", "D4", "D5"],
            "implemented_indicators": [i for i in bd.STOCK_KEYS
                                       if i not in ("A1", "A2", "A3", "A4", "D1", "D2", "D3", "D4", "D5")],
            "limitations": ["测试：统一快照仅 3 个交易日，历史窗口指标低覆盖。"],
            "source_coverage": {"market_days": 3, "financial_periods": ["20260930"]},
            "average_coverage": 70.0, "records_with_coverage": len(records),
        },
        "stock": {
            "candidates": records,
            "final_top20": final_records,
            "final_top20_codes": [r["code"] for r in final_records],
            "gate_failed": [r["code"] for r in records if not r["hard_gates"]["hard_pass"]],
            "eligible": [r["code"] for r in records if r["hard_gates"]["hard_pass"]],
            "unranked_eligible": [],
            "funnel": [
                {"stage": "direction_members", "count": len(records)},
                {"stage": "candidates", "count": len(records)},
                {"stage": "e4_pass", "count": sum(1 for r in records if r["hard_gates"]["e4_pass"])},
                {"stage": "e5_pass", "count": sum(1 for r in records if r["hard_gates"]["e5_pass"])},
                {"stage": "hard_pass", "count": sum(1 for r in records if r["hard_gates"]["hard_pass"])},
                {"stage": "score_available", "count": sum(1 for r in records if r["hard_gates"]["hard_pass"])},
                {"stage": "final_top20", "count": len(final_records)},
            ],
        },
        "meta": {
            "direction_ids": ["DIR1"], "direction_names": {"DIR1": "方向一"},
            "directions_source": "directions input (fixed; never re-selected)",
            "candidate_count": len(records),
            "market_factors_present": True, "industry_factors_present": True,
            "market_or_industry_scores_not_added": True,
        },
    }


def _inputs_meta():
    labels = {
        "core": "core_market 核心行情", "membership": "membership 行业/概念成员",
        "events": "events 交易事件/筹码", "financial": "financial_raw 财务与预期",
        "market_context": "market_context 市场上下文",
        "candidate_context": "candidate_context 候选公告/新闻/审计",
    }
    out = {}
    for key in bd.DEFAULT_PATH_NAMES:
        out[key] = {
            "key": key, "label": labels[key], "path": f"data/cache/{key}.pkl.gz",
            "exists": True, "loaded": True, "status": "loaded", "error": None,
            "as_of": "20261229", "as_of_compact": "20261229",
            "generated_at": "2026-12-30T06:00:00+08:00", "rows": 3, "bytes": 100,
            "sha256": "0" * 64,
        }
    return out


def _core():
    return {
        "meta": {"asOf": "20261229", "generatedAt": "2026-12-30T06:00:00+08:00",
                 "dates": ["20261225", "20261228", "20261229"]},
        "stockInfo": {
            "P001.SZ": {"name": "通过股1", "industry": "电子", "market": "主板"},
            "P002.SZ": {"name": "通过股2", "industry": "电子", "market": "主板"},
            "F001.SZ": {"name": "门槛外1", "industry": "电子", "market": "主板"},
        },
        "marketDays": {
            "20261225": {"codes": ["P001.SZ", "P002.SZ", "F001.SZ"], "close": [11.0, 21.0, 31.0]},
            "20261228": {"codes": ["P001.SZ", "P002.SZ", "F001.SZ"], "close": [12.0, 22.0, 32.0]},
            "20261229": {"codes": ["P001.SZ", "P002.SZ", "F001.SZ"], "close": [12.34, 23.0, 33.0]},
        },
    }


def _ctx():
    return {
        "meta": {"cutoff": "2026-12-30T06:30:00+08:00", "majorNewsRows": 0,
                 "majorNewsStatus": "failed", "candidateCount": 3},
        "announcements": {
            "P001.SZ": [{"title": "测试公告", "time": "2026-12-29T00:00:00+08:00",
                         "url": "https://example.com/a", "source": "巨潮资讯"}],
        },
        "majorNews": [], "audit": {},
    }


def make_layers(*, smoke=False, reliable=False, override=None, stock_result=None,
                industry_result=None):
    market_result = _market_result(
        scores_reliable=reliable,
        history_days=1000 if reliable else 3,
    )
    industry_result = industry_result if industry_result is not None else _industry_result(
        history_sufficient=reliable, selected=True
    )
    stock_result = stock_result if stock_result is not None else _stock_result()
    inputs = {
        "core": _core(),
        "candidate_context": _ctx(),
        "membership": {"meta": {"asOf": "20261229"}},
        "events": {"meta": {"asOf": "20261229"}},
        "financial": {"meta": {"asOf": "20261229"}},
        "market_context": {"meta": {"asOf": "20261229"}},
    }
    layers = {
        "inputs": inputs,
        "inputs_meta": _inputs_meta(),
        "top_n": 20,
        "market": {"result": market_result, "status": "ok", "reason": None,
                   "elapsed_seconds": 0.1, "warnings": []},
        "industry": {"result": industry_result, "status": "ok", "reason": None,
                     "elapsed_seconds": 0.1, "warnings": []},
        "stock": {"result": stock_result, "status": "ok", "reason": None,
                  "elapsed_seconds": 0.1, "warnings": []},
        "directions": {
            "source": "industry_layer" if override is None else "directions_override",
            "override": override, "path": None,
            "resolved": {
                "selected": [{"id": "DIR1", "name": "方向一", "rank": 1}],
                "directionMembers": {"DIR1": ["P001.SZ", "P002.SZ", "F001.SZ"]},
            },
            "meta": {}, "selected_ids": ["DIR1"],
        },
    }
    return layers


def _override():
    selected = {
        "id": "DIR1", "name": "方向一", "fullName": "方向一", "type": "concept",
        "typeLabel": "概念题材", "groupLabel": "东方财富概念", "state": "确认热点",
        "Hot": 68.0, "S": {"R": 70.0, "B": 60.0, "A": 55.0, "L": 50.0, "P": 40.0},
        "C": 61.0, "nEff": 20,
        "components": {"emotion": 0.6, "funds": 0.7, "concentration": 0.55, "risk": 0.65},
        "DirScore": 0.625, "rank": 1, "memberCount": 20,
    }
    return {
        "asOf": "20261229", "generatedAt": "2026-12-30T00:55:19+08:00",
        "candidateCount": 2, "selected": [selected],
        "candidates": [selected, dict(selected, id="DIR2", name="方向二", fullName="方向二", rank=None)],
        "directionMembers": {"DIR1": ["P001.SZ", "P002.SZ", "F001.SZ"]},
        "overlapAudit": [],
    }


class AdapterTests(unittest.TestCase):
    def test_market_adapter_does_not_use_legacy_fallback_for_indicator_scores(self):
        market = _market_result(scores_reliable=False)
        out = bd.adapt_market(market, "2026-12-30T07:00:00+08:00")
        self.assertEqual(len(out["indicators"]), 26)
        self.assertEqual({i["id"] for i in out["indicators"]}, set(bd.MARKET_IDS))
        scored = {i["id"]: i for i in out["indicators"] if i["status"] == "scored"}
        self.assertEqual(list(scored), ["6.1"])
        # 42.5453 is the real percentile; p_scoring's fallback 50 must not leak in.
        self.assertAlmostEqual(scored["6.1"]["score"], 42.55, places=2)
        missing = [i for i in out["indicators"] if i["status"] == "missing"]
        self.assertEqual(len(missing), 25)
        for ind in missing:
            self.assertIsNone(ind["score"])
            self.assertIsNone(ind["percentile"])
            self.assertEqual(ind["display_value"], "缺失")
        self.assertFalse(out["scores_reliable"])
        self.assertTrue(any("scores_reliable=false" in c for c in out["conclusions"]))
        # The layer's T/H/F/R values are kept but flagged as unreliable, never hidden.
        self.assertEqual(out["scores"]["T"], 50.0)
        json.dumps(out, ensure_ascii=False, allow_nan=False)

    def test_missing_market_layer_produces_26_missing_indicators(self):
        out = bd.adapt_market(None, "2026-12-30T07:00:00+08:00",
                              layer_status={"status": "skipped", "reason": "core missing"})
        self.assertEqual(len(out["indicators"]), 26)
        self.assertTrue(all(i["status"] == "missing" and i["score"] is None for i in out["indicators"]))
        self.assertIsNone(out["scores"]["T"])
        self.assertEqual(out["risk_gate"]["permission"], "仅观察")
        json.dumps(out, ensure_ascii=False, allow_nan=False)

    def test_industry_adapter_keeps_43_indicators_and_selection_semantics(self):
        result = _industry_result()
        out = bd.adapt_industry(result, "2026-12-30T07:00:00+08:00")
        self.assertEqual(out["selected"], ["DIR1"])
        self.assertEqual(len(out["candidates"]), 2)
        self.assertEqual(out["selected"][0], "DIR1")
        for cand in out["candidates"]:
            self.assertEqual(len(cand["indicators"]), 43)
        by_id = {c["id"]: c for c in out["candidates"]}
        self.assertTrue(by_id["DIR1"]["selected"])
        self.assertEqual(by_id["DIR1"]["rank"], 1)
        self.assertFalse(by_id["DIR2"]["selected"])
        self.assertIsNone(by_id["DIR2"]["rank"])
        self.assertEqual(by_id["DIR1"]["dir_score"], 62.5)
        self.assertEqual(by_id["DIR1"]["admission"]["sentiment"], 60.0)
        self.assertEqual(out["direction_members"], {"DIR1": ["S1", "S2"]})
        self.assertEqual(out["overlap_audit"][0]["kept"], "DIR1")
        self.assertEqual(out["overlap_audit"][0]["dropped"], "DIR2")
        json.dumps(out, ensure_ascii=False, allow_nan=False)

    def test_industry_adapter_marks_override_and_joins_layer_indicators(self):
        override = _override()
        result = _industry_result(selected=False)
        out = bd.adapt_industry(
            result, "2026-12-30T07:00:00+08:00", override=override,
            override_meta={"selected_ids": ["DIR1"], "as_of": "20261229"},
        )
        self.assertEqual(out["selection_source"], "directions_override")
        self.assertEqual(out["selected"], ["DIR1"])
        self.assertEqual(len(out["candidates"]), 2)
        by_id = {c["id"]: c for c in out["candidates"]}
        self.assertEqual(len(by_id["DIR1"]["indicators"]), 43)
        self.assertEqual(by_id["DIR1"]["type"], "概念题材")
        self.assertEqual(by_id["DIR1"]["dir_score"], 62.5)
        self.assertEqual(by_id["DIR1"]["admission"]["risk_safety"], 65.0)
        self.assertTrue(by_id["DIR1"]["selected"])
        self.assertEqual(by_id["DIR2"]["admission"]["sentiment"], 60.0)
        self.assertFalse(by_id["DIR2"]["selected"])
        # The industry layer's own eligible count is kept; the override section
        # separately reports how many (legacy) candidates it contains.
        self.assertEqual(out["eligible_count"], 0)
        self.assertEqual(out["candidate_count"], 2)
        self.assertTrue(any("override" in x or "覆盖" in x for x in out["limitations"]))
        json.dumps(out, ensure_ascii=False, allow_nan=False)

    def test_stock_adapter_preserves_all_31_indicators_and_missing_semantics(self):
        layers = make_layers()
        payload = bd.build_dashboard_payload(layers, generated_at="2026-12-30T07:00:00+08:00")
        candidates = payload["stock"]["candidates"]
        self.assertEqual(len(candidates), 3)
        for rec in candidates:
            self.assertEqual(set(rec["indicators"]), set(bd.STOCK_KEYS))
            self.assertEqual(len(rec["indicators"]), 31)
            for iid, ind in rec["indicators"].items():
                self.assertIn(ind["status"], bd.STOCK_ALLOWED_STATUSES)
                if ind["status"] not in bd.STOCK_SCORE_STATUSES:
                    self.assertIsNone(ind["score_0_100"])
            for iid in ("A1", "A2", "A3", "D1", "D2", "D3", "D4", "D5"):
                self.assertIn(rec["indicators"][iid]["status"], bd.PLACEHOLDER_STATUSES)
                self.assertIsNone(rec["indicators"][iid]["score_0_100"])
            self.assertEqual(rec["indicators"]["A4"]["status"], "info")
            self.assertEqual(rec["indicators"]["B10"]["status"], "not_applicable")
            self.assertEqual(rec["news"]["D1"], None)
            self.assertFalse(rec["news"]["covered"])
            self.assertEqual(rec["scores"]["composite"], 75.0 if rec["code"].startswith("P") else 80.0)
            self.assertIn(rec["role"], ("趋势核心", "门槛外/人工复核"))
        by_code = {c["code"]: c for c in candidates}
        self.assertEqual(by_code["P001.SZ"]["permission"], "仅观察")
        self.assertEqual(by_code["F001.SZ"]["permission"], "门槛外")
        self.assertTrue(by_code["P001.SZ"]["hard_gates"]["e4_pass"])
        self.assertFalse(by_code["F001.SZ"]["hard_gates"]["e4_pass"])
        # evidence comes from the real candidate_context fixture, news D stays null
        self.assertEqual(len(by_code["P001.SZ"]["evidence"]), 1)
        self.assertEqual(by_code["P001.SZ"]["evidence"][0]["type"], "announcement")
        self.assertEqual(by_code["P001.SZ"]["price"]["suspended"], False)
        self.assertEqual(by_code["P001.SZ"]["price"]["history"][-1]["close"], 12.34)
        # catalog maps B11 to flow, matching stock_layer's FLOW_IDS
        catalog = {x["id"]: x for x in payload["parameters"]["indicator_catalog"]}
        self.assertEqual(catalog["B11"]["group"], "flow")
        self.assertEqual(catalog["B9"]["group"], "sentiment")
        self.assertEqual(len(catalog), 20)

    def test_top20_comes_from_layer_without_padding(self):
        # Only 2 passers in the fixture; final_top20 must stay at 2, not 20.
        payload = bd.build_dashboard_payload(make_layers(), generated_at="2026-12-30T07:00:00+08:00")
        final = payload["stock"]["final_top20"]
        self.assertEqual([r["code"] for r in final], ["P001.SZ", "P002.SZ"])
        self.assertEqual([r["final_rank"] for r in final], [1, 2])
        self.assertEqual(len(payload["stock"]["gate_failed"]), 1)
        self.assertEqual(payload["stock"]["gate_failed"][0]["code"], "F001.SZ")
        self.assertEqual(payload["stock"]["gate_failed"][0]["permission"], "门槛外")
        # 22 passers but the layer returned only its final list of 20.
        stock = _stock_result(n_passers=22, n_failed=3, final_count=20)
        payload2 = bd.build_dashboard_payload(
            make_layers(stock_result=stock), generated_at="2026-12-30T07:00:00+08:00"
        )
        self.assertEqual(len(payload2["stock"]["final_top20"]), 20)
        self.assertEqual(len(payload2["stock"]["candidates"]), 25)
        self.assertEqual(len(payload2["stock"]["gate_failed"]), 3)

    def test_resolve_directions_defaults_to_industry_and_never_falls_back(self):
        industry = _industry_result()
        resolved, source, meta = bd.resolve_directions(industry)
        self.assertEqual(source, "industry_layer")
        self.assertEqual([x["id"] for x in resolved["selected"]], ["DIR1"])
        self.assertEqual(resolved["directionMembers"]["DIR1"], ["S1", "S2"])
        self.assertEqual(meta["selected_ids"], ["DIR1"])

        empty = _industry_result(selected=False)
        self.assertEqual(bd.resolve_directions(empty)[0], None)
        self.assertEqual(bd.resolve_directions(empty)[1], "none")
        self.assertEqual(bd.resolve_directions(None)[0], None)

        override, source2, meta2 = bd.resolve_directions(empty, override=_override())
        self.assertEqual(source2, "directions_override")
        self.assertEqual([x["id"] for x in override["selected"]], ["DIR1"])

        seven = {"selected": [{"id": f"D{i}", "name": f"D{i}"} for i in range(1, 8)],
                 "directionMembers": {}}
        resolved7, source7, meta7 = bd.resolve_directions(None, override=seven)
        self.assertEqual(len(resolved7["selected"]), 5)
        self.assertTrue(meta7["truncated"])
        self.assertEqual(source7, "directions_override")

        with self.assertRaises(ValueError):
            bd.resolve_directions(None, override={"selected": []})

    def test_skip_stock_layer_when_no_directions(self):
        layers = make_layers()
        layers["industry"]["result"] = None
        layers["industry"]["status"] = "skipped"
        layers["industry"]["reason"] = "membership missing"
        layers["stock"] = {"result": None, "status": "skipped",
                           "reason": "没有可用的固定方向，跳过 stock_layer。",
                           "elapsed_seconds": 0.0, "warnings": []}
        layers["directions"] = {"source": "none", "override": None, "path": None,
                                "resolved": None, "meta": {}, "selected_ids": []}
        payload = bd.build_dashboard_payload(layers, generated_at="2026-12-30T07:00:00+08:00")
        self.assertEqual(payload["stock"]["candidates"], [])
        self.assertEqual(payload["stock"]["final_top20"], [])
        self.assertEqual(payload["industry"]["selected"], [])
        self.assertEqual(payload["quality"]["direction_selection"]["source"], "none")
        self.assertTrue(any("不回退" in x or "跳过 stock_layer" in x for x in payload["quality"]["limitations"]))
        self.assertEqual(bd.validate_dashboard(payload), [])

    def test_real_mode_and_smoke_mode_flags(self):
        layers = make_layers(reliable=True)
        real = bd.build_dashboard_payload(layers, generated_at="2026-12-30T07:00:00+08:00")
        self.assertFalse(real["quality"]["is_demo"])
        self.assertFalse(real["is_demo"])
        self.assertEqual(real["quality"]["mode"], "unified-live")
        self.assertTrue(real["quality"]["production_ready"])
        self.assertFalse(real["quality"]["low_coverage"])
        self.assertEqual(real["schema_version"], "unified-v0.1")

        partial = bd.build_dashboard_payload(make_layers(reliable=False),
                                             generated_at="2026-12-30T07:00:00+08:00")
        self.assertEqual(partial["quality"]["mode"], "unified-live-partial")
        self.assertTrue(partial["quality"]["low_coverage"])
        self.assertFalse(partial["quality"]["production_ready"])

        smoke = bd.build_dashboard_payload(make_layers(), generated_at="2026-12-30T07:00:00+08:00",
                                           smoke=True)
        self.assertEqual(smoke["quality"]["mode"], "unified-live-smoke")
        self.assertTrue(smoke["quality"]["is_smoke"])
        self.assertFalse(smoke["quality"]["production_ready"])
        self.assertIn("本地验证", smoke["snapshot_label"])

    def test_override_is_recorded_in_quality(self):
        layers = make_layers(override=_override())
        layers["industry"]["result"] = _industry_result(selected=False)
        layers["directions"]["selected_ids"] = ["DIR1"]
        payload = bd.build_dashboard_payload(layers, generated_at="2026-12-30T07:00:00+08:00")
        q = payload["quality"]
        self.assertTrue(q["direction_override"])
        self.assertEqual(q["direction_selection"]["source"], "directions_override")
        self.assertEqual(q["overrides"]["selected_ids"], ["DIR1"])
        self.assertEqual(q["mode"], "unified-live-partial")
        self.assertTrue(any("directions-json" in x or "directions override" in x for x in q["limitations"]))
        self.assertEqual(payload["industry"]["selection_source"], "directions_override")

    def test_nan_and_infinity_are_never_written(self):
        self.assertIsNone(bd._json_safe(float("nan")))
        self.assertIsNone(bd._json_safe(float("inf")))
        self.assertIsNone(bd._json_safe(float("-inf")))
        layers = make_layers()
        layers["market"]["result"]["scores"]["T"] = float("nan")
        layers["market"]["result"]["indicators"][0]["raw_values"] = {"x": float("inf")}
        payload = bd.build_dashboard_payload(layers, generated_at="2026-12-30T07:00:00+08:00")
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        self.assertIsNone(payload["market"]["scores"]["T"])

    def test_quality_and_manifest_structure(self):
        payload = bd.build_dashboard_payload(make_layers(reliable=True),
                                             generated_at="2026-12-30T07:00:00+08:00")
        q = payload["quality"]
        self.assertEqual(q["as_of"], "2026-12-29")
        self.assertEqual(payload["as_of"], "2026-12-29")
        self.assertEqual(payload["generated_at"], "2026-12-30T07:00:00+08:00")
        self.assertFalse(q["is_demo"])
        self.assertIn("coverage", q)
        self.assertIn("limitations", q)
        self.assertIn("missing_inputs", q)
        self.assertIn("manifest", q)
        self.assertTrue(str(q["manifest"]["snapshot_id"]).startswith("20261229-"))
        self.assertEqual(payload["snapshot_id"], q["manifest"]["snapshot_id"])
        self.assertEqual(q["coverage"]["market_indicators"], 26)
        self.assertEqual(q["coverage"]["industry_indicators_per_direction"], 43)
        self.assertEqual(q["coverage"]["stock_indicators_per_stock"], 31)
        self.assertEqual(q["coverage"]["stock_candidates"], 3)
        self.assertEqual(q["coverage"]["stock_final_top20"], 2)
        self.assertIn("layer_reports", q)
        self.assertEqual(q["layer_reports"]["market"]["status"], "ok")
        self.assertEqual(q["layer_reports"]["stock"]["status"], "ok")
        self.assertEqual(q["layer_reports"]["stock"]["meta"]["market_or_industry_scores_not_added"], True)
        self.assertEqual(bd.validate_dashboard(payload), [])

    def test_dashboard_validation_rejects_padding_and_fake_scores(self):
        payload = bd.build_dashboard_payload(make_layers(), generated_at="2026-12-30T07:00:00+08:00")
        broken = copy.deepcopy(payload)
        # A fake numeric score on a missing indicator must be rejected.
        broken["stock"]["candidates"][0]["indicators"]["A1"]["score_0_100"] = 50.0
        self.assertTrue(any("A1" in e for e in bd.validate_dashboard(broken)))
        # Padding final_top20 with a non-final candidate must be rejected.
        broken2 = copy.deepcopy(payload)
        broken2["stock"]["final_top20"].append(broken2["stock"]["candidates"][2])
        self.assertTrue(any("final_top20" in e for e in bd.validate_dashboard(broken2)))
        # Demo flags must not pass as real mode.
        broken3 = copy.deepcopy(payload)
        broken3["quality"]["is_demo"] = True
        self.assertTrue(any("is_demo" in e for e in bd.validate_dashboard(broken3)))

    def test_build_parameters_uses_layer_gate_thresholds(self):
        layers = make_layers()
        payload = bd.build_dashboard_payload(layers, generated_at="2026-12-30T07:00:00+08:00")
        params = payload["parameters"]
        self.assertEqual(params["stock_weights"]["trend"], 40.0)
        self.assertEqual(params["hard_gates"]["e4"]["min_adv_med_20"], 0.5)
        self.assertEqual(params["hard_gates"]["e4"]["min_ffmc"], 20.0)
        self.assertEqual(params["hard_gates"]["e4"]["min_listed_days"], 60)
        self.assertEqual(params["filters"]["display_top_n"], 20)
        self.assertEqual(params["stock_indicator_weights"]["B11"], {"weight": 1, "enabled": True})
        self.assertNotIn("A1", params["stock_indicator_weights"])
        self.assertTrue(params["prototype"])


class ComputeLayersTests(unittest.TestCase):
    def _inputs(self):
        return {
            "core": _core(),
            "membership": {"meta": {"asOf": "20261229"}},
            "events": {"meta": {"asOf": "20261229"}},
            "financial": {"meta": {"asOf": "20261229"}},
            "market_context": {"meta": {"asOf": "20261229"}},
            "candidate_context": _ctx(),
        }

    def test_three_layers_are_called_and_industry_directions_reach_stock(self):
        inputs = self._inputs()
        with patch.object(bd.market_aggregation_mod, "compute_market_aggregation",
                          return_value=_market_result()) as market_call, \
             patch.object(bd.industry_layer_mod, "compute_industry_layer",
                          return_value=_industry_result()) as industry_call, \
             patch.object(bd.stock_layer_mod, "compute_stock_layer",
                          return_value=_stock_result()) as stock_call:
            layers = bd.compute_layers(inputs, _inputs_meta(), directions_override=None, top_n=20)
        market_call.assert_called_once()
        self.assertIs(market_call.call_args.args[0], inputs["core"])
        self.assertIs(market_call.call_args.args[1], inputs["market_context"])
        self.assertIs(market_call.call_args.kwargs["events"], inputs["events"])
        self.assertIs(market_call.call_args.kwargs["membership"], inputs["membership"])
        industry_call.assert_called_once()
        self.assertIs(industry_call.call_args.args[0], inputs["core"])
        self.assertIs(industry_call.call_args.args[1], inputs["membership"])
        stock_call.assert_called_once()
        kwargs = stock_call.call_args.kwargs
        self.assertEqual([x["id"] for x in kwargs["directions"]["selected"]], ["DIR1"])
        self.assertEqual(kwargs["directions"]["directionMembers"]["DIR1"], ["S1", "S2"])
        self.assertIs(kwargs["candidate_context"], inputs["candidate_context"])
        self.assertIs(kwargs["financial_raw"], inputs["financial"])
        self.assertTrue(kwargs["market_factors"]["scores"])
        self.assertEqual(kwargs["industry_factors"]["selected_ids"], ["DIR1"])
        self.assertEqual(kwargs["top_n"], 20)
        for name in ("market", "industry", "stock"):
            self.assertEqual(layers[name]["status"], "ok")
        self.assertEqual(layers["directions"]["source"], "industry_layer")

    def test_empty_industry_selection_skips_stock_instead_of_using_all_universe(self):
        inputs = self._inputs()
        with patch.object(bd.market_aggregation_mod, "compute_market_aggregation",
                          return_value=_market_result()), \
             patch.object(bd.industry_layer_mod, "compute_industry_layer",
                          return_value=_industry_result(selected=False)), \
             patch.object(bd.stock_layer_mod, "compute_stock_layer",
                          return_value=_stock_result()) as stock_call:
            layers = bd.compute_layers(inputs, _inputs_meta(), directions_override=None)
        stock_call.assert_not_called()
        self.assertEqual(layers["stock"]["status"], "skipped")
        self.assertIsNone(layers["stock"]["result"])
        self.assertIsNone(layers["directions"]["resolved"])
        self.assertEqual(layers["directions"]["source"], "none")
        self.assertIn("不回退", layers["stock"]["reason"])

    def test_override_is_used_only_when_explicit(self):
        inputs = self._inputs()
        with patch.object(bd.market_aggregation_mod, "compute_market_aggregation",
                          return_value=_market_result()), \
             patch.object(bd.industry_layer_mod, "compute_industry_layer",
                          return_value=_industry_result(selected=False)), \
             patch.object(bd.stock_layer_mod, "compute_stock_layer",
                          return_value=_stock_result()) as stock_call:
            layers = bd.compute_layers(
                inputs, _inputs_meta(), directions_override=_override(),
                directions_path="legacy/directions.json", top_n=20,
            )
        stock_call.assert_called_once()
        self.assertEqual(layers["directions"]["source"], "directions_override")
        self.assertEqual([x["id"] for x in layers["directions"]["resolved"]["selected"]], ["DIR1"])
        self.assertEqual(stock_call.call_args.kwargs["directions"]["directionMembers"]["DIR1"],
                         ["P001.SZ", "P002.SZ", "F001.SZ"])
        payload = bd.build_dashboard_payload(layers, generated_at="2026-12-30T07:00:00+08:00")
        self.assertTrue(payload["quality"]["direction_override"])
        self.assertEqual(payload["quality"]["overrides"]["directions_json"], "legacy/directions.json")
        self.assertEqual(payload["industry"]["selection_source"], "directions_override")

    def test_missing_core_skips_market_and_industry_and_records_reason(self):
        inputs = self._inputs()
        inputs["core"] = None
        with patch.object(bd.market_aggregation_mod, "compute_market_aggregation") as market_call, \
             patch.object(bd.industry_layer_mod, "compute_industry_layer") as industry_call, \
             patch.object(bd.stock_layer_mod, "compute_stock_layer") as stock_call:
            layers = bd.compute_layers(inputs, _inputs_meta(), directions_override=None)
        market_call.assert_not_called()
        industry_call.assert_not_called()
        stock_call.assert_not_called()
        self.assertEqual(layers["market"]["status"], "skipped")
        self.assertEqual(layers["industry"]["status"], "skipped")
        self.assertEqual(layers["stock"]["status"], "skipped")
        self.assertIn("core_market", layers["market"]["reason"])

    def test_industry_retries_without_misaligned_events_and_records_warning(self):
        inputs = self._inputs()
        calls = {"n": 0}

        def fake_industry(core, membership, events, include_members=True):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("as-of mismatch: core meta.asOf=20261229 events meta.asOf=20261225")
            return _industry_result()

        with patch.object(bd.market_aggregation_mod, "compute_market_aggregation",
                          return_value=_market_result()), \
             patch.object(bd.industry_layer_mod, "compute_industry_layer", side_effect=fake_industry), \
             patch.object(bd.stock_layer_mod, "compute_stock_layer",
                          return_value=_stock_result()):
            layers = bd.compute_layers(inputs, _inputs_meta(), directions_override=None)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(layers["industry"]["status"], "ok")
        self.assertTrue(layers["industry"]["warnings"])
        self.assertIn("去掉 events", layers["industry"]["warnings"][0])


LOCAL_SMOKE_FILES = {
    "core": bd.ROOT / "data" / "cache" / "core_market_smoke.pkl.gz",
    "membership": bd.ROOT / "data" / "cache" / "membership_smoke.pkl.gz",
    "events": bd.ROOT / "data" / "cache" / "events.pkl.gz",
    "financial": bd.ROOT / "data" / "cache" / "financial_smoke.pkl.gz",
    "market_context": bd.ROOT / "data" / "cache" / "market_context_smoke.pkl.gz",
    "candidate_context": bd.ROOT / "data" / "cache" / "candidate_context_smoke.pkl.gz",
}
LOCAL_DIRECTIONS = bd.ROOT.parent / "stock-radar" / "data" / "directions.json"


@unittest.skipUnless(
    all(p.is_file() for p in LOCAL_SMOKE_FILES.values()) and LOCAL_DIRECTIONS.is_file(),
    "local 3-day smoke snapshots and stock-radar directions.json are not available",
)
class LocalSmokeIntegrationTests(unittest.TestCase):
    """End-to-end run on the real local 3-day smoke data (writes only to a temp dir)."""

    @classmethod
    def setUpClass(cls):
        # Use a plain file in the OS temp directory.  Some sandboxes deny
        # creating a fresh temporary *subdirectory* but allow files in TEMP.
        fd, name = tempfile.mkstemp(prefix="qr_build_smoke_", suffix=".json")
        os.close(fd)
        out = Path(name)
        cls._tmp_path = out
        cls.out_path = out
        cls.payload = bd.run_build(
            paths={k: str(v) for k, v in LOCAL_SMOKE_FILES.items()},
            smoke=True,
            directions_json=str(LOCAL_DIRECTIONS),
            out_path=out,
            generated_at="2026-12-30T07:00:00+08:00",
            write=True,
            pretty=False,
        )
        cls.text = out.read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        for path in (cls._tmp_path, cls._tmp_path.with_name(cls._tmp_path.name + ".tmp")):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def _strict_loads(self, text):
        def reject(value):
            raise ValueError(f"non-strict JSON constant: {value}")
        return json.loads(text, parse_constant=reject)

    def test_smoke_json_is_strict_and_real_mode(self):
        parsed = self._strict_loads(self.text)
        p = self.payload
        self.assertFalse(parsed["quality"]["is_demo"])
        self.assertFalse(parsed["is_demo"])
        self.assertEqual(parsed["quality"]["mode"], "unified-live-smoke")
        self.assertTrue(parsed["quality"]["is_smoke"])
        self.assertTrue(parsed["quality"]["direction_override"])
        self.assertFalse(parsed["quality"]["production_ready"])
        self.assertEqual(parsed["as_of"], "2026-12-29")
        self.assertEqual(parsed["generated_at"], "2026-12-30T07:00:00+08:00")
        self.assertEqual(p["as_of"], "2026-12-29")
        self.assertEqual(p["schema_version"], "unified-v0.1")
        self.assertIn("20261229-", p["snapshot_id"])
        self.assertTrue(p["quality"]["overrides"]["selected_ids"])
        self.assertEqual(
            p["quality"]["direction_selection"]["source"], "directions_override"
        )
        self.assertEqual(len(p["quality"]["overrides"]["selected_ids"]), 5)
        self.assertEqual(bd.validate_dashboard(parsed), [])

    def test_smoke_three_layers_are_really_connected(self):
        p = self.payload
        q = p["quality"]
        self.assertEqual(q["layer_reports"]["market"]["status"], "ok")
        self.assertEqual(q["layer_reports"]["industry"]["status"], "ok")
        self.assertEqual(q["layer_reports"]["stock"]["status"], "ok")
        self.assertEqual(len(p["market"]["indicators"]), 26)
        self.assertEqual(len(p["industry"]["candidates"]), 39)
        self.assertEqual(len(p["industry"]["selected"]), 5)
        for cand in p["industry"]["candidates"]:
            self.assertEqual(len(cand["indicators"]), 43)
        self.assertEqual(len(p["stock"]["candidates"]), 161)
        self.assertEqual(len(p["stock"]["final_top20"]), 0)
        self.assertEqual(len(p["stock"]["gate_failed"]), 161)
        # The exact percentage depends on how much mainbz/A-D evidence the
        # local smoke fixture contains; the integration contract is only that
        # coverage is finite, low in this 3-day/one-period smoke, and honestly
        # reported (never padded to 100).
        average_coverage = p["stock"]["layer_quality"]["average_coverage"]
        self.assertIsInstance(average_coverage, (int, float))
        self.assertGreater(average_coverage, 5)
        self.assertLess(average_coverage, 40)
        self.assertEqual(q["coverage"]["market_indicators_scored"], 1)
        self.assertEqual(q["coverage"]["industry_eligible_count"], 0)
        self.assertEqual(q["coverage"]["industry_candidates_in_snapshot"], 39)
        self.assertEqual(q["coverage"]["direction_source"], "directions_override")

    def test_smoke_stock_indicators_allowed_statuses_and_no_fake_numbers(self):
        p = self.payload
        for rec in p["stock"]["candidates"]:
            self.assertEqual(set(rec["indicators"]), set(bd.STOCK_KEYS))
            for iid, ind in rec["indicators"].items():
                self.assertIn(ind["status"], bd.STOCK_ALLOWED_STATUSES, f"{rec['code']} {iid}")
                if ind["status"] not in bd.STOCK_SCORE_STATUSES:
                    self.assertIsNone(ind["score_0_100"], f"{rec['code']} {iid}")
            # A1-A4 / D1-D5 are reference-only layers.  They are no longer
            # placeholders, but they must never be fabricated: a non-score
            # status still has no numeric score, and an uncovered news source
            # still yields a null D1.
            for iid in ("A1", "A2", "A3", "D1", "D2", "D3", "D4", "D5"):
                self.assertIn(rec["indicators"][iid]["status"], bd.STOCK_ALLOWED_STATUSES)
                if rec["indicators"][iid]["status"] not in bd.STOCK_SCORE_STATUSES:
                    self.assertIsNone(rec["indicators"][iid]["score_0_100"])
            news = rec["news"]
            self.assertIn(news["status"], {"missing", "partial", "covered"})
            if not news.get("coverage"):
                self.assertIsNone(news["D1"])
            else:
                self.assertIsNotNone(news["D1"])
            self.assertIn("permission", rec)
            self.assertIn("hard_gates", rec)
            self.assertIn("direction_memberships", rec)
            self.assertIn("price", rec)
        # candidate_context has announcements for 160 of 161 smoke candidates;
        # evidence must be real (not synthesized for the one empty candidate).
        self.assertTrue(any(rec["evidence"] for rec in p["stock"]["candidates"]))
        self.assertEqual(p["quality"].get("placeholder_indicators", []), [])

    def test_smoke_top20_no_padding_and_quality_is_honest(self):
        p = self.payload
        final = p["stock"]["final_top20"]
        flagged = [c for c in p["stock"]["candidates"] if c["is_final_top20"]]
        self.assertEqual([c["code"] for c in final], [c["code"] for c in flagged])
        self.assertEqual(len(final), 0)  # 3-day E4 cannot be verified -> honest empty Top20
        q = p["quality"]
        self.assertTrue(q["low_coverage"])
        self.assertEqual(q["coverage"]["market_history_days"], 3)
        self.assertFalse(q["coverage"]["market_scores_reliable"])
        self.assertFalse(q["coverage"]["industry_history_sufficient"])
        self.assertIn("smoke", q["mode"])
        self.assertTrue(any("3 个交易日" in x for x in q["limitations"]))
        self.assertTrue(any("Top20 0" in x or "最终 Top20 0" in x for x in [q["limitations"][0]]))


if __name__ == "__main__":
    unittest.main()
