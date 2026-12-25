"""Send assessments at rising concurrency and report time and failures.

  python scripts/load_test.py --url http://127.0.0.1:8000 --photos path/to/shop_photos

Run the server with a high DEMO_RATE_LIMIT_PER_MINUTE. Never run against production.
"""

from __future__ import annotations

import argparse
import statistics
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx


def one(url: str, photos: list) -> tuple:
    files = [("store_photos", (p.name, p.read_bytes(), "image/jpeg")) for p in photos]
    started = time.perf_counter()
    try:
        status = httpx.post(f"{url}/predict", files=files, data={"latitude": "21.15", "longitude": "79.09"}, timeout=300).status_code
    except httpx.HTTPError as exc:
        status = type(exc).__name__
    return status, time.perf_counter() - started


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--photos", required=True, type=Path)
    parser.add_argument("--levels", default="1,2,4,8")
    parser.add_argument("--per-level", type=int, default=8)
    args = parser.parse_args()
    photos = sorted(p for p in args.photos.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png"))[:3]
    if len(photos) < 3:
        parser.error("Need at least 3 photos.")

    print("concurrent  requests  statuses  median_s  slowest_s  per_minute")
    for level in (int(x) for x in args.levels.split(",")):
        total = max(args.per_level, level)
        started = time.perf_counter()
        with ThreadPoolExecutor(level) as pool:
            results = list(pool.map(lambda _: one(args.url, photos), range(total)))
        elapsed = time.perf_counter() - started
        times = [t for _, t in results]
        statuses = dict(Counter(s for s, _ in results))
        print(f"{level:>10}  {total:>8}  {statuses}  {statistics.median(times):>8.1f}  {max(times):>9.1f}  {total * 60 / elapsed:>10.1f}")


if __name__ == "__main__":
    main()
