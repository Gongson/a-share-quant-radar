"""One scheduled daily entry: fetch once, then compute and publish artifacts.

Stages:
  1. run_fetch        - core -> membership -> financial -> events -> context
  2. industry_layer   - 43-indicator baskets and at most 5 locked directions
  3. candidate list   - union of the selected directions' members
  4. candidate_context- announcements / news / audit for that candidate pool
  5. build_dashboard  - unified market/industry/stock JSON
  6. build_static     - GitHub Pages dist (injected JSON + static assets)

Any stage that exits non-zero aborts the whole run.  ``--reuse-inputs`` skips
only the Tushare fetch stages and is meant for local verification/re-export;
it never deploys by itself.
"""
from __future__ import annotations

import argparse
import gzip
import json
import pickle
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "cache"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def run_module(label: str, module: str, args: list[str]) -> float:
    cmd = [sys.executable, "-m", module, *args]
    print(f"[daily] {label}: {' '.join(cmd)}", flush=True)
    started = time.time()
    proc = subprocess.run(cmd, cwd=ROOT)
    if proc.returncode != 0:
        raise SystemExit(f"[daily] stage failed: {label} (exit {proc.returncode})")
    elapsed = time.time() - started
    print(f"[daily] {label} done in {elapsed:.0f}s", flush=True)
    return elapsed


def extract_candidates(industry_payload: dict) -> tuple[list[str], list[str]]:
    selected = industry_payload.get("selected") or industry_payload.get("selected_directions") or []
    selected_ids = []
    for item in selected:
        if isinstance(item, dict):
            value = item.get("id")
        else:
            value = item
        if value:
            selected_ids.append(str(value))
    members = industry_payload.get("direction_members") or industry_payload.get("directionMembers") or {}
    codes: set[str] = set()
    for direction_id in selected_ids:
        for code in members.get(direction_id) or []:
            codes.add(str(code))
    return selected_ids, sorted(codes)


def write_empty_candidate_context(path: Path, now: datetime) -> None:
    snapshot = {
        "meta": {
            "fetchedAt": now.isoformat(timespec="seconds"),
            "cutoff": now.isoformat(timespec="seconds"),
            "candidates": 0,
            "announcementsByCandidate": 0,
            "majorNewsRows": 0,
            "candidateCount": 0,
            "auditRows": 0,
            "auditCalls": 0,
            "sources": [],
            "majorNewsStatus": "skipped_no_candidates",
            "majorNewsError": None,
            "note": "当日没有入选方向/候选股；候选上下文未调用外部来源，不代表已覆盖。",
        },
        "announcements": {},
        "majorNews": [],
        "audit": {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb", compresslevel=5) as handle:
        pickle.dump(snapshot, handle, protocol=pickle.HIGHEST_PROTOCOL)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-days", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=16,
                        help="network concurrency for core/membership fetches (rate limit stays 420/min)")
    parser.add_argument("--max-per-minute", type=int, default=420)
    parser.add_argument("--asof", default=None)
    parser.add_argument("--reuse-inputs", action="store_true",
                        help="skip Tushare fetch stages and recompute from existing cache")
    parser.add_argument("--skip-static", action="store_true")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "dist",
                        help="static site output directory (default: dist)")
    args = parser.parse_args(argv)

    started = datetime.now(SHANGHAI)
    core = CACHE / "core_market.pkl.gz"
    membership = CACHE / "membership.pkl.gz"
    financial = CACHE / "financial_raw.pkl.gz"
    events = CACHE / "events.pkl.gz"
    market_context = CACHE / "market_context.pkl.gz"
    candidate_context = CACHE / "candidate_context.pkl.gz"
    industry_json = ROOT / "data" / "industry_layer.json"
    candidates_json = CACHE / "selected_candidates.json"
    dashboard_json = ROOT / "data" / "unified_dashboard.json"

    stage_seconds: dict[str, float] = {}
    if not args.reuse_inputs:
        fetch_args = [
            "--core-days", str(args.core_days), "--workers", str(args.workers),
            "--max-per-minute", str(args.max_per_minute),
        ]
        if args.asof:
            fetch_args += ["--asof", args.asof]
        stage_seconds["fetch"] = run_module("fetch-once", "pipeline.run_fetch", fetch_args)
    else:
        print("[daily] --reuse-inputs: skipping Tushare fetch stages", flush=True)

    for path in (core, membership, events, market_context, financial):
        if not path.is_file():
            raise SystemExit(f"[daily] required input missing: {path}")

    stage_seconds["industry"] = run_module("industry", "pipeline.industry_layer", [
        "--core", str(core), "--membership", str(membership),
        "--events", str(events), "--out", str(industry_json),
    ])
    industry_payload = json.loads(industry_json.read_text(encoding="utf-8"))
    selected_ids, codes = extract_candidates(industry_payload)
    candidates_json.write_text(json.dumps({
        "asOf": industry_payload.get("asOf") or industry_payload.get("as_of"),
        "selectedDirections": selected_ids,
        "codes": codes,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[daily] selected directions={len(selected_ids)} candidates={len(codes)}", flush=True)

    now = datetime.now(SHANGHAI)
    if codes:
        if args.reuse_inputs and candidate_context.is_file():
            existing = pickle.load(gzip.open(candidate_context, "rb"))
            existing_count = int((existing.get("meta") or {}).get("candidateCount") or 0)
            if existing_count == len(codes):
                print(f"[daily] reusing existing candidate context ({existing_count} candidates)", flush=True)
            else:
                stage_seconds["candidate"] = run_module("candidate-context", "pipeline.fetch_candidate_context", [
                    "--core", str(core), "--candidates-json", str(candidates_json),
                    "--out", str(candidate_context),
                ])
        else:
            stage_seconds["candidate"] = run_module("candidate-context", "pipeline.fetch_candidate_context", [
                "--core", str(core), "--candidates-json", str(candidates_json),
                "--out", str(candidate_context),
            ])
    else:
        write_empty_candidate_context(candidate_context, now)
        print("[daily] no selected candidates; wrote an explicitly empty candidate context", flush=True)

    dashboard_args = [
        "--core", str(core), "--membership", str(membership), "--events", str(events),
        "--financial", str(financial), "--market-context", str(market_context),
        "--candidate-context", str(candidate_context),
        "--out", str(dashboard_json), "--compact",
    ]
    stage_seconds["dashboard"] = run_module("dashboard", "pipeline.build_dashboard", dashboard_args)

    if not args.skip_static:
        stage_seconds["static"] = run_module("static", "pipeline.build_static", [
            "--dashboard", str(dashboard_json), "--out", str(args.out_dir),
        ])

    summary = {
        "schema_version": "unified-daily-v0.1",
        "startedAt": started.isoformat(timespec="seconds"),
        "finishedAt": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "reuseInputs": args.reuse_inputs,
        "selectedDirections": selected_ids,
        "candidateCount": len(codes),
        "stageSeconds": {k: round(v, 1) for k, v in stage_seconds.items()},
        "outputs": {
            "industry": str(industry_json),
            "candidates": str(candidates_json),
            "dashboard": str(dashboard_json),
            "dist": None if args.skip_static else str(args.out_dir),
        },
    }
    (ROOT / "data" / "daily_run.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[daily] completed: " + json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
