"""
Public package interface for :mod:`pyentsog`.

This package wraps the ENTSOG Transparency Platform API, which publishes
European gas transmission data: physical flows, nominations, allocations and
capacities by interconnection point, flows by balancing zone, and the
reference lists of operators, points, zones and interconnections. The
implementation lives in :mod:`pyentsog.core`; the names most callers need are
re-exported here, so ``from pyentsog import EntsogClient`` is enough.

Exports:
    EntsogClient: The client for reference data and point and zone time series.
    Dataset: Immutable description of one time-series dataset.
    DATASETS: The time-series datasets by key (``operational``, ``aggregated``).
    INDICATORS: The point indicators, spelled as the API expects.
    CAPACITY_INDICATORS: The firm and interruptible capacity indicators.
    ZONE_INDICATORS: The balancing-zone indicators.
    BASE_URL: Root of the ENTSOG API.
    RATE_LIMIT: The request limit the client enforces (one per second).
    DEFAULT_CACHE_DIR: Default ``cache_dir`` (``~/.cache/pyentsog``); pass
        ``cache_dir=None`` instead to turn the on-disk cache off.
    main: Entry point for the ``python-fire`` command-line interface.
"""

from __future__ import annotations

from pyentsog.core import (
    BASE_URL,
    CAPACITY_INDICATORS,
    DATASETS,
    DEFAULT_CACHE_DIR,
    INDICATORS,
    RATE_LIMIT,
    ZONE_INDICATORS,
    Dataset,
    EntsogClient,
    main,
)

__all__ = [
    "BASE_URL",
    "CAPACITY_INDICATORS",
    "DATASETS",
    "DEFAULT_CACHE_DIR",
    "INDICATORS",
    "RATE_LIMIT",
    "ZONE_INDICATORS",
    "Dataset",
    "EntsogClient",
    "main",
]
