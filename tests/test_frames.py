"""This module tests :mod:`pyentsog.frames`: typed frames and the tidy shape, with no network."""

from __future__ import annotations  # For postponed evaluation of annotations

import pandas as pd  # For the expected date
import polars as pl  # For checking the polars result
import pytest  # For raises checks

from fakes import (
    ES_EXIT,  # For the Spanish exit point direction
    FR_ENTRY,  # For the French entry point direction
)
from pyentsog import EntsogClient  # For the client fixture's type


def test_operational_data_tidy(client: EntsogClient) -> None:
    """This function checks that the tidy shape has the gas day as date and the shared columns."""
    tidy = client.operational_data(
        "Physical Flow", "2024-01-01", "2024-01-03", [ES_EXIT, FR_ENTRY], tidy=True
    )
    assert list(tidy.columns) == [
        "date",
        "indicator",
        "point_key",
        "point_label",
        "operator_key",
        "operator_label",
        "direction_key",
        "value",
        "unit",
    ]
    assert tidy["date"].dtype == "datetime64[ns]"
    assert tidy["date"].iloc[0] == pd.Timestamp("2024-01-01")
    assert set(tidy["unit"]) == {"kWh/d"}
    assert tidy["point_label"].iloc[0] == "VIP NORTE"


def test_aggregated_data_tidy(client: EntsogClient) -> None:
    """This function checks that zone data comes in the tidy shape, sorted by its dimensions."""
    tidy = client.aggregated_data("2024-01-01", "2024-01-02", zones="ES", tidy=True)
    assert list(tidy.columns) == [
        "date",
        "indicator",
        "bz_key",
        "bz_short",
        "operator_key",
        "operator_label",
        "direction_key",
        "adjacent_systems_key",
        "adjacent_systems_label",
        "value",
        "unit",
    ]
    assert tidy["adjacent_systems_label"].tolist() == [
        "LNG Terminals",
        "TRF",
        "Final Consumers",
        "TRF",
    ]
    assert isinstance(
        client.aggregated_data("2024-01-01", "2024-01-01", as_polars=True), pl.DataFrame
    )
    with pytest.raises(ValueError, match="at least one indicator"):
        client.aggregated_data("2024-01-01", indicators=[])
