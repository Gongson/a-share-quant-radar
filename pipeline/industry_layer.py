"""Industry / concept layer (V1.1 core 43 + V0.2.1 direction filter).

This module is the Python port of the legacy ``theme-radar`` industry layer
plus the V0.2.1 direction layer that used to live in ``stock-radar``.

It is intentionally self-contained:

* it reads only the unified snapshots (``core_market.pkl.gz`` and
  ``membership.pkl.gz``); an optional events snapshot is validated for
  as-of alignment but is not required by any current metric;
* raw prices are never transformed here.  It calls the shared
  ``base_panel.panel_from_unified_snapshot`` + ``build_daily_panel`` so all
  layers use the same adjusted prices and log returns;
* no missing percentile is replaced by the old neutral 50 and no missing
  return is replaced by 0.  Missing inputs stay ``None`` and the affected
  indicators use ``status="missing"``;
* the 43 indicators are the V1.1 core indicators 1.1-6.7 (category 7 news
  items were never part of the old core 43 and remain out of scope).

The result is a plain dictionary that is JSON serialisable after
``_jsonable``; the CLI writes it as UTF-8 JSON.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import pickle
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

try:  # package import (pytest / python -m pipeline.industry_layer)
    from .base_panel import build_daily_panel, panel_from_unified_snapshot
    from .preprocess import percentile_rank
except ImportError:  # direct script execution
    from base_panel import build_daily_panel, panel_from_unified_snapshot
    from preprocess import percentile_rank


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORE = ROOT / "data" / "cache" / "core_market.pkl.gz"
DEFAULT_MEMBERSHIP = ROOT / "data" / "cache" / "membership.pkl.gz"
DEFAULT_EVENTS = ROOT / "data" / "cache" / "events.pkl.gz"
DEFAULT_OUT = ROOT / "data" / "industry_layer.json"
SMOKE_CORE = ROOT / "data" / "cache" / "core_market_smoke.pkl.gz"
SMOKE_MEMBERSHIP = ROOT / "data" / "cache" / "membership_smoke.pkl.gz"
SMOKE_EVENTS = ROOT / "data" / "cache" / "events_smoke.pkl.gz"
SHANGHAI = ZoneInfo("Asia/Shanghai")

SCHEMA_VERSION = "industry-layer-v1.1-core43-dir-v0.2.1"

# Old theme-radar weights / thresholds (prototype, not calibrated).
DEFAULT_WEIGHTS = {"R": 0.35, "B": 0.25, "A": 0.20, "L": 0.10, "P": 0.10}
DEFAULT_THRESHOLDS = {"R": 70, "B": 55, "A": 50, "P": 50, "C": 80}

TYPE_META = [
    {"key": "concept", "label": "概念题材", "short": "概念", "en": "CONCEPT THEMES"},
    {"key": "industry_l1", "label": "申万一级", "short": "行业一级", "en": "SW LEVEL 1"},
    {"key": "industry_l2", "label": "申万二级", "short": "行业二级", "en": "SW LEVEL 2"},
]

CAT_META = [
    {"key": "relative", "no": "01", "label": "相对强度", "en": "RELATIVE STRENGTH"},
    {"key": "breadth", "no": "02", "label": "参与广度", "en": "BREADTH"},
    {"key": "attention", "no": "03", "label": "成交与关注", "en": "ATTENTION"},
    {"key": "leadership", "no": "04", "label": "龙头与接力", "en": "LEADERSHIP"},
    {"key": "persistence", "no": "05", "label": "持续性", "en": "PERSISTENCE"},
    {"key": "risk", "no": "06", "label": "拥挤与风险", "en": "CROWDING & RISK"},
]
CAT_LABELS = {c["key"]: c["label"] for c in CAT_META}

MIN_MEMBERS = 8                       # legacy basket "reliable" threshold
MIN_DIRECTION_MEMBERS = 15            # V0.2.1 direction member threshold
ALLOWED_STATES = ("确认热点", "观察 / 升温")
RECENT_DAYS = 25                      # recent concept snapshot window (old)
HISTORY_WINDOW = 250                  # max lookback actually used (P_vhist / shareHist)
MIN_FULL_HISTORY_DAYS = 25            # 5/10/20-day windows + 20-day RS history
PVHIST_MIN_OBS = 10                   # old P_vhist minimum observation rule
Q_MIN_COUNT = 2                       # do not invent a cross-sectional rank from 1 basket
OVERLAP_THRESHOLD = 0.50
MAX_DIRECTIONS = 5
DIRECTION_WEIGHTS = {"emotion": 0.25, "funds": 0.25, "concentration": 0.25, "risk_safety": 0.25}

# Same non-theme concept filter as the old theme-radar implementation.
THEME_EXCLUDE_RE = re.compile(
    r"^昨日|昨日|^最近|^近期|新高|新低|涨停|炸板|首板|连板|多板|触板|"
    r"重仓|新进|独门|增仓|减仓|融资融券|转债标的|"
    r"HS300|上证50|中证500|中证1000|中证2000|中证A50|深证100|深成500|央视50|富时罗素|MSCI|标准普尔|标普|成分股|成份|"
    r"微盘|小盘|大盘|中盘|风格|破净|破发|低价股|ST股|百元股|次新|新股|"
    r"股权激励|员工持股|回购|解禁|减持计划|股权转让|股权分散|股权集中|股东户数|个人持股|"
    r"预增|预减|扭亏|首亏|业绩预|业绩超预期|"
    r"高股息|红利股|价值股|高成长|低市盈率|高市盈率|高市净率|低市净率|高贝塔|高换手|高振幅|高应收|高质押|高商誉|高负债|绩优|微利|亏损股|连续增长|"
    r"成交前十|资金前十|龙虎榜|送转|摘帽|"
    r"基金独门|基金增仓|基金减仓|机构增仓|机构减仓|北向重仓|北上重仓|"
    r"融资融券|机构重仓|基金重仓|私募重仓|社保重仓|QFII重仓|"
    r"控制权变更|久不分红|疑似减持|减持受限|增发|定增|配股"
)


# ---------------------------------------------------------------------------
# Small numeric / formatting helpers
# ---------------------------------------------------------------------------
def _finite(value) -> bool:
    return (
        value is not None
        and isinstance(value, (int, float, np.integer, np.floating, bool))
        and not isinstance(value, (str, bytes))
        and math.isfinite(float(value))
    )


def _num(value):
    """Return a finite float or None."""
    return float(value) if _finite(value) else None


def _round(value, digits=6):
    return round(float(value), digits) if _finite(value) else None


def _clamp(value, lo=0.0, hi=100.0):
    return max(lo, min(hi, value))


def _nanmean_safe(values):
    arr = np.asarray(values, dtype=float)
    arr = arr[np.isfinite(arr)]
    return float(arr.mean()) if arr.size else math.nan


def _window_sum(series, end, h):
    """Sum the last h log returns ending at index end; all h must be finite."""
    start = end - h + 1
    if start < 0 or end >= len(series):
        return math.nan
    seg = np.asarray(series[start : end + 1], dtype=float)
    if seg.size != h or not np.all(np.isfinite(seg)):
        return math.nan
    return float(np.sum(seg))


def _fmt_pct(value, digits=1, signed=True):
    """Format a decimal ratio / log return as a percentage string."""
    if not _finite(value):
        return "—"
    v = float(value) * 100.0
    return f"{v:+.{digits}f}%" if signed else f"{v:.{digits}f}%"


def _fmt_num(value, digits=1, suffix=""):
    if not _finite(value):
        return "—"
    return f"{float(value):.{digits}f}{suffix}"


def _positive_tone(p, high, low, mid="中性", high_tone="warm", mid_tone="neutral", low_tone="cool"):
    if p is None or not _finite(p):
        return "neutral", "数据不足"
    p = _clamp(float(p))
    if p >= 70:
        return high_tone, high
    if p >= 45:
        return mid_tone, mid
    return low_tone, low


def _risk_tone(p, high="高位风险", low="低位", mid="中性"):
    if p is None or not _finite(p):
        return "neutral", "数据不足"
    p = _clamp(float(p))
    if p >= 80:
        return "risk", high
    if p >= 60:
        return "warn", "偏高"
    if p <= 30:
        return "good", low
    return "neutral", mid


def _series_ranks(values, min_count=Q_MIN_COUNT):
    """Centered midrank percentile via the shared preprocess primitive.

    Missing values stay NaN and are converted to None by callers.  Unlike the
    legacy ``rank_scores`` this returns (midrank - 0.5) / n * 100 and refuses
    to create a cross-sectional percentile from a single observation.
    """
    s = pd.Series(list(values), dtype=float)
    return percentile_rank(s, min_count=min_count).tolist()


def _jsonable(value):
    """Recursively convert numpy scalars/arrays and NaN to JSON-safe values."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        x = float(value)
        return x if math.isfinite(x) else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def load_snapshot(path):
    with gzip.open(path, "rb") as f:
        return pickle.load(f)


# ---------------------------------------------------------------------------
# Input validation / membership helpers
# ---------------------------------------------------------------------------
def _validate_asof(core_snapshot, membership_snapshot, events_snapshot=None):
    core_meta = core_snapshot.get("meta") or {}
    mem_meta = membership_snapshot.get("meta") or {}
    core_asof = str(core_meta.get("asOf") or "")
    mem_asof = str(mem_meta.get("asOf") or "")
    if not core_asof:
        raise ValueError("core snapshot meta.asOf is required")
    if not mem_asof:
        raise ValueError("membership snapshot meta.asOf is required")
    if core_asof != mem_asof:
        raise ValueError(
            f"as-of mismatch: core meta.asOf={core_asof} membership meta.asOf={mem_asof}"
        )
    if events_snapshot is not None:
        ev_asof = str((events_snapshot.get("meta") or {}).get("asOf") or "")
        if ev_asof and ev_asof != core_asof:
            raise ValueError(
                f"as-of mismatch: core meta.asOf={core_asof} events meta.asOf={ev_asof}"
            )
    return core_asof


def _industry_maps_for_dates(records, dates, code_to_i):
    """Rebuild point-in-time SW level-1/level-2 member maps for each date.

    Mirrors legacy rule: include when in_date <= day, exclude when
    out_date <= day.  Members not present in the core universe are ignored.
    """
    prepared = []
    for rec in records:
        code = str(rec.get("ts_code") or "")
        col = code_to_i.get(code)
        if col is None:
            continue
        l1 = str(rec.get("l1_name") or "")
        l2 = str(rec.get("l2_name") or "")
        if not l1:
            continue
        prepared.append((col, l1, l2, str(rec.get("in_date") or ""), str(rec.get("out_date") or "")))

    l1_by_date = {}
    l2_by_date = {}
    for day in dates:
        l1 = {}
        l2 = {}
        for col, l1_name, l2_name, in_date, out_date in prepared:
            if in_date and in_date > day:
                continue
            if out_date and out_date <= day:
                continue
            l1.setdefault(l1_name, set()).add(col)
            if l2_name:
                l2.setdefault((l1_name, l2_name), set()).add(col)
        l1_by_date[day] = l1
        l2_by_date[day] = l2
    return l1_by_date, l2_by_date


def _limit_maps(block):
    """Return (up_set, down_set, limit_times) for a market day, or None.

    ``None`` means the limit_list_d-derived field was not present in the
    snapshot (a data gap).  An empty dict is a valid observation of "no limit
    events" and produces empty sets, not None.
    """
    if not isinstance(block, dict):
        return None
    if "limits" not in block or block.get("limits") is None:
        return None
    limits = block.get("limits")
    if not isinstance(limits, dict):
        return None
    up, down, times = set(), set(), {}
    for code, rows in limits.items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            flag = str(row.get("limit") or "")
            if flag == "U":
                up.add(str(code))
                try:
                    times[str(code)] = max(times.get(str(code), 0), int(float(row.get("limit_times") or 0)))
                except (TypeError, ValueError):
                    pass
            elif flag == "Z":
                down.add(str(code))
    return up, down, times


def _dense(panel, dates, codes, column):
    """Pivot one shared-panel column to a date x code float matrix."""
    if column not in panel.columns:
        return np.full((len(dates), len(codes)), np.nan, dtype=float)
    sub = panel[["trade_date", "ts_code", column]]
    pivot = sub.pivot(index="trade_date", columns="ts_code", values=column)
    pivot = pivot.reindex(index=dates, columns=codes)
    return pivot.to_numpy(dtype=float)


# ---------------------------------------------------------------------------
# Direction selection (pure helper; also unit-tested directly)
# ---------------------------------------------------------------------------
def _selection_summary(c):
    return {
        "id": c.get("id"),
        "name": c.get("name"),
        "full_name": c.get("fullName", c.get("name")),
        "type": c.get("type"),
        "type_label": c.get("typeLabel"),
        "state": c.get("state"),
        "n_eff": c.get("nEff"),
        "member_count": c.get("memberCount", len(c.get("members") or [])),
        "is_primary": bool(c.get("isPrimary", True)),
        "DirScore": _round(c.get("DirScore"), 6),
        "dir_score": _round((c.get("DirScore") * 100.0) if _finite(c.get("DirScore")) else None, 4),
        "components": {k: _round(v, 6) for k, v in (c.get("components") or {}).items()},
        "direction_missing": list(c.get("direction_missing") or []),
        "selected": False,
        "rank": None,
        "max_overlap": None,
        "overlap_with": None,
        "exclusion_reasons": [],
    }


def select_directions(
    candidates,
    *,
    max_directions=MAX_DIRECTIONS,
    min_members=MIN_DIRECTION_MEMBERS,
    overlap_threshold=OVERLAP_THRESHOLD,
    allowed_states=ALLOWED_STATES,
):
    """V0.2.1 direction admission + overlap dedup + at most five.

    Parameters
    ----------
    candidates : list[dict]
        One dict per basket with at least ``id, name, state, nEff,
        memberCount, isPrimary, DirScore, members``.  ``members`` is an
        iterable of current in-universe member codes.

    Rules (legacy order):
      1. state in {确认热点, 观察 / 升温};
      2. effective members >= 15 AND current member count >= 15;
      3. concepts must be primary clusters;
      4. finite DirScore;
      5. sorted by DirScore descending, merge when overlap
         intersection / min(len(a), len(b)) >= 0.50;
      6. keep at most 5; no padding.

    Unlike the legacy script, all eligible candidates are audited even after
    five selections (excluded with ``max_directions_reached``).
    """
    excluded = []
    eligible = []
    for c in candidates:
        reasons = []
        state = c.get("state")
        if state not in allowed_states:
            if state is None or state == "数据不足":
                reasons.append("state_insufficient")
            else:
                reasons.append(f"state_not_allowed:{state}")
        n_eff = c.get("nEff")
        if n_eff is None or int(n_eff) < min_members:
            reasons.append(f"n_eff_below_min:{n_eff}<{min_members}")
        member_count = c.get("memberCount", len(c.get("members") or []))
        if member_count is None or int(member_count) < min_members:
            reasons.append(f"members_below_min:{member_count}<{min_members}")
        if c.get("type") == "concept" and not c.get("isPrimary", True):
            reasons.append("not_primary_cluster")
        if not _finite(c.get("DirScore")):
            missing = c.get("direction_missing") or []
            reasons.append("dirscore_missing" + (":" + ",".join(missing) if missing else ""))
        if reasons:
            summary = _selection_summary(c)
            summary["exclusion_reasons"] = reasons
            excluded.append(summary)
        else:
            eligible.append(c)

    # Stable sort: ties keep the legacy basket order (l1, l2, concepts).
    eligible_sorted = sorted(eligible, key=lambda x: -float(x["DirScore"]))
    selected = []
    audit = []
    for c in eligible_sorted:
        members = set(c.get("members") or [])
        max_overlap = 0.0
        overlap_with = None
        for s in selected:
            s_members = set(s.get("members") or [])
            inter = len(members & s_members)
            denom = min(len(members), len(s_members))
            ov = inter / denom if denom else 0.0
            if ov > max_overlap:
                max_overlap, overlap_with = ov, s.get("name")
        entry = _selection_summary(c)
        entry["max_overlap"] = _round(max_overlap, 6)
        entry["overlap_with"] = overlap_with
        if len(selected) >= max_directions:
            entry["exclusion_reasons"] = [f"max_directions_reached:{max_directions}"]
            excluded.append(entry)
        elif max_overlap >= overlap_threshold:
            entry["exclusion_reasons"] = [
                f"overlap>={overlap_threshold}:{overlap_with}:{max_overlap:.4f}"
            ]
            excluded.append(entry)
        else:
            c2 = dict(c)
            c2["rank"] = len(selected) + 1
            selected.append(c2)
            entry["selected"] = True
            entry["rank"] = c2["rank"]
        audit.append(entry)
    return {
        "eligible": eligible_sorted,
        "selected": selected,
        "overlap_audit": audit,
        "excluded": excluded,
    }


# ---------------------------------------------------------------------------
# Indicator construction (43 cards)
# ---------------------------------------------------------------------------
def _indicator(
    *,
    id_,
    cat,
    name,
    raw_value,
    raw_values,
    display_value,
    score,
    status,
    signal,
    tone,
    note,
    theme_only=False,
    applicable=True,
    score_basis,
    missing_inputs=None,
    subitems=None,
):
    score = _round(score, 4)
    polarity = "risk" if (cat == "risk" or id_ == "3.4") else ("flag" if id_ in ("1.7", "3.5", "6.6") else "positive")
    return {
        "id": id_,
        "cat": cat,
        "group": cat,
        "group_label": CAT_LABELS.get(cat, cat),
        "name": name,
        "status": status,
        "raw_value": _jsonable(raw_value),
        "raw_values": _jsonable(raw_values),
        "display_value": display_value,
        "value": display_value,
        "score": score,
        "score_0_100": score,
        "pct": score,
        "signal": signal,
        "tone": tone,
        "tone_class": tone,
        "tone_label": signal,
        "note": note,
        "theme_only": bool(theme_only),
        "themeOnly": bool(theme_only),
        "applicable": bool(applicable),
        "score_basis": score_basis,
        "missing_inputs": list(missing_inputs or []),
        "subitems": _jsonable(subitems or {}),
        "evidence": {},
    }


def build_indicators(b):
    """Build the 43 V1.1 core indicator cards for one basket.

    ``b["raw"]`` contains full-precision values, ``b["q"]`` contains the
    cross-sectional percentiles (None when missing/insufficient).  Composite
    scores that require a missing percentile are None, never neutral 50.
    """
    r = b["raw"]
    q = b["q"]
    is_concept = b["type"] == "concept"
    out = []

    def theme_only_status():
        if is_concept:
            return None
        return "not_applicable"

    def add(
        id_, cat, name, raw_value, raw_values, display_value, score, note,
        theme_only=False, score_basis="percentile", missing_inputs=None,
        signal=None, tone=None, status=None, subitems=None,
    ):
        if theme_only and not is_concept:
            out.append(_indicator(
                id_=id_, cat=cat, name=name, raw_value=None, raw_values={},
                display_value="—", score=None, status="not_applicable",
                signal="仅题材", tone="neutral", note=note, theme_only=True,
                applicable=False, score_basis="not_applicable",
                missing_inputs=[], subitems={},
            ))
            return
        if status is None:
            status = "scored" if (score is not None and _finite(score)) else "missing"
        out.append(_indicator(
            id_=id_, cat=cat, name=name, raw_value=raw_value, raw_values=raw_values,
            display_value=display_value, score=score, status=status,
            signal=signal or ("数据不足" if status == "missing" else ""),
            tone=tone or ("neutral" if status in ("missing", "not_applicable") else "neutral"),
            note=note, theme_only=theme_only, applicable=True,
            score_basis=score_basis, missing_inputs=missing_inputs if status == "missing" else [],
            subitems=subitems,
        ))

    def qv(*keys):
        return {f"q_{k}": _round(q.get(k), 4) for k in keys}

    def missing_from_raw(*keys):
        return [k for k in keys if not _finite(r.get(k))]

    def missing_q(*keys):
        return [f"q_{k}" for k in keys if q.get(k) is None]

    # --- 01 relative strength (7) ------------------------------------------
    p = q.get("E20")
    tone, sig = _positive_tone(p, "偏强", "偏弱")
    add("1.1", "relative", "多周期累计收益", r["R20"], {"R5": r["R5"], "R20": r["R20"]},
        f"5日 {_fmt_pct(r['R5'])} · 20日 {_fmt_pct(r['R20'])}", p,
        "相对基准的原始收益底色；用于判断进攻/防御，不单独决定热度。",
        missing_inputs=(missing_from_raw("R5", "R20") + missing_q("E20")), signal=sig, tone=tone,
        score_basis="percentile:E20", subitems=qv("E20"))

    qs = [q.get("E5"), q.get("E10"), q.get("E20")]
    p = float(np.mean(qs)) if all(x is not None for x in qs) else None
    tone, sig = _positive_tone(p, "超额占优", "相对落后", high_tone="hot")
    add("1.2", "relative", "相对基准超额收益", r["E20"], {"E5": r["E5"], "E10": r["E10"], "E20": r["E20"]},
        f"5日 {_fmt_pct(r['E5'])} · 20日 {_fmt_pct(r['E20'])}", p,
        "相对全A等权基准的超额；正超额窗口数进入确认条件。",
        missing_inputs=(missing_from_raw("E5", "E10", "E20") + missing_q("E5", "E10", "E20")),
        signal=sig, tone=tone, score_basis="mean_percentile:E5,E10,E20", subitems=qv("E5", "E10", "E20"))

    p = q.get("Eadj5")
    tone, sig = _positive_tone(p, "超额仍在", "更像市值基准", high_tone="good")
    add("1.3", "relative", "风格/行业匹配超额", r["Eadj5"], {"Eadj5": r["Eadj5"]},
        f"5日 {_fmt_pct(r['Eadj5'])}", p,
        "用全A自由流通市值加权基准近似；并非严格行业/风格匹配，作为稳健性参考。",
        missing_inputs=(missing_from_raw("Eadj5") + missing_q("Eadj5")), signal=sig, tone=tone,
        score_basis="percentile:Eadj5", subitems=qv("Eadj5"))

    p = q.get("AE5")
    if _finite(r["AE5"]):
        tone, sig = ("warm", "超额升温") if r["AE5"] > 0 else ("cool", "超额放缓")
    else:
        tone, sig = "neutral", "数据不足"
    add("1.4", "relative", "超额收益加速度", r["AE5"], {"AE5": r["AE5"]},
        f"5日变化 {_fmt_pct(r['AE5'])}", p,
        "当前5日超额相对5日前的变化；升温与短线过热共用同一观察值。",
        missing_inputs=(missing_from_raw("AE5") + missing_q("AE5")), signal=sig, tone=tone,
        score_basis="percentile:AE5", subitems=qv("AE5"))

    nplus = r["Nplus"]
    p = (float(nplus) / 3.0 * 100.0) if nplus is not None else None
    tone, sig = ("warm", "多窗口同向") if nplus is not None and nplus >= 2 else (
        ("cool", "同向性不足") if nplus is not None else ("neutral", "数据不足"))
    add("1.5", "relative", "正超额窗口数", nplus, {"Nplus": nplus, "windows": 3},
        f"{nplus} / 3" if nplus is not None else "—", p,
        "5/10/20日窗口中有几个取得正超额；至少2个才满足确认条件。",
        missing_inputs=missing_from_raw("E5", "E10", "E20"), signal=sig, tone=tone,
        score_basis="direct:Nplus/3*100", subitems={})

    add("1.6", "relative", "相对强度综合分", r["S_R"], {"S_R": r["S_R"]},
        _fmt_num(r["S_R"], 1), r["S_R"],
        "0.40·Q(E5)+0.35·Q(E10)+0.25·Q(E20)，同类横截面分位。",
        missing_inputs=missing_q("E5", "E10", "E20"),
        signal=_positive_tone(r["S_R"], "显著偏强", "显著偏弱", high_tone="hot")[1],
        tone=_positive_tone(r["S_R"], "显著偏强", "显著偏弱", high_tone="hot")[0],
        score_basis="composite:S_R", subitems=qv("E5", "E10", "E20"))

    if _finite(r["E5"]) and _finite(r["R5"]):
        if r["E5"] > 0 and r["R5"] > 0:
            value, tone, sig = "进攻型强势", "warm", "绝对收益 + 超额为正"
        elif r["E5"] > 0:
            value, tone, sig = "防御型相对强势", "cool", "相对抗跌 / 绝对收益非正"
        else:
            value, tone, sig = "落后 / 非进攻", "neutral", "未取得正超额"
        add("1.7", "relative", "进攻/防御标记", value, {"R5": r["R5"], "E5": r["E5"]},
            value, None, "区分绝对上涨下的进攻型热点与下跌市场中的相对抗跌。",
            status="info", signal=sig, tone=tone, score_basis="rule_classification", subitems={})
    else:
        add("1.7", "relative", "进攻/防御标记", None, {"R5": r["R5"], "E5": r["E5"]},
            "—", None, "区分绝对上涨下的进攻型热点与下跌市场中的相对抗跌。",
            status="missing", score_basis="rule_classification",
            missing_inputs=missing_from_raw("R5", "E5"), signal="数据不足", tone="neutral")

    # --- 02 breadth (7) -----------------------------------------------------
    qs = [q.get("Brel5"), q.get("Brel20")]
    p = float(np.mean(qs)) if all(x is not None for x in qs) else None
    tone, sig = _positive_tone(p, "扩散", "收缩", high_tone="good", low_tone="cool")
    add("2.1", "breadth", "相对上涨广度", r["Brel20"], {"Brel5": r["Brel5"], "Brel20": r["Brel20"]},
        f"5日 {_fmt_pct(r['Brel5'], 0, False)} · 20日 {_fmt_pct(r['Brel20'], 0, False)}", p,
        "近5/20日中跑赢市场的成分股占比。",
        missing_inputs=(missing_from_raw("Brel5", "Brel20") + missing_q("Brel5", "Brel20")),
        signal=sig, tone=tone, score_basis="mean_percentile:Brel5,Brel20", subitems=qv("Brel5", "Brel20"))

    qs = [q.get("Babs5"), q.get("Babs20")]
    p = float(np.mean(qs)) if all(x is not None for x in qs) else None
    tone, sig = _positive_tone(p, "赚钱面广", "赚钱面窄", high_tone="good")
    add("2.2", "breadth", "绝对上涨广度", r["Babs20"], {"Babs5": r["Babs5"], "Babs20": r["Babs20"]},
        f"5日 {_fmt_pct(r['Babs5'], 0, False)} · 20日 {_fmt_pct(r['Babs20'], 0, False)}", p,
        "近5/20日取得正收益的成分股占比；与相对广度联读可区分普涨与抗跌。",
        missing_inputs=(missing_from_raw("Babs5", "Babs20") + missing_q("Babs5", "Babs20")),
        signal=sig, tone=tone, score_basis="mean_percentile:Babs5,Babs20", subitems=qv("Babs5", "Babs20"))

    p = q.get("BMA20")
    tone, sig = _positive_tone(p, "均线扩散", "均线收缩", high_tone="good")
    add("2.3", "breadth", "均线之上广度", r["BMA20"], {"BMA20": r["BMA20"]},
        _fmt_pct(r["BMA20"], 0, False), p,
        "复权收盘价高于20日均线的成分股占比。",
        missing_inputs=(missing_from_raw("BMA20") + missing_q("BMA20")), signal=sig, tone=tone,
        score_basis="percentile:BMA20", subitems=qv("BMA20"))

    p = q.get("BNHL20")
    tone, sig = _positive_tone(p, "新高占优", "新低占优", high_tone="warm")
    add("2.4", "breadth", "新高新低净广度", r["BNHL20"], {"BNHL20": r["BNHL20"]},
        _fmt_pct(r["BNHL20"], 0), p,
        "20日创新高占比 − 创新低占比；正值表示趋势领导力占优。",
        missing_inputs=(missing_from_raw("BNHL20") + missing_q("BNHL20")), signal=sig, tone=tone,
        score_basis="percentile:BNHL20", subitems=qv("BNHL20"))

    p = q.get("Dw5")
    tone, sig = _positive_tone(p, "等权更强", "市值权重更强", mid="均衡", high_tone="warm")
    add("2.5", "breadth", "等权与市值加权收益差", r["Dw5"], {"Dw5": r["Dw5"]},
        _fmt_pct(r["Dw5"]), p,
        "5日等权收益 − 自由流通市值加权收益；识别中小盘扩散或权重股拉动。",
        missing_inputs=(missing_from_raw("Dw5") + missing_q("Dw5")), signal=sig, tone=tone,
        score_basis="percentile:Dw5", subitems=qv("Dw5"))

    p = q.get("EexK")
    tone, sig = _positive_tone(p, "头部剔除后仍正", "依赖头部", high_tone="good")
    add("2.6", "breadth", "剔除头部贡献后的残余超额", r["EexK"], {"EexK": r["EexK"]},
        _fmt_pct(r["EexK"]), p,
        "剔除贡献最大1–3只后的5日等权超额；>0才说明不只是单票行情。",
        missing_inputs=(missing_from_raw("EexK") + missing_q("EexK")), signal=sig, tone=tone,
        score_basis="percentile:EexK", subitems=qv("EexK"))

    tone, sig = _positive_tone(r["S_B"], "扩散健康", "扩散收缩", high_tone="good")
    add("2.7", "breadth", "广度综合分（扩散健康）", r["S_B"], {"S_B": r["S_B"]},
        _fmt_num(r["S_B"], 1), r["S_B"],
        "相对广度、均线之上、残余超额、新高新低合成的扩散健康度。",
        missing_inputs=missing_q("Brel5", "Brel20", "BMA20", "EexK", "BNHL20"),
        signal=sig, tone=tone, score_basis="composite:S_B",
        subitems=qv("Brel5", "Brel20", "BMA20", "EexK", "BNHL20"))

    # --- 03 attention (7) ---------------------------------------------------
    p = q.get("v")
    tone, sig = _positive_tone(p, "关注度高", "关注度低", high_tone="warm")
    add("3.1", "attention", "成交额占比", r["v"], {"v": r["v"]},
        _fmt_pct(r["v"], 2, False), p,
        "该板块成交额 / 全市场A股成交额；概念按唯一成分股计算。",
        missing_inputs=(missing_from_raw("v") + missing_q("v")), signal=sig, tone=tone,
        score_basis="percentile:v", subitems=qv("v"))

    p = q.get("dv")
    tone, sig = _positive_tone(p, "成交升温", "成交降温", high_tone="warm")
    add("3.2", "attention", "成交占比变化（5日对20日）", r["dv"], {"dv": r["dv"]},
        _fmt_pct(r["dv"]), p,
        "近5日平均成交占比相对近20日的抬升幅度；配合E>0才是量价同向。",
        missing_inputs=(missing_from_raw("dv") + missing_q("dv")), signal=sig, tone=tone,
        score_basis="percentile:dv", subitems=qv("dv"))

    p = q.get("dv1")
    tone, sig = _positive_tone(p, "单日脉冲", "单日降温", high_tone="warm")
    add("3.3", "attention", "单日成交占比冲击", r["dv1"], {"dv1": r["dv1"]},
        _fmt_pct(r["dv1"]), p,
        "当日成交占比相对前20日均值的变化；单日冲击只作脉冲观察。",
        missing_inputs=(missing_from_raw("dv1") + missing_q("dv1")), signal=sig, tone=tone,
        score_basis="percentile:dv1", subitems=qv("dv1"))

    p = _num(r["Pvhist"])
    tone, sig = _risk_tone(p, "历史高拥挤", "历史低位")
    add("3.4", "attention", "成交占比历史分位", p, {"Pvhist": p, "shareHistObservations": r.get("shareHistObservations")},
        _fmt_num(p, 0), p,
        "当前成交占比在过去250个交易日自身分布中的分位；越高越接近历史高关注/高拥挤。",
        missing_inputs=(missing_from_raw("Pvhist")), signal=sig, tone=tone,
        score_basis="direct:Pvhist_0_100", subitems={"observations": r.get("shareHistObservations"), "window": 250})

    vp = r["VP"]
    if vp is None:
        add("3.5", "attention", "量价配合标记", None, {"VP": None}, "—", None,
            "二元条件：5日正超额 + 5/20日成交占比上升。", status="missing",
            missing_inputs=missing_from_raw("E5", "dv"), score_basis="rule_flag",
            signal="数据不足", tone="neutral")
    else:
        add("3.5", "attention", "量价配合标记", "量价共振" if vp else "未共振", {"VP": vp},
            "量价共振" if vp else "未共振", 100.0 if vp else 0.0,
            "二元条件：5日正超额 + 5/20日成交占比上升。",
            score_basis="rule_flag", subitems={},
            signal="E(5)>0 且成交占比上升" if vp else "价格或成交未同向",
            tone="good" if vp else "neutral")

    p = q.get("LFB5")
    tone, sig = _positive_tone(p, "大单净流入", "大单净流出", high_tone="warm")
    add("3.6", "attention", "大单净流入占比", r["LFB5"], {"LFB5": r["LFB5"]},
        _fmt_pct(r["LFB5"]), p,
        "近5日超大单+大单净额 / 成交额；数据商分类，仅作辅助。",
        missing_inputs=(missing_from_raw("LFB5") + missing_q("LFB5")), signal=sig, tone=tone,
        score_basis="percentile:LFB5", subitems=qv("LFB5"))

    tone, sig = _positive_tone(r["S_A"], "关注度高", "关注度低", high_tone="warm")
    add("3.7", "attention", "成交关注度得分", r["S_A"], {"S_A": r["S_A"]},
        _fmt_num(r["S_A"], 1), r["S_A"],
        "0.50·Q(Δv)+0.30·Q(v)+0.20·Q(LFB5) 的同类横截面分位。",
        missing_inputs=missing_q("dv", "v", "LFB5"), signal=sig, tone=tone,
        score_basis="composite:S_A", subitems=qv("dv", "v", "LFB5"))

    # --- 04 leadership (9) --------------------------------------------------
    p = q.get("Ltop3")
    tone, sig = _positive_tone(p, "头部强势", "头部不强", high_tone="warm")
    add("4.1", "leadership", "个股相对超额", r["Ltop3"], {"Ltop3": r["Ltop3"]},
        f"Top3均值 {_fmt_pct(r['Ltop3'])}", p,
        "成分股相对市场的5日超额；龙头按事前规则观察，不以当日涨幅反推。",
        missing_inputs=(missing_from_raw("Ltop3") + missing_q("Ltop3")), signal=sig, tone=tone,
        score_basis="percentile:Ltop3", subitems=qv("Ltop3"))

    tone, sig = _positive_tone(p, "龙头突出", "龙头不强", high_tone="warm")
    add("4.2", "leadership", "龙头强度", r["Ltop3"], {"Ltop3": r["Ltop3"]},
        _fmt_pct(r["Ltop3"]), p,
        "头部1–3只成分股相对基准的5日超额均值；需有跟随才有意义。",
        missing_inputs=(missing_from_raw("Ltop3") + missing_q("Ltop3")), signal=sig, tone=tone,
        score_basis="percentile:Ltop3", subitems=qv("Ltop3"))

    tone, sig = _positive_tone(r["S_Lgen"], "龙头突出", "龙头不强", high_tone="warm")
    add("4.3", "leadership", "通用龙头得分", r["S_Lgen"], {"S_Lgen": r["S_Lgen"]},
        _fmt_num(r["S_Lgen"], 1), r["S_Lgen"],
        "龙头强度在同类中的横截面分位；只衡量存在度。",
        missing_inputs=missing_q("Ltop3"), signal=sig, tone=tone,
        score_basis="composite:S_Lgen", subitems=qv("Ltop3"))

    relay_defs = [
        ("4.4", "涨停覆盖率", "ZTShare", "ZTShare", lambda v: _fmt_pct(v, 1, False),
         "板块内涨停家数 / 有效成分数；仅短线题材模块启用。"),
        ("4.5", "晋级率", "PR", "PR", lambda v: _fmt_pct(v, 1, False),
         "昨日涨停成分中今日继续涨停的比例；无昨日涨停则缺失。"),
        ("4.6", "炸板率", "ZB", "invZB", lambda v: _fmt_pct(v, 1, False),
         "炸板家数 / (涨停+炸板)；越高分歧越大，方向为反向。"),
        ("4.7", "昨日涨停溢价", "Premium", "Premium", lambda v: _fmt_pct(v, 2),
         "昨日涨停成分股今日平均涨跌幅；<0代表接力亏钱。"),
    ]
    for id_, name, raw_key, pct_key, fmt_, note_ in relay_defs:
        raw_value = r.get(raw_key)
        if not is_concept:
            add(id_, "leadership", name, None, {}, "—", None, note_,
                theme_only=True, score_basis="not_applicable")
            continue
        if raw_value is None or not _finite(raw_value):
            add(id_, "leadership", name, None, {raw_key: None}, "—", None, note_,
                status="missing", score_basis="percentile:" + pct_key,
                missing_inputs=[raw_key] + ([pct_key] if raw_key != pct_key else []),
                signal="无样本", tone="neutral")
            continue
        p = q.get(pct_key)
        if id_ == "4.6":
            tone, sig = _positive_tone(p, "封板环境好", "炸板偏高", high_tone="good")
        elif id_ == "4.7":
            tone, sig = _positive_tone(p, "正溢价", "负溢价", high_tone="warm")
        else:
            tone, sig = _positive_tone(p, "接力活跃", "接力偏弱", high_tone="warm")
        raw_values = {raw_key: raw_value}
        if raw_key == "ZB":
            raw_values["invZB"] = r.get("invZB")
        add(id_, "leadership", name, raw_value, raw_values, fmt_(raw_value), p, note_,
            theme_only=True, signal=sig, tone=tone,
            missing_inputs=[] if p is not None else [f"q_{pct_key}"],
            score_basis="percentile:" + pct_key, subitems=qv(pct_key))

    relay = r.get("Relay")
    if not is_concept:
        add("4.8", "leadership", "题材接力得分", None, {}, "—", None,
            "涨停覆盖、晋级、封板、昨日溢价的横截面分位合成；仅题材启用。",
            theme_only=True, score_basis="not_applicable")
    elif relay is None or not _finite(relay):
        add("4.8", "leadership", "题材接力得分", None, {"Relay": None}, "—", None,
            "当前无涨停相关样本，S^L 退化使用通用龙头得分。",
            theme_only=True, status="missing", score_basis="composite:Relay",
            missing_inputs=["q_ZTShare", "q_PR", "q_invZB", "q_Premium"],
            signal="无涨停生态", tone="neutral")
    else:
        tone, sig = _positive_tone(relay, "接力健康", "接力偏弱", high_tone="warm")
        add("4.8", "leadership", "题材接力得分", relay, {"Relay": relay},
            _fmt_num(relay, 1), relay,
            "涨停覆盖、晋级、封板、昨日溢价的横截面分位合成；仅题材启用。",
            theme_only=True, signal=sig, tone=tone, score_basis="composite:Relay",
            subitems=qv("ZTShare", "PR", "invZB", "Premium"))

    tone, sig = _positive_tone(r["S_L"], "龙头活跃", "龙头偏弱", high_tone="warm")
    add("4.9", "leadership", "龙头综合得分", r["S_L"], {"S_L": r["S_L"]},
        _fmt_num(r["S_L"], 1), r["S_L"],
        "行业：通用龙头；题材：通用龙头与接力得分等权混合。",
        missing_inputs=(missing_q("Ltop3") + (missing_q("Relay") if is_concept and r.get("relayActive") else [])),
        signal=sig, tone=tone, score_basis="composite:S_L",
        subitems=qv("Ltop3", "Relay"))

    # --- 05 persistence (6) -------------------------------------------------
    rs_cs = _num(r.get("RS_cs"))
    tone, sig = _positive_tone(rs_cs, "当前强势", "当前不强", high_tone="warm")
    add("5.1", "persistence", "相对强度横截面分位序列", rs_cs, {"RS_cs": rs_cs},
        _fmt_num(rs_cs, 1), rs_cs,
        "由当前及历史5日超额逐日横截面排序得到的相对强度分位；当前值展示。",
        missing_inputs=(["RS_cs"] if rs_cs is None else []), signal=sig, tone=tone,
        score_basis="direct:RS_cs_0_100", subitems={"history": r.get("_rsHistory")})

    f10, f20 = _num(r.get("TopFreq10")), _num(r.get("TopFreq20"))
    p = (f10 + f20) / 2.0 if f10 is not None and f20 is not None else None
    tone, sig = _positive_tone(p, "频繁强势", "强势较少", high_tone="good")
    add("5.2", "persistence", "强势出现频率", f20, {"TopFreq10": f10, "TopFreq20": f20},
        f"10日 {_fmt_num(f10, 0, '%')} · 20日 {_fmt_num(f20, 0, '%')}", p,
        "过去10/20日中处于同类前20%的交易日占比（按有效交易日）。",
        missing_inputs=(["TopFreq10", "TopFreq20"] if p is None else []),
        signal=sig, tone=tone, score_basis="mean_direct:TopFreq10,TopFreq20", subitems={})

    run_len = r.get("RunLen")
    p = q.get("RunLen")
    tone, sig = _positive_tone(p, "连续强势", "连续不足", high_tone="good")
    add("5.3", "persistence", "连续强势天数", run_len, {"RunLen": run_len},
        f"{int(run_len)}日" if run_len is not None else "—", p,
        "截至当前的连续同类前20%交易日数。",
        missing_inputs=(["RunLen"] + (["q_RunLen"] if p is None else []) if run_len is None or p is None else []),
        signal=sig, tone=tone, score_basis="percentile:RunLen", subitems=qv("RunLen"))

    consist = _num(r.get("Consist"))
    p = consist * 100.0 if consist is not None else None
    tone, sig = _positive_tone(p, "多窗口同向", "同向不足", high_tone="good")
    add("5.4", "persistence", "多窗口同向性", p if p is not None else None,
        {"Consist": consist, "Nplus": r.get("Nplus")},
        f"{int(round(consist * 3))} / 3" if consist is not None else "—", p,
        "5/10/20日中取得正超额的窗口比例。",
        missing_inputs=(missing_from_raw("E5", "E10", "E20") if consist is None else []),
        signal=sig, tone=tone, score_basis="direct:Consist*100", subitems={})

    slope = _num(r.get("Slope"))
    p = q.get("Slope")
    if slope is not None:
        tone, sig = ("warm", "排名升温") if slope > 0 else ("cool", "排名降温")
    else:
        tone, sig = "neutral", "历史不足"
    add("5.5", "persistence", "相对强度排名变化", slope, {"Slope": slope},
        _fmt_num(slope, 1) if slope is not None else "—", p,
        "当前相对强度分位 − 5个交易日前的分位。",
        missing_inputs=(["Slope"] + (["q_Slope"] if p is None else []) if slope is None or p is None else []),
        signal=sig, tone=tone, score_basis="percentile:Slope", subitems=qv("Slope"))

    tone, sig = _positive_tone(r["S_P"], "持续性强", "持续性弱", high_tone="good")
    add("5.6", "persistence", "持续性得分", r["S_P"], {"S_P": r["S_P"]},
        _fmt_num(r["S_P"], 1), r["S_P"],
        "强势出现频率、连续强势、多窗口同向性的加权合成。",
        missing_inputs=(["TopFreq10", "TopFreq20", "RunLen", "Consist"] if r["S_P"] is None else []),
        signal=sig, tone=tone, score_basis="composite:S_P",
        subitems={"TopFreq10": f10, "TopFreq20": f20, "RunLen": run_len, "Consist": consist})

    # --- 06 crowding & risk (7) --------------------------------------------
    p = q.get("RSW")
    tone, sig = _positive_tone(p, "相对强", "相对弱", high_tone="warm")
    add("6.1", "risk", "相对强弱曲线", r["RSW"], {"RSW": r["RSW"]},
        _fmt_num(r["RSW"], 3), p,
        "近期相对基准的累计财富比；用于计算相对强度偏离度。",
        missing_inputs=(missing_from_raw("RSW") + missing_q("RSW")), signal=sig, tone=tone,
        score_basis="percentile:RSW", subitems=qv("RSW"))

    p = q.get("DEV")
    tone, sig = _risk_tone(p, "短线拉伸", "回归中枢")
    add("6.2", "risk", "相对强度偏离度", r["DEV"], {"DEV": r["DEV"]},
        _fmt_pct(r["DEV"]), p,
        "RSW 相对自身20日均值的偏离；越高短期越拉伸。",
        missing_inputs=(missing_from_raw("DEV") + missing_q("DEV")), signal=sig, tone=tone,
        score_basis="percentile:DEV", subitems=qv("DEV"))

    p = q.get("H")
    h = _num(r.get("H"))
    if not is_concept:
        add("6.3", "risk", "最高连板高度", None, {}, "—", None,
            "仅题材短线：最高连板数、炸板/晋级/溢价共同判断情绪高潮。",
            theme_only=True, score_basis="not_applicable")
    else:
        tone = "risk" if (h is not None and h >= 4) else "neutral"
        sig = "情绪高潮观察" if (h is not None and h > 0) else ("无涨停" if h is not None else "数据不足")
        add("6.3", "risk", "最高连板高度", h, {"H": h},
            f"{int(h)}板" if h else "—", p,
            "仅题材短线：最高连板数、炸板/晋级/溢价共同判断情绪高潮。",
            theme_only=True, signal=sig, tone=tone,
            missing_inputs=(["H"] + (["q_H"] if p is None else []) if h is None or p is None else []),
            score_basis="percentile:H", subitems=qv("H"))

    eco = _num(r.get("EcoRisk"))
    if not is_concept:
        add("6.4", "risk", "短线生态恶化得分", None, {}, "—", None,
            "仅题材短线模块启用；行业拥挤风险 C 已自动剔除该分量。",
            theme_only=True, score_basis="not_applicable")
    elif eco is None:
        add("6.4", "risk", "短线生态恶化得分", None, {"EcoRisk": None}, "—", None,
            "连板高度、炸板率、低晋级率、负溢价的分位合成；仅题材启用。",
            theme_only=True, status="missing", score_basis="composite:EcoRisk",
            missing_inputs=["q_H", "q_ZB", "q_PRinv", "q_NegPremium"],
            signal="无涨停生态", tone="neutral")
    else:
        tone, sig = _risk_tone(eco, "生态恶化", "生态健康")
        add("6.4", "risk", "短线生态恶化得分", eco, {"EcoRisk": eco},
            _fmt_num(eco, 1), eco,
            "连板高度、炸板率、低晋级率、负溢价的分位合成；仅题材启用。",
            theme_only=True, signal=sig, tone=tone, score_basis="composite:EcoRisk",
            subitems=qv("H", "ZB", "PRinv", "NegPremium"))

    p = q.get("DIV")
    tone, sig = _risk_tone(p, "价格强、广度弱", "未见背离")
    add("6.5", "risk", "价格—广度背离", r["DIV"], {"DIV": r["DIV"]},
        _fmt_pct(r["DIV"]), p,
        "20日超额仍为正但近5日相对广度回落；只是风险提示，不是卖出信号。",
        missing_inputs=(missing_from_raw("DIV") + missing_q("DIV")), signal=sig, tone=tone,
        score_basis="percentile:DIV", subitems=qv("DIV"))

    dpv = r.get("DPV")
    if dpv is None:
        add("6.6", "risk", "放量滞涨/下跌标记", None, {"DPV": None}, "—", None,
            "成交占比上升而5日相对价格走弱；可能是分歧或派发。",
            status="missing", missing_inputs=missing_from_raw("E5", "dv"),
            score_basis="rule_flag", signal="数据不足", tone="neutral")
    else:
        add("6.6", "risk", "放量滞涨/下跌标记", "放量弱化" if dpv else "未触发", {"DPV": dpv},
            "放量弱化" if dpv else "未触发", 100.0 if dpv else 0.0,
            "成交占比上升而5日相对价格走弱；可能是分歧或派发。",
            score_basis="rule_flag", subitems={},
            signal="E5<0 且成交占比上升" if dpv else "量价未背离",
            tone="risk" if dpv else "neutral")

    p = _num(r.get("C"))
    tone, sig = _risk_tone(p, "拥挤警戒", "拥挤低位")
    add("6.7", "risk", "拥挤风险综合分", p, {"C": p}, _fmt_num(p, 1), p,
        "成交占比历史分位、加速度、偏离度、生态/背离风险的分位合成；不是下跌概率。",
        missing_inputs=(["C"] if p is None else []), signal=sig, tone=tone,
        score_basis="composite:C",
        subitems={"Pvhist": r.get("Pvhist"), "q_AE5": q.get("AE5"), "q_DEV": q.get("DEV"),
                  "EcoRisk": r.get("EcoRisk"), "q_DIV": q.get("DIV")})

    return out


# ---------------------------------------------------------------------------
# State / cluster helpers
# ---------------------------------------------------------------------------
def _derive_state(b):
    """Legacy 7-state industry logic plus explicit 数据不足 for missing inputs."""
    s = b["S"]
    required = [s["R"], s["B"], s["A"], s["L"], s["P"], b["raw"].get("E5"),
                b["raw"].get("C"), b["raw"].get("EexK"), b["raw"].get("hotPct"),
                b["raw"].get("VP"), b["raw"].get("Nplus"), b["raw"].get("confirm")]
    if any(x is None for x in required):
        return "数据不足", "unknown"
    R, B = s["R"], s["B"]
    thresholds = DEFAULT_THRESHOLDS
    C = b["raw"]["C"]
    if b["raw"]["confirm"] and C >= thresholds["C"]:
        return "高潮 / 拥挤", "risk"
    if b["raw"]["confirm"]:
        return "确认热点", "good"
    if (
        b["raw"].get("DPV") == 1
        and _finite(b["raw"].get("E5"))
        and b["raw"]["E5"] < 0
        and R < 50
        and B < 40
    ):
        return "退潮观察", "risk"
    if R >= thresholds["R"] and (
        B < thresholds["B"] or not _finite(b["raw"].get("EexK")) or b["raw"]["EexK"] <= 0
    ):
        return "龙头 / 单票拉动", "warn"
    if _finite(b["raw"].get("E5")) and b["raw"]["E5"] > 0 and _finite(b["raw"].get("Rb5")) and b["raw"]["Rb5"] <= 0:
        return "防御型相对强势", "cool"
    if b["raw"]["hotPct"] >= 80 or R >= thresholds["R"]:
        return "观察 / 升温", "warm"
    return "落后 / 非热点", "neutral"


def _build_concept_clusters(concepts):
    """Union concepts whose current-member Jaccard >= 0.5; choose a primary.

    Primary is max by (Hot, nEff) exactly like the legacy implementation; if
    Hot is unavailable (insufficient history) the ordering degrades to nEff.
    """
    parent = {b["id"]: b["id"] for b in concepts}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, c):
        ra, rc = find(a), find(c)
        if ra != rc:
            parent[rc] = ra

    masks = {}
    counts = {}
    for b in concepts:
        mask = 0
        for idx in b["member_cols"]:
            mask |= 1 << int(idx)
        masks[b["id"]] = mask
        counts[b["id"]] = len(b["member_cols"])
    ids = [b["id"] for b in concepts]
    for i in range(len(ids)):
        mi = masks[ids[i]]
        ci = counts[ids[i]]
        for j in range(i + 1, len(ids)):
            mj = masks[ids[j]]
            inter = (mi & mj).bit_count()
            if inter == 0:
                continue
            union_size = ci + counts[ids[j]] - inter
            if union_size and inter / union_size >= 0.5:
                union(ids[i], ids[j])
    clusters = {}
    for b in concepts:
        clusters.setdefault(find(b["id"]), []).append(b)
    for root, members in clusters.items():
        primary = max(
            members,
            key=lambda x: (
                x["raw"]["Hot"] if _finite(x["raw"].get("Hot")) else -math.inf,
                x["n_eff"],
            ),
        )
        for b in members:
            b["cluster"] = {
                "id": root,
                "size": len(members),
                "primary": b["id"] == primary["id"],
                "primaryName": primary["name"],
                "primaryId": primary["id"],
            }
    for b in concepts:
        b["is_primary"] = bool(b["cluster"]["primary"])


# ---------------------------------------------------------------------------
# Main computation
# ---------------------------------------------------------------------------
def compute_industry_layer(
    core_snapshot,
    membership_snapshot,
    events_snapshot=None,
    *,
    include_members=True,
    generated_at=None,
):
    """Run the V1.1 industry layer + V0.2.1 direction selection.

    Parameters are already-loaded unified snapshots (dicts).  No Tushare call
    is made and the inputs are never mutated.
    """
    asof = _validate_asof(core_snapshot, membership_snapshot, events_snapshot)
    core_days = core_snapshot.get("marketDays") or {}
    all_dates = sorted(core_days.keys())
    if not all_dates:
        raise ValueError("core snapshot has no marketDays")
    if all_dates[-1] != asof:
        raise ValueError(f"core marketDays last date {all_dates[-1]} != meta.asOf {asof}")
    total_history_days = len(all_dates)

    # Only the last 250 sessions can matter (P_vhist/shareHist lookback).  We
    # still build them through the shared panel builder; no raw return is
    # recomputed here.  This keeps memory bounded for a 1000-day snapshot.
    hist_dates_requested = all_dates[-min(HISTORY_WINDOW, total_history_days):]
    subset = dict(core_snapshot)
    subset["marketDays"] = {d: core_days[d] for d in hist_dates_requested}
    raw = panel_from_unified_snapshot(subset)
    if raw is None or raw.empty:
        raise ValueError("shared panel is empty after panel_from_unified_snapshot")
    panel = build_daily_panel(raw)
    panel_dates = sorted(panel["trade_date"].unique().tolist())
    if panel_dates[-1] != asof:
        raise ValueError(f"shared panel last date {panel_dates[-1]} != asOf {asof}")
    hist_len = len(panel_dates)
    recent_len = min(RECENT_DAYS, hist_len)
    recent_dates = panel_dates[-recent_len:]
    recent_start = hist_len - recent_len
    recent_dates_set = set(recent_dates)
    history_sufficient = (
        total_history_days >= MIN_FULL_HISTORY_DAYS
        and hist_len >= MIN_FULL_HISTORY_DAYS
        and recent_len >= MIN_FULL_HISTORY_DAYS
    )

    codes = sorted(panel["ts_code"].unique().tolist())
    code_to_i = {c: i for i, c in enumerate(codes)}
    N = len(codes)

    ret1d = _dense(panel, panel_dates, codes, "ret_1d")
    ret5 = _dense(panel, panel_dates, codes, "ret_5")
    ret10 = _dense(panel, panel_dates, codes, "ret_10")
    ret20 = _dense(panel, panel_dates, codes, "ret_20")
    adj_close = _dense(panel, panel_dates, codes, "adj_close")
    amount = _dense(panel, panel_dates, codes, "amount")
    ffmc = _dense(panel, panel_dates, codes, "ffmc")
    flow = _dense(panel, panel_dates, codes, "moneyflow_net_large")

    active_now = set(
        panel.loc[(panel["trade_date"] == asof) & (~panel["is_suspended"].fillna(True).astype(bool)), "ts_code"]
    )
    active_cols = {code_to_i[c] for c in active_now if c in code_to_i}
    market_amount = np.nansum(amount, axis=1)
    stock_info = core_snapshot.get("stockInfo") or {}

    # Membership data -------------------------------------------------------
    records = list(membership_snapshot.get("industryRecords") or [])
    concept_list = list(membership_snapshot.get("conceptList") or [])
    concept_recent_raw = membership_snapshot.get("conceptMembersRecent") or {}
    if not isinstance(concept_recent_raw, dict):
        raise ValueError("membership conceptMembersRecent must be a dict")
    if asof not in concept_recent_raw:
        raise ValueError(f"membership conceptMembersRecent does not cover asOf {asof}")

    l1_maps, l2_maps = _industry_maps_for_dates(records, panel_dates, code_to_i)
    concept_maps = {}
    for day in panel_dates:
        by = concept_recent_raw.get(day) or {}
        day_map = {}
        if isinstance(by, dict):
            for cid, member_codes in by.items():
                day_map[cid] = {
                    code_to_i[c] for c in (member_codes or []) if c in code_to_i
                }
        concept_maps[day] = day_map

    def concept_member_set(cid, day):
        return concept_maps.get(day, {}).get(cid)

    # Build baskets in legacy order: SW L1, SW L2, then concepts. -----------
    baskets = []

    def add_basket(type_key, id_, name, full_name, type_label, group_label, code,
                   cols_current, member_sets_recent, key=None):
        b = {
            "id": id_, "name": name, "full_name": full_name,
            "type": type_key, "type_label": type_label, "group_label": group_label,
            "code": code,
            "member_cols": set(cols_current),
            "member_sets_recent": member_sets_recent,
            "key": key,
            "cluster": None,
            "is_primary": type_key != "concept",
        }
        baskets.append(b)
        return b

    for name in sorted(l1_maps[asof].keys()):
        cols = l1_maps[asof][name]
        valid_now = len(cols & active_cols)
        if valid_now < 2:
            continue
        sets_recent = [set(l1_maps[d].get(name, set())) for d in recent_dates]
        add_basket("industry_l1", f"l1:{name}", name, name, "申万一级", "申万一级", None,
                   cols, sets_recent, key=name)

    for key in sorted(l2_maps[asof].keys()):
        l1_name, l2_name = key
        cols = l2_maps[asof][key]
        valid_now = len(cols & active_cols)
        if valid_now < 2:
            continue
        sets_recent = [set(l2_maps[d].get(key, set())) for d in recent_dates]
        add_basket("industry_l2", f"l2:{l1_name}|{l2_name}", l2_name,
                   f"{l1_name} / {l2_name}", "申万二级", l1_name, None,
                   cols, sets_recent, key=key)

    current_concept_map = concept_maps.get(asof, {})
    for c in concept_list:
        cid = str(c.get("ts_code") or "")
        name = str(c.get("name") or "")
        if not cid or not name or THEME_EXCLUDE_RE.search(name):
            continue
        cols = current_concept_map.get(cid, set())
        valid_now = len(cols & active_cols)
        if valid_now < MIN_MEMBERS:
            continue
        sets_recent = [set(concept_member_set(cid, d) or set()) for d in recent_dates]
        add_basket("concept", cid, name, name, "概念题材", "东方财富概念", cid,
                   cols, sets_recent, key=cid)

    if not baskets:
        raise ValueError("no industry/concept baskets built from membership")

    # Membership stability over the last 5 sessions (optional extra).
    past5_day = panel_dates[-6] if hist_len >= 6 else None
    for b in baskets:
        stability = None
        if past5_day is not None:
            if b["type"] == "concept":
                past = concept_member_set(b["key"], past5_day)
                available = past is not None
                past = set(past or set())
            else:
                source = l1_maps if b["type"] == "industry_l1" else l2_maps
                past = set(source[past5_day].get(b["key"], set()))
                available = True
            if available:
                union = b["member_cols"] | past
                stability = (len(b["member_cols"] & past) / len(union)) if union else None
        b["membership_stability_5d"] = stability

    # Benchmark series over the recent window (equal-weight log return and
    # free-float-cap-weight log return, both from shared ret_1d).
    bench_ret = np.full(recent_len, np.nan, dtype=float)
    bench_cw = np.full(recent_len, np.nan, dtype=float)
    for j in range(recent_len):
        row = recent_start + j
        r1 = ret1d[row]
        ok = np.isfinite(r1)
        if ok.any():
            bench_ret[j] = float(r1[ok].mean())
        w = ffmc[row]
        okw = ok & np.isfinite(w) & (w > 0)
        if okw.any():
            bench_cw[j] = float(np.sum(w[okw] * r1[okw]) / np.sum(w[okw]))

    bench_r5 = _window_sum(bench_ret, recent_len - 1, 5)
    bench_r10 = _window_sum(bench_ret, recent_len - 1, 10)
    bench_r20 = _window_sum(bench_ret, recent_len - 1, 20)
    bench_cw_r5 = _window_sum(bench_cw, recent_len - 1, 5)
    bench_r5_prev = _window_sum(bench_ret, recent_len - 1 - 5, 5) if recent_len - 1 - 5 >= 0 else math.nan

    # Limits for current and previous trading days.
    limit_cur = _limit_maps(core_days.get(asof))
    prev_date = all_dates[-2] if total_history_days >= 2 else None
    limit_prev = _limit_maps(core_days.get(prev_date)) if prev_date else None

    # ------------------------------------------------------------------
    # Per-basket raw metrics
    # ------------------------------------------------------------------
    for b in baskets:
        cols_current = b["member_cols"]
        valid_cols = cols_current & active_cols
        valid_list = sorted(valid_cols)
        n_eff = len(valid_list)
        b["n_eff"] = n_eff
        b["n_total"] = len(cols_current)
        member_codes = sorted(codes[i] for i in cols_current)
        b["member_codes"] = member_codes
        b["reliable_members"] = n_eff >= MIN_MEMBERS
        b["narrow"] = n_eff < 10
        sets_recent = b["member_sets_recent"]

        r = {}

        # Equal-weight daily basket log return using that day's membership.
        daily_ret = np.full(recent_len, np.nan, dtype=float)
        for j, mset in enumerate(sets_recent):
            row = recent_start + j
            if not mset:
                continue
            idx = np.fromiter(mset, dtype=int)
            vals = ret1d[row, idx]
            vals = vals[np.isfinite(vals)]
            if vals.size:
                daily_ret[j] = float(vals.mean())
        R5 = _window_sum(daily_ret, recent_len - 1, 5)
        R10 = _window_sum(daily_ret, recent_len - 1, 10)
        R20 = _window_sum(daily_ret, recent_len - 1, 20)
        E5 = R5 - bench_r5 if _finite(R5) and _finite(bench_r5) else math.nan
        E10 = R10 - bench_r10 if _finite(R10) and _finite(bench_r10) else math.nan
        E20 = R20 - bench_r20 if _finite(R20) and _finite(bench_r20) else math.nan
        Eadj5 = R5 - bench_cw_r5 if _finite(R5) and _finite(bench_cw_r5) else math.nan
        r.update({"R5": R5, "R10": R10, "R20": R20, "E5": E5, "E10": E10, "E20": E20, "Eadj5": Eadj5})

        # Relative strength wealth curve: exp(cumsum(log excess)) replaces the
        # old simple-return ratio (1+r)/(1+b).
        rsw = np.empty(recent_len, dtype=float)
        cur = 1.0
        for j in range(recent_len):
            if _finite(daily_ret[j]) and _finite(bench_ret[j]):
                cur *= math.exp(float(daily_ret[j]) - float(bench_ret[j]))
            rsw[j] = cur
        RSW = float(rsw[-1])
        DEV = float(rsw[-1] / _nanmean_safe(rsw[-20:]) - 1.0) if recent_len >= 20 and _finite(_nanmean_safe(rsw[-20:])) else math.nan
        r.update({"RSW": RSW, "DEV": DEV})

        # Breadth from shared stock-level log returns ret_5 / ret_20.
        r5_members = ret5[hist_len - 1, valid_list] if valid_list else np.array([], dtype=float)
        r20_members = ret20[hist_len - 1, valid_list] if valid_list else np.array([], dtype=float)
        cal5 = np.isfinite(r5_members)
        cal20 = np.isfinite(r20_members)
        Brel5 = float(np.mean(r5_members[cal5] > bench_r5)) if cal5.any() and _finite(bench_r5) else math.nan
        Brel20 = float(np.mean(r20_members[cal20] > bench_r20)) if cal20.any() and _finite(bench_r20) else math.nan
        Babs5 = float(np.mean(r5_members[cal5] > 0.0)) if cal5.any() else math.nan
        Babs20 = float(np.mean(r20_members[cal20] > 0.0)) if cal20.any() else math.nan
        r.update({"Brel5": Brel5, "Brel20": Brel20, "Babs5": Babs5, "Babs20": Babs20})

        # 20-day moving-average / new-high-new-low breadth on shared adj_close.
        BMA20 = math.nan
        BNHL20 = math.nan
        if hist_len >= 20 and valid_list:
            win = adj_close[hist_len - 20 : hist_len, :][:, valid_list]
            counts = np.isfinite(win).sum(axis=0)
            okay = counts == 20
            mean20 = np.full(len(valid_list), np.nan)
            if okay.any():
                mean20[okay] = np.mean(win[:, okay], axis=0)
            current = adj_close[hist_len - 1, valid_list]
            valid_ma = np.isfinite(current) & np.isfinite(mean20)
            BMA20 = float(np.mean(current[valid_ma] > mean20[valid_ma])) if valid_ma.any() else math.nan
            valid_high = np.isfinite(current) & okay
            if valid_high.any():
                cur_ok = current[valid_high]
                win_ok = win[:, valid_high]
                high = cur_ok >= np.max(win_ok, axis=0)
                low = cur_ok <= np.min(win_ok, axis=0)
                BNHL20 = float(np.mean(high.astype(np.int8) - low.astype(np.int8)))
        r.update({"BMA20": BMA20, "BNHL20": BNHL20})

        # Leaders and ex-top-k residual (5-day relative log return).
        Ltop3 = math.nan
        EexK = math.nan
        leaders = []
        e5_stock = r5_members - bench_r5 if _finite(bench_r5) else np.full_like(r5_members, np.nan)
        ok_e5 = np.isfinite(e5_stock)
        if ok_e5.any():
            values = e5_stock[ok_e5]
            order = np.argsort(-values, kind="stable")
            k = max(1, min(3, int(len(values) * 0.1)))
            top = order[:k]
            Ltop3 = float(np.mean(values[order[: min(3, len(values))]]))
            rest = np.delete(values, top)
            EexK = float(np.mean(rest)) if len(rest) else math.nan
            # top leaders for the drawer / stock layer
            positions = np.where(ok_e5)[0][order[:5]]
            for pos in positions:
                col = valid_list[int(pos)]
                code = codes[col]
                times = 0
                if limit_cur is not None:
                    times = int(limit_cur[2].get(code, 0))
                leaders.append({
                    "code": code,
                    "name": str((stock_info.get(code) or {}).get("name") or ""),
                    "ret5_log": _round(r5_members[int(pos)], 6),
                    "excess5_log": _round(float(e5_stock[int(pos)]), 6),
                    "ret1d_log": _round(ret1d[hist_len - 1, col], 6),
                    "amount": _round(amount[hist_len - 1, col], 4),
                    "limit_times": times,
                })
        r.update({"Ltop3": Ltop3, "EexK": EexK, "leaders": leaders})

        # Equal-weight vs free-float-cap-weight 5-day log return (current
        # active members, mirroring the old implementation).
        Dw5 = math.nan
        if recent_len >= 5 and valid_list:
            ff_daily = []
            for j in range(recent_len - 5, recent_len):
                row = recent_start + j
                r1 = ret1d[row, valid_list]
                w = ffmc[row, valid_list]
                ok = np.isfinite(r1) & np.isfinite(w) & (w > 0)
                ff_daily.append(float(np.sum(w[ok] * r1[ok]) / np.sum(w[ok])) if ok.any() else math.nan)
            if all(_finite(x) for x in ff_daily):
                ff5 = float(np.sum(ff_daily))
                if _finite(R5):
                    Dw5 = R5 - ff5
        r["Dw5"] = Dw5

        # Large-order flow ratio over the latest five sessions, current active
        # members only.  Flow is 万元, amount 千元: multiply flow by 10.
        LFB5 = math.nan
        flow_obs = 0
        flow_total = 5 * len(valid_list)
        flow_coverage = None
        if recent_len >= 5 and valid_list:
            numer = 0.0
            denom = 0.0
            complete = True
            for j in range(recent_len - 5, recent_len):
                row = recent_start + j
                f = flow[row, valid_list]
                a = amount[row, valid_list]
                ok = np.isfinite(f) & np.isfinite(a) & (a > 0)
                if not ok.any():
                    complete = False
                    break
                numer += float(np.sum(f[ok])) * 10.0
                denom += float(np.sum(a[ok]))
                flow_obs += int(ok.sum())
            flow_coverage = (flow_obs / flow_total) if flow_total else None
            if complete and denom > 0 and flow_coverage >= 0.5:
                LFB5 = numer / denom
        r.update({"LFB5": LFB5, "flow_coverage": flow_coverage})

        # Share of market amount, recent window (daily membership).
        share_recent = np.full(recent_len, np.nan, dtype=float)
        for j, mset in enumerate(sets_recent):
            row = recent_start + j
            if mset and _finite(market_amount[row]) and market_amount[row] > 0:
                idx = np.fromiter(mset, dtype=int)
                share_recent[j] = float(np.nansum(amount[row, idx]) / market_amount[row])
        v = float(share_recent[-1]) if _finite(share_recent[-1]) else math.nan
        dv = math.nan
        if recent_len >= 20:
            a5 = _nanmean_safe(share_recent[-5:])
            a20 = _nanmean_safe(share_recent[-20:])
            if _finite(a5) and _finite(a20) and a20 > 0:
                dv = float(a5 / a20 - 1.0)
        dv1 = math.nan
        if recent_len >= 21:
            v_prev = _nanmean_safe(share_recent[-21:-1])
            if _finite(v) and _finite(v_prev) and v_prev > 0:
                dv1 = float(v / v_prev - 1.0)
        r.update({"v": v, "dv": dv, "dv1": dv1})

        # Long-run share history: industries use PIT membership; concepts use
        # the current basket backfilled over the last 250 sessions (legacy
        # limitation, documented).  P_vhist is the percentile of v in it.
        share_hist = np.full(hist_len, np.nan, dtype=float)
        if b["type"] == "concept":
            if cols_current:
                idx = np.fromiter(cols_current, dtype=int)
                amt_series = np.nansum(amount[:, idx], axis=1)
                for i in range(hist_len):
                    if _finite(market_amount[i]) and market_amount[i] > 0:
                        share_hist[i] = float(amt_series[i] / market_amount[i])
        else:
            source = l1_maps if b["type"] == "industry_l1" else l2_maps
            key = b["key"]
            for i, day in enumerate(panel_dates):
                cols = source[day].get(key, set())
                if cols and _finite(market_amount[i]) and market_amount[i] > 0:
                    idx = np.fromiter(cols, dtype=int)
                    share_hist[i] = float(np.nansum(amount[i, idx]) / market_amount[i])
        hist_valid = share_hist[np.isfinite(share_hist)]
        pv_obs = int(hist_valid.size)
        Pvhist = float(np.mean(hist_valid <= v) * 100.0) if _finite(v) and pv_obs >= PVHIST_MIN_OBS else math.nan
        r.update({"Pvhist": Pvhist, "shareHistObservations": pv_obs})
        r["VP"] = (
            int(bool(_finite(E5) and _finite(dv) and E5 > 0 and dv > 0))
            if _finite(E5) and _finite(dv)
            else None
        )

        # Limit-up / relay / ecology (limit_list_d via core snapshot).
        mem_codes = set(member_codes)
        cur_available = limit_cur is not None
        prev_available = limit_prev is not None
        u_cnt = z_cnt = prev_cnt = prev_today = 0
        if cur_available:
            u_cnt = len(mem_codes & limit_cur[0])
            z_cnt = len(mem_codes & limit_cur[1])
        if prev_available:
            prev_cnt = len(mem_codes & limit_prev[0])
            prev_today = len(mem_codes & limit_prev[0] & (limit_cur[0] if cur_available else set()))
        ZTShare = (u_cnt / n_eff) if cur_available and n_eff else math.nan
        ZB = (z_cnt / (u_cnt + z_cnt)) if cur_available and (u_cnt + z_cnt) > 0 else math.nan
        invZB = (1.0 - ZB) if _finite(ZB) else math.nan
        PR = (prev_today / prev_cnt) if prev_available and cur_available and prev_cnt > 0 else math.nan
        PRinv = (1.0 - PR) if _finite(PR) else math.nan
        Premium = math.nan
        if prev_available:
            prev_up_codes = mem_codes & limit_prev[0]
            prem_vals = []
            for code in prev_up_codes:
                col = code_to_i.get(code)
                if col is not None and _finite(ret1d[hist_len - 1, col]):
                    prem_vals.append(float(ret1d[hist_len - 1, col]))
            if prem_vals:
                Premium = float(np.mean(prem_vals))
        NegPremium = (-Premium) if _finite(Premium) else math.nan
        H = math.nan
        if cur_available:
            H = float(max((limit_cur[2].get(code, 0) for code in (mem_codes & limit_cur[0])), default=0))
        relayActive = bool((cur_available and (u_cnt + z_cnt) > 0) or (prev_available and prev_cnt > 0))
        r.update({
            "ZTShare": ZTShare, "ZB": ZB, "invZB": invZB, "PR": PR, "PRinv": PRinv,
            "Premium": Premium, "NegPremium": NegPremium, "H": H,
            "relayActive": relayActive,
            "limitDataCurrent": cur_available, "limitDataPrevious": prev_available,
            "Ncounts": {"up": u_cnt, "downOrBroken": z_cnt, "prevUp": prev_cnt, "prevUpTodayUp": prev_today},
        })

        # Five-day excess history -> RS history ranks, persistence, AE5.
        e5_hist = []
        for j in range(5, recent_len):
            r5j = _window_sum(daily_ret, j, 5)
            b5j = _window_sum(bench_ret, j, 5)
            e5_hist.append((r5j - b5j) if _finite(r5j) and _finite(b5j) else math.nan)
        AE5 = math.nan
        if len(e5_hist) >= 6 and _finite(e5_hist[-6]) and _finite(E5):
            AE5 = float(E5 - e5_hist[-6])
        Nplus = (
            int(_finite(E5) and E5 > 0) + int(_finite(E10) and E10 > 0) + int(_finite(E20) and E20 > 0)
            if _finite(E5) and _finite(E10) and _finite(E20)
            else None
        )
        DPV = (
            int(_finite(E5) and _finite(dv) and E5 < 0 and dv > 0)
            if _finite(E5) and _finite(dv)
            else None
        )
        Brel5Prev = math.nan
        prev5_j = recent_len - 1 - 5
        if prev5_j >= 0 and _finite(bench_r5_prev):
            prev_mset = sets_recent[prev5_j]
            if prev_mset:
                idx = np.fromiter(prev_mset, dtype=int)
                prev_r5 = ret5[recent_start + prev5_j, idx]
                prev_r5 = prev_r5[np.isfinite(prev_r5)]
                if prev_r5.size:
                    Brel5Prev = float(np.mean(prev_r5 > bench_r5_prev))
        if _finite(E20):
            if E20 > 0:
                DIV = max(0.0, Brel5Prev - Brel5) if _finite(Brel5Prev) and _finite(Brel5) else math.nan
            else:
                DIV = 0.0
        else:
            DIV = math.nan
        r.update({
            "AE5": AE5, "Nplus": Nplus, "DPV": DPV, "Brel5Prev": Brel5Prev, "DIV": DIV,
            "e5_hist": e5_hist, "Rb5": R5, "share_recent": share_recent,
        })
        b["raw"] = r
        b["q"] = {}

    # ------------------------------------------------------------------
    # Group-wise percentiles, dimension scores, state
    # ------------------------------------------------------------------
    groups = {t["key"]: [b for b in baskets if b["type"] == t["key"]] for t in TYPE_META}

    for type_key, group in groups.items():
        if not group:
            continue
        # Historical RS rank series (current 5-day excess ranked across group).
        hist_len_e5 = max(0, recent_len - 5)
        rs_hist_by_basket = {b["id"]: [None] * hist_len_e5 for b in group}
        for j in range(hist_len_e5):
            vals = [b["raw"]["e5_hist"][j] for b in group]
            ranks = _series_ranks(vals)
            for b, rank in zip(group, ranks):
                rs_hist_by_basket[b["id"]][j] = _num(rank)
        for b in group:
            rs = rs_hist_by_basket[b["id"]]
            r = b["raw"]
            RS_cs = rs[-1] if rs and rs[-1] is not None else None
            valid10 = [x for x in rs[-10:] if x is not None]
            valid20 = [x for x in rs[-20:] if x is not None]
            TopFreq10 = float(np.mean([x >= 80 for x in valid10]) * 100.0) if valid10 else None
            TopFreq20 = float(np.mean([x >= 80 for x in valid20]) * 100.0) if valid20 else None
            if rs and rs[-1] is not None:
                run = 0
                for x in reversed(rs):
                    if x is not None and x >= 80:
                        run += 1
                    else:
                        break
                RunLen = run
            else:
                RunLen = None
            Consist = (r["Nplus"] / 3.0) if r["Nplus"] is not None else None
            Slope = None
            if len(rs) >= 6 and rs[-1] is not None and rs[-6] is not None:
                Slope = float(rs[-1] - rs[-6])
            r.update({
                "RS_cs": RS_cs, "TopFreq10": TopFreq10, "TopFreq20": TopFreq20,
                "RunLen": RunLen, "Consist": Consist, "Slope": Slope,
            })
            r["_rsHistory"] = rs

        q_fields = [
            "E5", "E10", "E20", "Eadj5", "AE5",
            "Brel5", "Brel20", "Babs5", "Babs20", "BMA20", "BNHL20", "Dw5", "EexK", "Ltop3",
            "v", "dv", "dv1", "LFB5", "Pvhist",
            "ZTShare", "PR", "ZB", "invZB", "Premium", "PRinv", "NegPremium", "H",
            "DIV", "DEV", "RSW", "RunLen", "Slope", "TopFreq10", "TopFreq20",
        ]
        for field in q_fields:
            vals = [b["raw"].get(field) for b in group]
            ranks = _series_ranks(vals)
            for b, rank in zip(group, ranks):
                b["q"][field] = _num(rank)

        for b in group:
            r = b["raw"]
            q = b["q"]

            def comp(parts):
                # parts: [(value, weight), ...]; return None unless all values exist.
                if any(v is None or not _finite(v) for v, _ in parts):
                    return None
                return float(sum(float(v) * w for v, w in parts))

            S_R = comp([(q.get("E5"), 0.40), (q.get("E10"), 0.35), (q.get("E20"), 0.25)])
            S_B = comp([
                (q.get("Brel5"), 0.30), (q.get("Brel20"), 0.20), (q.get("BMA20"), 0.25),
                (q.get("EexK"), 0.15), (q.get("BNHL20"), 0.10),
            ])
            S_A = comp([(q.get("dv"), 0.50), (q.get("v"), 0.30), (q.get("LFB5"), 0.20)])
            S_Lgen = q.get("Ltop3")

            # Relay / ecology: only when there is a limit-up pulse.  When a
            # sub-component has no sample (e.g. no prior-day limit-up), the
            # remaining components are re-weighted instead of using old 50.
            Relay = None
            EcoRisk = None
            if b["type"] == "concept" and r.get("relayActive"):
                relay_parts = [
                    (q.get("ZTShare"), 0.30), (q.get("PR"), 0.30),
                    (q.get("invZB"), 0.20), (q.get("Premium"), 0.20),
                ]
                avail = [(v, w) for v, w in relay_parts if _finite(v)]
                if avail:
                    Relay = float(sum(float(v) * w for v, w in avail) / sum(w for _, w in avail))
                eco_parts = [
                    (q.get("H"), 0.30), (q.get("ZB"), 0.30),
                    (q.get("PRinv"), 0.20), (q.get("NegPremium"), 0.20),
                ]
                avail_eco = [(v, w) for v, w in eco_parts if _finite(v)]
                if avail_eco:
                    EcoRisk = float(sum(float(v) * w for v, w in avail_eco) / sum(w for _, w in avail_eco))

            if b["type"] == "concept":
                if S_Lgen is None:
                    S_L = None
                elif r.get("relayActive"):
                    S_L = (0.5 * S_Lgen + 0.5 * Relay) if Relay is not None else None
                else:
                    S_L = S_Lgen
            else:
                S_L = S_Lgen

            r.update({"S_R": S_R, "S_B": S_B, "S_A": S_A, "S_Lgen": S_Lgen,
                      "Relay": Relay, "EcoRisk": EcoRisk, "S_L": S_L})

            # Crowding risk C.
            if b["type"] == "concept" and r.get("relayActive"):
                if (EcoRisk is None or not _finite(r.get("Pvhist")) or q.get("AE5") is None
                        or q.get("DEV") is None or q.get("DIV") is None):
                    C = None
                else:
                    C = (0.30 * r["Pvhist"] + 0.20 * q["AE5"] + 0.20 * q["DEV"]
                         + 0.15 * EcoRisk + 0.15 * q["DIV"])
            else:
                if (not _finite(r.get("Pvhist")) or q.get("AE5") is None
                        or q.get("DEV") is None or q.get("DIV") is None):
                    C = None
                else:
                    # Industry form; also used for a concept without an active
                    # relay ecology (ex-ecology weights renormalised by 0.85).
                    C = (0.30 * r["Pvhist"] + 0.20 * q["AE5"] + 0.20 * q["DEV"]
                         + 0.15 * q["DIV"]) / 0.85
            r["C"] = _clamp(C) if C is not None else None

            S_P = None
            if (r.get("TopFreq10") is not None and r.get("TopFreq20") is not None
                    and r.get("RunLen") is not None and r.get("Consist") is not None):
                S_P = _clamp(
                    0.40 * r["TopFreq10"] + 0.30 * r["TopFreq20"]
                    + 0.15 * 100.0 * min(r["RunLen"] / 5.0, 1.0)
                    + 0.15 * 100.0 * r["Consist"]
                )
            r["S_P"] = S_P

            S = {"R": S_R, "B": S_B, "A": S_A, "L": S_L, "P": S_P}
            b["S_full"] = S
            Hot = None
            if all(_finite(S[k]) for k in ("R", "B", "A", "L", "P")):
                Hot = _clamp(sum(DEFAULT_WEIGHTS[k] * S[k] for k in DEFAULT_WEIGHTS))
            r["Hot"] = Hot

            if all(_finite(x) for x in (S_R, S_B, S_A, S_P, r.get("EexK"), r.get("Nplus"), r.get("VP"))):
                confirm = bool(
                    S_R >= DEFAULT_THRESHOLDS["R"]
                    and S_B >= DEFAULT_THRESHOLDS["B"]
                    and S_A >= DEFAULT_THRESHOLDS["A"]
                    and S_P >= DEFAULT_THRESHOLDS["P"]
                    and r["EexK"] > 0
                    and r["Nplus"] >= 2
                    and r["VP"] == 1
                )
            else:
                confirm = None
            r["confirm"] = confirm

        # hot percentile within type (only finite Hot values)
        hot_ranks = _series_ranks([b["raw"].get("Hot") for b in group])
        for b, rank in zip(group, hot_ranks):
            b["raw"]["hotPct"] = _num(rank)
        for b in group:
            b["S"] = b["S_full"]
            b["Hot"] = b["raw"]["Hot"]
            b["C"] = b["raw"]["C"]
            b["confirm"] = b["raw"]["confirm"]
            b["hotPct"] = b["raw"]["hotPct"]
            b["state"], b["state_tone"] = _derive_state(b)
            b["reliable"] = bool(
                b["reliable_members"] and history_sufficient
                and all(_finite(b["S"][k]) for k in ("R", "B", "A", "L", "P"))
                and b["Hot"] is not None and b["C"] is not None
                and b["state"] != "数据不足"
            )
            b["history_reliable"] = history_sufficient

    # Concept clusters (current members, Jaccard >= 0.5) ---------------------
    _build_concept_clusters([b for b in baskets if b["type"] == "concept"])

    # Direction inputs ------------------------------------------------------
    for b in baskets:
        r = b["raw"]
        member_cols = sorted(b["member_cols"])
        # 5-day big-order flow ratio, current members (not only active today).
        fbig = None
        fbig_coverage = None
        if recent_len >= 5 and member_cols:
            numer = 0.0
            denom = 0.0
            obs = 0
            total = 5 * len(member_cols)
            complete = True
            for j in range(recent_len - 5, recent_len):
                row = recent_start + j
                f = flow[row, member_cols]
                a = amount[row, member_cols]
                ok = np.isfinite(f) & np.isfinite(a) & (a > 0)
                if not ok.any():
                    complete = False
                    break
                numer += float(np.sum(f[ok])) * 10.0
                denom += float(np.sum(a[ok]))
                obs += int(ok.sum())
            fbig_coverage = (obs / total) if total else None
            if complete and denom > 0 and fbig_coverage is not None and fbig_coverage >= 0.5:
                fbig = numer / denom
        # 10-day concentration: top three positive 10-day log returns / sum positives.
        tc = None
        if member_cols:
            vals = ret10[hist_len - 1, member_cols]
            vals = vals[np.isfinite(vals)]
            positive = vals[vals > 0]
            if positive.size:
                if positive.size > 3:
                    top3 = np.sort(positive)[-3:]
                else:
                    top3 = positive
                tc = float(np.sum(top3) / np.sum(positive))
        r["fbig_raw"] = fbig
        r["fbig_coverage"] = fbig_coverage
        r["tc_raw"] = tc

    # Type-level percentiles for direction inputs; concepts only primary.
    type_values_fbig = defaultdict(dict)
    type_values_tc = defaultdict(dict)
    for b in baskets:
        if b["type"] == "concept" and not b["is_primary"]:
            continue
        if b["raw"].get("fbig_raw") is not None:
            type_values_fbig[b["type"]][b["id"]] = b["raw"]["fbig_raw"]
        if b["raw"].get("tc_raw") is not None:
            type_values_tc[b["type"]][b["id"]] = b["raw"]["tc_raw"]
    pct_fbig = {}
    pct_tc = {}
    for t, values in type_values_fbig.items():
        ids = list(values.keys())
        ranks = _series_ranks([values[i] for i in ids])
        pct_fbig[t] = {i: _num(rank) for i, rank in zip(ids, ranks)}
    for t, values in type_values_tc.items():
        ids = list(values.keys())
        ranks = _series_ranks([values[i] for i in ids])
        pct_tc[t] = {i: _num(rank) for i, rank in zip(ids, ranks)}

    for b in baskets:
        r = b["raw"]
        S = b["S"]
        Fa = (S["A"] / 100.0) if _finite(S["A"]) else None
        pf_pct = pct_fbig.get(b["type"], {}).get(b["id"])
        # Direction percentiles are 0-100 from the shared helper; their
        # components in DirScore are 0-1 fractions (legacy rank_pct scale).
        pf = (pf_pct / 100.0) if _finite(pf_pct) else None
        F = (0.5 * Fa + 0.5 * pf) if Fa is not None and pf is not None else None
        K_pct = pct_tc.get(b["type"], {}).get(b["id"])
        K = (K_pct / 100.0) if _finite(K_pct) else None
        values = [S["R"], S["B"], S["L"], S["P"]]
        E = (float(np.mean(values)) / 100.0) if all(_finite(x) for x in values) else None
        C = r.get("C")
        Rcomp = (C / 100.0) if _finite(C) else None
        components = {
            "emotion": _round(E, 6),
            "funds": _round(F, 6),
            "concentration": _round(K, 6),
            "risk_safety": _round((1.0 - Rcomp) if Rcomp is not None else None, 6),
            "funds_A": _round(Fa, 6),
            "funds_bigflow": _round(pf, 6),
            "risk": _round(Rcomp, 6),
        }
        dir_score = None
        if E is not None and F is not None and K is not None and Rcomp is not None:
            dir_score = 0.25 * (E + F + K + (1.0 - Rcomp))
        missing_components = []
        if E is None:
            missing_components.append("emotion")
        if Fa is None:
            missing_components.append("funds_A")
        if pf is None:
            missing_components.append("funds_bigflow")
        if K is None:
            missing_components.append("concentration")
        if Rcomp is None:
            missing_components.append("risk")
        b["direction"] = {
            "DirScore": _round(dir_score, 6),
            "DirScore100": _round(dir_score * 100.0, 4) if dir_score is not None else None,
            "components": components,
            "raw": {
                "funds_bigflow_ratio": _round(r.get("fbig_raw"), 8),
                "funds_bigflow_coverage": _round(r.get("fbig_coverage"), 4),
                "funds_bigflow_percentile": _round(pf_pct, 4),
                "concentration_top3": _round(r.get("tc_raw"), 8),
                "concentration_percentile": _round(K_pct, 4),
            },
            "missing_components": missing_components,
            "weights": dict(DIRECTION_WEIGHTS),
            "formula": "DirScore = 0.25*emotion + 0.25*funds + 0.25*concentration + 0.25*risk_safety",
        }

    # Selection -------------------------------------------------------------
    candidate_inputs = []
    for b in baskets:
        candidate_inputs.append({
            "id": b["id"], "name": b["name"], "fullName": b["full_name"],
            "type": b["type"], "typeLabel": b["type_label"],
            "state": b["state"], "nEff": b["n_eff"],
            "memberCount": b["n_total"], "isPrimary": b["is_primary"],
            "DirScore": b["direction"]["DirScore"],
            "members": b["member_codes"],
            "components": b["direction"]["components"],
            "direction_missing": b["direction"]["missing_components"],
        })
    selection = select_directions(candidate_inputs)

    outcome = {}
    for entry in selection["overlap_audit"]:
        outcome[entry["id"]] = {
            "selected": bool(entry["selected"]),
            "rank": entry["rank"],
            "max_overlap": entry["max_overlap"],
            "overlap_with": entry["overlap_with"],
            "exclusion_reasons": list(entry["exclusion_reasons"]),
        }
    for entry in selection["excluded"]:
        if entry["id"] in outcome:
            continue
        outcome[entry["id"]] = {
            "selected": False,
            "rank": None,
            "max_overlap": entry.get("max_overlap"),
            "overlap_with": entry.get("overlap_with"),
            "exclusion_reasons": list(entry.get("exclusion_reasons") or []),
        }
    for b in baskets:
        oc = outcome.get(b["id"], {
            "selected": False, "rank": None, "max_overlap": None,
            "overlap_with": None, "exclusion_reasons": ["not_audited"],
        })
        b["selected"] = oc["selected"]
        b["rank"] = oc["rank"]
        b["max_overlap"] = oc["max_overlap"]
        b["overlap_with"] = oc["overlap_with"]
        b["exclusion_reasons"] = oc["exclusion_reasons"]
        b["direction"]["selected"] = oc["selected"]
        b["direction"]["rank"] = oc["rank"]
        b["direction"]["exclusion_reasons"] = list(oc["exclusion_reasons"])

    # Indicators & per-basket coverage -------------------------------------
    for b in baskets:
        b["indicators"] = build_indicators(b)
        counts = Counter(ind["status"] for ind in b["indicators"])
        applicable = sum(1 for ind in b["indicators"] if ind["applicable"])
        scored = counts.get("scored", 0)
        info = counts.get("info", 0)
        missing_count = counts.get("missing", 0)
        b["coverage"] = {
            "indicators": {
                "total": len(b["indicators"]),
                "applicable": applicable,
                "scored": scored,
                "info": info,
                "missing": missing_count,
                "not_applicable": counts.get("not_applicable", 0),
                "ratio": _round((scored + info) / applicable, 6) if applicable else None,
            },
            "history": {
                "days": total_history_days,
                "panel_days": hist_len,
                "recent_days": recent_len,
                "required_days": MIN_FULL_HISTORY_DAYS,
                "sufficient": history_sufficient,
                "pvhist_observations": b["raw"].get("shareHistObservations"),
                "pvhist_min_observations": PVHIST_MIN_OBS,
            },
            "members": {
                "total": b["n_total"],
                "active_today": b["n_eff"],
                "min_reliable": MIN_MEMBERS,
                "min_direction": MIN_DIRECTION_MEMBERS,
                "reliable": b["reliable_members"],
            },
            "flow": {
                "five_day_coverage": _round(b["raw"].get("flow_coverage"), 4),
                "direction_funds_coverage": _round(b["raw"].get("fbig_coverage"), 4),
            },
            "limits": {
                "current_available": bool(b["raw"].get("limitDataCurrent")),
                "previous_available": bool(b["raw"].get("limitDataPrevious")),
            },
        }

    # Roundings and public basket payload --------------------------------
    def _legacy_metrics(b):
        r = b["raw"]
        keys_pct = [
            "R5", "R10", "R20", "E5", "E10", "E20", "Eadj5", "AE5",
            "Brel5", "Brel20", "Babs5", "Babs20", "BMA20", "BNHL20", "Dw5", "EexK", "Ltop3",
            "v", "dv", "dv1", "LFB5", "ZTShare", "PR", "ZB", "Premium", "DIV", "DEV", "Rb5",
        ]
        out = {}
        for k in keys_pct:
            out[k] = _round(r[k] * 100.0, 4) if _finite(r.get(k)) else None
        for k in ("Pvhist", "H", "Relay", "S_Lgen", "RS_cs", "TopFreq10", "TopFreq20",
                  "RunLen", "Slope", "RSW", "EcoRisk", "Consist", "S_P", "S_C", "S_L"):
            val = r.get(k)
            if k == "S_C":
                val = r.get("C")
            if k == "Consist":
                out[k] = _round(val * 100.0, 4) if _finite(val) else None
            elif k == "Slope":
                out[k] = _round(val, 4) if _finite(val) else None
            else:
                out[k] = _round(val, 4) if _finite(val) else None
        out.update({
            "Nplus": r.get("Nplus"),
            "VP": r.get("VP"),
            "DPV": r.get("DPV"),
            "S_L": _round(r.get("S_L"), 4) if _finite(r.get("S_L")) else None,
            "S_C": _round(r.get("C"), 4) if _finite(r.get("C")) else None,
            "rsw": out.get("RSW"),
            "EexK_raw": out.get("EexK"),
            "PR_raw": out.get("PR"),
            "Premium_raw": out.get("Premium"),
            "Nplus_raw": r.get("Nplus"),
            "DPV_raw": r.get("DPV"),
        })
        return out

    metrics_keys = [
        "R5", "R10", "R20", "E5", "E10", "E20", "Eadj5", "AE5", "Nplus", "VP",
        "Brel5", "Brel20", "Babs5", "Babs20", "BMA20", "BNHL20", "Dw5", "EexK", "Ltop3",
        "v", "dv", "dv1", "Pvhist", "LFB5", "ZTShare", "PR", "ZB", "invZB", "Premium",
        "NegPremium", "H", "Relay", "S_Lgen", "RS_cs", "TopFreq10", "TopFreq20", "RunLen",
        "Consist", "Slope", "RSW", "DEV", "EcoRisk", "DIV", "DPV", "C", "S_R", "S_B",
        "S_A", "S_L", "S_P", "Hot", "confirm", "hotPct", "Rb5", "Brel5Prev",
        "fbig_raw", "fbig_coverage", "tc_raw",
    ]

    def _public_metrics(b):
        out = {}
        for k in metrics_keys:
            v = b["raw"].get(k)
            if isinstance(v, (bool, np.bool_)):
                out[k] = bool(v)
            elif k in ("Nplus", "RunLen") and v is not None and _finite(v):
                out[k] = int(v)
            elif k == "H" and v is not None and _finite(v):
                out[k] = int(round(float(v)))
            elif v is None:
                out[k] = None
            else:
                out[k] = _round(v, 6) if _finite(v) else None
        # ensure S_* and Hot are present from the canonical places
        out["S_R"] = _round(b["S"]["R"], 6)
        out["S_B"] = _round(b["S"]["B"], 6)
        out["S_A"] = _round(b["S"]["A"], 6)
        out["S_L"] = _round(b["S"]["L"], 6)
        out["S_P"] = _round(b["S"]["P"], 6)
        out["Hot"] = _round(b["Hot"], 6)
        out["C"] = _round(b["C"], 6)
        out["confirm"] = b["confirm"]
        out["hotPct"] = _round(b["hotPct"], 6)
        return out

    basket_payloads = []
    for b in baskets:
        S = {k: _round(b["S"][k], 4) for k in ("R", "B", "A", "L", "P")}
        metrics = _public_metrics(b)
        direction = _jsonable(b["direction"])
        admission = {
            "sentiment": _round(direction["components"].get("emotion", 0) * 100.0, 4)
            if direction["components"].get("emotion") is not None else None,
            "flow": _round(direction["components"].get("funds", 0) * 100.0, 4)
            if direction["components"].get("funds") is not None else None,
            "concentration": _round(direction["components"].get("concentration", 0) * 100.0, 4)
            if direction["components"].get("concentration") is not None else None,
            "risk_safety": _round(direction["components"].get("risk_safety", 0) * 100.0, 4)
            if direction["components"].get("risk_safety") is not None else None,
        }
        payload = {
            "id": b["id"],
            "name": b["name"],
            "full_name": b["full_name"],
            "fullName": b["full_name"],
            "type": b["type"],
            "type_label": b["type_label"],
            "typeLabel": b["type_label"],
            "group_label": b["group_label"],
            "groupLabel": b["group_label"],
            "code": b["code"],
            "n_eff": b["n_eff"],
            "nEff": b["n_eff"],
            "n_total": b["n_total"],
            "nTotal": b["n_total"],
            "member_count": b["n_total"],
            "effective_members": b["n_eff"],
            "reliable": bool(b["reliable"]),
            "narrow": bool(b["narrow"]),
            "members_reliable": bool(b["reliable_members"]),
            "history_reliable": bool(b["history_reliable"]),
            "is_primary": bool(b["is_primary"]),
            "primary_cluster": (
                b["cluster"]["primaryName"] if b["cluster"] else None
            ),
            "cluster": _jsonable(b["cluster"]),
            "S": S,
            "structure": {"SR": S["R"], "SB": S["B"], "SA": S["A"], "SL": S["L"], "SP": S["P"]},
            "Hot": _round(b["Hot"], 4),
            "hot": _round(b["Hot"], 4),
            "heat": _round(b["Hot"], 4),
            "C": _round(b["C"], 4),
            "c": _round(b["C"], 4),
            "confirm": b["confirm"],
            "hotPct": _round(b["hotPct"], 4),
            "hot_pct": _round(b["hotPct"], 4),
            "state": b["state"],
            "stateTone": b["state_tone"],
            "state_tone": b["state_tone"],
            "DirScore": direction["DirScore"],
            "DirScore100": direction["DirScore100"],
            "dir_score": direction["DirScore100"],
            "admission": admission,
            "direction": direction,
            "selected": bool(b["selected"]),
            "rank": b["rank"],
            "exclusion_reasons": list(b["exclusion_reasons"]),
            "exclusion_reason": "; ".join(b["exclusion_reasons"]) if b["exclusion_reasons"] else None,
            "max_overlap": b["max_overlap"],
            "overlap_with": b["overlap_with"],
            "membership_stability_5d": _round(b["membership_stability_5d"], 6),
            "metrics": metrics,
            "legacyMetrics": _jsonable(_legacy_metrics(b)),
            "leaders": _jsonable(b["raw"].get("leaders") if "leaders" in b["raw"] else []),
            "e5History": [
                _round(x * 100.0, 4) if _finite(x) else None
                for x in (b["raw"].get("e5_hist") or [])[-20:]
            ],
            "coverage": _jsonable(b["coverage"]),
            "indicators": b["indicators"],
        }
        if include_members:
            payload["members"] = b["member_codes"]
        basket_payloads.append(payload)

    # Public selection summaries -------------------------------------------
    basket_by_id = {p["id"]: p for p in basket_payloads}
    selected_payloads = []
    for c in selection["selected"]:
        p = basket_by_id.get(c["id"])
        if not p:
            continue
        selected_payloads.append({
            "id": p["id"], "name": p["name"], "full_name": p["full_name"],
            "type": p["type"], "type_label": p["type_label"], "group_label": p["group_label"],
            "state": p["state"], "stateTone": p["stateTone"],
            "Hot": p["Hot"], "C": p["C"], "S": p["S"],
            "n_eff": p["n_eff"], "n_total": p["n_total"], "member_count": p["n_total"],
            "reliable": p["reliable"], "is_primary": p["is_primary"],
            "cluster": p["cluster"],
            "DirScore": p["DirScore"], "DirScore100": p["DirScore100"], "dir_score": p["dir_score"],
            "components": p["direction"]["components"],
            "admission": p["admission"],
            "direction_raw": p["direction"]["raw"],
            "selected": True, "rank": c["rank"],
            "membership_stability_5d": p["membership_stability_5d"],
        })
    audit = _jsonable(selection["overlap_audit"])
    # Add current selected flag/rank and audit fields to excluded payloads.
    excluded_payloads = []
    for p in basket_payloads:
        if p["selected"]:
            continue
        excluded_payloads.append({
            "id": p["id"], "name": p["name"], "full_name": p["full_name"],
            "type": p["type"], "type_label": p["type_label"],
            "state": p["state"], "n_eff": p["n_eff"], "member_count": p["member_count"],
            "is_primary": p["is_primary"], "reliable": p["reliable"],
            "DirScore": p["DirScore"], "DirScore100": p["DirScore100"],
            "components": p["direction"]["components"],
            "direction_missing": p["direction"]["missing_components"],
            "selected": False,
            "exclusion_reasons": p["exclusion_reasons"],
            "exclusion_reason": p["exclusion_reason"],
            "max_overlap": p["max_overlap"], "overlap_with": p["overlap_with"],
        })

    candidate_payloads = []
    audit_by_id = {a["id"]: a for a in audit}
    for c in selection["eligible"]:
        p = basket_by_id.get(c["id"])
        a = audit_by_id.get(c["id"], {})
        if not p:
            continue
        candidate_payloads.append({
            "id": p["id"], "name": p["name"], "full_name": p["full_name"],
            "type": p["type"], "type_label": p["type_label"],
            "state": p["state"], "stateTone": p["stateTone"],
            "Hot": p["Hot"], "C": p["C"], "S": p["S"],
            "n_eff": p["n_eff"], "n_total": p["n_total"], "member_count": p["member_count"],
            "is_primary": p["is_primary"], "reliable": p["reliable"],
            "DirScore": p["DirScore"], "DirScore100": p["DirScore100"],
            "components": p["direction"]["components"],
            "admission": p["admission"],
            "selected": p["selected"], "rank": p["rank"],
            "max_overlap": a.get("max_overlap", p["max_overlap"]),
            "overlap_with": a.get("overlap_with", p["overlap_with"]),
            "exclusion_reasons": p["exclusion_reasons"],
            "exclusion_reason": p["exclusion_reason"],
        })

    direction_members = {}
    for c in selection["selected"]:
        b = next((x for x in baskets if x["id"] == c["id"]), None)
        if b is not None:
            direction_members[b["id"]] = b["member_codes"]

    type_counts = {}
    for t in TYPE_META:
        group = [p for p in basket_payloads if p["type"] == t["key"]]
        type_counts[t["key"]] = {
            "label": t["label"], "count": len(group),
            "reliable_count": sum(1 for p in group if p["reliable"]),
            "primary_cluster_count": sum(1 for p in group if p["is_primary"]),
        }
    exclusion_categories = Counter()
    for p in excluded_payloads:
        for reason in p["exclusion_reasons"]:
            exclusion_categories[reason.split(":", 1)[0]] += 1

    notes = [
        "行业/概念成分来自统一 membership 快照：申万一级/二级按 in_date/out_date 重建时点成分，概念使用最近25个交易日成分快照；未调用 Tushare。",
        "行业与概念热度沿用 theme-radar V1.1 核心43项（第1–6类）；第7类新闻/公告12项未接入，不在本层。",
        "方向准入沿用 V0.2.1 F1–F8：DirScore=0.25×情绪+0.25×资金+0.25×集中度+0.25×风险安全；原型等权、未回测校准。",
        "方向筛选：state∈{确认热点,观察 / 升温}、有效成员≥15、概念仅primary cluster、重叠≥0.50去重、最多5个不补位。",
        "行情收益改为共享 base_panel 的对数收益；旧 theme-radar 使用简单涨幅复利，数值会有显式差异，详见 method.differences_from_theme_radar。",
        "缺失不补0/50：历史不足时相关分位、S维度、Hot、C、DirScore 为 null，并标记 status=missing / reliable=false；旧版对缺失分位默认50的处理未沿用。",
        "概念长历史成交占比（P_vhist）使用当前成分回看最近250个交易日，存在成分漂移/前视限制（与旧版相同）。",
    ]
    if not history_sufficient:
        notes.insert(0, (
            f"当前核心行情仅 {total_history_days} 个交易日，短于完整行业指标所需的 {MIN_FULL_HISTORY_DAYS} 个交易日；"
            "长窗口收益、广度、成交占比变化、P_vhist 与方向准入大多为缺失，已明确标记而非填充中性值。"
        ))

    method = {
        "schema_version": SCHEMA_VERSION,
        "return_basis": "shared log returns from base_panel.build_daily_panel (ret_1d/ret_5/ret_10/ret_20)",
        "shared_panel": {
            "builder": "pipeline.base_panel.panel_from_unified_snapshot + build_daily_panel",
            "history_retained_days": hist_len,
            "history_retention_window": HISTORY_WINDOW,
            "retention_reason": "max lookback used by P_vhist/shareHist is 250 sessions; no metric needs more",
        },
        "indicator_count": 43,
        "categories": CAT_META,
        "hot_weights": DEFAULT_WEIGHTS,
        "state_thresholds": DEFAULT_THRESHOLDS,
        "hot_formula": "0.35*S_R + 0.25*S_B + 0.20*S_A + 0.10*S_L + 0.10*S_P",
        "state_rule": "legacy 7 states; adds explicit 数据不足 when required inputs are missing",
        "direction": {
            "formula": "DirScore = 0.25*(E + F + K + (1 - R))",
            "emotion": "E = mean(S_R,S_B,S_L,S_P)/100",
            "funds": "F = 0.5*S_A/100 + 0.5*Q(funds_bigflow_ratio)",
            "concentration": "K = Q(concentration_top3)",
            "risk_safety": "1 - C/100",
            "percentiles": "within basket type; concepts only primary clusters enter Q; preprocess.percentile_rank midrank (0-100), min_count=2",
            "min_members": MIN_DIRECTION_MEMBERS,
            "allowed_states": list(ALLOWED_STATES),
            "primary_cluster_only_for_concepts": True,
            "overlap": "intersection / min(len(a),len(b)) >= 0.50, keep higher DirScore",
            "max_selected": MAX_DIRECTIONS,
            "no_padding": True,
            "weights": DIRECTION_WEIGHTS,
            "funds_bigflow": "sum(max(member moneyflow_net_large over last 5 sessions))*10 / sum(amount of covered member-days); 万元 vs 千元 unit conversion; requires 5 complete sessions and coverage >= 0.50",
            "concentration_top3": "sum(top 3 positive 10-day member log returns) / sum(all positive 10-day member log returns), current membership",
        },
        "differences_from_theme_radar": [
            "收益：旧实现使用简单涨幅逐日等权复利；本实现使用共享复权对数收益 ret_1d/ret_5/ret_10/ret_20，R5/R10/R20/E5/E10/E20/Eadj5/AE5/Brel/Babs/Dw5/Premium 等由对数收益重建。",
            "横截面分位：旧 rank_scores 为 (rank-1)/(n-1)*100（单样本=50）；本实现用 preprocess.percentile_rank 的中心化 midrank，并要求至少2个有效样本，否则缺失。",
            "缺失：旧 q_values 默认50、P_vhist 历史不足默认50、relay/eco 子项无样本默认50；本实现全部保持 null，复合分所需输入缺失则复合分为 null。",
            "概念 C：旧版在无涨停生态时仍以 EcoRisk 的默认分位50进入；本实现当 relayActive=false 时视为不适用，按行业形式在0.85权重上重归一；relayActive=true 时 Relay/EcoRisk 仅在可用子项上重归一。",
            "方向层使用未舍入的内部值（旧 select_directions 读取已四舍五入的 dashboard 字段），因此边界排序可能有小幅差异。",
            "大单净流入占比 LFB5 与方向资金比均只使用有资金流数据的成员-日，并要求5个交易日完整、覆盖率≥0.50；旧版把缺失资金流按0参与求和。",
            "方向层重叠审计覆盖全部合格候选（旧脚本选满5个后即停止输出审计）；入选顺序与规则不变。",
            "S_P 的 TopFreq/RunLen 在无足够历史时缺失（旧版 TopFreq 默认0、RunLen 为0）；Nplus 需要5/10/20日超额全部可得（旧版仅计有限正值）。",
            "标记类指标：1.7 为 info 分类且不再给固定50分；3.5/6.6 仍为规则驱动的0/100分；旧版缺失时默认的50分均不再使用。",
            "reliable 口径：本实现要求成员数≥8、完整历史（≥25交易日）且 S/Hot/C/state 可得；旧的成员数口径保留在 members_reliable 字段。",
        ],
        "units": {
            "S_Hot_C_DirScore100_indicator_score": "0-100",
            "DirScore": "0-1 (legacy direction scale)",
            "admission_and_dir_score": "0-100 (DirScore*100)",
            "return_metrics": "decimal log return",
            "ratio_metrics": "0-1 except Pvhist which is 0-100",
            "legacyMetrics": "older theme-radar display scale: returns/ratios *100; same key names where applicable",
        },
        "direction_components_missing_policy": "missing_components lists emotion/funds_A/funds_bigflow/concentration/risk; any missing component makes F/K/E/R or DirScore null",
    }

    quality = {
        "core_as_of": asof,
        "membership_as_of": str((membership_snapshot.get("meta") or {}).get("asOf") or ""),
        "events_as_of": (
            str((events_snapshot.get("meta") or {}).get("asOf") or "") if events_snapshot is not None else None
        ),
        "aligned": True,
        "events_used": False,
        "history_days": total_history_days,
        "panel_history_days": hist_len,
        "recent_days": recent_len,
        "required_history_days": MIN_FULL_HISTORY_DAYS,
        "history_sufficient": bool(history_sufficient),
        "full_history_reliable": bool(history_sufficient),
        "concept_membership_days": sorted(str(d) for d in concept_recent_raw.keys()),
        "member_universe": len(codes),
        "limitations": notes,
        "basket_counts": {
            "total": len(basket_payloads),
            "reliable": sum(1 for p in basket_payloads if p["reliable"]),
            "type": {k: v["count"] for k, v in type_counts.items()},
        },
    }

    result = {
        "schema_version": SCHEMA_VERSION,
        "as_of": f"{asof[:4]}-{asof[4:6]}-{asof[6:8]}",
        "asOf": asof,
        "generated_at": generated_at or datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "method": method,
        "quality": quality,
        "category_meta": CAT_META,
        "type_counts": type_counts,
        "summary": {
            "basket_count": len(basket_payloads),
            "reliable_basket_count": sum(1 for p in basket_payloads if p["reliable"]),
            "eligible_count": len(candidate_payloads),
            "candidate_count": len(candidate_payloads),
            "selected_count": len(selected_payloads),
            "excluded_count": len(excluded_payloads),
            "max_directions": MAX_DIRECTIONS,
            "no_padding": True,
            "history_days": total_history_days,
            "panel_history_days": hist_len,
            "recent_days": recent_len,
            "history_sufficient": bool(history_sufficient),
            "selected_ids": [p["id"] for p in selected_payloads],
            "exclusion_reason_counts": dict(exclusion_categories),
            "indicator_count": 43,
        },
        "membership_as_of": asof,
        "eligible_count": len(candidate_payloads),
        "max_selected": MAX_DIRECTIONS,
        "selection_note": "当日方向由批处理锁定，前端只调整个股评分；本层最多5个方向，不补位。",
        "selection": {
            "max_selected": MAX_DIRECTIONS,
            "min_effective_members": MIN_DIRECTION_MEMBERS,
            "allowed_states": list(ALLOWED_STATES),
            "overlap_threshold": OVERLAP_THRESHOLD,
            "primary_cluster_only_for_concepts": True,
            "no_padding": True,
        },
        "baskets": basket_payloads,
        "candidates": candidate_payloads,
        "selected": selected_payloads,
        "selected_directions": selected_payloads,
        "excluded": excluded_payloads,
        "overlap_audit": audit,
        "overlapAudit": audit,
        "direction_members": direction_members,
        "directionMembers": direction_members,
    }
    return _jsonable(result)


def compute_industry_layer_from_files(
    core_path=DEFAULT_CORE,
    membership_path=DEFAULT_MEMBERSHIP,
    events_path=None,
    *,
    include_members=True,
    generated_at=None,
):
    core = load_snapshot(Path(core_path))
    membership = load_snapshot(Path(membership_path))
    events = load_snapshot(Path(events_path)) if events_path else None
    return compute_industry_layer(
        core, membership, events, include_members=include_members, generated_at=generated_at
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--core", type=Path, default=DEFAULT_CORE)
    ap.add_argument("--membership", type=Path, default=DEFAULT_MEMBERSHIP)
    ap.add_argument("--events", type=Path, default=None, help="Optional events snapshot (validated for as-of only; not used by current metrics)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--smoke", action="store_true", help="Use core_market_smoke + membership_smoke (local validation only)")
    ap.add_argument("--no-members", action="store_true", help="Do not include full member code lists in each basket")
    args = ap.parse_args()

    core_path = args.core
    membership_path = args.membership
    if args.smoke:
        core_path = SMOKE_CORE
        membership_path = SMOKE_MEMBERSHIP
        if args.events is None and SMOKE_EVENTS.exists():
            args.events = SMOKE_EVENTS
    result = compute_industry_layer_from_files(
        core_path, membership_path, args.events,
        include_members=not args.no_members,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    s = result["summary"]
    print(
        f"[industry] as_of={result['asOf']} history={s['history_days']}d recent={s['recent_days']}d "
        f"baskets={s['basket_count']} reliable={s['reliable_basket_count']} "
        f"eligible={s['eligible_count']} selected={s['selected_count']} "
        f"history_sufficient={s['history_sufficient']}"
    )
    for p in result["selected"]:
        print(
            f"  #{p['rank']} {p['full_name']} | {p['type_label']} | state={p['state']} | "
            f"DirScore={p['DirScore100']} | Hot={p['Hot']} | nEff={p['n_eff']}"
        )
    print(f"[industry] wrote {args.out}")


if __name__ == "__main__":
    main()
