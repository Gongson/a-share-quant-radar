"""Immutable snapshot manifest and quality checks for the unified radar."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA_VERSION = "unified-v0.1"
VALID_ENDPOINT_STATUSES = {"ok", "partial", "missing", "failed"}


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def artifact_record(path: Path, root: Path | None = None) -> dict:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(p)
    rel = p.relative_to(root).as_posix() if root else p.name
    return {"path": rel, "bytes": p.stat().st_size, "sha256": sha256_file(p)}


def build_manifest(
    as_of: str,
    endpoints: dict[str, dict],
    artifacts: list[dict],
    fetch_started_at: str,
    fetch_finished_at: str | None = None,
    quality: dict | None = None,
    snapshot_id: str | None = None,
) -> dict:
    """Create a snapshot manifest.

    Endpoint records may contain calls, rows, status, error and params.  The
    snapshot hash covers stable fields only, not wall-clock timestamps.
    """
    if len(as_of) != 8 or not as_of.isdigit():
        raise ValueError("as_of must be YYYYMMDD")
    for name, rec in endpoints.items():
        if rec.get("status") not in VALID_ENDPOINT_STATUSES:
            raise ValueError(f"invalid status for {name}: {rec.get('status')}")
    stable = {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of,
        "endpoints": {k: {"status": v.get("status"), "calls": v.get("calls"),
                          "rows": v.get("rows"), "params": v.get("params")}
                      for k, v in sorted(endpoints.items())},
        "artifacts": sorted(artifacts, key=lambda x: x["path"]),
    }
    digest = hashlib.sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": snapshot_id or f"{as_of}-{digest[:12]}",
        "as_of": as_of,
        "fetch_started_at": fetch_started_at,
        "fetch_finished_at": fetch_finished_at or datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "endpoints": endpoints,
        "artifacts": artifacts,
        "quality": quality or {},
    }


def validate_manifest(manifest: dict, expected_endpoints: list[str] | None = None) -> list[str]:
    errors = []
    for key in ("schema_version", "snapshot_id", "as_of", "endpoints", "artifacts", "quality"):
        if key not in manifest:
            errors.append(f"missing {key}")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version mismatch")
    endpoints = manifest.get("endpoints") or {}
    if expected_endpoints is not None:
        for name in expected_endpoints:
            if name not in endpoints:
                errors.append(f"missing endpoint {name}")
    for name, rec in endpoints.items():
        if rec.get("status") not in VALID_ENDPOINT_STATUSES:
            errors.append(f"invalid status {name}")
    if not endpoints:
        errors.append("empty endpoint manifest")
    failed = [name for name, rec in endpoints.items() if rec.get("status") in {"failed", "missing"}]
    if failed:
        errors.append("failed/missing endpoints: " + ",".join(sorted(failed)))
    for art in manifest.get("artifacts") or []:
        for key in ("path", "sha256"):
            if not art.get(key):
                errors.append(f"artifact missing {key}")
    return errors


def write_manifest(manifest: dict, path: Path) -> None:
    errors = validate_manifest(manifest)
    if errors:
        raise ValueError("invalid manifest: " + "; ".join(errors))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
