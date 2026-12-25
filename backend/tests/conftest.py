"""Shared test settings."""

import pytest


@pytest.fixture(autouse=True)
def _relaxed_demo_limits(monkeypatch: pytest.MonkeyPatch):
    # Suites send many demo requests from one test client address.
    monkeypatch.setenv("DEMO_RATE_LIMIT_PER_MINUTE", "1000")


@pytest.fixture(autouse=True)
def _no_shipped_geo_seed(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    # Tests build the map cache they need; shipped entries would shadow it.
    import osm_cache

    monkeypatch.setattr(osm_cache, "_SEED_DIR", tmp_path_factory.mktemp("no_geo_seed"))
