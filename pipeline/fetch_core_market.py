"""Fetch the shared all-market core snapshot once per daily run."""
from __future__ import annotations

import argparse
import gzip
import json
import math
import pickle
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

try:
    from .tushare_client import TushareClient, load_token
except ImportError:
    from tushare_client import TushareClient, load_token

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "data" / "cache" / "core_market.pkl.gz"
SHANGHAI = ZoneInfo("Asia/Shanghai")
MILLION = 1_000_000.0


def num(v, default=np.nan):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def index_map(fields):
    return {name: i for i, name in enumerate(fields)}


def columns(fields, items, wanted):
    idx = index_map(fields)
    out = {}
    for name in wanted:
        if name not in idx:
            raise RuntimeError(f"Tushare field missing: {name}")
        out[name] = [row[idx[name]] for row in items]
    return out


def fetch_calendar(client: TushareClient, days: int, cutoff: str):
    start = (datetime.strptime(cutoff, "%Y%m%d") - timedelta(days=days * 2 + 400)).strftime("%Y%m%d")
    fields, items = client.query("trade_cal", {"exchange": "SSE", "start_date": start, "end_date": cutoff}, "cal_date,is_open")
    ci = index_map(fields)
    dates = sorted(str(r[ci["cal_date"]]) for r in items if str(r[ci["is_open"]]) == "1")
    if not dates:
        raise RuntimeError("empty trade calendar")
    return dates


def fetch_stock_basic(client: TushareClient):
    fields, items = client.query("stock_basic", {"list_status": "L"}, "ts_code,name,list_date,market,industry")
    si = index_map(fields)
    return {
        str(r[si["ts_code"]]): {
            "name": str(r[si["name"]] or ""), "list_date": str(r[si["list_date"]] or ""),
            "market": str(r[si["market"]] or ""), "industry": str(r[si["industry"]] or ""),
        }
        for r in items if str(r[si["ts_code"]]).endswith((".SH", ".SZ"))
    }


def fetch_day(client: TushareClient, day: str):
    fields, items = client.query("daily", {"trade_date": day},
                                 "ts_code,trade_date,open,high,low,close,pre_close,vol,amount")
    d = columns(fields, items, ["ts_code", "open", "high", "low", "close", "pre_close", "vol", "amount"])
    rows = []
    for i, code in enumerate(d["ts_code"]):
        if not str(code).endswith((".SH", ".SZ")):
            continue
        rows.append((str(code), d["open"][i], d["high"][i], d["low"][i], d["close"][i],
                     d["pre_close"][i], d["vol"][i], d["amount"][i]))
    if not rows:
        return day, None, 0
    rows.sort(key=lambda x: x[0])
    codes = [r[0] for r in rows]
    code_i = {c: i for i, c in enumerate(codes)}
    n = len(codes)

    def array_from_rows(col):
        return np.array([num(r[col]) for r in rows], dtype=np.float64)

    frame = {name: array_from_rows(i + 1) for i, name in enumerate(("open", "high", "low", "close", "pre_close", "vol", "amount"))}
    frame["codes"] = codes
    frame["trade_date"] = day

    fields, items = client.query("daily_basic", {"trade_date": day},
                                 "ts_code,turnover_rate_f,free_share,float_share,circ_mv,total_mv,pe_ttm,pb")
    bi = index_map(fields)
    for name in ("turnover_rate_f", "free_share", "float_share", "circ_mv", "total_mv", "pe_ttm", "pb"):
        a = np.full(n, np.nan)
        for row in items:
            code = str(row[bi["ts_code"]])
            if code in code_i:
                a[code_i[code]] = num(row[bi[name]])
        frame[name] = a

    fields, items = client.query("adj_factor", {"trade_date": day}, "ts_code,adj_factor")
    ai = index_map(fields)
    a = np.full(n, np.nan)
    for row in items:
        code = str(row[ai["ts_code"]])
        if code in code_i:
            a[code_i[code]] = num(row[ai["adj_factor"]])
    frame["adj_factor"] = a

    fields, items = client.query("moneyflow", {"trade_date": day},
                                 "ts_code,buy_lg_amount,sell_lg_amount,buy_elg_amount,sell_elg_amount")
    mi = index_map(fields)
    flow = np.full(n, np.nan)
    for row in items:
        code = str(row[mi["ts_code"]])
        if code in code_i:
            flow[code_i[code]] = num(row[mi["buy_lg_amount"]], 0) + num(row[mi["buy_elg_amount"]], 0) - num(row[mi["sell_lg_amount"]], 0) - num(row[mi["sell_elg_amount"]], 0)
    frame["moneyflow_net_large"] = flow

    fields, items = client.query("limit_list_d", {"trade_date": day}, "ts_code,trade_date,limit,limit_times")
    li = index_map(fields)
    limits = {}
    for row in items:
        code = str(row[li["ts_code"]])
        if code in code_i:
            limits.setdefault(code, []).append({"limit": row[li["limit"]], "limit_times": num(row[li["limit_times"]], 0)})
    frame["limits"] = limits
    return day, frame, n


def default_cutoff():
    now = datetime.now(SHANGHAI)
    return (now.date() if now.hour >= 21 else now.date() - timedelta(days=1)).strftime("%Y%m%d")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=1000)
    ap.add_argument("--asof", default=None)
    ap.add_argument("--max-per-minute", type=int, default=420)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--max-days", type=int, default=None, help="For smoke tests only")
    args = ap.parse_args()
    started = time.time()
    client = TushareClient(load_token(ROOT), args.max_per_minute)
    calendar = fetch_calendar(client, max(args.days, 260), args.asof or default_cutoff())
    cutoff = args.asof or default_cutoff()
    candidates = [d for d in calendar if d <= cutoff]
    asof = None
    for d in reversed(candidates[-7:]):
        f, items = client.query("daily", {"trade_date": d}, "ts_code")
        if items:
            asof = d
            break
    if asof is None:
        raise RuntimeError("no daily data in recent candidate dates")
    dates = [d for d in calendar if d <= asof][-args.days:]
    if args.max_days:
        dates = dates[-args.max_days:]
    print(f"[core] asof={asof} dates={dates[0]}..{dates[-1]} ({len(dates)})", flush=True)
    info = fetch_stock_basic(client)
    frames = {}
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(fetch_day, client, d): d for d in dates}
        done = 0
        for fut in as_completed(futures):
            day, frame, n = fut.result()
            done += 1
            frames[day] = frame
            if done == 1 or done % 10 == 0 or done == len(futures):
                print(f"[core] {done}/{len(futures)} {day} stocks={n} elapsed={time.time()-started:.0f}s", flush=True)
    market_days = {d: frames[d] for d in dates if frames.get(d) is not None}
    if not market_days:
        raise RuntimeError("no market-day frames fetched")
    snapshot = {
        "meta": {
            "asOf": asof, "generatedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "dates": list(market_days), "historyDays": len(market_days), "cutoff": cutoff,
            "stats": {"calls": client.calls, "retries": client.retries, "elapsed": round(time.time() - started, 1)},
            "moneyflowUnit": "万元", "amountUnit": "千元",
        },
        "stockInfo": info,
        "marketDays": market_days,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.out, "wb", compresslevel=5) as f:
        pickle.dump(snapshot, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"[done] {args.out} size={args.out.stat().st_size/1024/1024:.1f}MB calls={client.calls} retries={client.retries} elapsed={time.time()-started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
