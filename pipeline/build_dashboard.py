"""Assemble the three unified layers into the dashboard JSON consumed by the frontend.

This module is the only place that adapts the *real* outputs of

* ``pipeline.market_aggregation`` (26 market indicators, T/H/F/V/R, risk gate),
* ``pipeline.industry_layer`` (43 industry indicators, fixed directions), and
* ``pipeline.stock_layer`` (31 stock indicators, E4/E5, Top 20)

into the schema read by ``public/app.js``.  It does not re-implement any scoring
formula and it never modifies the layer modules.

Key rules
---------
* Market indicators are mapped from the layer's real rolling percentiles only.
  The legacy ``p_scoring`` fallback (missing percentile -> 50) is *not* copied
  into indicator scores; the layer's own ``scores_reliable`` flag is preserved.
* Stock layer output is used verbatim for E4/E5 and the final Top 20.  No stock
  is added to pad the list.  A/D records are reference-only and stay outside
  the composite; their missing/unverified status is preserved.
* Directions default to the industry layer's selected directions and
  ``direction_members``.  ``--directions-json`` is an explicitly marked local
  validation override; there is no implicit fallback to old directions or to
  the whole universe.
* The output is strict JSON (``allow_nan=False``).

CLI examples::

    python -m pipeline.build_dashboard \
        --core data/cache/core_market.pkl.gz \
        --membership data/cache/membership.pkl.gz \
        --events data/cache/events.pkl.gz \
        --financial data/cache/financial_raw.pkl.gz \
        --market-context data/cache/market_context.pkl.gz \
        --candidate-context data/cache/candidate_context.pkl.gz \
        --out data/unified_dashboard.json

    # Local smoke validation: existing local files + explicitly marked override.
    python -m pipeline.build_dashboard --smoke \
        --directions-json ../stock-radar/data/directions.json \
        --out ../tmp/unified_dashboard_smoke.json
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import pickle
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:  # package import (python -m pipeline.build_dashboard)
    from . import industry_layer as industry_layer_mod
    from . import market_aggregation as market_aggregation_mod
    from . import market_scoring as market_scoring_mod
    from . import stock_layer as stock_layer_mod
    from .manifest import SCHEMA_VERSION, artifact_record, build_manifest
except ImportError:  # direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import importlib

    industry_layer_mod = importlib.import_module("pipeline.industry_layer")
    market_aggregation_mod = importlib.import_module("pipeline.market_aggregation")
    market_scoring_mod = importlib.import_module("pipeline.market_scoring")
    stock_layer_mod = importlib.import_module("pipeline.stock_layer")
    _manifest = importlib.import_module("pipeline.manifest")
    SCHEMA_VERSION = _manifest.SCHEMA_VERSION
    artifact_record = _manifest.artifact_record
    build_manifest = _manifest.build_manifest


ROOT = Path(__file__).resolve().parent.parent
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_OUT = ROOT / "data" / "unified_dashboard.json"

INPUT_LABELS = {
    "core": "core_market 核心行情",
    "membership": "membership 行业/概念成员",
    "events": "events 交易事件/筹码",
    "financial": "financial_raw 财务与预期",
    "market_context": "market_context 市场上下文",
    "candidate_context": "candidate_context 候选公告/新闻/审计",
}

DEFAULT_PATH_NAMES = {
    "core": "core_market.pkl.gz",
    "membership": "membership.pkl.gz",
    "events": "events.pkl.gz",
    "financial": "financial_raw.pkl.gz",
    "market_context": "market_context.pkl.gz",
    "candidate_context": "candidate_context.pkl.gz",
}

# Smoke preset: use the files that currently exist locally, preferring the
# short-history files produced by the smoke runs.  Any explicitly supplied
# path still wins over this preset.
SMOKE_PATH_CANDIDATES = {
    # Prefer the *_smoke copy: while this task ran, another process upgraded
    # core_market.pkl.gz to the full 1000-day snapshot, so --smoke must select
    # the stable 3-day validation file to keep the smoke run reproducible.
    "core": ("core_market_smoke.pkl.gz", "core_market.pkl.gz"),
    "membership": ("membership_smoke.pkl.gz", "membership.pkl.gz"),
    "events": ("events.pkl.gz", "events_smoke.pkl.gz"),
    "financial": ("financial_raw.pkl.gz", "financial_smoke.pkl.gz"),
    "market_context": ("market_context_smoke.pkl.gz", "market_context.pkl.gz"),
    "candidate_context": ("candidate_context_smoke.pkl.gz", "candidate_context.pkl.gz"),
}

GROUP_ORDER = ("trend", "flow", "sentiment", "fundamental", "risk")
GROUP_LABELS = {
    "trend": "趋势领导",
    "flow": "量价资金",
    "sentiment": "短线情绪",
    "fundamental": "基本面验证",
    "risk": "风险强度",
}
MARKET_CATEGORY_LABELS = {
    "volume": "量能",
    "breadth": "宽度与赚钱效应",
    "leverage": "杠杆",
    "volatility": "波动与分歧",
    "game": "博弈结构",
    "valuation": "估值",
}
MARKET_META = {
    row[0]: {"id": row[0], "category": row[1], "name": row[2]}
    for row in market_scoring_mod.INDICATOR_META
}
MARKET_IDS = tuple(row[0] for row in market_scoring_mod.INDICATOR_META)

STOCK_KEYS = (
    tuple(f"A{i}" for i in range(1, 5))
    + tuple(f"B{i}" for i in range(1, 12))
    + tuple(f"C{i}" for i in range(1, 7))
    + tuple(f"D{i}" for i in range(1, 6))
    + tuple(f"E{i}" for i in range(1, 6))
)
STOCK_ALLOWED_STATUSES = {
    "scored", "proxy", "missing", "not_applicable", "ignored", "info", "pass", "fail",
}
STOCK_SCORE_STATUSES = {"scored", "proxy"}
PLACEHOLDER_STATUSES = {"missing", "info", "not_applicable", "ignored"}

PRESETS = [
    {"key": "trend", "label": "趋势优先", "note": "提高趋势领导组权重；只影响个股层评分，不重新选方向。",
     "weights": {"trend": 55, "flow": 22, "sentiment": 10, "fundamental": 8, "risk": 5}},
    {"key": "flow", "label": "资金优先", "note": "提高量价资金组权重；只影响个股层评分，不重新选方向。",
     "weights": {"trend": 22, "flow": 55, "sentiment": 10, "fundamental": 8, "risk": 5}},
    {"key": "sentiment", "label": "情绪优先", "note": "提高短线情绪组权重；只影响个股层评分，不重新选方向。",
     "weights": {"trend": 25, "flow": 15, "sentiment": 50, "fundamental": 5, "risk": 5}},
    {"key": "balanced", "label": "均衡原型", "note": "恢复数据字典原型权重（未回测校准）。",
     "weights": {"trend": 40, "flow": 25, "sentiment": 15, "fundamental": 10, "risk": 10}},
    {"key": "risk", "label": "风险优先", "note": "提高风险组权重（减项），压缩高波动 / 拥挤标的得分。",
     "weights": {"trend": 25, "flow": 20, "sentiment": 10, "fundamental": 5, "risk": 40}},
]


# ---------------------------------------------------------------------------
# Small numeric / JSON helpers
# ---------------------------------------------------------------------------


def _num(value):
    """Finite float or None (never converts booleans or non-numeric strings)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _round(value, digits=4):
    x = _num(value)
    return round(x, digits) if x is not None else None


def _first_num(*values):
    for value in values:
        x = _num(value)
        if x is not None:
            return x
    return None


def _json_safe(value):
    """Recursively coerce to JSON-safe builtins; NaN/Inf become None."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    # numpy scalars/arrays without importing numpy here
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _json_safe(item())
        except Exception:  # pragma: no cover - defensive
            pass
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        try:
            return _json_safe(tolist())
        except Exception:  # pragma: no cover - defensive
            pass
    return str(value)


def _compact_date(value):
    text = str(value or "")
    digits = "".join(ch for ch in text[:10] if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else None


def _iso_date(value):
    text = str(value or "")
    if not text:
        return None
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}"
    return text


def _now_iso():
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def _fmt_num(value):
    x = _num(value)
    if x is None:
        return None
    if abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    if abs(x) >= 1000:
        return f"{x:,.2f}".rstrip("0").rstrip(".")
    return f"{x:.6f}".rstrip("0").rstrip(".")


def _dedupe(items, limit=80):
    out, seen = [], set()
    for item in items:
        if item is None:
            continue
        text = str(item)
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _path_display(path):
    try:
        p = Path(path).resolve()
        try:
            return p.relative_to(ROOT).as_posix()
        except ValueError:
            return str(p)
    except Exception:  # pragma: no cover - defensive
        return str(path)


def _tone(score, status):
    s = str(status or "")
    if s == "missing":
        return "muted", "缺失"
    if s == "not_applicable":
        return "muted", "不适用"
    if s == "ignored":
        return "muted", "忽略"
    if s == "info":
        return "neutral", "参考"
    if s == "pass":
        return "good", "通过"
    if s == "fail":
        return "risk", "未通过"
    if s == "partial":
        return "warn", "部分覆盖"
    x = _num(score)
    if x is None:
        return "neutral", "待定"
    if x >= 80:
        return "hot", "高位"
    if x >= 60:
        return "good", "偏强"
    if x >= 40:
        return "neutral", "中性"
    if x >= 20:
        return "cool", "偏弱"
    return "cool", "低位"


# ---------------------------------------------------------------------------
# Input paths / loading
# ---------------------------------------------------------------------------


def default_paths(smoke=False):
    """Return absolute default input paths (production or local smoke preset)."""
    out = {}
    for key in DEFAULT_PATH_NAMES:
        if smoke:
            chosen = None
            for name in SMOKE_PATH_CANDIDATES[key]:
                candidate = ROOT / "data" / "cache" / name
                if candidate.is_file():
                    chosen = candidate
                    break
            if chosen is None:
                chosen = ROOT / "data" / "cache" / SMOKE_PATH_CANDIDATES[key][0]
        else:
            chosen = ROOT / "data" / "cache" / DEFAULT_PATH_NAMES[key]
        out[key] = chosen
    return out


def _input_as_of(key, obj):
    meta = obj.get("meta") if isinstance(obj, dict) else None
    if not isinstance(meta, dict):
        return None
    for name in ("asOf", "as_of"):
        if meta.get(name):
            return str(meta[name])
    if key == "candidate_context":
        for name in ("cutoff", "fetchedAt"):
            if meta.get(name):
                return str(meta[name])
    return None


def _input_generated_at(key, obj):
    meta = obj.get("meta") if isinstance(obj, dict) else None
    if not isinstance(meta, dict):
        return None
    for name in ("generatedAt", "fetchedAt"):
        if meta.get(name):
            return str(meta[name])
    return None


def _input_rows(key, obj):
    if not isinstance(obj, dict):
        return None
    if key == "core":
        return len(obj.get("marketDays") or {})
    if key == "membership":
        return len(obj.get("industryRecords") or []) + len(obj.get("conceptList") or [])
    if key == "events":
        return len(obj.get("topListByDate") or {}) + len(obj.get("blockTradeByDate") or {})
    if key == "financial":
        finance = obj.get("finance") or {}
        return sum(len(v) for v in finance.values() if isinstance(v, list))
    if key == "market_context":
        return len(obj.get("margin") or []) + len(obj.get("indexValuation") or [])
    if key == "candidate_context":
        return len(obj.get("announcements") or {}) + len(obj.get("majorNews") or [])
    return None


def _read_pickle_any(path):
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b":
        with gzip.open(path, "rb") as fh:
            return pickle.load(fh)
    with open(path, "rb") as fh:
        return pickle.load(fh)


def load_inputs(paths):
    """Load the six unified artifacts; missing/unreadable inputs are recorded."""
    inputs, meta = {}, {}
    for key in DEFAULT_PATH_NAMES:
        path = paths.get(key) if isinstance(paths, dict) else None
        p = Path(path).resolve() if path is not None else None
        rec = {
            "key": key,
            "label": INPUT_LABELS[key],
            "path": _path_display(p) if p is not None else None,
            "exists": bool(p and p.is_file()),
            "loaded": False,
            "status": "missing",
            "error": None,
            "as_of": None,
            "as_of_compact": None,
            "generated_at": None,
            "rows": None,
            "bytes": None,
            "sha256": None,
        }
        inputs[key] = None
        if p is None or not p.is_file():
            rec["error"] = "file does not exist"
            meta[key] = rec
            continue
        try:
            rec["bytes"] = p.stat().st_size
            obj = _read_pickle_any(p)
            if not isinstance(obj, dict):
                raise ValueError(f"expected a dict snapshot, got {type(obj).__name__}")
            inputs[key] = obj
            rec["loaded"] = True
            rec["status"] = "loaded"
            rec["as_of"] = _input_as_of(key, obj)
            rec["as_of_compact"] = _compact_date(rec["as_of"])
            rec["generated_at"] = _input_generated_at(key, obj)
            rec["rows"] = _input_rows(key, obj)
            try:
                try:
                    record = artifact_record(p, ROOT)
                except ValueError:
                    record = artifact_record(p)
                rec["sha256"] = record.get("sha256")
            except Exception as exc:  # hashing failure must not hide the data
                rec["error"] = f"sha256 unavailable: {type(exc).__name__}: {exc}"
        except Exception as exc:
            rec["status"] = "error"
            rec["error"] = f"{type(exc).__name__}: {exc}"
        meta[key] = rec
    return inputs, meta


# ---------------------------------------------------------------------------
# Direction resolution
# ---------------------------------------------------------------------------


def _prepare_override(override, max_directions=5):
    """Validate an explicit local directions override and cap it at 5 fixed directions."""
    if isinstance(override, list):
        selected_raw, members_raw = override, {}
    elif isinstance(override, dict):
        selected_raw = override.get("selected")
        if not selected_raw and isinstance(override.get("directions"), list):
            selected_raw = override.get("directions")
        members_raw = override.get("directionMembers") or override.get("direction_members") or {}
    else:
        raise ValueError("directions override must be a JSON object or list")
    if not isinstance(selected_raw, list) or not selected_raw:
        raise ValueError("directions override must contain a non-empty 'selected' list")
    name_by_id = {}
    if isinstance(override, dict):
        pool = list(override.get("candidates") or []) + list(override.get("selected") or [])
        for item in pool:
            if isinstance(item, dict) and item.get("id"):
                name_by_id[str(item["id"])] = str(item.get("fullName") or item.get("name") or item["id"])
    selected, seen = [], set()
    for item in selected_raw:
        if isinstance(item, str):
            item = {"id": item, "name": item}
        if not isinstance(item, dict):
            continue
        did = str(item.get("id") or item.get("direction_id") or item.get("code") or "")
        if not did or did in seen:
            continue
        clean = dict(item)
        clean["id"] = did
        if not (clean.get("name") or clean.get("fullName")):
            clean["name"] = name_by_id.get(did, did)
        selected.append(clean)
        seen.add(did)
    if not selected:
        raise ValueError("directions override has no valid selected direction with an id")
    truncated = len(selected) > max_directions
    selected = selected[:max_directions]
    resolved_members = {}
    for item in selected:
        did = item["id"]
        ms = members_raw.get(did) if isinstance(members_raw, dict) else None
        if ms is None:
            ms = item.get("members") or item.get("codes") or item.get("directionMembers") or []
        resolved_members[did] = ms
    resolved = {"selected": selected, "directionMembers": resolved_members}
    meta = {
        "selected_ids": [item["id"] for item in selected],
        "truncated": truncated,
        "as_of": override.get("asOf") if isinstance(override, dict) else None,
        "generated_at": override.get("generatedAt") if isinstance(override, dict) else None,
    }
    return resolved, meta


def resolve_directions(industry_result, override=None):
    """Resolve the fixed directions for stock_layer.

    ``override`` is explicit and marked; otherwise only industry-layer selected
    directions are used.  An empty selection returns ``(None, 'none')`` so the
    caller can skip stock_layer instead of passing an empty mapping that the
    layer would turn into ``__ALL__``.
    """
    if override is not None:
        resolved, meta = _prepare_override(override)
        return resolved, "directions_override", meta
    if isinstance(industry_result, dict):
        selected = industry_result.get("selected") or []
        selected = [item for item in selected if isinstance(item, dict) and item.get("id")]
        if selected:
            members = industry_result.get("direction_members") or industry_result.get("directionMembers") or {}
            resolved = {"selected": selected, "directionMembers": members}
            return resolved, "industry_layer", {"selected_ids": [str(x["id"]) for x in selected]}
    return None, "none", {}


# ---------------------------------------------------------------------------
# Layer execution
# ---------------------------------------------------------------------------


def compute_layers(
    inputs,
    inputs_meta,
    *,
    directions_override=None,
    directions_path=None,
    top_n=20,
):
    """Call the three implemented layer modules and record honest statuses."""
    inputs = inputs or {}
    top_n = max(1, min(int(top_n or 20), 20))
    core = inputs.get("core")
    membership = inputs.get("membership")
    events = inputs.get("events")
    financial = inputs.get("financial")
    context = inputs.get("market_context")
    candidate_context = inputs.get("candidate_context")

    layers = {
        "inputs": inputs,
        "inputs_meta": inputs_meta or {},
        "top_n": top_n,
        "market": {"result": None, "status": "skipped", "reason": None, "elapsed_seconds": 0.0, "warnings": []},
        "industry": {"result": None, "status": "skipped", "reason": None, "elapsed_seconds": 0.0, "warnings": []},
        "stock": {"result": None, "status": "skipped", "reason": None, "elapsed_seconds": 0.0, "warnings": []},
    }

    # ---- market aggregation -------------------------------------------------
    if core is None:
        layers["market"]["reason"] = "core_market 未加载，市场层未运行。"
    else:
        started = time.perf_counter()
        try:
            result = market_aggregation_mod.compute_market_aggregation(
                core, context, events=events, membership=membership
            )
            layers["market"].update({"result": result, "status": "ok", "reason": None})
        except Exception as exc:
            layers["market"].update({
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
            })
        layers["market"]["elapsed_seconds"] = round(time.perf_counter() - started, 3)

    # ---- industry layer -----------------------------------------------------
    if core is None:
        layers["industry"]["reason"] = "core_market 未加载，行业层未运行。"
    elif membership is None:
        layers["industry"]["reason"] = "membership 未加载，行业层未运行（无法构建行业/概念成员）。"
    else:
        started = time.perf_counter()
        try:
            result = industry_layer_mod.compute_industry_layer(
                core, membership, events, include_members=True
            )
            layers["industry"].update({"result": result, "status": "ok", "reason": None})
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            # events is optional for industry metrics and is only validated for
            # as-of alignment.  If it is the mismatched input, recompute without
            # it and record the omission instead of failing the whole layer.
            if events is not None and "as-of mismatch" in str(exc) and "events" in str(exc):
                try:
                    result = industry_layer_mod.compute_industry_layer(
                        core, membership, None, include_members=True
                    )
                    layers["industry"].update({
                        "result": result,
                        "status": "ok",
                        "reason": None,
                        "warnings": [message + "；行业层已在去掉 events 后继续计算。"],
                    })
                except Exception as exc2:
                    layers["industry"].update({
                        "status": "error",
                        "reason": f"{type(exc2).__name__}: {exc2}",
                    })
            else:
                layers["industry"].update({"status": "error", "reason": message})
        layers["industry"]["elapsed_seconds"] = round(time.perf_counter() - started, 3)

    # ---- fixed directions ---------------------------------------------------
    override_meta = None
    try:
        resolved, source, override_meta = resolve_directions(
            layers["industry"].get("result"), directions_override
        )
    except Exception as exc:
        # An explicit override that is malformed is a hard error: do not fall
        # back silently to industry selections or to the old directions.
        raise ValueError(f"invalid directions override: {exc}") from exc

    layers["directions"] = {
        "source": source,
        "override": directions_override,
        "path": directions_path,
        "resolved": resolved,
        "meta": override_meta or {},
        "selected_ids": list((resolved or {}).get("selected") and
                             [str(x.get("id")) for x in resolved["selected"]] or []),
    }

    # ---- stock layer --------------------------------------------------------
    if resolved is None:
        if source == "none":
            layers["stock"]["reason"] = (
                "没有可用的固定方向：不存在 directions override，且 industry_layer 未选出方向；"
                "按规则跳过 stock_layer，不回退到全市场或旧方向。"
            )
        else:  # pragma: no cover - defensive
            layers["stock"]["reason"] = "没有可用的固定方向，跳过 stock_layer。"
    elif core is None:
        layers["stock"]["reason"] = "core_market 未加载，个股层未运行。"
    else:
        started = time.perf_counter()
        try:
            market_result = layers["market"].get("result")
            industry_result = layers["industry"].get("result")
            market_factors = (
                {"scores": market_result.get("scores"), "as_of": market_result.get("as_of")}
                if isinstance(market_result, dict) else None
            )
            industry_factors = (
                {
                    "selected_ids": [str(x.get("id")) for x in (industry_result.get("selected") or []) if isinstance(x, dict)],
                    "eligible_count": industry_result.get("eligible_count"),
                    "as_of": industry_result.get("asOf") or industry_result.get("as_of"),
                }
                if isinstance(industry_result, dict) else None
            )
            result = stock_layer_mod.compute_stock_layer(
                core_market=core,
                events=events,
                financial_raw=financial,
                candidate_context=candidate_context,
                directions=resolved,
                asof=None,
                market_factors=market_factors,
                industry_factors=industry_factors,
                top_n=top_n,
            )
            layers["stock"].update({"result": result, "status": "ok", "reason": None})
        except Exception as exc:
            layers["stock"].update({
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
            })
        layers["stock"]["elapsed_seconds"] = round(time.perf_counter() - started, 3)

    return layers


# ---------------------------------------------------------------------------
# Market adapter
# ---------------------------------------------------------------------------


def _display_pairs(values, limit=4):
    if not isinstance(values, dict):
        return []
    parts = []
    for key, value in values.items():
        if value is None:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            shown = _fmt_num(value)
        elif isinstance(value, str):
            shown = value
        else:
            shown = str(value)
        parts.append(f"{key}={shown}")
        if len(parts) >= limit:
            break
    return parts


def _missing_market_indicator(indicator_id, note):
    meta = MARKET_META.get(indicator_id, {"id": indicator_id, "category": None, "name": indicator_id})
    category = meta.get("category")
    tone_class, tone_label = _tone(None, "missing")
    return {
        "id": meta["id"],
        "name": meta.get("name") or indicator_id,
        "category": category,
        "category_label": MARKET_CATEGORY_LABELS.get(category, category),
        "score": None,
        "percentile": None,
        "raw_value": None,
        "raw_values": {},
        "display_value": "—",
        "note": note,
        "reason": note,
        "interpretation": None,
        "polarity": "positive",
        "tone_class": tone_class,
        "tone_label": tone_label,
        "status": "missing",
        "coverage": None,
    }


def adapt_market_indicator(ind):
    ind = ind if isinstance(ind, dict) else {}
    indicator_id = str(ind.get("id") or "")
    meta = MARKET_META.get(indicator_id, {})
    category = ind.get("category") or meta.get("category")
    # Only the real rolling percentile becomes a score.  p_scoring (the legacy
    # display fallback) is deliberately NOT used here.
    percentile = _round(ind.get("percentile"), 4)
    status = str(ind.get("status") or ("scored" if percentile is not None else "missing"))
    score = _round(percentile, 2) if percentile is not None else None
    raw_value = ind.get("raw_value")
    raw_values = ind.get("raw_values") if isinstance(ind.get("raw_values"), dict) else {}
    parts = _display_pairs(raw_values)
    if not parts and raw_value is not None:
        parts = [_fmt_num(raw_value) if _num(raw_value) is not None else str(raw_value)]
    if parts:
        display = " · ".join(parts)
    elif status == "missing":
        display = "缺失"
    else:
        display = "—"
    tone_class, tone_label = _tone(score, status)
    note = ind.get("note") or ind.get("reason") or ind.get("interpretation") or ""
    return {
        "id": indicator_id,
        "name": ind.get("name") or meta.get("name") or indicator_id,
        "category": category,
        "category_label": MARKET_CATEGORY_LABELS.get(category, category),
        "score": score,
        "percentile": percentile,
        "raw_value": _json_safe(raw_value),
        "raw_values": _json_safe(raw_values),
        "display_value": display,
        "note": note,
        "reason": ind.get("reason"),
        "interpretation": ind.get("interpretation"),
        "polarity": "positive",
        "tone_class": tone_class,
        "tone_label": tone_label,
        "status": status,
        "coverage": _json_safe(ind.get("coverage")),
        "sub_percentiles": _json_safe(ind.get("sub_percentiles") or {}),
        "percentile_keys": _json_safe(ind.get("percentile_keys") or []),
    }


def _empty_market(reason, generated_at):
    indicators = [_missing_market_indicator(mid, reason) for mid in MARKET_IDS]
    return {
        "scores": {"T": None, "H": None, "F": None, "V": None, "R": None},
        "scores_reliable": False,
        "state": {
            "quadrant": "unavailable",
            "title": "市场聚合未运行",
            "tone": "neutral",
            "stance": reason,
        },
        "risk_gate": {
            "permission": "仅观察",
            "reasons": [reason],
            "prototype": True,
            "gate_thresholds": {},
            "scores_reliable": False,
        },
        "conclusions": [reason, "市场层缺失时不会伪造五维评分；请补齐 core_market 后重跑。"],
        "indicators": indicators,
        "history": [],
        "alerts": [{
            "id": "market-not-run", "level": "warn", "title": "市场层未运行",
            "detail": reason, "time": generated_at,
        }],
        "news_cutoff": None,
        "data_status": {
            "trade_date": None,
            "fetched_at": generated_at,
            "mode": "unavailable",
            "coverage": "0 / 26 项指标（市场层未运行）",
            "limitations": [reason],
        },
        "coverage": {
            "history_days": None,
            "history_days_target": None,
            "warmup_days": None,
            "warmup_complete": False,
            "full_history_target_met": False,
            "scores_reliable": False,
            "coverage_status": "unavailable",
            "low_coverage": True,
            "legacy_p": {"total": None, "available": 0, "coverage": 0.0},
            "extended_p": {"total": None, "available": 0},
            "indicators": {"total": 26, "scored": 0, "partial": 0, "missing": 26,
                           "scored_ids": [], "missing_ids": list(MARKET_IDS)},
        },
        "limitations": [reason],
        "layer_status": {"status": "skipped", "reason": reason},
    }


def adapt_market(market_result, generated_at, news_cutoff=None, layer_status=None):
    """Adapt market_aggregation output to the frontend market schema."""
    if not isinstance(market_result, dict):
        out = _empty_market(
            (layer_status or {}).get("reason") or "市场聚合结果不可用。", generated_at
        )
        out["layer_status"] = layer_status or {"status": "skipped", "reason": out["state"]["stance"]}
        return out

    scores_raw = market_result.get("scores") or {}
    scores = {key: _round(scores_raw.get(key), 2) for key in ("T", "H", "F", "V", "R")}
    state = market_result.get("state") if isinstance(market_result.get("state"), dict) else {}
    risk_gate = market_result.get("risk_gate") if isinstance(market_result.get("risk_gate"), dict) else {}
    coverage = market_result.get("coverage") if isinstance(market_result.get("coverage"), dict) else {}
    meta = market_result.get("meta") if isinstance(market_result.get("meta"), dict) else {}
    scores_reliable = bool(market_result.get("scores_reliable"))

    raw_indicators = market_result.get("indicators") or []
    by_id = {}
    for ind in raw_indicators:
        if isinstance(ind, dict) and ind.get("id"):
            by_id[str(ind["id"])] = adapt_market_indicator(ind)
    indicators = [
        by_id.get(mid) or _missing_market_indicator(mid, "market_aggregation 未输出该指标。")
        for mid in MARKET_IDS
    ]
    scored_ids = [ind["id"] for ind in indicators if ind.get("status") == "scored"]
    partial_ids = [ind["id"] for ind in indicators if ind.get("status") == "partial"]
    missing_ids = [ind["id"] for ind in indicators if ind.get("status") not in ("scored", "partial")]
    coverage_total = len(indicators)
    coverage_available = len(scored_ids)

    limitations = list(meta.get("limitations") or [])
    data_status = {
        "trade_date": _iso_date(market_result.get("as_of")),
        "fetched_at": generated_at,
        "mode": "unified-live" if scores_reliable else "unified-live-low-coverage",
        "coverage": (
            f"{coverage_available} / {coverage_total} 项指标具有真实滚动分位"
            f"（scored={len(scored_ids)}, partial={len(partial_ids)}, missing={len(missing_ids)}）；"
            f"scores_reliable={'true' if scores_reliable else 'false'}"
        ),
        "limitations": limitations,
    }

    conclusions = [
        f"市场状态：{state.get('title') or '—'}"
        + (f"（{state.get('quadrant')}）" if state.get("quadrant") else "") + "。",
    ]
    if scores_reliable:
        conclusions.append(
            "五维评分 T={T} / H={H} / F={F} / V={V} / R={R}；"
            "26 项指标中 {n} 项具有真实滚动分位。".format(
                n=coverage_available, **{k: (scores.get(k) if scores.get(k) is not None else "N/A") for k in ("T", "H", "F", "V", "R")}
            )
        )
    else:
        conclusions.append(
            "分位覆盖不足（scores_reliable=false）：T/H/F/R 为 legacy 展示层的中性回退，"
            "不能当作可靠市场评分；26 项指标中仅 {n} 项具有真实滚动分位。".format(n=coverage_available)
        )
    reasons = risk_gate.get("reasons") or []
    conclusions.append(
        f"风险闸门（原型，未回测校准）给出「{risk_gate.get('permission') or '—'}」"
        + ("：" + "；".join(str(x) for x in reasons) if reasons else "。")
        + " 市场层只决定准入标签，不向个股综合分重复加分。"
    )

    alerts = []
    if not scores_reliable:
        alerts.append({
            "id": "market-coverage",
            "level": "warn",
            "title": "市场分位覆盖不足（scores_reliable=false）",
            "detail": (
                f"仅 {coverage_available}/{coverage_total} 项指标具有真实滚动分位；"
                "T/H/F/R 含 legacy 中性回退，不可作为可靠市场评分。"
            ),
            "time": generated_at,
        })
    permission = risk_gate.get("permission")
    if permission and permission != "可执行":
        alerts.append({
            "id": "risk-gate",
            "level": "warn",
            "title": f"风险闸门：{permission}",
            "detail": "；".join(str(x) for x in reasons) or "未提供闸门原因。",
            "time": generated_at,
        })

    history = []
    for row in market_result.get("history") or []:
        if not isinstance(row, dict):
            continue
        history.append({
            "date": row.get("date"),
            "T": _round(row.get("T"), 2),
            "H": _round(row.get("H"), 2),
            "F": _round(row.get("F"), 2),
            "V": _round(row.get("V"), 2),
            "R": _round(row.get("R"), 2),
        })

    risk_gate_out = dict(risk_gate)
    risk_gate_out.setdefault("scores_reliable", scores_reliable)

    legacy_p = coverage.get("legacy_p") if isinstance(coverage.get("legacy_p"), dict) else {}
    extended_p = coverage.get("extended_p") if isinstance(coverage.get("extended_p"), dict) else {}
    coverage_out = {
        "history_days": coverage.get("history_days"),
        "history_days_target": coverage.get("history_days_target"),
        "warmup_days": coverage.get("warmup_days"),
        "warmup_complete": coverage.get("warmup_complete"),
        "full_history_target_met": coverage.get("full_history_target_met"),
        "scores_reliable": scores_reliable,
        "coverage_status": coverage.get("coverage_status"),
        "low_coverage": coverage.get("low_coverage"),
        "legacy_p": {
            "total": legacy_p.get("total"),
            "available": legacy_p.get("available"),
            "coverage": legacy_p.get("coverage"),
        },
        "extended_p": {
            "total": extended_p.get("total"),
            "available": extended_p.get("available"),
        },
        "indicators": coverage.get("indicators") or {
            "total": coverage_total,
            "scored": len(scored_ids),
            "partial": len(partial_ids),
            "missing": len(missing_ids),
            "scored_ids": scored_ids,
            "missing_ids": missing_ids,
        },
    }

    out = {
        "scores": scores,
        "scores_reliable": scores_reliable,
        "scores_note": (
            "T/H/F/V/R 由 market_scoring.compute_scores(p_scoring) 计算；"
            "p_scoring 缺失分位回退 50，scores_reliable=false 时不可当作可靠评分。"
        ) if not scores_reliable else "T/H/F/V/R 由 market_scoring.compute_scores(p_scoring) 计算。",
        "state": state,
        "risk_gate": risk_gate_out,
        "conclusions": conclusions,
        "indicators": indicators,
        "history": history,
        "alerts": alerts,
        "news_cutoff": news_cutoff,
        "data_status": data_status,
        "coverage": coverage_out,
        "limitations": limitations,
        "as_of": market_result.get("as_of"),
        "scores_source": market_result.get("scores_source"),
        "layer_status": layer_status or {"status": "ok", "reason": None},
    }
    return out


# ---------------------------------------------------------------------------
# Industry adapter
# ---------------------------------------------------------------------------


def _adapt_industry_indicator(ind):
    ind = ind if isinstance(ind, dict) else {}
    status = str(ind.get("status") or "missing")
    score = _first_num(ind.get("score_0_100"), ind.get("score"))
    if status not in STOCK_SCORE_STATUSES:
        score = None
    score = _round(score, 4) if score is not None else None
    percentile = _first_num(ind.get("pct"), ind.get("percentile"))
    tone_class = ind.get("tone_class")
    tone_label = ind.get("tone_label")
    if not tone_class or not tone_label:
        tone_class, tone_label = _tone(score, status)
    return {
        "id": ind.get("id"),
        "name": ind.get("name") or ind.get("id"),
        "group": ind.get("group"),
        "group_label": ind.get("group_label"),
        "status": status,
        "score": score,
        "score_0_100": score,
        "percentile": _round(percentile, 4) if percentile is not None else None,
        "raw_value": _json_safe(ind.get("raw_value")),
        "raw_values": _json_safe(ind.get("raw_values") or {}),
        "display_value": ind.get("display_value"),
        "note": ind.get("note") or "",
        "signal": ind.get("signal"),
        "polarity": ind.get("polarity") or ("reverse" if "反向" in str(ind.get("note") or "") else "positive"),
        "tone_class": tone_class,
        "tone_label": tone_label,
        "applicable": ind.get("applicable"),
        "score_basis": ind.get("score_basis"),
        "missing_inputs": _json_safe(ind.get("missing_inputs") or []),
        "subitems": _json_safe(ind.get("subitems") or []),
        "evidence": _json_safe(ind.get("evidence") or []),
    }


def _indicators_43(basket):
    raw = basket.get("indicators") if isinstance(basket, dict) else None
    if not isinstance(raw, list):
        return []
    return [_adapt_industry_indicator(ind) for ind in raw if isinstance(ind, dict)]


def _adapt_legacy_direction(legacy, basket, selected_ids):
    legacy = legacy if isinstance(legacy, dict) else {}
    basket = basket if isinstance(basket, dict) else {}
    did = str(legacy.get("id") or basket.get("id") or "")
    components = legacy.get("components") if isinstance(legacy.get("components"), dict) else {}
    admission = {
        "sentiment": _round(_first_num(components.get("emotion")) * 100 if _num(components.get("emotion")) is not None else None, 4),
        "flow": _round(_first_num(components.get("funds")) * 100 if _num(components.get("funds")) is not None else None, 4),
        "concentration": _round(_first_num(components.get("concentration")) * 100 if _num(components.get("concentration")) is not None else None, 4),
        "risk_safety": _round(_first_num(components.get("risk")) * 100 if _num(components.get("risk")) is not None else None, 4),
    }
    # Prefer the layer's admission (already 0-100) when it is available and the
    # legacy component is missing.
    layer_adm = basket.get("admission") if isinstance(basket.get("admission"), dict) else {}
    for key in admission:
        if admission[key] is None and _num(layer_adm.get(key)) is not None:
            admission[key] = _round(layer_adm.get(key), 4)
    S = legacy.get("S") if isinstance(legacy.get("S"), dict) else {}
    structure = {
        "SR": _round(S.get("R"), 4),
        "SB": _round(S.get("B"), 4),
        "SA": _round(S.get("A"), 4),
        "SL": _round(S.get("L"), 4),
        "SP": _round(S.get("P"), 4),
    }
    dir_score = _first_num(legacy.get("DirScore100"), legacy.get("dir_score"))
    if dir_score is None and _num(legacy.get("DirScore")) is not None:
        dir_score = _num(legacy.get("DirScore")) * 100.0
    if dir_score is None and _num(basket.get("DirScore100")) is not None:
        dir_score = _num(basket.get("DirScore100"))
    selected = did in selected_ids
    exclusion_reason = None
    if not selected:
        exclusion_reason = "directions 覆盖文件未将该方向列入 selected（本地验证）；非当前统一行业层结论。"
    return {
        "id": did,
        "name": legacy.get("name") or basket.get("name") or did,
        "full_name": legacy.get("fullName") or legacy.get("full_name") or basket.get("full_name") or legacy.get("name"),
        "type": legacy.get("typeLabel") or legacy.get("type_label") or basket.get("type_label") or legacy.get("type"),
        "type_code": legacy.get("type") or basket.get("type"),
        "type_label": legacy.get("typeLabel") or legacy.get("type_label") or basket.get("type_label"),
        "rank": legacy.get("rank") if legacy.get("rank") is not None else (basket.get("rank") if selected else None),
        "selected": selected,
        "exclusion_reason": exclusion_reason,
        "state": legacy.get("state") or basket.get("state"),
        "hot_state": legacy.get("state") or basket.get("state"),
        "dir_score": _round(dir_score, 4),
        "admission": admission,
        "sentiment": admission["sentiment"],
        "flow": admission["flow"],
        "concentration": admission["concentration"],
        "risk_safety": admission["risk_safety"],
        "hot": _first_num(legacy.get("Hot"), basket.get("Hot")),
        "heat": _first_num(legacy.get("Hot"), basket.get("Hot")),
        "breadth": None,
        "fundamental": None,
        "structure": structure,
        "c": _first_num(legacy.get("C"), basket.get("C")),
        "member_count": _first_num(legacy.get("memberCount"), basket.get("member_count")),
        "effective_members": _first_num(legacy.get("nEff"), basket.get("effective_members")),
        "primary_cluster": basket.get("primary_cluster") or legacy.get("primary_cluster"),
        "cluster_members": None,
        "summary": (
            "旧 stock-radar directions.json 覆盖快照（仅本地验证，非生产方向选择）。"
            f" 状态：{legacy.get('state') or basket.get('state') or '—'}。"
        ),
        "indicators": _indicators_43(basket),
        "members": [],
        "role_distribution": {},
        "peers": [],
        "overlap_audit": [],
        "coverage": _json_safe(basket.get("coverage")),
        "reliable": basket.get("reliable") if basket else False,
        "history_reliable": basket.get("history_reliable") if basket else False,
        "source": "directions_override",
        "metadata_source": "directions_override",
        "indicators_source": "industry_layer" if basket else "missing",
    }


def _adapt_layer_direction(full, selected_ids, rank_by_id, audit_by_id):
    full = full if isinstance(full, dict) else {}
    did = str(full.get("id") or "")
    admission = full.get("admission") if isinstance(full.get("admission"), dict) else {}
    structure = full.get("structure") if isinstance(full.get("structure"), dict) else {}
    selected = did in selected_ids
    audit = audit_by_id.get(did) if isinstance(audit_by_id, dict) else None
    exclusion_reasons = full.get("exclusion_reasons")
    exclusion_reason = full.get("exclusion_reason")
    if not exclusion_reason and isinstance(exclusion_reasons, list) and exclusion_reasons:
        exclusion_reason = "; ".join(str(x) for x in exclusion_reasons)
    if not exclusion_reason and isinstance(audit, dict):
        audit_reasons = audit.get("exclusion_reasons")
        if isinstance(audit_reasons, list) and audit_reasons:
            exclusion_reason = "; ".join(str(x) for x in audit_reasons)
        elif audit.get("exclusion_reason"):
            exclusion_reason = str(audit["exclusion_reason"])
    if selected:
        exclusion_reason = None
    dir_score = _first_num(full.get("DirScore100"), full.get("dir_score"))
    return {
        "id": did,
        "name": full.get("name") or did,
        "full_name": full.get("full_name") or full.get("fullName") or full.get("name"),
        "type": full.get("type_label") or full.get("typeLabel") or full.get("type"),
        "type_code": full.get("type"),
        "type_label": full.get("type_label") or full.get("typeLabel"),
        "group_label": full.get("group_label") or full.get("groupLabel"),
        "rank": rank_by_id.get(did) if rank_by_id else full.get("rank"),
        "selected": selected,
        "exclusion_reason": exclusion_reason,
        "state": full.get("state"),
        "hot_state": full.get("state"),
        "dir_score": _round(dir_score, 4),
        "admission": {
            "sentiment": _round(admission.get("sentiment"), 4),
            "flow": _round(admission.get("flow"), 4),
            "concentration": _round(admission.get("concentration"), 4),
            "risk_safety": _round(admission.get("risk_safety"), 4),
        },
        "sentiment": _round(admission.get("sentiment"), 4),
        "flow": _round(admission.get("flow"), 4),
        "concentration": _round(admission.get("concentration"), 4),
        "risk_safety": _round(admission.get("risk_safety"), 4),
        "hot": _round(_first_num(full.get("Hot"), full.get("hot")), 4),
        "heat": _round(_first_num(full.get("heat"), full.get("Hot")), 4),
        "breadth": None,
        "fundamental": None,
        "structure": {
            "SR": _round(structure.get("SR"), 4),
            "SB": _round(structure.get("SB"), 4),
            "SA": _round(structure.get("SA"), 4),
            "SL": _round(structure.get("SL"), 4),
            "SP": _round(structure.get("SP"), 4),
        },
        "c": _round(_first_num(full.get("C"), full.get("c")), 4),
        "member_count": full.get("member_count"),
        "effective_members": _first_num(full.get("effective_members"), full.get("n_eff")),
        "primary_cluster": full.get("primary_cluster"),
        "cluster_members": None,
        "summary": (
            f"{full.get('type_label') or full.get('type') or '方向'}；"
            "行业层 V1.1 核心43项；方向准入 V0.2.1（原型，未回测校准）。"
            f" 状态：{full.get('state') or '—'}。"
        ),
        "indicators": _indicators_43(full),
        "members": [],
        "role_distribution": {},
        "peers": [],
        "overlap_audit": [],
        "coverage": _json_safe(full.get("coverage")),
        "reliable": bool(full.get("reliable")),
        "history_reliable": bool(full.get("history_reliable")),
        "source": "industry_layer",
    }


def _adapt_overlap_audit(entries, selected_ids, threshold, source, name_map=None):
    entries = entries if isinstance(entries, list) else []
    name_to_id = dict(name_map or {})
    for entry in entries:
        if isinstance(entry, dict) and entry.get("name") and entry.get("id"):
            name_to_id.setdefault(str(entry["name"]), str(entry["id"]))
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ov = _num(entry.get("max_overlap"))
        other_name = entry.get("overlap_with")
        if ov is None or (ov <= 0 and not other_name):
            continue
        other_id = name_to_id.get(str(other_name), other_name)
        selected = bool(entry.get("selected")) or str(entry.get("id")) in selected_ids
        kept = dropped = None
        if not selected and ov >= float(threshold or 0.5):
            kept, dropped = other_id, entry.get("id")
        out.append({
            "a": entry.get("id"),
            "a_name": entry.get("name"),
            "b": other_id,
            "b_name": other_name,
            "overlap": _round(ov, 6),
            "threshold": float(threshold) if threshold is not None else 0.5,
            "kept": kept,
            "dropped": dropped,
            "selected": selected,
            "note": (
                "directions 覆盖文件的重叠审计（仅本地验证，非统一行业层审计）。"
                if source == "override"
                else "industry_layer 重叠审计：重叠系数 ≥ 阈值时去重，保留分数更高者。"
            ),
        })
    return out


def adapt_industry(industry_result, generated_at, override=None, override_meta=None):
    """Adapt industry_layer output (or an explicit directions override) to the frontend schema."""
    layer_summary = industry_result.get("summary") if isinstance(industry_result, dict) else None
    layer_quality = industry_result.get("quality") if isinstance(industry_result, dict) else None
    layer_summary = layer_summary if isinstance(layer_summary, dict) else {}
    layer_quality = layer_quality if isinstance(layer_quality, dict) else {}
    baskets = industry_result.get("baskets") if isinstance(industry_result, dict) else None
    basket_by_id = {str(b.get("id")): b for b in (baskets or []) if isinstance(b, dict) and b.get("id")}
    audit_raw = industry_result.get("overlap_audit") if isinstance(industry_result, dict) else None
    threshold = (industry_result.get("selection") or {}).get("overlap_threshold") if isinstance(industry_result, dict) else None

    selected_ids = []
    candidates = []
    audit_out = []
    source = "none"
    direction_members = {}
    selection_as_of = None
    membership_as_of = None
    layer_selected_count = 0
    layer_eligible_count = 0

    if isinstance(industry_result, dict):
        layer_selected_count = len([x for x in (industry_result.get("selected") or []) if isinstance(x, dict)])
        layer_eligible_count = int(industry_result.get("eligible_count") or len(industry_result.get("candidates") or []))
        membership_as_of = industry_result.get("membership_as_of") or industry_result.get("asOf")
        direction_members = industry_result.get("direction_members") or industry_result.get("directionMembers") or {}

    if override is not None:
        source = "directions_override"
        # The industry section mirrors the same fixed directions used for the
        # stock layer.  Metadata comes from the override file; indicators are
        # still the real industry_layer 43 items when the basket exists.
        selected_raw = override.get("selected") if isinstance(override, dict) else override
        selected_raw = selected_raw if isinstance(selected_raw, list) else []
        for item in selected_raw:
            did = str(item.get("id")) if isinstance(item, dict) else str(item)
            if did and did not in selected_ids and len(selected_ids) < 5:
                selected_ids.append(did)
        selected_set = set(selected_ids)
        legacy_list = override.get("candidates") if isinstance(override, dict) else None
        legacy_list = legacy_list if isinstance(legacy_list, list) else []
        legacy_by_id = {str(x.get("id")): x for x in legacy_list if isinstance(x, dict) and x.get("id")}
        if isinstance(override, dict):
            for item in override.get("selected") or []:
                if isinstance(item, dict) and item.get("id"):
                    legacy_by_id.setdefault(str(item["id"]), item)
        order = [str(x.get("id")) for x in legacy_list if isinstance(x, dict) and x.get("id")]
        for did in selected_ids:
            if did not in order:
                order.append(did)
        for did in order:
            legacy = legacy_by_id.get(did)
            if not isinstance(legacy, dict):
                continue
            basket = basket_by_id.get(did)
            candidates.append(_adapt_legacy_direction(legacy, basket or {}, selected_set))
        audit_out = _adapt_overlap_audit(
            override.get("overlapAudit") if isinstance(override, dict) else None,
            selected_set, 0.5, "override",
        )
        # Keep only the explicitly selected members mapping.  build_dashboard_payload
        # will fill member objects after stock_layer roles are known.
        if isinstance(override, dict):
            raw_members = override.get("directionMembers") or override.get("direction_members") or {}
            direction_members = {
                did: list(raw_members.get(did) or []) for did in selected_ids
                if isinstance(raw_members, dict)
            }
            selection_as_of = override.get("asOf") or _iso_date(membership_as_of)
        else:
            selection_as_of = _iso_date(membership_as_of)
        if not membership_as_of:
            membership_as_of = selection_as_of
    elif isinstance(industry_result, dict):
        source = "industry_layer"
        selected = [x for x in (industry_result.get("selected") or []) if isinstance(x, dict) and x.get("id")]
        selected_ids = [str(x["id"]) for x in selected]
        rank_by_id = {str(x["id"]): x.get("rank") for x in selected}
        audit_by_id = {
            str(a.get("id")): a for a in (audit_raw or []) if isinstance(a, dict) and a.get("id")
        }
        for cand in industry_result.get("candidates") or []:
            if not isinstance(cand, dict) or not cand.get("id"):
                continue
            cid = str(cand["id"])
            full = basket_by_id.get(cid) or cand
            candidates.append(_adapt_layer_direction(full, set(selected_ids), rank_by_id, audit_by_id))
        audit_out = _adapt_overlap_audit(
            audit_raw, set(selected_ids), threshold if threshold is not None else 0.5, "industry"
        )
        selection_as_of = industry_result.get("as_of") or industry_result.get("asOf")
    else:
        source = "none"

    # Resolve overlap_with names to direction ids using everything we know
    # (baskets/candidates/override), not only the audit list itself.
    known_names = {}
    if isinstance(industry_result, dict):
        for basket in industry_result.get("baskets") or []:
            if isinstance(basket, dict) and basket.get("name") and basket.get("id"):
                known_names.setdefault(str(basket["name"]), str(basket["id"]))
        for cand in industry_result.get("candidates") or []:
            if isinstance(cand, dict) and cand.get("name") and cand.get("id"):
                known_names.setdefault(str(cand["name"]), str(cand["id"]))
    if isinstance(override, dict):
        for item in (override.get("candidates") or []) + (override.get("selected") or []):
            if isinstance(item, dict) and item.get("id"):
                known_names.setdefault(
                    str(item.get("fullName") or item.get("name") or item["id"]), str(item["id"])
                )
                if item.get("name"):
                    known_names.setdefault(str(item["name"]), str(item["id"]))
    for idx, entry in enumerate(audit_out):
        # A direction id found by display name is valid; fall back to the raw
        # overlap_with value when the other direction is not in this snapshot.
        other = entry.get("b_name")
        if other is not None and other in known_names:
            entry["b"] = known_names[other]
        if entry.get("b") in known_names:
            entry["b"] = known_names[entry["b"]]
        if entry.get("kept") in known_names:
            entry["kept"] = known_names[entry["kept"]]
        if entry.get("dropped") in known_names:
            entry["dropped"] = known_names[entry["dropped"]]

    # attach per-direction overlap audit entries
    for cand in candidates:
        cid = cand.get("id")
        cand["overlap_audit"] = [
            a for a in audit_out if a.get("a") == cid or a.get("b") == cid
        ]

    layer_limitations = list(layer_quality.get("limitations") or []) if isinstance(layer_quality, dict) else []
    history_days = layer_quality.get("history_days")
    history_sufficient = layer_quality.get("history_sufficient")
    required_days = layer_quality.get("required_history_days")
    selected_count = len(selected_ids)
    # ``eligible_count`` always reports what the industry layer itself produced.
    # For an explicit override the section can contain more (legacy) directions;
    # the snapshot's own candidate count is reported separately below.
    eligible_count = layer_eligible_count if isinstance(industry_result, dict) else len(candidates)

    if source == "directions_override":
        selection_note = (
            "当日方向来自 --directions-json 覆盖（本地验证）；行业层仍已计算，但"
            "生产方向选择必须使用 industry_layer 选出的最多 5 个方向，本覆盖不得作为生产结果。"
        )
        conclusions = [
            "方向选择来自 --directions-json 覆盖（仅本地验证），不是统一行业层的生产选择。",
            (
                f"覆盖锁定 {selected_count} 个方向；industry_layer 本次合格候选 {layer_eligible_count} 个、"
                f"选中 {layer_selected_count} 个（历史 {history_days if history_days is not None else '—'} 日，"
                f"完整所需 {required_days if required_days is not None else '—'} 日）。"
            ),
            "方向固定；前端只调整个股层权重/阈值/筛选，不重新选方向。",
        ]
    elif source == "industry_layer":
        selection_note = industry_result.get("selection_note") if isinstance(industry_result, dict) else (
            "当日方向由批处理锁定，前端只调整个股评分；本层最多5个方向，不补位。"
        )
        conclusions = [
            f"锁定 {selected_count} 个方向（最多 5 个，不补位）；合格方向候选 {layer_eligible_count} 个。",
            (
                f"行业层历史 {history_days if history_days is not None else '—'} 个交易日"
                f"（完整所需 {required_days if required_days is not None else '—'} 日），"
                f"history_sufficient={history_sufficient}；43 项缺失情况见质量清单。"
            ),
            "方向由行业层批处理锁定；前端只读，不随个股参数变化。",
        ]
        if not selected_count:
            conclusions.insert(
                1,
                "行业层本次未选出合格方向：不以旧方向或全市场候选静默补位，stock_layer 将被跳过。",
            )
    else:
        selection_note = (
            "行业层未运行或不可用；没有可用的固定方向。不会静默回退到旧 directions 或全市场候选。"
        )
        conclusions = [
            "行业层未运行/不可用，未产生方向。",
            "没有固定方向时 stock_layer 不会以全市场候选代替；请补齐 membership 与 core_market 后重跑。",
        ]

    limitations = list(layer_limitations)
    if source == "directions_override":
        limitations.insert(
            0,
            "行业方向使用 directions override（仅本地验证）；industry_layer 的 selected/方向准入结果未被用于生产选择。",
        )
        missing_baskets = [
            str(c.get("id")) for c in candidates if not (c.get("indicators") or [])
        ]
        if missing_baskets:
            limitations.insert(
                0,
                "directions override 中的以下方向在 industry_layer 当前快照中没有对应篮子，"
                "43 项指标为空（不伪造）：" + ", ".join(missing_baskets) + "。",
            )
    elif source == "none":
        limitations.insert(0, "industry_layer 结果不可用；行业方向为空。")

    out = {
        "selection_note": selection_note,
        "selection_as_of": _iso_date(selection_as_of),
        "locked_at": generated_at,
        "max_selected": 5,
        "eligible_count": int(eligible_count or 0),
        "candidate_count": len(candidates),
        "selected": selected_ids,
        "candidates": candidates,
        "conclusions": conclusions,
        "overlap_audit": audit_out,
        "membership_as_of": _iso_date(membership_as_of) if membership_as_of else None,
        "selection_source": source,
        "direction_members": _json_safe(direction_members),
        "layer_summary": _json_safe(layer_summary),
        "layer_quality": {
            "history_days": history_days,
            "required_history_days": required_days,
            "history_sufficient": history_sufficient,
            "reliable_basket_count": layer_quality.get("reliable_basket_count")
            if layer_quality.get("reliable_basket_count") is not None
            else layer_summary.get("reliable_basket_count"),
            "basket_count": layer_summary.get("basket_count"),
            "eligible_count": layer_eligible_count,
            "selected_count": layer_selected_count,
            "limitations": layer_limitations,
        },
        "limitations": limitations,
        "override": _json_safe(override_meta) if override_meta else None,
    }
    return out


# ---------------------------------------------------------------------------
# Stock adapter
# ---------------------------------------------------------------------------


def _stock_group(indicator_id, ind):
    group = ind.get("score_group")
    if group in GROUP_ORDER:
        return group, GROUP_LABELS[group]
    category = str(ind.get("category") or "")
    if "方向归属" in category:
        return "public", "公开信息初筛"
    if "事件" in category:
        return "event", "事件新闻参考"
    if indicator_id in ("E4", "E5"):
        return "gate", "硬门槛"
    return "other", category or "其他"


def _missing_stock_indicator(indicator_id, note):
    meta = stock_layer_mod.INDICATOR_CATALOG.get(indicator_id, {})
    group, group_label = _stock_group(indicator_id, meta)
    tone_class, tone_label = _tone(None, "missing")
    return {
        "id": indicator_id,
        "name": meta.get("name") or indicator_id,
        "group": group,
        "group_label": group_label,
        "category": meta.get("category"),
        "status": "missing",
        "raw_value": None,
        "display_value": "—",
        "score_0_100": None,
        "coverage": None,
        "note": note,
        "tone_class": tone_class,
        "tone_label": tone_label,
        "subitems": [],
        "evidence": [],
        "source": "",
    }


def adapt_stock_indicator(indicator_id, ind):
    ind = ind if isinstance(ind, dict) else {}
    meta = stock_layer_mod.INDICATOR_CATALOG.get(indicator_id, {})
    status = str(ind.get("status") or "missing")
    if status not in STOCK_ALLOWED_STATUSES:
        status = "missing"
    score = _first_num(ind.get("score_0_100"))
    if status not in STOCK_SCORE_STATUSES:
        score = None
    score = _round(score, 4) if score is not None else None
    group, group_label = _stock_group(indicator_id, ind)
    tone_class, tone_label = _tone(score, status)
    note = ind.get("note") or meta.get("definition") or ""
    return {
        "id": indicator_id,
        "name": ind.get("name") or meta.get("name") or indicator_id,
        "group": group,
        "group_label": group_label,
        "category": ind.get("category") or meta.get("category"),
        "status": status,
        "raw_value": _json_safe(ind.get("raw_value")),
        "display_value": ind.get("display_value") if ind.get("display_value") is not None else "—",
        "score_0_100": score,
        "coverage": _json_safe(ind.get("coverage")),
        "note": note,
        "tone_class": tone_class,
        "tone_label": tone_label,
        "subitems": _json_safe(ind.get("subitems") or []),
        "evidence": _json_safe(ind.get("evidence") or []),
        "source": ind.get("source") or "",
    }


def _adapt_hard_gates(hard_gates):
    hg = dict(hard_gates or {})
    e4_pass = bool(hg.get("e4_pass"))
    e5_pass = bool(hg.get("e5_pass"))
    e4_reasons = [str(x) for x in (hg.get("e4_reasons") or [])]
    e5_reasons = [str(x) for x in (hg.get("e5_reasons") or [])]
    reasons = [f"E4：{x}" for x in e4_reasons] + [f"E5：{x}" for x in e5_reasons]
    out = _json_safe(hg)
    out.update({
        "e4_pass": e4_pass,
        "e5_pass": e5_pass,
        "hard_pass": bool(hg.get("hard_pass")) if "hard_pass" in hg else (e4_pass and e5_pass),
        "pass": e4_pass and e5_pass,
        "e4_reasons": e4_reasons,
        "e5_reasons": e5_reasons,
        "reasons": reasons,
    })
    return out


def _e5_items(hard_gates):
    hg = hard_gates if isinstance(hard_gates, dict) else {}
    items = []
    st = hg.get("st")
    if isinstance(st, bool):
        items.append({"key": "st", "label": "ST / 风险警示", "value": st, "pass": not st})
    audit = hg.get("audit_result")
    if audit is not None:
        items.append({
            "key": "audit_opinion",
            "label": "审计意见",
            "value": str(audit),
            "pass": not bool(hg.get("audit_nonstandard")),
        })
    governance = hg.get("governance_evidence")
    if isinstance(governance, list):
        items.append({
            "key": "governance",
            "label": "近90日治理/监管硬负面公告",
            "value": len(governance),
            "pass": len(governance) == 0,
        })
    news = hg.get("news_hard_events")
    if isinstance(news, (int, float)) and not isinstance(news, bool):
        items.append({
            "key": "news_hard",
            "label": "近7日新闻层负面硬事件",
            "value": int(news),
            "pass": news == 0,
        })
    return items


def _build_price_history(core, asof_compact, codes):
    codes = [str(c) for c in codes]
    out = {c: [] for c in codes}
    if not isinstance(core, dict) or not codes:
        return out
    market_days = core.get("marketDays") if isinstance(core.get("marketDays"), dict) else {}
    days = sorted(str(d) for d in market_days.keys() if not asof_compact or str(d) <= asof_compact)
    days = days[-60:]
    for day in days:
        block = market_days.get(day)
        if not isinstance(block, dict):
            continue
        day_codes = block.get("codes")
        closes = block.get("close")
        if day_codes is None:
            day_codes = []
        if closes is None:
            closes = []
        index = {str(c): i for i, c in enumerate(day_codes)}
        for code in codes:
            i = index.get(code)
            if i is None or i >= len(closes):
                continue
            close = _num(closes[i])
            if close is None:
                continue
            out[code].append({"date": _iso_date(day), "close": round(close, 4)})
    return out


def _build_evidence(ctx, code, name):
    if not isinstance(ctx, dict):
        return []
    evidence = []
    announcements = ctx.get("announcements") if isinstance(ctx.get("announcements"), dict) else {}
    rows = announcements.get(code) or []
    rows = [row for row in rows if isinstance(row, dict)]
    rows.sort(key=lambda row: str(row.get("time") or row.get("date") or ""), reverse=True)
    for row in rows[:8]:
        evidence.append({
            "type": "announcement",
            "title": str(row.get("title") or ""),
            "url": str(row.get("url") or ""),
            "source": str(row.get("source") or "巨潮资讯"),
            "date": _iso_date(row.get("time") or row.get("date")) or "",
            "note": "公告标题（近365天抓取）；仅作参考，不进入综合分。",
        })
    clean_name = str(name or "").replace(" ", "")
    major_news = ctx.get("majorNews") if isinstance(ctx.get("majorNews"), list) else []
    if len(clean_name) >= 3 and major_news:
        matches = []
        for row in major_news:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "")
            if clean_name and clean_name in title.replace(" ", ""):
                matches.append(row)
        matches.sort(key=lambda row: str(row.get("time") or ""), reverse=True)
        for row in matches[:5]:
            evidence.append({
                "type": "news",
                "title": str(row.get("title") or ""),
                "url": str(row.get("url") or ""),
                "source": str(row.get("source") or row.get("src") or "Tushare major_news"),
                "date": _iso_date(row.get("time")) or "",
                "note": "新闻标题匹配公司简称；仅参考，不进入综合分。",
            })
    return evidence


def adapt_stock_candidate(
    rec,
    *,
    direction_names,
    market_permission,
    ctx_meta,
    ctx,
    core,
    asof_compact,
    history_map,
    raw_weights,
):
    rec = rec if isinstance(rec, dict) else {}
    code = str(rec.get("code") or "")
    name = rec.get("name") or code
    hard_gates = _adapt_hard_gates(rec.get("hard_gates"))
    gate_pass = bool(hard_gates.get("e4_pass") and hard_gates.get("e5_pass"))

    raw_indicators = rec.get("indicators") if isinstance(rec.get("indicators"), dict) else {}
    indicators = {}
    for iid in STOCK_KEYS:
        if iid in raw_indicators:
            indicators[iid] = adapt_stock_indicator(iid, raw_indicators[iid])
        else:
            indicators[iid] = _missing_stock_indicator(iid, "stock_layer 未输出该指标；按缺失处理，不补 0。")
    indicators["E5"]["items"] = _e5_items(rec.get("hard_gates"))
    indicators["E4"]["hard_gate"] = {
        "e4_pass": hard_gates.get("e4_pass"),
        "e4_reasons": hard_gates.get("e4_reasons"),
    }

    price = rec.get("price") if isinstance(rec.get("price"), dict) else {}
    price_out = _json_safe(price)
    for key in ("close", "ret_5", "ret_20", "ret_60", "adv_med_20", "adv_yi", "ffmc", "listed_days"):
        price_out.setdefault(key, None)
    price_out["suspended"] = hard_gates.get("suspended") if isinstance(hard_gates.get("suspended"), bool) else None
    price_out["consecutive_limit"] = hard_gates.get("limit_streak") if isinstance(hard_gates.get("limit_streak"), bool) else None
    price_out["st"] = hard_gates.get("st") if isinstance(hard_gates.get("st"), bool) else None
    price_out["audit_opinion"] = hard_gates.get("audit_result")
    price_out["limit_source_present"] = hard_gates.get("limit_source_present")
    price_out["history"] = history_map.get(code, [])

    memberships = [str(x) for x in (rec.get("direction_memberships") or [])]
    names_map = direction_names if isinstance(direction_names, dict) else {}
    direction_names_out = [names_map.get(did, names_map.get(did, did)) for did in memberships]
    scores_raw = rec.get("scores") if isinstance(rec.get("scores"), dict) else {}
    scores = {key: _round(scores_raw.get(key), 4) for key in ("trend", "flow", "sentiment", "fundamental", "risk", "composite")}

    evidence = _build_evidence(ctx, code, name)
    announcements = ((ctx or {}).get("announcements") or {}) if isinstance(ctx, dict) else {}
    announcement_count = len(announcements.get(code) or []) if isinstance(announcements, dict) else 0
    # The stock layer now owns the D1-D5 reference calculation.  Pass its
    # values and explicit coverage through instead of overwriting them with
    # nulls (the old placeholder behaviour before D1-D5 were migrated).
    layer_news = rec.get("news") if isinstance(rec.get("news"), dict) else {}
    layer_news_status = layer_news.get("status")
    news = {
        "D1": layer_news.get("D1"),
        "D2_pos": layer_news.get("D2_pos"),
        "D2_neg": layer_news.get("D2_neg"),
        "D3": layer_news.get("D3"),
        "D4": layer_news.get("D4"),
        "D5": layer_news.get("D5"),
        "covered": layer_news_status == "covered",
        "status": layer_news_status or "missing",
        "coverage": layer_news.get("coverage"),
        "eventCount": layer_news.get("eventCount"),
        "articles": layer_news.get("articles"),
        "latest": layer_news.get("latest"),
        "events": layer_news.get("events") or [],
        "sources": layer_news.get("sources") or {},
        "note": layer_news.get("note") or "D1–D5 为新闻事件参考层；未覆盖不等于中性；A/D 不进综合分。",
        "announcement_count": announcement_count,
        "major_news_status": (ctx_meta or {}).get("majorNewsStatus") if isinstance(ctx_meta, dict) else None,
        "major_news_error": (ctx_meta or {}).get("majorNewsError") if isinstance(ctx_meta, dict) else None,
        "major_news_rows": (ctx_meta or {}).get("majorNewsRows") if isinstance(ctx_meta, dict) else None,
        "evidence_count": len(evidence),
    }

    if gate_pass:
        permission = market_permission or "仅观察"
        if scores.get("composite") is None:
            entry_reasons = ["硬门槛通过，但综合分不可用（可用指标组不足）。"]
        else:
            entry_reasons = [
                f"综合分 {scores.get('composite')}（stock_layer 原型权重；前端将按当前参数重算）。",
                f"方向：{rec.get('primary_direction_name') or rec.get('primary_direction_id') or '—'}。",
            ]
    else:
        permission = "门槛外"
        reason_text = "；".join(hard_gates.get("reasons") or [])
        entry_reasons = [f"硬门槛未通过：{reason_text}" if reason_text else "硬门槛未通过（层未提供原因）。"]

    risk_flags = []
    for iid in ("E1", "E2", "E3"):
        ind = indicators.get(iid) or {}
        if ind.get("status") in STOCK_SCORE_STATUSES and _num(ind.get("score_0_100")) is not None and _num(ind.get("score_0_100")) >= 55:
            risk_flags.append(f"{iid} {ind.get('name')} {ind.get('score_0_100')} 分（风险组减项，越高越不利）。")
    if not risk_flags:
        missing_risk = [iid for iid in ("E1", "E2", "E3") if (indicators.get(iid) or {}).get("status") not in STOCK_SCORE_STATUSES]
        if missing_risk:
            risk_flags.append(
                "风险组缺失/未计分：" + ", ".join(missing_risk) + "；缺失不补 0，不代表低风险。"
            )

    coverage_notes = [
        "覆盖率 = 可用计分项 ÷ 应适用项；缺失不补 0、不当作负面；not_applicable 不计入组内均值也不扣覆盖率。",
    ]
    unavailable = [str(x) for x in (rec.get("unavailable") or [])]
    not_applicable = [str(x) for x in (rec.get("not_applicable") or [])]
    if unavailable:
        coverage_notes.append("缺失指标：" + ", ".join(unavailable) + "（见各指标 note；不补 0）。")
    if not_applicable:
        coverage_notes.append("不适用指标：" + ", ".join(not_applicable) + "（无事件，不扣覆盖率）。")
    coverage_notes.append(
        "A1–A4 为公开信息与角色层，D1–D5 为新闻事件参考层；A/D 均不进入综合分，未覆盖不等于中性。"
    )

    source = rec.get("source") if isinstance(rec.get("source"), dict) else {}
    source_out = _json_safe(source)
    source_out.setdefault("as_of", _iso_date(asof_compact))
    source_out["layer"] = "stock_layer V0.2.1"

    return {
        "code": code,
        "name": name,
        "market": rec.get("market"),
        "industry": rec.get("industry"),
        "is_demo": False,
        "primary_direction_id": rec.get("primary_direction_id"),
        "primary_direction_name": rec.get("primary_direction_name"),
        "direction_memberships": memberships,
        "direction_names": direction_names_out,
        "role": rec.get("role"),
        "role_reason": rec.get("role_reason"),
        "status": rec.get("status"),
        "permission": permission,
        "scores": scores,
        "score": scores.get("composite"),
        "score_valid": bool(rec.get("score_valid")),
        "hard_gates": hard_gates,
        "coverage": _round(rec.get("coverage"), 4),
        "group_coverage": _json_safe(rec.get("group_coverage") or {}),
        "entry_reasons": entry_reasons,
        "risk_flags": risk_flags,
        "risk_notes": [],
        "coverage_notes": coverage_notes,
        "unavailable": unavailable,
        "not_applicable": not_applicable,
        "final_rank": rec.get("final_rank"),
        "is_final_top20": bool(rec.get("is_final_top20")),
        "price": price_out,
        "news": news,
        "indicators": indicators,
        "evidence": evidence,
        "source": source_out,
        "snapshot_group_weights": {
            "note": "快照记录原始组权重；前端按当前可用指标动态重算有效权重。",
            "raw": _json_safe(raw_weights),
        },
    }


def _compact_failed(record):
    return {
        "code": record.get("code"),
        "name": record.get("name"),
        "market": record.get("market"),
        "industry": record.get("industry"),
        "primary_direction_id": record.get("primary_direction_id"),
        "primary_direction_name": record.get("primary_direction_name"),
        "direction_memberships": _json_safe(record.get("direction_memberships") or []),
        "role": record.get("role"),
        "permission": "门槛外",
        "scores": _json_safe(record.get("scores") or {}),
        "hard_gates": {
            "e4_pass": (record.get("hard_gates") or {}).get("e4_pass"),
            "e5_pass": (record.get("hard_gates") or {}).get("e5_pass"),
            "reasons": _json_safe((record.get("hard_gates") or {}).get("reasons") or []),
        },
        "coverage": record.get("coverage"),
        "final_rank": None,
        "is_final_top20": False,
    }


def _build_funnel(industry_out, stock_out, candidate_count, gate_failed_count, universe_count):
    selected_ids = list(industry_out.get("selected") or [])
    dirs = list(industry_out.get("candidates") or [])
    excluded_dirs = [
        {"name": d.get("name") or d.get("id"),
         "reason": d.get("exclusion_reason") or "未入选（未给出原因）"}
        for d in dirs if d.get("id") not in set(selected_ids)
    ]
    failed = stock_out.get("gate_failed") or []
    failed_excluded = [
        {
            "name": f"{x.get('name')}（{x.get('code')}）",
            "reason": "；".join((x.get("hard_gates") or {}).get("reasons") or []) or "硬门槛未通过",
        }
        for x in failed
    ]
    hard_pass = sum(1 for c in stock_out.get("candidates") or [] if (c.get("hard_gates") or {}).get("e4_pass") and (c.get("hard_gates") or {}).get("e5_pass"))
    return [
        {
            "key": "universe",
            "label": "全市场有效样本",
            "count": int(universe_count or 0),
            "definition": "统一 core_market 快照覆盖的股票数（stockInfo）；不是旧站的演示样本。",
            "basis": "core_market.stockInfo",
            "excluded_count": None,
            "excluded": [],
            "note": "市场层只决定准入标签，不改变候选池。",
        },
        {
            "key": "market_allowed",
            "label": "市场状态 / 风控允许范围",
            "count": int(universe_count or 0),
            "definition": "市场层只给最终清单标记可执行/仅观察/回避，不过滤股票池；此阶段不排除股票。",
            "basis": "大盘风险闸门（只读）",
            "excluded_count": 0,
            "excluded": [],
            "note": "市场层不向个股综合分重复加分。",
        },
        {
            "key": "qualified_directions",
            "label": "合格方向候选",
            "count": len(dirs),
            "definition": "行业层合格方向候选；前端会按 industry.candidates 重新计数。",
            "basis": "行业层（只读）",
            "excluded_count": len(excluded_dirs),
            "excluded": excluded_dirs,
            "note": "来源：" + str(industry_out.get("selection_source") or "none"),
        },
        {
            "key": "locked_directions",
            "label": "锁定方向（最多 5）",
            "count": len(selected_ids),
            "definition": "当日固定方向；最多 5 个，合格不足不补位。",
            "basis": "行业层 / 显式覆盖（只读）",
            "excluded_count": len(excluded_dirs),
            "excluded": excluded_dirs,
            "note": "来源：" + str(industry_out.get("selection_source") or "none"),
        },
        {
            "key": "direction_candidates",
            "label": "方向内完整候选（去重）",
            "count": int(candidate_count or 0),
            "definition": "固定方向内全部候选，按代码去重；双方向股票保留成员关系但只出现一次。",
            "basis": "stock_layer 候选池（只读）",
            "excluded_count": 0,
            "excluded": [],
            "note": "候选数来自 stock_layer 输出。",
        },
        {
            "key": "gates_passed",
            "label": "E4 / E5 通过",
            "count": int(hard_pass),
            "definition": "E4（流动性/规模/上市交易日/停牌/连续封板）与 E5（ST/审计/治理硬负面）均通过的候选。",
            "basis": "硬门槛（E4 阈值可调 / E5 固定）",
            "excluded_count": int(gate_failed_count or 0),
            "excluded": failed_excluded[:50],
            "note": "硬门槛独立于连续分数；未通过者保留在门槛外诊断。",
        },
    ]


def adapt_stock(
    stock_result,
    *,
    industry_out,
    market_out,
    core,
    ctx,
    direction_names,
    layer_status=None,
    top_n=20,
):
    """Adapt stock_layer output to the frontend stock schema."""
    top_n = max(1, min(int(top_n or 20), 20))
    if not isinstance(stock_result, dict):
        reason = (layer_status or {}).get("reason") or "stock_layer 未运行或结果不可用。"
        return {
            "candidates": [],
            "final_top20": [],
            "final_top20_codes": [],
            "gate_failed": [],
            "eligible": [],
            "unranked_eligible": [],
            "funnel": _build_funnel(
                industry_out, {"candidates": [], "gate_failed": []}, 0, 0,
                len(((core or {}).get("stockInfo") or {})) if isinstance(core, dict) else 0,
            ),
            "gate_note": "硬门槛未通过者不进入最终 TopN；缺失 / 不适用不补 0。",
            "final_top20_note": "最终 Top20 取 stock_layer 通过 E4/E5 且有综合分的前 20 名；不补位。",
            "gate_failed_note": "门槛外诊断保留原因；本轮 stock_layer 未运行或结果不可用。",
            "layer_status": layer_status or {"status": "skipped", "reason": reason},
            "layer_quality": {},
            "layer_parameters": {},
            "as_of": None,
            "meta": {},
        }

    stock = stock_result.get("stock") if isinstance(stock_result.get("stock"), dict) else {}
    parameters = stock_result.get("parameters") if isinstance(stock_result.get("parameters"), dict) else {}
    quality = stock_result.get("quality") if isinstance(stock_result.get("quality"), dict) else {}
    meta = stock_result.get("meta") if isinstance(stock_result.get("meta"), dict) else {}
    raw_weights = parameters.get("raw_weights")
    if isinstance(raw_weights, dict) and raw_weights:
        weights = {k: _round(raw_weights.get(k), 4) for k in ("trend", "flow", "sentiment", "fundamental", "risk")}
    elif isinstance(parameters.get("stock_weights"), dict):
        sw = parameters["stock_weights"]
        weights = {k: _round(_num(sw.get(k)) * 100 if _num(sw.get(k)) is not None and _num(sw.get(k)) <= 1 else _num(sw.get(k)), 4)
                   for k in ("trend", "flow", "sentiment", "fundamental", "risk")}
    else:
        weights = {k: float(stock_layer_mod.DEFAULT_WEIGHTS[k]) for k in GROUP_ORDER}

    records = [r for r in (stock.get("candidates") or []) if isinstance(r, dict) and r.get("code")]
    final_raw = [r for r in (stock.get("final_top20") or []) if isinstance(r, dict) and r.get("code")]
    # Adapt each unique code once; final_top20 references the same objects.
    all_records = list(records)
    known = {str(r.get("code")) for r in records}
    for rec in final_raw:
        if str(rec.get("code")) not in known:
            all_records.append(rec)
            known.add(str(rec.get("code")))

    asof_compact = _compact_date(stock_result.get("as_of") or stock_result.get("asOf"))
    if not asof_compact and isinstance(core, dict):
        asof_compact = _compact_date(_input_as_of("core", core))
    history_map = _build_price_history(core, asof_compact, [str(r.get("code")) for r in all_records])
    market_permission = ((market_out or {}).get("risk_gate") or {}).get("permission") or "仅观察"
    names = direction_names if isinstance(direction_names, dict) else (meta.get("direction_names") if isinstance(meta.get("direction_names"), dict) else {})
    ctx_meta = ctx.get("meta") if isinstance(ctx, dict) and isinstance(ctx.get("meta"), dict) else {}
    adapted = {}
    for rec in all_records:
        code = str(rec.get("code"))
        adapted[code] = adapt_stock_candidate(
            rec,
            direction_names=names,
            market_permission=market_permission,
            ctx_meta=ctx_meta,
            ctx=ctx,
            core=core,
            asof_compact=asof_compact or "",
            history_map=history_map,
            raw_weights=weights,
        )
    candidates = [adapted[str(r.get("code"))] for r in records if str(r.get("code")) in adapted]
    final_out = [adapted[str(r.get("code"))] for r in final_raw if str(r.get("code")) in adapted]
    final_out.sort(key=lambda r: (r.get("final_rank") if isinstance(r.get("final_rank"), int) else 10**9,
                                  str(r.get("code") or "")))
    # Only keep records the layer actually marked as final when the layer's
    # final list is authoritative.  The two should agree; if not, trust the
    # stock_layer final_top20 list and let validation report the mismatch.
    gate_failed_codes = [str(x) for x in (stock.get("gate_failed") or [])]
    gate_failed = []
    for code in gate_failed_codes:
        rec = adapted.get(code)
        if rec is None:
            continue
        gate_failed.append(_compact_failed(rec))
    if not gate_failed:
        gate_failed = [
            _compact_failed(rec) for rec in candidates
            if not ((rec.get("hard_gates") or {}).get("e4_pass") and (rec.get("hard_gates") or {}).get("e5_pass"))
        ]
    final_codes = [str(r.get("code")) for r in final_out]
    for rec in candidates:
        rec["is_final_top20"] = rec["code"] in final_codes
        if not rec["is_final_top20"]:
            rec["final_rank"] = None

    universe_count = len((core or {}).get("stockInfo") or {}) if isinstance(core, dict) else 0
    funnel = _build_funnel(industry_out, {"candidates": candidates, "gate_failed": gate_failed},
                           len(candidates), len(gate_failed), universe_count)
    quality_out = {
        "coverage_note": quality.get("coverage_note"),
        "unavailable_indicators": _json_safe(quality.get("unavailable_indicators") or []),
        "placeholder_indicators": _json_safe(quality.get("placeholder_indicators") or []),
        "implemented_indicators": _json_safe(quality.get("implemented_indicators") or []),
        "limitations": _json_safe(quality.get("limitations") or []),
        "source_coverage": _json_safe(quality.get("source_coverage") or {}),
        "average_coverage": _round(quality.get("average_coverage"), 4),
        "records_with_coverage": quality.get("records_with_coverage"),
    }
    return {
        "candidates": candidates,
        "final_top20": final_out,
        "final_top20_codes": final_codes,
        "gate_failed": gate_failed,
        "eligible": _json_safe(stock.get("eligible") or []),
        "unranked_eligible": _json_safe(stock.get("unranked_eligible") or []),
        "funnel": funnel,
        "gate_note": "硬门槛未通过者不进入最终 TopN；缺失 / 不适用不补 0；E4/E5 独立判定。",
        "final_top20_note": "最终 Top20 取 stock_layer 通过 E4/E5 且有综合分的前 20 名；不补位。",
        "gate_failed_note": "门槛外诊断仅保留硬门槛失败原因与核心字段，不重复完整指标；完整候选见 candidates。",
        "layer_status": layer_status or {"status": "ok", "reason": None},
        "layer_quality": quality_out,
        "layer_parameters": _json_safe(parameters),
        "as_of": _iso_date(stock_result.get("as_of")),
        "as_of_compact": asof_compact,
        "meta": _json_safe(meta),
        "top_n": top_n,
    }


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------


def build_parameters(stock_result, top_n=20):
    catalog = []
    for iid, meta in stock_layer_mod.INDICATOR_CATALOG.items():
        group = meta.get("score_group")
        if group not in GROUP_ORDER:
            continue
        catalog.append({
            "id": iid,
            "name": meta.get("name") or iid,
            "group": group,
            "group_label": GROUP_LABELS[group],
            "note": (meta.get("definition") or "") + f" 分组：{GROUP_LABELS[group]}；默认组内等权。",
        })
    # Keep the catalog in the natural B/C/E order used by the frontend.
    order = {iid: idx for idx, iid in enumerate(
        [f"B{i}" for i in range(1, 12)] + [f"C{i}" for i in range(1, 7)] + [f"E{i}" for i in range(1, 4)]
    )}
    catalog.sort(key=lambda item: order.get(item["id"], 999))
    indicator_weights = {item["id"]: {"weight": 1, "enabled": True} for item in catalog}
    weights = {k: float(stock_layer_mod.DEFAULT_WEIGHTS[k]) for k in GROUP_ORDER}
    hard_gates = dict(stock_layer_mod.DEFAULT_GATES)
    if isinstance(stock_result, dict):
        params = stock_result.get("parameters") if isinstance(stock_result.get("parameters"), dict) else {}
        raw = params.get("raw_weights")
        if isinstance(raw, dict):
            for k in GROUP_ORDER:
                x = _num(raw.get(k))
                if x is not None:
                    weights[k] = x
        hg = params.get("hard_gates")
        if isinstance(hg, dict):
            for src, dst in (("minAdv", "minAdv"), ("minFfmc", "minFfmc"), ("minListed", "minListed")):
                x = _num(hg.get(src))
                if x is not None:
                    hard_gates[dst] = x
    return {
        "stock_weights": weights,
        "stock_indicator_weights": indicator_weights,
        "indicator_catalog": catalog,
        "hard_gates": {
            "e4": {
                "min_adv_med_20": hard_gates["minAdv"],
                "min_ffmc": hard_gates["minFfmc"],
                "min_listed_days": int(hard_gates["minListed"]),
                "adv_unit": "亿元",
                "ffmc_unit": "亿元",
                "listed_unit": "日",
                "block_suspended": True,
                "block_consecutive_limit": True,
            },
            "e5": {
                "readonly": True,
                "note": "ST / *ST / 退市风险与非标准审计意见固定拦截，前端不可放宽。",
            },
        },
        "filters": {
            "min_composite": 0,
            "min_trend": 0,
            "max_risk": 100,
            "min_coverage": 0,
            "role": "all",
            "direction": "all",
            "only_executable": False,
            "only_gates_pass": False,
            "search": "",
            "display_top_n": 20,
            "sort": "composite_desc",
        },
        "presets": [dict(p) for p in PRESETS],
        "display_top_n_default_note": "真实运行时展示 TopN 默认 20；通过门槛不足 20 只时不补位，最终清单取 stock_layer 的 final_top20。",
        "prototype": True,
        "weight_note": (
            "风险组带负号进入：Score = Σ(w_g × 组内可用项百分位均值) ÷ Σ(可用组权重)；"
            "缺失组 / 指标不补 0，只在可用项上重归一。"
        ),
        "scheme": "A",
        "scheme_note": "方案 A：当日方向由 07:00 批处理锁定；前端只调整个股层权重、阈值、筛选与排序，不重新选方向。",
    }


# ---------------------------------------------------------------------------
# Quality / manifest
# ---------------------------------------------------------------------------


def _make_manifest(layers, as_of_compact, generated_at, mode, smoke, direction_source):
    inputs_meta = layers.get("inputs_meta") or {}
    endpoints = {}
    artifacts = []
    for key in DEFAULT_PATH_NAMES:
        rec = inputs_meta.get(key)
        if not isinstance(rec, dict):
            continue
        if rec.get("loaded"):
            status = "ok"
        elif rec.get("status") == "error":
            status = "failed"
        else:
            status = "missing"
        endpoints[key] = {
            "status": status,
            "rows": rec.get("rows"),
            "params": {"path": rec.get("path")},
        }
        if rec.get("loaded") and rec.get("sha256"):
            artifacts.append({
                "path": rec.get("path") or key,
                "bytes": rec.get("bytes"),
                "sha256": rec.get("sha256"),
            })
    # Layer endpoints make the manifest useful for tracing which layers ran.
    for name in ("market", "industry", "stock"):
        info = layers.get(name) or {}
        status = info.get("status")
        endpoints[name] = {
            "status": "ok" if status == "ok" else ("failed" if status == "error" else "missing"),
            "rows": None,
            "params": {"reason": info.get("reason"), "elapsed_seconds": info.get("elapsed_seconds")},
        }
    try:
        manifest = build_manifest(
            as_of=as_of_compact,
            endpoints=endpoints,
            artifacts=artifacts,
            fetch_started_at=generated_at,
            fetch_finished_at=generated_at,
            quality={
                "mode": mode,
                "is_smoke": bool(smoke),
                "direction_source": direction_source,
                "local_validation_only": bool(smoke or direction_source == "directions_override"),
            },
        )
        manifest["note"] = (
            "统一管线输入快照 manifest：endpoints 记录输入与三层计算状态，artifacts 记录输入文件的 sha256；"
            "由 build_dashboard 生成。"
        )
        return manifest
    except Exception as exc:  # pragma: no cover - defensive
        return {
            "schema_version": SCHEMA_VERSION,
            "snapshot_id": f"{as_of_compact or 'unknown'}-unverified",
            "as_of": as_of_compact,
            "artifacts": artifacts,
            "endpoints": endpoints,
            "note": f"manifest 生成失败：{type(exc).__name__}: {exc}",
        }


def _build_quality(
    layers,
    *,
    generated_at,
    smoke,
    market_out,
    industry_out,
    stock_out,
    parameters,
    layer_reports,
    mode,
    low_coverage,
    direction_source,
    direction_selection,
    override_meta,
    inputs_meta,
    layer_as_of,
    alignment,
    overview,
    limitations,
    top_n,
):
    market_result = (layers.get("market") or {}).get("result")
    industry_result = (layers.get("industry") or {}).get("result")
    stock_result = (layers.get("stock") or {}).get("result")
    market_cov = (market_result or {}).get("coverage") if isinstance(market_result, dict) else {}
    market_cov = market_cov if isinstance(market_cov, dict) else {}
    industry_q = (industry_result or {}).get("quality") if isinstance(industry_result, dict) else {}
    industry_q = industry_q if isinstance(industry_q, dict) else {}
    stock_q = (stock_result or {}).get("quality") if isinstance(stock_result, dict) else {}
    stock_q = stock_q if isinstance(stock_q, dict) else {}
    stock_meta = (stock_result or {}).get("meta") if isinstance(stock_result, dict) else {}
    stock_meta = stock_meta if isinstance(stock_meta, dict) else {}

    market_indicators = market_out.get("indicators") or []
    market_scored = sum(1 for ind in market_indicators if ind.get("status") == "scored")
    market_partial = sum(1 for ind in market_indicators if ind.get("status") == "partial")
    market_missing = len(market_indicators) - market_scored - market_partial
    market_meta = (market_result or {}).get("meta") if isinstance(market_result, dict) else {}
    market_meta = market_meta if isinstance(market_meta, dict) else {}
    market_limitations = list(market_meta.get("limitations") or [])
    industry_limitations = list(industry_q.get("limitations") or [])
    stock_limitations = list(stock_q.get("limitations") or [])

    missing_inputs = [key for key in DEFAULT_PATH_NAMES if not (inputs_meta.get(key) or {}).get("loaded")]
    missing_labels = [
        (inputs_meta.get(key) or {}).get("label") or INPUT_LABELS.get(key, key)
        for key in missing_inputs
    ]
    errors = [
        f"{name}: {info.get('reason')}"
        for name in ("market", "industry", "stock")
        for info in [layers.get(name) or {}]
        if info.get("status") == "error"
    ]
    warnings = [
        f"{name}: {w}"
        for name in ("market", "industry", "stock")
        for info in [layers.get(name) or {}]
        for w in (info.get("warnings") or [])
    ]

    input_limitations = []
    if missing_inputs:
        input_limitations.append("缺失输入：" + "、".join(missing_labels) + "；相关层未运行或按缺失处理。")
    if errors:
        input_limitations.append("层计算失败：" + "；".join(errors))
    if warnings:
        input_limitations.extend(warnings)
    if not alignment.get("aligned", True):
        input_limitations.append(
            "三层/输入 as-of 不一致：" + json.dumps(alignment.get("layer_as_of") or {}, ensure_ascii=False)
        )
    if industry_result is None:
        input_limitations.append("industry_layer 未运行：" + str((layers.get("industry") or {}).get("reason") or "结果不可用"))
    if stock_result is None:
        input_limitations.append("stock_layer 未运行：" + str((layers.get("stock") or {}).get("reason") or "结果不可用"))

    all_limitations = _dedupe(
        [overview] + limitations + input_limitations + market_limitations + industry_limitations + stock_limitations
    )

    scored_dirs = len(industry_out.get("selected") or [])
    history_days = market_cov.get("history_days")
    history_target = market_cov.get("history_days_target")
    warmup_days = market_cov.get("warmup_days")
    industry_history = industry_q.get("history_days")
    industry_required = industry_q.get("required_history_days")
    stock_candidates = len(stock_out.get("candidates") or [])
    stock_final = len(stock_out.get("final_top20") or [])
    stock_gate_failed = len(stock_out.get("gate_failed") or [])
    stock_gate_passed = sum(
        1 for c in (stock_out.get("candidates") or [])
        if (c.get("hard_gates") or {}).get("e4_pass") and (c.get("hard_gates") or {}).get("e5_pass")
    )
    average_coverage = stock_q.get("average_coverage")

    coverage = {
        "market_indicators": len(market_indicators),
        "market_indicators_scored": market_scored,
        "market_indicators_partial": market_partial,
        "market_indicators_missing": market_missing,
        "market_history_days": history_days,
        "market_history_days_target": history_target,
        "market_warmup_days": warmup_days,
        "market_warmup_complete": market_cov.get("warmup_complete"),
        "market_full_history_target_met": market_cov.get("full_history_target_met"),
        "market_scores_reliable": bool(market_out.get("scores_reliable")),
        "industry_indicators_per_direction": 43,
        "industry_baskets_total": industry_q.get("basket_counts", {}).get("total") if isinstance(industry_q.get("basket_counts"), dict) else (industry_out.get("layer_summary") or {}).get("basket_count"),
        "industry_reliable_baskets": industry_q.get("basket_counts", {}).get("reliable") if isinstance(industry_q.get("basket_counts"), dict) else (industry_out.get("layer_summary") or {}).get("reliable_basket_count"),
        "industry_history_days": industry_history,
        "industry_required_history_days": industry_required,
        "industry_history_sufficient": industry_q.get("history_sufficient"),
        "industry_eligible_count": (industry_out.get("layer_quality") or {}).get("eligible_count"),
        "industry_candidates_in_snapshot": len(industry_out.get("candidates") or []),
        "selected_directions": scored_dirs,
        "direction_source": direction_source,
        "stock_candidates": stock_candidates,
        "stock_gate_passed": stock_gate_passed,
        "stock_gate_failed": stock_gate_failed,
        "stock_final_top20": stock_final,
        "stock_unranked_eligible": len(stock_out.get("unranked_eligible") or []),
        "stock_average_coverage": _round(average_coverage, 4),
        "stock_indicators_per_stock": 31,
        "news_coverage": (
            "D1–D5 已接入但新闻源未完全覆盖（未覆盖不等于中性）；公告标题与 major_news 证据仅作参考，不进入综合分；"
            f"major_news_status={((stock_out.get('candidates') or [{}])[0].get('news') or {}).get('major_news_status') if stock_out.get('candidates') else None}，"
            f"major_news_rows={((stock_out.get('candidates') or [{}])[0].get('news') or {}).get('major_news_rows') if stock_out.get('candidates') else None}"
        ),
        "missing_inputs": missing_inputs,
        "notes": _dedupe([
            f"market: {market_scored}/{len(market_indicators)} 项指标具有真实滚动分位；history={history_days} 日，目标 {history_target} 日，warmup={warmup_days} 日。",
            f"industry: 每方向 43 项；history={industry_history} 日，完整所需 {industry_required} 日；"
            f"行业层合格候选 {(industry_out.get('layer_quality') or {}).get('eligible_count')} 个，"
            f"快照方向候选 {len(industry_out.get('candidates') or [])} 个，锁定 {scored_dirs} 个，来源 {direction_source}。",
            f"stock: 每只 31 项；候选 {stock_candidates} 只，E4/E5 通过 {stock_gate_passed} 只，最终 Top20 {stock_final} 只（不补位），门槛外 {stock_gate_failed} 只。",
            f"A1–A4 公开信息/角色与 D1–D5 新闻事件已接入；A/D 不进综合分，新闻未覆盖不等于中性。",
            f"所有组权重均为原型初值，未回测校准；当前展示 TopN={top_n}（上限 20）。",
        ]),
    }

    overrides = None
    if direction_source == "directions_override":
        overrides = {
            "directions_json": (layers.get("directions") or {}).get("path") or (override_meta or {}).get("path"),
            "selected_ids": list((layers.get("directions") or {}).get("selected_ids") or []),
            "selected_count": len((layers.get("directions") or {}).get("selected_ids") or []),
            "as_of": (layers.get("directions") or {}).get("meta", {}).get("as_of"),
            "generated_at": (layers.get("directions") or {}).get("meta", {}).get("generated_at"),
            "truncated": bool((layers.get("directions") or {}).get("meta", {}).get("truncated")),
            "used_for": ["industry.selected/candidates (local validation only)", "stock_layer directions"],
            "note": (
                "本快照的方向来自 --directions-json，仅用于本地结构/联调验证；"
                "生产方向必须默认使用 industry_layer 选出的最多 5 个方向，覆盖结果不得作为生产结果。"
            ),
        }

    data_sources = []
    for key in DEFAULT_PATH_NAMES:
        rec = inputs_meta.get(key)
        if isinstance(rec, dict) and rec.get("loaded"):
            data_sources.append({
                "name": rec.get("label") or key,
                "type": "unified-pickle-snapshot",
                "path": rec.get("path"),
                "as_of": rec.get("as_of"),
                "sha256": rec.get("sha256"),
                "note": "由统一抓取阶段生成；build_dashboard 只读。",
            })
    if override_meta:
        data_sources.append({
            "name": "directions override（本地验证）",
            "type": "directions-override",
            "path": (layers.get("directions") or {}).get("path"),
            "as_of": override_meta.get("as_of"),
            "sha256": None,
            "note": "仅用于本地结构/联调验证；非生产方向选择。",
        })

    last_run_check = {
        "at": generated_at,
        "status": "smoke" if smoke else ("partial" if mode != "unified-live" else "ok"),
        "summary": overview,
        "checks": _dedupe([
            f"已计算层：{', '.join(name for name in ('market','industry','stock') if layer_reports.get(name, {}).get('status') == 'ok') or '无'}",
            f"市场指标 {market_scored}/{len(market_indicators)} 有真实分位；scores_reliable={bool(market_out.get('scores_reliable'))}",
            f"行业合格候选 {industry_out.get('eligible_count')}；锁定方向 {scored_dirs}；来源 {direction_source}",
            f"个股候选 {stock_candidates}；E4/E5 通过 {stock_gate_passed}；最终 Top20 {stock_final}（不补位）",
            f"输入：{', '.join(key for key in DEFAULT_PATH_NAMES if (inputs_meta.get(key) or {}).get('loaded')) or '无'}",
        ]),
        "not_run": [
            "Tushare 抓取（build_dashboard 不联网、不调用抓取器）",
            "D1–D5 新闻来源的完整覆盖（当前 major_news 账户配额/来源有限）",
            "滚动回测校准与阈值校准",
            "新闻全来源覆盖（当前仅部分来源）",
            "旧三个看板与前端文件（未改动）",
        ],
    }

    layer_as_of_compact = {}
    for name in ("market", "industry", "stock"):
        value = layer_as_of.get(name)
        compact = _compact_date(value)
        if compact:
            layer_as_of_compact[name] = compact

    return {
        "is_demo": False,
        "mode": mode,
        "data_mode": mode,
        "demo_marker": "LIVE",
        "is_demo_reason": (
            "本快照由统一管线的 market_aggregation / industry_layer / stock_layer 真实计算输出组装，"
            "不是合成演示数据（quality.is_demo=false）。"
        ),
        "prototype_calibrated": False,
        "weights_status": "原型权重（未回测校准）",
        "not_for_investment": True,
        "as_of": _iso_date(layer_as_of.get("market") or layer_as_of.get("industry") or layer_as_of.get("stock")),
        "generated_at": generated_at,
        "is_smoke": bool(smoke),
        "is_partial": bool(mode != "unified-live"),
        "direction_override": bool(direction_source == "directions_override"),
        "low_coverage": bool(low_coverage),
        "coverage_level": "low" if low_coverage else ("partial" if mode != "unified-live" else "normal"),
        "production_ready": bool(mode == "unified-live" and not smoke and direction_source != "directions_override"),
        "snapshot_source": (
            "本地 smoke 输入" if smoke else ("显式 directions override 本地验证" if direction_source == "directions_override" else "统一管线 data/cache 输入")
        ),
        "overrides": overrides,
        "direction_selection": direction_selection,
        "data_sources": data_sources,
        "inputs": _json_safe(inputs_meta),
        "missing_inputs": missing_inputs,
        "missing": missing_labels,
        "layer_reports": _json_safe(layer_reports),
        "last_run_check": last_run_check,
        "coverage": coverage,
        "limitations": all_limitations,
        "input_limitations": input_limitations,
        "layer_as_of": layer_as_of,
        "alignment": alignment,
        "manifest": None,  # filled in build_dashboard_payload
        "snapshot_consistency": {
            "note": "三层输出来自真实模块；前端在浏览器内按当前参数重算个股层。",
            "final_top20_codes": list(stock_out.get("final_top20_codes") or []),
            "layer_as_of": _json_safe(layer_as_of),
            "aligned": bool(alignment.get("aligned")),
            "as_of_compact": {k: v for k, v in layer_as_of_compact.items()},
        },
        "top_n": top_n,
    }


# ---------------------------------------------------------------------------
# Full payload assembly
# ---------------------------------------------------------------------------


def _fill_industry_members(industry_out, stock_out, direction_members, core):
    stock_info = (core or {}).get("stockInfo") if isinstance(core, dict) else {}
    stock_info = stock_info if isinstance(stock_info, dict) else {}
    by_code = {str(c.get("code")): c for c in (stock_out.get("candidates") or [])}
    counts = {}
    for rec in stock_out.get("candidates") or []:
        did = rec.get("primary_direction_id")
        if did:
            counts[did] = counts.get(did, 0) + 1
    members_map = direction_members if isinstance(direction_members, dict) else {}
    for dir_obj in industry_out.get("candidates") or []:
        did = dir_obj.get("id")
        selected = did in set(industry_out.get("selected") or [])
        codes = members_map.get(did) if selected else None
        members = []
        if isinstance(codes, list):
            for code in codes:
                code = str(code)
                rec = by_code.get(code)
                info = stock_info.get(code) if isinstance(stock_info.get(code), dict) else {}
                members.append({
                    "code": code,
                    "name": (rec or {}).get("name") or info.get("name") or code,
                    "role": (rec or {}).get("role"),
                    "is_primary": bool(rec and rec.get("primary_direction_id") == did),
                })
        dir_obj["members"] = members
        dir_obj["role_distribution"] = {
            role: count for role, count in _count_roles(
                [c for c in (stock_out.get("candidates") or []) if c.get("primary_direction_id") == did]
            ).items()
        } if selected else {}
        # attach direction membership count for audit (frontend uses stock rows for members)
        dir_obj["member_count_in_snapshot"] = len(members)
    # If no candidates were adapted (industry only), selected directions still
    # get their member codes attached so the audit views are usable.
    if not stock_out.get("candidates"):
        for dir_obj in industry_out.get("candidates") or []:
            did = dir_obj.get("id")
            if did in set(industry_out.get("selected") or []) and not dir_obj.get("members"):
                codes = members_map.get(did) or []
                dir_obj["members"] = [
                    {
                        "code": str(code),
                        "name": ((stock_info.get(str(code)) or {}).get("name") if isinstance(stock_info.get(str(code)), dict) else None) or str(code),
                        "role": None,
                        "is_primary": False,
                    }
                    for code in codes
                ]
                dir_obj["member_count_in_snapshot"] = len(dir_obj["members"])
    return industry_out


def _count_roles(records):
    counts = {}
    for rec in records:
        role = rec.get("role")
        if role is None:
            continue
        counts[role] = counts.get(role, 0) + 1
    return counts


def build_dashboard_payload(layers, *, generated_at=None, smoke=False, top_n=20):
    """Pure assembly from already-computed layer outputs (used by tests too)."""
    generated_at = generated_at or _now_iso()
    top_n = max(1, min(int(top_n or 20), 20))
    inputs = layers.get("inputs") or {}
    inputs_meta = layers.get("inputs_meta") or {}
    core = inputs.get("core")
    ctx = inputs.get("candidate_context")

    market_layer = layers.get("market") or {}
    industry_layer = layers.get("industry") or {}
    stock_layer = layers.get("stock") or {}
    directions = layers.get("directions") or {}
    direction_source = directions.get("source") or "none"

    ctx_meta = ctx.get("meta") if isinstance(ctx, dict) and isinstance(ctx.get("meta"), dict) else {}
    market_result = market_layer.get("result")
    industry_result = industry_layer.get("result")
    stock_result = stock_layer.get("result")

    # ---- adapt three layers ------------------------------------------------
    market_out = adapt_market(
        market_result, generated_at, news_cutoff=ctx_meta.get("cutoff"),
        layer_status={k: market_layer.get(k) for k in ("status", "reason", "elapsed_seconds", "warnings")},
    )
    industry_out = adapt_industry(
        industry_result, generated_at,
        override=directions.get("override"),
        override_meta=directions.get("meta"),
    )
    direction_names = {}
    if isinstance(stock_result, dict) and isinstance((stock_result.get("meta") or {}).get("direction_names"), dict):
        direction_names.update((stock_result.get("meta") or {}).get("direction_names"))
    for item in (directions.get("resolved") or {}).get("selected") or []:
        if isinstance(item, dict) and item.get("id"):
            direction_names[str(item["id"])] = str(item.get("fullName") or item.get("name") or item.get("id"))
    stock_out = adapt_stock(
        stock_result,
        industry_out=industry_out,
        market_out=market_out,
        core=core,
        ctx=ctx,
        direction_names=direction_names,
        layer_status={k: stock_layer.get(k) for k in ("status", "reason", "elapsed_seconds", "warnings")},
        top_n=top_n,
    )
    _fill_industry_members(
        industry_out, stock_out,
        (directions.get("resolved") or {}).get("directionMembers") or industry_out.get("direction_members") or {},
        core,
    )

    # ---- parameters --------------------------------------------------------
    parameters = build_parameters(stock_result, top_n=top_n)

    # ---- as-of, alignment, coverage/mode -----------------------------------
    market_as_of = market_result.get("as_of") if isinstance(market_result, dict) else None
    industry_as_of = (
        (industry_result.get("asOf") or industry_result.get("as_of")) if isinstance(industry_result, dict) else None
    )
    stock_as_of = stock_result.get("as_of") if isinstance(stock_result, dict) else None
    layer_as_of = {"market": market_as_of, "industry": industry_as_of, "stock": stock_as_of}
    compacts = {k: _compact_date(v) for k, v in layer_as_of.items() if _compact_date(v)}
    aligned = len(set(compacts.values())) <= 1
    alignment = {"layer_as_of": layer_as_of, "aligned": bool(aligned)}
    input_as_of = _compact_date(_input_as_of("core", core)) if isinstance(core, dict) else None
    as_of_compact = (
        _compact_date(market_as_of)
        or _compact_date(industry_as_of)
        or _compact_date(stock_as_of)
        or input_as_of
    )
    # Fall back to the generation date only when no layer/input as-of exists.
    if not as_of_compact:
        as_of_compact = _compact_date(generated_at)

    # ---- overview / mode ---------------------------------------------------
    missing_inputs = [key for key in DEFAULT_PATH_NAMES if not (inputs_meta.get(key) or {}).get("loaded")]
    errors = [name for name in ("market", "industry", "stock") if (layers.get(name) or {}).get("status") == "error"]
    skipped = [name for name in ("market", "industry", "stock") if (layers.get(name) or {}).get("status") != "ok"]
    market_reliable = bool(market_out.get("scores_reliable"))
    industry_hist_sufficient = bool((industry_result.get("quality") or {}).get("history_sufficient")) if isinstance(industry_result, dict) else False
    override_active = direction_source == "directions_override"
    low_coverage = bool(
        smoke or override_active or (not market_reliable)
        or (isinstance(industry_result, dict) and not industry_hist_sufficient)
    )
    if smoke:
        mode = "unified-live-smoke"
    elif low_coverage or missing_inputs or errors or skipped:
        mode = "unified-live-partial"
    else:
        mode = "unified-live"

    called = [name for name in ("market", "industry", "stock") if (layers.get(name) or {}).get("status") == "ok"]
    skipped_names = [name for name in ("market", "industry", "stock") if (layers.get(name) or {}).get("status") != "ok"]
    market_scored = sum(1 for ind in (market_out.get("indicators") or []) if ind.get("status") == "scored")
    stock_candidates = stock_out.get("candidates") or []
    avg_cov = (stock_out.get("layer_quality") or {}).get("average_coverage") if isinstance(stock_out.get("layer_quality"), dict) else None
    prefix = "本地验证快照（非生产 final）" if (smoke or override_active) else "统一管线真实模式"
    overview_parts = [
        prefix,
        f"数据日 {_iso_date(as_of_compact) or '—'}",
        "已计算层：" + (", ".join(called) or "无"),
    ]
    if skipped_names:
        overview_parts.append("未计算/跳过：" + ", ".join(skipped_names))
    overview_parts.append(f"市场指标真实分位 {market_scored}/{len(market_out.get('indicators') or [])}（scores_reliable={str(market_reliable).lower()}）")
    if isinstance(industry_result, dict):
        overview_parts.append(
            f"行业历史 {industry_result.get('quality', {}).get('history_days')} 日"
            f"（所需 {(industry_result.get('quality') or {}).get('required_history_days')} 日），"
            f"锁定 {len(industry_out.get('selected') or [])} 个方向（来源 {direction_source}）"
        )
    elif override_active:
        overview_parts.append(f"方向来源 {direction_source}（未使用行业层选择）")
    overview_parts.append(
        f"个股候选 {len(stock_candidates)} 只、最终 Top20 {len(stock_out.get('final_top20') or [])} 只（不补位，平均覆盖 "
        f"{avg_cov if avg_cov is not None else 'N/A'}%）"
    )
    overview_parts.append("原型权重未回测校准，不构成投资建议")
    if smoke or override_active:
        overview_parts.append("仅用于本地结构验证，不得当作生产结果")
    overview = "；".join(overview_parts) + "。"

    limitations = []
    if override_active:
        limitations.append(
            "方向选择使用 --directions-json 覆盖（本地验证）；生产必须默认使用 industry_layer 选出的最多 5 个方向。"
        )
    if smoke:
        limitations.append(
            f"smoke 输入：核心行情仅 {((market_out.get('coverage') or {}).get('history_days'))} 个交易日，"
            "行业层长窗口指标与方向准入大多缺失；这不是完整 1000 日生产快照。"
        )
    if not market_reliable:
        limitations.append(
            "市场 scores_reliable=false：T/H/F/R 使用 legacy 中性回退；市场指标 score 只取真实滚动分位（缺失即 null）。"
        )
    if isinstance(stock_out.get("layer_status"), dict) and stock_out["layer_status"].get("status") != "ok":
        limitations.append(str(stock_out["layer_status"].get("reason") or "stock_layer 未运行。"))

    # ---- layer reports -----------------------------------------------------
    layer_reports = {
        "market": {
            "status": market_layer.get("status"),
            "reason": market_layer.get("reason"),
            "elapsed_seconds": market_layer.get("elapsed_seconds"),
            "warnings": _json_safe(market_layer.get("warnings") or []),
            "as_of": market_as_of,
            "scores_reliable": market_reliable,
            "history_days": (market_out.get("coverage") or {}).get("history_days"),
            "coverage": market_out.get("coverage"),
            "limitations": market_out.get("limitations") or [],
        },
        "industry": {
            "status": industry_layer.get("status"),
            "reason": industry_layer.get("reason"),
            "elapsed_seconds": industry_layer.get("elapsed_seconds"),
            "warnings": _json_safe(industry_layer.get("warnings") or []),
            "as_of": industry_as_of,
            "summary": industry_out.get("layer_summary"),
            "quality": {
                "history_days": (industry_out.get("layer_quality") or {}).get("history_days"),
                "required_history_days": (industry_out.get("layer_quality") or {}).get("required_history_days"),
                "history_sufficient": (industry_out.get("layer_quality") or {}).get("history_sufficient"),
                "reliable_basket_count": (industry_out.get("layer_quality") or {}).get("reliable_basket_count"),
                "eligible_count": (industry_out.get("layer_quality") or {}).get("eligible_count"),
                "selected_count": (industry_out.get("layer_quality") or {}).get("selected_count"),
                "limitations": industry_out.get("limitations") or [],
            },
            "selected_ids": industry_out.get("selected") or [],
            "selection_source": direction_source,
        },
        "stock": {
            "status": stock_layer.get("status"),
            "reason": stock_layer.get("reason"),
            "elapsed_seconds": stock_layer.get("elapsed_seconds"),
            "warnings": _json_safe(stock_layer.get("warnings") or []),
            "as_of": stock_as_of,
            "candidate_count": len(stock_candidates),
            "final_top20_count": len(stock_out.get("final_top20") or []),
            "gate_failed_count": len(stock_out.get("gate_failed") or []),
            "quality": stock_out.get("layer_quality") or {},
            "meta": {
                "directions_source": (stock_out.get("meta") or {}).get("directions_source"),
                "direction_ids": (stock_out.get("meta") or {}).get("direction_ids"),
                "market_factors_present": (stock_out.get("meta") or {}).get("market_factors_present"),
                "industry_factors_present": (stock_out.get("meta") or {}).get("industry_factors_present"),
                "market_or_industry_scores_not_added": (stock_out.get("meta") or {}).get("market_or_industry_scores_not_added"),
            },
        },
    }

    direction_selection = {
        "source": direction_source,
        "selected_count": len(industry_out.get("selected") or []),
        "industry_layer_selected_count": len(
            [x for x in ((industry_result or {}).get("selected") or []) if isinstance(x, dict)]
        ) if isinstance(industry_result, dict) else 0,
        "industry_layer_eligible_count": int((industry_result or {}).get("eligible_count") or 0) if isinstance(industry_result, dict) else 0,
        "override_active": override_active,
        "industry_layer_selected_ids": [
            str(x.get("id")) for x in ((industry_result or {}).get("selected") or []) if isinstance(x, dict)
        ] if isinstance(industry_result, dict) else [],
    }

    quality = _build_quality(
        layers,
        generated_at=generated_at,
        smoke=smoke,
        market_out=market_out,
        industry_out=industry_out,
        stock_out=stock_out,
        parameters=parameters,
        layer_reports=layer_reports,
        mode=mode,
        low_coverage=low_coverage,
        direction_source=direction_source,
        direction_selection=direction_selection,
        override_meta=directions.get("meta") if override_active else None,
        inputs_meta=inputs_meta,
        layer_as_of=layer_as_of,
        alignment=alignment,
        overview=overview,
        limitations=limitations,
        top_n=top_n,
    )
    manifest = _make_manifest(layers, as_of_compact, generated_at, mode, smoke, direction_source)
    quality["manifest"] = manifest
    quality["as_of"] = _iso_date(as_of_compact)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "is_demo": False,
        "title": "大盘 · 行业 · 个股三层量化雷达（统一管线）",
        "generated_at": generated_at,
        "as_of": _iso_date(as_of_compact),
        "as_of_compact": as_of_compact,
        "snapshot_id": manifest.get("snapshot_id"),
        "snapshot_label": (
            "本地验证快照（smoke / 显式覆盖，非生产）" if (smoke or override_active)
            else ("统一管线快照（部分覆盖）" if mode == "unified-live-partial" else "统一管线快照")
        ),
        "mode": mode,
        "demo_notice": None,
        "live_notice": overview,
        "market": market_out,
        "industry": industry_out,
        "stock": stock_out,
        "parameters": parameters,
        "quality": quality,
    }
    payload = _json_safe(payload)
    errors_list = validate_dashboard(payload)
    if errors_list:
        raise ValueError("dashboard 结构校验失败：" + "；".join(errors_list))
    return payload


# ---------------------------------------------------------------------------
# Validation / writing / CLI
# ---------------------------------------------------------------------------


def validate_dashboard(payload):
    """Return a list of structural problems for the real-mode dashboard."""
    errors = []
    if not isinstance(payload, dict):
        return ["payload is not a dict"]
    for key in ("schema_version", "generated_at", "as_of", "market", "industry", "stock", "parameters", "quality"):
        if key not in payload:
            errors.append(f"missing top-level key {key}")
    quality = payload.get("quality") or {}
    if quality.get("is_demo") is not False:
        errors.append("quality.is_demo must be false")
    if payload.get("is_demo") is not False:
        errors.append("top-level is_demo must be false")
    if not str(quality.get("mode") or "").startswith("unified-live"):
        errors.append(f"unexpected mode {quality.get('mode')!r}")
    market = payload.get("market") or {}
    indicators = market.get("indicators") or []
    if len(indicators) != 26:
        errors.append(f"market.indicators must have 26 entries, got {len(indicators)}")
    ids = [str(ind.get("id")) for ind in indicators if isinstance(ind, dict)]
    if set(ids) != set(MARKET_IDS):
        errors.append("market indicator ids do not match the 26 legacy ids")
    for ind in indicators:
        if not isinstance(ind, dict):
            errors.append("market indicator is not an object")
            continue
        score = ind.get("score")
        if ind.get("status") == "missing" and score is not None:
            errors.append(f"market indicator {ind.get('id')} has a score while status={ind.get('status')}")
    industry = payload.get("industry") or {}
    if not isinstance(industry.get("candidates"), list) or not isinstance(industry.get("selected"), list):
        errors.append("industry candidates/selected must be arrays")
    elif any(not isinstance(x, str) for x in industry.get("selected")):
        errors.append("industry.selected must be a list of direction ids")
    for cand in industry.get("candidates") or []:
        if not isinstance(cand, dict):
            errors.append("industry candidate is not an object")
            continue
        inds = cand.get("indicators")
        if not isinstance(inds, list):
            errors.append(f"industry candidate {cand.get('id')} indicators must be a list")
        elif inds and len(inds) != 43:
            errors.append(f"industry candidate {cand.get('id')} has {len(inds)} indicators, expected 43")
    stock = payload.get("stock") or {}
    candidates = stock.get("candidates") or []
    if not isinstance(candidates, list):
        errors.append("stock.candidates must be an array")
        candidates = []
    bool_final = []
    for stock_rec in candidates:
        if not isinstance(stock_rec, dict):
            errors.append("stock candidate is not an object")
            continue
        code = stock_rec.get("code")
        inds = stock_rec.get("indicators")
        if not isinstance(inds, dict):
            errors.append(f"stock {code} indicators must be an object")
            continue
        missing = [iid for iid in STOCK_KEYS if iid not in inds]
        if missing:
            errors.append(f"stock {code} missing indicators: {', '.join(missing)}")
        for iid, ind in inds.items():
            if iid not in STOCK_KEYS:
                errors.append(f"stock {code} has unexpected indicator {iid}")
            if not isinstance(ind, dict):
                errors.append(f"stock {code} indicator {iid} is not an object")
                continue
            status = ind.get("status")
            if status not in STOCK_ALLOWED_STATUSES:
                errors.append(f"stock {code} indicator {iid} has invalid status {status!r}")
            if status not in STOCK_SCORE_STATUSES and ind.get("score_0_100") is not None:
                errors.append(f"stock {code} indicator {iid} has a numeric score while status={status}")
        if stock_rec.get("is_final_top20"):
            bool_final.append(str(code))
        for key in ("scores", "hard_gates", "price", "news", "evidence", "coverage"):
            if key not in stock_rec:
                errors.append(f"stock {code} missing {key}")
    final = stock.get("final_top20") or []
    if not isinstance(final, list):
        errors.append("stock.final_top20 must be an array")
        final = []
    if len(final) > 20:
        errors.append(f"final_top20 has {len(final)} entries (max 20)")
    final_codes = [str(x.get("code")) for x in final if isinstance(x, dict)]
    if len(set(final_codes)) != len(final_codes):
        errors.append("final_top20 contains duplicate codes")
    if set(final_codes) != set(bool_final):
        errors.append("final_top20 codes do not match candidates flagged is_final_top20")
    ranks = [x.get("final_rank") for x in final if isinstance(x, dict)]
    if any(not isinstance(r, int) or r < 1 for r in ranks) or sorted(ranks) != list(range(1, len(ranks) + 1)):
        errors.append(f"final_top20 final_rank is not contiguous 1..N: {ranks}")
    try:
        json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"payload is not strict JSON: {exc}")
    return errors


def write_dashboard(payload, out_path, pretty=True):
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(_json_safe(payload), ensure_ascii=False, allow_nan=False, indent=2 if pretty else None)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    os.replace(tmp, out)
    return out


def run_build(
    *,
    paths=None,
    smoke=False,
    directions_json=None,
    out_path=None,
    top_n=20,
    generated_at=None,
    write=True,
    pretty=True,
):
    """Load inputs, call the three layers, assemble and optionally write the JSON."""
    defaults = default_paths(smoke)
    resolved_paths = dict(defaults)
    if isinstance(paths, dict):
        for key, value in paths.items():
            if key in resolved_paths and value is not None:
                resolved_paths[key] = value
    inputs, inputs_meta = load_inputs(resolved_paths)

    override_obj, override_path = None, None
    if isinstance(directions_json, dict) or isinstance(directions_json, list):
        override_obj = directions_json
    elif directions_json is not None:
        override_path = Path(directions_json)
        if not override_path.is_file():
            raise FileNotFoundError(f"directions override file does not exist: {override_path}")
        override_obj = json.loads(override_path.read_text(encoding="utf-8"))
        override_path = _path_display(override_path)

    layers = compute_layers(
        inputs, inputs_meta,
        directions_override=override_obj,
        directions_path=override_path,
        top_n=top_n,
    )
    payload = build_dashboard_payload(layers, generated_at=generated_at, smoke=smoke, top_n=top_n)
    if write and out_path is not None:
        write_dashboard(payload, out_path, pretty=pretty)
    return payload


def _cli_summary(payload, out_path):
    q = payload.get("quality") or {}
    return {
        "out": str(out_path) if out_path else None,
        "mode": q.get("mode"),
        "is_demo": q.get("is_demo"),
        "is_smoke": q.get("is_smoke"),
        "direction_override": q.get("direction_override"),
        "production_ready": q.get("production_ready"),
        "as_of": payload.get("as_of"),
        "generated_at": payload.get("generated_at"),
        "snapshot_id": payload.get("snapshot_id"),
        "counts": {
            "market_indicators": len((payload.get("market") or {}).get("indicators") or []),
            "market_scored": sum(1 for x in (payload.get("market") or {}).get("indicators") or [] if x.get("status") == "scored"),
            "industry_candidates": len((payload.get("industry") or {}).get("candidates") or []),
            "selected_directions": len((payload.get("industry") or {}).get("selected") or []),
            "stock_candidates": len((payload.get("stock") or {}).get("candidates") or []),
            "final_top20": len((payload.get("stock") or {}).get("final_top20") or []),
            "gate_failed": len((payload.get("stock") or {}).get("gate_failed") or []),
        },
        "inputs": {
            key: {
                "loaded": rec.get("loaded"),
                "status": rec.get("status"),
                "as_of": rec.get("as_of"),
                "rows": rec.get("rows"),
                "path": rec.get("path"),
            }
            for key, rec in (q.get("inputs") or {}).items()
        },
        "layers": {
            name: {
                "status": (q.get("layer_reports") or {}).get(name, {}).get("status"),
                "reason": (q.get("layer_reports") or {}).get(name, {}).get("reason"),
                "elapsed_seconds": (q.get("layer_reports") or {}).get(name, {}).get("elapsed_seconds"),
            }
            for name in ("market", "industry", "stock")
        },
        "coverage": q.get("coverage"),
        "limitations": (q.get("limitations") or [])[:6],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Assemble unified market/industry/stock layer outputs into data/unified_dashboard.json"
    )
    parser.add_argument("--core", type=Path, default=None, help="core_market.pkl.gz path")
    parser.add_argument("--membership", type=Path, default=None, help="membership.pkl.gz path")
    parser.add_argument("--events", type=Path, default=None, help="events.pkl.gz path")
    parser.add_argument("--financial", type=Path, default=None, help="financial_raw.pkl.gz path")
    parser.add_argument("--market-context", type=Path, default=None, help="market_context.pkl.gz path")
    parser.add_argument("--candidate-context", type=Path, default=None, help="candidate_context.pkl.gz path")
    parser.add_argument("--directions-json", type=Path, default=None,
                        help="Explicit local-validation directions override (e.g. old stock-radar/data/directions.json); marked in quality")
    parser.add_argument("--out", type=Path, default=None, help=f"output path (default: {DEFAULT_OUT})")
    parser.add_argument("--smoke", action="store_true", help="Use the existing local smoke/cache inputs")
    parser.add_argument("--top-n", type=int, default=20, help="Final TopN, capped at 20 (default 20)")
    parser.add_argument("--compact", action="store_true", help="Write compact JSON instead of indented JSON")
    parser.add_argument("--generated-at", default=None, help="Override generated_at (ISO string; tests/reproducibility)")
    args = parser.parse_args(argv)

    out_path = args.out if args.out is not None else DEFAULT_OUT
    # Never let a smoke / override validation run overwrite the production file
    # by accident.  The server can still read a smoke file via DASHBOARD_FILE.
    if (args.smoke or args.directions_json is not None) and Path(out_path).resolve() == DEFAULT_OUT.resolve():
        print(
            "[build_dashboard] refusing to write a smoke / directions-override snapshot to the production "
            f"path {DEFAULT_OUT}. Use --out with a temporary/non-production path.",
            file=sys.stderr,
        )
        return 2

    paths = default_paths(args.smoke)
    explicit = {
        "core": args.core,
        "membership": args.membership,
        "events": args.events,
        "financial": args.financial,
        "market_context": args.market_context,
        "candidate_context": args.candidate_context,
    }
    for key, value in explicit.items():
        if value is not None:
            paths[key] = value

    try:
        payload = run_build(
            paths=paths,
            smoke=args.smoke,
            directions_json=args.directions_json,
            out_path=out_path,
            top_n=args.top_n,
            generated_at=args.generated_at,
            write=True,
            pretty=not args.compact,
        )
    except Exception as exc:
        print(f"[build_dashboard] failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(_cli_summary(payload, out_path), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
