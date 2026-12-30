"""Single-entry daily fetch orchestrator.

Each specialist fetcher is invoked once.  Downstream scoring never calls
Tushare directly.  The candidate context stage is deliberately conditional:
it is run after the market/industry selection stage has written a candidate
list; without it the shared research snapshot is still usable for market and
industry work but is marked incomplete.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
DEFAULT_DIR = ROOT / "data" / "cache"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def run_stage(label: str, args: list[str], dry_run: bool = False):
    cmd = [sys.executable, str(PIPE / args[0]), *args[1:]]
    print(f"[stage] {label}: {' '.join(cmd)}", flush=True)
    if dry_run:
        return
    started = time.time()
    proc = subprocess.run(cmd, cwd=ROOT)
    if proc.returncode != 0:
        raise SystemExit(f"stage failed: {label} (exit {proc.returncode})")
    print(f"[stage] {label} done in {time.time()-started:.0f}s", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--core-days", type=int, default=1000)
    ap.add_argument("--asof", default=None)
    ap.add_argument("--workers", type=int, default=16,
                    help="network concurrency for core/membership fetches (rate limit stays 420/min)")
    ap.add_argument("--max-per-minute", type=int, default=420)
    ap.add_argument("--financial-periods", default=None)
    ap.add_argument("--candidates-json", type=Path, default=None)
    ap.add_argument("--skip-membership", action="store_true")
    ap.add_argument("--skip-financial", action="store_true")
    ap.add_argument("--skip-events", action="store_true")
    ap.add_argument("--skip-context", action="store_true")
    ap.add_argument("--skip-candidate", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    d = DEFAULT_DIR
    d.mkdir(parents=True, exist_ok=True)
    core = d / "core_market.pkl.gz"
    common = ["--max-per-minute", str(args.max_per_minute)]
    run_stage("core-market", ["fetch_core_market.py", "--days", str(args.core_days), "--workers", str(args.workers),
                              "--out", str(core), *common,
                              *(["--asof", args.asof] if args.asof else [])], args.dry_run)
    if not args.skip_membership:
        run_stage("membership", ["fetch_membership.py", "--core", str(core), "--out", str(d / "membership.pkl.gz"),
                                 "--workers", str(args.workers), *common], args.dry_run)
    if not args.skip_financial:
        run_stage("financials", ["fetch_financials.py", "--core", str(core), "--out", str(d / "financial_raw.pkl.gz"), *common,
                                 *(["--periods", args.financial_periods] if args.financial_periods else [])], args.dry_run)
    if not args.skip_events:
        run_stage("events", ["fetch_events.py", "--core", str(core), "--out", str(d / "events.pkl.gz"), *common], args.dry_run)
    if not args.skip_context:
        run_stage("market-context", ["fetch_market_context.py", "--core", str(core), "--out", str(d / "market_context.pkl.gz"), *common], args.dry_run)
    if args.candidates_json and not args.skip_candidate:
        run_stage("candidate-context", ["fetch_candidate_context.py", "--core", str(core),
                                        "--candidates-json", str(args.candidates_json),
                                        "--out", str(d / "candidate_context.pkl.gz")], args.dry_run)
    summary = {
        "schema_version": "unified-fetch-v0.1",
        "generatedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "coreDays": args.core_days, "asofArg": args.asof,
        "candidateStage": bool(args.candidates_json and not args.skip_candidate),
        "artifacts": [str(d / name) for name in (
            "core_market.pkl.gz", "membership.pkl.gz", "financial_raw.pkl.gz", "events.pkl.gz",
            "market_context.pkl.gz", "candidate_context.pkl.gz",
        )],
    }
    if not args.dry_run:
        (d / "fetch_stages.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[fetch] one scheduled entry completed" + (" (dry run)" if args.dry_run else ""), flush=True)


if __name__ == "__main__":
    main()
