"""Versioned B2B API."""

# Importing each module attaches its routes (and job handlers) to the shared router.
from v1 import accounts, assessments, field, jobs, operators, platform, reviews, tenants  # noqa: F401
from v1.common import router

__all__ = ["router"]
