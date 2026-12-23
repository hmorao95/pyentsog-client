"""This module tests :mod:`pyentsog.incremental` through ``update_csv``: filters added to a stored CSV."""

from __future__ import annotations  # For postponed evaluation of annotations

from pathlib import Path  # For the tmp_path type hints
from typing import Any  # For the keyword arguments passed through

import pandas as pd  # For the made-up days and reading the CSV
import pytest  # For fixtures, expected errors and warnings
from wrapkit.incremental import SchemaChangeError  # For a file of another dataset

from fakes import FakeEntsog, fixture_rows  # For the fake service and its rows
from pyentsog import EntsogClient  # For the client type hints

ONE = "ES-TSO-9001ITP-90001exit"
TWO = "ES-TSO-9001ITP-90002exit"
FLOW: dict[str, Any] = {"indicators": "Physical Flow", "end": "2024-12-31"}

# 2024-01-01 to 2024-12-31, and the part from 90 days before the last day.
YEAR, WINDOW = 366, 91


def days(row: dict[str, Any], **fields: object) -> list[dict[str, Any]]:
    """This function returns one made-up row per gas day of 2024."""
    label = "-".join(str(v) for v in fields.values())
    return [
        {
            **row,
            **fields,
            "id": f"{label}{number}",
            "periodFrom": f"{day:%Y-%m-%d}T06:00:00+01:00",
            "periodTo": f"{day + pd.Timedelta(days=1):%Y-%m-%d}T06:00:00+01:00",
            "value": 1000 + number,
        }
        for number, day in enumerate(pd.date_range("2024-01-01", "2024-12-31"))
    ]


@pytest.fixture(autouse=True)
def year(fake: FakeEntsog) -> None:
    """This function serves a year of two points, two indicators and two zones."""
    point = fixture_rows("operationaldatas_day.json")[0]
    fake.tables["daily"] = [
        row
        for key in ("ITP-90001", "ITP-90002")
        for indicator in ("Physical Flow", "Nomination")
        for row in days(point, pointKey=key, pointLabel=key, indicator=indicator)
    ]
    zone = fixture_rows("aggregateddata.json")[0]
    fake.tables["aggregateddata"] = [
        row
        for key, country in (("ES---------", "ES"), ("FR----------", "FR"))
        for row in days(zone, bzKey=key, countryKey=country)
    ]
    fake.tables["balancingzones"] = [
        {"bzKey": "ES---------"},
        {"bzKey": "FR----------"},
    ]


def counts(path: Path, column: str) -> dict[str, int]:
    """This function counts the stored rows by the values of one column."""
    return {str(k): int(v) for k, v in pd.read_csv(path)[column].value_counts().items()}


def test_added_point_direction(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that an added point direction gets its history, and the stored one the look-back only."""
    path = tmp_path / "flows.csv"
    client.update_csv(path, "operational", start="2024", point_directions=[ONE], **FLOW)
    fake.calls.clear()
    delta = client.update_csv(
        path, "operational", point_directions=iter([ONE, TWO]), **FLOW
    )
    assert len(delta) == YEAR
    assert counts(path, "point_key") == {"ITP-90001": YEAR, "ITP-90002": YEAR}
    firsts = {
        key: min(q["from"] for q in fake.data_calls() if q["pointDirection"] == key)
        for key in (ONE, TWO)
    }
    assert firsts == {ONE: "2024-10-02", TWO: "2024-01-01"}
    # Once stored, one run over the look-back window is enough.
    fake.calls.clear()
    assert client.update_csv(
        path, "operational", point_directions=[ONE, TWO], **FLOW
    ).empty
    assert {q["pointDirection"] for q in fake.data_calls()} == {f"{ONE},{TWO}"}
    assert min(q["from"] for q in fake.data_calls()) == "2024-10-02"


def test_added_indicator_only(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that a run naming only an added indicator fetches its history and nothing stored."""
    path = tmp_path / "flows.csv"
    client.update_csv(path, "operational", start="2024", points="ITP-90001", **FLOW)
    fake.calls.clear()
    client.update_csv(
        path,
        "operational",
        points="ITP-90001",
        indicators="nominations",
        end="2024-12-31",
    )
    assert counts(path, "indicator") == {"Physical Flow": YEAR, "Nomination": YEAR}
    assert {q["indicator"] for q in fake.data_calls()} == {"Nomination"}


def test_added_zone(client: EntsogClient, tmp_path: Path) -> None:
    """This function checks that an added zone gets its history, however its key is written."""
    path = tmp_path / "zones.csv"
    client.update_csv(path, "aggregated", start="2024", end="2024-12-31", zones="ES")
    client.update_csv(path, "aggregated", end="2024-12-31", zones=["es---", "fr"])
    assert counts(path, "bz_key") == {"ES---------": YEAR, "FR----------": YEAR}


def test_explicit_start_wins(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that a start given by the user is the only one asked for."""
    path = tmp_path / "flows.csv"
    client.update_csv(path, "operational", start="2024", point_directions=[ONE], **FLOW)
    fake.calls.clear()
    client.update_csv(
        path, "operational", start="2024-12", point_directions=[ONE, TWO], **FLOW
    )
    assert [q["from"] for q in fake.data_calls()] == ["2024-12-01"]


def test_point_without_data(
    client: EntsogClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a point without any data is named in the log on every run."""
    path = tmp_path / "flows.csv"
    client.update_csv(path, "operational", start="2024", points="ITP-90001", **FLOW)
    for _ in range(2):
        caplog.clear()
        points = ["ITP-90001", "ITP-99999"]
        assert client.update_csv(path, "operational", points=points, **FLOW).empty
        warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warned) == 1
        assert "no rows came back for points ITP-99999 from 2024-01-01" in warned[0]


def test_warns_about_unnamed_series(client: EntsogClient, tmp_path: Path) -> None:
    """This function checks that a widened country filter warns, and that following the warning completes the file."""
    path = tmp_path / "zones.csv"
    args: dict[str, Any] = {"end": "2024-12-31", "countries": ["ES", "FR"]}
    client.update_csv(
        path, "aggregated", start="2024", end="2024-12-31", countries="ES"
    )
    with pytest.warns(UserWarning, match="did not hold 1 of the series") as caught:
        client.update_csv(path, "aggregated", **args)
    message = str(caught[0].message)
    assert "Physical Flow / FR----------" in message
    assert "start='2024-01-01'" in message
    assert "--lookback-days 365" in message
    assert Path(caught[0].filename).name == "test_incremental.py"
    assert counts(path, "bz_key") == {"ES---------": YEAR, "FR----------": WINDOW}
    client.update_csv(path, "aggregated", lookback_days=365, **args)
    assert counts(path, "bz_key") == {"ES---------": YEAR, "FR----------": YEAR}


def test_file_of_another_dataset(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that a zone file is refused for point data before any request."""
    path = tmp_path / "zones.csv"
    client.update_csv(path, "aggregated", start="2024", end="2024-12-31", zones="ES")
    written = path.read_bytes()
    fake.calls.clear()
    with pytest.raises(SchemaChangeError, match="lacks the column"):
        client.update_csv(path, "operational", points="ITP-90001", **FLOW)
    assert not fake.calls
    assert path.read_bytes() == written
