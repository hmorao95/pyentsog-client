"""This module holds a live smoke test against the real ENTSOG API (run with ``pytest -m live``)."""

from __future__ import annotations  # For postponed evaluation of annotations

import pandas as pd  # For the expected gas days
import pytest  # For the live marker

from pyentsog import EntsogClient  # For the client under test


# --------------------------------------------------------------------------- #
# Live smoke test (opt in with -m live)
# --------------------------------------------------------------------------- #
@pytest.mark.live
def test_live_pirineos_flows() -> None:
    """This function checks that VIP Pirineos flows and Spanish zone data come from the real API."""
    es_exit = "ES-TSO-0006ITP-00304exit"  # the real key; the fixtures are synthetic
    client = EntsogClient()
    ic = client.interconnections(from_zone="ES", to_zone="FR")
    assert es_exit in set(ic["from_point_direction"])
    flows = client.physical_flows("2024-01-01", "2024-01-03", es_exit, tidy=True)
    assert flows["date"].tolist() == list(pd.date_range("2024-01-01", "2024-01-03"))
    assert set(flows["unit"]) == {"kWh/d"}
    zone = client.aggregated_data(
        "2024-01-01", "2024-01-01", zones="ES", direction="exit", tidy=True
    )
    assert "TransmissionFR----------" in set(zone["adjacent_systems_key"])
