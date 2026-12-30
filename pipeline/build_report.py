"""Render a deterministic Markdown snapshot report from the unified JSON."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DASHBOARD = ROOT / "data" / "unified_dashboard.json"


def clean(value) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").strip()


def fmt(value, digits: int = 1) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return clean(value)


def selected_directions(payload: dict) -> list[dict]:
    industry = payload.get("industry") or {}
    selected = industry.get("selected") or []
    ids = {str(item.get("id")) if isinstance(item, dict) else str(item) for item in selected}
    candidates = industry.get("candidates") or []
    return [c for c in candidates if str(c.get("id")) in ids]


def render_report(payload: dict) -> str:
    market = payload.get("market") or {}
    industry = payload.get("industry") or {}
    stock = payload.get("stock") or {}
    quality = payload.get("quality") or {}
    coverage = quality.get("coverage") or {}
    scores = market.get("scores") or {}
    state = market.get("state") or {}
    gate = market.get("risk_gate") or {}
    indicators = market.get("indicators") or []
    stock_indicators = (stock.get("candidates") or [{}])[0].get("indicators") or {}
    lines: list[str] = []
    lines.append("# 三层量化雷达 · 每日快照报告")
    lines.append("")
    lines.append(f"- 数据日：**{clean(payload.get('as_of'))}**")
    lines.append(f"- 生成时间：{clean(payload.get('generated_at'))}")
    lines.append(f"- 快照：`{clean(payload.get('snapshot_id'))}`")
    lines.append(f"- 模式：{clean(payload.get('mode'))}；演示数据：{clean(quality.get('is_demo'))}")
    lines.append("")
    lines.append("> 原型权重与门槛尚未回测校准，仅用于研究与观察，不构成投资建议。")
    lines.append("")
    lines.append("## 1. 大盘：能不能做")
    lines.append("")
    lines.append("| T 情绪温度 | H 结构健康 | F 脆弱性 | V 估值安全垫 | R 波动与分歧 |")
    lines.append("|---:|---:|---:|---:|---:|")
    lines.append("| " + " | ".join(fmt(scores.get(k)) for k in ("T", "H", "F", "V", "R")) + " |")
    lines.append("")
    lines.append(f"- 状态：**{clean(state.get('title') or state.get('quadrant'))}**")
    lines.append(f"- 风险闸门：**{clean(gate.get('permission'))}**"
                 + (f"（{clean('；'.join(str(x) for x in gate.get('reasons') or []))}）" if gate.get("reasons") else ""))
    indicators_scored = sum(1 for item in indicators if item.get("status") == "scored")
    lines.append(f"- 指标覆盖：{indicators_scored}/{len(indicators)} 项 scored；"
                 f"真实分位评分可靠：{clean(market.get('scores_reliable'))}")
    lines.append("")
    lines.append("## 2. 行业：往哪里看（当日锁定，最多 5 个，不补位）")
    lines.append("")
    lines.append("| 排名 | 方向 | 类型 | DirScore | Hot | 状态 | 成员 |")
    lines.append("|---:|---|---|---:|---:|---|---:|")
    for direction in selected_directions(payload):
        lines.append(
            f"| {clean(direction.get('rank'))} | {clean(direction.get('name'))} | "
            f"{clean(direction.get('type_label'))} | {fmt(direction.get('dir_score'))} | "
            f"{fmt(direction.get('hot'))} | {clean(direction.get('state'))} | "
            f"{fmt(direction.get('effective_members') or direction.get('member_count'), 0)} |")
    if not selected_directions(payload):
        lines.append("| — | 当日没有符合准入条件的方向 | — | — | — | — | — |")
    lines.append("")
    lines.append(f"- 合格方向候选：{clean(industry.get('eligible_count'))}；"
                 f"快照内候选：{clean(industry.get('candidate_count'))}；"
                 f"入选：{len(selected_directions(payload))}")
    lines.append("")
    lines.append("## 3. 个股：具体选谁（通过 E4/E5 后按综合分取 Top20，不补位）")
    lines.append("")
    lines.append(f"- 候选 {clean(coverage.get('stock_candidates'))} 只；"
                 f"通过 E4/E5 {clean(coverage.get('stock_gate_passed'))} 只；"
                 f"门槛外 {clean(coverage.get('stock_gate_failed'))} 只；"
                 f"最终清单 {len(stock.get('final_top20') or [])} 只")
    lines.append(f"- 平均指标覆盖：{fmt(coverage.get('stock_average_coverage'))}%")
    lines.append("")
    lines.append("| 排名 | 代码 | 名称 | 方向 | 角色 | 综合分 | 闸门 | 权限 |")
    lines.append("|---:|---|---|---|---|---:|---|---|")
    for item in (stock.get("final_top20") or []):
        gates = item.get("hard_gates") or {}
        lines.append(
            f"| {clean(item.get('final_rank'))} | {clean(item.get('code'))} | {clean(item.get('name'))} | "
            f"{clean(item.get('primary_direction_name'))} | {clean(item.get('role'))} | "
            f"{fmt((item.get('scores') or {}).get('composite'))} | "
            f"{'通过' if gates.get('pass') else '未通过'} | {clean(item.get('permission'))} |")
    if not stock.get("final_top20"):
        lines.append("| — | 当日没有通过硬门槛的候选 | — | — | — | — | — | — |")
    lines.append("")
    lines.append("## 4. 覆盖与限制")
    lines.append("")
    lines.append(f"- 大盘指标：{clean(coverage.get('market_indicators_scored'))}/{clean(coverage.get('market_indicators'))} scored；"
                 f"历史 {clean(coverage.get('market_history_days'))} 日")
    lines.append(f"- 行业指标：每方向 {clean(coverage.get('industry_indicators_per_direction'))} 项；"
                 f"篮子 {clean(coverage.get('industry_baskets_total'))} 个")
    lines.append(f"- 个股指标：每只 {clean(coverage.get('stock_indicators_per_stock'))} 项；"
                 f"指标键 {len(stock_indicators)}")
    lines.append(f"- 新闻覆盖：{clean(coverage.get('news_coverage'))}")
    limitations = quality.get("limitations") or []
    if limitations:
        lines.append("")
        lines.append("已知限制（摘自快照）：")
        lines.append("")
        for item in limitations:
            lines.append(f"- {clean(item)}")
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard", type=Path, default=DEFAULT_DASHBOARD)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    payload = json.loads(args.dashboard.read_text(encoding="utf-8"))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render_report(payload), encoding="utf-8")
    print(f"[report] wrote {args.out} ({args.out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
