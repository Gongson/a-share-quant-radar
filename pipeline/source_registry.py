"""Declarative inventory of the single daily ingestion run.

The registry is intentionally independent of network code.  Fetch code and the
quality manifest both consume this list so a layer cannot silently fetch its
own private copy of the same endpoint.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Iterable


ALL_LAYERS = frozenset({"market", "industry", "stock"})


@dataclass(frozen=True)
class EndpointSpec:
    name: str
    group: str
    scope: str
    fetch_unit: str
    layers: frozenset[str]
    key_fields: tuple[str, ...]
    description: str


SOURCES: tuple[EndpointSpec, ...] = (
    # Master and membership
    EndpointSpec("trade_cal", "reference", "exchange", "date-range", ALL_LAYERS, ("cal_date",), "Unified trading calendar and as-of selection"),
    EndpointSpec("stock_basic", "reference", "all-A", "snapshot", ALL_LAYERS, ("ts_code",), "Security master, names, market and listing status"),
    EndpointSpec("index_member_all", "membership", "all-A", "classification", ALL_LAYERS, ("ts_code", "l1_name", "l2_name"), "Shenwan industry membership history"),
    EndpointSpec("index_classify", "membership", "index", "snapshot", frozenset({"industry"}), ("index_code",), "Industry/index classification if required by a layer"),
    EndpointSpec("dc_index", "membership", "concept", "date", frozenset({"industry", "stock"}), ("ts_code", "trade_date"), "Eastmoney concept basket list"),
    EndpointSpec("dc_member", "membership", "concept", "concept", frozenset({"industry", "stock"}), ("ts_code", "trade_date", "con_code"), "Concept members; retain the recent 25-session window"),
    # Shared market-wide panels
    EndpointSpec("daily", "market_panel", "all-A", "date", ALL_LAYERS, ("ts_code", "trade_date"), "Open/high/low/close, volume, amount and pre-close"),
    EndpointSpec("adj_factor", "market_panel", "all-A", "date", ALL_LAYERS, ("ts_code", "trade_date"), "Adjustment factors for all adjusted prices and log returns"),
    EndpointSpec("daily_basic", "market_panel", "all-A", "date", ALL_LAYERS, ("ts_code", "trade_date"), "Turnover, free-float shares, market value, PE_TTM and PB"),
    EndpointSpec("moneyflow", "market_panel", "all-A", "date", ALL_LAYERS, ("ts_code", "trade_date"), "Large and extra-large order flows"),
    EndpointSpec("limit_list_d", "market_panel", "all-A", "date", ALL_LAYERS, ("ts_code", "trade_date"), "Limit-up, limit-down and failed-board events"),
    # Events and positioning
    EndpointSpec("top_list", "events", "all-A", "date", frozenset({"stock", "market"}), ("ts_code", "trade_date"), "Dragon-tiger list net amount"),
    EndpointSpec("top_inst", "events", "all-A", "date", frozenset({"stock", "market"}), ("ts_code", "trade_date", "exalter"), "Institutional seats on the dragon-tiger list"),
    EndpointSpec("block_trade", "events", "all-A", "date", frozenset({"stock"}), ("ts_code", "trade_date", "price"), "Block-trade price, volume and amount"),
    EndpointSpec("cyq_perf", "events", "all-A", "date", frozenset({"stock"}), ("ts_code", "trade_date"), "Chip cost distribution and winner rate"),
    # Market context
    EndpointSpec("margin", "market_context", "exchange", "date-range", frozenset({"market"}), ("trade_date",), "Margin balance and financing purchases"),
    EndpointSpec("index_daily", "market_context", "index", "date-range", frozenset({"market", "industry"}), ("ts_code", "trade_date"), "Broad-index returns, closes and turnover"),
    EndpointSpec("index_dailybasic", "market_context", "index", "date-range", frozenset({"market"}), ("ts_code", "trade_date"), "Index PE/PB valuation history"),
    EndpointSpec("fut_basic", "market_context", "futures", "snapshot", frozenset({"market"}), ("ts_code",), "Index-futures contract master"),
    EndpointSpec("fut_mapping", "market_context", "futures", "date-range", frozenset({"market"}), ("ts_code", "trade_date"), "Dominant-futures mapping"),
    EndpointSpec("fut_daily", "market_context", "futures", "date-range", frozenset({"market"}), ("ts_code", "trade_date"), "Futures settlement for basis"),
    EndpointSpec("fund_portfolio", "market_context", "fund", "quarter", frozenset({"market"}), ("ts_code", "ann_date", "symbol"), "Public-fund holdings for the crowding basket"),
    # Financial statements and expectations
    EndpointSpec("fina_indicator_vip", "financial", "all-A", "period", frozenset({"stock"}), ("ts_code", "end_date", "ann_date"), "Growth, margin, ROE, leverage and deducted profit"),
    EndpointSpec("income_vip", "financial", "all-A", "period", frozenset({"stock"}), ("ts_code", "end_date", "ann_date"), "Revenue and net profit"),
    EndpointSpec("balancesheet_vip", "financial", "all-A", "period", frozenset({"stock"}), ("ts_code", "end_date", "ann_date"), "Assets, liabilities, goodwill, receivables and inventory"),
    EndpointSpec("cashflow_vip", "financial", "all-A", "period", frozenset({"stock"}), ("ts_code", "end_date", "ann_date"), "Operating cash flow"),
    EndpointSpec("forecast_vip", "financial", "all-A", "period", frozenset({"stock"}), ("ts_code", "end_date", "ann_date"), "Earnings forecasts"),
    EndpointSpec("express_vip", "financial", "all-A", "period", frozenset({"stock"}), ("ts_code", "end_date", "ann_date"), "Earnings express reports"),
    EndpointSpec("fina_mainbz_vip", "financial", "all-A", "period", frozenset({"stock"}), ("ts_code", "end_date", "bz_code"), "Main-business product/industry/region segments"),
    EndpointSpec("fina_audit", "financial", "candidate", "security", frozenset({"stock"}), ("ts_code", "end_date", "ann_date"), "Audit opinions; fetched for selected candidate directions"),
    EndpointSpec("report_rc", "financial", "all-A", "date-range", frozenset({"stock"}), ("ts_code", "report_date", "quarter"), "Analyst EPS forecasts and revisions"),
    # External news
    EndpointSpec("cninfo_announcements", "news", "candidate", "security", frozenset({"stock"}), ("code", "published_at", "title"), "CNINFO announcement titles for candidates"),
    EndpointSpec("major_news", "news", "market", "date-range", frozenset({"stock"}), ("title", "published_at", "source"), "Tushare major_news long-form headlines"),
)


def registry() -> tuple[EndpointSpec, ...]:
    names = [s.name for s in SOURCES]
    if len(names) != len(set(names)):
        raise RuntimeError("duplicate endpoint in source registry")
    return SOURCES


def endpoints_for(layer: str) -> list[str]:
    if layer not in ALL_LAYERS:
        raise ValueError(f"unknown layer: {layer}")
    return [s.name for s in SOURCES if layer in s.layers]


def registry_records() -> list[dict]:
    return [
        {
            **asdict(spec),
            "layers": sorted(spec.layers),
            "key_fields": list(spec.key_fields),
        }
        for spec in SOURCES
    ]


if __name__ == "__main__":
    import json

    print(json.dumps({"count": len(SOURCES), "sources": registry_records()}, ensure_ascii=False, indent=2))
