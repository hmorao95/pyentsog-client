"""This module tests :mod:`pyentsog.indicators`."""

from __future__ import annotations  # For postponed evaluation of annotations

from pyentsog import (
    CAPACITY_INDICATORS,  # For the capacity indicators
    INDICATORS,  # For the point indicators
    ZONE_INDICATORS,  # For the zone indicators
    EntsogClient,  # For the indicators table
    indicators,  # For the spelling helper
)


def test_indicator_spelling() -> None:
    """This function checks that indicators are matched case-insensitively and plural aliases fixed."""
    assert indicators._indicator(" physical flow ") == "Physical Flow"
    assert indicators._indicator("FIRM BOOKED") == "Firm Booked"
    assert indicators._indicator("Nominations") == "Nomination"
    assert indicators._indicator("nomination/renomination") == "Nomination/Renomination"
    assert indicators._indicator("Something New") == "Something New"
    assert "Physical Flow" in INDICATORS
    assert set(CAPACITY_INDICATORS) < set(INDICATORS)
    assert ZONE_INDICATORS[0] == "Physical Flow"


def test_indicators_table() -> None:
    """This function checks that the indicators table lists point and zone indicators with groups."""
    table = EntsogClient.indicators()
    assert list(table.columns) == ["indicator", "dataset", "group"]
    assert len(table) == len(INDICATORS) + len(ZONE_INDICATORS)
    assert set(table["group"]) == {"flow", "capacity", "interruption", "quality", "cmp"}
    flow = table[table["indicator"] == "GCV"].iloc[0]
    assert flow["group"] == "quality"
