"""This module tests :mod:`pyentsog.incremental` through ``update_csv``: filters added to a stored CSV."""

from __future__ import annotations  # For postponed evaluation of annotations

from pathlib import Path  # For the tmp_path type hints
from typing import Any  # For the keyword arguments passed through

import pandas as pd  # For the made-up days and reading the CSV
import pytest  # For fixtures, expected errors and warnings
from wrapkit.incremental import SchemaChangeError  # For a file of another dataset

from fakes import (
    ArchiveSession,  # For a service that has archived the first gas days
    FakeEntsog,  # For the fake service
    fixture_rows,  # For the rows of a fixture
    record,  # For made-up daily records
    session_client,  # For a client on that service
)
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


def until(fake: FakeEntsog, table: str, field: str, ends: dict[str, str]) -> None:
    """This function drops the served rows of some values after their last gas day."""
    fake.tables[table] = [
        r for r in fake.tables[table] if r["periodFrom"][:10] <= ends.get(r[field], "9")
    ]


def test_late_point(client: EntsogClient, fake: FakeEntsog, tmp_path: Path) -> None:
    """This function checks that a point reported after the window leaves no hole, also next to an added one."""
    path = tmp_path / "flows.csv"
    full = fake.tables["daily"]
    until(fake, "daily", "pointKey", {"ITP-90002": "2024-03-31"})
    client.update_csv(
        path, "operational", start="2024", operators="ES-TSO-9001", **FLOW
    )
    assert counts(path, "point_key") == {"ITP-90001": YEAR, "ITP-90002": 91}
    fake.tables["daily"] = full
    fake.calls.clear()
    both: dict[str, Any] = {
        "indicators": ["Physical Flow", "Nomination"],
        "operators": "ES-TSO-9001",
        "end": "2024-12-31",
    }
    client.update_csv(path, "operational", **both)
    stored = pd.read_csv(path)
    assert stored.groupby(["indicator", "point_key"]).size().tolist() == [YEAR] * 4
    late = [q for q in fake.data_calls() if "pointDirection" in q]
    assert {(q["indicator"], q["pointDirection"]) for q in late} == {
        ("Physical Flow", TWO)
    }
    assert min(q["from"] for q in late) == "2024-03-31"
    assert all("operatorKey" not in q for q in late)
    # Nothing is late any more: only the window's three months, as before.
    fake.calls.clear()
    assert client.update_csv(path, "operational", **both).empty
    assert len(fake.calls) == 3


def test_late_and_closed_points(
    client: EntsogClient,
    fake: FakeEntsog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """This function checks that a closed point is named in the log and does not widen the other requests."""
    monkeypatch.setattr("pyentsog.client._BATCH", 1, raising=False)
    path = tmp_path / "flows.csv"
    row = fake.tables["daily"][0]
    fake.tables["daily"] += days(row, pointKey="ITP-90003", pointLabel="Closed")
    until(fake, "daily", "pointKey", {"ITP-90003": "2024-02-29"})
    full = fake.tables["daily"]
    until(fake, "daily", "pointKey", {"ITP-90002": "2024-08-31"})
    client.update_csv(path, "operational", start="2024", **FLOW)
    fake.tables["daily"] = full
    fake.calls.clear()
    with caplog.at_level("INFO", logger="pyentsog"):
        client.update_csv(path, "operational", **FLOW)
    assert counts(path, "point_key") == {
        "ITP-90001": YEAR,
        "ITP-90002": YEAR,
        "ITP-90003": 60,
    }
    firsts: dict[str | None, str] = {}
    for query in fake.data_calls():
        firsts.setdefault(query.get("pointDirection"), query["from"])
    closed = ONE.replace("90001", "90003")
    assert firsts == {TWO: "2024-08-31", closed: "2024-02-29", None: "2024-10-02"}
    quiet = [m for m in caplog.messages if "no newer rows for" in m]
    assert len(quiet) == 1
    assert "1 series (Physical Flow / " in quiet[0]
    assert "ITP-90003" in quiet[0]
    # A point that is no longer asked for is left alone.
    fake.calls.clear()
    client.update_csv(path, "operational", point_directions=[ONE, TWO], **FLOW)
    assert len(fake.calls) == 3


def test_late_hours(client: EntsogClient, fake: FakeEntsog, tmp_path: Path) -> None:
    """This function checks that hourly data are read again from the gas day of the last hour, not its UTC date."""
    path = tmp_path / "hours.csv"
    hours = pd.date_range("2024-01-01 06:00", periods=240, freq="h", tz="CET")
    full = [
        {
            **fake.tables["daily"][0],
            "pointKey": key,
            "id": f"{key}{hour}",
            "periodType": "hour",
            "periodFrom": hour.isoformat(),
            "periodTo": (hour + pd.Timedelta(hours=1)).isoformat(),
        }
        for key in ("ITP-90001", "ITP-90002")
        for hour in hours
    ]
    # The second point stops at 02:00 UTC on 4 January, in the gas day of the 3rd.
    fake.tables["hourly"] = full[: 240 + 70]
    args: dict[str, Any] = {
        "indicators": "Physical Flow",
        "period_type": "hour",
        "end": "2024-01-10",
    }
    client.update_csv(path, "operational", start="2024", **args)
    assert counts(path, "point_key") == {"ITP-90001": 240, "ITP-90002": 70}
    fake.tables["hourly"] = full
    client.update_csv(path, "operational", lookback_days=2, **args)
    assert counts(path, "point_key") == {"ITP-90001": 240, "ITP-90002": 240}


@pytest.mark.parametrize("zones", [{}, {"zones": ["es", "fr"]}])
def test_late_zone(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path, zones: dict[str, Any]
) -> None:
    """This function checks that a late zone is completed, also when the zone filter is left out."""
    path = tmp_path / "zones.csv"
    full = fake.tables["aggregateddata"]
    until(fake, "aggregateddata", "bzKey", {"FR----------": "2024-03-31"})
    client.update_csv(path, "aggregated", start="2024", end="2024-12-31", **zones)
    fake.tables["aggregateddata"] = full
    client.update_csv(path, "aggregated", end="2024-12-31", **zones)
    assert counts(path, "bz_key") == {"ES---------": YEAR, "FR----------": YEAR}
    first = next(
        q for q in fake.data_calls("aggregateddata") if q["from"] == "2024-03-31"
    )
    assert first.get("bzKey") == ("FR----------" if zones else None)


def test_point_closed_years_ago(
    client: EntsogClient,
    fake: FakeEntsog,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """This function checks that a point closed years ago costs no request, and is complete once it resumes."""
    path = tmp_path / "flows.csv"
    until(fake, "daily", "pointKey", {"ITP-90002": ""})
    base = {**fake.tables["daily"][0], "pointKey": "ITP-90002"}
    old = [
        {
            **base,
            "id": f"old{day}",
            "periodFrom": f"{day:%Y-%m-%d}T06:00:00+01:00",
            "periodTo": f"{day + pd.Timedelta(days=1):%Y-%m-%d}T06:00:00+01:00",
        }
        for day in pd.date_range("2022-12-01", "2024-12-31")
    ]
    open_rows = fake.tables["daily"]
    fake.tables["daily"] = [*open_rows, *old[:31]]
    client.update_csv(path, "operational", start="2022-12", **FLOW)
    assert counts(path, "point_key") == {"ITP-90001": YEAR, "ITP-90002": 31}
    fake.calls.clear()
    with caplog.at_level("INFO", logger="pyentsog"):
        assert client.update_csv(path, "operational", **FLOW).empty
    assert len(fake.calls) == 3
    named = [m for m in caplog.messages if "1 series ended more than a year" in m]
    assert len(named) == 1
    assert "ITP-90002" in named[0]
    # It resumes: the days between its last row and the window come too.
    fake.tables["daily"] = [*open_rows, *old]
    client.update_csv(path, "operational", **FLOW)
    assert counts(path, "point_key") == {"ITP-90001": YEAR, "ITP-90002": len(old)}


# --------------------------------------------------------------------------- #
# Capacities, which hold for several gas days
# --------------------------------------------------------------------------- #
CAPACITY: dict[str, Any] = {"indicators": "Firm Booked", "end": "2024-12-31"}


def booked(first: str, end: str, value: int, **fields: Any) -> dict[str, Any]:
    """This function returns a made-up booked capacity of the French entry point."""
    return record(first, end, value, indicator="Firm Booked", **fields)


def test_revised_capacity(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that a period split by a new booking is revised on the days that changed."""
    path = tmp_path / "capacity.csv"
    fake.tables["daily"] = [
        booked("2023-10-01", "2024-10-01", 5),
        booked("2024-10-01", "2025-10-01", 7),
    ]
    client.update_csv(path, "operational", start="2024", **CAPACITY)
    assert counts(path, "value") == {"5.0": 274, "7.0": 92}
    assert client.update_csv(path, "operational", **CAPACITY).empty
    fake.tables["daily"][1:] = [
        booked("2024-10-01", "2024-12-30", 7),
        booked("2024-12-30", "2025-10-01", 9),
    ]
    delta = client.update_csv(path, "operational", **CAPACITY)
    assert delta["date"].dt.day.tolist() == [30, 31]
    assert counts(path, "value") == {"5.0": 274, "7.0": 90, "9.0": 2}


@pytest.fixture
def first_days(fake: FakeEntsog, tmp_path: Path) -> Path:
    """This function returns a CSV as version 0.3.0 wrote it: each period on its first gas day only."""
    fake.tables["daily"] = [
        booked("2024-01-01", "2024-04-01", 5),
        booked("2024-04-01", "2024-10-10", 6),
        booked("2024-10-10", "2025-10-01", 7),
        booked("2024-12-31", "2025-01-01", 3, pointKey="ITP-90002"),
    ]
    path = tmp_path / "capacity.csv"
    stored = pd.DataFrame(
        {
            "date": ["2024-01-01", "2024-04-01", "2024-10-10", "2024-12-31"],
            "indicator": "Firm Booked",
            "point_key": ["ITP-90001"] * 3 + ["ITP-90002"],
            "point_label": "VIP NORTE",
            "operator_key": "FR-TSO-9001",
            "operator_label": "Alfagas",
            "direction_key": "entry",
            "value": [5.0, 6.0, 7.0, 3.0],
            "unit": "kWh/d",
        }
    )
    stored.to_csv(path, index=False, lineterminator="\n")
    return path


def test_file_with_first_days_only(client: EntsogClient, first_days: Path) -> None:
    """This function checks that a file of version 0.3.0 is not mixed with daily rows, and how to complete it."""
    written = first_days.read_bytes()
    later: dict[str, Any] = {**CAPACITY, "start": "2024-06"}
    for args in (CAPACITY, later):
        with pytest.raises(SchemaChangeError, match="first gas day only") as caught:
            client.update_csv(first_days, "operational", **args)
        assert "lookback_days=365" in str(caught.value)
        assert first_days.read_bytes() == written
    client.update_csv(first_days, "operational", lookback_days=365, **CAPACITY)
    assert counts(first_days, "value") == {"5.0": 91, "6.0": 192, "7.0": 83, "3.0": 1}
    # Complete now, so the next run is an ordinary one.
    assert client.update_csv(first_days, "operational", **CAPACITY).empty


def test_first_days_only_completed_from_the_start(
    client: EntsogClient, first_days: Path
) -> None:
    """This function checks that a start at the file's first day completes a file of version 0.3.0."""
    client.update_csv(first_days, "operational", start="2024", **CAPACITY)
    assert counts(first_days, "point_key") == {"ITP-90001": YEAR, "ITP-90002": 1}


def test_first_days_only_not_completed_in_part(
    client: EntsogClient, first_days: Path
) -> None:
    """This function checks that an update that ends before the last stored day does not complete half of a file of version 0.3.0."""
    written = first_days.read_bytes()
    args: dict[str, Any] = {"indicators": "Firm Booked", "end": "2024-06-30"}
    for more in ({"start": "2024"}, {"lookback_days": 365}):
        with pytest.raises(SchemaChangeError, match="an end of 2024-12-31 or later"):
            client.update_csv(first_days, "operational", **args, **more)
        assert first_days.read_bytes() == written


# --------------------------------------------------------------------------- #
# Gas days that ENTSOG has archived
# --------------------------------------------------------------------------- #
def test_first_days_only_older_than_the_service(
    fake: FakeEntsog, first_days: Path
) -> None:
    """This function checks that a file of version 0.3.0 is not completed in part when its first gas days are archived."""
    client = session_client(ArchiveSession(fake, "2024-06-01"))
    written = first_days.read_bytes()
    with pytest.raises(SchemaChangeError, match="lookback_days=365"):
        client.update_csv(first_days, "operational", **CAPACITY)
    with pytest.raises(SchemaChangeError, match="another file") as caught:
        client.update_csv(first_days, "operational", lookback_days=365, **CAPACITY)
    assert "lookback_days" not in str(caught.value)
    assert first_days.read_bytes() == written


def test_added_point_in_a_file_older_than_the_service(
    client: EntsogClient,
    fake: FakeEntsog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This function checks that an added point gets the gas days still served, and the stored one stays current."""
    path = tmp_path / "flows.csv"
    args: dict[str, Any] = {"indicators": "Physical Flow", "end": "2024-12-20"}
    client.update_csv(path, "operational", start="2024", point_directions=[ONE], **args)
    monkeypatch.undo()
    later = session_client(ArchiveSession(fake, "2024-04-01"))
    with pytest.warns(UserWarning, match="as archived") as caught:
        later.update_csv(path, "operational", point_directions=[ONE, TWO], **FLOW)
    assert len(caught) == 1
    text = str(caught[0].message)
    assert "from 2024-01-01 to 2024-03-31" in text
    assert "ITP-90002" in text
    assert Path(caught[0].filename).name == "test_incremental.py"
    assert counts(path, "point_key") == {"ITP-90001": YEAR, "ITP-90002": 275}


def test_value_without_data_in_a_file_older_than_the_service(
    client: EntsogClient,
    fake: FakeEntsog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This function checks that an indicator without data does not stop the updates of an old file."""
    path = tmp_path / "flows.csv"
    args: dict[str, Any] = {
        "indicators": ["Physical Flow", "Allocation"],
        "point_directions": [ONE],
    }
    client.update_csv(path, "operational", start="2024", end="2024-12-20", **args)
    monkeypatch.undo()
    later = session_client(ArchiveSession(fake, "2024-04-01"))
    with pytest.warns(UserWarning, match="indicators Allocation"):
        later.update_csv(path, "operational", end="2024-12-31", **args)
    assert counts(path, "indicator") == {"Physical Flow": YEAR}


def test_late_point_in_a_file_older_than_the_service(
    client: EntsogClient,
    fake: FakeEntsog,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This function checks that a point reported again after its last gas days were archived is caught up from there."""
    path = tmp_path / "flows.csv"
    full = fake.tables["daily"]
    until(fake, "daily", "pointKey", {"ITP-90002": "2024-02-29"})
    client.update_csv(path, "operational", start="2024", **FLOW)
    fake.tables["daily"] = full
    monkeypatch.undo()
    later = session_client(ArchiveSession(fake, "2024-04-01"))
    with pytest.warns(UserWarning, match="from 2024-02-29 to 2024-03-31"):
        later.update_csv(path, "operational", **FLOW)
    assert counts(path, "point_key") == {"ITP-90001": YEAR, "ITP-90002": 60 + 275}


def test_archived_start(fake: FakeEntsog, tmp_path: Path) -> None:
    """This function checks that a start the service no longer has is an error that says to give a later one."""
    client = session_client(ArchiveSession(fake, "2024-04-01"))
    with pytest.raises(RuntimeError, match=r"archived.*give a later start"):
        client.physical_flows("2024", "2024", ONE)
    path = tmp_path / "flows.csv"
    client.update_csv(path, "operational", start="2024-04", **FLOW)
    written = path.read_bytes()
    with pytest.raises(RuntimeError, match="give a later start"):
        client.update_csv(path, "operational", start="2024", **FLOW)
    # Nothing at all is left of the window: there is nothing to go on with.
    client = session_client(ArchiveSession(fake, "2025-01-01"))
    with pytest.raises(RuntimeError, match="give a later start"):
        client.update_csv(path, "operational", **FLOW)
    assert path.read_bytes() == written


# --------------------------------------------------------------------------- #
# Capacities published ahead
# --------------------------------------------------------------------------- #
def test_future_end_keeps_the_present_fresh(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that the look-back counts from today when the file reaches into the future."""
    today = pd.Timestamp.today().normalize()

    def day(offset: int) -> str:
        return f"{today + pd.Timedelta(days=offset):%Y-%m-%d}"

    def serve(flow: int, capacity: int) -> None:
        fake.tables["daily"] = [
            *(
                record(day(n), day(n + 1), flow, indicator="Physical Flow")
                for n in range(-60, -2)
            ),
            booked(day(-60), day(20), 5),
            booked(day(20), day(40), capacity),
            booked(day(40), day(400), 5),
        ]

    path = tmp_path / "point.csv"
    args: dict[str, Any] = {"indicators": ["Physical Flow", "Firm Booked"]}
    serve(100, 6)
    client.update_csv(path, "operational", start=day(-60), end=day(300), **args)
    serve(101, 7)
    client.update_csv(path, "operational", end=day(300), **args)
    assert counts(path, "value") == {"5.0": 361 - 20, "101.0": 58, "7.0": 20}
    # An update without an end, up to today, works on such a file too.
    serve(102, 8)
    client.update_csv(path, "operational", **args)
    assert counts(path, "value") == {"5.0": 361 - 20, "102.0": 58, "7.0": 20}


def test_look_back_stops_at_the_first_date(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that a second, identical update adds no rows from before the file begins."""
    path = tmp_path / "flows.csv"
    client.update_csv(path, "operational", start="2024-12-10", **FLOW)
    written = path.read_bytes()
    assert client.update_csv(path, "operational", **FLOW).empty
    assert path.read_bytes() == written
    assert fake.data_calls()[-1]["from"] == "2024-12-10"
    # An earlier start still goes further back.
    client.update_csv(path, "operational", start="2024-12-01", **FLOW)
    assert pd.read_csv(path)["date"].min() == "2024-12-01"


def test_file_of_future_days_only(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that an update without an end works on a file that begins after today."""
    today = pd.Timestamp.today().normalize()
    ahead = [f"{today + pd.Timedelta(days=n):%Y-%m-%d}" for n in (10, 20)]
    fake.tables["daily"] = [booked("2024-01-01", ahead[1], 5)]
    path = tmp_path / "capacity.csv"
    args: dict[str, Any] = {"indicators": "Firm Booked"}
    client.update_csv(path, "operational", start=ahead[0], end=ahead[0], **args)
    delta = client.update_csv(path, "operational", **args)
    assert delta["date"].tolist() == [today]


# --------------------------------------------------------------------------- #
# Hourly and daily files
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("stored", "asked"),
    [
        ({"period_type": "hour"}, {}),
        ({"period_type": "hour"}, {"period_type": "day", "start": "2024-01-02"}),
        ({}, {"period_type": "hour"}),
    ],
)
def test_file_of_the_other_period_type(
    client: EntsogClient,
    fake: FakeEntsog,
    tmp_path: Path,
    stored: dict[str, Any],
    asked: dict[str, Any],
) -> None:
    """This function checks that hours and days are not mixed in one file, before any request."""
    path = tmp_path / "flows.csv"
    hours = pd.date_range("2024-01-01 06:00", periods=72, freq="h", tz="CET")
    fake.tables["hourly"] = [
        {
            **fake.tables["daily"][0],
            "id": str(hour),
            "periodType": "hour",
            "periodFrom": hour.isoformat(),
            "periodTo": (hour + pd.Timedelta(hours=1)).isoformat(),
            "unit": "kWh/h",
        }
        for hour in hours
    ]
    args: dict[str, Any] = {
        "indicators": "Physical Flow",
        "point_directions": ONE,
        "end": "2024-01-03",
    }
    client.update_csv(path, "operational", start="2024", **args, **stored)
    written = path.read_bytes()
    fake.calls.clear()
    kind = stored.get("period_type", "day")
    with pytest.raises(SchemaChangeError, match=f"period_type='{kind}'"):
        client.update_csv(path, "operational", **args, **asked)
    assert not fake.calls
    assert path.read_bytes() == written
    assert client.update_csv(path, "operational", **args, **stored).empty
