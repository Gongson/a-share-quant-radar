"""Fetch raw market-context data used by the 26-indicator market layer."""
from __future__ import annotations

import argparse
import gzip
import pickle
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from .tushare_client import TushareClient, load_token
except ImportError:
    from tushare_client import TushareClient, load_token

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORE = ROOT / "data" / "cache" / "core_market.pkl.gz"
DEFAULT_OUT = ROOT / "data" / "cache" / "market_context.pkl.gz"
SHANGHAI = ZoneInfo("Asia/Shanghai")
INDEXES = ["000300.SH", "000016.SH", "000905.SH", "000852.SH"]
FUT_CONTINUOUS = {"IF": "IF.CFX", "IH": "IH.CFX", "IC": "IC.CFX", "IM": "IM.CFX"}


def index_map(fields):
    return {name: i for i, name in enumerate(fields)}


def rows_as_dicts(fields, items):
    return [{name: row[i] if i < len(row) else None for i, name in enumerate(fields)} for row in items]


def fetch_pages(client, endpoint, params, fields, page_size=8000, max_pages=60):
    rows = []
    offset = 0
    for _ in range(max_pages):
        p = dict(params)
        p.update({"limit": str(page_size), "offset": str(offset)})
        f, items = client.query(endpoint, p, fields)
        if not items:
            break
        rows.extend(rows_as_dicts(f, items))
        if len(items) < page_size:
            break
        offset += page_size
    return rows


def quarter_periods(asof: str, count: int = 10):
    y, m = int(asof[:4]), int(asof[4:6])
    out = []
    for year in (y - 2, y - 1, y):
        for suffix in ("0331", "0630", "0930", "1231"):
            if f"{year}{suffix}" <= asof:
                out.append(f"{year}{suffix}")
    return sorted(out, reverse=True)[:count]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--core", type=Path, default=DEFAULT_CORE)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--max-per-minute", type=int, default=420)
    ap.add_argument("--skip-futures", action="store_true")
    ap.add_argument("--skip-fund", action="store_true")
    args = ap.parse_args()
    started = time.time()
    with gzip.open(args.core, "rb") as f:
        core = pickle.load(f)
    asof = str(core["meta"]["asOf"])
    dates = list(core["meta"]["dates"])
    start, end = dates[0], dates[-1]
    client = TushareClient(load_token(ROOT), args.max_per_minute)

    margin = fetch_pages(client, "margin", {"start_date": start, "end_date": end},
                         "trade_date,exchange_id,rzye,rzmre,rzche,rqye,rzrqye", page_size=5000, max_pages=40)
    print(f"[context] margin rows={len(margin)}", flush=True)

    index_daily = {}
    for code in INDEXES:
        rows = fetch_pages(client, "index_daily", {"ts_code": code, "start_date": start, "end_date": end},
                           "ts_code,trade_date,open,high,low,close,pre_close,pct_chg,amount", page_size=5000, max_pages=10)
        index_daily[code] = rows
    print(f"[context] index_daily indexes={len(index_daily)}", flush=True)

    val_start = f"{int(asof[:4]) - 11}{asof[4:]}"
    valuation = fetch_pages(client, "index_dailybasic", {"ts_code": "000300.SH", "start_date": val_start, "end_date": end},
                            "trade_date,pe_ttm,pb", page_size=5000, max_pages=10)
    print(f"[context] index_dailybasic rows={len(valuation)}", flush=True)

    fut_basic, fut_mapping, fut_daily = [], {}, {}
    if not args.skip_futures:
        fut_basic = fetch_pages(client, "fut_basic", {"exchange": "CFFEX"},
                                "ts_code,name,list_date,delist_date,multiplier", page_size=3000, max_pages=10)
        contracts = set()
        date_set = set(dates)
        for product, cont in FUT_CONTINUOUS.items():
            rows = fetch_pages(client, "fut_mapping", {"ts_code": cont},
                               "ts_code,trade_date,mapping_ts_code", page_size=5000, max_pages=10)
            # fut_mapping returns the full product history.  Keep only contracts
            # mapped to a trade date in the shared snapshot window.
            rows = [r for r in rows if str(r.get("trade_date")) in date_set]
            fut_mapping[product] = rows
            contracts.update(str(r["mapping_ts_code"]) for r in rows if r.get("mapping_ts_code"))
        for i, code in enumerate(sorted(contracts)):
            rows = fetch_pages(client, "fut_daily", {"ts_code": code, "start_date": start, "end_date": end},
                               "ts_code,trade_date,close,oi", page_size=5000, max_pages=10)
            fut_daily[code] = rows
            if (i + 1) % 20 == 0 or i + 1 == len(contracts):
                print(f"[context] fut_daily contracts={i + 1}/{len(contracts)}", flush=True)

    fund = {"period": None, "rows": []}
    if not args.skip_fund:
        for period in quarter_periods(asof):
            rows = fetch_pages(client, "fund_portfolio", {"period": period},
                               "ts_code,symbol,mkv", page_size=8000, max_pages=40)
            if rows:
                fund = {"period": period, "rows": rows}
                print(f"[context] fund_portfolio period={period} rows={len(rows)}", flush=True)
                break

    snapshot = {
        "meta": {
            "asOf": asof, "generatedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "dates": dates, "indexCodes": INDEXES,
            "stats": {"calls": client.calls, "retries": client.retries, "elapsed": round(time.time() - started, 1)},
        },
        "margin": margin,
        "indexDaily": index_daily,
        "indexValuation": valuation,
        "futures": {"basic": fut_basic, "mapping": fut_mapping, "daily": fut_daily},
        "fundPortfolio": fund,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.out, "wb", compresslevel=5) as f:
        pickle.dump(snapshot, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"[done] {args.out} size={args.out.stat().st_size/1024/1024:.1f}MB calls={client.calls} retries={client.retries} elapsed={time.time()-started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
