"""Geo intelligence utilities for KiranaFlow AI.

This module provides location-driven demand signals used in underwriting:
- Node density (foot traffic proxy) from OSMnx graph nodes
- POI count (activity proxy) and competition density from nearby OSM entities
- Census-like city profile proxies (population, household density, income proxy)
- Optional Google quality signals (ratings, reviews, brand presence)
- Demand score and location tier mapping
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple
import math
from pathlib import Path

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
from osm_cache import read_osm_cache, write_osm_cache
from population_data import PopulationDatasetManager

try:
    import osmnx as ox
except Exception:  # pragma: no cover - optional dependency in some envs
    ox = None  # type: ignore[assignment]

try:
    import requests
except Exception:  # pragma: no cover - optional dependency in some envs
    requests = None  # type: ignore[assignment]


_CITY_CENSUS_PROFILE = {
    "mumbai": {
        "population_density": 20694.0,
        "household_density": 7800.0,
        "income_proxy": 0.95,
    },
    "delhi": {
        "population_density": 11320.0,
        "household_density": 4300.0,
        "income_proxy": 0.90,
    },
    "bangalore": {
        "population_density": 11900.0,
        "household_density": 4500.0,
        "income_proxy": 0.90,
    },
    "hyderabad": {
        "population_density": 10300.0,
        "household_density": 3900.0,
        "income_proxy": 0.86,
    },
    "chennai": {
        "population_density": 9400.0,
        "household_density": 3600.0,
        "income_proxy": 0.84,
    },
    "kolkata": {
        "population_density": 24200.0,
        "household_density": 6900.0,
        "income_proxy": 0.82,
    },
    "ahmedabad": {
        "population_density": 12400.0,
        "household_density": 3800.0,
        "income_proxy": 0.80,
    },
    "pune": {
        "population_density": 6031.0,
        "household_density": 3200.0,
        "income_proxy": 0.78,
    },
    "surat": {
        "population_density": 13900.0,
        "household_density": 4200.0,
        "income_proxy": 0.80,
    },
    "jaipur": {
        "population_density": 7100.0,
        "household_density": 3000.0,
        "income_proxy": 0.75,
    },
    "lucknow": {
        "population_density": 8200.0,
        "household_density": 3200.0,
        "income_proxy": 0.74,
    },
    "kanpur": {
        "population_density": 10300.0,
        "household_density": 3600.0,
        "income_proxy": 0.73,
    },
    "indore": {
        "population_density": 7600.0,
        "household_density": 2900.0,
        "income_proxy": 0.76,
    },
    "nagpur": {
        "population_density": 4700.0,
        "household_density": 2400.0,
        "income_proxy": 0.66,
    },
    "thane": {
        "population_density": 12000.0,
        "household_density": 3900.0,
        "income_proxy": 0.83,
    },
    "nashik": {
        "population_density": 5700.0,
        "household_density": 2500.0,
        "income_proxy": 0.70,
    },
    "bhopal": {
        "population_density": 4100.0,
        "household_density": 2200.0,
        "income_proxy": 0.68,
    },
    "patna": {
        "population_density": 18200.0,
        "household_density": 5000.0,
        "income_proxy": 0.67,
    },
    "coimbatore": {
        "population_density": 7800.0,
        "household_density": 2800.0,
        "income_proxy": 0.77,
    },
    "visakhapatnam": {
        "population_density": 6200.0,
        "household_density": 2500.0,
        "income_proxy": 0.74,
    },
    "madurai": {
        "population_density": 9200.0,
        "household_density": 3000.0,
        "income_proxy": 0.72,
    },
    "ludhiana": {
        "population_density": 6100.0,
        "household_density": 2300.0,
        "income_proxy": 0.73,
    },
    "agra": {
        "population_density": 10200.0,
        "household_density": 3300.0,
        "income_proxy": 0.70,
    },
    "varanasi": {
        "population_density": 11100.0,
        "household_density": 3500.0,
        "income_proxy": 0.69,
    },
    "ghaziabad": {
        "population_density": 14800.0,
        "household_density": 4200.0,
        "income_proxy": 0.81,
    },
    "noida": {
        "population_density": 7800.0,
        "household_density": 2900.0,
        "income_proxy": 0.85,
    },
    "gurgaon": {
        "population_density": 6200.0,
        "household_density": 2400.0,
        "income_proxy": 0.86,
    },
    "faridabad": {
        "population_density": 9800.0,
        "household_density": 3200.0,
        "income_proxy": 0.76,
    },
    "village": {
        "population_density": 400.0,
        "household_density": 180.0,
        "income_proxy": 0.35,
    },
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


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Convert a value to float safely, returning default on failure."""
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _set_osmnx_timeouts(seconds: int = 12) -> None:
    """Best-effort timeout cap so live Overpass calls fail fast."""
    if ox is None or not hasattr(ox, "settings"):
        return
    try:
        if hasattr(ox.settings, "requests_timeout"):
            ox.settings.requests_timeout = int(max(seconds, 5))
        if hasattr(ox.settings, "timeout"):
            ox.settings.timeout = int(max(seconds, 5))
        if hasattr(ox.settings, "overpass_rate_limit"):
            # Avoid long blocking waits under rate limiting; fail fast instead.
            ox.settings.overpass_rate_limit = False
    except Exception:
        return


def _has_meaningful_osm_signals(payload: Optional[Dict[str, Any]]) -> bool:
    """Return True when cached/live OSM payload has usable non-zero signal."""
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
    """Fill lightweight proxy OSM signals when live source returns empty."""
    if _has_meaningful_osm_signals(osm_geo):
        return osm_geo
    density = max(_safe_float(population_density, 0.0), 200.0)
    radius_scale = max(min(_safe_float(radius_m, 500.0) / 500.0, 3.0), 0.4)
    osm_geo["node_density"] = min((density / 20.0) * radius_scale, DEFAULT_MAX_NODE_DENSITY * 0.70)
    osm_geo["poi_count"] = min((density / 150.0) * radius_scale, DEFAULT_MAX_POI_COUNT * 0.70)
    osm_geo["demand_anchor_count"] = min((density / 300.0) * radius_scale, DEFAULT_MAX_DEMAND_POI_COUNT * 0.55)
    osm_geo["competition_density"] = min((density / 850.0) * radius_scale, DEFAULT_MAX_COMPETITION_DENSITY * 0.45)
    osm_geo["osm_synthetic_fallback"] = True
    return osm_geo


def normalize(value: Any, max_value: Any) -> float:
    """Normalize numeric value to a 0..1 range with safe guards.

    Args:
        value: Input value to normalize.
        max_value: Maximum reference value used for scaling.

    Returns:
        Normalized float in the range [0.0, 1.0].
    """
    numeric_value = max(_safe_float(value, 0.0), 0.0)
    numeric_max = _safe_float(max_value, 0.0)
    if numeric_max <= 0:
        return 0.0
    return min(numeric_value / numeric_max, 1.0)


def normalize_sqrt(value: Any, max_value: Any) -> float:
    """Normalize with a square-root curve so real mid-density areas score fairly."""
    return math.sqrt(normalize(value, max_value))


def get_census_profile(city_name: Optional[str]) -> Dict[str, float]:
    """Return census-style proxy profile for a city.

    Args:
        city_name: City key (e.g., Mumbai, Pune, Nagpur, Village).

    Returns:
        Dict with:
        - population_density
        - household_density
        - income_proxy (0..1)
    """
    if not city_name:
        return dict(_CITY_CENSUS_PROFILE["village"])
    key = str(city_name).strip().lower()
    key = _CITY_ALIASES.get(key, key)
    return dict(_CITY_CENSUS_PROFILE.get(key, _CITY_CENSUS_PROFILE["village"]))


def get_supported_city_profiles() -> list[str]:
    """Return display-ready list of known city profiles."""
    cities = [name for name in _CITY_CENSUS_PROFILE if name != "village"]
    return sorted(city.title() for city in cities) + ["Village"]


def get_population_density(city_name: Optional[str]) -> float:
    """Backward-compatible helper for population density proxy."""
    return get_census_profile(city_name).get("population_density", 0.0)


def get_household_density(city_name: Optional[str]) -> float:
    """Return household density proxy from city profile."""
    return get_census_profile(city_name).get("household_density", 0.0)


def get_income_proxy(city_name: Optional[str]) -> float:
    """Return income proxy (urban vs rural signal) from city profile."""
    return get_census_profile(city_name).get("income_proxy", 0.0)


def configure_population_data_sources(
    *,
    csv_paths: Optional[list[str]] = None,
    excel_paths: Optional[list[str]] = None,
    projection_factors: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Load external population datasets (Census/CSV/SHRUG/projections).

    Args:
        csv_paths: CSV file paths (e.g. cleaned Kaggle/Census extracts).
        excel_paths: Excel table paths (official Census tables).
        projection_factors: Key->factor map for latest approximation
            (e.g., {"nagpur": 1.18}).

    Returns:
        Summary dict with loaded row counts.
    """
    loaded_csv = 0
    loaded_excel = 0
    for p in csv_paths or []:
        loaded_csv += _POP_DATASET_MANAGER.load_csv(p, source_name="csv_census")
    for p in excel_paths or []:
        loaded_excel += _POP_DATASET_MANAGER.load_excel(p, source_name="excel_census")
    if projection_factors:
        _POP_DATASET_MANAGER.load_projection_factors(projection_factors)
    return {
        "csv_rows_loaded": loaded_csv,
        "excel_rows_loaded": loaded_excel,
        "dataset_ready": _POP_DATASET_MANAGER.is_ready(),
        "projection_keys": len(_POP_DATASET_MANAGER.projection_factors),
    }


def configure_population_data_from_kagglehub(
    dataset_name: str = "danofer/india-census",
    projection_factors: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Download and load population data from KaggleHub dataset.

    Example:
        configure_population_data_from_kagglehub("danofer/india-census")
    """
    try:
        import kagglehub  # type: ignore
    except Exception:
        return {
            "dataset_ready": _POP_DATASET_MANAGER.is_ready(),
            "error": "kagglehub_not_installed",
            "hint": "pip install kagglehub",
        }

    try:
        dataset_path = kagglehub.dataset_download(dataset_name)
    except Exception as exc:
        return {
            "dataset_ready": _POP_DATASET_MANAGER.is_ready(),
            "error": "kagglehub_download_failed",
            "detail": str(exc),
        }

    root = Path(dataset_path)
    csv_paths = [str(p) for p in root.rglob("*.csv")]
    excel_paths = [str(p) for p in root.rglob("*.xlsx")] + [str(p) for p in root.rglob("*.xls")]

    result = configure_population_data_sources(
        csv_paths=csv_paths,
        excel_paths=excel_paths,
        projection_factors=projection_factors,
    )
    result["dataset_name"] = dataset_name
    result["dataset_path"] = str(root)
    result["csv_files_found"] = len(csv_paths)
    result["excel_files_found"] = len(excel_paths)
    return result


def _radius_area_km2(radius_m: Any) -> float:
    """Compute circular area in sq. km from radius meters."""
    radius = max(_safe_float(radius_m, 500.0), 1.0)
    return math.pi * ((radius / 1000.0) ** 2)


def _extract_population_from_osm_features(features: Any) -> Optional[float]:
    """Extract a usable population value from OSM features dataframe-like object."""
    try:
        if features is None or getattr(features, "empty", True):
            return None
        if "population" not in features.columns:
            return None
        vals = []
        for val in features["population"].tolist():
            if val is None:
                continue
            try:
                # OSM can store values like "12000" or "12,000"
                n = float(str(val).replace(",", "").strip())
                if n > 0:
                    vals.append(n)
            except (TypeError, ValueError):
                continue
        if not vals:
            return None
        # Conservative choice: nearest area often stores settlement population.
        return float(max(vals))
    except Exception:
        return None


def get_population_count_from_osm(lat: Any, lon: Any, radius_m: int = 1000) -> Optional[float]:
    """Try to get location-nearby population count from OSM place tags.

    Returns:
        Population count if available, else None.
    """
    if ox is None:
        return None
    _set_osmnx_timeouts(12)

    latitude = _safe_float(lat, 0.0)
    longitude = _safe_float(lon, 0.0)
    radius = int(max(_safe_float(radius_m, 1000.0), 100.0))
    cached = read_osm_cache("population", latitude, longitude, radius)
    if cached is not None:
        cached_population = _safe_float(cached.get("population"), 0.0)
        return cached_population if cached_population > 0 else None
    tags = {
        "place": ["city", "town", "suburb", "village", "neighbourhood"],
    }
    try:
        places = ox.features_from_point((latitude, longitude), tags=tags, dist=radius)
        population = _extract_population_from_osm_features(places)
        write_osm_cache("population", latitude, longitude, radius, {"population": population or 0.0})
        return population
    except Exception:
        return None


def get_geo_data(lat: Any, lon: Any, radius_m: int = 500, include_graph: bool = True) -> Dict[str, float]:
    """Fetch geo signals using OSMnx around a point.

    Signals:
    - node_density: number of graph nodes in radius (foot traffic proxy)
    - poi_count: number of nearby activity POIs in radius
    - competition_density: count of likely direct competitors in radius

    Args:
        lat: Latitude.
        lon: Longitude.
        radius_m: Search radius in meters (default 500m).

    Returns:
        Dictionary with node_density, poi_count, competition_density.
        Returns zeros on failure.
    """
    latitude = _safe_float(lat, 0.0)
    longitude = _safe_float(lon, 0.0)
    radius = int(_safe_float(radius_m, 500))
    if radius <= 0:
        radius = 500
    radius = min(radius, 1200)

    if ox is None:
        return {
            "node_density": 0.0,
            "poi_count": 0.0,
            "demand_anchor_count": 0.0,
            "competition_density": 0.0,
            "osm_cache_hit": False,
        }
    _set_osmnx_timeouts(12)

    cached = read_osm_cache("geo", latitude, longitude, radius)
    if _has_meaningful_osm_signals(cached):
        cached["osm_cache_hit"] = True
        return cached

    node_density = 0.0
    poi_count = 0.0
    demand_anchor_count = 0.0
    competition_density = 0.0

    if include_graph:
        try:
            graph = ox.graph_from_point((latitude, longitude), dist=radius, network_type="walk")
            node_density = float(len(graph.nodes))
        except Exception:
            node_density = 0.0

    try:
        combined_tags = {
            "shop": True,
            "amenity": True,
            "office": True,
            "building": ["apartments", "residential", "commercial", "retail"],
            "public_transport": True,
        }
        all_pois = ox.features_from_point((latitude, longitude), tags=combined_tags, dist=radius)
        poi_count = float(len(all_pois))
        if all_pois is not None and not getattr(all_pois, "empty", True):
            anchor_amenities = {"school", "college", "university", "hospital", "clinic", "bank", "atm", "bus_station"}
            competitor_shops = {"convenience", "supermarket", "grocery", "general", "department_store"}

            if "amenity" in all_pois.columns:
                demand_anchor_count += float(all_pois["amenity"].isin(anchor_amenities).sum())
            if "office" in all_pois.columns:
                demand_anchor_count += float(all_pois["office"].notna().sum())
            if "public_transport" in all_pois.columns:
                demand_anchor_count += float(all_pois["public_transport"].notna().sum())
            if "building" in all_pois.columns:
                demand_anchor_count += float(all_pois["building"].isin(["apartments", "residential", "commercial"]).sum())
            if "shop" in all_pois.columns:
                competition_density = float(all_pois["shop"].isin(competitor_shops).sum())
    except Exception:
        poi_count = 0.0
        demand_anchor_count = 0.0
        competition_density = 0.0

    if not include_graph and node_density <= 0:
        # Fast mode avoids slow road-graph fetch; infer a stable traffic proxy.
        node_density = max((poi_count * 4.0) + (demand_anchor_count * 6.0), 0.0)

    result = {
        "node_density": max(node_density, 0.0),
        "poi_count": max(poi_count, 0.0),
        "demand_anchor_count": max(demand_anchor_count, 0.0),
        "competition_density": max(competition_density, 0.0),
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
    """Fetch Google Maps enhancement signals near a location.

    Signals:
    - avg_rating: average place rating (quality signal)
    - reviews_count: total user ratings count (confidence/traction signal)
    - brand_presence: fraction of chain/brand-like outlets among matches (0..1)

    Notes:
    - Safe fallback to zeros if requests module/API key/network is unavailable.
    - Uses Google Nearby Search endpoint when configured.
    """
    if not api_key or requests is None:
        return {"avg_rating": 0.0, "reviews_count": 0.0, "brand_presence": 0.0}

    latitude = _safe_float(lat, 0.0)
    longitude = _safe_float(lon, 0.0)
    radius = int(_safe_float(radius_m, 500))
    if radius <= 0:
        radius = 500

    url = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
    params = {
        "location": f"{latitude},{longitude}",
        "radius": radius,
        "type": "grocery_or_supermarket",
        "key": api_key,
    }

    try:
        response = requests.get(url, params=params, timeout=8)
        response.raise_for_status()
        payload = response.json()
        places = payload.get("results", []) if isinstance(payload, dict) else []
    except Exception:
        return {"avg_rating": 0.0, "reviews_count": 0.0, "brand_presence": 0.0}

    if not places:
        return {"avg_rating": 0.0, "reviews_count": 0.0, "brand_presence": 0.0}

    total_rating = 0.0
    rating_count = 0
    total_reviews = 0.0
    branded_count = 0

    brand_keywords = (
        "mart",
        "supermarket",
        "store",
        "retail",
        "express",
        "bazaar",
        "reliance",
        "dmart",
        "more",
        "big",
    )

    for place in places:
        if not isinstance(place, dict):
            continue
        rating = place.get("rating")
        if rating is not None:
            total_rating += _safe_float(rating, 0.0)
            rating_count += 1
        total_reviews += max(_safe_float(place.get("user_ratings_total"), 0.0), 0.0)

        name = str(place.get("name", "")).lower()
        if any(keyword in name for keyword in brand_keywords):
            branded_count += 1

    avg_rating = (total_rating / rating_count) if rating_count > 0 else 0.0
    brand_presence = (branded_count / len(places)) if places else 0.0

    return {
        "avg_rating": max(avg_rating, 0.0),
        "reviews_count": max(total_reviews, 0.0),
        "brand_presence": min(max(brand_presence, 0.0), 1.0),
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
    """Compute weighted, normalized demand score.

    Formula (extended, explainable, weighted):
        demand = 0.25 * norm(node_density)
               + 0.20 * norm(poi_count)
               + 0.20 * norm(population_density)
               + 0.10 * norm(household_density)
               + 0.10 * norm(income_proxy, 1.0)
               + 0.07 * norm(avg_rating, 5.0)
               + 0.05 * norm(reviews_count)
               + 0.03 * norm(brand_presence, 1.0)
               - 0.10 * norm(competition_density)

    This keeps the original base signals strong, adds quality/context signals,
    and applies a competition penalty.

    Args:
        node_density: Nodes in search radius.
        poi_count: Nearby shop count in search radius.
        population_density: Census population density proxy.
        competition_density: Nearby direct competitor count.
        avg_rating: Google Maps average rating.
        reviews_count: Google Maps total reviews count.
        brand_presence: Fraction of branded stores nearby (0..1).
        household_density: Census household density proxy.
        income_proxy: Census income/urbanity proxy (0..1).
        max_node_density: Normalization cap for nodes.
        max_poi_count: Normalization cap for POIs.
        max_competition_density: Normalization cap for competitor count.
        max_population_density: Normalization cap for population density.
        max_household_density: Normalization cap for household density.
        max_reviews_count: Normalization cap for reviews count.

    Returns:
        Demand score in [0.0, 1.0].
    """
    node_n = normalize_sqrt(node_density, max_node_density)
    poi_n = normalize_sqrt(poi_count, max_poi_count)
    anchor_n = normalize_sqrt(demand_anchor_count, max_demand_poi_count)
    pop_n = normalize_sqrt(population_density, max_population_density)
    comp_n = normalize(competition_density, max_competition_density)
    household_n = normalize_sqrt(household_density, max_household_density)
    income_n = normalize(income_proxy, 1.0)
    rating_n = normalize(avg_rating, 5.0)
    reviews_n = normalize(reviews_count, max_reviews_count)
    brand_n = normalize(brand_presence, 1.0)

    score = (
        (DEMAND_WEIGHTS["road_network"] * node_n)
        + (DEMAND_WEIGHTS["commercial_activity"] * poi_n)
        + (DEMAND_WEIGHTS["demand_anchor"] * anchor_n)
        + (DEMAND_WEIGHTS["population"] * pop_n)
        + (DEMAND_WEIGHTS["household"] * household_n)
        + (DEMAND_WEIGHTS["income"] * income_n)
        + (DEMAND_WEIGHTS["rating"] * rating_n)
        + (DEMAND_WEIGHTS["reviews"] * reviews_n)
        + (DEMAND_WEIGHTS["brand"] * brand_n)
        + (DEMAND_WEIGHTS["competition_penalty"] * comp_n)
    )
    return min(max(score, 0.0), 1.0)


def get_location_tier(demand_score: Any) -> Tuple[str, float]:
    """Map demand score to location tier and multiplier.

    More granular rules:
    - score >= 0.82 -> Elite, 1.60
    - score >= 0.68 -> Prime, 1.40
    - score >= 0.55 -> Strong, 1.20
    - score >= 0.42 -> Good, 1.00
    - score >= 0.30 -> Average, 0.75
    - score >= 0.18 -> Emerging, 0.55
    - else -> Weak, 0.35

    Args:
        demand_score: Computed demand score.

    Returns:
        (tier, multiplier)
    """
    score = min(max(_safe_float(demand_score, 0.0), 0.0), 1.0)

    for threshold, tier, multiplier in LOCATION_TIERS:
        if score >= threshold:
            return tier, multiplier
    return "Weak", 0.35


def _estimate_density_from_population(population: float, admin_level: str, fallback_density: float) -> float:
    """Approximate local density from admin population when area is unavailable."""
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
    if level == "district":
        assumed_area = 900.0 if pop < 2500000 else 1400.0
        return min(max(pop / assumed_area, fallback_density * 0.45), 18000.0)
    return min(max(fallback_density, 0.0), 30000.0)


def _blend_density_candidates(
    *,
    city_profile_density: float,
    government_density: Optional[float],
    osm_density: Optional[float],
) -> tuple[float, str, Dict[str, float]]:
    """Blend government Census and OSM population signals with stable fallback."""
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
    """Score confidence from data source coverage."""
    score = 0.0
    reasons: list[str] = []
    if dataset_population:
        admin_level = str(dataset_population.get("admin_level", ""))
        score += 0.35
        reasons.append(f"government_census_match:{admin_level or 'admin'}")
        if admin_level in {"town", "village"}:
            score += 0.12
    if use_live_osm and (osm_geo.get("node_density", 0) or osm_geo.get("poi_count", 0)):
        score += 0.25
        reasons.append("live_osm_activity_signals")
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
    city_name: Optional[str],
    google_api_key: Optional[str] = None,
    radius_m: int = 500,
    population_density_override: Optional[float] = None,
    population_count_override: Optional[float] = None,
    use_live_osm: bool = True,
    fast_live_mode: bool = True,
    address_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a complete geo feature payload ready for fusion_engine.

    This function orchestrates all geo layers:
    - OSM baseline (node_density, poi_count, competition_density)
    - Census proxies (population_density, household_density, income_proxy)
    - Optional Google enhancement (avg_rating, reviews_count, brand_presence)
    - Demand score + location tier/multiplier

    Args:
        lat: Latitude of the kirana store.
        lon: Longitude of the kirana store.
        city_name: City label for census proxy map.
        google_api_key: Optional Google Places API key.
        radius_m: Search radius in meters.
        population_density_override: Optional manual population density.
        population_count_override: Optional manual population count.
        use_live_osm: When False, skip network-backed OSMnx calls and use
            local city/census profile signals only.
        address_text: Optional geocoded/reverse-geocoded address for better
            admin matching against government Census rows.

    Returns:
        Dict shaped for direct use in fusion_engine with both top-level and
        nested sections for compatibility and traceability.
    """
    if use_live_osm:
        live_radius = int(min(radius_m, 700) if fast_live_mode else min(radius_m, 1000))
        if fast_live_mode:
            lat_f = _safe_float(lat, 0.0)
            lon_f = _safe_float(lon, 0.0)
            cached_geo = read_osm_cache("geo", lat_f, lon_f, live_radius)
            if _has_meaningful_osm_signals(cached_geo):
                cached_geo["osm_cache_hit"] = True
                osm_geo = cached_geo
            else:
                # Lightweight live pull (no graph) to keep UI responsive but useful.
                osm_geo = get_geo_data(
                    lat=lat,
                    lon=lon,
                    radius_m=live_radius,
                    include_graph=False,
                )
                if not _has_meaningful_osm_signals(osm_geo):
                    osm_geo["osm_live_skipped"] = True
        else:
            osm_geo = get_geo_data(
                lat=lat,
                lon=lon,
                radius_m=live_radius,
                include_graph=False,
            )
    else:
        osm_geo = {"node_density": 0.0, "poi_count": 0.0, "competition_density": 0.0}

    osm_cache_hit = bool(osm_geo.get("osm_cache_hit", False))
    osm_live_skipped = bool(osm_geo.get("osm_live_skipped", False))
    if not use_live_osm:
        osm_mode_used = "disabled"
    elif fast_live_mode and osm_cache_hit:
        osm_mode_used = "cache"
    elif fast_live_mode and osm_live_skipped:
        osm_mode_used = "fallback"
    elif bool(osm_geo.get("osm_synthetic_fallback", False)):
        osm_mode_used = "fallback"
    elif osm_cache_hit:
        osm_mode_used = "cache"
    else:
        osm_mode_used = "fresh"
    census_profile = get_census_profile(city_name)
    google_signals = get_google_place_signals(
        lat=lat,
        lon=lon,
        api_key=google_api_key,
        radius_m=radius_m,
    )

    area_km2 = _radius_area_km2(radius_m)
    population_source = "census_proxy_city_profile"
    population_count = None

    # Highest priority: external latest datasets (Census/CSV/SHRUG/projections)
    dataset_population = _POP_DATASET_MANAGER.query_population(
        lat=_safe_float(lat, 0.0),
        lon=_safe_float(lon, 0.0),
        city_name=city_name,
        address_text=address_text,
    )
    if dataset_population is not None:
        government_population_count = _safe_float(dataset_population.get("population_count"), 0.0)
        population_source = str(dataset_population.get("population_source", "external_dataset"))
        dataset_households = _safe_float(dataset_population.get("households"), 0.0)
        if dataset_households > 0:
            household_density_estimate = _estimate_density_from_population(
                dataset_households,
                str(dataset_population.get("admin_level", "")),
                _safe_float(census_profile.get("household_density"), 0.0),
            )
            census_profile["household_density"] = household_density_estimate
        literacy = _safe_float(dataset_population.get("literacy_population"), 0.0)
        workers = _safe_float(dataset_population.get("worker_population"), 0.0)
        if government_population_count > 0:
            literacy_ratio = literacy / government_population_count if literacy > 0 else 0.0
            worker_ratio = workers / government_population_count if workers > 0 else 0.0
            census_profile["income_proxy"] = min(
                max((0.6 * _safe_float(census_profile.get("income_proxy"), 0.0)) + (0.25 * literacy_ratio) + (0.15 * worker_ratio), 0.0),
                1.0,
            )
    else:
        government_population_count = 0.0

    osm_population = None
    if use_live_osm and not fast_live_mode and dataset_population is None:
        osm_population = get_population_count_from_osm(lat=lat, lon=lon, radius_m=max(radius_m, 1000))

    if population_count_override is not None and _safe_float(population_count_override, 0.0) > 0:
        population_count = _safe_float(population_count_override, 0.0)
        population_source = "manual_latest_override"
        population_density = population_count / max(area_km2, 1e-6)
        blend_method = "manual_population_count_override"
        density_components = {"manual_population_density": population_density}
    else:
        government_density = (
            _estimate_density_from_population(
                government_population_count,
                str(dataset_population.get("admin_level", "")) if dataset_population else "",
                _safe_float(census_profile.get("population_density"), 0.0),
            )
            if government_population_count > 0
            else None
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
        if dataset_population is not None and osm_density is not None:
            population_source = f"{population_source}+osm_place_population"
        elif osm_density is not None:
            population_source = "osm_place_population"
        else:
            blend_method = "government_census_weighted_with_city_profile" if dataset_population is not None else "city_profile_fallback"
            density_components = density_components

    if population_density_override is not None and _safe_float(population_density_override, 0.0) > 0:
        population_density = _safe_float(population_density_override, 0.0)
        population_count = max(population_density * area_km2, 0.0)
        if population_source != "manual_latest_override":
            population_source = "manual_density_override"
        blend_method = "manual_density_override"
        density_components = {"manual_density": population_density}

    if population_count is None:
        population_count = max(population_density * area_km2, 0.0)

    osm_geo = _populate_osm_fallback_signals(
        osm_geo,
        population_density=population_density,
        radius_m=int(_safe_float(radius_m, 500.0)),
    )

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
        "road_network_score": normalize_sqrt(osm_geo.get("node_density", 0.0), DEFAULT_MAX_NODE_DENSITY),
        "commercial_activity_score": normalize_sqrt(osm_geo.get("poi_count", 0.0), DEFAULT_MAX_POI_COUNT),
        "demand_anchor_score": normalize_sqrt(osm_geo.get("demand_anchor_count", 0.0), DEFAULT_MAX_DEMAND_POI_COUNT),
        "population_score": normalize_sqrt(population_density, DEFAULT_MAX_POP_DENSITY),
        "household_score": normalize_sqrt(census_profile.get("household_density", 0.0), DEFAULT_MAX_HOUSEHOLD_DENSITY),
        "income_score": normalize(census_profile.get("income_proxy", 0.0), 1.0),
        "competition_penalty_score": normalize(osm_geo.get("competition_density", 0.0), DEFAULT_MAX_COMPETITION_DENSITY),
    }
    confidence_label, confidence_score, confidence_reasons = _data_confidence(
        dataset_population=dataset_population,
        use_live_osm=use_live_osm,
        osm_geo=osm_geo,
        osm_population=osm_population,
        google_signals=google_signals,
    )

    # Keep key signals at top level for simple model ingestion while preserving
    # structured nested sections for explainability/audit.
    return {
        "lat": _safe_float(lat, 0.0),
        "lon": _safe_float(lon, 0.0),
        "city_name": city_name,
        "analysis_radius_m": _safe_float(radius_m, 500.0),
        "analysis_area_km2": area_km2,
        "node_density": _safe_float(osm_geo.get("node_density"), 0.0),
        "poi_count": _safe_float(osm_geo.get("poi_count"), 0.0),
        "demand_anchor_count": _safe_float(osm_geo.get("demand_anchor_count"), 0.0),
        "competition_density": _safe_float(osm_geo.get("competition_density"), 0.0),
        "osm_cache_hit": osm_cache_hit,
        "osm_mode_used": osm_mode_used,
        "population_density": population_density,
        "population_count": population_count,
        "population_source": population_source,
        "population_blend_method": blend_method,
        "population_density_components": density_components,
        "government_population_count": government_population_count,
        "government_census_matched": bool(dataset_population),
        "government_census_match_level": str(dataset_population.get("admin_level", "none")) if dataset_population else "none",
        "osm_population_count": _safe_float(osm_population, 0.0) if osm_population is not None else 0.0,
        "government_match": dataset_population or {},
        "household_density": _safe_float(census_profile.get("household_density"), 0.0),
        "income_proxy": _safe_float(census_profile.get("income_proxy"), 0.0),
        "avg_rating": _safe_float(google_signals.get("avg_rating"), 0.0),
        "reviews_count": _safe_float(google_signals.get("reviews_count"), 0.0),
        "brand_presence": _safe_float(google_signals.get("brand_presence"), 0.0),
        "demand_score": demand_score,
        "location_tier": location_tier,
        "location_multiplier": location_multiplier,
        "signal_scores": signal_scores,
        "data_confidence": confidence_label,
        "data_confidence_score": confidence_score,
        "data_confidence_reasons": confidence_reasons,
        "census_profile": census_profile,
        "google_signals": google_signals,
        "osm_signals": osm_geo,
    }
