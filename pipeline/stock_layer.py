"""Stock-layer scoring that consumes the unified snapshot.

Scope of this module (V0.2.1 stock indicators):

* Implemented: A1-A4, B1-B11, C1-C6, D1-D5, E1-E5.  A1-A3 are public-
  information proxies (product-segment keyword purity and 90-day announcement
  evidence); D1-D5 are the reference news-event layer; neither is added to the
  composite score.

Inputs are plain dictionaries so tests can pass small synthetic snapshots::

    compute_stock_layer(
        core_market=core, events=events, financial_raw=financial,
        candidate_context=context, directions=directions,
    )

``core_market`` is the columnar ``marketDays`` snapshot written by
``fetch_core_market.py``.  Prices, adjusted prices, log returns, turnover,
liquidity and shared risk factors are produced only by
``base_panel.panel_from_unified_snapshot`` + ``base_panel.build_daily_panel``.
This module never calls Tushare/network and never rebuilds a second raw-price
preprocessing pipeline.

Missing data policy:

* Missing values stay missing; no 50/0 padding.  Scores are ``None`` when the
  required inputs are unavailable.
* B9/B10 with a covered event source and no event are ``not_applicable`` and
  are excluded from the sentiment group denominator and overall coverage.
  If the event source itself is absent they are ``missing``.
* C6 without enough analyst coverage is ``missing`` and lowers coverage.
* A3 with no recent evidence is ``ignored`` (not 0 and not negative).
* D1-D5 with no announcement/news source are ``missing`` (not neutral 0);
  partial source coverage stays ``info`` (old reference-layer status) with
  explicit coverage and a source note.
* E4/E5 are independent hard gates.  Their outcome never changes B/C/E1-E3
  numeric scores.  E4 fails when required liquidity/listing inputs cannot be
  verified; E5 is not marked negative merely because a source is missing (the
  old semantics), but its coverage is reported explicitly.

Intentional differences from the old stock-radar implementation are listed in
``MIGRATION_NOTES`` below.
"""
from __future__ import annotations

import bisect
import math
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

try:
    from .base_panel import build_daily_panel, panel_from_unified_snapshot
except ImportError:  # pragma: no cover - direct script import fallback
    from base_panel import build_daily_panel, panel_from_unified_snapshot


SHANGHAI = ZoneInfo("Asia/Shanghai")

DEFAULT_WEIGHTS = {
    "trend": 40.0,
    "flow": 25.0,
    "sentiment": 15.0,
    "fundamental": 10.0,
    "risk": 10.0,
}
DEFAULT_GATES = {
    "minAdv": 0.5,
    "minFfmc": 20.0,
    "minListed": 60,
}
GROUP_IDS = ("trend", "flow", "sentiment", "fundamental", "risk")
TREND_IDS = ("B1", "B2", "B3", "B4", "B5")
FLOW_IDS = ("B6", "B7", "B8", "B11")
FUNDAMENTAL_IDS = ("C1", "C2", "C3", "C4", "C5", "C6")
RISK_IDS = ("E1", "E2", "E3")
HARD_GATE_IDS = ("E4", "E5")
IMPLEMENTED_IDS = (
    tuple(f"A{i}" for i in range(1, 5))
    + tuple(f"B{i}" for i in range(1, 12))
    + tuple(f"C{i}" for i in range(1, 7))
    + tuple(f"D{i}" for i in range(1, 6))
    + tuple(f"E{i}" for i in range(1, 6))
)
PLACEHOLDER_IDS = ()
UNMIGRATED_IDS = ()

MIGRATION_NOTES = [
    "Percentile helper: the old rank_percentile_map sorted (code, value) tuples, which ordered by code instead of value; this layer sorts by value so direction-dependent B9/B10/B11 (and all direction percentiles) correctly reward higher values.",
    "C4: the old implementation treated a missing goodwill/accounts_receivable/inventories value as 0; this layer keeps it missing (no 0 fill) per the unified missing-data policy, so C4 coverage can be lower than the old site.",
    "E2: the old implementation used 0 for an unavailable upper-shadow ratio; this layer treats it as missing and does not emit a pseudo-zero risk value when the stock is at a 20-day high.",
    "E2: '20-day high' requires at least 15 valid adjusted closes in the trailing 20-day window; shorter snapshots return missing instead of a spurious low-risk 0.",
    "B4: no-drawdown is not_applicable only when the 60-return observation window is covered; with a shorter history it is missing.",
    "B9/B10: no event is not_applicable only when the event source is present; a missing event source is missing.",
    "B10: when an event row lacks net_amount/net_buy, the aggregated ratio is missing rather than adding the old implicit 0.",
    "E4: when the snapshot history is shorter than minListed and the listing date predates the snapshot, listing age is unverifiable and the gate fails with an explanatory reason rather than claiming the stock listed only N days ago.",
    "E4: an unavailable limit-up/limit-down source on the as-of date is unverifiable and fails the gate.",
    "E5: missing audit/announcement/news sources are not treated as adverse evidence (old behaviour), but coverage reports that the gate is only partially verifiable.",
    "Financial PIT: rows without a non-empty ann_date are not treated as visible; the old helper accepted an empty ann_date because '' <= asof.",
    "A/D layer: A1/A2 are keyword proxies from fina_mainbz product segments; no keyword match is missing/unverified (not 0). A3 no recent evidence is ignored. D1-D5 use only direct-company announcements/news, with no-source as missing and partial source (e.g. announcements only when majorNews is empty/limited) as info with coverage and a source note.",
    "D3/D5: source coverage is reported per stock; a covered source with no event yields the old zero/info semantics, while an uncovered source yields missing/None, not a neutral 0/False.",
]

E5_HARD_PATTERNS = [
    "立案", "行政处罚", "财务造假", "资金占用", "违规担保", "重大诉讼", "重大仲裁",
    "债务违约", "无法表示意见", "否定意见", "退市风险", "终止上市", "暂停上市", "破产",
    "被实施其他风险警示", "被实施退市风险警示", "涉嫌犯罪", "被采取强制措施", "违规占用",
]
D5_HARD_PATTERNS = E5_HARD_PATTERNS + [
    "业绩爆雷", "业绩预告修正", "业绩快报修正", "业绩下修", "商誉减值",
    "大额计提", "预亏", "首亏", "重大损失",
]

DIRECTION_SPECS = {
    "BK1782.DC": {
        "core": ["禽流感", "禽用", "兽用", "动物保健", "动物疫苗"],
        "key": ["流感疫苗", "流感", "疫苗", "生物制品", "检测", "诊断", "试剂", "抗病毒", "兽药"],
        "related": ["医药", "药业", "中成药", "胶囊", "针剂", "注射液", "血液制品", "原料药", "药品", "医疗", "健康", "养殖"],
        "a3": ["禽流感", "禽用", "兽用", "动物", "家禽", "流感", "疫苗", "生物制品", "兽药", "检测", "诊断", "防疫", "养殖", "生物安全"],
    },
    "BK0983.DC": {
        "core": ["核级", "核电", "核能", "核工业", "核安全", "辐射", "辐照", "防化", "核技术", "核污染", "中广核", "中核"],
        "key": ["防护", "净化", "吸附", "分离", "检测", "监测", "阀门", "泵", "环保", "应急", "新材料", "加速器", "仪表", "仪器", "传感"],
        "related": ["环保", "水务", "固废", "危废", "风电", "铸件", "机电", "重装", "软件", "材料", "专用设备", "通用设备"],
        "a3": ["核电", "核能", "核级", "核工业", "核技术", "核安全", "核污染", "核设施", "核医学", "中广核", "中核", "辐射", "辐照", "防化", "防护", "净化", "吸附", "分离", "检测", "监测", "应急", "加速器", "核废", "放射性"],
    },
    "BK1145.DC": {
        "core": ["谐波", "减速器", "执行器", "丝杠", "滚柱", "无框力矩", "关节", "机器人", "伺服", "编码器", "精密传动"],
        "key": ["电机", "轴承", "齿轮", "传动", "智能装备", "自动化", "精密", "数控", "机床", "传感器", "控制器", "驱动"],
        "related": ["汽车零部件", "机械", "零部件", "工业", "设备", "工具", "材料", "电子", "电器", "仪器"],
        "a3": ["机器人", "人形", "执行器", "减速器", "谐波", "丝杠", "滚柱", "无框力矩", "关节", "伺服", "精密传动", "电机", "编码器", "智能装备", "自动化", "数控", "机床"],
    },
    "BK1133.DC": {
        "core": ["ERP", "企业资源计划", "管理软件", "企业级软件", "工业软件", "信创", "工业互联网"],
        "key": ["软件", "系统集成", "服务外包", "云服务", "云计算", "数据库", "操作系统", "数字化", "信息化", "管理平台"],
        "related": ["信息技术", "技术服务", "供应链", "电商", "互联网", "数据", "人工智能", "咨询", "运维", "软件开发"],
        "a3": ["ERP", "企业资源", "管理软件", "企业级软件", "工业软件", "信创", "工业互联网", "软件", "系统集成", "数字化", "信息化", "云计算", "SaaS", "数据库", "数据要素"],
    },
    "BK0980.DC": {
        "core": ["不良资产", "不良债权", "债转股", "AMC", "困境资产", "金融资产投资", "资产经营"],
        "key": ["资产管理", "资产处置", "债务重组", "重整", "融资租赁", "投资管理", "债权", "保理", "化债"],
        "related": ["证券", "信托", "银行", "保险", "期货", "金融", "投资", "房地产", "城市更新", "基建", "建筑", "环保", "水务", "能源", "矿业", "实业"],
        "a3": ["不良资产", "债务重组", "债转股", "化债", "AMC", "资产管理", "资产处置", "重整", "困境", "债权", "保理", "融资租赁", "应收账款", "城投"],
    },
}

AGGREGATE_SEGMENTS = {
    "产品", "其他业务", "其他", "合计特别调整", "主营业务", "合计", "分部间抵销",
    "其他业务收入", "其他收入", "其他（补充）", "其他(补充)", "主营业务收入",
}

SEVERE_NEWS_PATTERNS = [
    "立案", "财务造假", "退市", "终止上市", "破产", "债务违约", "无法表示意见", "否定意见",
    "资金占用", "违规担保", "重大诉讼", "重大仲裁", "被处罚", "行政处罚",
]
NEGATIVE_NEWS_PATTERNS = [
    "处罚", "警示函", "监管函", "监管措施", "诉讼", "仲裁", "冻结", "亏损", "预亏", "下修",
    "预减", "下滑", "下降", "减持", "风险提示", "终止", "失败", "延期", "问询", "关注函",
    "更正", "辞职", "质押", "违约", "逾期", "减值", "爆雷", "被立案", "调查",
]
POSITIVE_STRONG_PATTERNS = [
    "重大突破", "重大合同", "获批上市", "获得注册证", "注册证获批", "首台套", "填补国内空白",
]
POSITIVE_PATTERNS = [
    "获批", "批准", "注册证", "注册申请", "注册批件", "注册受理", "获准注册", "药品注册",
    "医疗器械注册", "受理", "中标", "签订", "签署", "订单", "合同", "投产", "量产",
    "送样", "认证", "合作", "增持", "回购", "预增", "扭亏", "增长", "交付", "定点", "验收", "扩产",
]
EVIDENCE_PATTERNS = {
    1.0: ["已实现收入", "形成收入", "已实现销售", "收入贡献", "已形成利润", "贡献利润"],
    0.75: ["正式订单", "订单", "合同", "中标", "签订", "签署", "试产", "验收", "供货", "定点", "量产", "交付"],
    0.5: ["送样", "认证", "注册证", "注册申请", "注册受理", "注册批件", "获准注册", "药品注册",
          "医疗器械注册", "获批", "批准", "受理", "临床", "试验", "投产", "扩产", "产能", "样品", "验证"],
    0.25: ["规划", "意向", "战略合作", "合作", "框架协议", "备忘录", "MOU", "拟投资", "拟建设", "投资协议"],
}
NON_EVENT_DOC_PATTERNS = [
    "法律意见书", "核查意见", "专项说明", "审计报告", "评估报告", "财务报表", "募集说明书",
    "保荐机构", "持续督导", "验资报告", "内部控制审计", "独立董事意见", "公司章程（", "公司章程(",
]


_CATALOG_ROWS = [
    ("A1", "主线业务纯度", "方向归属与角色", None, "已映射产品收入占已披露产品收入的比例；仅作公开信息初筛。"),
    ("A2", "产业链地位", "方向归属与角色", None, "按产品分项关键词分级：一般配套 / 关键环节。"),
    ("A3", "受益可验证度", "方向归属与角色", None, "近90自然日公开公告的受益证据；无证据忽略。"),
    ("A4", "个股角色", "方向归属与角色", None, "根据硬门槛、趋势、容量、事件弹性规则生成的暂定角色。"),
    ("B1", "方向内相对强弱", "市场行为", "trend", "3/5/10/20日相对方向其余成员的超额收益，方向内百分位等权。"),
    ("B2", "领涨性与带动性", "市场行为", "trend", "10日方向上涨日个股收益分位 + 个股领先方向次日收益的Spearman相关。"),
    ("B3", "回调抗跌性", "市场行为", "trend", "最近20日方向下跌日的超额收益均值，方向内百分位。"),
    ("B4", "分歧修复速度", "市场行为", "trend", "方向近60日峰谷回撤事件后，自身价格修复速度按回撤深度加权。"),
    ("B5", "趋势结构完整度", "市场行为", "trend", "10/20日 signed efficiency ratio：区间收益 / 区间绝对路径长度。"),
    ("B6", "量价健康度", "市场行为", "flow", "20日收益与成交额对数的Spearman相关。"),
    ("B7", "成交活跃度与容量", "市场行为", "flow", "20日成交额中位数在方向内的百分位；不把容量不足当强势。"),
    ("B8", "大单资金行为", "市场行为", "flow", "5日大单净额占成交额比例的均值与为正天数占比。"),
    ("B9", "短线情绪弹性", "市场行为", "sentiment", "5日涨停数、20日最高连板、过去10日涨停次日溢价、5日炸板率；仅事件样本评分。"),
    ("B10", "龙虎榜与机构席位行为", "市场行为", "sentiment", "20日龙虎榜净额、机构席位净买、大宗交易溢价、上榜频率；仅事件样本评分。"),
    ("B11", "筹码状态与获利盘压力", "市场行为", "flow", "成本85%与15%分位价差越小得分越高；获利盘仅背景展示。"),
    ("C1", "收入与利润增长", "基本面验证", "fundamental", "营收同比、扣非净利润同比及二者较上一报告期变化；同行业同报告期百分位。"),
    ("C2", "业绩预告与业绩快报", "基本面验证", "fundamental", "最新预告中值或业绩快报同比；同行业同报告期百分位。"),
    ("C3", "盈利质量", "基本面验证", "fundamental", "经营现金流/净利润、毛利率同比、ROE同比、扣非净利润占比；同行业同报告期百分位。"),
    ("C4", "财务安全", "基本面验证", "fundamental", "负债率、商誉、应收、存货、现金对流动负债覆盖；安全方向同行业同报告期百分位。"),
    ("C5", "估值透支度", "基本面验证", "fundamental", "PE_TTM历史250日分位与PB同行业分位；分数越高=估值越不透支。"),
    ("C6", "分析师预期变化", "基本面验证", "fundamental", "当前30日与前30日同一预测期EPS中位数变化；两窗口各至少2份预测。"),
    ("D1", "7日事件冲击总分", "事件新闻参考", None, "关联性×情绪档位×来源可信度×时间衰减，事件去重、单事件封顶±1后加总；不计入综合分。"),
    ("D2", "正向/负向冲击拆解", "事件新闻参考", None, "分别汇总事件冲击正值与负值。"),
    ("D3", "最新重大事件冲击", "事件新闻参考", None, "最近2个可见交易日首次出现的事件中取绝对冲击最大者。"),
    ("D4", "事件提及量与关注度", "事件新闻参考", None, "按关联性与时间衰减加权的事件提及，log1p压缩；不带情绪方向。"),
    ("D5", "负面硬事件标记", "事件新闻参考", None, "近7日是否命中监管立案/处罚等硬负面。"),
    ("E1", "拥挤/过热风险", "风险与硬约束", "risk", "5日换手率均值与5日收益在自身近120日历史中的分位；越高越差。"),
    ("E2", "高位量价背离/滞涨", "风险与硬约束", "risk", "20日高位×[历史量能分位×(1−当日收益方向分位)+上影线比例]。"),
    ("E3", "波动与回撤风险", "风险与硬约束", "risk", "20日波动率与20日回撤的方向内百分位；越高越差。"),
    ("E4", "流动性硬约束", "风险与硬约束", None, "上市≥60交易日、ADVmed20≥0.5亿元、自由流通市值≥20亿元、非停牌、非连续封板。"),
    ("E5", "风险警示与治理风险", "风险与硬约束", None, "ST/*ST/退市、非标审计，以及近90日监管立案/处罚、资金占用、重大诉讼等公告。"),
]
INDICATOR_CATALOG = {
    row[0]: {"id": row[0], "name": row[1], "category": row[2], "score_group": row[3], "definition": row[4]}
    for row in _CATALOG_ROWS
}


# ---------------------------------------------------------------------------
# Small numeric helpers (ported from V0.2.1)
# ---------------------------------------------------------------------------

def _finite(x):
    return isinstance(x, (int, float, np.floating, np.integer)) and math.isfinite(float(x))


def _safe_float(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def _round(x, digits=2):
    return round(float(x), digits) if _finite(x) else None


def _mean_valid(values):
    vals = [float(v) for v in values if _finite(v)]
    return sum(vals) / len(vals) if vals else None


def _midrank_percentile(value, values):
    arr = sorted(float(v) for v in values if _finite(v))
    n = len(arr)
    if not n or not _finite(value):
        return None
    lo = bisect.bisect_left(arr, float(value))
    hi = bisect.bisect_right(arr, float(value))
    return (lo + 0.5 * (hi - lo)) / n


def _rank_percentile_map(values):
    # Sort by VALUE, not by the (code, value) tuple.  The old helper sorted the
    # tuple directly, which silently ordered by code; the intended formula is
    # a value percentile, and B9/B10/B11 direction would otherwise be wrong.
    items = sorted(
        ((k, float(v)) for k, v in values.items() if _finite(v)),
        key=lambda item: item[1],
    )
    n = len(items)
    if not n:
        return {}
    out = {}
    i = 0
    while i < n:
        j = i + 1
        while j < n and abs(items[j][1] - items[i][1]) <= 1e-14:
            j += 1
        q = (i + 0.5 * (j - i)) / n
        for k in range(i, j):
            out[items[k][0]] = q
        i = j
    return out


def _rankdata(a):
    a = np.asarray(a, dtype=float)
    order = np.argsort(a, kind="mergesort")
    ranks = np.empty(len(a), dtype=float)
    i = 0
    while i < len(a):
        j = i + 1
        while j < len(a) and a[order[j]] == a[order[i]]:
            j += 1
        ranks[order[i:j]] = (i + j - 1) / 2.0 + 1.0
        i = j
    return ranks


def _spearman(x, y):
    pairs = [(float(a), float(b)) for a, b in zip(x, y) if _finite(a) and _finite(b)]
    if len(pairs) < 3:
        return None
    xs = np.array([p[0] for p in pairs])
    ys = np.array([p[1] for p in pairs])
    rx, ry = _rankdata(xs), _rankdata(ys)
    rx -= rx.mean()
    ry -= ry.mean()
    den = math.sqrt(float(np.sum(rx * rx) * np.sum(ry * ry)))
    if den <= 1e-15:
        return None
    return _clamp(float(np.sum(rx * ry) / den), -1.0, 1.0)


def _compact_date(value):
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    digits = re.sub(r"\D", "", s)
    return digits[:8] if len(digits) >= 8 else None


def _iso_date(compact):
    if not compact or len(str(compact)) != 8:
        return None
    return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"


def _fmt_pct(value, digits=2, signed=False):
    if not _finite(value):
        return "—"
    if signed:
        return f"{value:+.{digits}f}%"
    return f"{value:.{digits}f}%"


def _fmt_num(value, digits=2, signed=False):
    if not _finite(value):
        return "—"
    if signed:
        return f"{value:+.{digits}f}"
    return f"{value:.{digits}f}"


def _normalize_weights(weights=None):
    if weights:
        raw = {k: max(0.0, float(weights.get(k, 0.0))) for k in GROUP_IDS}
    else:
        raw = dict(DEFAULT_WEIGHTS)
    total = sum(max(0.0, float(v)) for v in raw.values())
    if total <= 0:
        raw = dict(DEFAULT_WEIGHTS)
        total = sum(raw.values())
    return raw, {k: max(0.0, float(raw.get(k, 0.0))) / total for k in GROUP_IDS}


def _normalize_gates(gates=None):
    out = dict(DEFAULT_GATES)
    if gates:
        for key in ("minAdv", "minFfmc", "minListed"):
            if gates.get(key) is not None:
                out[key] = float(gates[key])
    return out


def composite_score(scores, weights=None):
    """Old S5 composite: available groups only, risk group carries a minus.

    Group scores are already 0-100.  Missing groups are excluded and the
    remaining weights are renormalised instead of being filled with 50 or 0.
    """
    raw, _ = _normalize_weights(weights)
    num = den = 0.0
    for group in GROUP_IDS:
        s = scores.get(group) if isinstance(scores, dict) else None
        if not _finite(s):
            continue
        w = max(0.0, float(raw.get(group, 0.0)))
        if w <= 0:
            continue
        den += w
        num += (-w * float(s)) if group == "risk" else (w * float(s))
    return _clamp(num / den, 0.0, 100.0) if den > 0 else None


# ---------------------------------------------------------------------------
# Financial PIT helpers (ported from V0.2.1)
# ---------------------------------------------------------------------------

def _latest_report(rows, code, asof, fields, report_type=False):
    """Return {end_date: row} visible at ``asof``, latest revision per period."""
    best = {}
    for row in rows or []:
        if str(row.get("ts_code")) != str(code):
            continue
        ann = str(row.get("ann_date") or "")
        end = str(row.get("end_date") or "")
        if not end or not ann or ann > asof or end > asof:
            continue
        if report_type and str(row.get("report_type") or "1") != "1":
            continue
        nonnull = sum(1 for f in fields if row.get(f) is not None)
        score = (ann, nonnull)
        old = best.get(end)
        if old is None or score >= old[0]:
            best[end] = (score, row)
    return {end: pair[1] for end, pair in best.items()}


def _build_period_maps(rows, asof, fields, report_type=False):
    by_code = defaultdict(list)
    for row in rows or []:
        by_code[str(row.get("ts_code"))].append(row)
    return {
        code: _latest_report(rr, code, asof, fields, report_type)
        for code, rr in by_code.items()
    }


def _latest_period(period_map):
    if not period_map:
        return None, None
    end = max(period_map)
    return end, period_map[end]


def _prior_year_end(end):
    if end and len(str(end)) >= 8:
        return str(int(str(end)[:4]) - 1) + str(end)[4:]
    return None


def _normalize_records(records, metrics, min_n=20):
    """Percentile-normalise one latest-period record per code by industry×period."""
    ind_groups = defaultdict(lambda: defaultdict(list))
    all_groups = defaultdict(lambda: defaultdict(list))
    rec_by_code = {}
    for rec in records:
        code = rec["code"]
        rec_by_code[code] = rec
        for metric in metrics:
            v = rec.get(metric)
            if _finite(v):
                ind_groups[(rec.get("industry"), rec.get("end"))][metric].append(float(v))
                all_groups[rec.get("end")][metric].append(float(v))
    for group in list(ind_groups.values()) + list(all_groups.values()):
        for arr in group.values():
            arr.sort()
    out = {}
    for code, rec in rec_by_code.items():
        out[code] = {}
        for metric in metrics:
            v = rec.get(metric)
            if not _finite(v):
                continue
            arr = ind_groups[(rec.get("industry"), rec.get("end"))][metric]
            fallback = False
            n = len(arr)
            if n < min_n:
                arr = all_groups[rec.get("end")][metric]
                fallback = True
                n = len(arr)
            out[code][metric] = {
                "q": _midrank_percentile(v, arr),
                "value": float(v),
                "fallback": fallback,
                "n": n,
            }
    return out


def _compute_fundamentals(financial_raw, asof, candidates, industry, series, panel=None):
    """C1-C6 at the latest PIT report, with industry×period percentiles."""
    fin = (financial_raw or {}).get("finance") or {}
    ind_fields = ["or_yoy", "dt_netprofit_yoy", "netprofit_yoy", "grossprofit_margin", "roe",
                  "debt_to_assets", "profit_dedt"]
    income_fields = ["revenue", "n_income", "n_income_attr_p"]
    balance_fields = ["total_share", "accounts_receiv", "inventories", "goodwill", "total_cur_liab",
                      "total_assets", "total_hldr_eqy_exc_min_int"]
    cash_fields = ["n_cashflow_act"]
    ind_by = _build_period_maps(fin.get("fina_indicator_vip") or [], asof, ind_fields)
    income_by = _build_period_maps(fin.get("income_vip") or [], asof, income_fields, report_type=True)
    balance_by = _build_period_maps(fin.get("balancesheet_vip") or [], asof, balance_fields, report_type=True)
    cash_by = _build_period_maps(fin.get("cashflow_vip") or [], asof, cash_fields, report_type=True)
    result = {c: {} for c in candidates}
    candidates_set = set(candidates)

    # ---------- C1 growth + change vs previous report ----------
    records, c1_raw = [], {}
    for code, pm in ind_by.items():
        ind = industry.get(code)
        if not ind:
            continue
        end, row = _latest_period(pm)
        if not end:
            continue
        ends = sorted(pm)
        prev = pm.get(ends[-2]) if len(ends) >= 2 else None
        grev = _safe_float(row.get("or_yoy"))
        gnp = _safe_float(row.get("dt_netprofit_yoy"))
        if gnp is None:
            gnp = _safe_float(row.get("netprofit_yoy"))
        vals = {
            "grev": grev / 100.0 if grev is not None else None,
            "gnp": gnp / 100.0 if gnp is not None else None,
        }
        if prev:
            p_grev = _safe_float(prev.get("or_yoy"))
            p_gnp = _safe_float(prev.get("dt_netprofit_yoy"))
            if p_gnp is None:
                p_gnp = _safe_float(prev.get("netprofit_yoy"))
            vals["dgrev"] = (vals["grev"] - p_grev / 100.0) if vals["grev"] is not None and p_grev is not None else None
            vals["dgnp"] = (vals["gnp"] - p_gnp / 100.0) if vals["gnp"] is not None and p_gnp is not None else None
        else:
            vals["dgrev"] = vals["dgnp"] = None
        records.append({"code": code, "end": end, "industry": ind, **vals})
        if code in candidates_set:
            c1_raw[code] = {"end": end, "metrics": vals}
    c1_norm = _normalize_records(records, ["grev", "gnp", "dgrev", "dgnp"])
    for code in candidates:
        raw_info = c1_raw.get(code)
        qs = c1_norm.get(code, {})
        valid = [(m, qs[m]) for m in ["grev", "gnp", "dgrev", "dgnp"] if m in qs and _finite(qs[m]["q"])]
        result[code]["C1"] = {
            "end": raw_info["end"] if raw_info else None,
            "metrics": raw_info["metrics"] if raw_info else {},
            "q": qs,
            "score": _mean_valid([q["q"] * 100 for _, q in valid]) if len(valid) >= 2 else None,
            "valid": len(valid),
        }

    # ---------- C2 forecast / express ----------
    forecast_by, express_by = defaultdict(list), defaultdict(list)
    for row in fin.get("forecast_vip") or []:
        ann = str(row.get("ann_date") or "")
        if ann and ann <= asof:
            forecast_by[str(row.get("ts_code"))].append(row)
    for row in fin.get("express_vip") or []:
        ann = str(row.get("ann_date") or "")
        if ann and ann <= asof:
            express_by[str(row.get("ts_code"))].append(row)

    def latest_event(rows):
        if not rows:
            return None
        max_ann = max(str(r.get("ann_date") or "") for r in rows)
        same = [r for r in rows if str(r.get("ann_date") or "") == max_ann]
        same.sort(key=lambda r: (
            str(r.get("update_flag") or "0"),
            str(r.get("end_date") or ""),
            sum(v is not None for v in r.values()),
        ))
        return same[-1]

    records2, c2_raw = [], {}
    for code in set(forecast_by) | set(express_by) | set(ind_by):
        ind = industry.get(code)
        if not ind:
            continue
        fc = latest_event(forecast_by.get(code, []))
        ex = latest_event(express_by.get(code, []))
        chosen = growth = None
        source = end = None
        if ex is not None and (fc is None or str(ex.get("ann_date")) >= str(fc.get("ann_date"))):
            end = str(ex.get("end_date") or "")
            ni = _safe_float(ex.get("n_income"))
            prev_ni = _safe_float((income_by.get(code) or {}).get(_prior_year_end(end), {}).get("n_income"))
            chosen = ex
            if ni is not None and prev_ni is not None and prev_ni > 0:
                growth = ni / prev_ni - 1.0
            source = "express"
        elif fc is not None:
            lo, hi = _safe_float(fc.get("p_change_min")), _safe_float(fc.get("p_change_max"))
            chosen = fc
            if lo is not None and hi is not None:
                growth = 0.5 * (lo + hi) / 100.0
            source = "forecast"
            end = str(fc.get("end_date") or "")
        if chosen is None or growth is None or not _finite(growth):
            continue
        records2.append({"code": code, "end": end, "industry": ind, "g": growth})
        if code in candidates_set:
            c2_raw[code] = {
                "end": end, "source": source, "growth": growth,
                "ann_date": str(chosen.get("ann_date") or ""),
                "type": chosen.get("type") if source == "forecast" else "业绩快报",
            }
    c2_norm = _normalize_records(records2, ["g"])
    for code in candidates:
        info = c2_raw.get(code)
        q = c2_norm.get(code, {}).get("g")
        result[code]["C2"] = {
            "info": info, "q": q,
            "score": q["q"] * 100 if q and _finite(q.get("q")) else None,
        }

    # ---------- C3 earnings quality ----------
    records3, c3_raw = [], {}
    for code, pm in ind_by.items():
        ind = industry.get(code)
        if not ind:
            continue
        end, row = _latest_period(pm)
        if not end:
            continue
        income_row = (income_by.get(code) or {}).get(end) or {}
        cash_row = (cash_by.get(code) or {}).get(end) or {}
        ni = _safe_float(income_row.get("n_income_attr_p"))
        if ni is None:
            ni = _safe_float(income_row.get("n_income"))
        cfo = _safe_float(cash_row.get("n_cashflow_act"))
        prev = pm.get(_prior_year_end(end))
        vals = {}
        vals["cashconv"] = cfo / ni if cfo is not None and ni is not None and ni > 0 else None
        gm = _safe_float(row.get("grossprofit_margin"))
        pgm = _safe_float(prev.get("grossprofit_margin")) if prev else None
        vals["gmdelta"] = gm - pgm if gm is not None and pgm is not None else None
        roe = _safe_float(row.get("roe"))
        proe = _safe_float(prev.get("roe")) if prev else None
        vals["roedelta"] = roe - proe if roe is not None and proe is not None else None
        dedt = _safe_float(row.get("profit_dedt"))
        vals["dedt_ratio"] = dedt / ni if dedt is not None and ni is not None and ni > 0 else None
        records3.append({"code": code, "end": end, "industry": ind, **vals})
        if code in candidates_set:
            c3_raw[code] = {"end": end, "metrics": vals}
    c3_norm = _normalize_records(records3, ["cashconv", "gmdelta", "roedelta", "dedt_ratio"])
    for code in candidates:
        raw_info = c3_raw.get(code, {"end": None, "metrics": {}})
        qs = c3_norm.get(code, {})
        valid = [m for m in ["cashconv", "gmdelta", "roedelta", "dedt_ratio"] if m in qs]
        result[code]["C3"] = {
            "end": raw_info["end"], "metrics": raw_info["metrics"], "q": qs,
            "score": _mean_valid([qs[m]["q"] * 100 for m in valid]) if len(valid) >= 2 else None,
            "valid": len(valid),
        }

    # ---------- C4 financial safety ----------
    records4, c4_raw = [], {}
    for code, pm in balance_by.items():
        ind = industry.get(code)
        if not ind:
            continue
        end, bal = _latest_period(pm)
        if not end:
            continue
        fin_row = (ind_by.get(code) or {}).get(end) or {}
        income_row = (income_by.get(code) or {}).get(end) or {}
        cash_row = (cash_by.get(code) or {}).get(end) or {}
        eq = _safe_float(bal.get("total_hldr_eqy_exc_min_int"))
        rev = _safe_float(income_row.get("revenue"))
        debt = _safe_float(fin_row.get("debt_to_assets"))
        # Missing goodwill/receivables/inventories are kept missing, not 0.
        gw = _safe_float(bal.get("goodwill"))
        recv = _safe_float(bal.get("accounts_receiv"))
        inv = _safe_float(bal.get("inventories"))
        cash = _safe_float(cash_row.get("n_cashflow_act"))
        cl = _safe_float(bal.get("total_cur_liab"))
        vals = {}
        vals["lev_safe"] = 1.0 - debt / 100.0 if debt is not None else None
        vals["gw_safe"] = 1.0 - gw / eq if gw is not None and eq is not None and eq > 0 else None
        vals["recv_safe"] = 1.0 - recv / rev if recv is not None and rev is not None and rev > 0 else None
        vals["inv_safe"] = 1.0 - inv / rev if inv is not None and rev is not None and rev > 0 else None
        vals["cashcov"] = cash / cl if cash is not None and cl is not None and cl > 0 else None
        raw_vals = {
            "lev": debt / 100.0 if debt is not None else None,
            "gw_ratio": gw / eq if gw is not None and eq is not None and eq > 0 else None,
            "recv_ratio": recv / rev if recv is not None and rev is not None and rev > 0 else None,
            "inv_ratio": inv / rev if inv is not None and rev is not None and rev > 0 else None,
            "cashcov": vals["cashcov"],
        }
        records4.append({"code": code, "end": end, "industry": ind, **vals})
        if code in candidates_set:
            c4_raw[code] = {"end": end, "metrics": vals, "raw": raw_vals}
    c4_norm = _normalize_records(records4, ["lev_safe", "gw_safe", "recv_safe", "inv_safe", "cashcov"])
    for code in candidates:
        raw_info = c4_raw.get(code, {"end": None, "metrics": {}, "raw": {}})
        qs = c4_norm.get(code, {})
        valid = [m for m in ["lev_safe", "gw_safe", "recv_safe", "inv_safe", "cashcov"] if m in qs]
        result[code]["C4"] = {
            "end": raw_info["end"], "metrics": raw_info["metrics"], "q": qs,
            "raw": raw_info["raw"],
            "score": _mean_valid([qs[m]["q"] * 100 for m in valid]) if len(valid) >= 2 else None,
            "valid": len(valid),
        }

    # ---------- C5 valuation stretch ----------
    # PB industry cross-section from the shared panel's last visible date.
    pb_ind, pb_all = defaultdict(list), []
    panel_last_date = None
    if panel is not None and not getattr(panel, "empty", True):
        panel_last_date = str(panel["trade_date"].max())
    if panel_last_date:
        last_rows = panel[panel["trade_date"] == panel_last_date]
        for row in last_rows.itertuples(index=False):
            code = str(getattr(row, "ts_code"))
            pb = _safe_float(getattr(row, "pb", None))
            ind = industry.get(code)
            if pb is not None and pb > 0 and ind:
                pb_ind[ind].append(pb)
                pb_all.append(pb)
        for arr in pb_ind.values():
            arr.sort()
        pb_all.sort()

    for code in candidates:
        s = series.get(code) or {}
        pe_arr = np.asarray(s.get("pe", np.array([])), dtype=float)
        pe_arr = pe_arr[np.isfinite(pe_arr) & (pe_arr > 0)]
        pe_arr = pe_arr[-250:]
        pe_cur = float(pe_arr[-1]) if len(pe_arr) else None
        vpe = _midrank_percentile(pe_cur, pe_arr) if pe_cur is not None and len(pe_arr) >= 60 else None
        pb_arr = np.asarray(s.get("pb", np.array([])), dtype=float)
        pb_arr = pb_arr[np.isfinite(pb_arr) & (pb_arr > 0)]
        pb_cur = float(pb_arr[-1]) if len(pb_arr) else None
        ind = industry.get(code)
        arr = pb_ind.get(ind, [])
        fallback = False
        if len(arr) < 20:
            arr = pb_all
            fallback = True
        vpb = _midrank_percentile(pb_cur, arr) if pb_cur is not None and arr else None
        vals = [x for x in (vpe, vpb) if x is not None]
        overprice = _mean_valid(vals)
        result[code]["C5"] = {
            "pe": pe_cur, "pb": pb_cur, "vpe": vpe, "vpb": vpb,
            "overprice": overprice, "pb_fallback": fallback,
            "score": 100.0 * (1.0 - overprice) if overprice is not None else None,
            "pe_n": int(len(pe_arr)), "pb_n": int(len(arr)),
        }

    # ---------- C6 analyst EPS revisions ----------
    t_date = date(int(asof[:4]), int(asof[4:6]), int(asof[6:8]))
    cur_start = t_date - timedelta(days=29)
    prev_end = cur_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=29)
    by_code_q = defaultdict(lambda: defaultdict(lambda: {"cur": [], "prev": []}))
    for row in fin.get("report_rc") or []:
        d = str(row.get("report_date") or "")
        if len(d) != 8:
            continue
        try:
            rd = date(int(d[:4]), int(d[4:6]), int(d[6:8]))
        except ValueError:
            continue
        eps = _safe_float(row.get("eps"))
        quarter = str(row.get("quarter") or "")
        if eps is None or not quarter or rd > t_date:
            continue
        if cur_start <= rd <= t_date:
            by_code_q[str(row.get("ts_code"))][quarter]["cur"].append(eps)
        elif prev_start <= rd <= prev_end:
            by_code_q[str(row.get("ts_code"))][quarter]["prev"].append(eps)
    records6, c6_raw = [], {}
    for code, quarters in by_code_q.items():
        ind = industry.get(code)
        if not ind:
            continue
        qualified = []
        for qn, bucket in quarters.items():
            if len(bucket["cur"]) < 2 or len(bucket["prev"]) < 2:
                continue
            mt = re.fullmatch(r"(\d{4})Q([1-4])", qn)
            if not mt:
                continue
            mc, mp = statistics.median(bucket["cur"]), statistics.median(bucket["prev"])
            if mp <= 0:
                continue
            year, qtr = int(mt.group(1)), int(mt.group(2))
            key = (0 if year >= t_date.year else 1, abs(year - t_date.year), -qtr)
            qualified.append((key, qn, year, mc, mp, mc / mp - 1.0,
                              len(bucket["cur"]), len(bucket["prev"])))
        if not qualified:
            continue
        qualified.sort(key=lambda x: x[0])
        _, qn, year, mc, mp, growth, nc, npv = qualified[0]
        records6.append({"code": code, "end": str(year), "industry": ind, "rev": growth})
        if code in candidates_set:
            c6_raw[code] = {
                "quarter": qn, "year": year, "growth": growth, "eps_now": mc,
                "eps_prev": mp, "count_now": nc, "count_prev": npv,
            }
    c6_norm = _normalize_records(records6, ["rev"])
    for code in candidates:
        raw_info = c6_raw.get(code)
        q = c6_norm.get(code, {}).get("rev")
        result[code]["C6"] = {
            "info": raw_info, "q": q,
            "score": q["q"] * 100 if q and _finite(q.get("q")) else None,
        }
    return result


# ---------------------------------------------------------------------------
# Event / governance helpers
# ---------------------------------------------------------------------------

def _parse_iso_datetime(value):
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SHANGHAI)
        return dt.astimezone(SHANGHAI)
    except (TypeError, ValueError):
        try:
            return datetime.fromtimestamp(float(value), SHANGHAI)
        except (TypeError, ValueError, OSError):
            return None


def _announcement_date(rec):
    dt = _parse_iso_datetime(rec.get("time"))
    if dt is None:
        ep = _safe_float(rec.get("epoch"))
        if ep is not None:
            dt = datetime.fromtimestamp(ep, SHANGHAI)
    return dt.date() if dt else None


def _classify_hard_negative(title, patterns):
    hits = [p for p in patterns if p in title]
    if any(k in title for k in ("防范", "管理办法", "管理制度", "实施细则", "专项制度", "制度》")):
        hits = [h for h in hits if h not in ("资金占用", "违规担保", "违规占用")]
    return hits


def _governance_evidence(announcements, cutoff_dt):
    if cutoff_dt is None:
        return []
    start = cutoff_dt.date() - timedelta(days=89)
    found, seen = [], set()
    for rec in announcements or []:
        d = _announcement_date(rec)
        if d is None or d < start or d > cutoff_dt.date():
            continue
        title = str(rec.get("title") or "")
        hits = _classify_hard_negative(title, E5_HARD_PATTERNS)
        if not hits or title in seen:
            continue
        seen.add(title)
        found.append({"title": title, "date": d.isoformat(), "url": rec.get("url"), "hits": hits})
    found.sort(key=lambda x: x["date"], reverse=True)
    return found


def _news_hard_events(major_news, name, code, cutoff_dt):
    if cutoff_dt is None:
        return []
    window_start = cutoff_dt - timedelta(days=7)
    clean_name = str(name or "").replace(" ", "")
    if len(clean_name) < 3:
        return []
    found, seen = [], set()
    for rec in major_news or []:
        dt = _parse_iso_datetime(rec.get("time"))
        if dt is None or dt < window_start or dt > cutoff_dt:
            continue
        title = str(rec.get("title") or "").strip()
        flat = title.replace(" ", "")
        if clean_name not in flat:
            continue
        hits = _classify_hard_negative(title, D5_HARD_PATTERNS)
        if not hits or title in seen:
            continue
        seen.add(title)
        found.append({"title": title, "date": dt.date().isoformat(), "url": rec.get("url"), "hits": hits})
    return found


def _edate_compact(edate):
    return str(edate).replace("-", "")


def classify_evidence(title):
    """Evidence level from announcement-title keywords (old V0.2.1 proxy)."""
    for level in (1.0, 0.75, 0.5, 0.25):
        if any(k in title for k in EVIDENCE_PATTERNS[level]):
            return level
    return None


def classify_news_sentiment(title):
    """Old 5-level news sentiment bucket (severe/negative/neutral/positive/strong)."""
    if any(k in title for k in SEVERE_NEWS_PATTERNS):
        return -1.0
    if any(k in title for k in NEGATIVE_NEWS_PATTERNS):
        return -0.5
    # Equity-incentive cancellation and supporting legal/audit documents are
    # not directional catalysts even when they contain words such as 回购/注册.
    if "回购注销" in title or "注销部分限制性股票" in title or any(k in title for k in NON_EVENT_DOC_PATTERNS):
        return 0.0
    if any(k in title for k in POSITIVE_STRONG_PATTERNS):
        return 1.0
    if any(k in title for k in POSITIVE_PATTERNS):
        return 0.5
    return 0.0


def source_credibility(source):
    """Source credibility/tier mapping ported from the old stock-radar."""
    s = str(source or "")
    if any(k in s for k in ["巨潮", "证监会", "交易所", "国务院", "人民政府", "国家药监局", "国家核安全局", "发改委", "工信部"]):
        return 1.0, "A"
    if any(k in s for k in ["证券时报", "上海证券报", "中国证券报", "证券日报", "财联社", "第一财经", "财新",
                            "21世纪经济报道", "每日经济新闻", "经济观察报", "新华网", "新华财经", "新华丝路",
                            "中国新闻网", "中新经纬", "央视网", "人民网", "中国证券网"]):
        return 0.85, "B"
    if any(k in s for k in ["雪球", "微博", "微信", "自媒体", "股吧"]):
        return 0.25, "D"
    if any(k in s for k in ["新浪", "同花顺", "东方财富", "华尔街见闻", "网易", "腾讯", "凤凰", "格隆汇", "老虎", "金融界", "和讯"]):
        return 0.60, "C"
    return 0.60, "C"


def norm_title(title):
    title = re.sub(r"<[^>]+>", "", str(title or ""))
    return re.sub(r"[\W_]+", "", title, flags=re.UNICODE).lower()


def announcement_group_key(title):
    """Collapse same-day supporting disclosures of the same corporate action."""
    if "限制性股票" in title or "股票期权" in title or "激励计划" in title:
        return "__equity_incentive__"
    if "回购" in title and ("注销" in title or "债权人" in title):
        return "__buyback_cancel__"
    if "变更注册资本" in title or "减少注册资本" in title or "通知债权人" in title:
        return "__capital_change__"
    if "股东会" in title:
        return "__shareholder_meeting__"
    if "董事会" in title and "决议" in title:
        return "__board_resolution__"
    if "监事会" in title and "决议" in title:
        return "__supervisor_resolution__"
    return None


def product_purity(rows, spec):
    """A1/A2 proxy from the latest disclosed product segments (old formula)."""
    spec = spec or {}
    by_end = defaultdict(list)
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("bz_code") or "P") == "P":
            by_end[str(row.get("end_date") or "")].append(row)
    if not by_end:
        return None
    end = max(by_end)
    segs = by_end[end]
    total_row = next((r for r in segs if str(r.get("bz_item") or "").strip() == "产品"
                      and _safe_float(r.get("bz_sales")) is not None), None)
    parts = [r for r in segs if str(r.get("bz_item") or "").strip() not in AGGREGATE_SEGMENTS]
    denominator = _safe_float(total_row.get("bz_sales")) if total_row else None
    if denominator is None or denominator <= 0:
        denominator = sum(
            _safe_float(r.get("bz_sales")) or 0.0 for r in parts
            if (_safe_float(r.get("bz_sales")) or 0.0) > 0
        )
    if not denominator or denominator <= 0:
        return None
    core = spec.get("core") or []
    key = spec.get("key") or []
    related = spec.get("related") or []
    matched = []
    for row in parts:
        label = str(row.get("bz_item") or "").strip()
        sales = _safe_float(row.get("bz_sales"))
        if not label or sales is None:
            continue
        low = label.lower()
        if any(k.lower() in low for k in core):
            matched.append({"label": label, "sales": sales, "tier": "core", "pos": 2 / 3})
        elif any(k.lower() in low for k in key):
            matched.append({"label": label, "sales": sales, "tier": "key", "pos": 2 / 3})
        elif any(k.lower() in low for k in related):
            matched.append({"label": label, "sales": sales, "tier": "related", "pos": 1 / 3})
    if not matched:
        return {"unverified": True, "end": end, "labels": []}
    numerator = sum(x["sales"] for x in matched if x["sales"] > 0)
    purity = _clamp(numerator / denominator, 0.0, 1.0)
    best = sorted(matched, key=lambda x: (x["pos"], x["sales"]), reverse=True)[0]
    matched.sort(key=lambda x: x["sales"], reverse=True)
    return {
        "unverified": False, "end": end, "purity": purity, "position": best["pos"],
        "positionLabel": "关键环节（关键词初筛）" if best["pos"] >= 2 / 3 else "一般配套（关键词初筛）",
        "matched": matched[:6], "matchedRevenue": numerator, "productRevenue": denominator,
    }


def a3_evidence(announcements, spec, cutoff_dt):
    """Recent 90-day, direction-relevant public evidence; absent evidence stays ignored."""
    if cutoff_dt is None:
        return []
    keywords = (spec or {}).get("a3") or []
    if not keywords:
        return []
    start = cutoff_dt.date() - timedelta(days=89)
    found, seen = [], set()
    for rec in announcements or []:
        if not isinstance(rec, dict):
            continue
        d = _announcement_date(rec)
        if d is None or d < start or d > cutoff_dt.date():
            continue
        title = str(rec.get("title") or "")
        if not any(k.lower() in title.lower() for k in keywords):
            continue
        level = classify_evidence(title)
        if level is None or title in seen:
            continue
        seen.add(title)
        found.append({"title": title, "date": d.isoformat(), "url": rec.get("url"), "level": level})
    found.sort(key=lambda x: (x["level"], x["date"]), reverse=True)
    return found


def news_articles_by_code(context, stock_info, candidate_codes, cutoff, dates, asof):
    """Associate direct-company announcements/news and aggregate D1-D5.

    The arithmetic is the old V0.2.1 reference layer.  The caller decides
    source coverage: with no source the returned zeros are ignored and the
    indicators become missing; partial source coverage is reported by coverage
    and the caller's source note.
    """
    context = context or {}
    candidate_set = set(candidate_codes)
    if cutoff is None:
        try:
            cutoff = datetime.strptime(str(asof), "%Y%m%d").replace(tzinfo=SHANGHAI) + timedelta(hours=23, minutes=59)
        except ValueError:
            cutoff = None
    if cutoff is None:
        return {}
    window_start = cutoff - timedelta(days=7)
    ann_by = context.get("announcements") if isinstance(context.get("announcements"), dict) else {}
    articles = defaultdict(list)
    for code in candidate_set:
        for rec in ann_by.get(code, []) or []:
            if not isinstance(rec, dict):
                continue
            d = _announcement_date(rec)
            if d is None or d < window_start.date() or d > cutoff.date():
                continue
            title = str(rec.get("title") or "").strip()
            if any(k in title for k in NON_EVENT_DOC_PATTERNS):
                continue
            articles[code].append({
                "title": title,
                "date": d.isoformat(), "url": rec.get("url"), "source": rec.get("source") or "巨潮资讯",
                "cred": 1.0, "tier": "A", "sent": classify_news_sentiment(rec.get("title") or ""),
                "hard": _classify_hard_negative(rec.get("title") or "", D5_HARD_PATTERNS),
                "kind": "announcement", "group": announcement_group_key(title),
            })
    # Only direct company mentions; broad industry news is intentionally not assigned.
    names_lower = sorted(
        ((code, str(obj.get("name") or "").replace(" ", "")) for code, obj in (stock_info or {}).items()
         if code in candidate_set and len(str(obj.get("name") or "").strip()) >= 3),
        key=lambda x: len(x[1]), reverse=True,
    )
    for rec in context.get("majorNews") or []:
        if not isinstance(rec, dict):
            continue
        dt = _parse_iso_datetime(rec.get("time"))
        if dt is None or dt < window_start or dt > cutoff:
            continue
        title = str(rec.get("title") or "").strip()
        flat = title.replace(" ", "")
        for code, name in names_lower:
            if name and name in flat:
                cred, tier = source_credibility(rec.get("source") or rec.get("src"))
                articles[code].append({
                    "title": title, "date": dt.date().isoformat(), "url": rec.get("url"),
                    "source": rec.get("source") or rec.get("src") or "未知来源",
                    "cred": cred, "tier": tier, "sent": classify_news_sentiment(title),
                    "hard": _classify_hard_negative(title, D5_HARD_PATTERNS), "kind": "news", "group": None,
                })
    asof_d = date(int(asof[:4]), int(asof[4:6]), int(asof[6:8]))
    # D3: the current premarket cutoff is the next visible session when it is after the last close.
    if cutoff.date() > asof_d:
        d = cutoff.date()
        while d.weekday() >= 5:
            d += timedelta(days=1)
        sessions = {asof, d.strftime("%Y%m%d")}
    else:
        sessions = set(dates[-2:])
    result = {}
    for code in candidate_set:
        arts = articles.get(code, [])
        groups = defaultdict(list)
        for art in arts:
            nt = norm_title(art["title"])
            if not nt:
                continue
            groups[(art["date"], art.get("group") or nt)].append(art)
        events = []
        d1 = d2p = d2n = attention = 0.0
        hard_any = False
        for (edate, _), group in groups.items():
            age = sum(1 for x in dates if _edate_compact(edate) < x <= asof)
            decay = 2.0 ** (-age / 2.0) if dates else 1.0
            raw_sum = sum(a["sent"] * a["cred"] for a in group)
            impact = _clamp(raw_sum * decay, -1.0, 1.0)
            mentions = sum(a["cred"] for a in group)
            attention += decay * math.log1p(mentions)
            d1 += impact
            d2p += max(impact, 0.0)
            d2n += min(impact, 0.0)
            is_hard = any(a["hard"] for a in group)
            hard_any = hard_any or is_hard
            top = max(group, key=lambda a: (a["cred"], a["kind"] == "announcement"))
            events.append({
                "title": top["title"], "date": edate, "time": top["date"], "source": top["source"],
                "url": top["url"], "tier": top["tier"], "cred": top["cred"], "sent": top["sent"],
                "impact": impact, "decay": decay, "age": age, "mentions": len(group),
                "hard": is_hard, "kind": top["kind"],
            })
        events.sort(key=lambda e: (e["date"], abs(e["impact"])), reverse=True)
        latest_candidates = [
            e for e in events
            if e["date"].replace("-", "") in sessions and abs(e["impact"]) > 1e-12
        ]
        latest = max(latest_candidates, key=lambda e: abs(e["impact"])) if latest_candidates else None
        result[code] = {
            "D1": d1, "D2pos": d2p, "D2neg": d2n, "D3": latest["impact"] if latest else None,
            "latestEvent": latest, "D4": attention, "D5": hard_any, "eventCount": len(events),
            "events": events[:16], "articles": len(arts),
        }
    return result


def _latest_audit(rows, asof):
    eligible = []
    for rec in rows or []:
        ann = str(rec.get("ann_date") or "")
        end = str(rec.get("end_date") or "")
        if ann and ann <= asof and end and end <= asof:
            eligible.append((end, ann, rec))
    if not eligible:
        return None
    eligible.sort(key=lambda x: (x[0], x[1]))
    return eligible[-1][2]


def _audit_is_nonstandard(result):
    text = str(result or "")
    if "标准无保留意见" in text and not any(k in text for k in ("强调", "持续经营", "其他事项", "保留意见（")):
        return False
    return bool(text)


# ---------------------------------------------------------------------------
# Direction / panel adaptation
# ---------------------------------------------------------------------------

def _codify_codes(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    out, seen = [], set()
    for item in value:
        if isinstance(item, dict):
            item = item.get("ts_code") or item.get("code")
        if item is None:
            continue
        item = str(item)
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def normalize_directions(directions, universe):
    """Return (direction_members, meta) from either supported direction shape.

    Accepted forms:
    * ``{"<direction_id>": ["code", ...]}``
    * old directions.json: ``{"selected": [...], "directionMembers": {...}}``
    * a list of ``{"id", "name", "rank", "members"/"codes"}`` records.

    The selected directions are fixed; this function never re-selects them.
    """
    universe = {str(c) for c in (universe or [])}
    if directions is None:
        members = sorted(universe)
        return {"__ALL__": members}, [{"id": "__ALL__", "name": "全部候选（未提供方向）", "rank": 1, "order": 0}]
    meta, members = [], {}
    if isinstance(directions, list):
        for idx, item in enumerate(directions):
            if not isinstance(item, dict):
                continue
            did = str(item.get("id") or item.get("direction_id") or item.get("code") or "")
            if not did:
                continue
            ms = item.get("members") or item.get("codes") or item.get("directionMembers") or []
            meta.append({"id": did, "name": str(item.get("fullName") or item.get("name") or did),
                         "rank": int(item.get("rank") or idx + 1), "order": idx})
            members[did] = _codify_codes(ms)
    elif isinstance(directions, dict):
        has_old_shape = any(k in directions for k in ("directionMembers", "selected", "directions"))
        if has_old_shape:
            dm = directions.get("directionMembers") or {}
            selected = directions.get("selected")
            if not selected and isinstance(directions.get("directions"), list):
                selected = directions["directions"]
            if isinstance(selected, list) and selected:
                for idx, item in enumerate(selected):
                    if not isinstance(item, dict):
                        continue
                    did = str(item.get("id") or item.get("direction_id") or item.get("code") or "")
                    if not did:
                        continue
                    ms = dm.get(did) if isinstance(dm, dict) and did in dm else (item.get("members") or item.get("codes") or [])
                    meta.append({"id": did, "name": str(item.get("fullName") or item.get("name") or did),
                                 "rank": int(item.get("rank") or idx + 1), "order": idx})
                    members[did] = _codify_codes(ms)
            else:
                for idx, (did, ms) in enumerate(dm.items()):
                    meta.append({"id": str(did), "name": str(did), "rank": idx + 1, "order": idx})
                    members[str(did)] = _codify_codes(ms)
        else:
            for idx, (did, ms) in enumerate(directions.items()):
                if isinstance(ms, dict):
                    ms = ms.get("members") or ms.get("codes") or []
                meta.append({"id": str(did), "name": str(did), "rank": idx + 1, "order": idx})
                members[str(did)] = _codify_codes(ms)
    else:
        raise ValueError("directions must be a mapping, a list, or None")
    if not meta:
        members = sorted(universe)
        meta = [{"id": "__ALL__", "name": "全部候选（方向输入为空）", "rank": 1, "order": 0}]
    meta.sort(key=lambda x: (x["rank"], x["order"]))
    return members, meta


def _make_series(frame, dates):
    """Align one stock's shared panel rows to the global date axis."""
    n = len(dates)
    if frame is None or getattr(frame, "empty", True):
        return {
            "close": np.full(n, np.nan), "open": np.full(n, np.nan),
            "high": np.full(n, np.nan), "low": np.full(n, np.nan),
            "amount": np.full(n, np.nan), "vol": np.full(n, np.nan),
            "adj_close": np.full(n, np.nan), "open_adj": np.full(n, np.nan),
            "high_adj": np.full(n, np.nan), "low_adj": np.full(n, np.nan),
            "ret": np.full(n, np.nan), "ret_3": np.full(n, np.nan), "ret_5": np.full(n, np.nan),
            "ret_10": np.full(n, np.nan), "ret_20": np.full(n, np.nan), "ret_60": np.full(n, np.nan),
            "er_10": np.full(n, np.nan), "er_20": np.full(n, np.nan),
            "turnover": np.full(n, np.nan), "turnover_5": np.full(n, np.nan),
            "rv_20": np.full(n, np.nan), "dd_20": np.full(n, np.nan),
            "us": np.full(n, np.nan), "adv_med_20": np.full(n, np.nan),
            "ffmc": np.full(n, np.nan), "free_share": np.full(n, np.nan),
            "pe": np.full(n, np.nan), "pb": np.full(n, np.nan),
            "flow": np.full(n, np.nan),
        }
    idx = frame.set_index("trade_date")

    def arr(col):
        if col not in idx.columns:
            return np.full(n, np.nan)
        return pd.to_numeric(idx[col].reindex(dates), errors="coerce").to_numpy(dtype=float)

    return {
        "close": arr("close"), "open": arr("open"), "high": arr("high"), "low": arr("low"),
        "amount": arr("amount"), "vol": arr("vol"),
        "adj_close": arr("adj_close"), "open_adj": arr("adj_open"),
        "high_adj": arr("adj_high"), "low_adj": arr("adj_low"),
        "ret": arr("ret_1d"), "ret_3": arr("ret_3"), "ret_5": arr("ret_5"),
        "ret_10": arr("ret_10"), "ret_20": arr("ret_20"), "ret_60": arr("ret_60"),
        "er_10": arr("er_10"), "er_20": arr("er_20"),
        "turnover": arr("turnover_rate_f"), "turnover_5": arr("turnover_5"),
        "rv_20": arr("rv_20"), "dd_20": arr("dd_20"),
        "us": arr("us_ratio"), "adv_med_20": arr("adv_med_20"),
        "ffmc": arr("ffmc"), "free_share": arr("free_share"),
        "pe": arr("pe_ttm"), "pb": arr("pb"),
        "flow": arr("moneyflow_net_large"),
    }


def _self_risk_metrics(series):
    """E1-E3 self-history inputs from shared returns/turnover/risk factors."""
    out = {}
    for code, s in series.items():
        n = len(s["ret"])
        if n == 0:
            out[code] = {
                "to5": None, "r5": None, "q_to": None, "q_r5": None, "e1": None,
                "hpos": None, "hv": None, "us": None, "sigma": None, "dd": None,
                "e1_hist_n": 0, "e1_to_hist_n": 0, "close20_n": 0, "hv_n": 0,
            }
            continue
        hist_to, hist_r5 = [], []
        for j in range(max(5, n - 120), n):
            if _finite(s["turnover_5"][j]):
                hist_to.append(float(s["turnover_5"][j]))
            if _finite(s["ret_5"][j]):
                hist_r5.append(float(s["ret_5"][j]))
        cur_to = float(s["turnover_5"][-1]) if _finite(s["turnover_5"][-1]) else None
        cur_r5 = float(s["ret_5"][-1]) if _finite(s["ret_5"][-1]) else None
        q_to = _midrank_percentile(cur_to, hist_to) if cur_to is not None and len(hist_to) >= 60 else None
        q_r5 = _midrank_percentile(cur_r5, hist_r5) if cur_r5 is not None and len(hist_r5) >= 60 else None
        e1 = 0.5 * (q_to + q_r5) if q_to is not None and q_r5 is not None else None

        close20 = s["adj_close"][-20:]
        close20_n = int(np.isfinite(close20).sum())
        hpos = None
        if _finite(s["adj_close"][-1]) and close20_n >= 15:
            hpos = bool(s["adj_close"][-1] >= 0.95 * float(np.nanmax(close20)))
        amt_hist = s["amount"][-120:]
        amt_hist = amt_hist[np.isfinite(amt_hist) & (amt_hist > 0)]
        hv = (_midrank_percentile(float(s["amount"][-1]), [float(x) for x in amt_hist])
              if _finite(s["amount"][-1]) and len(amt_hist) >= 60 else None)
        us = float(s["us"][-1]) if _finite(s["us"][-1]) else None
        sigma = float(s["rv_20"][-1]) if _finite(s["rv_20"][-1]) else None
        dd = float(s["dd_20"][-1]) if _finite(s["dd_20"][-1]) else None
        out[code] = {
            "to5": cur_to, "r5": cur_r5, "q_to": q_to, "q_r5": q_r5, "e1": e1,
            "hpos": hpos, "hv": hv, "us": us, "sigma": sigma, "dd": dd,
            "e1_hist_n": len(hist_r5), "e1_to_hist_n": len(hist_to),
            "close20_n": close20_n, "hv_n": int(len(amt_hist)),
        }
    return out


def _direction_market_metrics(members, dates, series, limits_by_date, limits_source_days,
                              top_list, top_inst, block, cyq, info):
    """Compute raw B1-B11 and E3 cross-sectional inputs for one direction."""
    n_dates = len(dates)
    date_i = {d: i for i, d in enumerate(dates)}
    peers = [c for c in members if c in series]
    if not peers or n_dates == 0:
        return {}
    out = {c: {} for c in peers}

    direction_daily = np.full(n_dates, np.nan)
    for i in range(1, n_dates):
        arr = [series[c]["ret"][i] for c in peers if _finite(series[c]["ret"][i])]
        if arr:
            direction_daily[i] = sum(arr) / len(arr)

    # B1: multi-horizon excess return vs the other direction members.
    for c in peers:
        s = series[c]
        for h in (3, 5, 10, 20):
            out[c][f"excess_{h}"] = None
            ri = s[f"ret_{h}"][-1] if _finite(s[f"ret_{h}"][-1]) else None
            if ri is None:
                continue
            rr = [series[o][f"ret_{h}"][-1] for o in peers
                  if o != c and _finite(series[o][f"ret_{h}"][-1])]
            if rr:
                out[c][f"excess_{h}"] = float(ri) - sum(rr) / len(rr)

    # B2: up-day capture and lead/lag correlation.
    start10 = max(1, n_dates - 10)
    up_days = [i for i in range(start10, n_dates) if _finite(direction_daily[i]) and direction_daily[i] > 0]
    daily_q = {}
    for d_i in range(max(1, n_dates - 20), n_dates):
        vals = {c: series[c]["ret"][d_i] for c in peers if _finite(series[c]["ret"][d_i])}
        daily_q[d_i] = _rank_percentile_map(vals)
    for c in peers:
        lup_vals = [daily_q[d][c] for d in up_days if c in daily_q.get(d, {})]
        lup = sum(lup_vals) / len(lup_vals) if len(lup_vals) >= 4 else None
        lead, follow = [], []
        for s_idx in range(start10, n_dates - 1):
            ri = series[c]["ret"][s_idx]
            vals = [series[o]["ret"][s_idx + 1] for o in peers
                    if o != c and _finite(series[o]["ret"][s_idx + 1])]
            if _finite(ri) and vals:
                lead.append(float(ri))
                follow.append(sum(vals) / len(vals))
        lag = _spearman(lead, follow) if len(lead) >= 8 else None
        out[c]["b2_lup"] = lup
        out[c]["b2_llag"] = lag
        out[c]["b2_lag_n"] = len(lead)
        out[c]["b2_up_days"] = len(up_days)

    # B3: down-day resilience.
    start20 = max(1, n_dates - 20)
    down_days = [i for i in range(start20, n_dates) if _finite(direction_daily[i]) and direction_daily[i] < 0]
    for c in peers:
        vals = []
        for d in down_days:
            ri = series[c]["ret"][d]
            peers_vals = [series[o]["ret"][d] for o in peers if o != c and _finite(series[o]["ret"][d])]
            if _finite(ri) and peers_vals:
                vals.append(float(ri) - sum(peers_vals) / len(peers_vals))
        out[c]["b3_def"] = sum(vals) / len(vals) if len(vals) >= 4 else None
        out[c]["b3_days"] = len(down_days)
        out[c]["b3_valid_days"] = len(vals)

    # B4: direction drawdown episodes over the last 60 returns.
    start60 = max(1, n_dates - 61)
    path = [0.0]
    for i in range(start60 + 1, n_dates):
        r = direction_daily[i]
        path.append(path[-1] + float(r) if _finite(r) else path[-1])
    episodes = []
    peak_k, peak_v = 0, path[0]
    in_dd, trough_k, trough_v = False, 0, 0.0
    for k in range(1, len(path)):
        v = path[k]
        if not in_dd:
            if v >= peak_v:
                peak_k, peak_v = k, v
            elif peak_v - v >= 0.03:
                in_dd, trough_k, trough_v = True, k, v
        else:
            if v < trough_v:
                trough_k, trough_v = k, v
            if v >= peak_v:
                depth = peak_v - trough_v
                if depth >= 0.03:
                    episodes.append((peak_k, trough_k, depth))
                in_dd = False
                peak_k, peak_v = k, v
    if in_dd and peak_v - trough_v >= 0.03:
        episodes.append((peak_k, trough_k, peak_v - trough_v))
    returns_used = max(0, n_dates - start60 - 1)
    for c in peers:
        price = series[c]["adj_close"]
        num = den = 0.0
        count = 0
        for pk, tk, depth in episodes:
            pi = start60 + pk
            qi = start60 + tk
            if pi >= n_dates or qi >= n_dates or not _finite(price[pi]):
                continue
            tau = n_dates - 1 - qi + 1
            for u in range(qi, n_dates):
                if _finite(price[u]) and price[u] >= price[pi] and u >= qi:
                    tau = u - qi
                    break
            num += depth / (1.0 + tau)
            den += depth
            count += 1
        out[c]["b4_events"] = count
        out[c]["b4_speed"] = num / den if den > 0 and count > 0 else None
        out[c]["b4_episodes"] = [
            {"peak": dates[start60 + p], "trough": dates[start60 + t], "depth": d}
            for p, t, d in episodes
        ]
        out[c]["b4_returns_used"] = returns_used

    # B5/B6/B7 on each stock's own shared factors.
    for c in peers:
        s = series[c]
        out[c]["er_10"] = float(s["er_10"][-1]) if _finite(s["er_10"][-1]) else None
        out[c]["er_20"] = float(s["er_20"][-1]) if _finite(s["er_20"][-1]) else None
        r20 = np.asarray(s["ret"][-20:], dtype=float)
        a20 = np.asarray(s["amount"][-20:], dtype=float)
        valid = np.isfinite(r20) & np.isfinite(a20) & (a20 > 0)
        out[c]["b6_vp"] = _spearman(r20[valid], np.log(a20[valid])) if valid.sum() >= 15 else None
        out[c]["b6_n"] = int(valid.sum())
        av = a20[np.isfinite(a20) & (a20 > 0)]
        out[c]["adv_n"] = int(len(av))
        out[c]["adv_med"] = float(s["adv_med_20"][-1]) if _finite(s["adv_med_20"][-1]) else None

    # B8: five most recent days of large-order flow.
    for c in peers:
        s = series[c]
        ratios = []
        for d_i in range(max(0, n_dates - 5), n_dates):
            f = s["flow"][d_i]
            amount = s["amount"][d_i]
            if _finite(f) and _finite(amount) and amount > 0:
                ratios.append(float(f) * 10.0 / float(amount))
        out[c]["b8_fbar"] = _mean_valid(ratios) if len(ratios) >= 4 else None
        out[c]["b8_fpos"] = (sum(1 for v in ratios if v > 0) / len(ratios)) if len(ratios) >= 4 else None
        out[c]["b8_n"] = len(ratios)

    # B9: limit-up / failed-board events (source: core marketDays[*].limits).
    window20 = dates[-20:]
    b9_covered = sum(1 for dt in window20 if dt in limits_source_days)
    b9_source_present = bool(limits_source_days)
    for c in peers:
        is_st_name = "ST" in str((info.get(c) or {}).get("name") or "").upper() or "退" in str((info.get(c) or {}).get("name") or "")
        k5 = z5 = max_height = 0
        for dt in dates[-5:]:
            ev = (limits_by_date.get(dt, {}) or {}).get(c, [])
            k5 += sum(1 for e in ev if str(e.get("limit")) == "U")
            z5 += sum(1 for e in ev if str(e.get("limit")) == "Z")
        has_event = False
        for dt in window20:
            ev = (limits_by_date.get(dt, {}) or {}).get(c, [])
            if any(str(e.get("limit")) in ("U", "Z") for e in ev):
                has_event = True
            for e in ev:
                if str(e.get("limit")) == "U" and _finite(_safe_float(e.get("limit_times"))):
                    max_height = max(max_height, int(float(e.get("limit_times"))))
        premia = []
        for s_idx in range(max(1, n_dates - 11), n_dates - 1):
            dt = dates[s_idx]
            ev = (limits_by_date.get(dt, {}) or {}).get(c, [])
            if not any(str(e.get("limit")) == "U" for e in ev):
                continue
            open_adj = series[c]["open_adj"][s_idx + 1]
            close_adj = series[c]["adj_close"][s_idx]
            if _finite(open_adj) and _finite(close_adj) and open_adj > 0 and close_adj > 0:
                premia.append(math.log(float(open_adj) / float(close_adj)))
        out[c]["b9_event"] = has_event and not is_st_name
        out[c]["b9_has_limit"] = has_event
        out[c]["b9_k5"] = k5
        out[c]["b9_z5"] = z5
        out[c]["b9_h20"] = max_height
        out[c]["b9_popen"] = _mean_valid(premia) if premia else None
        out[c]["b9_fr5"] = z5 / (k5 + z5) if (k5 + z5) > 0 else 0.0
        out[c]["b9_source_present"] = b9_source_present
        out[c]["b9_window_coverage"] = b9_covered / 20.0

    # B10: LHB, institutional seats and block trades.
    top_list_source = top_list is not None
    top_inst_source = top_inst is not None
    block_source = block is not None
    lhb_covered = sum(1 for dt in window20 if top_list is not None and dt in top_list)
    block_covered = sum(1 for dt in window20 if block is not None and dt in block)
    for c in peers:
        total_amount = 0.0
        for dt in window20:
            i = date_i.get(dt)
            if i is not None and _finite(series[c]["amount"][i]):
                total_amount += float(series[c]["amount"][i]) * 1000.0  # 千元 -> 元
        lhb_net = lhb_days = inst_net = inst_days = inst_seen = 0
        lhb_net_missing = False
        inst_net_missing = False
        if top_list is not None:
            for dt in window20:
                rows = (top_list.get(dt, {}) or {}).get(c) or []
                if rows:
                    lhb_days += 1
                    row = max(rows, key=lambda x: _safe_float(x.get("amount")) or 0.0)
                    net_amount = _safe_float(row.get("net_amount"))
                    if net_amount is None:
                        lhb_net_missing = True
                    else:
                        lhb_net += net_amount
        if top_inst is not None:
            for dt in window20:
                irows = (top_inst.get(dt, {}) or {}).get(c) or []
                if irows:
                    inst_seen += 1
                    uniq = {}
                    for row in irows:
                        key = (str(row.get("exalter")), _safe_float(row.get("buy")),
                               _safe_float(row.get("sell")), _safe_float(row.get("net_buy")))
                        uniq[key] = row
                    if any("机构专用" in str(row.get("exalter") or "") for row in uniq.values()):
                        inst_days += 1
                    for row in uniq.values():
                        if "机构专用" in str(row.get("exalter") or ""):
                            net_buy = _safe_float(row.get("net_buy"))
                            if net_buy is None:
                                inst_net_missing = True
                            else:
                                inst_net += net_buy
        bt_num = bt_den = 0.0
        bt_days = 0
        if block is not None:
            for dt in window20:
                rows = (block.get(dt, {}) or {}).get(c) or []
                if not rows:
                    continue
                bt_days += 1
                i = date_i.get(dt)
                close_raw = series[c]["close"][i] if i is not None else None
                if not _finite(close_raw) or close_raw <= 0:
                    continue
                for row in rows:
                    price = _safe_float(row.get("price"))
                    amt = _safe_float(row.get("amount"))
                    if price and price > 0 and amt and amt > 0:
                        bt_num += amt * math.log(price / float(close_raw))
                        bt_den += amt
        out[c]["b10_lhb_event"] = lhb_days > 0
        out[c]["b10_inst_available"] = lhb_days > 0 and top_inst_source
        out[c]["b10_block_event"] = bt_days > 0
        out[c]["b10_event"] = lhb_days > 0 or bt_days > 0
        out[c]["b10_lhb_net"] = (lhb_net / total_amount
                                  if lhb_days > 0 and total_amount > 0 and not lhb_net_missing else None)
        out[c]["b10_inst_net"] = (inst_net / total_amount
                                  if top_inst_source and lhb_days > 0 and total_amount > 0
                                  and not inst_net_missing else None)
        out[c]["b10_bt_prem"] = bt_num / bt_den if bt_days > 0 and bt_den > 0 else None
        out[c]["b10_lhb_freq"] = lhb_days / 20.0 if lhb_days > 0 else None
        out[c]["b10_lhb_days"] = lhb_days
        out[c]["b10_block_days"] = bt_days
        out[c]["b10_inst_days"] = inst_days
        out[c]["b10_inst_seen"] = inst_seen
        out[c]["b10_lhb_source_present"] = top_list_source
        out[c]["b10_inst_source_present"] = top_inst_source
        out[c]["b10_block_source_present"] = block_source
        out[c]["b10_lhb_window_coverage"] = lhb_covered / 20.0
        out[c]["b10_block_window_coverage"] = block_covered / 20.0

    # B11: chip concentration.
    for c in peers:
        q = (cyq or {}).get(c) or {}
        lo, hi = _safe_float(q.get("cost_15pct")), _safe_float(q.get("cost_85pct"))
        out[c]["b11_cs"] = math.log(hi / lo) if lo and hi and lo > 0 and hi > 0 else None
        out[c]["b11_winner"] = _safe_float(q.get("winner_rate"))
        out[c]["b11_weight_avg"] = _safe_float(q.get("weight_avg"))
        out[c]["b11_cost15"] = lo
        out[c]["b11_cost85"] = hi
    return out, direction_daily, daily_q


def _score_direction_components(m):
    """Percentile-normalise B1-B11 and E3 inside one direction."""
    codes = list(m)
    qmaps = {}

    def qmap(name, values, transform=None):
        raw = {}
        for c in codes:
            v = values(c)
            if v is not None and _finite(v):
                raw[c] = transform(v) if transform else v
        qmaps[name] = _rank_percentile_map(raw)

    for h in (3, 5, 10, 20):
        qmap(f"excess_{h}", lambda c, h=h: m[c].get(f"excess_{h}"))
    qmap("b2_llag", lambda c: m[c].get("b2_llag"))
    qmap("b3_def", lambda c: m[c].get("b3_def"))
    qmap("b4_speed", lambda c: m[c].get("b4_speed"))
    for h in (10, 20):
        qmap(f"er_{h}", lambda c, h=h: m[c].get(f"er_{h}"))
    qmap("b6_vp", lambda c: m[c].get("b6_vp"))
    qmap("adv_med", lambda c: m[c].get("adv_med"), lambda v: math.log1p(v))
    qmap("b8_fbar", lambda c: m[c].get("b8_fbar"))
    qmap("b8_fpos", lambda c: m[c].get("b8_fpos"))
    event9 = [c for c in codes if m[c].get("b9_event")]
    for name, fn in {
        "b9_k5": lambda c: m[c].get("b9_k5"),
        "b9_h20": lambda c: m[c].get("b9_h20"),
        "b9_popen": lambda c: m[c].get("b9_popen"),
        "b9_fr5": lambda c: 1.0 - m[c].get("b9_fr5") if _finite(m[c].get("b9_fr5")) else None,
    }.items():
        qmaps[name] = _rank_percentile_map({c: fn(c) for c in event9 if _finite(fn(c))})
    event10 = [c for c in codes if m[c].get("b10_event")]
    for name, fn in {
        "b10_lhb_net": lambda c: m[c].get("b10_lhb_net"),
        "b10_inst_net": lambda c: m[c].get("b10_inst_net"),
        "b10_bt_prem": lambda c: m[c].get("b10_bt_prem"),
        "b10_lhb_freq": lambda c: m[c].get("b10_lhb_freq"),
    }.items():
        qmaps[name] = _rank_percentile_map({c: fn(c) for c in event10 if _finite(fn(c))})
    qmap("b11_neg_cs", lambda c: m[c].get("b11_cs"), lambda v: -v)
    qmap("e3_sigma", lambda c: m[c].get("e3_sigma"))
    qmap("e3_dd", lambda c: m[c].get("e3_dd"))

    scores = {}
    for c in codes:
        sc = {}
        hs = [qmaps[f"excess_{h}"].get(c) for h in (3, 5, 10, 20)]
        hs = [q for q in hs if q is not None]
        sc["B1"] = _mean_valid(q * 100 for q in hs) if len(hs) >= 3 else None
        lup, lag = m[c].get("b2_lup"), qmaps["b2_llag"].get(c)
        sc["B2"] = (0.5 * (lup + lag) * 100.0) if lup is not None and lag is not None else None
        q = qmaps["b3_def"].get(c)
        sc["B3"] = q * 100 if q is not None else None
        q = qmaps["b4_speed"].get(c)
        sc["B4"] = q * 100 if q is not None else None
        ers = [qmaps[f"er_{h}"].get(c) for h in (10, 20)]
        ers = [q for q in ers if q is not None]
        sc["B5"] = _mean_valid(q * 100 for q in ers) if len(ers) >= 1 else None
        q = qmaps["b6_vp"].get(c)
        sc["B6"] = q * 100 if q is not None else None
        q = qmaps["adv_med"].get(c)
        sc["B7"] = q * 100 if q is not None else None
        fb, fp = qmaps["b8_fbar"].get(c), qmaps["b8_fpos"].get(c)
        sc["B8"] = (0.5 * (fb + fp) * 100.0) if fb is not None and fp is not None else None
        if m[c].get("b9_event"):
            parts = [qmaps[k].get(c) for k in ("b9_k5", "b9_h20", "b9_popen", "b9_fr5")]
            parts = [q for q in parts if q is not None]
            sc["B9"] = _mean_valid(q * 100 for q in parts) if parts else None
        else:
            sc["B9"] = None
        if m[c].get("b10_event"):
            parts = [qmaps[k].get(c) for k in ("b10_lhb_net", "b10_inst_net", "b10_bt_prem", "b10_lhb_freq")]
            parts = [q for q in parts if q is not None]
            sc["B10"] = _mean_valid(q * 100 for q in parts) if parts else None
        else:
            sc["B10"] = None
        q = qmaps["b11_neg_cs"].get(c)
        sc["B11"] = q * 100 if q is not None else None
        qs, qd = qmaps["e3_sigma"].get(c), qmaps["e3_dd"].get(c)
        sc["E3"] = (0.5 * (qs + qd) * 100.0) if qs is not None and qd is not None else None
        scores[c] = sc
    return scores, qmaps


# ---------------------------------------------------------------------------
# Indicator record helpers
# ---------------------------------------------------------------------------

def _subitem(key, label, raw=None, display="—", score=None, status=None, note=""):
    if status is None:
        status = "scored" if _finite(score) else ("info" if _finite(raw) else "missing")
    return {
        "key": key, "label": label,
        "raw_value": _round(raw, 8) if _finite(raw) else None,
        "display_value": display,
        "score_0_100": _round(score, 2) if _finite(score) else None,
        "status": status, "note": note,
    }


def _indicator(iid, status, *, raw_value=None, display_value="—", score=None, coverage=None,
               note="", subitems=None, evidence=None, source=""):
    cat = INDICATOR_CATALOG[iid]
    return {
        "id": iid, "name": cat["name"], "category": cat["category"], "score_group": cat["score_group"],
        "status": status,
        "raw_value": _round(raw_value, 8) if _finite(raw_value) else None,
        "display_value": display_value,
        "score_0_100": _round(score, 2) if _finite(score) else None,
        "coverage": _round(coverage, 4) if _finite(coverage) else None,
        "note": note or "",
        "subitems": subitems or [],
        "evidence": evidence or [],
        "source": source,
    }


def _placeholder_indicator(iid, note):
    return _indicator(iid, "missing", coverage=0.0, note=note)


def _direction_spec(direction_id, direction_specs=None):
    """Return the A1/A2/A3 keyword spec for one fixed direction."""
    base = DIRECTION_SPECS.get(direction_id, {})
    spec = {k: list(base.get(k, [])) for k in ("core", "key", "related", "a3")}
    if isinstance(direction_specs, dict) and direction_id in direction_specs:
        extra = direction_specs.get(direction_id) or {}
        for key in ("core", "key", "related", "a3"):
            if isinstance(extra.get(key), (list, tuple)):
                spec[key] = [str(x) for x in extra[key]]
    return spec


def classify_role(a1v, b1, b2, b7, b9, r5_pct, hard_pass):
    """Old V0.2.1 A4 role rule, now that A1 is available again."""
    if not hard_pass:
        return "门槛外/人工复核", "E4或E5硬门槛未通过，先处理可交易性/风险，再看分数。"
    if b9 is not None and b9 >= 75 and b1 is not None and b1 >= 60:
        return "情绪先锋", "涨停/炸板事件弹性分位≥75，且方向内相对强弱≥60。"
    if b1 is not None and b1 >= 75 and b7 is not None and b7 >= 55 and b2 is not None and b2 >= 60:
        return "趋势核心/容量中军", "相对强弱≥75、成交容量≥55、领涨性≥60。"
    if b1 is not None and b1 >= 62:
        return "二线核心", "相对强弱≥62，但未同时满足核心的容量/领涨条件。"
    if b1 is not None and b1 >= 50 and r5_pct is not None and r5_pct > 0:
        return "补涨", "相对强弱≥50且近5日上涨，但强度尚未达到二线核心阈值。"
    if a1v is not None and a1v < 8 and b1 is not None and b1 < 50:
        return "跟风/待验证", "产品纯度初筛<8%且相对强弱<50；名称概念暴露不等于真实受益，需验证。"
    return "待定", "证据或市场行为处于中间区间，等待方向阶段进一步确认。"


def _build_a_indicators(prod, a3ev, spec, announcement_source_available):
    out = {}
    has_product_keywords = bool(spec.get("core") or spec.get("key") or spec.get("related"))
    if prod and not prod.get("unverified"):
        out["A1"] = _indicator(
            "A1", "proxy", raw_value=prod["purity"], score=prod["purity"] * 100.0,
            display_value=_fmt_pct(prod["purity"] * 100.0, 1), coverage=1.0,
            note=f"基于{prod['end']}产品分项公开披露；按方向关键词映射，仅作初筛，不等同于利润/订单弹性。",
            subitems=[
                _subitem(x["label"], x["label"], x["sales"],
                         f"收入 {x['sales'] / 1e8:.2f}亿元 · {x['tier']}", None, status="info")
                for x in prod["matched"][:5]
            ],
            source="financial_raw.finance.mainbz (product segments)",
        )
        out["A2"] = _indicator(
            "A2", "proxy", raw_value=prod["position"], score=prod["position"] * 100.0,
            display_value=prod["positionLabel"], coverage=1.0,
            note="仅根据产品分项关键词分级：核心/专用标签给关键环节，一般标签给一般配套；未自动授予“卡位不可替代”，需研究复核。",
            subitems=[
                _subitem(x["label"], x["label"], x["pos"], x["tier"], None, status="info")
                for x in prod["matched"][:4]
            ],
            source="financial_raw.finance.mainbz (product segments)",
        )
    else:
        reason = "未匹配到方向产品标签" if prod and prod.get("unverified") else "无可用产品分项披露"
        if not has_product_keywords:
            reason += "（方向未配置 A1/A2 关键词）"
        out["A1"] = _indicator(
            "A1", "missing", display_value="未验证", coverage=0.0,
            note=f"{reason}；不因名称含概念词给高纯度。",
            source="financial_raw.finance.mainbz (product segments)",
        )
        out["A2"] = _indicator(
            "A2", "missing", display_value="待研究", coverage=0.0,
            note=f"{reason}；无法判断时不强判产业链地位。",
            source="financial_raw.finance.mainbz (product segments)",
        )
    if a3ev:
        best_level = max(x["level"] for x in a3ev)
        out["A3"] = _indicator(
            "A3", "proxy", raw_value=best_level, score=best_level * 100.0,
            display_value=f"证据等级 {best_level:.2f}", coverage=1.0,
            note=f"近90自然日有{len(a3ev)}条方向相关公告；取最高证据等级。仅为公告标题初筛。",
            evidence=a3ev[:5], source="candidate_context.announcements (title keywords)",
        )
    elif not announcement_source_available:
        out["A3"] = _indicator(
            "A3", "missing", display_value="公告源未覆盖", coverage=0.0,
            note="candidate_context.announcements 未覆盖该股票；无法检索近90日公告证据，不代表无证据。",
            source="candidate_context.announcements (title keywords)",
        )
    else:
        note = "近90自然日未筛到方向相关的订单/合同/注册/认证/投产等公开证据；不记0、不扣分、不阻断。"
        if not (spec.get("a3") or []):
            note = "方向未配置 A3 关键词；未筛到方向相关证据，忽略，不记0、不扣分、不阻断。"
        out["A3"] = _indicator(
            "A3", "ignored", display_value="忽略（无近期证据）", coverage=None,
            note=note, source="candidate_context.announcements (title keywords)",
        )
    return out


def _d_source_note(ann_source, news_source):
    if ann_source and news_source:
        return "公告与新闻源均覆盖。"
    if ann_source:
        return "重大新闻源未覆盖（majorNews 为空/不可用），仅基于公告标题；未覆盖≠中性。"
    if news_source:
        return "公告源未覆盖，仅基于新闻标题；未覆盖≠中性。"
    return "公告源与新闻源均未覆盖；不能视为中性。"


def _build_d_indicators(nd, coverage, ann_source, news_source):
    """D1-D5 reference indicators with explicit source coverage."""
    nd = nd or {}
    out = {}
    no_source = not _finite(coverage) or coverage <= 0
    source_note = _d_source_note(ann_source, news_source)
    # D is an info/reference layer (old status contract).  Partial source
    # coverage is carried by `coverage` + the source note, not by changing
    # the status away from old "info".
    base_status = "missing" if no_source else "info"
    source_sub = [
        _subitem("ann_source", "公告源覆盖", None, "是" if ann_source else "否", None,
                 status="info" if ann_source else "missing"),
        _subitem("news_source", "重大新闻源覆盖", None, "是" if news_source else "否", None,
                 status="info" if news_source else "missing"),
    ]
    if no_source:
        for iid in ("D1", "D2", "D4"):
            out[iid] = _indicator(
                iid, "missing", display_value="未覆盖", coverage=0.0,
                note="公告源与新闻源均未覆盖；D 参考层不能视为中性。" + source_note,
                subitems=source_sub,
                source="candidate_context.announcements/majorNews",
            )
        out["D3"] = _indicator(
            "D3", "missing", display_value="未覆盖", coverage=0.0,
            note="公告源与新闻源均未覆盖；无法判断最近2个可见交易日的新增事件。" + source_note,
            subitems=source_sub, source="candidate_context.announcements/majorNews",
        )
        out["D5"] = _indicator(
            "D5", "missing", display_value="未覆盖", coverage=0.0,
            note="公告源与新闻源均未覆盖；未覆盖≠无风险。" + source_note,
            subitems=source_sub, source="candidate_context.announcements/majorNews",
        )
        return out

    d1 = float(nd.get("D1", 0.0) or 0.0)
    d2p = float(nd.get("D2pos", 0.0) or 0.0)
    d2n = float(nd.get("D2neg", 0.0) or 0.0)
    d4 = float(nd.get("D4", 0.0) or 0.0)
    latest = nd.get("latestEvent")
    events = nd.get("events") or []
    event_count = int(nd.get("eventCount", 0) or 0)
    articles = int(nd.get("articles", 0) or 0)

    out["D1"] = _indicator(
        "D1", base_status, raw_value=d1, display_value=_fmt_num(d1, 3, True), coverage=coverage,
        note="7日事件净冲击；新闻独立参考，不计入综合分、不回测、不归档。" + source_note,
        subitems=source_sub + [
            _subitem("event_count", "事件数", event_count, str(event_count), None, status="info"),
            _subitem("articles", "文章数", articles, str(articles), None, status="info"),
        ],
        evidence=events[:6], source="candidate_context.announcements/majorNews",
    )
    out["D2"] = _indicator(
        "D2", base_status, display_value=f"正向 +{d2p:.3f} / 负向 {d2n:.3f}", coverage=coverage,
        note="正负冲击分别汇总；净值为正不代表没有重大利空。" + source_note,
        subitems=source_sub + [
            _subitem("d2_pos", "正向冲击合计", d2p, _fmt_num(d2p, 3, True), None, status="info"),
            _subitem("d2_neg", "负向冲击合计", d2n, _fmt_num(d2n, 3, True), None, status="info"),
        ],
        evidence=events[:6], source="candidate_context.announcements/majorNews",
    )
    if latest:
        out["D3"] = _indicator(
            "D3", "info", raw_value=latest.get("impact"),
            display_value=f"{_fmt_num(latest.get('impact'), 3, True)} · {latest.get('title')}",
            coverage=coverage,
            note="最近2个可见交易日中绝对冲击最大的新增事件；盘前新增按下一可见交易日处理。" + source_note,
            evidence=[latest], source="candidate_context.announcements/majorNews",
        )
    else:
        out["D3"] = _indicator(
            "D3", "not_applicable", display_value="近2个可见交易日无新增重大事件",
            coverage=coverage,
            note="最近2个可见交易日无新增重大事件。" + source_note,
            subitems=source_sub, source="candidate_context.announcements/majorNews",
        )
    out["D4"] = _indicator(
        "D4", base_status, raw_value=d4,
        display_value=f"关注度 {_fmt_num(d4, 2)} · {event_count}个事件 / {articles}篇文章",
        coverage=coverage,
        note="事件提及量按关联性与时间衰减加权，log1p压缩；不带情绪方向，高关注可为负。" + source_note,
        subitems=source_sub + [
            _subitem("event_count", "事件数", event_count, str(event_count), None, status="info"),
            _subitem("articles", "文章数", articles, str(articles), None, status="info"),
        ],
        evidence=events[:6], source="candidate_context.announcements/majorNews",
    )
    hard_events = [e for e in events if e.get("hard")]
    if nd.get("D5"):
        out["D5"] = _indicator(
            "D5", "fail", raw_value=1, display_value="命中硬负面", coverage=coverage,
            note="仅基于当前可用来源的公告标题与直接提及公司的新闻；未覆盖≠无风险，需回看原始公告。" + source_note,
            evidence=[{"title": e.get("title"), "date": e.get("date"), "url": e.get("url"),
                       "source": e.get("source")} for e in hard_events[:5]] or events[:5],
            source="candidate_context.announcements/majorNews",
        )
    else:
        out["D5"] = _indicator(
            "D5", base_status, raw_value=0, display_value="近7日未命中", coverage=coverage,
            note="仅基于当前可用来源的公告标题与直接提及公司的新闻；未覆盖≠无风险，需回看原始公告。" + source_note,
            subitems=source_sub, source="candidate_context.announcements/majorNews",
        )
    return out


def _build_fundamental_indicators(f, code):
    out = {}
    # C1
    c1 = f.get("C1") or {}
    c1q, c1m = c1.get("q", {}), c1.get("metrics", {})
    c1sub = []
    for key, label in (("grev", "营收同比"), ("gnp", "扣非净利同比"),
                       ("dgrev", "营收同比环比变化"), ("dgnp", "扣非同比环比变化")):
        val, q = c1m.get(key), c1q.get(key)
        c1sub.append(_subitem(
            key, label, val,
            (f"{_fmt_pct(val * 100, 2, True)} · 分位 {q['q'] * 100:.0f}" if val is not None and q else "缺失"),
            q["q"] * 100 if q and _finite(q.get("q")) else None,
            status="scored" if q and _finite(q.get("q")) else ("missing" if val is None else "info"),
            note=(f"行业样本不足，回退同报告期全市场(n={q.get('n')})" if q and q.get("fallback") else
                  (f"n={q.get('n')}" if q else "")),
        ))
    c1score = c1.get("score")
    c1_parts = []
    if c1m.get("grev") is not None:
        c1_parts.append(f"营收 {_fmt_pct(c1m['grev'] * 100, 1, True)}")
    if c1m.get("gnp") is not None:
        c1_parts.append(f"扣非 {_fmt_pct(c1m['gnp'] * 100, 1, True)}")
    out["C1"] = _indicator(
        "C1", "scored" if _finite(c1score) else "missing",
        score=c1score,
        coverage=(c1.get("valid", 0) / 4.0) if c1.get("end") else 0.0,
        display_value=" · ".join(c1_parts) if c1_parts else "—",
        note=(f"最新报告 {c1.get('end') or '—'}；可用 {c1.get('valid', 0)}/4 子项"
              + ("" if c1.get("end") else "；无可用财务数据")),
        subitems=c1sub, source="financial_raw.finance.fina_indicator_vip (PIT)",
    )
    # C2
    c2 = f.get("C2") or {}
    c2info, c2score = c2.get("info"), c2.get("score")
    c2sub = []
    if c2info:
        c2sub = [
            _subitem("growth", "增速", c2info.get("growth"), _fmt_pct(c2info["growth"] * 100, 2, True)),
            _subitem("end", "预测期", None, str(c2info.get("end") or "—"), status="info"),
            _subitem("source", "来源", None, str(c2info.get("source")), status="info"),
        ]
    out["C2"] = _indicator(
        "C2", "scored" if _finite(c2score) else "missing", score=c2score,
        coverage=1.0 if c2info else 0.0,
        raw_value=c2info.get("growth") if c2info else None,
        display_value=(f"{c2info.get('source')} · {c2info.get('type') or ''} · 同比 {_fmt_pct(c2info['growth'] * 100, 2, True)}"
                       if c2info else "无可用预告/快报"),
        note=("最新公告日的预告或快报；同日优先快报；预告取区间中值；至少需要同行业同报告期样本。" if c2info
              else "无可用业绩预告/快报，或缺少行业/预测期映射；不补 50。"),
        subitems=c2sub, source="financial_raw.finance.forecast_vip / express_vip / income_vip",
    )
    # C3
    c3 = f.get("C3") or {}
    c3q, c3m = c3.get("q", {}), c3.get("metrics", {})
    c3sub = []
    for key, label in (("cashconv", "经营现金流/净利润"), ("gmdelta", "毛利率同比变化(pct)"),
                       ("roedelta", "ROE同比变化(pct)"), ("dedt_ratio", "扣非净利占比")):
        val, q = c3m.get(key), c3q.get(key)
        c3sub.append(_subitem(
            key, label, val,
            (f"值 {_fmt_num(val, 3)} · 分位 {q['q'] * 100:.0f}" if val is not None and q else "缺失"),
            q["q"] * 100 if q and _finite(q.get("q")) else None,
            status="scored" if q and _finite(q.get("q")) else ("missing" if val is None else "info"),
            note=(f"行业样本不足，回退同报告期全市场(n={q.get('n')})" if q and q.get("fallback") else ""),
        ))
    c3score = c3.get("score")
    out["C3"] = _indicator(
        "C3", "scored" if _finite(c3score) else "missing", score=c3score,
        coverage=(c3.get("valid", 0) / 4.0) if c3.get("end") else 0.0,
        display_value=(f"现金流/净利 {_fmt_num(c3m.get('cashconv'), 2)} · 毛利率同比 {_fmt_num(c3m.get('gmdelta'), 2)}pct · ROE同比 {_fmt_num(c3m.get('roedelta'), 2)}pct"),
        note=(f"最新报告 {c3.get('end') or '—'}；可用 {c3.get('valid', 0)}/4 子项；亏损时现金流/扣非占比缺失，不补 0。"
              + ("" if c3.get("end") else "；无可用财务数据")),
        subitems=c3sub, source="financial_raw.finance.fina_indicator_vip / income_vip / cashflow_vip",
    )
    # C4
    c4 = f.get("C4") or {}
    c4q, c4raw = c4.get("q", {}), c4.get("raw", {})
    c4sub = []
    for key, mk, label in (("lev", "lev_safe", "资产负债率"), ("gw_ratio", "gw_safe", "商誉/权益"),
                           ("recv_ratio", "recv_safe", "应收账款/营收"), ("inv_ratio", "inv_safe", "存货/营收"),
                           ("cashcov", "cashcov", "经营现金流/流动负债")):
        val, q = c4raw.get(key), c4q.get(mk)
        c4sub.append(_subitem(
            key, label, val,
            (f"值 {_fmt_pct(val * 100, 2)} · 分位 {q['q'] * 100:.0f}" if val is not None and q else "缺失"),
            q["q"] * 100 if q and _finite(q.get("q")) else None,
            status="scored" if q and _finite(q.get("q")) else ("missing" if val is None else "info"),
            note=(f"行业样本不足，回退同报告期全市场(n={q.get('n')})" if q and q.get("fallback") else ""),
        ))
    c4score = c4.get("score")
    c4_parts = []
    if c4raw.get("lev") is not None:
        c4_parts.append(f"负债率 {_fmt_pct(c4raw['lev'] * 100, 1)}")
    if c4raw.get("gw_ratio") is not None:
        c4_parts.append(f"商誉/权益 {_fmt_pct(c4raw['gw_ratio'] * 100, 1)}")
    if c4raw.get("cashcov") is not None:
        c4_parts.append(f"现金覆盖 {_fmt_num(c4raw['cashcov'], 2)}")
    out["C4"] = _indicator(
        "C4", "scored" if _finite(c4score) else "missing", score=c4score,
        coverage=(c4.get("valid", 0) / 5.0) if c4.get("end") else 0.0,
        display_value=" · ".join(c4_parts) if c4_parts else "—",
        note=(f"最新报告 {c4.get('end') or '—'}；可用 {c4.get('valid', 0)}/5 子项；安全方向百分位（低负债/低商誉/低应收/低存货/高现金覆盖）。"
              "缺失商誉/应收/存货保持缺失，不按 0 处理。" + ("" if c4.get("end") else "；无可用财务数据")),
        subitems=c4sub, source="financial_raw.finance.balancesheet_vip / income_vip / cashflow_vip",
    )
    # C5
    c5 = f.get("C5") or {}
    c5sub = [
        _subitem("pe", "PE_TTM", c5.get("pe"), _fmt_num(c5.get("pe"), 2)),
        _subitem("pb", "PB", c5.get("pb"), _fmt_num(c5.get("pb"), 2)),
        _subitem("vpe", "PE历史分位", c5.get("vpe"), _fmt_pct((c5.get("vpe") or 0) * 100, 1) if c5.get("vpe") is not None else "不适用"),
        _subitem("vpb", "PB行业分位", c5.get("vpb"), _fmt_pct((c5.get("vpb") or 0) * 100, 1) if c5.get("vpb") is not None else "不适用"),
        _subitem("overprice", "估值透支均值", c5.get("overprice"), _fmt_pct((c5.get("overprice") or 0) * 100, 1) if c5.get("overprice") is not None else "—"),
    ]
    c5score = c5.get("score")
    c5avail = sum(1 for k in ("vpe", "vpb") if c5.get(k) is not None)
    out["C5"] = _indicator(
        "C5", "scored" if _finite(c5score) else "missing", score=c5score,
        raw_value=c5.get("overprice"),
        coverage=c5avail / 2.0,
        display_value=(f"PE历史分位 {_fmt_pct(c5['vpe'] * 100, 0) if c5.get('vpe') is not None else '不适用'} · PB行业分位 {_fmt_pct(c5['vpb'] * 100, 0) if c5.get('vpb') is not None else '不适用'}"),
        note=("PE_TTM 取自身近250个有效正值的分位(至少60个)，PB 取同申万一级行业当日分位"
              "(不足20只回退全市场)。数值越高越贵；分数越高=估值越不透支。"
              + (f" PE有效样本 {c5.get('pe_n', 0)}，PB横截面样本 {c5.get('pb_n', 0)}。")),
        subitems=c5sub, source="core_market.panel (pe_ttm/pb) + stock industry",
    )
    # C6
    c6 = f.get("C6") or {}
    c6info, c6score = c6.get("info"), c6.get("score")
    c6sub = []
    if c6info:
        c6sub = [
            _subitem("quarter", "预测期", None, str(c6info.get("quarter")), status="info"),
            _subitem("eps_prev", "前窗EPS中值", c6info.get("eps_prev"), _fmt_num(c6info.get("eps_prev"), 3)),
            _subitem("eps_now", "当前窗EPS中值", c6info.get("eps_now"), _fmt_num(c6info.get("eps_now"), 3)),
            _subitem("growth", "修正幅度", c6info.get("growth"), _fmt_pct(c6info["growth"] * 100, 2, True)),
            _subitem("counts", "覆盖数（当前/前窗）", None,
                     f"{c6info.get('count_now')} / {c6info.get('count_prev')}", status="info"),
        ]
    out["C6"] = _indicator(
        "C6", "scored" if _finite(c6score) else "missing", score=c6score,
        coverage=1.0 if c6info else 0.0,
        display_value=(f"{c6info['quarter']} · EPS中值 {_fmt_num(c6info.get('eps_prev'), 3)}→{_fmt_num(c6info.get('eps_now'), 3)} · 修正 {_fmt_pct(c6info['growth'] * 100, 2, True)}"
                       if c6info else "覆盖不足（未计分）"),
        note=("当前30日与前30日同一预测期EPS中位数变化，两个窗口各至少2份有效预测且前值>0；"
              "同行业×预测财年百分位。覆盖不足不回退中性；无覆盖≠负面。" if c6info
              else "分析师覆盖不足（两窗口各至少2份同一预测期有效预测）；按缺失处理，不补 50。"),
        subitems=c6sub, source="financial_raw.finance.report_rc",
    )
    return out


def _build_b_indicators(m, sc, qmaps, code):
    out = {}
    # B1
    b1sub, b1_avail = [], 0
    for h in (3, 5, 10, 20):
        raw = m.get(f"excess_{h}")
        q = (qmaps.get(f"excess_{h}") or {}).get(code)
        if raw is not None:
            b1_avail += 1
        b1sub.append(_subitem(
            f"excess_{h}", f"超额收益{h}日", raw,
            _fmt_pct(raw * 100, 2, True) if raw is not None else "窗口不足",
            q * 100 if q is not None else None,
            status="scored" if q is not None else ("info" if raw is not None else "missing"),
        ))
    b1 = sc.get("B1")
    out["B1"] = _indicator(
        "B1", "scored" if _finite(b1) else "missing", score=b1, coverage=b1_avail / 4.0,
        display_value=f"方向内超额收益分位（可用 {b1_avail}/4 窗口）",
        note="3/5/10/20日相对方向其余成员的对数超额收益；各窗口方向内百分位等权，至少3个窗口。",
        subitems=b1sub, source="shared panel ret_3/5/10/20",
    )
    # B2
    lup, lag = m.get("b2_lup"), m.get("b2_llag")
    qlag = (qmaps.get("b2_llag") or {}).get(code)
    b2 = sc.get("B2")
    b2sub = [
        _subitem("lup", "Lup 上涨日收益分位", lup, _fmt_num(lup * 100 if lup is not None else None, 1),
                 lup * 100 if lup is not None else None),
        _subitem("llag", "Llag 领先滞后相关", lag, _fmt_num(lag, 3),
                 qlag * 100 if qlag is not None else None),
        _subitem("up_days", "方向上涨日（近10日）", m.get("b2_up_days"), str(m.get("b2_up_days", 0)), None, status="info"),
        _subitem("lag_n", "领先滞后有效样本", m.get("b2_lag_n"), str(m.get("b2_lag_n", 0)), None, status="info"),
    ]
    out["B2"] = _indicator(
        "B2", "scored" if _finite(b2) else "missing", score=b2,
        coverage=((1 if lup is not None else 0) + (1 if qlag is not None else 0)) / 2.0,
        display_value=(f"上涨捕获 {lup:.2f} · 领先相关 {_fmt_num(lag, 2)}" if lup is not None else "—"),
        note="10日方向上涨日收益分位 + 个股领先方向次日收益的Spearman相关；相关不等于因果。至少4个上涨日、8个有效领先样本。",
        subitems=b2sub, source="shared panel ret_1d",
    )
    # B3
    b3 = sc.get("B3")
    b3def = m.get("b3_def")
    b3sub = [
        _subitem("b3_def", "方向下跌日平均超额", b3def,
                 _fmt_pct(b3def * 100, 2, True) if b3def is not None else "—",
                 (qmaps.get("b3_def") or {}).get(code) * 100 if (qmaps.get("b3_def") or {}).get(code) is not None else None),
        _subitem("down_days", "方向下跌日（近20日）", m.get("b3_days"), str(m.get("b3_days", 0)), None, status="info"),
        _subitem("valid_days", "有效超额日", m.get("b3_valid_days"), str(m.get("b3_valid_days", 0)), None, status="info"),
    ]
    out["B3"] = _indicator(
        "B3", "scored" if _finite(b3) else "missing", score=b3, raw_value=b3def,
        coverage=min(1.0, (m.get("b3_valid_days") or 0) / 4.0),
        display_value=_fmt_pct(b3def * 100, 2, True) if b3def is not None else "下跌日样本不足",
        note="最近20日方向下跌日，相对其余成员的平均超额；至少4个下跌日。",
        subitems=b3sub, source="shared panel ret_1d",
    )
    # B4
    b4 = sc.get("B4")
    b4speed = m.get("b4_speed")
    episodes = m.get("b4_episodes") or []
    returns_used = m.get("b4_returns_used", 0) or 0
    if _finite(b4):
        b4status = "scored"
    elif (m.get("b4_events") or 0) == 0 and returns_used >= 60:
        b4status = "not_applicable"
    else:
        b4status = "missing"
    b4cov = None if b4status == "not_applicable" else min(1.0, returns_used / 60.0)
    b4sub = [
        _subitem("b4_speed", "修复速度", b4speed, _fmt_num(b4speed, 3), None),
        _subitem("episodes", "回撤事件数", m.get("b4_events"), str(m.get("b4_events", 0)), None, status="info"),
        _subitem("history", "方向回看收益数", returns_used, f"{returns_used}/60", None,
                 status="info" if returns_used >= 60 else "missing",
                 note="" if returns_used >= 60 else "历史窗口不足"),
    ]
    for idx, ep in enumerate(episodes[:4]):
        b4sub.append(_subitem(f"episode_{idx}", "回撤幅度", ep["depth"],
                              f"自 {ep['peak']} 至 {ep['trough']} · {ep['depth'] * 100:.1f}%", None, status="info"))
    out["B4"] = _indicator(
        "B4", b4status, score=b4, raw_value=b4speed, coverage=b4cov,
        display_value=(f"修复速度 {_fmt_num(b4speed, 3)} · {m.get('b4_events', 0)}次回撤事件"
                       if b4speed is not None else ("历史窗口不足" if b4status == "missing" else "无方向回撤事件")),
        note=("最近60日方向累计路径中≥3%对数回撤；按回撤深度加权，衡量自身价格回到事件前自身高点的速度。"
              + ("" if returns_used >= 60 else f" 当前仅回看 {returns_used} 个方向收益。")),
        subitems=b4sub, source="shared panel adj_close + direction member returns",
    )
    # B5
    b5 = sc.get("B5")
    er10, er20 = m.get("er_10"), m.get("er_20")
    b5sub = [
        _subitem("er_10", "ER10", er10, _fmt_num(er10, 3),
                 (qmaps.get("er_10") or {}).get(code) * 100 if (qmaps.get("er_10") or {}).get(code) is not None else None),
        _subitem("er_20", "ER20", er20, _fmt_num(er20, 3),
                 (qmaps.get("er_20") or {}).get(code) * 100 if (qmaps.get("er_20") or {}).get(code) is not None else None),
    ]
    out["B5"] = _indicator(
        "B5", "scored" if _finite(b5) else "missing", score=b5,
        coverage=((1 if er10 is not None else 0) + (1 if er20 is not None else 0)) / 2.0,
        display_value=f"ER10 {_fmt_num(er10, 3)} · ER20 {_fmt_num(er20, 3)}",
        note="signed efficiency ratio = 区间收益 / 区间绝对路径长度（共享 panel er_10/er_20）；10/20日方向内分位等权。",
        subitems=b5sub, source="shared panel er_10/er_20",
    )
    # B6
    b6 = sc.get("B6")
    b6sub = [
        _subitem("b6_vp", "20日量价秩相关", m.get("b6_vp"), _fmt_num(m.get("b6_vp"), 3),
                 (qmaps.get("b6_vp") or {}).get(code) * 100 if (qmaps.get("b6_vp") or {}).get(code) is not None else None),
        _subitem("b6_n", "有效配对数", m.get("b6_n"), f"{m.get('b6_n', 0)}/15", None,
                 status="info" if (m.get("b6_n") or 0) >= 15 else "missing"),
    ]
    out["B6"] = _indicator(
        "B6", "scored" if _finite(b6) else "missing", score=b6, raw_value=m.get("b6_vp"),
        coverage=min(1.0, (m.get("b6_n") or 0) / 15.0),
        display_value=f"20日量价秩相关 {_fmt_num(m.get('b6_vp'), 3)}",
        note="20日收益与成交额对数的Spearman相关，至少15个有效配对；窗口不足为缺失。",
        subitems=b6sub, source="shared panel ret_1d/amount",
    )
    # B7
    b7 = sc.get("B7")
    adv_med = m.get("adv_med")
    adv_yi = adv_med / 100000.0 if adv_med is not None else None
    b7sub = [ _subitem("adv_med", "ADVmed20", adv_med,
                       f"{adv_yi:.2f}亿元" if adv_yi is not None else "—",
                       (qmaps.get("adv_med") or {}).get(code) * 100 if (qmaps.get("adv_med") or {}).get(code) is not None else None),
               _subitem("adv_n", "有效成交额天数", m.get("adv_n"), f"{m.get('adv_n', 0)}/15", None,
                        status="info" if (m.get("adv_n") or 0) >= 15 else "missing") ]
    out["B7"] = _indicator(
        "B7", "scored" if _finite(b7) else "missing", score=b7, raw_value=adv_med,
        coverage=min(1.0, (m.get("adv_n") or 0) / 15.0),
        display_value=f"20日成交额中位数 {adv_yi:.2f}亿元" if adv_yi is not None else "—",
        note="成交额中位数取对数后的方向内分位（共享 panel adv_med_20，单位千元，展示亿元）；容量约束另见 E4。",
        subitems=b7sub, source="shared panel adv_med_20",
    )
    # B8
    b8 = sc.get("B8")
    fbar, fpos = m.get("b8_fbar"), m.get("b8_fpos")
    b8sub = [
        _subitem("b8_fbar", "Fbar 5日净额比均值", fbar,
                 _fmt_pct(fbar * 100, 2, True) if fbar is not None else "—",
                 (qmaps.get("b8_fbar") or {}).get(code) * 100 if (qmaps.get("b8_fbar") or {}).get(code) is not None else None),
        _subitem("b8_fpos", "Fpos 为正天数占比", fpos,
                 _fmt_pct(fpos * 100, 0) if fpos is not None else "—",
                 (qmaps.get("b8_fpos") or {}).get(code) * 100 if (qmaps.get("b8_fpos") or {}).get(code) is not None else None),
        _subitem("b8_n", "有效资金流天数", m.get("b8_n"), f"{m.get('b8_n', 0)}/4", None,
                 status="info" if (m.get("b8_n") or 0) >= 4 else "missing"),
    ]
    out["B8"] = _indicator(
        "B8", "scored" if _finite(b8) else "missing", score=b8, raw_value=fbar,
        coverage=min(1.0, (m.get("b8_n") or 0) / 4.0),
        display_value=(f"5日净额比均值 {_fmt_pct((fbar or 0) * 100, 2, True)} · 正流入 {(fpos or 0) * 100:.0f}%"
                       if fbar is not None else "—"),
        note="大单净额/成交额：5日均值与为正天数占比；资金单位已统一（万元→元）后计算；至少4日。",
        subitems=b8sub, source="shared panel moneyflow_net_large/amount",
    )
    # B9
    b9 = sc.get("B9")
    event9 = bool(m.get("b9_event"))
    source9 = bool(m.get("b9_source_present"))
    if not source9:
        b9status, b9cov, b9display = "missing", 0.0, "涨跌停事件源未覆盖"
    elif not event9:
        b9status, b9cov, b9display = "not_applicable", None, "近20日无涨停/炸板事件（不评分）"
    else:
        b9status = "scored" if _finite(b9) else "missing"
        parts9 = [q for q in ((qmaps.get(k) or {}).get(code) for k in ("b9_k5", "b9_h20", "b9_popen", "b9_fr5")) if q is not None]
        b9cov = len(parts9) / 4.0
        b9display = f"5日涨停 {m.get('b9_k5', 0)}次 · 最高连板 {m.get('b9_h20', 0)} · 炸板率 {(m.get('b9_fr5') or 0) * 100:.0f}%"
    b9sub = [
        _subitem("b9_k5", "K5 涨停数", m.get("b9_k5"), str(m.get("b9_k5", 0))),
        _subitem("b9_z5", "Z5 炸板数", m.get("b9_z5"), str(m.get("b9_z5", 0))),
        _subitem("b9_h20", "H20 最高连板", m.get("b9_h20"), str(m.get("b9_h20", 0))),
        _subitem("b9_popen", "Popen 次日开盘溢价", m.get("b9_popen"),
                 _fmt_pct((m.get("b9_popen") or 0) * 100, 2, True) if m.get("b9_popen") is not None else "无样本"),
        _subitem("b9_fr5", "FR5 炸板率", m.get("b9_fr5"),
                 _fmt_pct((m.get("b9_fr5") or 0) * 100, 0) if m.get("b9_fr5") is not None else "—"),
        _subitem("window_coverage", "事件窗口覆盖", m.get("b9_window_coverage"),
                 f"{m.get('b9_window_coverage', 0) * 100:.0f}% (近20日)", None,
                 status="info" if source9 else "missing"),
    ]
    out["B9"] = _indicator(
        "B9", b9status, score=b9 if b9status == "scored" else None, coverage=b9cov,
        display_value=b9display,
        note=("仅在近20日有涨停或炸板事件时评分；无事件不记0、不扣覆盖率。子项为5日涨停数、20日最高连板、"
              "过去10日涨停次日开盘溢价、5日炸板率。" + ("" if source9 else " 核心快照未提供 limits 事件源。")),
        subitems=b9sub, source="core_market.marketDays[*].limits",
    )
    # B10
    b10 = sc.get("B10")
    event10 = bool(m.get("b10_event"))
    source10 = bool(m.get("b10_lhb_source_present") or m.get("b10_block_source_present"))
    if not source10:
        b10status, b10cov, b10display = "missing", 0.0, "龙虎榜/大宗事件源未覆盖"
    elif not event10:
        b10status, b10cov, b10display = "not_applicable", None, "近20日无龙虎榜/大宗交易事件（不评分）"
    else:
        b10status = "scored" if _finite(b10) else "missing"
        parts10 = [q for q in ((qmaps.get(k) or {}).get(code) for k in ("b10_lhb_net", "b10_inst_net", "b10_bt_prem", "b10_lhb_freq")) if q is not None]
        b10cov = len(parts10) / 4.0
        b10display = (f"龙虎榜 {m.get('b10_lhb_days', 0)}日 · 机构净买/成交额 {_fmt_pct((m.get('b10_inst_net') or 0) * 100, 2, True)} · "
                      f"大宗溢价 {_fmt_pct((m.get('b10_bt_prem') or 0) * 100, 2, True) if m.get('b10_bt_prem') is not None else '无大宗'}")
    b10sub = [
        _subitem("b10_lhb_net", "龙虎榜净额/20日成交额", m.get("b10_lhb_net"),
                 _fmt_pct((m.get("b10_lhb_net") or 0) * 100, 2, True) if m.get("b10_lhb_net") is not None else "不适用"),
        _subitem("b10_inst_net", "机构席位净买/20日成交额", m.get("b10_inst_net"),
                 _fmt_pct((m.get("b10_inst_net") or 0) * 100, 2, True) if m.get("b10_inst_net") is not None else "不适用"),
        _subitem("b10_bt_prem", "大宗加权溢价", m.get("b10_bt_prem"),
                 _fmt_pct((m.get("b10_bt_prem") or 0) * 100, 2, True) if m.get("b10_bt_prem") is not None else "无大宗"),
        _subitem("b10_lhb_freq", "上榜频率", m.get("b10_lhb_freq"),
                 _fmt_pct((m.get("b10_lhb_freq") or 0) * 100, 0) if m.get("b10_lhb_freq") is not None else "不适用"),
        _subitem("b10_lhb_window_coverage", "龙虎榜窗口覆盖", m.get("b10_lhb_window_coverage"),
                 f"{m.get('b10_lhb_window_coverage', 0) * 100:.0f}% (近20日)", None,
                 status="info" if m.get("b10_lhb_source_present") else "missing"),
        _subitem("b10_block_window_coverage", "大宗窗口覆盖", m.get("b10_block_window_coverage"),
                 f"{m.get('b10_block_window_coverage', 0) * 100:.0f}% (近20日)", None,
                 status="info" if m.get("b10_block_source_present") else "missing"),
    ]
    out["B10"] = _indicator(
        "B10", b10status, score=b10 if b10status == "scored" else None, coverage=b10cov,
        display_value=b10display,
        note=("仅事件样本评分；同日龙虎榜多条原因取成交额最大一行；机构席位先去除完全相同重复行，"
              "再按“机构专用”汇总；无大宗交易不影响龙虎榜子项。无事件不记0、不扣覆盖率。"
              + ("" if source10 else " 事件快照未覆盖龙虎榜/大宗数据源。")),
        subitems=b10sub, source="events.topListByDate/topInstByDate/blockTradeByDate",
    )
    # B11
    b11 = sc.get("B11")
    b11cs = m.get("b11_cs")
    b11sub = [
        _subitem("winner_rate", "获利盘 winner_rate", m.get("b11_winner"),
                 _fmt_pct(m.get("b11_winner"), 1) if m.get("b11_winner") is not None else "—", None,
                 status="info" if m.get("b11_winner") is not None else "missing"),
        _subitem("weight_avg", "成本均值", m.get("b11_weight_avg"), _fmt_num(m.get("b11_weight_avg"), 2), None,
                 status="info" if m.get("b11_weight_avg") is not None else "missing"),
    ]
    out["B11"] = _indicator(
        "B11", "scored" if _finite(b11) else "missing", score=b11, raw_value=b11cs,
        coverage=1.0 if _finite(b11) else 0.0,
        display_value=(f"成本85/15价差 ln={_fmt_num(b11cs, 3)} · 获利盘 {_fmt_pct(m.get('b11_winner'), 1) if m.get('b11_winner') is not None else '—'}"
                       if b11cs is not None else "无筹码数据"),
        note="成本85%与15%分位价差越小，筹码越集中、得分越高；winner_rate 与成本均值为非单调背景，不并入正向分。",
        subitems=b11sub, source="events.cyq",
    )
    return out


def _build_e_indicators(m, sc, self_risk, gates, gate_cfg, cutoff, audit_result, audit_date,
                        audit_nonstandard, governance_evidence, news_hard_events, e5_coverage,
                        e5_reasons, e5_evidence):
    out = {}
    # E1
    e = self_risk or {}
    e1 = e.get("e1")
    e1cov = min(1.0, min(e.get("e1_hist_n", 0), e.get("e1_to_hist_n", 0)) / 60.0) if e.get("e1_hist_n") else 0.0
    e1sub = [
        _subitem("to5", "5日换手率均值", e.get("to5"), _fmt_num(e.get("to5"), 2) + "%" if e.get("to5") is not None else "—"),
        _subitem("r5", "5日对数收益", e.get("r5"), _fmt_pct((e.get("r5") or 0) * 100, 2, True) if e.get("r5") is not None else "—"),
        _subitem("q_to", "换手历史分位", e.get("q_to"), _fmt_pct((e.get("q_to") or 0) * 100, 0) if e.get("q_to") is not None else "—"),
        _subitem("q_r5", "5日收益历史分位", e.get("q_r5"), _fmt_pct((e.get("q_r5") or 0) * 100, 0) if e.get("q_r5") is not None else "—"),
        _subitem("hist_n", "历史观测数", e.get("e1_hist_n"), f"{e.get('e1_hist_n', 0)}/60", None,
                 status="info" if (e.get("e1_hist_n") or 0) >= 60 else "missing"),
    ]
    e1_display_parts = []
    if e.get("to5") is not None:
        e1_display_parts.append(f"5日换手均值 {_fmt_num(e['to5'], 2)}%")
    if e.get("r5") is not None:
        e1_display_parts.append(f"5日收益 {_fmt_pct(e['r5'] * 100, 2, True)}")
    out["E1"] = _indicator(
        "E1", "scored" if _finite(e1) else "missing", score=e1 * 100 if e1 is not None else None,
        raw_value=e1, coverage=e1cov,
        display_value=" · ".join(e1_display_parts) if e1_display_parts else "—",
        note="5日换手均值与5日收益在自身近120个交易日历史中的分位（至少60个有效观测）；风险越高越差（风险组以减项进入综合分）。",
        subitems=e1sub, source="shared panel turnover_5/ret_5",
    )
    # E2
    e2 = m.get("e2")
    hpos = e.get("hpos")
    hv, rank = e.get("hv"), None
    # rank is filled by caller through m? keep display only with available hv/us
    if hpos is None:
        e2status, e2cov = "missing", 0.0
    elif _finite(e2):
        e2status = "scored"
        if hpos is False:
            e2cov = 1.0
        else:
            e2cov = ((1 if hv is not None else 0) + (1 if e.get("us") is not None else 0) + 1) / 3.0
    else:
        e2status, e2cov = "missing", 0.0
    e2sub = [
        _subitem("hpos", "20日高位", None, "是" if hpos is True else ("否" if hpos is False else "不可判定"),
                 None, status="info" if hpos is not None else "missing"),
        _subitem("hv", "量能历史分位", hv, _fmt_pct((hv or 0) * 100, 0) if hv is not None else "—"),
        _subitem("us", "上影线比例", e.get("us"), _fmt_pct((e.get("us") or 0) * 100, 1) if e.get("us") is not None else "—"),
        _subitem("close20_n", "20日有效收盘数", e.get("close20_n"), f"{e.get('close20_n', 0)}/20", None,
                 status="info" if (e.get("close20_n") or 0) >= 15 else "missing"),
    ]
    e2_display_parts = [f"20日高位 {'是' if hpos is True else ('否' if hpos is False else '不可判定')}"]
    if hv is not None:
        e2_display_parts.append(f"量能历史分位 {_fmt_pct(hv * 100, 0)}")
    if e.get("us") is not None:
        e2_display_parts.append(f"上影线 {_fmt_pct(e['us'] * 100, 1)}")
    out["E2"] = _indicator(
        "E2", e2status, score=e2 * 100 if _finite(e2) else None, raw_value=e2, coverage=e2cov,
        display_value=" · ".join(e2_display_parts),
        note="Hpos=当前收盘≥0.95×20日最高（至少15个有效收盘）；高位时=0.5×历史量能分位×(1−当日收益方向分位)+0.5×上影线比例；"
             "非高位为0是公式结果，不是缺失填充；上影线缺失时不按0处理。风险正向。",
        subitems=e2sub, source="shared panel adj_close/amount/ret_1d/us_ratio + direction daily rank",
    )
    # E3
    e3 = sc.get("E3")
    sigma, dd = e.get("sigma"), e.get("dd")
    e3sub = [
        _subitem("sigma20", "20日波动率", sigma, _fmt_pct((sigma or 0) * 100, 2) if sigma is not None else "—",
                 None),
        _subitem("dd20", "20日回撤", dd, _fmt_pct((dd or 0) * 100, 2) if dd is not None else "—"),
    ]
    e3_display_parts = []
    if sigma is not None:
        e3_display_parts.append(f"20日波动率 {_fmt_pct(sigma * 100, 2)}")
    if dd is not None:
        e3_display_parts.append(f"20日回撤 {_fmt_pct(dd * 100, 2)}")
    out["E3"] = _indicator(
        "E3", "scored" if _finite(e3) else "missing", score=e3, raw_value=sigma,
        coverage=((1 if sigma is not None else 0) + (1 if dd is not None else 0)) / 2.0,
        display_value=" · ".join(e3_display_parts) if e3_display_parts else "—",
        note="20日收益样本标准差与20日回撤的方向内分位平均（共享 panel rv_20/dd_20）；风险正向，风险组以减项进入综合分。",
        subitems=e3sub, source="shared panel rv_20/dd_20 + direction percentile",
    )
    # E4
    hard = gates
    e4_pass = hard["e4_pass"]
    e4cov = (sum(1 for ok in (
        hard.get("listed_known"), hard.get("adv_available"), hard.get("ffmc_available"),
        hard.get("suspended_known"), hard.get("limit_source_present"),
    ) if ok)) / 5.0
    e4sub = [
        _subitem("listed_days", "上市交易日", hard.get("listed_days"),
                 f"{hard.get('listed_days')}日" if hard.get("listed_days") is not None else "不可判定",
                 None, status="info" if hard.get("listed_known") else "missing"),
        _subitem("adv", "ADVmed20", hard.get("adv_yi"),
                 f"{hard['adv_yi']:.2f}亿元" if hard.get("adv_yi") is not None else "—",
                 None, status="info" if hard.get("adv_available") else "missing"),
        _subitem("ffmc", "自由流通市值", hard.get("ffmc_yi"),
                 f"{hard['ffmc_yi']:.1f}亿元" if hard.get("ffmc_yi") is not None else "—",
                 None, status="info" if hard.get("ffmc_available") else "missing"),
        _subitem("suspended", "当前停牌/无有效成交", None,
                 "不可判定" if hard.get("suspended") is None else ("是" if hard.get("suspended") else "否"),
                 None, status="info" if hard.get("suspended_known") else "missing"),
        _subitem("limit_streak", "当前连续涨跌停(≥2板)", None,
                 "不可判定" if hard.get("limit_streak") is None else ("是" if hard.get("limit_streak") else "否"),
                 None, status="info" if hard.get("limit_source_present") else "missing"),
    ]
    out["E4"] = _indicator(
        "E4", "pass" if e4_pass else "fail", raw_value=1 if e4_pass else 0, coverage=e4cov,
        display_value="通过" if e4_pass else "不通过",
        note=("；".join(hard.get("e4_reasons") or []) if hard.get("e4_reasons")
              else f"上市天数、流动性、自由流通市值、停牌与连续封板检查通过（minAdv={gate_cfg['minAdv']}亿元, minFfmc={gate_cfg['minFfmc']}亿元, minListed={int(gate_cfg['minListed'])}）。"),
        subitems=e4sub, source="core_market.meta/stockInfo/panel + limits",
    )
    # E5
    e5_pass = hard["e5_pass"]
    e5sub = [
        _subitem("name", "ST/*ST/退市风险名称", None, "是" if hard.get("st") else "否", None, status="info"),
        _subitem("audit", "最新审计意见", None,
                 str(audit_result) if audit_result else "未覆盖", None,
                 status="info" if audit_result else "missing", note=f"ann_date={audit_date}" if audit_date else ""),
        _subitem("governance", "近90日治理/监管硬负面公告", len(governance_evidence),
                 f"{len(governance_evidence)}条", None, status="info"),
        _subitem("news_hard", "近7日新闻层负面硬事件", len(news_hard_events),
                 f"{len(news_hard_events)}条", None, status="info"),
    ]
    out["E5"] = _indicator(
        "E5", "pass" if e5_pass else "fail", raw_value=1 if e5_pass else 0, coverage=e5_coverage,
        display_value="通过" if e5_pass else "不通过",
        note=("；".join(e5_reasons) if e5_reasons
              else "名称、最新年度审计意见、近90日治理/监管硬负面公告与近7日新闻硬负面检查通过。"),
        subitems=e5sub, evidence=e5_evidence[:6],
        source="stockInfo + candidate_context.audit/announcements/majorNews (+ financial audit fallback)",
    )
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def compute_stock_layer(
    core_market: dict | None = None,
    events: dict | None = None,
    financial_raw: dict | None = None,
    candidate_context: dict | None = None,
    directions: dict | list | None = None,
    *,
    asof: str | None = None,
    market_factors: dict | None = None,
    industry_factors: dict | None = None,
    industry_map: dict | None = None,
    direction_specs: dict | None = None,
    weights: dict | None = None,
    gates: dict | None = None,
    top_n: int = 20,
    include_indicators: bool = True,
) -> dict:
    """Compute the V0.2.1 stock A/B/C/D/E layer from unified snapshot dictionaries.

    Parameters mirror the unified snapshot stages.  ``market_factors`` and
    ``industry_factors`` are accepted for forward compatibility; the B/C/E
    formulas do not add market or industry scores (no double counting in the
    stock composite).  ``direction_specs`` can extend/override the built-in
    A1/A2/A3 keyword specs for fixed direction ids; the built-in specs are the
    old five V0.2.1 direction definitions.  Their presence is recorded in
    ``meta``.
    """
    core = core_market or {}
    ev = events or {}
    fin = financial_raw or {}
    ctx = candidate_context or {}

    # ---- resolve common as-of and build the one shared panel ----
    meta_core = core.get("meta") if isinstance(core.get("meta"), dict) else {}
    meta_ev = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
    meta_fin = fin.get("meta") if isinstance(fin.get("meta"), dict) else {}
    requested_asof = _compact_date(asof) if asof else None
    if requested_asof is None:
        for obj_meta in (meta_core, meta_ev, meta_fin):
            requested_asof = _compact_date(obj_meta.get("asOf"))
            if requested_asof:
                break

    raw_daily = panel_from_unified_snapshot(core)
    panel = build_daily_panel(raw_daily) if raw_daily is not None and not raw_daily.empty else pd.DataFrame()
    if not panel.empty and requested_asof:
        panel = panel[panel["trade_date"] <= requested_asof].reset_index(drop=True)
    if not panel.empty:
        panel_last = str(panel["trade_date"].max())
        asof_compact = panel_last
    else:
        panel_last = None
        asof_compact = requested_asof or _compact_date(meta_ev.get("asOf")) or _compact_date(meta_fin.get("asOf")) or ""
    if not asof_compact:
        raise ValueError("cannot determine as-of date from inputs")

    core_dates = [str(d) for d in (meta_core.get("dates") or []) if str(d) <= asof_compact]
    panel_dates = sorted(panel["trade_date"].astype(str).unique().tolist()) if not panel.empty else []
    dates = sorted(set(core_dates) | set(panel_dates))
    n_dates = len(dates)

    stock_info = {str(k): v for k, v in (core.get("stockInfo") or {}).items() if isinstance(v, dict)}
    industry = {code: str(obj.get("industry")) for code, obj in stock_info.items()
                if obj.get("industry") not in (None, "")}
    if isinstance(industry_map, dict):
        industry.update({str(k): str(v) for k, v in industry_map.items() if v not in (None, "")})

    # ---- fixed directions / candidate universe ----
    groups = {}
    if not panel.empty:
        for code, df in panel.groupby("ts_code", sort=False):
            groups[str(code)] = df.sort_values("trade_date").reset_index(drop=True)
    panel_codes = set(groups)
    raw_members, dir_meta = normalize_directions(directions, panel_codes | set(stock_info))
    dir_by_id = {m["id"]: m for m in dir_meta}
    order_index = {m["id"]: i for i, m in enumerate(dir_meta)}
    valid_members = {
        did: [c for c in _codify_codes(members) if c in panel_codes or c in stock_info]
        for did, members in raw_members.items()
    }
    code_dirs = defaultdict(list)
    for did in [m["id"] for m in dir_meta]:
        for code in valid_members.get(did, []):
            if did not in code_dirs[code]:
                code_dirs[code].append(did)
    candidates = sorted(code_dirs.keys())
    primary = {}
    for code, ids in code_dirs.items():
        primary[code] = min(ids, key=lambda did: (dir_by_id[did]["rank"], order_index[did]))

    series = {code: _make_series(groups.get(code), dates) for code in candidates}

    # ---- limit event source ----
    limits_by_date, limits_source_days = {}, set()
    for day, block in (core.get("marketDays") or {}).items():
        day = str(day)
        if not isinstance(block, dict) or "limits" not in block:
            continue
        limits_source_days.add(day)
        mp = block.get("limits") or {}
        if isinstance(mp, dict):
            limits_by_date[day] = {
                str(c): (v if isinstance(v, list) else [v])
                for c, v in mp.items() if v is not None
            }
        elif isinstance(mp, list):
            grouped = defaultdict(list)
            for item in mp:
                if isinstance(item, dict) and item.get("ts_code"):
                    grouped[str(item["ts_code"])].append(item)
            limits_by_date[day] = dict(grouped)

    top_list = ev.get("topListByDate") if isinstance(ev.get("topListByDate"), dict) else None
    top_inst = ev.get("topInstByDate") if isinstance(ev.get("topInstByDate"), dict) else None
    block = ev.get("blockTradeByDate") if isinstance(ev.get("blockTradeByDate"), dict) else None
    cyq = ev.get("cyq") if isinstance(ev.get("cyq"), dict) else {}

    # ---- self risk, fundamentals, direction metrics ----
    self_risk = _self_risk_metrics(series)
    fundamentals = _compute_fundamentals(fin, asof_compact, candidates, industry, series, panel)
    metrics_by_dir, scores_by_dir, dir_qmaps, dir_daily = {}, {}, {}, {}
    for dm in dir_meta:
        did = dm["id"]
        members = valid_members.get(did, [])
        m_out = _direction_market_metrics(
            members, dates, series, limits_by_date, limits_source_days,
            top_list, top_inst, block, cyq, stock_info,
        )
        if not m_out:
            metrics_by_dir[did], scores_by_dir[did], dir_qmaps[did], dir_daily[did] = {}, {}, {}, None
            continue
        m, d_daily, d_q = m_out
        for code in list(m):
            e = self_risk.get(code) or {}
            m[code]["e1"] = e.get("e1")
            rank = d_q.get(n_dates - 1, {}).get(code) if n_dates else None
            hpos = e.get("hpos")
            if hpos is True:
                e2 = (0.5 * e["hv"] * (1.0 - rank) + 0.5 * e["us"]
                      if e.get("hv") is not None and rank is not None and e.get("us") is not None else None)
            elif hpos is False:
                e2 = 0.0
            else:
                e2 = None
            m[code]["e2"] = e2
            m[code]["e2_rank"] = rank
            m[code]["e3_sigma"] = e.get("sigma")
            m[code]["e3_dd"] = e.get("dd")
        sc, qmaps = _score_direction_components(m)
        metrics_by_dir[did], scores_by_dir[did], dir_qmaps[did], dir_daily[did] = m, sc, qmaps, d_daily

    # ---- candidate context / audit / cutoff ----
    ctx_meta = ctx.get("meta") if isinstance(ctx.get("meta"), dict) else {}
    cutoff = _parse_iso_datetime(ctx_meta.get("cutoff"))
    if cutoff is None:
        try:
            cutoff = datetime.strptime(asof_compact, "%Y%m%d").replace(tzinfo=SHANGHAI) + timedelta(hours=23, minutes=59)
        except ValueError:
            cutoff = None
    announcements_all = ctx.get("announcements") if isinstance(ctx.get("announcements"), dict) else {}
    major_news = ctx.get("majorNews") if isinstance(ctx.get("majorNews"), list) else []
    ctx_audit = ctx.get("audit") if isinstance(ctx.get("audit"), dict) else {}
    fin_audit = (fin.get("finance") or {}).get("audit") if isinstance(fin.get("finance"), dict) else {}
    if not isinstance(fin_audit, dict):
        fin_audit = {}
    mainbz_rows = (fin.get("finance") or {}).get("mainbz") if isinstance(fin.get("finance"), dict) else []
    mainbz_by_code = defaultdict(list)
    for row in mainbz_rows or []:
        if isinstance(row, dict) and row.get("ts_code") is not None:
            mainbz_by_code[str(row.get("ts_code"))].append(row)
    major_news_status = str(ctx_meta.get("majorNewsStatus") or "").lower()
    # Empty majorNews is treated as unavailable (the current fetch is rate
    # limited and may return zero rows).  Announcements remain a separate
    # covered source and can support a partial D layer.
    news_source_available = bool(
        isinstance(ctx.get("majorNews"), list) and len(major_news) > 0
        and major_news_status != "failed"
    )
    news_by_code = news_articles_by_code(
        ctx, stock_info, candidates, cutoff, dates, asof_compact,
    )
    dir_specs = {m["id"]: _direction_spec(m["id"], direction_specs) for m in dir_meta}
    raw_weights, score_weights = _normalize_weights(weights)
    gate_cfg = _normalize_gates(gates)
    top_n = max(0, int(top_n))

    # ---- per-stock records ----
    records = []
    for code in candidates:
        did = primary[code]
        dm = dir_by_id[did]
        m = metrics_by_dir.get(did, {}).get(code, {})
        sc = scores_by_dir.get(did, {}).get(code, {})
        qmaps = dir_qmaps.get(did, {})
        e = self_risk.get(code) or {}
        f = fundamentals.get(code) or {}
        s = series[code]
        nm = str((stock_info.get(code) or {}).get("name") or code)
        market = str((stock_info.get(code) or {}).get("market") or "")
        ind_name = industry.get(code)

        indicators = {}
        spec = dir_specs.get(did, {"core": [], "key": [], "related": [], "a3": []})
        prod = product_purity(mainbz_by_code.get(code, []), spec)
        a3ev = a3_evidence(announcements_all.get(code) or [], spec, cutoff)
        ann_source = bool(
            ctx and isinstance(ctx.get("announcements"), dict) and code in announcements_all
        )
        indicators.update(_build_a_indicators(prod, a3ev, spec, ann_source))
        # B
        indicators.update(_build_b_indicators(m, sc, qmaps, code))
        # C
        indicators.update(_build_fundamental_indicators(f, code))
        # D reference layer (source coverage controls missing vs proxy)
        nd = news_by_code.get(code) or {
            "D1": 0.0, "D2pos": 0.0, "D2neg": 0.0, "D3": None, "latestEvent": None,
            "D4": 0.0, "D5": False, "eventCount": 0, "events": [], "articles": 0,
        }
        d_coverage = (int(ann_source) + int(news_source_available)) / 2.0
        indicators.update(_build_d_indicators(nd, d_coverage, ann_source, news_source_available))

        # ---- E4 gate ----
        list_date = str((stock_info.get(code) or {}).get("list_date") or "")
        min_listed = int(gate_cfg["minListed"])
        listed_known = True
        if not list_date:
            listed_days = None
            listed_known = False
        elif dates and list_date <= dates[0]:
            listed_days = len(dates)
            listed_known = len(dates) >= min_listed
        else:
            listed_days = sum(1 for d in dates if d >= list_date)
        adv_med = m.get("adv_med")
        adv_yi = adv_med / 100000.0 if _finite(adv_med) else None
        ffmc_yi = float(s["ffmc"][-1]) if _finite(s["ffmc"][-1]) else None
        if not dates:
            ffmc_yi = None
        suspended = None
        if _finite(s["close"][-1]) or _finite(s["amount"][-1]):
            suspended = not (_finite(s["close"][-1]) and _finite(s["amount"][-1]) and s["amount"][-1] > 0)
        limit_source_present = asof_compact in limits_source_days
        limit_streak = None
        if limit_source_present:
            latest_limits = limits_by_date.get(asof_compact, {}).get(code, [])
            limit_streak = any(
                str(x.get("limit")) in ("U", "D") and (_safe_float(x.get("limit_times")) or 0) >= 2
                for x in latest_limits
            )
        e4_reasons = []
        if listed_days is None:
            e4_reasons.append("上市日缺失，无法确认上市交易日")
        elif not listed_known:
            e4_reasons.append(
                f"上市交易日窗口不足（快照仅 {len(dates)} 个交易日，无法确认 ≥{min_listed}）"
            )
        elif listed_days < min_listed:
            e4_reasons.append(f"上市 {listed_days} 交易日 < {min_listed}")
        if adv_yi is None:
            e4_reasons.append("ADV中位数缺失")
        elif adv_yi < gate_cfg["minAdv"]:
            e4_reasons.append(f"ADV中位 {adv_yi:.2f}亿元 < {gate_cfg['minAdv']:.2f}亿元")
        if ffmc_yi is None:
            e4_reasons.append("自由流通市值缺失")
        elif ffmc_yi < gate_cfg["minFfmc"]:
            e4_reasons.append(f"自由流通市值 {ffmc_yi:.1f}亿元 < {gate_cfg['minFfmc']:.0f}亿元")
        if suspended is None:
            e4_reasons.append("停牌/成交状态不可判定")
        elif suspended:
            e4_reasons.append("当前停牌/无有效成交")
        if limit_streak is None:
            e4_reasons.append("连续封板状态不可判定（涨跌停事件源未覆盖）")
        elif limit_streak:
            e4_reasons.append("当前连续涨跌停（≥2板），存在不可成交风险")
        e4_pass = not e4_reasons

        # ---- E5 gate ----
        audit_rows = ctx_audit.get(code) if isinstance(ctx_audit.get(code), list) else None
        if not audit_rows:
            fallback = fin_audit.get(code)
            audit_rows = fallback if isinstance(fallback, list) else []
        audit = _latest_audit(audit_rows, asof_compact)
        audit_result = audit.get("audit_result") if audit else None
        audit_nonstandard = _audit_is_nonstandard(audit_result)
        gov_ev = _governance_evidence(announcements_all.get(code) or [], cutoff)
        news_hard = _news_hard_events(major_news, nm, code, cutoff)
        e5_reasons, e5_evidence = [], []
        if "ST" in nm.upper() or "退" in nm:
            e5_reasons.append("ST/*ST/退市风险名称")
        if audit_nonstandard:
            e5_reasons.append(f"非标审计：{audit_result}")
            e5_evidence.append({"title": f"审计意见：{audit_result}", "date": audit.get("ann_date"),
                                 "url": None, "source": "Tushare fina_audit"})
        if gov_ev:
            e5_reasons.append("近90日治理/监管硬负面公告")
            e5_evidence.extend(gov_ev[:4])
        if news_hard and not gov_ev:
            e5_reasons.append("近7日新闻层负面硬事件")
            e5_evidence.extend(news_hard[:3])
        e5_pass = not e5_reasons
        hard_pass = e4_pass and e5_pass
        audit_available = bool(audit_rows)
        ann_available = bool(ctx and isinstance(ctx.get("announcements"), dict) and code in announcements_all)
        news_available = news_source_available
        e5_coverage = (1 + int(audit_available) + int(ann_available) + int(news_available)) / 4.0

        gates_info = {
            "e4_pass": e4_pass, "e4_reasons": e4_reasons,
            "e5_pass": e5_pass, "e5_reasons": e5_reasons,
            "hard_pass": hard_pass,
            "e4_lock": bool(suspended or limit_streak),
            "e4_lock_reasons": [r for r in e4_reasons if "封板" in r or "停牌" in r],
            "listed_days": listed_days, "listed_known": listed_known,
            "adv_yi": _round(adv_yi, 4), "adv_available": adv_yi is not None,
            "ffmc_yi": _round(ffmc_yi, 2), "ffmc_available": ffmc_yi is not None,
            "suspended": suspended, "suspended_known": suspended is not None,
            "limit_streak": limit_streak, "limit_source_present": limit_source_present,
            "st": "ST" in nm.upper() or "退" in nm,
            "audit_result": audit_result, "audit_date": audit.get("ann_date") if audit else None,
            "audit_nonstandard": audit_nonstandard,
            "audit_available": audit_available,
            "announcement_source_available": ann_available,
            "news_source_available": news_available,
            "governance_evidence": e5_evidence[:6],
            "news_hard_events": len(news_hard),
        }
        indicators.update(_build_e_indicators(
            m, sc, e, gates_info, gate_cfg, cutoff, audit_result, audit.get("ann_date") if audit else None,
            audit_nonstandard, gov_ev, news_hard, e5_coverage, e5_reasons, e5_evidence,
        ))
        # A4 role (old prototype rule, now with A1 product purity available)
        b1 = indicators["B1"]["score_0_100"]
        b2 = indicators["B2"]["score_0_100"]
        b7 = indicators["B7"]["score_0_100"]
        b9 = indicators["B9"]["score_0_100"]
        a1v = indicators["A1"]["score_0_100"]
        r5_simple = None
        if n_dates > 5 and _finite(s["adj_close"][-1]) and _finite(s["adj_close"][-6]) and s["adj_close"][-6] > 0:
            r5_simple = (float(s["adj_close"][-1]) / float(s["adj_close"][-6]) - 1.0) * 100
        role, role_reason = classify_role(a1v, b1, b2, b7, b9, r5_simple, hard_pass)
        indicators["A4"] = _indicator(
            "A4", "info", display_value=role, coverage=None,
            note=role_reason + " 角色阈值是原型规则，未回测校准。",
            subitems=[
                _subitem("a1", "产品纯度A1", a1v, _fmt_num(a1v, 1) if a1v is not None else "未验证",
                         status="info" if a1v is not None else "missing"),
                _subitem("b1", "相对强弱B1", b1, _fmt_num(b1, 1)),
                _subitem("b2", "领涨性B2", b2, _fmt_num(b2, 1)),
                _subitem("b7", "容量B7", b7, _fmt_num(b7, 1)),
                _subitem("b9", "事件弹性B9", b9, _fmt_num(b9, 1) if b9 is not None else "无事件"),
            ],
        )

        # ---- group scores / coverage ----
        def scores_of(ids):
            return [indicators[i]["score_0_100"] for i in ids]

        trend_items = scores_of(TREND_IDS)
        flow_items = scores_of(FLOW_IDS)
        c_items = scores_of(FUNDAMENTAL_IDS)
        risk_items = scores_of(RISK_IDS)
        sent_applicable, sent_scored = [], []
        for iid in ("B9", "B10"):
            ind = indicators[iid]
            if ind["status"] == "not_applicable":
                continue
            # scored or missing (e.g. event source absent) both count as applicable
            sent_applicable.append(iid)
            if ind["score_0_100"] is not None:
                sent_scored.append(ind["score_0_100"])
        group_scores = {
            "trend": _mean_valid(trend_items) if any(v is not None for v in trend_items) else None,
            "flow": _mean_valid(flow_items) if any(v is not None for v in flow_items) else None,
            "sentiment": _mean_valid(sent_scored) if sent_scored else None,
            "fundamental": _mean_valid(c_items) if any(v is not None for v in c_items) else None,
            "risk": _mean_valid(risk_items) if any(v is not None for v in risk_items) else None,
        }
        group_coverage = {
            "trend": sum(v is not None for v in trend_items) / 5.0 * 100.0,
            "flow": sum(v is not None for v in flow_items) / 4.0 * 100.0,
            "sentiment": (len(sent_scored) / len(sent_applicable) * 100.0) if sent_applicable else None,
            "fundamental": sum(v is not None for v in c_items) / 6.0 * 100.0,
            "risk": sum(v is not None for v in risk_items) / 3.0 * 100.0,
        }
        cov_num = cov_den = 0.0
        for g, cv in group_coverage.items():
            if cv is None:
                continue
            cov_num += score_weights[g] * cv
            cov_den += score_weights[g]
        coverage = cov_num / cov_den if cov_den else None
        score = composite_score(group_scores, raw_weights)
        if not hard_pass:
            status = "门槛拦截"
        elif score is None:
            status = "得分缺失"
        elif score >= 72:
            status = "重点跟踪"
        elif score >= 60:
            status = "观察"
        elif score >= 48:
            status = "弱信号"
        else:
            status = "低分观察"

        ret5 = float(s["ret_5"][-1]) if _finite(s["ret_5"][-1]) else None
        ret20 = float(s["ret_20"][-1]) if _finite(s["ret_20"][-1]) else None
        ret60 = float(s["ret_60"][-1]) if _finite(s["ret_60"][-1]) else None
        unavailable = [iid for iid in INDICATOR_CATALOG if indicators[iid]["status"] == "missing"]
        not_applicable = [iid for iid in INDICATOR_CATALOG if indicators[iid]["status"] == "not_applicable"]
        record = {
            "code": code, "name": nm, "market": market, "industry": ind_name,
            "primary_direction_id": did,
            "primary_direction_name": dm.get("name") or did,
            "direction_memberships": code_dirs[code],
            "role": role, "role_reason": role_reason,
            "status": status,
            "scores": {
                **{k: _round(v, 2) if _finite(v) else None for k, v in group_scores.items()},
                "composite": _round(score, 2),
            },
            "score": _round(score, 2),
            "score_valid": bool(hard_pass and score is not None),
            "coverage": _round(coverage, 1),
            "group_coverage": {k: _round(v, 1) if _finite(v) else None for k, v in group_coverage.items()},
            "hard_gates": gates_info,
            "indicators": indicators if include_indicators else {},
            "unavailable": unavailable,
            "not_applicable": not_applicable,
            "price": {
                "close": _round(s["close"][-1], 2),
                "ret_5": _round(ret5, 6), "ret_20": _round(ret20, 6), "ret_60": _round(ret60, 6),
                "adv_med_20": _round(adv_yi, 4), "adv_yi": _round(adv_yi, 4),
                "adv_med_20_source_qian": _round(adv_med, 3) if _finite(adv_med) else None,
                "ffmc": _round(ffmc_yi, 2), "ffmc_yi": _round(ffmc_yi, 2),
                "listed_days": listed_days,
            },
            "news": {
                "D1": _round(nd.get("D1"), 4) if d_coverage > 0 else None,
                "D2_pos": _round(nd.get("D2pos"), 4) if d_coverage > 0 else None,
                "D2_neg": _round(nd.get("D2neg"), 4) if d_coverage > 0 else None,
                "D3": _round(nd.get("D3"), 4) if d_coverage > 0 else None,
                "D4": _round(nd.get("D4"), 4) if d_coverage > 0 else None,
                "D5": bool(nd.get("D5")) if d_coverage > 0 else None,
                "eventCount": int(nd.get("eventCount", 0) or 0) if d_coverage > 0 else None,
                "articles": int(nd.get("articles", 0) or 0) if d_coverage > 0 else None,
                "latest": nd.get("latestEvent") if d_coverage > 0 else None,
                "events": (nd.get("events") or []) if d_coverage > 0 else [],
                "status": "missing" if d_coverage <= 0 else ("partial" if d_coverage < 1 else "covered"),
                "coverage": _round(d_coverage, 2),
                "sources": {"announcements": ann_source, "majorNews": news_source_available},
                "note": _d_source_note(ann_source, news_source_available),
            },
            "source": {
                "as_of": _iso_date(asof_compact),
                "financial_report": (f.get("C1") or {}).get("end") or ((f.get("C2") or {}).get("info") or {}).get("end"),
            },
        }
        records.append(record)

    # ---- ranking: hard gates first, then composite, no padding ----
    records.sort(key=lambda x: (
        not x["hard_gates"]["hard_pass"],
        -(x["score"] if x["score"] is not None else float("-inf")),
        x["code"],
    ))
    for idx, rec in enumerate(records, 1):
        rec["baseline_rank"] = idx
        rec["baseline_rank_eligible"] = idx if rec["hard_gates"]["hard_pass"] else None
        rec["final_rank"] = None
        rec["is_final_top20"] = False
    eligible = [rec for rec in records if rec["hard_gates"]["hard_pass"] and rec["score"] is not None]
    eligible.sort(key=lambda x: (-(x["score"]), x["code"]))
    for rank, rec in enumerate(eligible[:top_n], 1):
        rec["final_rank"] = rank
        rec["is_final_top20"] = True
    final_records = [rec for rec in records if rec["is_final_top20"]]
    final_records.sort(key=lambda x: x["final_rank"])
    gate_failed = [rec["code"] for rec in records if not rec["hard_gates"]["hard_pass"]]
    eligible_codes = [rec["code"] for rec in eligible]
    unranked_eligible = [rec["code"] for rec in records
                         if rec["hard_gates"]["hard_pass"] and rec["score"] is None]

    # ---- quality / metadata ----
    reasons = []
    if panel.empty:
        reasons.append("core_market.marketDays 为空，行情/风险/估值指标均不可用。")
    else:
        if len(dates) < 60:
            reasons.append(
                f"统一快照仅 {len(dates)} 个交易日：B4/B6/B7/E1/E2/E3 等历史窗口指标低覆盖或缺失，"
                "C5 的 PE 历史分位需至少 60 个有效值。"
            )
        if len(dates) < int(gate_cfg["minListed"]):
            reasons.append(
                f"快照交易日数 {len(dates)} < minListed={int(gate_cfg['minListed'])}："
                "对早于快照起始日上市的股票，E4 上市交易日不可验证并按不通过处理。"
            )
    if not ev:
        reasons.append("events 未提供：B10 与 B11 事件/筹码指标缺失。")
    if not fin or not (fin.get("finance") or {}):
        reasons.append("financial_raw 未提供：C1-C6 基本面指标缺失。")
    elif not mainbz_by_code:
        reasons.append("financial_raw.finance.mainbz 无产品分项披露：A1/A2 将显示未验证，不给伪纯度。")
    if not ctx:
        reasons.append("candidate_context 未提供：E5 的审计/公告/新闻覆盖不完整。")
    else:
        if not announcements_all:
            reasons.append("candidate_context.announcements 为空/未提供：A3 与 D 的公告证据未覆盖。")
        if not news_source_available:
            reasons.append(
                "majorNews 为空/不可用：D1-D5 至多基于公告计算，新闻源未覆盖；"
                "缺源显示未覆盖/proxy，不视为中性。"
            )

    source_coverage = {
        "market_days": len(dates),
        "panel_rows": int(len(panel)),
        "event_snapshot_present": bool(ev),
        "event_dates_topList": len(top_list or {}),
        "event_dates_topInst": len(top_inst or {}),
        "event_dates_blockTrade": len(block or {}),
        "cyq_codes": len(cyq or {}),
        "financial_periods": (meta_fin.get("periods") if isinstance(meta_fin.get("periods"), list) else []),
        "financial_indicator_rows": len(((fin.get("finance") or {}).get("fina_indicator_vip") or [])),
        "financial_mainbz_rows": len(mainbz_rows or []),
        "candidate_context_present": bool(ctx),
        "audit_codes": len(ctx_audit),
        "announcement_codes": len(announcements_all),
        "announcement_rows": sum(len(v or []) for v in announcements_all.values()),
        "major_news_rows": len(major_news),
        "major_news_status": ctx_meta.get("majorNewsStatus"),
        "major_news_source_available": news_source_available,
    }
    quality = {
        "coverage_note": "coverage=可用指标得分/应适用指标；B9/B10 无事件时 not_applicable 不计入应适用项；A/D 为参考层不进入综合分与综合覆盖率；缺失不补 0/50。",
        "unavailable_indicators": list(UNMIGRATED_IDS),
        "placeholder_indicators": list(PLACEHOLDER_IDS),
        "implemented_indicators": list(IMPLEMENTED_IDS),
        "limitations": reasons + MIGRATION_NOTES,
        "source_coverage": source_coverage,
        "average_coverage": _round(_mean_valid([rec["coverage"] for rec in records]), 1),
        "records_with_coverage": sum(1 for rec in records if rec["coverage"] is not None),
    }
    payload = {
        "schema_version": "unified-v0.1",
        "layer": "stock",
        "version": "V0.2.1",
        "as_of": _iso_date(asof_compact),
        "as_of_compact": asof_compact,
        "generated_at": meta_core.get("generatedAt") or meta_ev.get("generatedAt") or meta_fin.get("generatedAt"),
        "parameters": {
            "stock_weights": score_weights,
            "raw_weights": raw_weights,
            "hard_gates": gate_cfg,
            "top_n": top_n,
            "prototype": True,
            "weights_status": "原型未校准：趋势40/资金25/情绪15/基本面10/风险10；风险组以减项进入综合分时缺失组按可用权重重归一。",
            "composite_formula": "Score = 100 × Σ(w_g × 组内可用项百分位均值) ÷ Σ(可用组权重)，风险组带负号；Top20 仅取通过 E4/E5 且有综合分的股票，不补位。",
        },
        "quality": quality,
        "stock": {
            "candidates": records,
            "final_top20": final_records,
            "final_top20_codes": [rec["code"] for rec in final_records],
            "gate_failed": gate_failed,
            "eligible": eligible_codes,
            "unranked_eligible": unranked_eligible,
            "funnel": [
                {"stage": "direction_members", "count": len({c for ms in valid_members.values() for c in ms})},
                {"stage": "candidates", "count": len(records)},
                {"stage": "e4_pass", "count": sum(1 for r in records if r["hard_gates"]["e4_pass"])},
                {"stage": "e5_pass", "count": sum(1 for r in records if r["hard_gates"]["e5_pass"])},
                {"stage": "hard_pass", "count": sum(1 for r in records if r["hard_gates"]["hard_pass"])},
                {"stage": "score_available", "count": len(eligible_codes)},
                {"stage": "final_top20", "count": len(final_records)},
            ],
        },
        "meta": {
            "requested_as_of": _compact_date(requested_asof),
            "as_of_adjusted_to_panel": bool(requested_asof and requested_asof != asof_compact),
            "panel_last_date": panel_last,
            "direction_ids": [m["id"] for m in dir_meta],
            "direction_names": {m["id"]: m["name"] for m in dir_meta},
            "directions_source": "directions input (fixed; never re-selected)",
            "direction_specs_builtin": list(DIRECTION_SPECS.keys()),
            "candidate_count": len(records),
            "market_factors_present": market_factors is not None,
            "industry_factors_present": industry_factors is not None,
            "market_or_industry_scores_not_added": True,
            "units": {
                "amount_source": "千元 (shared panel, unchanged)",
                "moneyflow_source": "万元 (fetch_core_market), converted to 元 before ratios",
                "adv_med_20_display": "亿元",
                "ffmc_display": "亿元",
                "returns": "shared log returns",
            },
            "e5_cutoff": cutoff.isoformat() if cutoff else None,
            "major_news_source_available": news_source_available,
            "major_news_status": ctx_meta.get("majorNewsStatus"),
            "financial_meta_asof": meta_fin.get("asOf"),
            "financial_periods": source_coverage["financial_periods"],
        },
    }
    return payload


def build_stock_layer(snapshot: dict, **kwargs) -> dict:
    """Convenience wrapper: snapshot = {core_market, events, financial_raw, ...}."""
    snapshot = snapshot or {}
    return compute_stock_layer(
        core_market=snapshot.get("core_market") or snapshot.get("core") or snapshot.get("coreMarket"),
        events=snapshot.get("events"),
        financial_raw=snapshot.get("financial_raw") or snapshot.get("financial") or snapshot.get("financialRaw"),
        candidate_context=snapshot.get("candidate_context") or snapshot.get("candidateContext") or snapshot.get("context"),
        directions=snapshot.get("directions"),
        asof=kwargs.pop("asof", snapshot.get("asof")),
        market_factors=kwargs.pop("market_factors", snapshot.get("market_factors") or snapshot.get("marketFactors")),
        industry_factors=kwargs.pop("industry_factors", snapshot.get("industry_factors") or snapshot.get("industryFactors")),
        direction_specs=kwargs.pop("direction_specs", snapshot.get("direction_specs") or snapshot.get("directionSpecs")),
        **kwargs,
    )
