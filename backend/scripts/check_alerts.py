"""Check the live service and post an alert when something is wrong.

  MONITOR_URL=https://api.example.com MONITOR_TOKEN=... ALERT_WEBHOOK_URL=... python scripts/check_alerts.py
  python scripts/check_alerts.py --test      # sends a test alert

ALERT_WEBHOOK_URL receives {"text": "..."} (Slack, Google Chat and similar).
Exit code 1 means something is wrong. Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional


def _limit(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def problems(ready_status: Optional[int], status: Optional[Dict[str, Any]]) -> List[str]:
    """Each message names the runbook section to open (docs/RUNBOOK.md)."""
    found = []
    if ready_status != 200:
        found.append(f"[uptime] /health/ready returned {ready_status or 'no response'}")
    if status is None:
        if ready_status == 200:
            found.append("[uptime] /ops/status could not be read")
        return found
    requests, errors = status.get("recent_requests", 0), status.get("recent_server_errors", 0)
    if errors >= _limit("ALERT_MIN_ERRORS", 5) and errors / max(requests, 1) > _limit("ALERT_ERROR_RATE", 0.05):
        found.append(f"[errors] {errors} of the last {requests} requests failed")
    if (
        status.get("queued_jobs", 0) > _limit("ALERT_QUEUE_LENGTH", 20)
        or status.get("oldest_queued_seconds", 0) > _limit("ALERT_QUEUE_AGE_SECONDS", 600)
    ):
        found.append(f"[queue] {status['queued_jobs']} jobs waiting, oldest {status['oldest_queued_seconds']}s")
    if status.get("failed_jobs_last_hour", 0) > 0:
        found.append(f"[queue] {status['failed_jobs_last_hour']} jobs failed for good in the last hour")
    if (status.get("memory_mb") or 0) > _limit("ALERT_MEMORY_MB", 1700):
        found.append(f"[memory] API process is using {status['memory_mb']} MB")
    return found


def send(text: str) -> None:
    url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if not url:
        print("ALERT_WEBHOOK_URL is not set; alert not delivered.")
        return
    request = urllib.request.Request(
        url, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(request, timeout=20).read()


def _get(url: str, headers: Dict[str, str]):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except OSError:
        return None, b""


def main() -> int:
    if "--test" in sys.argv:
        send("KiranaFlow test alert. No action needed.")
        return 0
    base = os.environ["MONITOR_URL"].rstrip("/")
    ready, _ = _get(f"{base}/health/ready", {})
    code, body = _get(f"{base}/ops/status", {"X-Monitor-Token": os.getenv("MONITOR_TOKEN", "")})
    found = problems(ready, json.loads(body) if code == 200 else None)
    for line in found:
        print(line)
    if found:
        send("KiranaFlow alert\n" + "\n".join(found))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
