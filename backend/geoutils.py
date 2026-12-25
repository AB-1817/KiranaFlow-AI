"""Geo intelligence utilities for KiranaFlow AI backend.

Upgraded from kirana_proto (references/geo_utils.py) with:
- Automatic coordinate-to-city spatial resolution when city_name is omitted
- Strict <= 5s Overpass/OSMnx timeouts (fail fast instead of hanging)
- Pre-warmed disk cache + spatial anchor fallback (backend/.osm_cache/)
- Government Census / spatial city-profile blending
- Real road_width & dist_to_bank extraction for 14-feature kirana_model.pkl
- Explicit geo_source provenance: "live" | "cached" | "fallback"
"""

from __future__ import annotations

import importlib.util
import logging
import math
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from app_config import (
    DEFAULT_MAX_COMPETITION_DENSITY,
    DEFAULT_MAX_DEMAND_POI_COUNT,
    DEFAULT_MAX_HOUSEHOLD_DENSITY,
    DEFAULT_MAX_NODE_DENSITY,
    DEFAULT_MAX_POI_COUNT,
    DEFAULT_MAX_POP_DENSITY,
    DEFAULT_MAX_REVIEWS,
    DEMAND_WEIGHTS,
    LOCATION_TIERS,
)
from osm_cache import read_nearest_osm_cache, read_osm_cache, write_osm_cache
from population_data import PopulationDatasetManager

logger = logging.getLogger("kiranaflow.geoutils")

OSMNX_AVAILABLE = importlib.util.find_spec("osmnx") is not None
ox = None

try:
    import requests as _requests
    REQUESTS_AVAILABLE = True
except Exception:
    _requests = None  # type: ignore[assignment]
    REQUESTS_AVAILABLE = False

_CITY_CENSUS_PROFILE = {
    "mumbai":        {"population_density": 20694.0, "household_density": 7800.0, "income_proxy": 0.95},
    "delhi":         {"population_density": 11320.0, "household_density": 4300.0, "income_proxy": 0.90},
    "bangalore":     {"population_density": 11900.0, "household_density": 4500.0, "income_proxy": 0.90},
    "hyderabad":     {"population_density": 10300.0, "household_density": 3900.0, "income_proxy": 0.86},
    "chennai":       {"population_density":  9400.0, "household_density": 3600.0, "income_proxy": 0.84},
    "kolkata":       {"population_density": 24200.0, "household_density": 6900.0, "income_proxy": 0.82},
    "ahmedabad":     {"population_density": 12400.0, "household_density": 3800.0, "income_proxy": 0.80},
    "pune":          {"population_density":  6031.0, "household_density": 3200.0, "income_proxy": 0.78},
    "surat":         {"population_density": 13900.0, "household_density": 4200.0, "income_proxy": 0.80},
    "jaipur":        {"population_density":  7100.0, "household_density": 3000.0, "income_proxy": 0.75},
    "lucknow":       {"population_density":  8200.0, "household_density": 3200.0, "income_proxy": 0.74},
    "kanpur":        {"population_density": 10300.0, "household_density": 3600.0, "income_proxy": 0.73},
    "indore":        {"population_density":  7600.0, "household_density": 2900.0, "income_proxy": 0.76},
    "nagpur":        {"population_density":  4700.0, "household_density": 2400.0, "income_proxy": 0.66},
    "thane":         {"population_density": 12000.0, "household_density": 3900.0, "income_proxy": 0.83},
    "nashik":        {"population_density":  5700.0, "household_density": 2500.0, "income_proxy": 0.70},
    "bhopal":        {"population_density":  4100.0, "household_density": 2200.0, "income_proxy": 0.68},
    "patna":         {"population_density": 18200.0, "household_density": 5000.0, "income_proxy": 0.67},
    "coimbatore":    {"population_density":  7800.0, "household_density": 2800.0, "income_proxy": 0.77},
    "visakhapatnam": {"population_density":  6200.0, "household_density": 2500.0, "income_proxy": 0.74},
    "madurai":       {"population_density":  9200.0, "household_density": 3000.0, "income_proxy": 0.72},
    "ludhiana":      {"population_density":  6100.0, "household_density": 2300.0, "income_proxy": 0.73},
    "agra":          {"population_density": 10200.0, "household_density": 3300.0, "income_proxy": 0.70},
    "varanasi":      {"population_density": 11100.0, "household_density": 3500.0, "income_proxy": 0.69},
    "ghaziabad":     {"population_density": 14800.0, "household_density": 4200.0, "income_proxy": 0.81},
    "noida":         {"population_density":  7800.0, "household_density": 2900.0, "income_proxy": 0.85},
    "gurgaon":       {"population_density":  6200.0, "household_density": 2400.0, "income_proxy": 0.86},
    "faridabad":     {"population_density":  9800.0, "household_density": 3200.0, "income_proxy": 0.76},
    "village":       {"population_density":   400.0, "household_density":  180.0, "income_proxy": 0.35},
}

_CITY_ALIASES = {
    "new delhi": "delhi",
    "ncr": "delhi",
    "bengaluru": "bangalore",
    "bangaluru": "bangalore",
    "bombay": "mumbai",
    "calcutta": "kolkata",
    "gurugram": "gurgaon",
    "vizag": "visakhapatnam",
    "banaras": "varanasi",
    "navi mumbai": "mumbai",
}

_POP_DATASET_MANAGER = PopulationDatasetManager()

OVERPASS_TIMEOUT_SECONDS = 5


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _set_osmnx_timeouts(seconds: int = OVERPASS_TIMEOUT_SECONDS) -> None:
    """Enforce strict Overpass timeout (<= 5s by default) so live calls fail fast."""
    if ox is None or not hasattr(ox, "settings"):
        return
    capped = int(max(1, min(seconds, 5)))
    try:
        if hasattr(ox.settings, "requests_timeout"):
            ox.settings.requests_timeout = capped
        if hasattr(ox.settings, "timeout"):
            ox.settings.timeout = capped
        if hasattr(ox.settings, "overpass_rate_limit"):
            ox.settings.overpass_rate_limit = False
    except Exception:
        pass


def _has_meaningful_osm_signals(payload: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(payload, dict):
        return False
    numeric_keys = ("node_density", "poi_count", "demand_anchor_count", "competition_density")
    return any(_safe_float(payload.get(key), 0.0) > 0 for key in numeric_keys)


def _populate_osm_fallback_signals(
    osm_geo: Dict[str, Any],
    *,
    population_density: float,
    radius_m: int,
) -> Dict[str, Any]:
    """Fill calibrated proxy OSM signals when live & cached sources are unavailable."""
    if _has_meaningful_osm_signals(osm_geo):
        return osm_geo
    density = max(_safe_float(population_density, 0.0), 200.0)
    scale = max(min(_safe_float(radius_m, 500.0) / 500.0, 3.0), 0.4)
    osm_geo["node_density"] = round(min((density / 18.0) * scale, 950.0), 1)
    osm_geo["poi_count"] = round(min((density / 120.0) * scale, DEFAULT_MAX_POI_COUNT * 0.70), 1)
    osm_geo["demand_anchor_count"] = round(min((density / 260.0) * scale, DEFAULT_MAX_DEMAND_POI_COUNT * 0.55), 1)
    osm_geo["competition_density"] = round(min((density / 1200.0) * scale, 10.0), 2)
    osm_geo["road_width"] = round(min(26.0, max(6.0, 6.0 + (density / 1400.0))), 2)
    osm_geo["dist_to_bank"] = round(max(120.0, min(1800.0, 1800.0 - (density / 15.0))), 1)
    osm_geo["osm_synthetic_fallback"] = True
    return osm_geo


def normalize(value: Any, max_value: Any) -> float:
    n = max(_safe_float(value, 0.0), 0.0)
    m = _safe_float(max_value, 0.0)
    if m <= 0:
        return 0.0
    return min(n / m, 1.0)


def normalize_sqrt(value: Any, max_value: Any) -> float:
    return math.sqrt(normalize(value, max_value))


def get_census_profile(city_name: Optional[str]) -> Dict[str, float]:
    if not city_name:
        return dict(_CITY_CENSUS_PROFILE["village"])
    key = str(city_name).strip().lower()
    key = _CITY_ALIASES.get(key, key)
    return dict(_CITY_CENSUS_PROFILE.get(key, _CITY_CENSUS_PROFILE["village"]))


def get_supported_city_profiles() -> list:
    cities = [name for name in _CITY_CENSUS_PROFILE if name != "village"]
    return sorted(city.title() for city in cities) + ["Village"]


def get_population_density(city_name: Optional[str]) -> float:
    return get_census_profile(city_name).get("population_density", 0.0)


def get_household_density(city_name: Optional[str]) -> float:
    return get_census_profile(city_name).get("household_density", 0.0)


def get_income_proxy(city_name: Optional[str]) -> float:
    return get_census_profile(city_name).get("income_proxy", 0.0)


def configure_population_data_sources(
    *,
    csv_paths: Optional[list[str]] = None,
    excel_paths: Optional[list[str]] = None,
    projection_factors: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Load external Census/CSV/Excel population tables and projection multipliers."""
    loaded_csv = sum(_POP_DATASET_MANAGER.load_csv(p, source_name="csv_census") for p in (csv_paths or []))
    loaded_excel = sum(_POP_DATASET_MANAGER.load_excel(p, source_name="excel_census") for p in (excel_paths or []))
    if projection_factors:
        _POP_DATASET_MANAGER.load_projection_factors(projection_factors)
    return {
        "csv_rows_loaded": loaded_csv,
        "excel_rows_loaded": loaded_excel,
        "dataset_ready": _POP_DATASET_MANAGER.is_ready(),
        "projection_keys": len(_POP_DATASET_MANAGER.projection_factors),
    }


def _radius_area_km2(radius_m: Any) -> float:
    radius = max(_safe_float(radius_m, 500.0), 1.0)
    return math.pi * ((radius / 1000.0) ** 2)


def _extract_population_from_osm_features(features: Any) -> Optional[float]:
    try:
        if features is None or getattr(features, "empty", True) or "population" not in features.columns:
            return None
        vals = []
        for val in features["population"].tolist():
            if val is None:
                continue
            try:
                n = float(str(val).replace(",", "").strip())
                if n > 0:
                    vals.append(n)
            except (TypeError, ValueError):
                continue
        return float(max(vals)) if vals else None
    except Exception:
        return None


def get_population_count_from_osm(lat: Any, lon: Any, radius_m: int = 1000) -> Optional[float]:
    global ox, OSMNX_AVAILABLE
    if OSMNX_AVAILABLE and ox is None:
        try:
            import osmnx as ox_mod
            ox = ox_mod
        except ImportError:
            ox = None
            OSMNX_AVAILABLE = False
    if ox is None:
        return None

    _set_osmnx_timeouts(OVERPASS_TIMEOUT_SECONDS)
    latitude = _safe_float(lat, 0.0)
    longitude = _safe_float(lon, 0.0)
    radius = int(max(_safe_float(radius_m, 1000.0), 100.0))

    cached = read_osm_cache("population", latitude, longitude, radius)
    if cached:
        cached_pop = _safe_float(cached.get("population"), 0.0)
        return cached_pop if cached_pop > 0 else None

    try:
        places = ox.features_from_point(
            (latitude, longitude),
            tags={"place": ["city", "town", "suburb", "village", "neighbourhood"]},
            dist=radius,
        )
        pop = _extract_population_from_osm_features(places)
        write_osm_cache("population", latitude, longitude, radius, {"population": pop or 0.0})
        return pop
    except Exception:
        return None


def get_geo_data(
    lat: Any,
    lon: Any,
    radius_m: int = 500,
    include_graph: bool = False,
) -> Dict[str, Any]:
    """Fetch live OSM signals (with <=5s timeout) around a point. Checks cache first."""
    global ox, OSMNX_AVAILABLE

    latitude = _safe_float(lat, 0.0)
    longitude = _safe_float(lon, 0.0)
    radius = int(max(min(_safe_float(radius_m, 500), 1200), 50))

    cached, anchor_dist = read_nearest_osm_cache("geo", latitude, longitude, radius, max_distance_m=1500.0)
    if _has_meaningful_osm_signals(cached):
        cached = dict(cached)
        cached["osm_cache_hit"] = True
        cached["osm_cache_anchor_distance_m"] = anchor_dist
        return cached

    if OSMNX_AVAILABLE and ox is None:
        try:
            import osmnx as ox_mod
            ox = ox_mod
        except ImportError:
            ox = None
            OSMNX_AVAILABLE = False
            logger.warning("osmnx not installed — geo running in census/cache mode")

    if not OSMNX_AVAILABLE or ox is None:
        return {
            "node_density": 0.0,
            "poi_count": 0.0,
            "demand_anchor_count": 0.0,
            "competition_density": 0.0,
            "road_width": 0.0,
            "dist_to_bank": 0.0,
            "osm_cache_hit": False,
        }

    _set_osmnx_timeouts(OVERPASS_TIMEOUT_SECONDS)

    node_density = poi_count = demand_anchor_count = competition_density = 0.0
    dist_to_bank = 1500.0
    road_width = 0.0

    if include_graph:
        try:
            graph = ox.graph_from_point((latitude, longitude), dist=radius, network_type="walk")
            node_density = float(len(graph.nodes))
        except Exception:
            node_density = 0.0

    try:
        tags = {
            "shop": True,
            "amenity": True,
            "office": True,
            "building": ["apartments", "residential", "commercial", "retail"],
            "public_transport": True,
            "highway": ["primary", "secondary", "tertiary", "residential"],
        }
        pois = ox.features_from_point((latitude, longitude), tags=tags, dist=radius)
        poi_count = float(len(pois))

        anchor_amenities = {"school", "college", "university", "hospital", "clinic", "bank", "atm", "bus_station"}
        competitor_shops = {"convenience", "supermarket", "grocery", "general", "department_store"}

        if pois is not None and not getattr(pois, "empty", True):
            if "amenity" in pois.columns:
                demand_anchor_count += float(pois["amenity"].isin(anchor_amenities).sum())
                bank_rows = pois[pois["amenity"].isin({"bank", "atm"})]
                if not bank_rows.empty and "geometry" in bank_rows.columns:
                    bank_dists = []
                    for geom in bank_rows["geometry"]:
                        try:
                            pt = geom.centroid
                            bank_dists.append(_haversine_m(latitude, longitude, float(pt.y), float(pt.x)))
                        except Exception:
                            continue
                    if bank_dists:
                        dist_to_bank = round(max(15.0, min(bank_dists)), 1)
            if "office" in pois.columns:
                demand_anchor_count += float(pois["office"].notna().sum())
            if "public_transport" in pois.columns:
                demand_anchor_count += float(pois["public_transport"].notna().sum())
            if "building" in pois.columns:
                demand_anchor_count += float(pois["building"].isin(["apartments", "residential", "commercial"]).sum())
            if "shop" in pois.columns:
                competition_density = float(pois["shop"].isin(competitor_shops).sum())
            if "highway" in pois.columns:
                hw = set(str(x).lower() for x in pois["highway"].dropna().tolist())
                if "primary" in hw or "trunk" in hw:
                    road_width = 24.0
                elif "secondary" in hw:
                    road_width = 18.0
                elif "tertiary" in hw:
                    road_width = 14.0
                elif "residential" in hw:
                    road_width = 8.0
    except Exception:
        pass

    if not include_graph and node_density <= 0:
        node_density = max((poi_count * 4.0) + (demand_anchor_count * 6.0), 0.0)
    if road_width <= 0 and node_density > 0:
        road_width = round(min(26.0, max(6.0, 6.0 + (node_density / 50.0))), 2)

    result = {
        "node_density": max(node_density, 0.0),
        "poi_count": max(poi_count, 0.0),
        "demand_anchor_count": max(demand_anchor_count, 0.0),
        "competition_density": max(competition_density, 0.0),
        "road_width": max(road_width, 0.0),
        "dist_to_bank": dist_to_bank,
        "osm_cache_hit": False,
    }
    if _has_meaningful_osm_signals(result):
        write_osm_cache("geo", latitude, longitude, radius, result)
    return result


def get_google_place_signals(
    lat: Any,
    lon: Any,
    api_key: Optional[str] = None,
    radius_m: int = 500,
) -> Dict[str, float]:
    """Fetch Google Maps quality signals. Returns zeros when no API key is provided."""
    if not api_key or not REQUESTS_AVAILABLE or _requests is None:
        return {"avg_rating": 0.0, "reviews_count": 0.0, "brand_presence": 0.0}

    latitude = _safe_float(lat, 0.0)
    longitude = _safe_float(lon, 0.0)
    radius = max(int(_safe_float(radius_m, 500)), 1)

    url = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
    params = {
        "location": f"{latitude},{longitude}",
        "radius": radius,
        "type": "grocery_or_supermarket",
        "key": api_key,
    }
    try:
        resp = _requests.get(url, params=params, timeout=5)
        resp.raise_for_status()
        places = resp.json().get("results", [])
    except Exception:
        return {"avg_rating": 0.0, "reviews_count": 0.0, "brand_presence": 0.0}

    if not places:
        return {"avg_rating": 0.0, "reviews_count": 0.0, "brand_presence": 0.0}

    total_rating = total_reviews = branded = rating_count = 0.0
    brand_kw = ("mart", "supermarket", "store", "retail", "express", "bazaar", "reliance", "dmart", "more", "big")

    for p in places:
        if not isinstance(p, dict):
            continue
        r = p.get("rating")
        if r is not None:
            total_rating += _safe_float(r)
            rating_count += 1
        total_reviews += max(_safe_float(p.get("user_ratings_total")), 0.0)
        if any(kw in str(p.get("name", "")).lower() for kw in brand_kw):
            branded += 1

    return {
        "avg_rating": total_rating / rating_count if rating_count else 0.0,
        "reviews_count": max(total_reviews, 0.0),
        "brand_presence": min(branded / len(places), 1.0) if places else 0.0,
    }


def compute_demand_score(
    node_density: Any,
    poi_count: Any,
    population_density: Any,
    competition_density: Any = 0.0,
    demand_anchor_count: Any = 0.0,
    avg_rating: Any = 0.0,
    reviews_count: Any = 0.0,
    brand_presence: Any = 0.0,
    household_density: Any = 0.0,
    income_proxy: Any = 0.0,
    max_node_density: float = DEFAULT_MAX_NODE_DENSITY,
    max_poi_count: float = DEFAULT_MAX_POI_COUNT,
    max_demand_poi_count: float = DEFAULT_MAX_DEMAND_POI_COUNT,
    max_competition_density: float = DEFAULT_MAX_COMPETITION_DENSITY,
    max_population_density: float = DEFAULT_MAX_POP_DENSITY,
    max_household_density: float = DEFAULT_MAX_HOUSEHOLD_DENSITY,
    max_reviews_count: float = DEFAULT_MAX_REVIEWS,
) -> float:
    """Compute weighted normalized demand score in [0, 1]."""
    score = (
        DEMAND_WEIGHTS["road_network"]         * normalize_sqrt(node_density, max_node_density)
        + DEMAND_WEIGHTS["commercial_activity"]  * normalize_sqrt(poi_count, max_poi_count)
        + DEMAND_WEIGHTS["demand_anchor"]        * normalize_sqrt(demand_anchor_count, max_demand_poi_count)
        + DEMAND_WEIGHTS["population"]           * normalize_sqrt(population_density, max_population_density)
        + DEMAND_WEIGHTS["household"]            * normalize_sqrt(household_density, max_household_density)
        + DEMAND_WEIGHTS["income"]               * normalize(income_proxy, 1.0)
        + DEMAND_WEIGHTS["rating"]               * normalize(avg_rating, 5.0)
        + DEMAND_WEIGHTS["reviews"]              * normalize(reviews_count, max_reviews_count)
        + DEMAND_WEIGHTS["brand"]                * normalize(brand_presence, 1.0)
        + DEMAND_WEIGHTS["competition_penalty"]  * normalize(competition_density, max_competition_density)
    )
    return min(max(score, 0.0), 1.0)


def get_location_tier(demand_score: Any) -> Tuple[str, float]:
    """Map demand score to (tier_label, geo_multiplier)."""
    score = min(max(_safe_float(demand_score, 0.0), 0.0), 1.0)
    for threshold, tier, multiplier in LOCATION_TIERS:
        if score >= threshold:
            return tier, multiplier
    return "low", 0.90


def _estimate_density_from_population(population: float, admin_level: str, fallback_density: float) -> float:
    pop = max(_safe_float(population, 0.0), 0.0)
    if pop <= 0:
        return max(fallback_density, 0.0)
    level = str(admin_level or "").lower()
    if level in {"town", "village"}:
        assumed_area = 4.0 if pop < 25000 else 12.0
        return min(max(pop / assumed_area, 150.0), 35000.0)
    if level == "sub-district":
        assumed_area = 90.0 if pop < 400000 else 180.0
        return min(max(pop / assumed_area, fallback_density * 0.65), 25000.0)
    if level in {"district", "city"}:
        assumed_area = 350.0 if pop < 3500000 else 650.0
        return min(max(pop / assumed_area, fallback_density * 0.65), 25000.0)
    return min(max(fallback_density, 0.0), 30000.0)


def _blend_density_candidates(
    *,
    city_profile_density: float,
    government_density: Optional[float],
    osm_density: Optional[float],
) -> tuple[float, str, Dict[str, float]]:
    profile = max(_safe_float(city_profile_density, 0.0), 0.0)
    components: Dict[str, float] = {"city_profile_density": profile}
    gov = _safe_float(government_density, 0.0) if government_density is not None else 0.0
    osm = _safe_float(osm_density, 0.0) if osm_density is not None else 0.0
    if gov > 0:
        components["government_density_estimate"] = gov
    if osm > 0:
        components["osm_density_estimate"] = osm

    if gov > 0 and osm > 0:
        return (gov + osm) / 2.0, "average_government_census_and_osm", components
    if gov > 0:
        return (0.75 * gov) + (0.25 * profile), "government_census_weighted_with_city_profile", components
    if osm > 0:
        return (0.65 * osm) + (0.35 * profile), "osm_weighted_with_city_profile", components
    return profile, "city_profile_fallback", components


def _data_confidence(
    *,
    dataset_population: Optional[dict[str, Any]],
    use_live_osm: bool,
    osm_geo: dict[str, Any],
    osm_population: Optional[float],
    google_signals: dict[str, float],
) -> tuple[str, float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    if dataset_population:
        admin_level = str(dataset_population.get("admin_level", ""))
        score += 0.35
        reasons.append(f"government_census_match:{admin_level or 'admin'}")
        if admin_level in {"town", "village", "city"}:
            score += 0.12
    if use_live_osm and not osm_geo.get("osm_synthetic_fallback") and (
        osm_geo.get("node_density", 0) or osm_geo.get("poi_count", 0)
    ):
        score += 0.25 if not osm_geo.get("osm_cache_hit") else 0.20
        reasons.append("cached_osm_activity_signals" if osm_geo.get("osm_cache_hit") else "live_osm_activity_signals")
    if osm_population:
        score += 0.10
        reasons.append("osm_population_tag")
    if google_signals.get("avg_rating", 0) or google_signals.get("reviews_count", 0):
        score += 0.10
        reasons.append("google_quality_signals")
    if not reasons:
        reasons.append("city_profile_fallback_only")
    score = min(score, 1.0)
    if score >= 0.70:
        return "high", score, reasons
    if score >= 0.32:
        return "medium", score, reasons
    return "low", score, reasons


def build_geo_feature_bundle(
    lat: Any,
    lon: Any,
    city_name: Optional[str] = None,
    google_api_key: Optional[str] = None,
    radius_m: int = 500,
    population_density_override: Optional[float] = None,
    population_count_override: Optional[float] = None,
    use_live_osm: bool = True,
    fast_live_mode: bool = True,
    address_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Build complete geo payload with coordinate-to-city lookup, cache/live/fallback provenance."""
    lat_f = _safe_float(lat, 0.0)
    lon_f = _safe_float(lon, 0.0)

    resolved_city = _POP_DATASET_MANAGER.resolve_city_name(
        lat_f, lon_f, city_name=city_name, address_text=address_text
    )
    effective_city = resolved_city or city_name

    # ── 1. Cache-first then live OSM lookup ───────────────────────────────────
    if use_live_osm:
        live_radius = int(min(radius_m, 700) if fast_live_mode else min(radius_m, 1000))
        cached_geo, anchor_dist = read_nearest_osm_cache("geo", lat_f, lon_f, live_radius, max_distance_m=1500.0)
        if fast_live_mode and _has_meaningful_osm_signals(cached_geo):
            osm_geo = dict(cached_geo)
            osm_geo["osm_cache_hit"] = True
            osm_geo["osm_cache_anchor_distance_m"] = anchor_dist
        else:
            osm_geo = get_geo_data(lat=lat_f, lon=lon_f, radius_m=live_radius, include_graph=False)
            if not _has_meaningful_osm_signals(osm_geo):
                osm_geo["osm_live_skipped"] = True
    else:
        osm_geo = {"node_density": 0.0, "poi_count": 0.0, "demand_anchor_count": 0.0, "competition_density": 0.0}

    osm_cache_hit = bool(osm_geo.get("osm_cache_hit", False))
    osm_live_skipped = bool(osm_geo.get("osm_live_skipped", False))

    # ── 2. Census profile + built-in/external spatial dataset blending ────────
    census_profile = get_census_profile(effective_city)
    area_km2 = _radius_area_km2(radius_m)
    population_source = "census_proxy_city_profile"

    dataset_population = _POP_DATASET_MANAGER.query_population(
        lat=lat_f,
        lon=lon_f,
        city_name=effective_city,
        address_text=address_text,
    )
    if dataset_population is not None:
        government_population_count = _safe_float(dataset_population.get("population_count"), 0.0)
        population_source = str(dataset_population.get("population_source", "external_dataset"))
        if _safe_float(dataset_population.get("population_density"), 0.0) > 0:
            census_profile["population_density"] = _safe_float(dataset_population["population_density"])
        if _safe_float(dataset_population.get("household_density"), 0.0) > 0:
            census_profile["household_density"] = _safe_float(dataset_population["household_density"])
        if _safe_float(dataset_population.get("income_proxy"), 0.0) > 0:
            census_profile["income_proxy"] = _safe_float(dataset_population["income_proxy"])
        literacy = _safe_float(dataset_population.get("literacy_population"), 0.0)
        workers = _safe_float(dataset_population.get("worker_population"), 0.0)
        if government_population_count > 0 and (literacy > 0 or workers > 0):
            literacy_ratio = literacy / government_population_count if literacy > 0 else 0.0
            worker_ratio = workers / government_population_count if workers > 0 else 0.0
            census_profile["income_proxy"] = min(
                max((0.60 * census_profile.get("income_proxy", 0.0)) + (0.25 * literacy_ratio) + (0.15 * worker_ratio), 0.0),
                1.0,
            )
    else:
        government_population_count = 0.0

    osm_population = None
    if use_live_osm and not fast_live_mode and dataset_population is None:
        osm_population = get_population_count_from_osm(lat=lat_f, lon=lon_f, radius_m=max(radius_m, 1000))

    if population_count_override is not None and _safe_float(population_count_override, 0.0) > 0:
        population_count = _safe_float(population_count_override, 0.0)
        population_source = "manual_latest_override"
        population_density = population_count / max(area_km2, 1e-6)
        blend_method = "manual_population_count_override"
        density_components = {"manual_population_density": population_density}
    else:
        government_density = (
            _safe_float(dataset_population.get("population_density"), 0.0)
            if dataset_population and _safe_float(dataset_population.get("population_density"), 0.0) > 0
            else (
                _estimate_density_from_population(
                    government_population_count,
                    str(dataset_population.get("admin_level", "")) if dataset_population else "",
                    _safe_float(census_profile.get("population_density"), 0.0),
                )
                if government_population_count > 0
                else None
            )
        )
        osm_density = (
            _estimate_density_from_population(
                _safe_float(osm_population, 0.0),
                "town",
                _safe_float(census_profile.get("population_density"), 0.0),
            )
            if osm_population is not None and _safe_float(osm_population, 0.0) > 0
            else None
        )
        population_density, blend_method, density_components = _blend_density_candidates(
            city_profile_density=_safe_float(census_profile.get("population_density"), 0.0),
            government_density=government_density,
            osm_density=osm_density,
        )
        population_count = max(population_density * area_km2, 0.0)

    if population_density_override is not None and _safe_float(population_density_override, 0.0) > 0:
        population_density = _safe_float(population_density_override, 0.0)
        population_count = max(population_density * area_km2, 0.0)
        population_source = "manual_density_override"
        blend_method = "manual_density_override"
        density_components = {"manual_density": population_density}

    # ── 3. Synthetic OSM fallback when live & cached unavailable ──────────────
    osm_geo = _populate_osm_fallback_signals(
        osm_geo,
        population_density=population_density,
        radius_m=int(_safe_float(radius_m, 500.0)),
    )

    if not use_live_osm:
        osm_mode_used = "disabled"
        geo_source = "fallback"
    elif osm_geo.get("osm_synthetic_fallback") or osm_live_skipped:
        osm_mode_used = "fallback"
        geo_source = "fallback"
    elif osm_cache_hit:
        osm_mode_used = "cache"
        geo_source = "cached"
    else:
        osm_mode_used = "fresh"
        geo_source = "live"

    google_signals = get_google_place_signals(lat=lat_f, lon=lon_f, api_key=google_api_key, radius_m=radius_m)

    demand_score = compute_demand_score(
        node_density=osm_geo.get("node_density", 0.0),
        poi_count=osm_geo.get("poi_count", 0.0),
        population_density=population_density,
        competition_density=osm_geo.get("competition_density", 0.0),
        demand_anchor_count=osm_geo.get("demand_anchor_count", 0.0),
        avg_rating=google_signals.get("avg_rating", 0.0),
        reviews_count=google_signals.get("reviews_count", 0.0),
        brand_presence=google_signals.get("brand_presence", 0.0),
        household_density=census_profile.get("household_density", 0.0),
        income_proxy=census_profile.get("income_proxy", 0.0),
    )
    location_tier, location_multiplier = get_location_tier(demand_score)

    signal_scores = {
        "road_network_score":        normalize_sqrt(osm_geo.get("node_density", 0.0), DEFAULT_MAX_NODE_DENSITY),
        "commercial_activity_score": normalize_sqrt(osm_geo.get("poi_count", 0.0), DEFAULT_MAX_POI_COUNT),
        "demand_anchor_score":       normalize_sqrt(osm_geo.get("demand_anchor_count", 0.0), DEFAULT_MAX_DEMAND_POI_COUNT),
        "population_score":          normalize_sqrt(population_density, DEFAULT_MAX_POP_DENSITY),
        "household_score":           normalize_sqrt(census_profile.get("household_density", 0.0), DEFAULT_MAX_HOUSEHOLD_DENSITY),
        "income_score":              normalize(census_profile.get("income_proxy", 0.0), 1.0),
        "competition_penalty_score": normalize(osm_geo.get("competition_density", 0.0), DEFAULT_MAX_COMPETITION_DENSITY),
    }

    confidence_label, confidence_score, confidence_reasons = _data_confidence(
        dataset_population=dataset_population,
        use_live_osm=use_live_osm,
        osm_geo=osm_geo,
        osm_population=osm_population,
        google_signals=google_signals,
    )

    area_type = (
        "metro" if population_density >= 9000
        else ("urban" if population_density >= 4000 else ("suburban" if population_density >= 1000 else "rural"))
    )

    return {
        "lat": lat_f,
        "lon": lon_f,
        "city_name": effective_city,
        "analysis_radius_m": _safe_float(radius_m, 500.0),
        "analysis_area_km2": area_km2,
        "area_type": area_type,
        # OSM signals
        "node_density":        _safe_float(osm_geo.get("node_density"), 0.0),
        "poi_count":           _safe_float(osm_geo.get("poi_count"), 0.0),
        "demand_anchor_count": _safe_float(osm_geo.get("demand_anchor_count"), 0.0),
        "competition_density": _safe_float(osm_geo.get("competition_density"), 0.0),
        "road_width":          _safe_float(osm_geo.get("road_width"), 12.0),
        "dist_to_bank":        _safe_float(osm_geo.get("dist_to_bank"), 800.0),
        "osm_cache_hit":       osm_cache_hit,
        "osm_mode_used":       osm_mode_used,
        "geo_source":          geo_source,
        # Population / census
        "population_density":  population_density,
        "population_count":    population_count,
        "population_source":   population_source,
        "population_blend_method": blend_method,
        "government_census_matched": bool(dataset_population),
        "government_census_match_level": str(dataset_population.get("admin_level", "none")) if dataset_population else "none",
        "household_density":   _safe_float(census_profile.get("household_density"), 0.0),
        "income_proxy":        _safe_float(census_profile.get("income_proxy"), 0.0),
        # Google
        "avg_rating":          _safe_float(google_signals.get("avg_rating"), 0.0),
        "reviews_count":       _safe_float(google_signals.get("reviews_count"), 0.0),
        "brand_presence":      _safe_float(google_signals.get("brand_presence"), 0.0),
        # Demand + tier
        "demand_score":         demand_score,
        "location_tier":        location_tier,
        "location_multiplier":  location_multiplier,
        "geo_multiplier":       location_multiplier,
        # Explainability
        "data_confidence":        confidence_label,
        "data_confidence_score":  confidence_score,
        "data_confidence_reasons": confidence_reasons,
        "signal_scores":          signal_scores,
        "census_profile":         census_profile,
        "google_signals":         google_signals,
        "osm_signals":            osm_geo,
    }


class _GeoIntelligence:
    def get_location_score(self, lat: float, lon: float) -> Dict[str, Any]:
        bundle = build_geo_feature_bundle(lat=lat, lon=lon, use_live_osm=True, fast_live_mode=True)
        return {
            "location_score": bundle.get("demand_score", 0.5),
            "area_type": bundle.get("area_type", "urban"),
            "location_tier": bundle.get("location_tier", "medium"),
            "location_multiplier": bundle.get("location_multiplier", 1.0),
            "geo_source": bundle.get("geo_source", "fallback"),
        }


geo_intelligence = _GeoIntelligence()
