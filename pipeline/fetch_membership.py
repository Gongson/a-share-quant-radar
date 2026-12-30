"""Fetch industry and recent concept membership aligned to the core snapshot."""
from __future__ import annotations

import argparse
import gzip
import pickle
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from .tushare_client import TushareClient, load_token
except ImportError:
    from tushare_client import TushareClient, load_token

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORE = ROOT / "data" / "cache" / "core_market.pkl.gz"
DEFAULT_OUT = ROOT / "data" / "cache" / "membership.pkl.gz"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def index_map(fields):
    return {name: i for i, name in enumerate(fields)}


def fetch_industry(client: TushareClient):
    rows = []
    for is_new in ("Y", "N"):
        fields, items = client.query("index_member_all", {"is_new": is_new},
                                     "ts_code,l1_name,l2_name,in_date,out_date,is_new")
        idx = index_map(fields)
        for row in items:
            code = str(row[idx["ts_code"]])
            if not code.endswith((".SH", ".SZ")):
                continue
            rows.append({
                "ts_code": code, "l1_name": str(row[idx["l1_name"]] or ""),
                "l2_name": str(row[idx["l2_name"]] or ""), "in_date": str(row[idx["in_date"]] or ""),
                "out_date": str(row[idx["out_date"]] or ""), "is_new": str(row[idx["is_new"]] or ""),
            })
    return rows


def fetch_concept_list(client: TushareClient, asof: str):
    fields, items = client.query(
        "dc_index", {"trade_date": asof, "idx_type": "概念板块"},
        "ts_code,name,trade_date,idx_type,up_num,down_num,leading,leading_code,pct_change,turnover_rate,total_mv",
    )
    idx = index_map(fields)
    out = []
    for row in items:
        code = str(row[idx["ts_code"]])
        name = str(row[idx["name"]] or "")
        if code and name:
            out.append({"ts_code": code, "name": name})
    return out


def fetch_concept_members(client: TushareClient, concept: str, start: str, end: str):
    by_date: dict[str, set[str]] = {}
    offset = 0
    page = 0
    while True:
        fields, items = client.query(
            "dc_member",
            {"ts_code": concept, "start_date": start, "end_date": end, "limit": "8000", "offset": str(offset)},
            "trade_date,ts_code,con_code,name",
        )
        if not items:
            break
        idx = index_map(fields)
        for row in items:
            day = str(row[idx["trade_date"]])
            code = str(row[idx["con_code"]])
            if code.endswith((".SH", ".SZ")):
                by_date.setdefault(day, set()).add(code)
        page += 1
        if len(items) < 8000 or page >= 20 or offset + 8000 > 100000:
            break
        offset += 8000
    return concept, {day: sorted(codes) for day, codes in by_date.items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--core", type=Path, default=DEFAULT_CORE)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-per-minute", type=int, default=420)
    args = ap.parse_args()
    started = time.time()
    with gzip.open(args.core, "rb") as f:
        core = pickle.load(f)
    asof = str(core["meta"]["asOf"])
    dates = list(core["meta"]["dates"])
    recent_dates = dates[-min(25, len(dates)):]
    client = TushareClient(load_token(ROOT), args.max_per_minute)
    industry = fetch_industry(client)
    concepts = fetch_concept_list(client, asof)
    print(f"[membership] asof={asof} industry_records={len(industry)} concepts={len(concepts)}", flush=True)
    members = {d: {} for d in recent_dates}
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(fetch_concept_members, client, c["ts_code"], recent_dates[0], recent_dates[-1]) for c in concepts]
        for fut in as_completed(futures):
            concept, by_date = fut.result()
            for d, codes in by_date.items():
                if d in members:
                    members[d][concept] = codes
            done += 1
            if done % 50 == 0 or done == len(futures):
                print(f"[membership] concepts={done}/{len(futures)} elapsed={time.time()-started:.0f}s", flush=True)
    snapshot = {
        "meta": {
            "asOf": asof, "generatedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "recentDates": recent_dates, "conceptCount": len(concepts), "industryRecordCount": len(industry),
            "stats": {"calls": client.calls, "retries": client.retries, "elapsed": round(time.time() - started, 1)},
        },
        "conceptList": concepts,
        "industryRecords": industry,
        "conceptMembersRecent": members,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.out, "wb", compresslevel=5) as f:
        pickle.dump(snapshot, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"[done] {args.out} size={args.out.stat().st_size/1024/1024:.1f}MB concepts={len(concepts)} calls={client.calls} retries={client.retries} elapsed={time.time()-started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
