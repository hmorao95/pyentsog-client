"""Tests for :mod:`pyentsog.models`."""

from __future__ import annotations

import pytest

from pyentsog import (
    DATASETS,
    models,
)


def test_dataset_lookup() -> None:
    """Datasets resolve by key, ignoring case."""
    assert models._dataset(" Operational ").endpoint == "operationaldatas"
    assert DATASETS["aggregated"].endpoint == "aggregateddata"
    with pytest.raises(ValueError, match="Unknown dataset"):
        models._dataset("tariffs")
