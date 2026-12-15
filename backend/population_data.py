"""Population & India spatial city/census dataset manager for KiranaFlow AI.

Provides:
1. Built-in Census 2011 spatial profiles (centroids, bounding boxes, density,
   households, literacy/worker ratios) for 28+ Indian metros and Tier-2/3 cities
   so coordinate-only lookups (city_name=None) never misclassify metros as 'village'.
2. External CSV/Excel dataset ingestion (official Census / SHRUG extracts) with
   optional city-level projection factors.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("kiranaflow.population_data")

# Embedded Indian city Census profiles with bounding boxes & centroids
# (density in persons/sq km, household_density in households/sq km, income_proxy in [0..1])
_BUILTIN_CITY_ROWS: List[Dict[str, Any]] = [
    {"city": "mumbai", "lat": 19.0760, "lon": 72.8777, "bbox": (18.88, 72.74, 19.32, 73.02), "population_count": 12442373, "population_density": 20694.0, "households": 2720000, "household_density": 7800.0, "income_proxy": 0.95, "literacy_ratio": 0.897, "worker_ratio": 0.402, "admin_level": "city"},
    {"city": "delhi", "lat": 28.6139, "lon": 77.2090, "bbox": (28.40, 76.84, 28.89, 77.38), "population_count": 11034555, "population_density": 11320.0, "households": 2290000, "household_density": 4300.0, "income_proxy": 0.90, "literacy_ratio": 0.862, "worker_ratio": 0.333, "admin_level": "city"},
    {"city": "bangalore", "lat": 12.9716, "lon": 77.5946, "bbox": (12.80, 77.42, 13.15, 77.80), "population_count": 8443675, "population_density": 11900.0, "households": 2100000, "household_density": 4500.0, "income_proxy": 0.90, "literacy_ratio": 0.887, "worker_ratio": 0.441, "admin_level": "city"},
    {"city": "hyderabad", "lat": 17.3850, "lon": 78.4867, "bbox": (17.22, 78.25, 17.58, 78.68), "population_count": 6809970, "population_density": 10300.0, "households": 1540000, "household_density": 3900.0, "income_proxy": 0.86, "literacy_ratio": 0.833, "worker_ratio": 0.365, "admin_level": "city"},
    {"city": "chennai", "lat": 13.0827, "lon": 80.2707, "bbox": (12.88, 80.10, 13.23, 80.33), "population_count": 4646732, "population_density": 9400.0, "households": 1150000, "household_density": 3600.0, "income_proxy": 0.84, "literacy_ratio": 0.902, "worker_ratio": 0.391, "admin_level": "city"},
    {"city": "kolkata", "lat": 22.5726, "lon": 88.3639, "bbox": (22.43, 88.24, 22.68, 88.46), "population_count": 4496694, "population_density": 24200.0, "households": 1020000, "household_density": 6900.0, "income_proxy": 0.82, "literacy_ratio": 0.863, "worker_ratio": 0.399, "admin_level": "city"},
    {"city": "ahmedabad", "lat": 23.0225, "lon": 72.5714, "bbox": (22.90, 72.44, 23.16, 72.72), "population_count": 5577940, "population_density": 12400.0, "households": 1190000, "household_density": 3800.0, "income_proxy": 0.80, "literacy_ratio": 0.883, "worker_ratio": 0.358, "admin_level": "city"},
    {"city": "pune", "lat": 18.5204, "lon": 73.8567, "bbox": (18.40, 73.72, 18.68, 73.99), "population_count": 3124458, "population_density": 6031.0, "households": 735000, "household_density": 3200.0, "income_proxy": 0.78, "literacy_ratio": 0.896, "worker_ratio": 0.382, "admin_level": "city"},
    {"city": "surat", "lat": 21.1702, "lon": 72.8311, "bbox": (21.08, 72.72, 21.28, 72.94), "population_count": 4467797, "population_density": 13900.0, "households": 980000, "household_density": 4200.0, "income_proxy": 0.80, "literacy_ratio": 0.879, "worker_ratio": 0.415, "admin_level": "city"},
    {"city": "jaipur", "lat": 26.9124, "lon": 75.7873, "bbox": (26.78, 75.68, 27.02, 75.92), "population_count": 3046163, "population_density": 7100.0, "households": 610000, "household_density": 3000.0, "income_proxy": 0.75, "literacy_ratio": 0.833, "worker_ratio": 0.352, "admin_level": "city"},
    {"city": "lucknow", "lat": 26.8467, "lon": 80.9462, "bbox": (26.74, 80.82, 26.96, 81.06), "population_count": 2817105, "population_density": 8200.0, "households": 570000, "household_density": 3200.0, "income_proxy": 0.74, "literacy_ratio": 0.825, "worker_ratio": 0.324, "admin_level": "city"},
    {"city": "kanpur", "lat": 26.4499, "lon": 80.3319, "bbox": (26.36, 80.22, 26.55, 80.44), "population_count": 2765348, "population_density": 10300.0, "households": 540000, "household_density": 3600.0, "income_proxy": 0.73, "literacy_ratio": 0.824, "worker_ratio": 0.322, "admin_level": "city"},
    {"city": "indore", "lat": 22.7196, "lon": 75.8577, "bbox": (22.62, 75.76, 22.82, 75.96), "population_count": 1964086, "population_density": 7600.0, "households": 415000, "household_density": 2900.0, "income_proxy": 0.76, "literacy_ratio": 0.856, "worker_ratio": 0.362, "admin_level": "city"},
    {"city": "nagpur", "lat": 21.1458, "lon": 79.0882, "bbox": (21.05, 78.98, 21.24, 79.18), "population_count": 2405665, "population_density": 4700.0, "households": 530000, "household_density": 2400.0, "income_proxy": 0.66, "literacy_ratio": 0.919, "worker_ratio": 0.351, "admin_level": "city"},
    {"city": "thane", "lat": 19.2183, "lon": 72.9781, "bbox": (19.15, 72.93, 19.30, 73.06), "population_count": 1841488, "population_density": 12000.0, "households": 430000, "household_density": 3900.0, "income_proxy": 0.83, "literacy_ratio": 0.894, "worker_ratio": 0.388, "admin_level": "city"},
    {"city": "nashik", "lat": 19.9975, "lon": 73.7898, "bbox": (19.90, 73.68, 20.08, 73.88), "population_count": 1486053, "population_density": 5700.0, "households": 325000, "household_density": 2500.0, "income_proxy": 0.70, "literacy_ratio": 0.898, "worker_ratio": 0.371, "admin_level": "city"},
    {"city": "bhopal", "lat": 23.2599, "lon": 77.4126, "bbox": (23.16, 77.31, 23.35, 77.52), "population_count": 1798218, "population_density": 4100.0, "households": 390000, "household_density": 2200.0, "income_proxy": 0.68, "literacy_ratio": 0.835, "worker_ratio": 0.344, "admin_level": "city"},
    {"city": "patna", "lat": 25.5941, "lon": 85.1376, "bbox": (25.54, 85.04, 25.66, 85.24), "population_count": 1684222, "population_density": 18200.0, "households": 320000, "household_density": 5000.0, "income_proxy": 0.67, "literacy_ratio": 0.834, "worker_ratio": 0.289, "admin_level": "city"},
    {"city": "coimbatore", "lat": 11.0168, "lon": 76.9558, "bbox": (10.92, 76.86, 11.10, 77.05), "population_count": 1050721, "population_density": 7800.0, "households": 275000, "household_density": 2800.0, "income_proxy": 0.77, "literacy_ratio": 0.913, "worker_ratio": 0.422, "admin_level": "city"},
    {"city": "visakhapatnam", "lat": 17.6868, "lon": 83.2185, "bbox": (17.60, 83.12, 17.78, 83.32), "population_count": 1728128, "population_density": 6200.0, "households": 430000, "household_density": 2500.0, "income_proxy": 0.74, "literacy_ratio": 0.818, "worker_ratio": 0.365, "admin_level": "city"},
    {"city": "madurai", "lat": 9.9252, "lon": 78.1198, "bbox": (9.86, 78.05, 9.99, 78.19), "population_count": 1017865, "population_density": 9200.0, "households": 260000, "household_density": 3000.0, "income_proxy": 0.72, "literacy_ratio": 0.909, "worker_ratio": 0.391, "admin_level": "city"},
    {"city": "ludhiana", "lat": 30.9010, "lon": 75.8573, "bbox": (30.82, 75.76, 30.98, 75.95), "population_count": 1618879, "population_density": 6100.0, "households": 345000, "household_density": 2300.0, "income_proxy": 0.73, "literacy_ratio": 0.858, "worker_ratio": 0.381, "admin_level": "city"},
    {"city": "agra", "lat": 27.1767, "lon": 78.0081, "bbox": (27.10, 77.92, 27.25, 78.09), "population_count": 1585704, "population_density": 10200.0, "households": 285000, "household_density": 3300.0, "income_proxy": 0.70, "literacy_ratio": 0.731, "worker_ratio": 0.305, "admin_level": "city"},
    {"city": "varanasi", "lat": 25.3176, "lon": 82.9739, "bbox": (25.24, 82.91, 25.39, 83.05), "population_count": 1198491, "population_density": 11100.0, "households": 205000, "household_density": 3500.0, "income_proxy": 0.69, "literacy_ratio": 0.793, "worker_ratio": 0.318, "admin_level": "city"},
    {"city": "ghaziabad", "lat": 28.6692, "lon": 77.4538, "bbox": (28.60, 77.32, 28.74, 77.52), "population_count": 1648643, "population_density": 14800.0, "households": 340000, "household_density": 4200.0, "income_proxy": 0.81, "literacy_ratio": 0.848, "worker_ratio": 0.340, "admin_level": "city"},
    {"city": "noida", "lat": 28.5355, "lon": 77.3910, "bbox": (28.46, 77.29, 28.63, 77.45), "population_count": 637272, "population_density": 7800.0, "households": 155000, "household_density": 2900.0, "income_proxy": 0.85, "literacy_ratio": 0.865, "worker_ratio": 0.388, "admin_level": "city"},
    {"city": "gurgaon", "lat": 28.4595, "lon": 77.0266, "bbox": (28.38, 76.94, 28.53, 77.13), "population_count": 876969, "population_density": 6200.0, "household_density": 2400.0, "households": 210000, "income_proxy": 0.86, "literacy_ratio": 0.875, "worker_ratio": 0.395, "admin_level": "city"},
    {"city": "faridabad", "lat": 28.4089, "lon": 77.3178, "bbox": (28.32, 77.24, 28.48, 77.39), "population_count": 1414050, "population_density": 9800.0, "households": 290000, "household_density": 3200.0, "income_proxy": 0.76, "literacy_ratio": 0.838, "worker_ratio": 0.335, "admin_level": "city"},
]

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


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


class PopulationDatasetManager:
    """Spatial + name-based Census population manager with CSV/Excel ingestion."""

    def __init__(self) -> None:
        self.projection_factors: Dict[str, float] = {}
        self._external_rows: List[Dict[str, Any]] = []
        self._builtin_by_city: Dict[str, Dict[str, Any]] = {
            row["city"]: row for row in _BUILTIN_CITY_ROWS
        }

    def _ingest_dataframe(self, df: Any, source_name: str) -> int:
        if df is None or getattr(df, "empty", True):
            return 0
        cols = {str(c).strip().lower(): c for c in df.columns}
        city_col = cols.get("city") or cols.get("district") or cols.get("name") or cols.get("town")
        pop_col = cols.get("population") or cols.get("population_count") or cols.get("tot_p")
        dens_col = cols.get("population_density") or cols.get("density")
        lat_col = cols.get("lat") or cols.get("latitude")
        lon_col = cols.get("lon") or cols.get("longitude")
        hh_col = cols.get("households") or cols.get("no_hh")
        lit_col = cols.get("literacy_population") or cols.get("p_lit")
        wrk_col = cols.get("worker_population") or cols.get("tot_work_p")

        added = 0
        for _, rec in df.iterrows():
            city_val = str(rec[city_col]).strip().lower() if city_col and rec[city_col] is not None else ""
            if not city_val:
                continue
            row: Dict[str, Any] = {
                "city": _CITY_ALIASES.get(city_val, city_val),
                "population_source": source_name,
                "admin_level": "town",
            }
            if pop_col and rec[pop_col] is not None:
                try:
                    row["population_count"] = float(str(rec[pop_col]).replace(",", ""))
                except Exception:
                    pass
            if dens_col and rec[dens_col] is not None:
                try:
                    row["population_density"] = float(str(rec[dens_col]).replace(",", ""))
                except Exception:
                    pass
            if lat_col and lon_col and rec[lat_col] is not None and rec[lon_col] is not None:
                try:
                    row["lat"] = float(rec[lat_col])
                    row["lon"] = float(rec[lon_col])
                except Exception:
                    pass
            if hh_col and rec[hh_col] is not None:
                try:
                    row["households"] = float(str(rec[hh_col]).replace(",", ""))
                except Exception:
                    pass
            if lit_col and rec[lit_col] is not None:
                try:
                    row["literacy_population"] = float(str(rec[lit_col]).replace(",", ""))
                except Exception:
                    pass
            if wrk_col and rec[wrk_col] is not None:
                try:
                    row["worker_population"] = float(str(rec[wrk_col]).replace(",", ""))
                except Exception:
                    pass
            self._external_rows.append(row)
            added += 1
        return added

    def load_csv(self, path: str, source_name: str = "csv_census") -> int:
        """Load a Census/Kaggle CSV table."""
        try:
            import pandas as pd
            p = Path(path)
            if not p.exists():
                return 0
            df = pd.read_csv(p)
            return self._ingest_dataframe(df, source_name)
        except Exception as e:
            logger.warning(f"Failed loading CSV {path}: {e}")
            return 0

    def load_excel(self, path: str, source_name: str = "excel_census") -> int:
        """Load an Excel Census table."""
        try:
            import pandas as pd
            p = Path(path)
            if not p.exists():
                return 0
            df = pd.read_excel(p)
            return self._ingest_dataframe(df, source_name)
        except Exception as e:
            logger.warning(f"Failed loading Excel {path}: {e}")
            return 0

    def load_projection_factors(self, factors: Dict[str, float]) -> None:
        """Store city-level population projection multipliers."""
        for k, v in factors.items():
            try:
                self.projection_factors[str(k).strip().lower()] = float(v)
            except (TypeError, ValueError):
                pass

    def is_ready(self) -> bool:
        """Return True — built-in spatial city Census profiles are always loaded."""
        return len(self._builtin_by_city) > 0 or len(self._external_rows) > 0

    def resolve_city_name(self, lat: float, lon: float, city_name: Optional[str] = None, address_text: Optional[str] = None) -> Optional[str]:
        """Resolve an Indian city key from explicit name, address text, or GPS coordinates."""
        if city_name:
            key = _CITY_ALIASES.get(str(city_name).strip().lower(), str(city_name).strip().lower())
            if key in self._builtin_by_city:
                return key

        if address_text:
            addr_low = address_text.lower()
            for alias, canonical in _CITY_ALIASES.items():
                if alias in addr_low:
                    return canonical
            for city in self._builtin_by_city:
                if city in addr_low:
                    return city

        if lat != 0.0 or lon != 0.0:
            # 1. Exact bounding box match
            for row in _BUILTIN_CITY_ROWS:
                min_lat, min_lon, max_lat, max_lon = row["bbox"]
                if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                    return row["city"]
            # 2. Nearest metro centroid within 22 km
            best_city = None
            best_dist = 22.0
            for row in _BUILTIN_CITY_ROWS:
                dist_km = _haversine_km(lat, lon, row["lat"], row["lon"])
                if dist_km <= best_dist:
                    best_dist = dist_km
                    best_city = row["city"]
            return best_city

        return None

    def query_population(
        self,
        *,
        lat: float,
        lon: float,
        city_name: Optional[str] = None,
        address_text: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return structured Census row from external CSV or built-in India spatial profiles."""
        resolved_city = self.resolve_city_name(lat, lon, city_name=city_name, address_text=address_text)

        # 1. External dataset match (if ingested)
        if self._external_rows:
            if resolved_city:
                for row in self._external_rows:
                    if row.get("city") == resolved_city:
                        out = dict(row)
                        factor = self.projection_factors.get(resolved_city, 1.0)
                        if "population_count" in out:
                            out["population_count"] = float(out["population_count"]) * factor
                        return out
            best_ext = None
            best_ext_dist = 25.0
            for row in self._external_rows:
                if "lat" in row and "lon" in row:
                    d = _haversine_km(lat, lon, float(row["lat"]), float(row["lon"]))
                    if d <= best_ext_dist:
                        best_ext_dist = d
                        best_ext = dict(row)
            if best_ext is not None:
                return best_ext

        # 2. Built-in spatial Indian Census city/metro registry
        if resolved_city and resolved_city in self._builtin_by_city:
            row = dict(self._builtin_by_city[resolved_city])
            factor = self.projection_factors.get(resolved_city, 1.0)
            pop_cnt = float(row["population_count"]) * factor
            pop_dens = float(row["population_density"]) * factor
            return {
                "city": row["city"],
                "population_count": pop_cnt,
                "population_density": pop_dens,
                "households": float(row["households"]) * factor,
                "household_density": float(row["household_density"]) * factor,
                "income_proxy": float(row["income_proxy"]),
                "literacy_population": pop_cnt * float(row["literacy_ratio"]),
                "worker_population": pop_cnt * float(row["worker_ratio"]),
                "admin_level": row["admin_level"],
                "population_source": "builtin_india_census_2011_spatial",
            }

        return None
