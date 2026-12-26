"""This module tests :mod:`pyentsog.frames`: typed frames and the tidy shape, with no network."""

from __future__ import annotations  # For postponed evaluation of annotations

from itertools import pairwise  # For the start and the end of each gas day
from pathlib import Path  # For the stored CSV

import pandas as pd  # For the expected date
import polars as pl  # For checking the polars result
import pytest  # For raises checks

from fakes import (
    ES_EXIT,  # For the Spanish exit point direction
    FR_ENTRY,  # For the French entry point direction
    ArchiveSession,  # For a service that has archived the first gas days
    FakeEntsog,  # For the fake service
    fixture_rows,  # For the rows of a fixture
    record,  # For made-up daily records
    session_client,  # For a client on that service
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


# --------------------------------------------------------------------------- #
# Gas days of daily records
# --------------------------------------------------------------------------- #
# A winter with the clock changes of 31 October 2021 and 27 March 2022.
WINTER = pd.date_range("2021-10-25", "2022-04-05")


# Ranges of gas days that start at 05:00, as seen at Romanian points.
EARLY = [
    ("2021-01-01", "2021-03-27"),
    ("2021-10-31", "2022-03-26"),
    ("2025-10-26", "2025-11-08"),
    ("2025-11-10", "2025-11-23"),
]


def starts(country: str, days: pd.DatetimeIndex = WINTER) -> list[pd.Timestamp]:
    """
    This function returns the local times at which a country's gas days start, one more than ``days``.

    Spain starts at 06:00 local time all year. Romania is reported at 05:00 in
    the ranges of ``EARLY`` and starts at 06:00 otherwise.
    """
    return [
        day
        + pd.Timedelta(
            hours=5
            if country == "RO"
            and any(pd.Timestamp(a) <= day <= pd.Timestamp(z) for a, z in EARLY)
            else 6
        )
        for day in [*days, days[-1] + pd.Timedelta(days=1)]
    ]


@pytest.fixture(params=["RO", "ES"])
def border(request: pytest.FixtureRequest, fake: FakeEntsog) -> str:
    """This function serves the flows of a Romanian or a Spanish operator, valued 0, 1, 2, ... by gas day."""
    operator = f"{request.param}-TSO-9001"
    times = starts(request.param)
    fake.tables["daily"] = [
        record(first, end, number, indicator="Physical Flow", operatorKey=operator)
        for number, (first, end) in enumerate(pairwise(times))
    ]
    return operator


def test_gas_days_over_a_winter(client: EntsogClient, border: str) -> None:
    """This function checks that each flow keeps the gas day the operator wrote, over both clock changes."""
    tidy = client.physical_flows(
        "2021-10-25", "2022-04-05", operators=border, tidy=True
    )
    assert tidy["date"].tolist() == WINTER.tolist()
    assert tidy["value"].tolist() == list(range(len(WINTER)))
    frame = client.physical_flows("2021-10-25", "2022-04-05", operators=border)
    assert frame["gas_day"].tolist() == WINTER.tolist()


@pytest.mark.parametrize(
    "day",
    [
        "2021-10-30",  # the last day of summer time
        "2021-10-31",  # the clock goes back
        "2021-12-15",
        "2022-03-26",  # the last day of winter time
        "2022-03-27",  # the clock goes forward
        "2022-04-01",
    ],
)
def test_one_gas_day_alone(client: EntsogClient, border: str, day: str) -> None:
    """This function checks that a gas day asked for alone gives its own value."""
    tidy = client.physical_flows(day, day, operators=border, tidy=True)
    assert tidy["date"].tolist() == [pd.Timestamp(day)]
    assert tidy["value"].tolist() == [WINTER.get_loc(day)]


@pytest.mark.parametrize(
    ("first", "last"), [("2021-01-01", "2021-04-05"), ("2025-10-20", "2025-11-30")]
)
def test_gas_days_in_other_periods(
    client: EntsogClient, fake: FakeEntsog, first: str, last: str
) -> None:
    """This function checks the other ranges of days that start at 05:00, from the first day asked for."""
    days = pd.date_range(first, last)
    fake.tables["daily"] = [
        record(begin, end, number, indicator="Physical Flow", operatorKey="RO-TSO-9001")
        for number, (begin, end) in enumerate(pairwise(starts("RO", days)))
    ]
    tidy = client.physical_flows(first, last, tidy=True)
    assert tidy["date"].tolist() == days.tolist()
    assert tidy["value"].tolist() == list(range(len(days)))


def test_zone_gas_day_that_starts_early(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that zone data starting at 05:00 keep their gas day."""
    zone = fixture_rows("aggregateddata.json")[0]
    times = {
        "periodFrom": "2021-12-15T05:00:00+01:00",
        "periodTo": "2021-12-16T05:00:00+01:00",
    }
    fake.tables["aggregateddata"] = [{**zone, **times}]
    tidy = client.aggregated_data("2021-12-15", "2021-12-15", tidy=True)
    assert tidy["date"].tolist() == [pd.Timestamp("2021-12-15")]


@pytest.mark.parametrize("ends", [6, 7])
def test_gas_day_that_starts_late(
    client: EntsogClient, fake: FakeEntsog, ends: int
) -> None:
    """This function checks one gas day from 07:00 summer time, which ends at 06:00 or 07:00, among days from 06:00."""
    days = pd.date_range("2024-10-14", "2024-10-22")
    late = pd.Timestamp("2024-10-18")
    six, day = pd.Timedelta(hours=6), pd.Timedelta(days=1)
    fake.tables["daily"] = [
        record(
            date + (pd.Timedelta(hours=7) if date == late else six),
            date + day + (pd.Timedelta(hours=ends) if date == late else six),
            number,
            indicator="Physical Flow",
            operatorKey="RO-TSO-9001",
        )
        for number, date in enumerate(days)
    ]
    assert fake.tables["daily"][4]["periodFrom"] == "2024-10-18T07:00:00+02:00"
    tidy = client.physical_flows("2024-10-14", "2024-10-22", tidy=True)
    assert tidy["date"].tolist() == days.tolist()
    assert tidy["value"].tolist() == list(range(len(days)))
    frame = client.physical_flows("2024-10-14", "2024-10-22")
    assert frame["gas_day"].tolist() == days.tolist()
    # Asked for alone, the late day and both neighbours are one row each.
    for number in (3, 4, 5):
        alone = client.physical_flows(days[number], days[number], tidy=True)
        assert alone["date"].tolist() == [days[number]]
        assert alone["value"].tolist() == [number]


def test_day_that_starts_at_midnight(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that a day from midnight belongs to the gas day under way, as the platform files it."""
    fake.tables["daily"] = [
        record("2021-12-16 00:00", "2021-12-17 00:00", 11.2, indicator="GCV")
    ]
    tidy = client.operational_data("GCV", "2021-12-15", "2021-12-15", tidy=True)
    assert tidy["date"].tolist() == [pd.Timestamp("2021-12-15")]


def test_update_repairs_shifted_days(
    client: EntsogClient, border: str, tmp_path: Path
) -> None:
    """This function checks that an update from before the winter corrects a file dated by version 0.3.0."""
    path = tmp_path / "flows.csv"
    right = client.physical_flows(
        "2021-10-25", "2022-04-05", operators=border, tidy=True
    )
    # Version 0.3.0 dated a day that starts at 05:00 one day early, and the
    # later of the two rows of 30 October stayed.
    shifted = [
        (time - pd.Timedelta(hours=6)).normalize() for time in starts(border[:2])[:-1]
    ]
    old = right.assign(date=shifted)
    old.drop_duplicates("date", keep="last").to_csv(path, index=False)
    client.update_csv(
        path,
        "operational",
        indicators="Physical Flow",
        operators=border,
        start="2021-10-25",
        end="2022-04-05",
    )
    stored = pd.read_csv(path, parse_dates=["date"])
    assert stored["date"].tolist() == WINTER.tolist()
    assert stored["value"].tolist() == right["value"].tolist()


BOTH = ["RO-TSO-0001", "FI-TSO-0003"]


def serve_early_2021(fake: FakeEntsog) -> dict[float, pd.Timestamp]:
    """
    This function serves flows from 20 December 2020 to 5 April 2021 for three operators.

    Only the Romanian one starts gas days at 05:00, and it has a gap of two
    days. Returns the date that version 0.3.0 gave each value.
    """
    days = pd.date_range("2020-12-20", "2021-04-05")
    gap = pd.to_datetime(["2021-02-10", "2021-02-11"])
    dated: dict[float, pd.Timestamp] = {}
    fake.tables["daily"] = []
    for number, operator in enumerate([*BOTH, "ES-TSO-9001"], start=1):
        for n, (begin, end) in enumerate(pairwise(starts(operator[:2], days))):
            if operator == BOTH[0] and days[n] in gap:
                continue
            value = 1000 * number + n
            fields = {"indicator": "Physical Flow", "operatorKey": operator}
            fake.tables["daily"].append(record(begin, end, value, **fields))
            dated[value] = (begin - pd.Timedelta(hours=6)).normalize()
    return dated


def test_shifted_rows_fetched_again(fake: FakeEntsog, tmp_path: Path) -> None:
    """This function checks the changelog's way to correct a file of version 0.3.0, for one that begins before the served days."""
    dated = serve_early_2021(fake)
    path = tmp_path / "flows.csv"
    client = session_client(ArchiveSession(fake, "2020-01-01"))
    right = client.physical_flows("2020-12-20", "2021-04-05", tidy=True)
    # Of two rows of one day the later stayed.
    old = right.assign(date=right["value"].map(dated))
    old = old.drop_duplicates(["date", "operator_key"], keep="last")

    client = session_client(ArchiveSession(fake, "2021-01-01"))
    first = client.physical_flows("2021-01-01", "2021-01-01", operators=BOTH)
    hour = first["period_from"].dt.tz_convert("Europe/Brussels").dt.hour
    early = first.loc[hour.eq(5), "operator_key"]
    assert early.tolist() == [BOTH[0]]
    again = old["operator_key"].isin(BOTH) & old["date"].ge("2021-01-01")
    again |= old["date"].eq("2020-12-31") & old["operator_key"].isin(early)
    old[~again].to_csv(path, index=False)
    client.update_csv(
        path,
        "operational",
        indicators="Physical Flow",
        operators=BOTH,
        start="2021-01-01",
        end="2021-04-05",
    )

    # The Romanian value of 31 December 2020 is lost: that of 1 January took its place.
    lost = right["operator_key"].eq(BOTH[0]) & right["date"].eq("2020-12-31")
    pd.testing.assert_frame_equal(
        pd.read_csv(path, parse_dates=["date"]),
        right[~lost].reset_index(drop=True),
        check_dtype=False,
    )


# --------------------------------------------------------------------------- #
# Records that hold for several gas days
# --------------------------------------------------------------------------- #
@pytest.fixture
def technical(fake: FakeEntsog) -> None:
    """This function serves a technical capacity in four periods that cover 2024."""
    fake.tables["daily"] = [
        record("2023-11-01", "2024-05-01", 224),
        record("2024-05-01", "2024-07-01", 264),
        record("2024-07-01", "2024-11-01", 284),
        record("2024-11-01", "2025-05-01", 225),
    ]


@pytest.mark.usefixtures("technical")
def test_capacity_on_every_gas_day(client: EntsogClient) -> None:
    """This function checks that the tidy shape has a capacity on each gas day it holds, from the first day asked for."""
    tidy = client.capacities("2024", "2024", tidy=True)
    assert tidy["date"].tolist() == pd.date_range("2024", "2024-12-31").tolist()
    assert tidy["date"].dtype == "datetime64[ns]"
    runs = tidy.groupby("value")["date"].agg(["min", "max"])
    assert {v: (f"{a:%m-%d}", f"{z:%m-%d}") for v, a, z in runs.itertuples()} == {
        224: ("01-01", "04-30"),
        264: ("05-01", "06-30"),
        284: ("07-01", "10-31"),
        225: ("11-01", "12-31"),
    }
    one = client.capacities("2024-03-25", "2024-03-25", tidy=True)
    assert one["date"].tolist() == [pd.Timestamp("2024-03-25")]
    assert one["value"].tolist() == [224]


@pytest.mark.usefixtures("technical")
def test_capacity_records_by_default(client: EntsogClient) -> None:
    """This function checks that the default shape keeps one row per record, also one that began before the start."""
    frame = client.capacities("2024", "2024")
    assert frame["gas_day"].dt.strftime("%Y-%m-%d").tolist() == [
        "2023-11-01",
        "2024-05-01",
        "2024-07-01",
        "2024-11-01",
    ]
    assert frame["period_to"].iloc[0] == pd.Timestamp("2024-05-01 04:00", tz="UTC")
    assert len(client.capacities("2024-06", "2024-06")) == 1


@pytest.mark.parametrize(
    ("end", "begin"),
    [
        ("2024-06-10 06:00", "2024-06-10 06:00"),
        ("2024-06-10 00:00", "2024-06-10 06:00"),
        ("2024-06-10 06:00", "2024-06-10 00:00"),
        ("2024-06-10 08:00", "2024-06-10 08:00"),
        ("2024-06-09 21:59:59", "2024-06-10 01:00"),
    ],
)
def test_periods_meet_without_gap_or_overlap(
    client: EntsogClient, fake: FakeEntsog, end: str, begin: str
) -> None:
    """This function checks that a period followed by another ends the gas day before, whatever the hour written."""
    # The first record has the later update, so an overlap would show its value.
    fake.tables["daily"] = [
        record("2024-06-01", end, 1, lastUpdateDateTime="2024-06-20T12:00:00+02:00"),
        record(begin, "2024-07-01", 2, lastUpdateDateTime="2024-06-01T12:00:00+02:00"),
    ]
    tidy = client.capacities("2024-06", "2024-06", tidy=True)
    assert tidy["value"].tolist() == [1] * 9 + [2] * 21
    assert tidy["date"].is_unique


def test_record_without_a_real_end(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that a record that ends in the year 9999 holds on every gas day asked for."""
    fake.tables["daily"] = [record("2024-06-01", "9999-12-31", 1)]
    tidy = client.capacities("2024-06-10", "2024-06-12", tidy=True)
    assert tidy["date"].dt.day.tolist() == [10, 11, 12]
    assert client.capacities("2024-06-10", "2024-06-12")["period_to"].notna().all()


def test_the_latest_record_wins_on_each_day(
    client: EntsogClient, fake: FakeEntsog
) -> None:
    """This function checks that a newer record replaces a long one only on the gas days it holds."""
    fake.tables["daily"] = [
        record("2024-06-01", "2024-06-05", 1),
        record("2024-06-02", "2024-06-04", 2, lastUpdateDateTime="2026-01-01T00:00Z"),
        # An exemption has no value: kept by default, not in the tidy shape.
        record("2024-06-05", "2024-06-08", None),
    ]
    tidy = client.capacities("2024-06-01", "2024-06-30", tidy=True)
    assert tidy["value"].tolist() == [1, 2, 2, 1]
    assert len(client.capacities("2024-06-07", "2024-06-07")) == 1
