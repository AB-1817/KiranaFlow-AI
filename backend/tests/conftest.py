"""Shared test settings."""

import pytest


@pytest.fixture(autouse=True)
def _relaxed_demo_limits(monkeypatch: pytest.MonkeyPatch):
    # Suites send many demo requests from one test client address.
    monkeypatch.setenv("DEMO_RATE_LIMIT_PER_MINUTE", "1000")
