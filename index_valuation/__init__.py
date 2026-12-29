"""Daily sector valuation and time-to-high analytics."""
from __future__ import annotations

from .config import AnalyticsConfig

__all__ = ["AnalyticsConfig", "IndexValuationService"]


def __getattr__(name: str):
    if name == "IndexValuationService":
        from .service import IndexValuationService

        return IndexValuationService
    raise AttributeError("module %r has no attribute %r" % (__name__, name))

