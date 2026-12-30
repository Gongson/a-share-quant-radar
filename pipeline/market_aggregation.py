"""Raw market aggregation for the legacy 26-indicator sentiment compass.

This module is a Python port of the daily-series construction in the old
``a-share-sentiment-radar`` Node project:

* ``scripts/fetch_history.mjs`` builds the raw daily series (amount, breadth,
  margin, limit-up ecology, index volatility, cross-sectional dispersion,
  concentration, futures basis, etc.).
* ``lib/compute_dashboard.mjs`` derives E/TO/QP/Acc/... and maps the raw
  series to percentiles using ``HISTORY_DAYS=1000``, ``WARMUP_DAYS=250`` and
  ``PERCENTILE_WINDOW=750``.

No Tushare client is imported or called here.  The function consumes the
unified snapshots:

* ``core_market.pkl.gz`` - columnar ``marketDays`` for the whole market.
* ``market_context.pkl.gz`` - margin, indexDaily, indexValuation, futures and
  fundPortfolio.
* optional ``events.pkl.gz`` - ``topInstByDate`` LHB rows for legacy 5.5.
* optional ``membership.pkl.gz`` - ``industryRecords`` for the as-of Shenwan
  L1 mapping used by legacy 5.2.

Inputs that are not available are reported as missing rather than fabricated:

* 4.2a (index amplitude) needs ``indexDaily`` high/low; it is computed when
  present and stays missing (never fabricated) when absent.
  cannot be computed unless a future context snapshot supplies those fields.
* legacy 5.5 uses the optional events ``topInstByDate`` rows (last
  ``LHB_DAYS``); when events are absent or the covered window is insufficient
  the raw LHB series and 5.5 percentile remain None.
* legacy 5.2 uses the optional membership ``industryRecords`` resolved at
  ``as_of``; when membership is absent it falls back to
  ``stockInfo.industry`` and marks the result as degraded.

The raw percentile mapping returned as ``p`` contains ``None`` for unavailable
observations.  The legacy dashboard used 50 as a display fallback; that
fallback is isolated in ``p_scoring`` and only then fed to
``market_scoring.compute_scores``.  Scores are therefore reproducible legacy
display values, and ``coverage``/``score_coverage`` tell the caller how much
real evidence is behind them.
"""
from __future__ import annotations

import gzip
import math
import pickle
import sys
from bisect import bisect_left, bisect_right
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

try:  # package import
    from .market_scoring import (
        INDICATOR_META,
        compute_scores,
        describe_state,
        market_risk_gate,
    )
except ImportError:  # direct execution from pipeline/
    from market_scoring import (  # type: ignore
        INDICATOR_META,
        compute_scores,
        describe_state,
        market_risk_gate,
    )

SCHEMA_VERSION = "market-aggregation-v1"

# Legacy constants, kept exactly as in scripts/fetch_history.mjs and
# lib/compute_dashboard.mjs.  They are defaults only; rank endpoints are
# always computed from the supplied snapshot date axis.
HISTORY_DAYS = 1000
WARMUP_DAYS = 250
PERCENTILE_WINDOW = 750
LHB_DAYS = min(250, HISTORY_DAYS)
MIN_PERCENTILE_OBS = 10
VALUATION_YEARS = 10
MIN_VALUATION_OBS = 50

INDEX_CODES = ("000300.SH", "000016.SH", "000905.SH", "000852.SH")
FUTURE_PRODUCTS = (
    ("IF", "000300.SH"),
    ("IH", "000016.SH"),
    ("IC", "000905.SH"),
    ("IM", "000852.SH"),
)

# Keys used by market_scoring.compute_scores (the legacy ``p`` object).
LEGACY_P_KEYS = (
    "1.1", "1.2", "1.3", "1.4",
    "2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "2.7",
    "3.1d", "3.1l", "3.2",
    "4.1", "4.2a", "4.2f", "4.3", "4.4", "4.5a",
    "5.1", "5.2", "5.3r", "5.3t", "5.4",
    "6.1pe", "6.1pb",
)
EXTENDED_P_KEYS = LEGACY_P_KEYS + ("1.5", "3.3", "5.5")

# Legacy percentile key -> raw series key for simple one-series percentiles.
PCT_SERIES_BY_KEY = {
    "1.1": "E",
    "1.2": "TO",
    "1.3": "QP",
    "1.4": "Acc",
    "2.1": "adr5",
    "2.2": "m20",
    "2.3": "nhnl20",
    "2.4": "net",
    "2.6": "spread20",
    "2.7": "br20",
    "3.1d": "mbChg20",
    "3.1l": "level",
    "3.2": "mbr5",
    "4.1": "rv20",
    "4.2a": "amp",
    "4.2f": "freq",
    "4.3": "csd5",
    "4.4": "mf20",
    "4.5a": "absStyle20",
    "5.1": "cr10_20",
    "5.2": "maxInd20",
    "5.3r": "rel20",
    "5.3t": "to20",
    "5.4": "basisAvg",
}

# Indicator id -> percentile key(s) used for its display combined percentile.
INDICATOR_PCT_KEYS = {
    "1.1": ("1.1",), "1.2": ("1.2",), "1.3": ("1.3",), "1.4": ("1.4",),
    "1.5": ("1.5",),
    "2.1": ("2.1",), "2.2": ("2.2",), "2.3": ("2.3",), "2.4": ("2.4",),
    "2.5": ("2.5",), "2.6": ("2.6",), "2.7": ("2.7",),
    "3.1": ("3.1l",), "3.2": ("3.2",), "3.3": ("3.3",),
    "4.1": ("4.1",), "4.2": ("4.2a", "4.2f"), "4.3": ("4.3",),
    "4.4": ("4.4",), "4.5": ("4.5a",),
    "5.1": ("5.1",), "5.2": ("5.2",), "5.3": ("5.3r", "5.3t"),
    "5.4": ("5.4",), "5.5": ("5.5",),
    "6.1": ("6.1pe", "6.1pb"),
}

# Indicator id -> raw series displayed in the detail payload.
INDICATOR_RAW_KEYS = {
    "1.1": ("E", "E5"),
    "1.2": ("TO",),
    "1.3": ("QP",),
    "1.4": ("Acc",),
    "1.5": ("amt",),
    "2.1": ("adr5", "adr"),
    "2.2": ("m20", "m60"),
    "2.3": ("nhnl20", "nhnl"),
    "2.4": ("net", "zt", "dt", "zb"),
    "2.5": ("maxBoard", "promotion", "premium", "zbRate"),
    "2.6": ("spread20", "spreadDaily"),
    "2.7": ("br20", "br5"),
    "3.1": ("level", "marginTotal", "mbChg20"),
    "3.2": ("mbr5", "mbr"),
    "3.3": ("n20", "deltaN"),
    "4.1": ("rv20",),
    "4.2": ("amp", "freq"),
    "4.3": ("csd5", "csd"),
    "4.4": ("mf20", "netLarge"),
    "4.5": ("style20", "absStyle20"),
    "5.1": ("cr10_20", "hhi"),
    "5.2": ("maxIndShare", "maxInd20", "topIndustry"),
    "5.3": ("rel20", "to20"),
    "5.4": ("basisAvg",),
    "5.5": ("inst20", "all20", "instDelta"),
    "6.1": ("pe", "pb"),
}
INDICATOR_PRIMARY_RAW = {
    "1.1": "E", "1.2": "TO", "1.3": "QP", "1.4": "Acc", "1.5": "amt",
    "2.1": "adr5", "2.2": "m20", "2.3": "nhnl20", "2.4": "net",
    "2.5": "maxBoard", "2.6": "spread20", "2.7": "br20",
    "3.1": "level", "3.2": "mbr5", "3.3": "deltaN",
    "4.1": "rv20", "4.2": "amp", "4.3": "csd5", "4.4": "mf20",
    "4.5": "style20", "5.1": "cr10_20", "5.2": "maxInd20",
    "5.3": "rel20", "5.4": "basisAvg", "5.5": "inst20", "6.1": "pe",
}

# Human-readable direction of each indicator's percentile.  Actual inversion
# and weighting is enforced by market_scoring.compute_scores.
INDICATOR_INTERPRETATION = {
    "1.1": "分位越高 = 成交额相对前20日均额扩张越强（温度正向）",
    "1.2": "分位越高 = 换手越热（温度/脆弱性正向）",
    "1.3": "分位越高 = 放量上涨日相对放量下跌日越占优（温度正向）",
    "1.4": "分位越高 = 5日均量相对前5日均量加速越明显（温度正向）",
    "1.5": "分位越高 = 当日成交额处于自身历史越高的位置（展示项，不进入 T/H/F/V/R）",
    "2.1": "分位越高 = 上涨家数相对下跌家数越占优（温度正向）",
    "2.2": "分位越高 = 站上20日均线的个股比例越高（温度正向）",
    "2.3": "分位越高 = 60日新高减新低越多（温度正向）",
    "2.4": "分位越高 = 涨停相对跌停越多（温度正向）",
    "2.5": "分位越高 = 连板高度/晋级率/溢价/炸板率综合生态越活跃（温度正向）",
    "2.6": "分位越高 = 等权相对市值加权越强（结构健康正向）",
    "2.7": "分位越高 = 近20日收益为正的个股占比越高（温度正向）",
    "3.1": "分位越高 = 两融余额/自由流通市值水位越高（温度与脆弱性正向）",
    "3.2": "分位越高 = 融资买入额占成交额越高（温度与脆弱性正向）",
    "3.3": "分位越高 = 融资净买入20日累计变化越强（展示/预警项，不进入 T/H/F/V/R）",
    "4.1": "分位越高 = 已实现波动越高（波动与分歧正向）",
    "4.2": "分位越高 = 指数振幅或极端日频率越高（波动与分歧正向）",
    "4.3": "分位越高 = 个股日收益横截面离散度越高（波动与分歧正向）",
    "4.4": "分位越高 = 大单主力20日净流入越强（温度中资金项正向）",
    "4.5": "分位越高 = 小盘/大盘20日风格收益差的绝对值越大（波动与分歧正向）",
    "5.1": "分位越高 = 成交越集中于前10%个股（结构健康反向、脆弱性正向）",
    "5.2": "分位越高 = 单一行业成交占比越高、越拥挤（结构健康反向、脆弱性正向）",
    "5.3": "分位越高 = 核心抱团相对收益/换手越强（结构健康反向、脆弱性正向）",
    "5.4": "分位越高 = 股指期货年化贴水越收敛（温度中资金项正向）",
    "5.5": "分位越高 = 龙虎榜机构席位20日净买入越强（展示项，不进入 T/H/F/V/R）",
    "6.1": "分位越高 = 沪深300 PE/PB 越贵、估值安全垫越薄（估值安全垫反向）",
}

# Series metadata for the raw daily arrays (legacy key names retained).
SERIES_META = {
    "amount": ("全市场成交额", "千元"), "amt": ("全市场成交额", "千元"),
    "fmc": ("全市场自由流通市值合计", "千元"),
    "TO": ("全市场成交额 / 自由流通市值", "比率"),
    "E": ("量能扩张率：当日成交额 / 前20日均额", "倍"),
    "E5": ("5日均量 / 20日均量", "倍"),
    "Acc": ("量能加速度：5日均量相对前5日均量变化率", "比率"),
    "QP": ("近20日放量涨日占比 - 放量跌日占比", "比例(-1..1)"),
    "adr": ("涨跌家数比 (涨-跌)/(涨+跌)", "比例"),
    "adr5": ("ADR 5日均", "比例"),
    "m20": ("收盘站上20日均线个股比例", "比例"),
    "m60": ("收盘站上60日均线个股比例", "比例"),
    "nhnl": ("60日新高家数 - 新低家数（至少250个有效观测）", "只"),
    "nhnl20": ("新高减新低20日累计", "只"),
    "br5": ("近5个有效观测收益为正的个股占比", "比例"),
    "br20": ("近20个有效观测收益为正的个股占比", "比例"),
    "medianRet": ("个股涨跌幅横截面中位数", "%"),
    "ewRet": ("等权平均涨跌幅", "%"),
    "cwRet": ("自由流通市值加权涨跌幅（前一日权重）", "%"),
    "spreadDaily": ("等权 - 市值加权收益", "百分点"),
    "spread20": ("等权 - 市值加权收益20日累计", "百分点"),
    "csd": ("个股涨跌幅横截面标准差（总体）", "%"),
    "csd5": ("横截面标准差5日均", "%"),
    "netLarge": ("超大单+大单净流入合计", "万元"),
    "mf20": ("大单主力20日累计净流入", "万元"),
    "cr10": ("成交额前10%个股成交占比", "比例"),
    "cr10_20": ("成交额前10%占比20日均", "比例"),
    "hhi": ("成交额赫芬达尔指数", "点"),
    "maxIndShare": ("成交占比最高行业占全市场成交比重", "比例"),
    "maxInd20": ("最高行业成交占比20日均", "比例"),
    "topIndustry": ("当日成交占比最高行业名称", "文本"),
    "zt": ("涨停家数（剔除ST）", "只"), "dt": ("跌停家数（剔除ST）", "只"),
    "zb": ("炸板家数（剔除ST）", "只"), "net": ("涨停 - 跌停", "只"),
    "maxBoard": ("最高连板高度", "板"), "lb": ("连板家数（>=2板）", "只"),
    "promotion": ("涨停晋级率", "比例"), "zbRate": ("炸板率", "比例"),
    "premium": ("昨日涨停股今日平均涨跌幅", "%"),
    "marginTotal": ("沪深两市两融余额合计", "元"),
    "marginRzmre": ("沪深两市融资买入额合计", "元"),
    "marginRzche": ("沪深两市融资偿还额合计", "元"),
    "level": ("两融余额 / 自由流通市值", "比例"),
    "mbChg20": ("两融余额20日变化率", "比率"),
    "mbr": ("融资买入额 / 全市场成交额", "%"),
    "mbr5": ("融资买入占比5日均", "%"),
    "mnb": ("融资净买入额", "元"), "n20": ("融资净买入20日累计", "元"),
    "deltaN": ("20日融资净买入累计的20日变化", "元"),
    "logret": ("沪深300日对数收益", "小数"),
    "rv20": ("沪深300 20日年化已实现波动率", "%"),
    "amp": ("沪深300日振幅 (高-低)/昨收", "%"),
    "freq": ("近20日沪深300涨跌幅绝对值>2%的占比", "比例"),
    "style20": ("中证1000 - 沪深300 20日收益差", "百分点"),
    "absStyle20": ("风格分化20日收益差绝对值", "百分点"),
    "basketRet": ("核心抱团篮子当日平均涨跌幅", "%"),
    "basketTO": ("核心抱团篮子成交额 / 自由流通市值", "比例"),
    "basketIdx": ("核心抱团篮子合成净值（按篮子平均收益复利）", "指数"),
    "rel20": ("核心抱团篮子相对沪深300的20日超额", "%"),
    "to20": ("核心抱团篮子换手20日均", "比例"),
    "basisAvg": ("IF/IH/IC/IM主力年化基差均值", "%"),
    "inst20": ("龙虎榜机构席位20日净买入", "元"),
    "all20": ("龙虎榜全部席位20日净买入", "元"),
    "instDelta": ("机构20日净买入的20日变化", "元"),
    "lhbInstNet": ("龙虎榜机构席位当日净买入", "元"),
    "lhbAllNet": ("龙虎榜全部席位当日净买入", "元"),
    "lhbRows": ("龙虎榜去重行数", "只"),
    "pe": ("沪深300 PE_TTM（最近可得日）", "倍"),
    "pb": ("沪深300 PB（最近可得日）", "倍"),
}

# market_scoring.compute_scores arguments, used for coverage diagnostics.
SCORE_INPUT_KEYS = {
    "T": ("1.1", "1.2", "1.3", "1.4", "2.1", "2.2", "2.3", "2.4", "2.5", "2.7",
          "3.1d", "3.2", "4.4", "5.4"),
    "H": ("2.6", "5.1", "5.2", "5.3r", "5.3t"),
    "F": ("1.2", "3.1l", "3.2", "5.1", "5.2", "5.3r", "5.3t"),
    "V": ("6.1pe", "6.1pb"),
    "R": ("4.1", "4.2a", "4.2f", "4.3", "4.5a"),
}

LIMITATIONS = (
    "4.2a 振幅：依赖 market_context.indexDaily 的 high/low；字段提供时正常计算，"
    "缺失时该分项保持 None，不用收盘价或区间收益伪造振幅。",
    "5.5 龙虎榜：需要可选的 events 快照 topInstByDate（按 core 最近 LHB_DAYS 个交易日）；"
    "events 缺失或覆盖不足时对应原始序列与 5.5 分位保持 None，不填充 50。",
    "5.2 行业拥挤度：优先用可选 membership 的 industryRecords 按 asOf 解析申万 L1 当前成分；"
    "membership 缺失或无 asOf 当日有效记录时回退 stockInfo.industry，并在 meta/coverage 标注 degraded。",
    "股票池是 core_market.marketDays 中出现的沪深A股代码并集；只有 daily_basic 而没有 daily "
    "行的股票不存在于统一快照，无法加入旧版的全市场自由流通市值合计。",
    "成交额、换手、涨跌家数等仅使用 amount>0 的可交易行；旧 Node 仅跳过 amount<0，"
    "显式零成交/停牌行在旧口径下会被计入。本模块按统一数据字典将其排除，避免抬高成交广度。",
    "统一 core_market 不保存 pct_chg；本模块用 close/pre_close 推导涨跌幅，"
    "与旧 Tushare pct_chg 字段在舍入上可能有极小差异。",
    "指数对数收益在 indexDaily 提供 pre_close 时优先使用 close/pre_close；否则使用 pct_chg "
    "反推。4.2a 仅在 high/low 可用时计算。",
    "T/H/F/V/R 由 market_scoring.compute_scores(p_scoring) 计算；p_scoring 是旧 dashboard "
    "展示层：缺失分位回退 50。原始 p 不做该回退，score_coverage 标明真实输入覆盖率。",
    "nhnl 在个股不足250个有效观测时为0（旧循环口径），不是缺失；warmup_complete "
    "标识是否达到250日预热。",
    "本模块不调用 Tushare、不发起网络请求、不读取/修改旧三个看板。",
)


# ---------------------------------------------------------------------------
# Small numerical helpers (legacy semantics)
# ---------------------------------------------------------------------------
def _finite(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number)


def _num(value: Any, default: float = float("nan")) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _js_round(value: float) -> int:
    """JavaScript Math.round for non-negative values (ties round up)."""
    return int(math.floor(value + 0.5))


def _as_float(values: Iterable[Any]) -> np.ndarray:
    return np.asarray(
        [np.nan if value is None else _num(value) for value in values],
        dtype=float,
    )


def _to_python(values: Iterable[Any]) -> list:
    return [None if not _finite(value) else float(value) for value in values]


def rolling_mean(values: Sequence[Any], window: int) -> list:
    """Legacy rollingMean: requires index >= window-1, means finite values."""
    arr = _as_float(values)
    out: list = [None] * array_len(arr)
    if window <= 0:
        return out
    for i in range(window - 1, len(arr)):
        window_values = arr[i - window + 1:i + 1]
        window_values = window_values[np.isfinite(window_values)]
        if window_values.size:
            out[i] = float(window_values.mean())
    return out


def rolling_sum(values: Sequence[Any], window: int) -> list:
    """Legacy rollingSum: all window values must be finite."""
    arr = _as_float(values)
    out: list = [None] * array_len(arr)
    if window <= 0:
        return out
    for i in range(window - 1, len(arr)):
        window_values = arr[i - window + 1:i + 1]
        if np.isfinite(window_values).all():
            out[i] = float(window_values.sum())
    return out


def rolling_std(values: Sequence[Any], window: int) -> list:
    """Legacy rollingStd: sample standard deviation, all window finite."""
    arr = _as_float(values)
    out: list = [None] * array_len(arr)
    if window <= 0:
        return out
    for i in range(window - 1, len(arr)):
        window_values = arr[i - window + 1:i + 1]
        if np.isfinite(window_values).all():
            out[i] = float(np.std(window_values, ddof=1))
    return out


def array_len(values: Sequence[Any]) -> int:
    return len(values)


def rolling_percentile(
    values: Sequence[Any],
    window: int = PERCENTILE_WINDOW,
    min_observations: int = MIN_PERCENTILE_OBS,
) -> list:
    """Legacy percentileAt: rank of current value in trailing window.

    The window includes the current observation, ignores non-finite values,
    uses ``v <= current`` and returns None when fewer than
    ``min_observations`` finite values or the current value are available.
    """
    arr = _as_float(values)
    out: list = [None] * array_len(arr)
    for i in range(len(arr)):
        current = arr[i]
        if not math.isfinite(float(current)):
            continue
        start = max(0, i - window + 1)
        window_values = arr[start:i + 1]
        window_values = window_values[np.isfinite(window_values)]
        count = int(window_values.size)
        if count < min_observations:
            continue
        rank = int(np.sum(window_values <= current))
        out[i] = float(rank / count * 100.0)
    return out


def window_finite_count(values: Sequence[Any], window: int) -> int:
    arr = _as_float(values)
    if arr.size == 0:
        return 0
    start = max(0, len(arr) - window)
    return int(np.isfinite(arr[start:]).sum())


def _ten_years_before(ymd: str) -> str:
    """Mirror JS setUTCFullYear(-10) date arithmetic as YYYYMMDD."""
    year, month, day = int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8])
    try:
        previous = date(year - VALUATION_YEARS, month, day)
    except ValueError:
        # 29 Feb in a target non-leap year normalizes to 1 Mar, matching JS.
        previous = date(year - VALUATION_YEARS, 3, 1)
    return previous.strftime("%Y%m%d")


def _align_numeric(mapping: Mapping[str, Any], dates: Sequence[str]) -> list:
    return [_to_python([mapping.get(day)])[0] for day in dates]


def _align_text(mapping: Mapping[str, Any], dates: Sequence[str]) -> list:
    out = []
    for day in dates:
        value = mapping.get(day)
        if value is None:
            out.append(None)
        else:
            try:
                if pd.isna(value):
                    out.append(None)
                    continue
            except (TypeError, ValueError):
                pass
            out.append(str(value))
    return out


# ---------------------------------------------------------------------------
# Snapshot loading / alignment
# ---------------------------------------------------------------------------
def _read_pickle_gz(path: str | Path) -> dict:
    with gzip.open(path, "rb") as handle:
        return pickle.load(handle)


def load_core_market(path: str | Path) -> dict:
    """Load a unified core_market snapshot (read-only)."""
    return _read_pickle_gz(path)


def load_market_context(path: str | Path) -> dict:
    """Load a unified market_context snapshot (read-only)."""
    return _read_pickle_gz(path)


def load_events_snapshot(path: str | Path) -> dict:
    """Load a unified events snapshot (topInstByDate etc., read-only)."""
    return _read_pickle_gz(path)


def load_membership_snapshot(path: str | Path) -> dict:
    """Load a unified membership snapshot (industryRecords, read-only)."""
    return _read_pickle_gz(path)


def _snapshot_dates(core: Mapping[str, Any]) -> list[str]:
    market_days = core.get("marketDays") or {}
    if not market_days:
        raise ValueError("core_market snapshot has no marketDays")
    meta_dates = (core.get("meta") or {}).get("dates")
    if meta_dates:
        dates = sorted(str(day) for day in meta_dates if str(day) in market_days)
    else:
        dates = sorted(str(day) for day in market_days)
    if not dates:
        raise ValueError("core_market marketDays has no usable dates")
    return dates


def _coerce_snapshot(value: Any, label: str) -> Any:
    """Accept an in-memory mapping or a pickle.gz path for optional inputs."""
    if value is None or isinstance(value, Mapping):
        return value
    if isinstance(value, (str, Path)):
        return _read_pickle_gz(value)
    raise TypeError(f"{label} must be a mapping or a pickle.gz path")


def _ymd_key(value: Any) -> str:
    text = str(value or "").strip()
    return text[:8] if len(text) >= 8 and text[:8].isdigit() else ""


def _is_date_key_map(value: Any) -> bool:
    if not isinstance(value, Mapping) or not value:
        return False
    return all(
        len(str(key)) >= 8 and str(key)[:8].isdigit() for key in value
    )


def _resolve_lhb_snapshot(
    events: Mapping[str, Any] | None,
    context: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any] | None, list[str], str | None, bool, dict]:
    """Find topInstByDate from events, context.lhb, context.events or context.

    Returns ``(top_inst_by_date, event_dates, source, provided, meta)``.
    ``provided`` is True when an events-like input was supplied even if its
    topInstByDate payload is empty; this lets callers distinguish "not
    supplied" from "supplied but no usable rows".
    """

    def unpack(candidate: Any, source: str) -> tuple | None:
        if not isinstance(candidate, Mapping):
            return None
        if "topInstByDate" in candidate and isinstance(candidate["topInstByDate"], Mapping):
            meta = candidate.get("meta") or {}
            top = {str(key): value for key, value in candidate["topInstByDate"].items()}
            event_dates = [str(day) for day in (meta.get("eventDates") or [])]
            return top, event_dates, source, True, meta
        if _is_date_key_map(candidate):
            top = {str(key): value for key, value in candidate.items()}
            return top, sorted(top), source, True, {}
        return None

    if events is not None:
        unpacked = unpack(events, "events")
        if unpacked is not None:
            return unpacked
        # An events snapshot supplied without topInstByDate is "provided" but
        # contributes no usable rows.
        meta = events.get("meta") if isinstance(events, Mapping) else {}
        return None, [], "events", True, dict(meta or {})

    if isinstance(context, Mapping):
        direct = context.get("topInstByDate")
        if isinstance(direct, Mapping):
            top = {str(key): value for key, value in direct.items()}
            return top, sorted(top), "context.topInstByDate", True, {}
        for key in ("lhb", "events"):
            candidate = context.get(key)
            if candidate is None:
                continue
            unpacked = unpack(candidate, f"context.{key}")
            if unpacked is not None:
                return unpacked
    return None, [], None, False, {}


def _build_lhb_series(
    events: Mapping[str, Any] | None,
    context: Mapping[str, Any] | None,
    dates: Sequence[str],
    lhb_days: int,
) -> tuple[dict[str, list], dict]:
    """Port getTopInst + d.inst20/all20/instDelta from fetch_history.mjs.

    Only the last ``lhb_days`` core dates are allowed to populate raw LHB
    values, mirroring ``lhbStart = N - LHB_DAYS``.  A date without a
    ``topInstByDate`` key is real missing data (None), not zero.  A date with
    an empty payload is a genuine zero-event session, matching the legacy
    dedupe loop's zero totals.
    """
    n = len(dates)
    top_map, event_dates, source, provided, snapshot_meta = _resolve_lhb_snapshot(events, context)
    out: dict[str, list] = {
        "lhbInstNet": [None] * n,
        "lhbAllNet": [None] * n,
        "lhbRows": [None] * n,
        "inst20": [None] * n,
        "all20": [None] * n,
        "instDelta": [None] * n,
    }
    info: dict[str, Any] = {
        "provided": bool(provided),
        "source": source,
        "snapshotMeta": dict(snapshot_meta or {}),
        "eventDates": list(event_dates),
        "lhbDays": int(lhb_days),
        "requiredDates": 0,
        "coveredDates": 0,
        "dateCoverage": 0.0,
        "rawDates": 0,
        "inst20Finite": 0,
        "all20Finite": 0,
        "instDeltaFinite": 0,
        "status": "missing",
        "reason": None,
    }
    if lhb_days <= 0:
        info.update({"status": "disabled", "reason": "lhb_days <= 0"})
        return out, info

    required_dates = list(dates[-min(int(lhb_days), n):])
    info["requiredDates"] = len(required_dates)
    if not provided:
        info["reason"] = "未提供 events 快照（topInstByDate）"
        return out, info
    if top_map is None:
        info["reason"] = "events 快照中没有 topInstByDate"
        return out, info

    date_index = {day: index for index, day in enumerate(dates)}
    covered = 0
    for day in required_dates:
        if day not in top_map:
            continue
        by_code = top_map.get(day)
        if not isinstance(by_code, Mapping):
            continue
        seen: set[tuple] = set()
        inst_net = 0.0
        all_net = 0.0
        unique_rows = 0
        for code, rows in by_code.items():
            code = str(code)
            if not code.endswith((".SH", ".SZ")):
                continue
            if isinstance(rows, Mapping):
                rows = [rows]
            for row in rows or []:
                if not isinstance(row, Mapping):
                    continue
                exalter = str(row.get("exalter") or "")
                buy = _num(row.get("buy"), 0.0)
                sell = _num(row.get("sell"), 0.0)
                net = _num(row.get("net_buy"), buy - sell)
                # Legacy key: code|exalter|buy|sell|net.  A tuple is the same
                # dedupe key without float-to-string formatting noise.
                dedupe_key = (code, exalter, buy, sell, net)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                unique_rows += 1
                all_net += net
                if "机构专用" in exalter:
                    inst_net += net
        index = date_index[day]
        out["lhbInstNet"][index] = float(inst_net)
        out["lhbAllNet"][index] = float(all_net)
        out["lhbRows"][index] = float(unique_rows)
        covered += 1

    out["inst20"] = rolling_sum(out["lhbInstNet"], 20)
    out["all20"] = rolling_sum(out["lhbAllNet"], 20)
    inst_delta: list = [None] * n
    for i in range(20, n):
        current, prior = out["inst20"][i], out["inst20"][i - 20]
        if _finite(current) and _finite(prior):
            inst_delta[i] = float(current) - float(prior)
    out["instDelta"] = inst_delta

    info.update({
        "coveredDates": covered,
        "rawDates": covered,
        "dateCoverage": (covered / len(required_dates)) if required_dates else 0.0,
        "inst20Finite": sum(1 for value in out["inst20"] if _finite(value)),
        "all20Finite": sum(1 for value in out["all20"] if _finite(value)),
        "instDeltaFinite": sum(1 for value in out["instDelta"] if _finite(value)),
    })
    if covered == 0:
        info["status"] = "missing"
        info["reason"] = "events.topInstByDate 与 core 最近窗口没有重叠日期"
    elif covered < len(required_dates):
        info["status"] = "partial"
        info["reason"] = (
            f"events.topInstByDate 仅覆盖最近窗口 {covered}/{len(required_dates)} 个交易日"
        )
    else:
        info["status"] = "complete"
        info["reason"] = None
    return out, info


def _resolve_industry_map(
    core: Mapping[str, Any],
    membership: Mapping[str, Any] | None,
    as_of: str,
) -> tuple[dict[str, str], dict]:
    """Resolve the as-of Shenwan L1 map from membership.industryRecords.

    Active records satisfy ``in_date <= as_of`` and
    ``out_date is empty or out_date > as_of``.  If membership is absent or has
    no active record at ``as_of``, fall back to ``stockInfo.industry`` and mark
    the result as degraded.
    """
    stock_info = core.get("stockInfo") or {}
    proxy = {
        str(code): str((info or {}).get("industry") or "")
        for code, info in stock_info.items()
    }
    info: dict[str, Any] = {
        "source": "stockInfo.industry_fallback",
        "degraded": True,
        "asOf": as_of,
        "membershipProvided": membership is not None,
        "records": 0,
        "eligibleRecords": 0,
        "activeStocks": 0,
        "mappedStocks": sum(1 for value in proxy.values() if value),
        "stockInfoStocks": len(proxy),
        "conceptDates": 0,
        "reason": None,
    }
    if not isinstance(membership, Mapping):
        info["reason"] = "未提供 membership，回退 stockInfo.industry"
        return proxy, info

    records = list(membership.get("industryRecords") or [])
    concepts = membership.get("conceptMembersRecent")
    info["records"] = len(records)
    info["conceptDates"] = len(concepts) if isinstance(concepts, Mapping) else 0
    active: dict[str, tuple[tuple, str]] = {}
    eligible = 0
    for position, row in enumerate(records):
        if not isinstance(row, Mapping):
            continue
        code = str(row.get("ts_code") or "")
        if not code.endswith((".SH", ".SZ")):
            continue
        l1_name = str(row.get("l1_name") or "")
        if not l1_name:
            continue
        eligible += 1
        in_date = _ymd_key(row.get("in_date"))
        out_date = _ymd_key(row.get("out_date"))
        if in_date and in_date > as_of:
            continue
        if out_date and out_date <= as_of:
            continue
        rank = (in_date or "00000000", 1 if str(row.get("is_new")) == "Y" else 0, position)
        previous = active.get(code)
        if previous is None or rank > previous[0]:
            active[code] = (rank, l1_name)
    info["eligibleRecords"] = eligible
    info["activeStocks"] = len(active)
    if active:
        mapping = {code: l1_name for code, (_rank, l1_name) in active.items()}
        info.update({
            "source": "membership.industryRecords",
            "degraded": False,
            "mappedStocks": len(mapping),
            "reason": None,
        })
        return mapping, info
    info["reason"] = "membership.industryRecords 在 asOf 当日没有有效记录，回退 stockInfo.industry"
    return proxy, info


# ---------------------------------------------------------------------------
# Core market daily frame and raw aggregates
# ---------------------------------------------------------------------------
_DAILY_COLUMNS = (
    "open", "high", "low", "close", "pre_close", "vol", "amount", "adj_factor",
    "turnover_rate_f", "free_share", "float_share", "circ_mv", "total_mv",
    "pe_ttm", "pb", "moneyflow_net_large",
)


def _build_daily_frame(core: Mapping[str, Any], dates: Sequence[str]) -> pd.DataFrame:
    market_days = core["marketDays"]
    blocks = []
    for day in dates:
        block = market_days.get(day)
        if block is None or not block.get("codes"):
            continue
        frame = pd.DataFrame({
            "ts_code": [str(code) for code in block["codes"]],
            "trade_date": day,
        })
        for column in _DAILY_COLUMNS:
            if column in block and block[column] is not None:
                frame[column] = np.asarray(block[column])
        blocks.append(frame)
    if not blocks:
        raise ValueError("core_market marketDays has no rows with codes")
    daily = pd.concat(blocks, ignore_index=True, sort=False)
    for column in _DAILY_COLUMNS:
        if column not in daily.columns:
            daily[column] = np.nan
        daily[column] = pd.to_numeric(daily[column], errors="coerce")
    daily["amount"] = daily["amount"].fillna(0.0)
    # Legacy only allows Shanghai/Shenzhen stocks.
    daily = daily[daily["ts_code"].str.endswith((".SH", ".SZ"))].copy()
    daily = daily.sort_values(["trade_date", "ts_code"], kind="mergesort").reset_index(drop=True)

    close = daily["close"]
    pre_close = daily["pre_close"]
    daily["pct"] = np.nan
    valid_pct = (close > 0) & (pre_close > 0)
    daily.loc[valid_pct, "pct"] = (close[valid_pct] / pre_close[valid_pct] - 1.0) * 100.0
    free_share = daily["free_share"].where(daily["free_share"] > 0, daily["float_share"])
    daily["row_fmc"] = np.nan
    valid_fmc = (close > 0) & (free_share > 0)
    daily.loc[valid_fmc, "row_fmc"] = close[valid_fmc] * free_share[valid_fmc] * 10.0
    # amount>0 distinguishes a traded session from an explicit suspension row.
    daily["tradable"] = (close > 0) & (daily["amount"] > 0)
    return daily


def _stock_history_aggregates(
    daily: pd.DataFrame, dates: Sequence[str]
) -> dict[str, list]:
    """Broadth series requiring per-stock observation history."""
    n = len(dates)
    empty = [None] * n
    result = {
        "m20": list(empty), "m60": list(empty), "br5": list(empty),
        "br20": list(empty), "nhnl": list(empty),
    }
    valid = daily["tradable"] & (daily["close"] > 0) & (daily["adj_factor"] > 0)
    history = daily.loc[
        valid, ["trade_date", "ts_code", "close", "adj_factor"]
    ].copy()
    if history.empty:
        return result
    history["adj_close"] = history["close"] * history["adj_factor"]
    history["obs"] = history.groupby("ts_code", sort=False).cumcount() + 1
    grouped = history.groupby("ts_code", sort=False)["adj_close"]

    history["ma20"] = grouped.transform(
        lambda series: series.rolling(20, min_periods=20).mean()
    )
    history["ma60"] = history.groupby("ts_code", sort=False)["adj_close"].transform(
        lambda series: series.rolling(60, min_periods=60).mean()
    )
    history["p5"] = history.groupby("ts_code", sort=False)["adj_close"].shift(5)
    history["p20"] = history.groupby("ts_code", sort=False)["adj_close"].shift(20)
    history["m20_valid"] = history["obs"] >= 20
    history["m20_above"] = history["m20_valid"] & (history["adj_close"] > history["ma20"])
    history["m60_valid"] = history["obs"] >= 60
    history["m60_above"] = history["m60_valid"] & (history["adj_close"] > history["ma60"])
    history["br5_valid"] = (history["obs"] >= 6) & (history["p5"] > 0)
    history["br5_pos"] = history["br5_valid"] & (history["adj_close"] > history["p5"])
    history["br20_valid"] = (history["obs"] >= 21) & (history["p20"] > 0)
    history["br20_pos"] = history["br20_valid"] & (history["adj_close"] > history["p20"])

    max250 = history.groupby("ts_code", sort=False)["adj_close"].transform(
        lambda series: series.rolling(250, min_periods=250).max()
    )
    min250 = history.groupby("ts_code", sort=False)["adj_close"].transform(
        lambda series: series.rolling(250, min_periods=250).min()
    )
    qualified = history["obs"] >= 250
    history["nh"] = qualified & (history["adj_close"] >= max250)
    history["nl"] = qualified & ~history["nh"] & (history["adj_close"] <= min250)

    aggregated = history.groupby("trade_date").agg(
        m20_valid=("m20_valid", "sum"),
        m20_above=("m20_above", "sum"),
        m60_valid=("m60_valid", "sum"),
        m60_above=("m60_above", "sum"),
        br5_valid=("br5_valid", "sum"),
        br5_pos=("br5_pos", "sum"),
        br20_valid=("br20_valid", "sum"),
        br20_pos=("br20_pos", "sum"),
        nh=("nh", "sum"),
        nl=("nl", "sum"),
    )

    def ratio(row: Any, numerator: str, denominator: str) -> Any:
        den = float(row[denominator])
        return float(row[numerator]) / den if den > 0 else None

    maps = {key: {} for key in result}
    for day, row in aggregated.iterrows():
        maps["m20"][day] = ratio(row, "m20_above", "m20_valid")
        maps["m60"][day] = ratio(row, "m60_above", "m60_valid")
        maps["br5"][day] = ratio(row, "br5_pos", "br5_valid")
        maps["br20"][day] = ratio(row, "br20_pos", "br20_valid")
        maps["nhnl"][day] = float(row["nh"]) - float(row["nl"])
    for key in result:
        result[key] = _align_numeric(maps[key], dates)
    return result


def _limit_series(
    core: Mapping[str, Any],
    daily: pd.DataFrame,
    dates: Sequence[str],
) -> dict[str, list]:
    """Port getLimitStats + premium loop from fetch_history.mjs."""
    n = len(dates)
    stock_info = core.get("stockInfo") or {}

    def is_st(code: str) -> bool:
        name = str((stock_info.get(code) or {}).get("name") or "")
        return "ST" in name.upper()

    per_day: dict[str, dict] = {}
    for day in dates:
        block = core["marketDays"].get(day) or {}
        limits = block.get("limits") or {}
        up: set[str] = set()
        down = 0
        broken = 0
        rows = 0
        if isinstance(limits, Mapping):
            for code, entries in limits.items():
                code = str(code)
                if not code.endswith((".SH", ".SZ")) or is_st(code):
                    continue
                if isinstance(entries, Mapping):
                    entries = [entries]
                for entry in entries or []:
                    rows += 1
                    entry = entry or {}
                    flag = str(entry.get("limit") or "")
                    if flag == "U":
                        up.add(code)
                    elif flag == "D":
                        down += 1
                    elif flag == "Z":
                        broken += 1
        per_day[day] = {"U": up, "D": down, "Z": broken, "rows": rows}

    zt_map: dict[str, Any] = {}
    dt_map: dict[str, Any] = {}
    zb_map: dict[str, Any] = {}
    max_board_map: dict[str, Any] = {}
    lb_map: dict[str, Any] = {}
    promotion_map: dict[str, Any] = {}
    zb_rate_map: dict[str, Any] = {}
    prev_up: set[str] = set()
    prev_streak: dict[str, int] = {}
    for day in dates:
        data = per_day[day]
        cur_up = data["U"]
        cur_streak: dict[str, int] = {}
        max_board = 0
        lb = 0
        for code in cur_up:
            streak = prev_streak.get(code, 0) + 1
            cur_streak[code] = streak
            max_board = max(max_board, streak)
            if streak >= 2:
                lb += 1
        promotion = 0.0
        if prev_up:
            promotion = len(prev_up & cur_up) / len(prev_up)
        zt = len(cur_up)
        dt = int(data["D"])
        zb = int(data["Z"])
        zb_rate = zb / (zt + zb) if zt + zb > 0 else 0.0
        zt_map[day] = float(zt)
        dt_map[day] = float(dt)
        zb_map[day] = float(zb)
        max_board_map[day] = float(max_board)
        lb_map[day] = float(lb)
        promotion_map[day] = float(promotion)
        zb_rate_map[day] = float(zb_rate)
        prev_up = cur_up
        prev_streak = cur_streak

    # Premium: previous day's limit-up set, current-day pct.
    ret = daily.loc[
        daily["tradable"] & np.isfinite(daily["pct"]), ["trade_date", "ts_code", "pct"]
    ]
    needed: list[tuple[str, str]] = []
    for i in range(1, n):
        for code in per_day[dates[i - 1]]["U"]:
            needed.append((dates[i], code))
    premium_map: dict[str, Any] = {}
    if needed:
        needed_frame = pd.DataFrame(needed, columns=["trade_date", "ts_code"]).drop_duplicates()
        merged = needed_frame.merge(ret, on=["trade_date", "ts_code"], how="left")
        grouped = merged.groupby("trade_date")["pct"].mean()
        premium_map = {day: (_num(value) if _finite(value) else None)
                       for day, value in grouped.items()}
    premium = []
    for i, day in enumerate(dates):
        if i == 0:
            premium.append(0.0)
        else:
            value = premium_map.get(day)
            premium.append(float(value) if _finite(value) else 0.0)

    zt = _align_numeric(zt_map, dates)
    dt = _align_numeric(dt_map, dates)
    return {
        "zt": zt,
        "dt": dt,
        "zb": _align_numeric(zb_map, dates),
        "maxBoard": _align_numeric(max_board_map, dates),
        "lb": _align_numeric(lb_map, dates),
        "promotion": _align_numeric(promotion_map, dates),
        "zbRate": _align_numeric(zb_rate_map, dates),
        "premium": premium,
        "net": [None if a is None or b is None else a - b for a, b in zip(zt, dt)],
    }


def _margin_series(context: Mapping[str, Any] | None, dates: Sequence[str]) -> dict:
    """Port getMarginSeries with SSE+SZSE completeness and carry-forward."""
    n = len(dates)
    rows = list((context or {}).get("margin") or [])
    by_date: dict[str, dict[str, dict[str, float]]] = {}
    for row in rows:
        exchange = str(row.get("exchange_id") or "")
        if exchange not in ("SSE", "SZSE"):
            continue
        day = str(row.get("trade_date") or "")
        by_date.setdefault(day, {})[exchange] = {
            "rzye": _num(row.get("rzye"), 0.0),
            "rzmre": _num(row.get("rzmre"), 0.0),
            "rzche": _num(row.get("rzche"), 0.0),
            "rqye": _num(row.get("rqye"), 0.0),
            "rzrqye": _num(row.get("rzrqye"), 0.0),
        }

    total = [None] * n
    rzye = [None] * n
    rzmre = [None] * n
    rzche = [None] * n
    rqye = [None] * n
    lag: list[bool] = [False] * n
    last_complete: dict[str, Any] | None = None
    latest_complete = None
    for i, day in enumerate(dates):
        day_rows = by_date.get(day) or {}
        sse = day_rows.get("SSE")
        szse = day_rows.get("SZSE")
        if sse is not None and szse is not None:
            last_complete = {
                "total": (sse["rzrqye"] + szse["rzrqye"]),
                "rzye": sse["rzye"] + szse["rzye"],
                "rzmre": sse["rzmre"] + szse["rzmre"],
                "rzche": sse["rzche"] + szse["rzche"],
                "rqye": sse["rqye"] + szse["rqye"],
            }
            latest_complete = day
            lag[i] = False
        if last_complete is not None:
            total[i] = last_complete["total"]
            rzye[i] = last_complete["rzye"]
            rzmre[i] = last_complete["rzmre"]
            rzche[i] = last_complete["rzche"]
            rqye[i] = last_complete["rqye"]
            if not (sse is not None and szse is not None):
                lag[i] = True
        else:
            lag[i] = True
    return {
        "total": total,
        "rzye": rzye,
        "rzmre": rzmre,
        "rzche": rzche,
        "rqye": rqye,
        "lag": lag,
        "latestComplete": latest_complete,
    }


def _build_index_series(
    context: Mapping[str, Any] | None, dates: Sequence[str], codes: Sequence[str] = INDEX_CODES
) -> tuple[dict[str, dict[str, list]], dict]:
    """Align indexDaily rows to the core date axis and derive index metrics."""
    index_daily = (context or {}).get("indexDaily") or {}
    out: dict[str, dict[str, list]] = {}
    missing_fields: dict[str, list[str]] = {}
    for code in codes:
        rows = list(index_daily.get(code) or [])
        by_date = {str(row.get("trade_date")): row for row in rows}
        close: list = []
        pct_chg: list = []
        high: list = []
        low: list = []
        pre_close: list = []
        for day in dates:
            row = by_date.get(day)
            if row is None:
                close.append(None)
                pct_chg.append(None)
                high.append(None)
                low.append(None)
                pre_close.append(None)
                continue
            close.append(_to_python([row.get("close")])[0])
            pct_chg.append(_to_python([row.get("pct_chg")])[0])
            high.append(_to_python([row.get("high")])[0])
            low.append(_to_python([row.get("low")])[0])
            pre_close.append(
                _to_python([row.get("pre_close", row.get("preClose"))])[0]
            )

        # Fill pct_chg from previous close when the snapshot omitted pct_chg.
        for i in range(len(dates)):
            if pct_chg[i] is None and i > 0 and close[i] is not None and close[i - 1]:
                pct_chg[i] = (close[i] / close[i - 1] - 1.0) * 100.0

        logret: list = [None] * len(dates)
        for i in range(len(dates)):
            current = close[i]
            previous = pre_close[i]
            if current and current > 0 and previous and previous > 0:
                logret[i] = math.log(current / previous)
            elif current and current > 0 and pct_chg[i] is not None and pct_chg[i] > -100:
                logret[i] = math.log(1.0 + pct_chg[i] / 100.0)
            elif i > 0 and current and current > 0 and close[i - 1] and close[i - 1] > 0:
                logret[i] = math.log(current / close[i - 1])

        amp: list = [None] * len(dates)
        for i in range(len(dates)):
            h, l = high[i], low[i]
            if not (h and l and h > 0 and l > 0):
                continue
            reference = pre_close[i]
            if not (reference and reference > 0):
                if close[i] and pct_chg[i] is not None and pct_chg[i] > -100:
                    reference = close[i] / (1.0 + pct_chg[i] / 100.0)
                elif i > 0 and close[i - 1] and close[i - 1] > 0:
                    reference = close[i - 1]
            if reference and reference > 0:
                amp[i] = (h - l) / reference * 100.0

        missing = []
        if not any(value is not None for value in high):
            missing.append("high")
        if not any(value is not None for value in low):
            missing.append("low")
        if missing:
            missing_fields[code] = missing
        out[code] = {
            "close": close,
            "pct_chg": pct_chg,
            "high": high,
            "low": low,
            "pre_close": pre_close,
            "logret": logret,
            "amp": amp,
        }
    return out, {"missingFields": missing_fields}


def _build_valuation_series(
    context: Mapping[str, Any] | None, dates: Sequence[str]
) -> tuple[dict[str, list], dict]:
    """Port getValuationSeries + valuationPercentileAt (10-year window)."""
    n = len(dates)
    rows = list((context or {}).get("indexValuation") or [])
    clean: list[tuple[str, float, float]] = []
    for row in rows:
        day = str(row.get("trade_date") or row.get("date") or "")
        pe = _num(row.get("pe_ttm", row.get("pe")))
        pb = _num(row.get("pb"))
        if day and _finite(pe) and _finite(pb) and pe > 0 and pb > 0:
            clean.append((day, pe, pb))
    clean.sort(key=lambda item: item[0])
    val_dates = [item[0] for item in clean]
    val_pe = np.asarray([item[1] for item in clean], dtype=float)
    val_pb = np.asarray([item[2] for item in clean], dtype=float)

    pe_current: list = [None] * n
    pb_current: list = [None] * n
    pe_pct: list = [None] * n
    pb_pct: list = [None] * n
    for i, day in enumerate(dates):
        hi = bisect_right(val_dates, day)
        if hi == 0:
            continue
        row = hi - 1
        pe_current[i] = float(val_pe[row])
        pb_current[i] = float(val_pb[row])
        lo = bisect_left(val_dates, _ten_years_before(day))
        window_pe = val_pe[lo:hi]
        window_pb = val_pb[lo:hi]
        if window_pe.size >= MIN_VALUATION_OBS:
            pe_pct[i] = float(np.sum(window_pe <= pe_current[i]) / window_pe.size * 100.0)
            pb_pct[i] = float(np.sum(window_pb <= pb_current[i]) / window_pb.size * 100.0)
    meta = {
        "rows": len(clean),
        "start": val_dates[0] if val_dates else None,
        "end": val_dates[-1] if val_dates else None,
        "years": VALUATION_YEARS,
        "minObservations": MIN_VALUATION_OBS,
    }
    return {
        "pe": pe_current,
        "pb": pb_current,
        "pePercentile": pe_pct,
        "pbPercentile": pb_pct,
    }, meta


def _build_fund_basket(
    context: Mapping[str, Any] | None, daily: pd.DataFrame, dates: Sequence[str]
) -> dict:
    """Port getFundBasket and its free-float-top50 fallback."""
    fund = (context or {}).get("fundPortfolio") or {}
    rows = list(fund.get("rows") or [])
    period = fund.get("period")
    aggregate: dict[str, float] = {}
    for row in rows:
        code = str(row.get("symbol") or row.get("stock_code") or row.get("ts_code") or "")
        if not code.endswith((".SH", ".SZ")):
            continue
        mkv = _num(row.get("mkv"), 0.0)
        if not _finite(mkv) or mkv <= 0:
            continue
        aggregate[code] = aggregate.get(code, 0.0) + float(mkv)
    if aggregate:
        top = sorted(aggregate.items(), key=lambda item: item[1], reverse=True)[:50]
        if period:
            period = str(period)
            quarter = (int(period[4:6]) - 1) // 3 + 1
            label = f"{period[:4]}Q{quarter}公募重仓市值前50"
        else:
            label = "公募重仓市值前50"
        return {
            "period": str(period) if period else None,
            "source": "fund_portfolio",
            "label": label,
            "codes": [code for code, _ in top],
            "holdings": [{"code": code, "mkv": value} for code, value in top],
            "rows": len(rows),
        }

    # Legacy fallback: free-float market cap top50 on the last snapshot date.
    last_day = dates[-1]
    day_rows = daily.loc[daily["trade_date"] == last_day]
    candidates: list[tuple[str, float]] = []
    for _, row in day_rows.iterrows():
        close = _num(row.get("close"))
        free = _num(row.get("free_share"))
        if not (free > 0):
            free = _num(row.get("float_share"))
        if close > 0 and free > 0 and _finite(close * free):
            candidates.append((str(row["ts_code"]), close * free))
    candidates.sort(key=lambda item: item[1], reverse=True)
    top = candidates[:50]
    return {
        "period": str(period) if period else last_day,
        "source": "fallback_market_cap",
        "label": "自由流通市值前50（fallback）",
        "codes": [code for code, _ in top],
        "holdings": [{"code": code, "mkv": value} for code, value in top],
        "rows": len(day_rows),
    }


def _build_futures_basis(
    context: Mapping[str, Any] | None,
    dates: Sequence[str],
    index_series: Mapping[str, Mapping[str, list]],
) -> dict:
    """Port getFuturesBasis: annualized basis by product and their average."""
    futures = (context or {}).get("futures") or {}
    basic = list(futures.get("basic") or [])
    mapping = futures.get("mapping") or {}
    daily = futures.get("daily") or {}
    delist: dict[str, str] = {}
    for row in basic:
        code = str(row.get("ts_code") or "")
        delist_date = row.get("delist_date")
        if code and delist_date:
            delist[code] = str(delist_date)
    date_set = set(dates)
    product_maps: dict[str, dict[str, str]] = {}
    for product, _spot in FUTURE_PRODUCTS:
        product_rows = mapping.get(product) or []
        if isinstance(product_rows, Mapping):
            product_rows = [
                {"trade_date": day, "mapping_ts_code": code}
                for day, code in product_rows.items()
            ]
        table: dict[str, str] = {}
        for row in product_rows:
            day = str(row.get("trade_date") or "")
            if day not in date_set:
                continue
            contract = row.get("mapping_ts_code")
            if contract:
                table[day] = str(contract)
        product_maps[product] = table

    contract_close: dict[str, dict[str, float]] = {}
    if isinstance(daily, Mapping):
        for contract, rows in daily.items():
            if not isinstance(rows, Iterable) or isinstance(rows, (str, bytes)):
                continue
            table: dict[str, float] = {}
            for row in rows or []:
                if not isinstance(row, Mapping):
                    continue
                day = str(row.get("trade_date") or "")
                value = _num(row.get("close"))
                if day and _finite(value):
                    table[day] = float(value)
            contract_close[str(contract)] = table

    by_product: dict[str, list] = {product: [None] * len(dates) for product, _ in FUTURE_PRODUCTS}
    average: list = [None] * len(dates)
    for i, day in enumerate(dates):
        values = []
        for product, spot in FUTURE_PRODUCTS:
            contract = product_maps[product].get(day)
            if not contract:
                continue
            future_close = contract_close.get(contract, {}).get(day)
            spot_close = index_series.get(spot, {}).get("close", [None] * len(dates))[i]
            delist_date = delist.get(contract)
            if not (future_close and future_close > 0 and spot_close and spot_close > 0 and delist_date):
                continue
            try:
                delist_day = date(int(delist_date[:4]), int(delist_date[4:6]), int(delist_date[6:8]))
                current_day = date(int(day[:4]), int(day[4:6]), int(day[6:8]))
            except (TypeError, ValueError):
                continue
            dte = (delist_day - current_day).days
            if dte <= 0:
                continue
            basis = (future_close / spot_close - 1.0) * (365.0 / dte) * 100.0
            by_product[product][i] = float(basis)
            values.append(float(basis))
        average[i] = float(np.mean(values)) if values else None
    return {"avg": average, "byProduct": by_product}


def _build_basket_series(
    basket: Mapping[str, Any],
    daily: pd.DataFrame,
    dates: Sequence[str],
    index_series: Mapping[str, Mapping[str, list]],
) -> dict:
    codes = set(basket.get("codes") or [])
    n = len(dates)
    if not codes:
        return {
            "basketRet": [None] * n,
            "basketTO": [None] * n,
            "basketIdx": [None] * n,
            "rel20": [None] * n,
            "to20": [None] * n,
        }
    subset = daily[daily["ts_code"].isin(codes)]
    ret_rows = subset[subset["tradable"] & np.isfinite(subset["pct"])]
    ret_map = ret_rows.groupby("trade_date")["pct"].mean().to_dict()
    to_rows = subset[
        subset["tradable"] & (subset["amount"] > 0) & (subset["row_fmc"] > 0)
    ]
    if not to_rows.empty:
        grouped = to_rows.groupby("trade_date")[["amount", "row_fmc"]].sum()
        to_map = {
            day: (float(row["amount"]) / float(row["row_fmc"]) if float(row["row_fmc"]) > 0 else None)
            for day, row in grouped.iterrows()
        }
    else:
        to_map = {}
    basket_ret = _align_numeric(ret_map, dates)
    basket_to = _align_numeric(to_map, dates)

    basket_idx: list = [None] * n
    current = 1.0
    for i in range(n):
        if i > 0 and _finite(basket_ret[i]):
            current *= 1.0 + float(basket_ret[i]) / 100.0
        basket_idx[i] = current

    index300 = index_series.get("000300.SH", {}).get("close", [None] * n)
    rel20: list = [None] * n
    for i in range(20, n):
        bi, bi0 = basket_idx[i], basket_idx[i - 20]
        b, b0 = index300[i], index300[i - 20]
        if bi and bi0 and b and b0 and min(bi, bi0, b, b0) > 0:
            rel20[i] = ((bi / bi0) / (b / b0) - 1.0) * 100.0
    return {
        "basketRet": basket_ret,
        "basketTO": basket_to,
        "basketIdx": basket_idx,
        "rel20": rel20,
        "to20": rolling_mean(basket_to, 20),
    }


# ---------------------------------------------------------------------------
# Main aggregation
# ---------------------------------------------------------------------------
def compute_market_aggregation(
    core: Mapping[str, Any],
    context: Mapping[str, Any] | None = None,
    *,
    events: Mapping[str, Any] | str | Path | None = None,
    membership: Mapping[str, Any] | str | Path | None = None,
    percentile_window: int = PERCENTILE_WINDOW,
    min_observations: int = MIN_PERCENTILE_OBS,
    warmup_days: int = WARMUP_DAYS,
    lhb_days: int = LHB_DAYS,
) -> dict:
    """Compute raw daily market series, 26-legacy percentiles and scores.

    Parameters are pure functions of the supplied snapshots.  Missing data is
    preserved as None in raw series and in ``p``.  ``p_scoring`` is explicitly
    the legacy display layer (missing percentile -> 50) used to call
    ``market_scoring.compute_scores``.
    """
    events = _coerce_snapshot(events, "events")
    membership = _coerce_snapshot(membership, "membership")
    dates = _snapshot_dates(core)
    n = len(dates)
    core_meta = core.get("meta") or {}
    context_meta = (context or {}).get("meta") or {}
    events_meta = (events or {}).get("meta") or {}
    membership_meta = (membership or {}).get("meta") or {}
    core_as_of = core_meta.get("asOf")
    as_of = str(core_as_of) if core_as_of is not None else dates[-1]
    context_as_of = context_meta.get("asOf")
    if context_as_of is not None and core_as_of is not None and str(context_as_of) != str(core_as_of):
        raise ValueError(
            "market_context asOf does not match core_market asOf: "
            f"{context_as_of!r} != {core_as_of!r}"
        )

    daily = _build_daily_frame(core, dates)
    tradable = daily[daily["tradable"]].copy()
    index_series, index_meta = _build_index_series(context, dates)
    index300 = index_series.get("000300.SH", {})
    index300_pct = index300.get("pct_chg", [None] * n)

    series: dict[str, list] = {}

    # --- market amount / free-float market cap --------------------------------
    amount_map = (
        tradable.groupby("trade_date")["amount"].sum(min_count=1).to_dict()
        if not tradable.empty else {}
    )
    series["amount"] = _align_numeric(amount_map, dates)
    series["amt"] = list(series["amount"])
    fmc_map = daily.groupby("trade_date")["row_fmc"].sum(min_count=1).to_dict()
    series["fmc"] = _align_numeric(fmc_map, dates)

    flow_rows = daily[np.isfinite(daily["moneyflow_net_large"])]
    if not flow_rows.empty:
        flow_map = flow_rows.groupby("trade_date")["moneyflow_net_large"].sum().to_dict()
        series["netLarge"] = _align_numeric(flow_map, dates)
    else:
        series["netLarge"] = [None] * n

    # --- stock return cross-section ------------------------------------------
    ret = tradable[np.isfinite(tradable["pct"])].copy()
    adr_map: dict[str, Any] = {}
    ew_map: dict[str, Any] = {}
    median_map: dict[str, Any] = {}
    csd_map: dict[str, Any] = {}
    if not ret.empty:
        ret["pct2"] = ret["pct"] * ret["pct"]
        grouped = ret.groupby("trade_date")["pct"]
        stats = grouped.agg(n="size", mean="mean", median="median")
        stats["sumsq"] = ret.groupby("trade_date")["pct2"].sum()
        flags = ret.assign(
            adv=(ret["pct"] > 0).astype(float),
            dec=(ret["pct"] < 0).astype(float),
        ).groupby("trade_date")[["adv", "dec"]].sum()
        stats = stats.join(flags)
        for day, row in stats.iterrows():
            denominator = float(row["adv"]) + float(row["dec"])
            adr_map[day] = (
                (float(row["adv"]) - float(row["dec"])) / denominator
                if denominator > 0 else None
            )
            ew_map[day] = float(row["mean"])
            median_map[day] = float(row["median"])
            variance = max(0.0, float(row["sumsq"]) / float(row["n"]) - float(row["mean"]) ** 2)
            csd_map[day] = math.sqrt(variance)
    series["adr"] = _align_numeric(adr_map, dates)
    series["ewRet"] = _align_numeric(ew_map, dates)
    series["medianRet"] = _align_numeric(median_map, dates)
    series["csd"] = _align_numeric(csd_map, dates)
    series["adr5"] = rolling_mean(series["adr"], 5)
    series["csd5"] = rolling_mean(series["csd"], 5)

    # --- free-float-cap weighted return (previous-day weight) -----------------
    fmc_rows = daily.loc[daily["row_fmc"].notna(), ["trade_date", "ts_code", "row_fmc"]]
    # Legacy uses the previous trading day's free-float market cap as the
    # weight for the current day's return (``prevFmc``).  Shift each day's
    # market-cap row forward to the following snapshot date before merging.
    next_date = {dates[i]: dates[i + 1] for i in range(n - 1)}
    previous = fmc_rows.copy()
    previous["trade_date"] = previous["trade_date"].map(next_date)
    previous = previous.dropna(subset=["trade_date"]).rename(columns={"row_fmc": "prev_fmc"})
    cw_map: dict[str, Any] = {}
    if not ret.empty and not previous.empty:
        weighted_rows = ret[["trade_date", "ts_code", "pct", "row_fmc"]].merge(
            previous, on=["trade_date", "ts_code"], how="left"
        )
        weighted_rows["weight"] = weighted_rows["prev_fmc"].where(
            weighted_rows["prev_fmc"] > 0, weighted_rows["row_fmc"]
        )
        weighted_rows = weighted_rows[weighted_rows["weight"] > 0].copy()
        weighted_rows["weighted_pct"] = weighted_rows["weight"] * weighted_rows["pct"]
        grouped_w = weighted_rows.groupby("trade_date")[["weighted_pct", "weight"]].sum()
        cw_map = {
            day: (float(row["weighted_pct"]) / float(row["weight"]) if float(row["weight"]) > 0 else None)
            for day, row in grouped_w.iterrows()
        }
    series["cwRet"] = _align_numeric(cw_map, dates)
    series["spreadDaily"] = [
        None if a is None or b is None else a - b
        for a, b in zip(series["ewRet"], series["cwRet"])
    ]
    series["spread20"] = rolling_sum(series["spreadDaily"], 20)

    # --- per-stock moving-average breadth / new high-low ----------------------
    history_series = _stock_history_aggregates(daily, dates)
    series.update(history_series)
    series["nhnl20"] = rolling_sum(series["nhnl"], 20)
    series["br5"] = list(series["br5"])
    series["br20"] = list(series["br20"])

    # --- concentration and industry share ------------------------------------
    cr10_map: dict[str, Any] = {}
    hhi_map: dict[str, Any] = {}
    if not tradable.empty:
        for day, amounts in tradable.groupby("trade_date", sort=False)["amount"]:
            values = amounts.to_numpy(dtype=float)
            total = float(values.sum())
            if values.size and total > 0:
                ordered = np.sort(values)[::-1]
                top_n = max(1, _js_round(ordered.size * 0.1))
                cr10_map[day] = float(ordered[:top_n].sum() / total)
                hhi_map[day] = float(np.sum((values / total) ** 2) * 10000.0)
    series["cr10"] = _align_numeric(cr10_map, dates)
    series["cr10_20"] = rolling_mean(series["cr10"], 20)
    series["hhi"] = _align_numeric(hhi_map, dates)

    industry_map, industry_info = _resolve_industry_map(core, membership, as_of)
    max_industry_map: dict[str, Any] = {}
    top_industry_map: dict[str, Any] = {}
    if not tradable.empty:
        tradable = tradable.assign(industry=tradable["ts_code"].map(industry_map))
        for day, group in tradable.groupby("trade_date", sort=False):
            subset = group.dropna(subset=["industry"])
            subset = subset[subset["industry"] != ""]
            if subset.empty:
                continue
            sums = subset.groupby("industry", sort=False)["amount"].sum()
            total = float(group["amount"].sum())
            if total > 0 and not sums.empty:
                top_name = sums.idxmax()
                top_industry_map[day] = str(top_name)
                max_industry_map[day] = float(sums.loc[top_name] / total)
    series["maxIndShare"] = _align_numeric(max_industry_map, dates)
    series["maxInd20"] = rolling_mean(series["maxIndShare"], 20)
    series["topIndustry"] = _align_text(top_industry_map, dates)

    # --- limit-up ecology -----------------------------------------------------
    series.update(_limit_series(core, daily, dates))

    # --- margin / leverage ----------------------------------------------------
    margin = _margin_series(context, dates)
    series["marginTotal"] = margin["total"]
    series["marginRzmre"] = margin["rzmre"]
    series["marginRzche"] = margin["rzche"]
    series["marginRzye"] = margin["rzye"]
    series["marginRqye"] = margin["rqye"]
    series["level"] = [
        None if not (_finite(m) and _finite(f) and f > 0) else m / (f * 1000.0)
        for m, f in zip(series["marginTotal"], series["fmc"])
    ]
    series["mbChg20"] = [None] * n
    for i in range(20, n):
        current, prior = series["marginTotal"][i], series["marginTotal"][i - 20]
        if _finite(current) and _finite(prior) and prior > 0:
            series["mbChg20"][i] = current / prior - 1.0
    series["mbr"] = [
        None if not (_finite(r) and _finite(a) and a > 0) else r / (a * 1000.0) * 100.0
        for r, a in zip(series["marginRzmre"], series["amount"])
    ]
    series["mbr5"] = rolling_mean(series["mbr"], 5)
    series["mnb"] = [
        None if not (_finite(buy) and _finite(repay)) else buy - repay
        for buy, repay in zip(series["marginRzmre"], series["marginRzche"])
    ]
    series["n20"] = rolling_sum(series["mnb"], 20)
    series["deltaN"] = [None] * n
    for i in range(20, n):
        current, prior = series["n20"][i], series["n20"][i - 20]
        if _finite(current) and _finite(prior):
            series["deltaN"][i] = current - prior

    # --- index volatility / amplitude / style --------------------------------
    series["logret"] = index300.get("logret", [None] * n)
    rv_raw = rolling_std(series["logret"], 20)
    series["rv20"] = [
        None if value is None else value * math.sqrt(252.0) * 100.0 for value in rv_raw
    ]
    series["amp"] = index300.get("amp", [None] * n)
    freq: list = [None] * n
    pct_arr = _as_float(index300_pct)
    for i in range(19, n):
        window = pct_arr[i - 19:i + 1]
        if np.isfinite(window).all():
            freq[i] = float(np.sum(np.abs(window) > 2.0) / 20.0)
    series["freq"] = freq
    series["style20"] = [None] * n
    index852 = index_series.get("000852.SH", {}).get("close", [None] * n)
    index300_close = index300.get("close", [None] * n)
    for i in range(20, n):
        small, small0 = index852[i], index852[i - 20]
        big, big0 = index300_close[i], index300_close[i - 20]
        if small and small0 and big and big0 and min(small, small0, big, big0) > 0:
            series["style20"][i] = ((small / small0 - 1.0) - (big / big0 - 1.0)) * 100.0
    series["absStyle20"] = [
        None if value is None else abs(value) for value in series["style20"]
    ]
    series["mf20"] = rolling_sum(series["netLarge"], 20)

    # --- basket and futures ---------------------------------------------------
    basket = _build_fund_basket(context, daily, dates)
    basket_series = _build_basket_series(basket, daily, dates, index_series)
    series.update(basket_series)
    futures = _build_futures_basis(context, dates, index_series)
    series["basisAvg"] = futures["avg"]

    # --- LHB / 龙虎榜 (optional events.topInstByDate) ------------------------
    lhb_series, lhb_info = _build_lhb_series(events, context, dates, lhb_days)
    series.update(lhb_series)

    # --- volume derived series -------------------------------------------------
    amt = series["amount"]
    fmc = series["fmc"]
    amt_ma5 = rolling_mean(amt, 5)
    amt_ma20 = rolling_mean(amt, 20)
    state_day: list = [None] * n
    to_series: list = [None] * n
    e_series: list = [None] * n
    e5_series: list = [None] * n
    acc_series: list = [None] * n
    qp_series: list = [None] * n
    for i in range(n):
        if _finite(fmc[i]) and fmc[i] > 0 and _finite(amt[i]):
            to_series[i] = amt[i] / fmc[i]
        if i >= 20:
            prior_mean = _window_finite_mean(amt, i - 20, i - 1)
            if prior_mean is not None and prior_mean > 0 and _finite(amt[i]):
                e_series[i] = amt[i] / prior_mean
        if i >= 19 and _finite(amt_ma5[i]) and _finite(amt_ma20[i]) and amt_ma5[i] > 0 and amt_ma20[i] > 0:
            e5_series[i] = amt_ma5[i] / amt_ma20[i]
        if i >= 9:
            prior_five = _window_finite_mean(amt, i - 9, i - 5)
            if prior_five is not None and prior_five > 0 and _finite(amt_ma5[i]):
                acc_series[i] = amt_ma5[i] / prior_five - 1.0
        if i >= 5 and _finite(amt[i]):
            prior_five = _window_finite_mean(amt, i - 5, i - 1)
            if prior_five is not None and prior_five > 0 and _finite(index300_pct[i]):
                price_sign = np.sign(float(index300_pct[i]))
                volume_sign = np.sign(float(amt[i] / prior_five - 1.0))
                if price_sign != 0 and volume_sign != 0:
                    state_day[i] = (
                        ("upVol" if volume_sign > 0 else "upShrink")
                        if price_sign > 0 else
                        ("downVol" if volume_sign > 0 else "downShrink")
                    )
        if i >= 19:
            up = sum(1 for j in range(i - 19, i + 1) if state_day[j] == "upVol")
            down = sum(1 for j in range(i - 19, i + 1) if state_day[j] == "downVol")
            qp_series[i] = (up - down) / 20.0
    series["TO"] = to_series
    series["E"] = e_series
    series["E5"] = e5_series
    series["Acc"] = acc_series
    series["QP"] = qp_series

    # --- index valuation ------------------------------------------------------
    valuation, valuation_meta = _build_valuation_series(context, dates)
    series["pe"] = valuation["pe"]
    series["pb"] = valuation["pb"]

    # --- percentiles ----------------------------------------------------------
    percentile_cache: dict[str, list] = {}

    def percentiles_for(name: str) -> list:
        if name not in percentile_cache:
            percentile_cache[name] = rolling_percentile(
                series[name], window=percentile_window, min_observations=min_observations
            )
        return percentile_cache[name]

    p_history: dict[str, list] = {}
    for key, name in PCT_SERIES_BY_KEY.items():
        p_history[key] = percentiles_for(name)
    # 2.5 is the legacy average of four component percentiles (with no
    # fallback in the raw layer: all four must be available).
    component_25 = {
        "maxBoard": percentiles_for("maxBoard"),
        "promotion": percentiles_for("promotion"),
        "premium": percentiles_for("premium"),
        "zbRate": percentiles_for("zbRate"),
    }
    p25: list = [None] * n
    for i in range(n):
        values = [
            component_25["maxBoard"][i],
            component_25["promotion"][i],
            component_25["premium"][i],
            None if component_25["zbRate"][i] is None else 100.0 - component_25["zbRate"][i],
        ]
        if all(_finite(value) for value in values):
            p25[i] = float(sum(values) / 4.0)
    p_history["2.5"] = p25
    p_history["6.1pe"] = valuation["pePercentile"]
    p_history["6.1pb"] = valuation["pbPercentile"]
    # Extra display-only percentiles used by the legacy dashboard.
    p_history["1.5"] = percentiles_for("amt")
    p_history["3.3"] = percentiles_for("deltaN")
    p_history["5.5"] = percentiles_for("inst20")
    lhb_info["percentile"] = p_history["5.5"][-1]
    lhb_info["percentileAvailable"] = _finite(p_history["5.5"][-1])

    def legacy_fill(value: Any) -> float:
        return float(value) if _finite(value) else 50.0

    def legacy_p_at(index: int) -> dict:
        out = {}
        for key in LEGACY_P_KEYS:
            if key == "2.5":
                values = [
                    legacy_fill(component_25["maxBoard"][index]),
                    legacy_fill(component_25["promotion"][index]),
                    legacy_fill(component_25["premium"][index]),
                    100.0 - legacy_fill(component_25["zbRate"][index]),
                ]
                out[key] = sum(values) / 4.0
            else:
                out[key] = legacy_fill(p_history[key][index])
        return out

    p_raw = {key: p_history[key][-1] for key in LEGACY_P_KEYS}
    p_extended = {key: p_history[key][-1] for key in EXTENDED_P_KEYS}
    p_scoring = legacy_p_at(n - 1)
    scores = compute_scores(p_scoring)
    state = describe_state(scores["T"], scores["H"])
    risk_gate = market_risk_gate(scores, state)

    # --- coverage -------------------------------------------------------------
    legacy_available = [key for key in LEGACY_P_KEYS if _finite(p_raw[key])]
    legacy_missing = [key for key in LEGACY_P_KEYS if not _finite(p_raw[key])]
    indicator_percentiles: dict[str, Any] = {}
    for indicator_id, keys in INDICATOR_PCT_KEYS.items():
        values = [p_history[key][-1] for key in keys]
        if all(_finite(value) for value in values):
            indicator_percentiles[indicator_id] = float(sum(values) / len(values))
        else:
            indicator_percentiles[indicator_id] = None

    series_coverage = {}
    for name, values in series.items():
        finite_count = sum(1 for value in values if _finite(value))
        last_value = values[-1] if values else None
        series_coverage[name] = {
            "finite": finite_count,
            "expected": n,
            "coverage": (finite_count / n) if n else 0.0,
            "last": last_value if _finite(last_value) else (last_value if isinstance(last_value, str) else None),
        }

    score_inputs = {}
    all_score_inputs = set()
    for score_key, keys in SCORE_INPUT_KEYS.items():
        available = [key for key in keys if _finite(p_raw[key])]
        missing = [key for key in keys if not _finite(p_raw[key])]
        score_inputs[score_key] = {
            "keys": list(keys),
            "available": len(available),
            "total": len(keys),
            "coverage": len(available) / len(keys),
            "missing": missing,
        }
        all_score_inputs.update(keys)

    scores_reliable = all(
        _finite(p_raw[key]) for key in all_score_inputs
    )
    legacy_ratio = len(legacy_available) / len(LEGACY_P_KEYS)
    low_coverage = (n < warmup_days) or (legacy_ratio < 0.8)
    if n < warmup_days:
        coverage_status = "insufficient_history"
    elif not scores_reliable:
        coverage_status = "partial"
    else:
        coverage_status = "full"

    # --- indicator details ----------------------------------------------------
    indicators = []
    for indicator_id, category, name in INDICATOR_META:
        pct_keys = INDICATOR_PCT_KEYS[indicator_id]
        components = {key: p_history[key][-1] for key in pct_keys}
        raw_keys = INDICATOR_RAW_KEYS[indicator_id]
        raw_values = {key: series.get(key, [None] * n)[-1] for key in raw_keys}
        primary = INDICATOR_PRIMARY_RAW[indicator_id]
        percentile = indicator_percentiles[indicator_id]
        available_components = [key for key, value in components.items() if _finite(value)]
        if percentile is not None:
            status = "scored"
            reason = None
        elif available_components:
            status = "partial"
            reason = "部分分项缺失，组合分位未计算"
        else:
            status = "missing"
            reason = None
        sub_percentiles: dict[str, Any] = {}
        if indicator_id == "2.5":
            sub_percentiles = {
                "2.5.maxBoard": component_25["maxBoard"][-1],
                "2.5.promotion": component_25["promotion"][-1],
                "2.5.premium": component_25["premium"][-1],
                "2.5.zbRate": component_25["zbRate"][-1],
            }
        elif indicator_id == "3.1":
            sub_percentiles = {
                "3.1.level": p_history["3.1l"][-1],
                "3.1.change20": p_history["3.1d"][-1],
            }
        elif indicator_id == "4.2":
            sub_percentiles = {
                "4.2.amplitude": p_history["4.2a"][-1],
                "4.2.extremeFreq": p_history["4.2f"][-1],
            }
        elif indicator_id == "5.3":
            sub_percentiles = {
                "5.3.relative": p_history["5.3r"][-1],
                "5.3.turnover": p_history["5.3t"][-1],
            }
        elif indicator_id == "6.1":
            sub_percentiles = {
                "6.1.pe": p_history["6.1pe"][-1],
                "6.1.pb": p_history["6.1pb"][-1],
            }
        if reason is None and percentile is None:
            if indicator_id == "5.5":
                covered = int(lhb_info.get("coveredDates") or 0)
                required = int(lhb_info.get("requiredDates") or 0)
                inst20_finite = int(lhb_info.get("inst20Finite") or 0)
                if not lhb_info.get("provided"):
                    reason = "未提供 events 快照 topInstByDate，5.5 原始序列为 None"
                elif covered == 0:
                    reason = "events.topInstByDate 与 core 最近窗口没有重叠日期，5.5 原始序列为 None"
                elif covered < required:
                    reason = (
                        f"events.topInstByDate 仅覆盖最近窗口 {covered}/{required} 个交易日；"
                        f"inst20 有效观测 {inst20_finite} 个，5.5 分位不可得"
                    )
                elif inst20_finite < min_observations:
                    reason = (
                        f"events 已提供，但 inst20 有效观测仅 {inst20_finite} 个，"
                        f"滚动分位至少需要 {min_observations} 个"
                    )
                else:
                    reason = "5.5 分位不可得：inst20 在滚动窗口内有效观测不足"
            elif indicator_id == "4.2" and p_history["4.2a"][-1] is None:
                reason = (
                    "market_context.indexDaily 未提供 high/low，4.2a 振幅分项不可得；"
                    f"4.2f 有效观测数 {window_finite_count(series['freq'], percentile_window)}"
                )
            elif indicator_id == "6.1":
                reason = (
                    "indexValuation 缺失或近10年正 PE/PB 有效观测少于 "
                    f"{MIN_VALUATION_OBS}；当前有效行数 {valuation_meta['rows']}"
                )
            elif indicator_id == "2.5":
                reason = (
                    f"分位不可得：2.5 由四个分项分位组合，滚动{percentile_window}日窗口"
                    f"内有效观测不足{min_observations}（当前有效数 "
                    f"maxBoard={window_finite_count(series['maxBoard'], percentile_window)}, "
                    f"promotion={window_finite_count(series['promotion'], percentile_window)}, "
                    f"premium={window_finite_count(series['premium'], percentile_window)}, "
                    f"zbRate={window_finite_count(series['zbRate'], percentile_window)}）"
                )
            else:
                counts = {
                    key: window_finite_count(series.get(PCT_SERIES_BY_KEY.get(key, key), []), percentile_window)
                    for key in pct_keys
                }
                reason = (
                    f"分位不可得：滚动{percentile_window}日窗口内有效观测不足"
                    f"{min_observations}（各分项当前有效数 {counts}）"
                )

        note = None
        if indicator_id == "4.2":
            note = "4.2a 依赖指数 high/low；当前快照缺失时组合分位为 None。"
        elif indicator_id == "5.2":
            if industry_info.get("degraded"):
                note = (
                    "行业分类 degraded：回退 stockInfo.industry"
                    f"（{industry_info.get('reason')}），不是旧版申万一级映射。"
                )
            else:
                note = (
                    "行业分类来自 membership.industryRecords，"
                    f"按 asOf={as_of} 解析申万L1当前成分"
                    f"（映射 {industry_info.get('mappedStocks')} 只股票）。"
                )
        elif indicator_id == "5.5":
            note = (
                f"5.5 数据源：{lhb_info.get('source') or '未提供'}；"
                f"events 覆盖 {lhb_info.get('coveredDates')}/{lhb_info.get('requiredDates')} "
                "个最近交易日。"
            )
        indicators.append({
            "id": indicator_id,
            "category": category,
            "name": name,
            "raw_value": raw_values.get(primary),
            "raw_values": raw_values,
            "percentile": percentile,
            "percentile_keys": list(pct_keys),
            "sub_percentiles": sub_percentiles,
            "coverage": {
                "components_total": len(pct_keys),
                "components_available": len(available_components),
            },
            "status": status,
            "reason": reason,
            "interpretation": INDICATOR_INTERPRETATION.get(indicator_id),
            "note": note,
        })

    # --- legacy last-60 score history ----------------------------------------
    history = []
    history_start = max(warmup_days, n - 60)
    for i in range(history_start, n):
        scores_i = compute_scores(legacy_p_at(i))
        history.append({"date": _dash_date(dates[i]), **scores_i})
    if history:
        history[-1] = {"date": _dash_date(dates[-1]), **scores}
    # If history_start >= n, the legacy loop leaves history empty; keep that
    # behavior rather than inventing warm-up scores.

    limitations = list(LIMITATIONS)
    if context is None:
        limitations.append("未提供 market_context 快照：指数、两融、估值、期货和公募篮子相关指标均为缺失。")
    if n < warmup_days:
        limitations.append(
            f"仅 {n} 个交易日，少于 {warmup_days} 日预热；滚动分位和长周期指标为缺失/低覆盖。"
        )
    if not lhb_info.get("provided"):
        limitations.append("未提供 events 快照 topInstByDate：5.5 龙虎榜原始序列与分位均为 None。")
    elif lhb_info.get("status") in ("partial", "missing"):
        limitations.append(f"5.5 龙虎榜 events 覆盖不足：{lhb_info.get('reason')}。")
    elif not lhb_info.get("percentileAvailable"):
        limitations.append(
            f"events 已提供，但 inst20 有效观测仅 {lhb_info.get('inst20Finite')} 个，"
            f"滚动分位至少需要 {min_observations} 个；5.5 分位为 None。"
        )
    if industry_info.get("degraded"):
        limitations.append(f"5.2 行业分类 degraded：{industry_info.get('reason')}。")
    meta = {
        "schema_version": SCHEMA_VERSION,
        "as_of": str(core_as_of) if core_as_of is not None else dates[-1],
        "dates": dates,
        "history_days": n,
        "history_days_target": HISTORY_DAYS,
        "percentile_window": percentile_window,
        "min_percentile_observations": min_observations,
        "warmup_days": warmup_days,
        "lhb_days": lhb_days,
        "warmup_complete": n >= warmup_days,
        "percentile_window_complete": n >= percentile_window,
        "full_history_target_met": n >= HISTORY_DAYS,
        "valuation": valuation_meta,
        "index": {"codes": list(INDEX_CODES), **index_meta},
        "industry": industry_info,
        "lhb": lhb_info,
        "margin": {
            "latest_complete": margin["latestComplete"],
            "carry_days": int(sum(1 for value in margin["lag"] if value)),
            "lag": margin["lag"],
        },
        "fund_basket": {
            "period": basket.get("period"),
            "source": basket.get("source"),
            "label": basket.get("label"),
            "rows": basket.get("rows"),
            "size": len(basket.get("codes") or []),
        },
        "futures": {
            "products": [product for product, _ in FUTURE_PRODUCTS],
            "basis_coverage": {
                product: int(sum(1 for value in values if _finite(value)))
                for product, values in futures["byProduct"].items()
            },
        },
        "legacy_source": {
            "repository": "Gongson/a-share-sentiment-radar",
            "files": ["scripts/fetch_history.mjs", "lib/compute_dashboard.mjs"],
            "history_days": HISTORY_DAYS,
            "warmup_days": WARMUP_DAYS,
            "percentile_window": PERCENTILE_WINDOW,
            "lhb_days": LHB_DAYS,
        },
        "inputs": {
            "core_as_of": core_as_of,
            "context_as_of": context_as_of,
            "events_as_of": events_meta.get("asOf"),
            "membership_as_of": membership_meta.get("asOf"),
            "events_provided": events is not None,
            "membership_provided": membership is not None,
            "core_generated_at": core_meta.get("generatedAt"),
            "context_generated_at": context_meta.get("generatedAt"),
        },
        "limitations": limitations,
    }

    coverage = {
        "history_days": n,
        "history_days_target": HISTORY_DAYS,
        "warmup_days": warmup_days,
        "percentile_window": percentile_window,
        "min_percentile_observations": min_observations,
        "warmup_complete": n >= warmup_days,
        "full_history_target_met": n >= HISTORY_DAYS,
        "legacy_p": {
            "keys": list(LEGACY_P_KEYS),
            "total": len(LEGACY_P_KEYS),
            "available": len(legacy_available),
            "coverage": legacy_ratio,
            "missing": legacy_missing,
            "available_keys": legacy_available,
        },
        "extended_p": {
            "keys": list(EXTENDED_P_KEYS),
            "total": len(EXTENDED_P_KEYS),
            "available": sum(1 for key in EXTENDED_P_KEYS if _finite(p_extended[key])),
            "missing": [key for key in EXTENDED_P_KEYS if not _finite(p_extended[key])],
        },
        "indicators": {
            "total": 26,
            "scored": sum(1 for item in indicators if item["status"] == "scored"),
            "partial": sum(1 for item in indicators if item["status"] == "partial"),
            "missing": sum(1 for item in indicators if item["status"] == "missing"),
            "scored_ids": [item["id"] for item in indicators if item["status"] == "scored"],
            "missing_ids": [item["id"] for item in indicators if item["status"] != "scored"],
        },
        "score_inputs": score_inputs,
        "scores_reliable": scores_reliable,
        "low_coverage": bool(low_coverage),
        "coverage_status": coverage_status,
        "industry": industry_info,
        "lhb": lhb_info,
        "series": series_coverage,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "as_of": str(core_as_of) if core_as_of is not None else dates[-1],
        "dates": dates,
        "meta": meta,
        "series": series,
        "series_meta": {name: {"label": label, "unit": unit}
                        for name, (label, unit) in SERIES_META.items()},
        "p": p_raw,
        "p_scoring": p_scoring,
        "p_extended": p_extended,
        "p_history": p_history,
        "indicator_percentiles": indicator_percentiles,
        "indicators": indicators,
        "coverage": coverage,
        "scores": scores,
        "scores_source": "market_scoring.compute_scores(p_scoring)",
        "scores_reliable": scores_reliable,
        "state": state,
        "risk_gate": {**risk_gate, "scores_reliable": scores_reliable},
        "history": history,
        "fund_basket": basket,
        "futures_basis": futures,
        "margin": margin,
        "valuation": valuation,
    }


def _window_finite_mean(values: Sequence[Any], start: int, end: int) -> float | None:
    """Legacy meanRange over inclusive [start, end], ignoring non-finite."""
    if start > end:
        return None
    arr = _as_float(values[start:end + 1])
    arr = arr[np.isfinite(arr)]
    if arr.size == 0:
        return None
    return float(arr.mean())


def _dash_date(ymd: str) -> str:
    return f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]}" if len(ymd) == 8 else ymd


def compute_market_aggregation_from_files(
    core_path: str | Path,
    context_path: str | Path | None = None,
    events_path: str | Path | None = None,
    membership_path: str | Path | None = None,
    **kwargs: Any,
) -> dict:
    """Load snapshots and compute the market aggregation."""
    core = load_core_market(core_path)
    context = load_market_context(context_path) if context_path is not None else None
    events = kwargs.pop("events", None)
    if events_path is not None:
        events = load_events_snapshot(events_path)
    membership = kwargs.pop("membership", None)
    if membership_path is not None:
        membership = load_membership_snapshot(membership_path)
    return compute_market_aggregation(
        core, context, events=events, membership=membership, **kwargs
    )


def summarize_aggregation(result: Mapping[str, Any]) -> dict:
    """Small JSON-friendly summary for CLI / smoke verification."""
    coverage = result.get("coverage") or {}
    return {
        "as_of": result.get("as_of"),
        "history_days": coverage.get("history_days"),
        "scores": result.get("scores"),
        "scores_reliable": result.get("scores_reliable"),
        "coverage_status": coverage.get("coverage_status"),
        "legacy_p": {
            "available": (coverage.get("legacy_p") or {}).get("available"),
            "total": (coverage.get("legacy_p") or {}).get("total"),
            "missing": (coverage.get("legacy_p") or {}).get("missing"),
        },
        "indicators": coverage.get("indicators"),
        "score_inputs": coverage.get("score_inputs"),
        "lhb": {
            "provided": (coverage.get("lhb") or {}).get("provided"),
            "status": (coverage.get("lhb") or {}).get("status"),
            "covered_dates": (coverage.get("lhb") or {}).get("coveredDates"),
            "required_dates": (coverage.get("lhb") or {}).get("requiredDates"),
            "inst20_finite": (coverage.get("lhb") or {}).get("inst20Finite"),
            "percentile_available": (coverage.get("lhb") or {}).get("percentileAvailable"),
        },
        "industry": {
            "source": (coverage.get("industry") or {}).get("source"),
            "degraded": (coverage.get("industry") or {}).get("degraded"),
            "mapped_stocks": (coverage.get("industry") or {}).get("mappedStocks"),
            "reason": (coverage.get("industry") or {}).get("reason"),
        },
        "fund_basket": result.get("fund_basket", {}).get("label"),
    }


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Compute legacy market aggregation from unified snapshots")
    parser.add_argument("--core", type=Path, default=Path("data/cache/core_market.pkl.gz"))
    parser.add_argument("--context", type=Path, default=Path("data/cache/market_context.pkl.gz"))
    parser.add_argument("--events", type=Path, default=None)
    parser.add_argument("--membership", type=Path, default=None)
    parser.add_argument("--no-context", action="store_true")
    args = parser.parse_args(argv)
    result = compute_market_aggregation_from_files(
        args.core,
        None if args.no_context else args.context,
        events_path=args.events,
        membership_path=args.membership,
    )
    print(json.dumps(summarize_aggregation(result), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
