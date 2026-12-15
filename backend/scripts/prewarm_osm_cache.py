"""Pre-warm backend/.osm_cache/ for major Indian metro retail hubs.

Also imports the existing Nagpur Overpass snapshot from backend/cache/ into
backend/.osm_cache/ so offline/local runs hit cached real OSM data cleanly.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from geoutils import _haversine_m, get_geo_data  # noqa: E402
from osm_cache import write_osm_cache  # noqa: E402

METRO_ANCHORS = [
    ("pune", 18.5204, 73.8567),
    ("mumbai", 19.0760, 72.8777),
    ("delhi", 28.6139, 77.2090),
    ("bangalore", 12.9716, 77.5946),
    ("hyderabad", 17.3850, 78.4867),
    ("chennai", 13.0827, 80.2707),
    ("kolkata", 22.5726, 88.3639),
    ("nagpur", 21.1458, 79.0882),
]


def import_nagpur_overpass_dump() -> bool:
    """Convert backend/cache/c1db372cee058927ed4767fa17aa1ed75d113dec.json into .osm_cache."""
    raw_file = BACKEND_DIR / "cache" / "c1db372cee058927ed4767fa17aa1ed75d113dec.json"
    if not raw_file.exists():
        return False

    data = json.loads(raw_file.read_text(encoding="utf-8"))
    els = data.get("elements", [])
    lat0, lon0 = 21.1458, 79.0882

    poi_count = 0
    demand_anchor_count = 0
    competition_density = 0
    bank_dists = []
    anchor_amenities = {"school", "college", "university", "hospital", "clinic", "bank", "atm", "bus_station"}
    competitor_shops = {"convenience", "supermarket", "grocery", "general", "department_store"}

    for el in els:
        tags = el.get("tags") or {}
        if not tags:
            continue
        poi_count += 1
        am = tags.get("amenity")
        sh = tags.get("shop")
        bld = tags.get("building")
        if am in anchor_amenities or "office" in tags or "public_transport" in tags or bld in ("apartments", "residential", "commercial"):
            demand_anchor_count += 1
        if sh in competitor_shops:
            competition_density += 1
        if am in ("bank", "atm") and "lat" in el and "lon" in el:
            bank_dists.append(_haversine_m(lat0, lon0, float(el["lat"]), float(el["lon"])))

    node_density = min(950.0, float((poi_count * 4.0) + (demand_anchor_count * 6.0)))
    payload = {
        "node_density": node_density,
        "poi_count": float(poi_count),
        "demand_anchor_count": float(demand_anchor_count),
        "competition_density": float(competition_density),
        "road_width": 18.0,
        "dist_to_bank": round(min(bank_dists), 1) if bank_dists else 420.0,
        "osm_cache_hit": True,
        "source": "imported_overpass_nagpur_snapshot",
    }
    write_osm_cache("geo", lat0, lon0, 500, payload)
    return True


def prewarm_live_metros() -> None:
    import_nagpur_overpass_dump()
    for city, lat, lon in METRO_ANCHORS:
        res = get_geo_data(lat, lon, radius_m=500, include_graph=False)
        print(f"{city:12s}: nodes={res.get('node_density')} pois={res.get('poi_count')} cache_hit={res.get('osm_cache_hit')}")


if __name__ == "__main__":
    prewarm_live_metros()
