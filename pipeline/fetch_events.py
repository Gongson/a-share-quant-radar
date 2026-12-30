"""Fetch recent exchange events and chip distribution for the shared snapshot."""
from __future__ import annotations

import argparse
import gzip
import pickle
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from .tushare_client import TushareClient, load_token
except ImportError:
    from tushare_client import TushareClient, load_token

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORE = ROOT / "data" / "cache" / "core_market.pkl.gz"
DEFAULT_OUT = ROOT / "data" / "cache" / "events.pkl.gz"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def index_map(fields):
    return {name: i for i, name in enumerate(fields)}


def by_date_rows(client: TushareClient, endpoint: str, dates: list[str], fields: str, want: list[str]):
    out = {}
    for day in dates:
        f, items = client.query(endpoint, {"trade_date": day}, fields)
        idx = index_map(f)
        grouped = defaultdict(list)
        for row in items:
            code = str(row[idx["ts_code"]])
            if not code.endswith((".SH", ".SZ")):
                continue
            grouped[code].append({name: row[idx[name]] for name in want})
        out[day] = dict(grouped)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--core", type=Path, default=DEFAULT_CORE)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--window", type=int, default=20)
    ap.add_argument("--inst-window", type=int, default=250, help="Dragon-tiger seat history for the market 5.5 series")
    ap.add_argument("--max-per-minute", type=int, default=420)
    args = ap.parse_args()
    started = time.time()
    with gzip.open(args.core, "rb") as f:
        core = pickle.load(f)
    asof = str(core["meta"]["asOf"])
    all_dates = list(core["meta"]["dates"])
    dates = all_dates[-args.window:]
    inst_dates = all_dates[-args.inst_window:]
    client = TushareClient(load_token(ROOT), args.max_per_minute)

    top_list = by_date_rows(
        client, "top_list", dates, "ts_code,trade_date,net_amount,amount",
        ["net_amount", "amount"],
    )
    print(f"[events] top_list dates={len(top_list)}", flush=True)
    top_inst = by_date_rows(
        client, "top_inst", inst_dates, "ts_code,trade_date,exalter,net_buy,buy,sell",
        ["exalter", "net_buy", "buy", "sell"],
    )
    print(f"[events] top_inst dates={len(top_inst)}", flush=True)
    block_trade = by_date_rows(
        client, "block_trade", dates, "ts_code,trade_date,price,vol,amount",
        ["price", "vol", "amount"],
    )
    print(f"[events] block_trade dates={len(block_trade)}", flush=True)

    cyq = {}
    offset = 0
    while True:
        fields, items = client.query(
            "cyq_perf", {"trade_date": asof, "limit": "10000", "offset": str(offset)},
            "ts_code,cost_15pct,cost_50pct,cost_85pct,weight_avg,winner_rate",
        )
        if not items:
            break
        idx = index_map(fields)
        for row in items:
            code = str(row[idx["ts_code"]])
            if code.endswith((".SH", ".SZ")):
                cyq[code] = {k: row[idx[k]] for k in ("cost_15pct", "cost_50pct", "cost_85pct", "weight_avg", "winner_rate")}
        if len(items) < 10000:
            break
        offset += 10000
    print(f"[events] cyq_perf stocks={len(cyq)}", flush=True)
    snapshot = {
        "meta": {
            "asOf": asof, "generatedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "eventDates": dates, "stats": {"calls": client.calls, "retries": client.retries, "elapsed": round(time.time() - started, 1)},
            "topInstDates": inst_dates,
        },
        "topListByDate": top_list,
        "topInstByDate": top_inst,
        "blockTradeByDate": block_trade,
        "cyq": cyq,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.out, "wb", compresslevel=5) as f:
        pickle.dump(snapshot, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"[done] {args.out} size={args.out.stat().st_size/1024/1024:.1f}MB calls={client.calls} retries={client.retries} elapsed={time.time()-started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
