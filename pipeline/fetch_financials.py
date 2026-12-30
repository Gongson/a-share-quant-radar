"""Fetch all-market financial statements and expectation data once."""
from __future__ import annotations

import argparse
import gzip
import pickle
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from .tushare_client import TushareClient, load_token
except ImportError:
    from tushare_client import TushareClient, load_token

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORE = ROOT / "data" / "cache" / "core_market.pkl.gz"
DEFAULT_OUT = ROOT / "data" / "cache" / "financial_raw.pkl.gz"
SHANGHAI = ZoneInfo("Asia/Shanghai")

PERIOD_FIELDS = {
    "fina_indicator_vip": "ts_code,ann_date,end_date,or_yoy,tr_yoy,dt_netprofit_yoy,netprofit_yoy,grossprofit_margin,roe,debt_to_assets,profit_dedt",
    "income_vip": "ts_code,ann_date,end_date,report_type,revenue,total_revenue,n_income,n_income_attr_p",
    "balancesheet_vip": "ts_code,ann_date,end_date,report_type,total_share,accounts_receiv,inventories,goodwill,total_cur_liab,total_assets,total_hldr_eqy_exc_min_int",
    "cashflow_vip": "ts_code,ann_date,end_date,report_type,n_cashflow_act",
    "forecast_vip": "ts_code,ann_date,end_date,type,p_change_min,p_change_max,net_profit_min,net_profit_max,last_parent_net,first_ann_date,update_flag",
    "express_vip": "ts_code,ann_date,end_date,n_income,yoy_net_profit",
    "fina_mainbz_vip": "ts_code,end_date,bz_item,bz_code,bz_sales,bz_profit",
}


def rows_as_dicts(fields, items):
    return [{name: row[i] if i < len(row) else None for i, name in enumerate(fields)} for row in items]


def fetch_paginated(client: TushareClient, endpoint: str, params: dict, fields: str,
                    page_size: int = 5000, max_pages: int = 80):
    rows = []
    offset = 0
    pages = 0
    while pages < max_pages:
        call_params = dict(params)
        call_params.update({"limit": str(page_size), "offset": str(offset)})
        f, items = client.query(endpoint, call_params, fields)
        if not items:
            break
        rows.extend(rows_as_dicts(f, items))
        pages += 1
        if len(items) < page_size:
            break
        offset += page_size
    return rows


def recent_periods(asof: str, count: int = 8):
    y, m = int(asof[:4]), int(asof[4:6])
    periods = []
    for year in (y - 2, y - 1, y):
        for suffix in ("0331", "0630", "0930", "1231"):
            period = f"{year}{suffix}"
            if period <= asof:
                periods.append(period)
    return sorted(periods)[-count:]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--core", type=Path, default=DEFAULT_CORE)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--periods", default=None, help="comma separated YYYYMMDD override for smoke tests")
    ap.add_argument("--rc-days", type=int, default=60)
    ap.add_argument("--max-per-minute", type=int, default=420)
    args = ap.parse_args()
    started = time.time()
    with gzip.open(args.core, "rb") as f:
        core = pickle.load(f)
    asof = str(core["meta"]["asOf"])
    periods = [p.strip() for p in args.periods.split(",") if p.strip()] if args.periods else recent_periods(asof)
    client = TushareClient(load_token(ROOT), args.max_per_minute)
    finance = {}
    for endpoint in ("fina_indicator_vip", "income_vip", "balancesheet_vip", "cashflow_vip",
                     "forecast_vip", "express_vip"):
        all_rows = []
        for period in periods:
            rows = fetch_paginated(client, endpoint, {"period": period}, PERIOD_FIELDS[endpoint])
            all_rows.extend(rows)
            print(f"[finance] {endpoint} {period} rows={len(rows)}", flush=True)
        finance[endpoint] = all_rows

    mainbz_periods = sorted([p for p in periods if p.endswith(("1231", "0630"))])[-2:]
    mainbz_rows = []
    for period in mainbz_periods:
        rows = fetch_paginated(client, "fina_mainbz_vip", {"period": period}, PERIOD_FIELDS["fina_mainbz_vip"])
        mainbz_rows.extend(rows)
        print(f"[finance] fina_mainbz_vip {period} rows={len(rows)}", flush=True)
    finance["mainbz"] = mainbz_rows

    end_rc = datetime.strptime(asof, "%Y%m%d")
    start_rc = (end_rc - timedelta(days=max(1, args.rc_days) - 1)).strftime("%Y%m%d")
    rc_rows = fetch_paginated(
        client, "report_rc",
        {"start_date": start_rc, "end_date": asof},
        "ts_code,name,report_date,quarter,eps,rating,tp,org_name",
    )
    finance["report_rc"] = rc_rows
    print(f"[finance] report_rc rows={len(rc_rows)}", flush=True)
    finance["audit"] = {}  # candidate-specific; filled by the candidate-context stage
    snapshot = {
        "meta": {
            "asOf": asof, "generatedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "periods": periods, "mainbzPeriods": mainbz_periods, "reportRcStart": start_rc,
            "stats": {"calls": client.calls, "retries": client.retries, "elapsed": round(time.time() - started, 1)},
        },
        "finance": finance,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.out, "wb", compresslevel=5) as f:
        pickle.dump(snapshot, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"[done] {args.out} size={args.out.stat().st_size/1024/1024:.1f}MB calls={client.calls} retries={client.retries} elapsed={time.time()-started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
