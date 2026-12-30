"""Export the unified dashboard to a static site for GitHub Pages.

The page reads the JSON embedded in ``#initial-data``; the same escaping as
``server.mjs`` is used so no snapshot value can break out of the script island.
Demonstration / smoke snapshots are refused unless explicitly allowed.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

try:
    from .build_report import render_report
except ImportError:
    from build_report import render_report

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DASHBOARD = ROOT / "data" / "unified_dashboard.json"
DEFAULT_PUBLIC = ROOT / "public"
DEFAULT_OUT = ROOT / "dist"
PLACEHOLDER = "__INITIAL_DATA__"
ASSETS = ("styles.css", "app.js")


def escape_for_script(payload: str) -> str:
    return (payload.replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def build_static(dashboard_path: Path = DEFAULT_DASHBOARD, out_dir: Path = DEFAULT_OUT,
                 public_dir: Path = DEFAULT_PUBLIC, *, allow_demo: bool = False,
                 allow_non_production: bool = False) -> dict:
    payload = json.loads(Path(dashboard_path).read_text(encoding="utf-8"))
    quality = payload.get("quality") or {}
    if quality.get("is_demo") is True and not allow_demo:
        raise SystemExit("refusing to publish a demo snapshot; pass --allow-demo only for local preview")
    if (quality.get("is_smoke") is True or quality.get("production_ready") is False) and not allow_non_production:
        raise SystemExit("refusing to publish a smoke/non-production snapshot; pass --allow-non-production for local preview")
    template = (Path(public_dir) / "index.html").read_text(encoding="utf-8")
    occurrences = template.count(PLACEHOLDER)
    if occurrences != 1:
        raise SystemExit(f"index.html must contain {PLACEHOLDER} exactly once; found {occurrences}")
    serialized = escape_for_script(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    html = template.replace(PLACEHOLDER, serialized)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for asset in ASSETS:
        shutil.copyfile(Path(public_dir) / asset, out / asset)
    (out / "index.html").write_text(html, encoding="utf-8")
    data_dir = out / "data"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "unified_dashboard.json").write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (out / "report.md").write_text(render_report(payload), encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    if PLACEHOLDER in html:
        raise SystemExit("placeholder replacement failed")
    return {
        "out": str(out), "dataDate": payload.get("as_of"), "generatedAt": payload.get("generated_at"),
        "snapshotId": payload.get("snapshot_id"), "isDemo": bool(quality.get("is_demo")),
        "bytes": {"index": (out / "index.html").stat().st_size,
                  "data": (data_dir / "unified_dashboard.json").stat().st_size},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard", type=Path, default=DEFAULT_DASHBOARD)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--public", type=Path, default=DEFAULT_PUBLIC)
    parser.add_argument("--allow-demo", action="store_true")
    parser.add_argument("--allow-non-production", action="store_true")
    args = parser.parse_args(argv)
    try:
        summary = build_static(args.dashboard, args.out, args.public,
                               allow_demo=args.allow_demo, allow_non_production=args.allow_non_production)
    except SystemExit as exc:
        print(f"[static] {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
