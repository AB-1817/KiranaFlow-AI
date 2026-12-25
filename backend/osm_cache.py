"""Local disk cache for OSM/geo lookups with spatial anchor fallback.

Stores JSON blobs under backend/.osm_cache/ to avoid redundant Overpass calls.
Supports exact coordinate hits and optional nearest-anchor lookup (<=1.5km) for
pre-warmed Indian metro hubs.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

_CACHE_DIR = Path(__file__).resolve().parent / ".osm_cache"
# Committed, pre-warmed entries shipped with the app (OpenStreetMap data, ODbL).
_SEED_DIR = Path(__file__).resolve().parent / "geo_seed"


def _key(kind: str, lat: float, lon: float, radius_m: int) -> str:
    return f"{kind}_{lat:.5f}_{lon:.5f}_{int(radius_m)}.json"


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def read_osm_cache(kind: str, lat: float, lon: float, radius_m: int) -> Dict[str, Any]:
    """Return exact cached payload or empty dict on miss / error."""
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        name = _key(kind, float(lat), float(lon), int(radius_m))
        path = _CACHE_DIR / name
        if not path.exists():
            path = _SEED_DIR / name
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def read_nearest_osm_cache(
    kind: str,
    lat: float,
    lon: float,
    radius_m: int,
    max_distance_m: float = 1500.0,
) -> Tuple[Dict[str, Any], Optional[float]]:
    """Return exact match or nearest pre-warmed cache entry within max_distance_m."""
    exact = read_osm_cache(kind, lat, lon, radius_m)
    if exact:
        return exact, 0.0

    try:
        best_payload: Dict[str, Any] = {}
        best_dist = float(max_distance_m)
        prefix = f"{kind}_"
        for p in [*_CACHE_DIR.glob(f"{prefix}*.json"), *_SEED_DIR.glob(f"{prefix}*.json")]:
            parts = p.stem.split("_")
            if len(parts) != 4:
                continue
            try:
                c_lat = float(parts[1])
                c_lon = float(parts[2])
            except ValueError:
                continue
            dist = _haversine_m(float(lat), float(lon), c_lat, c_lon)
            if dist <= best_dist:
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(data, dict) and any(
                    float(data.get(k, 0) or 0) > 0
                    for k in ("node_density", "poi_count", "demand_anchor_count", "competition_density")
                ):
                    best_dist = dist
                    best_payload = data
        if best_payload:
            return best_payload, round(best_dist, 1)
    except Exception:
        pass
    return {}, None


def write_osm_cache(kind: str, lat: float, lon: float, radius_m: int, payload: Dict[str, Any]) -> None:
    """Persist payload to disk atomically enough for cache use."""
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _CACHE_DIR / _key(kind, float(lat), float(lon), int(radius_m))
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:
        return
