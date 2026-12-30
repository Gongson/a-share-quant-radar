"""Small thread-safe Tushare Pro client with rate limiting and retries."""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path


class TushareError(RuntimeError):
    pass


class TushareClient:
    def __init__(self, token: str, max_per_minute: int = 420, max_retries: int = 6):
        if not token:
            raise TushareError("empty Tushare token")
        self.token = token
        self.interval = 60.0 / max_per_minute
        self.next_at = 0.0
        self.max_retries = max_retries
        self.lock = threading.Lock()
        self.calls = 0
        self.retries = 0

    def _wait_slot(self):
        with self.lock:
            now = time.monotonic()
            if now < self.next_at:
                delay = self.next_at - now
                self.next_at += self.interval
            else:
                delay = 0.0
                self.next_at = now + self.interval
        if delay > 0:
            time.sleep(delay)

    def query(self, api_name: str, params: dict, fields: str = ""):
        payload = json.dumps({"api_name": api_name, "token": self.token, "params": params, "fields": fields}).encode("utf-8")
        last_error = None
        for attempt in range(self.max_retries):
            self._wait_slot()
            self.calls += 1
            try:
                req = urllib.request.Request(
                    "https://api.tushare.pro", data=payload,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=90) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                if body.get("code") == 0:
                    data = body.get("data") or {}
                    return data.get("fields") or [], data.get("items") or []
                msg = str(body.get("msg") or "")
                last_error = TushareError(f"{api_name}: {body.get('code')} {msg}")
                if body.get("code") == 40203:
                    raise last_error
                if any(k in msg for k in ("每分钟", "频率", "最多访问", "frequency", "too many", "timeout")):
                    self.retries += 1
                    time.sleep(min(60, 5 * (attempt + 1)))
                    continue
                raise last_error
            except TushareError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last_error = exc
                self.retries += 1
                time.sleep(min(60, 3 * (attempt + 1)))
        raise TushareError(f"{api_name} failed after retries: {last_error}")


def load_token(project_root: Path, explicit_file: Path | None = None) -> str:
    env = os.environ.get("TUSHARE_TOKEN", "").strip()
    if env:
        return env
    candidates = []
    if explicit_file:
        candidates.append(explicit_file)
    candidates += [project_root / ".env", project_root / ".env.local",
                   project_root.parent / "theme-radar" / ".env",
                   Path.home() / ".tushare" / "token"]
    for path in candidates:
        if path and path.exists():
            raw = path.read_text(encoding="utf-8-sig")
            for line in raw.splitlines():
                if line.strip().startswith("TUSHARE_TOKEN") and "=" in line:
                    value = line.split("=", 1)[1].strip().strip("'\"")
                    if value:
                        return value
            value = raw.strip().splitlines()[0].strip() if raw.strip() else ""
            if value and "=" not in value:
                return value
    raise TushareError("TUSHARE_TOKEN not found in environment or configured files")
