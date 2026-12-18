"""This module tests :mod:`pyentsog.models`."""

from __future__ import annotations  # For postponed evaluation of annotations

import pytest  # For raises checks

from pyentsog import (
    DATASETS,  # For the dataset table
    models,  # For the dataset lookup
)


def test_dataset_lookup() -> None:
    """This function checks that datasets resolve by key, ignoring case."""
    assert models._dataset(" Operational ").endpoint == "operationaldatas"
    assert DATASETS["aggregated"].endpoint == "aggregateddata"
    with pytest.raises(ValueError, match="Unknown dataset"):
        models._dataset("tariffs")
