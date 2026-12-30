"""Market 26-indicator score aggregation, state and risk gate.

This is a 1:1 Python port of the old sentiment-radar scoring.mjs for T/H/F/V/R.
The raw market aggregation that produces the 26 percentiles is ported
separately and should feed the ``p`` mapping below.
"""
from __future__ import annotations

SCORE_P = ["T", "H", "F", "V", "R"]

SCORE_META = {
    "T": {"label": "情绪温度", "en": "TEMPERATURE", "desc": "量能、宽度、杠杆与资金/预期四个子项的加权热度。"},
    "H": {"label": "结构健康", "en": "BREADTH HEALTH", "desc": "等权扩散、成交集中度、行业拥挤与抱团热度的反面。"},
    "F": {"label": "脆弱性", "en": "FRAGILITY", "desc": "换手、两融水位、融资买入占比与交易拥挤的合成。"},
    "V": {"label": "估值安全垫", "en": "VALUATION CUSHION", "desc": "PE/PB 历史分位的反面；越高代表估值缓冲越厚。"},
    "R": {"label": "波动与分歧", "en": "VOLATILITY & DISPERSION", "desc": "已实现波动、振幅、横截面离散度与风格分化的合成。"},
}

INDICATOR_META = [
    ("1.1", "volume", "量能扩张率"), ("1.2", "volume", "换手率"), ("1.3", "volume", "量价四象限"),
    ("1.4", "volume", "量能加速度"), ("1.5", "volume", "天量 / 地量"),
    ("2.1", "breadth", "涨跌家数比 ADR"), ("2.2", "breadth", "均线之上比例"), ("2.3", "breadth", "新高新低"),
    ("2.4", "breadth", "涨停 / 跌停结构"), ("2.5", "breadth", "连板生态"), ("2.6", "breadth", "中位数 vs 指数"),
    ("2.7", "breadth", "盈利广度"),
    ("3.1", "leverage", "两融余额"), ("3.2", "leverage", "融资买入占比"), ("3.3", "leverage", "融资净买入与背离"),
    ("4.1", "volatility", "已实现波动率"), ("4.2", "volatility", "振幅与极端日频率"),
    ("4.3", "volatility", "横截面离散度"), ("4.4", "volatility", "大单主力资金"), ("4.5", "volatility", "风格分化"),
    ("5.1", "game", "成交集中度"), ("5.2", "game", "行业 / 主题拥挤度"), ("5.3", "game", "核心抱团相对表现"),
    ("5.4", "game", "股指期货基差"), ("5.5", "game", "龙虎榜席位"), ("6.1", "valuation", "PE / PB 分位"),
]


def _num(v, fallback=50.0):
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else fallback
    except (TypeError, ValueError):
        return fallback


def _avg(values):
    return sum(_num(v) for v in values) / max(1, len(values))


def _round1(v):
    return round(float(v) * 10) / 10


def _clamp(v, lo=0.0, hi=100.0):
    return min(hi, max(lo, v))


def compute_scores(p: dict | None = None) -> dict:
    """Compute the legacy T/H/F/V/R scores from the 26 percentile mapping."""
    p = p or {}
    volume = _avg([p.get(k) for k in ("1.1", "1.2", "1.3", "1.4")])
    breadth = _avg([p.get(k) for k in ("2.1", "2.2", "2.3", "2.4", "2.5", "2.7")])
    leverage = _avg([p.get(k) for k in ("3.1d", "3.2")])
    flows = _avg([p.get("4.4"), p.get("5.4")])
    T = 0.30 * volume + 0.40 * breadth + 0.15 * leverage + 0.15 * flows
    B = _avg([p.get("5.3r"), p.get("5.3t")])
    H = _avg([_num(p.get("2.6")), 100 - _num(p.get("5.1")), 100 - _num(p.get("5.2")), 100 - B])
    F = _avg([_num(p.get("1.2")), _num(p.get("3.1l")), _num(p.get("3.2")),
              _num(p.get("5.1")), _num(p.get("5.2")), B])
    V = 100 - _avg([p.get("6.1pe"), p.get("6.1pb")])
    R = _avg([p.get(k) for k in ("4.1", "4.2a", "4.2f", "4.3", "4.5a")])
    return {"T": _round1(_clamp(T)), "H": _round1(_clamp(H)), "F": _round1(_clamp(F)),
            "V": _round1(_clamp(V)), "R": _round1(_clamp(R))}


def grade_metric(key: str, value) -> dict:
    v = _num(value)
    if key == "T":
        state, tone, short = ("过热", "risk", "高温") if v >= 80 else ("偏热", "hot", "偏热") if v >= 60 else ("中性", "neutral", "中性") if v >= 40 else ("偏冷", "cool", "偏冷") if v >= 20 else ("冰点", "cool", "冰点")
    elif key == "H":
        state, tone, short = ("扩散健康", "good", "扩散") if v >= 60 else ("结构中性", "neutral", "中性") if v >= 40 else ("结构收缩", "warn", "收缩") if v >= 20 else ("极度收缩", "risk", "极窄")
    elif key == "F":
        state, tone, short = ("高脆弱", "risk", "高脆弱") if v >= 80 else ("脆弱偏高", "warn", "偏高") if v >= 60 else ("中性", "neutral", "中性") if v >= 40 else ("低脆弱", "good", "低")
    elif key == "V":
        state, tone, short = ("安全垫厚", "good", "厚") if v >= 70 else ("安全垫中性", "neutral", "中性") if v >= 40 else ("安全垫偏薄", "warn", "偏薄") if v >= 20 else ("安全垫薄", "risk", "薄")
    elif key == "R":
        state, tone, short = ("高波动", "risk", "高波动") if v >= 80 else ("波动偏高", "warn", "偏高") if v >= 60 else ("波动中性", "neutral", "中性") if v >= 40 else ("低波/自满", "cool", "低波")
    else:
        state, tone, short = "—", "neutral", "—"
    return {"state": state, "tone": tone, "short": short}


def describe_state(T, H) -> dict:
    """Legacy 7-way T/H quadrant description (exact scoring.mjs logic)."""
    T = _num(T)
    H = _num(H)
    tHigh, tLow = T >= 60, T <= 40
    hHigh, hLow = H >= 60, H <= 40
    if tHigh and hHigh:
        return {"quadrant": "highT_highH", "title": "扩散型强势", "tone": "good",
                "stance": "情绪偏热、结构扩散健康，属于普涨型强势；需要盯住脆弱性与估值是否进入极端区。"}
    if tHigh and hLow:
        return {"quadrant": "highT_lowH", "title": "情绪偏热 · 结构收缩", "tone": "warn",
                "stance": "指数强、个股弱的高位抱团形态；温度高但宽度不健康，脆弱性一旦继续上升，容易从结构行情转入退潮。"}
    if tHigh and not hHigh and not hLow:
        return {"quadrant": "highT_midH", "title": "情绪偏热 · 结构中性的扩散观察期", "tone": "warm",
                "stance": "情绪已经回暖，但扩散尚未全面确认；重点观察中位数/等权是否跟随、拥挤度是否继续抬升。"}
    if tLow and hHigh:
        return {"quadrant": "lowT_highH", "title": "情绪偏冷 · 结构修复", "tone": "repair",
                "stance": "情绪仍在低位，但结构先行走好，属于底部背离/蓄势形态；等待量能、涨停生态与两融变化的确认。"}
    if tLow and hLow:
        return {"quadrant": "lowT_lowH", "title": "全面退潮 / 冰点", "tone": "risk",
                "stance": "温度低、结构也弱，属于全面退潮区；不抢反弹，等待宽度与量能出现持续改善。"}
    if tLow:
        return {"quadrant": "lowT_midH", "title": "情绪偏冷 · 结构中性", "tone": "cool",
                "stance": "情绪仍在低位徘徊，结构未继续恶化；属于观察区，等待拐点信号。"}
    return {"quadrant": "mid", "title": "中性过渡区", "tone": "neutral",
            "stance": "温度与结构都不极端；多看斜率与背离，少做单边判断。"}


def decorate_scores(scores: dict) -> dict:
    out = {}
    for key in SCORE_P:
        out[key] = {"key": key, "value": scores[key], **SCORE_META[key], **grade_metric(key, scores[key])}
    return out


def market_risk_gate(scores: dict, state: dict | None = None) -> dict:
    """Prototype execution gate. Thresholds await rolling calibration.

    The research Top20 is never truncated; this gate only labels whether that
    research list is executable, watch-only or to be avoided.
    """
    state = state or describe_state(scores["T"], scores["H"])
    quadrant = state["quadrant"]
    F = _num(scores.get("F"))
    reasons = []
    if quadrant == "lowT_lowH" or F >= 80:
        permission = "回避"
        reasons.append("全面退潮/冰点" if quadrant == "lowT_lowH" else "脆弱性进入极端区")
    elif quadrant in {"highT_lowH", "lowT_midH"} or F >= 70:
        permission = "仅观察"
        if quadrant == "highT_lowH":
            reasons.append("情绪偏热但结构收缩")
        if quadrant == "lowT_midH":
            reasons.append("情绪偏冷、结构未修复")
        if F >= 70:
            reasons.append("脆弱性偏高")
    else:
        permission = "可执行"
        reasons.append("温度、结构与脆弱性未触发防守闸门")
    return {"permission": permission, "reasons": reasons, "prototype": True,
            "gate_thresholds": {"avoid_quadrant": "lowT_lowH", "avoid_F": 80, "watch_quadrants": ["highT_lowH", "lowT_midH"], "watch_F": 70}}
