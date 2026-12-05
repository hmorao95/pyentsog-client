"""Unit tests for :mod:`pyentsog`.

The tests never touch the network. A small in-memory ENTSOG service, fed with
synthetic answers shaped like the live API's (``tests/fixtures``), mimics the
endpoints' filters, gas-day date semantics and paging; it answers the client
through :meth:`EntsogClient._request` (the single HTTP choke point), or a fake
``requests.Session`` is put underneath that method.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import fire
import pandas as pd
import polars as pl
import pytest
import requests
from wrapkit.http import RateLimitError, Throttle

from pyentsog import (
    CAPACITY_INDICATORS,
    DATASETS,
    INDICATORS,
    RATE_LIMIT,
    ZONE_INDICATORS,
    EntsogClient,
    core,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

FIXTURES = Path(__file__).parent / "fixtures"

ES_EXIT = "ES-TSO-9001ITP-90001exit"
FR_ENTRY = "FR-TSO-9001ITP-90001entry"


def _load(name: str) -> dict[str, Any]:
    """Read one fixture file."""
    return cast("dict[str, Any]", json.loads((FIXTURES / name).read_text("utf-8")))


def _rows(name: str) -> list[dict[str, Any]]:
    """The rows of one fixture file."""
    payload = _load(name)
    key = next(k for k in payload if k != "meta")
    return cast("list[dict[str, Any]]", payload[key])


def _gas_day(period_from: str) -> pd.Timestamp:
    """The gas day of an API period start, as the platform defines it."""
    return (pd.Timestamp(period_from[:19]) - pd.Timedelta(hours=6)).normalize()


# --------------------------------------------------------------------------- #
# A fake ENTSOG service
# --------------------------------------------------------------------------- #
class FakeEntsog:
    """An in-memory stand-in for the ENTSOG endpoints."""

    def __init__(self) -> None:
        """Load the fixtures."""
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.tables: dict[str, list[dict[str, Any]]] = {
            name: _rows(f"{name}.json")
            for name in (
                "operators",
                "balancingzones",
                "connectionpoints",
                "interconnections",
                "operatorpointdirections",
                "aggregateddata",
            )
        }
        self.tables["daily"] = _rows("operationaldatas_day.json") + _rows(
            "operationaldatas_dst.json"
        )
        self.tables["hourly"] = _rows("operationaldatas_hour.json")
        self.tables["interruptions"] = [
            {"periodFrom": f"2024-01-0{i}T06:00:00+01:00", "pointKey": "ITP-90001"}
            for i in range(1, 6)
        ]

    def data_calls(self, endpoint: str = "operationaldatas") -> list[dict[str, str]]:
        """The parameters of the requests to one endpoint so far."""
        return [q for e, q in self.calls if e == endpoint]

    @staticmethod
    def _keep(row: dict[str, Any], query: dict[str, str]) -> bool:
        """Whether a row passes the equality filters of a query."""
        for param, field in (
            ("indicator", "indicator"),
            ("pointKey", "pointKey"),
            ("operatorKey", "operatorKey"),
            ("directionKey", "directionKey"),
            ("bzKey", "bzKey"),
            ("countryKey", "countryKey"),
            ("adjacentSystemsKey", "adjacentSystemsKey"),
        ):
            if param in query and str(row.get(field)) not in query[param].split(","):
                return False
        if "pointDirection" in query:
            key = f"{row.get('operatorKey')}{row.get('pointKey')}{row.get('directionKey')}"
            if key not in query["pointDirection"].split(","):
                return False
        if "hasData" in query:
            return bool(row.get("hasData")) == (query["hasData"] == "1")
        return True

    @staticmethod
    def _dated(row: dict[str, Any], query: dict[str, str]) -> bool:
        """Whether a row's gas day is inside ``from``/``to`` (``to`` exclusive for hours)."""
        if "from" not in query or "to" not in query:
            return True
        day = _gas_day(row["periodFrom"])
        low, high = pd.Timestamp(query["from"]), pd.Timestamp(query["to"])
        if query.get("periodType") == "hour":
            return bool(low <= day < high)
        return bool(low <= day <= high)

    def request(self, endpoint: str, params: Any = ()) -> dict[str, Any] | None:
        """Answer one request like the platform would."""
        query = dict(params)
        self.calls.append((endpoint, query))
        name = (
            ("hourly" if query.get("periodType") == "hour" else "daily")
            if endpoint == "operationaldatas"
            else endpoint
        )
        rows = [
            r
            for r in self.tables.get(name, [])
            if self._keep(r, query) and self._dated(r, query)
        ]
        offset, limit = int(query.get("offset", 0)), int(query.get("limit", 100))
        page = rows[offset : offset + limit]
        if not page:
            return None
        return {"meta": {"count": len(page), "total": len(page)}, endpoint: page}


@pytest.fixture(autouse=True)
def _close_cli_log_handlers() -> Iterator[None]:
    """Remove the handlers a CLI run attached, so no log file stays open."""
    yield
    logger = logging.getLogger("pyentsog")
    for handler in list(logger.handlers):
        if getattr(handler, core._CLI_HANDLER_FLAG, False):
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(logging.NOTSET)


@pytest.fixture
def fake() -> FakeEntsog:
    """The fake service behind the ``client`` fixture."""
    return FakeEntsog()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, fake: FakeEntsog) -> EntsogClient:
    """A cache-free client answered by the fake service."""
    monkeypatch.setattr(
        EntsogClient,
        "_request",
        lambda self, endpoint, params=(): fake.request(endpoint, params),
    )
    return EntsogClient(cache_dir=None, requests_per_second=None)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "snake"),
    [
        ("operatorKey", "operator_key"),
        ("tSOCountry", "tso_country"),
        ("tSOBalancingZone", "tso_balancing_zone"),
        ("eURelationship", "eu_relationship"),
        ("isCAMRelevant", "is_cam_relevant"),
        ("isCamRelevant", "is_cam_relevant"),
        ("tpTsoGCVMin", "tp_tso_gcv_min"),
        (
            "bMHourlyImbalanceToleranceIsApplied",
            "bm_hourly_imbalance_tolerance_is_applied",
        ),
        ("tsoGasQualityURL", "tso_gas_quality_url"),
        ("lastUpdateDateTime", "last_update_date_time"),
        ("validto", "valid_to"),
        ("id", "id"),
    ],
)
def test_snake(raw: str, snake: str) -> None:
    """Field names become snake_case, acronyms kept together."""
    assert core._snake(raw) == snake


def test_indicator_spelling() -> None:
    """Indicators are matched case-insensitively and plural aliases fixed."""
    assert core._indicator(" physical flow ") == "Physical Flow"
    assert core._indicator("FIRM BOOKED") == "Firm Booked"
    assert core._indicator("Nominations") == "Nomination"
    assert core._indicator("nomination/renomination") == "Nomination/Renomination"
    assert core._indicator("Something New") == "Something New"
    assert "Physical Flow" in INDICATORS
    assert set(CAPACITY_INDICATORS) < set(INDICATORS)
    assert ZONE_INDICATORS[0] == "Physical Flow"


def test_indicators_table() -> None:
    """The indicators table lists point and zone indicators with groups."""
    table = EntsogClient.indicators()
    assert list(table.columns) == ["indicator", "dataset", "group"]
    assert len(table) == len(INDICATORS) + len(ZONE_INDICATORS)
    assert set(table["group"]) == {"flow", "capacity", "interruption", "quality", "cmp"}
    flow = table[table["indicator"] == "GCV"].iloc[0]
    assert flow["group"] == "quality"


def test_days_cover_whole_periods(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start and end are inclusive periods; no end means today."""
    day = pd.Timestamp
    assert core._days("2024", "2024") == (day("2024-01-01"), day("2024-12-31"))
    assert core._days("2024-Q2", "2024-Q2") == (day("2024-04-01"), day("2024-06-30"))
    assert core._days("2024-02", "2024-02") == (day("2024-02-01"), day("2024-02-29"))
    assert core._days("2024-01-05", "2024-01-05") == (
        day("2024-01-05"),
        day("2024-01-05"),
    )
    assert core._days("2024-01-05", "2024-01-06T12:00")[1] == day("2024-01-06")
    assert core._days(dt.date(2024, 1, 1), dt.date(2024, 1, 2))[1] == day("2024-01-02")
    first, last = core._days("2020", None)
    assert first == day("2020-01-01")
    assert last == pd.Timestamp.today().normalize()


def test_days_reject_bad_bounds() -> None:
    """A reversed range or an unparsable label is an error."""
    with pytest.raises(ValueError, match="after end"):
        core._days("2024-02", "2024-01")
    with pytest.raises(ValueError, match="Cannot parse"):
        core._days("someday", None)


def test_month_chunks() -> None:
    """Ranges split at calendar months, the last chunk cut at the end."""
    day = pd.Timestamp
    chunks = core._month_chunks(day("2023-12-15"), day("2024-02-10"), 1)
    assert chunks == [
        (day("2023-12-15"), day("2023-12-31")),
        (day("2024-01-01"), day("2024-01-31")),
        (day("2024-02-01"), day("2024-02-10")),
    ]
    two = core._month_chunks(day("2024-01-10"), day("2024-04-30"), 2)
    assert two == [
        (day("2024-01-10"), day("2024-02-29")),
        (day("2024-03-01"), day("2024-04-30")),
    ]
    assert core._month_chunks(day("2024-01-01"), day("2024-01-01"), 1) == [
        (day("2024-01-01"), day("2024-01-01"))
    ]


def test_small_helpers() -> None:
    """Lists, keys, directions, no-data answers and page sizes."""
    assert core._as_list(None) == []
    assert core._as_list("ES-TSO-9001ITP-90001exit") == ["ES-TSO-9001ITP-90001exit"]
    assert core._as_list(pd.Series(["a ", None, "", "b"])) == ["a", "b"]
    assert core._as_list(pd.Series(["x", pd.NA], dtype="string")) == ["x"]
    assert core._as_list([1, float("nan"), [2], [3, 4]]) == ["1", "[2]", "[3, 4]"]
    assert core._strip_key("fr----------") == "FR"
    assert core._direction(None) is None
    assert core._direction(" Exit ") == "exit"
    with pytest.raises(ValueError, match="entry"):
        core._direction("out")
    assert core._is_no_data({"message": "No result found"})
    assert not core._is_no_data({"message": "other"})
    assert not core._is_no_data(["No result found"])
    assert core._page_size({"meta": {"total": "7"}}, 3) == 7
    assert core._page_size({"meta": {"total": "x"}}, 3) == 3
    assert core._page_size({"meta": {}}, 3) == 3
    assert core._page_size({}, 3) == 3


def test_records() -> None:
    """The row list is found under any key; odd answers are errors."""
    assert core._records({"meta": {}, "rows": [{"a": 1}, "junk"]}, "x") == [{"a": 1}]
    assert core._records({"message": "No result found"}, "x") == []
    with pytest.raises(RuntimeError, match="Unexpected answer for x"):
        core._records({"meta": {}, "rows": {}}, "x")


def test_dataset_lookup() -> None:
    """Datasets resolve by key, ignoring case."""
    assert core._dataset(" Operational ").endpoint == "operationaldatas"
    assert DATASETS["aggregated"].endpoint == "aggregateddata"
    with pytest.raises(ValueError, match="Unknown dataset"):
        core._dataset("tariffs")


# --------------------------------------------------------------------------- #
# Reference data
# --------------------------------------------------------------------------- #
def test_operators(client: EntsogClient, fake: FakeEntsog) -> None:
    """Operators come back curated and snake_case, filtered by country."""
    frame = client.operators()
    assert list(frame.columns) == [
        c for c in core._OPERATOR_COLUMNS if c in frame.columns
    ]
    assert "tso_long_name" not in frame.columns
    assert len(frame) == 3
    spain = client.operators("es")
    assert spain["operator_key"].tolist() == ["ES-TSO-9001"]
    full = client.operators(full=True)
    assert "bm_hourly_imbalance_tolerance_is_applied" in full.columns
    assert fake.calls[0] == ("operators", {"limit": "5000", "offset": "0"})


def test_balancing_zones_and_points(client: EntsogClient) -> None:
    """Zones and connection points keep their main columns."""
    zones = client.balancing_zones()
    assert zones.columns[0] == "bz_key"
    assert "tp_map_x" not in zones.columns
    assert "tp_map_x" in client.balancing_zones(full=True).columns
    points = client.connection_points()
    assert set(points["point_key"]) == {"ITP-90001", "ITP-90002"}
    assert "is_cross_border" in points.columns


def test_interconnections(client: EntsogClient) -> None:
    """Interconnections carry point-direction keys and filter by zone and country."""
    every = client.interconnections()
    assert len(every) == 5
    es_fr = client.interconnections(from_zone="es", to_zone="FR")
    assert es_fr["from_point_direction"].tolist() == [ES_EXIT]
    assert es_fr["to_point_direction"].tolist() == [FR_ENTRY]
    back = client.interconnections(from_country="FR", to_country="ES")
    assert back["from_point_direction"].tolist() == ["FR-TSO-9001ITP-90001exit"]
    spain = client.interconnections(country="ES")
    assert len(spain) == 4
    assert client.interconnections(country="PT")["point_key"].tolist() == [
        "ITP-90002",
        "DIS-90001",
    ]
    # A side that does not exist gives a missing key, not "None..." text.
    dis = every[every["point_key"] == "DIS-90001"].iloc[0]
    assert pd.isna(dis["to_point_direction"])
    assert "valid_to" in every.columns
    assert "last_update_date_time" in client.interconnections(full=True).columns


def test_point_directions(client: EntsogClient, fake: FakeEntsog) -> None:
    """Point directions send their filters and build the key column."""
    frame = client.point_directions("ES-TSO-9001", "ITP-90001", has_data=True)
    assert fake.calls[-1][1] == {
        "operatorKey": "ES-TSO-9001",
        "pointKey": "ITP-90001",
        "hasData": "1",
        "limit": "5000",
        "offset": "0",
    }
    assert frame["point_direction"].tolist() == [
        "ES-TSO-9001ITP-90001entry",
        "ES-TSO-9001ITP-90001exit",
    ]
    assert {"tso_country", "eu_relationship"} <= set(frame.columns)
    assert client.point_directions(has_data=False).empty
    assert fake.calls[-1][1]["hasData"] == "0"
    assert len(client.point_directions()) == 4


def test_zone_keys(client: EntsogClient) -> None:
    """Zones given loosely resolve to their padded keys."""
    assert client._zone_keys(None) == []
    assert client._zone_keys(["es", "FR----------", "de-the"]) == [
        "ES---------",
        "FR----------",
        "DE-THE-----",
    ]
    with pytest.raises(ValueError, match="Unknown balancing zone 'XX'"):
        client._zone_keys("XX")


# --------------------------------------------------------------------------- #
# Point data
# --------------------------------------------------------------------------- #
def test_operational_data_daily(client: EntsogClient, fake: FakeEntsog) -> None:
    """Daily point data: typed, sorted, with gas days and the query sent."""
    frame = client.operational_data(
        "physical flow", "2024-01-01", "2024-01-03", [ES_EXIT, FR_ENTRY]
    )
    assert fake.data_calls() == [
        {
            "indicator": "Physical Flow",
            "pointDirection": f"{ES_EXIT},{FR_ENTRY}",
            "periodType": "day",
            "from": "2024-01-01",
            "to": "2024-01-03",
            "limit": "5000",
            "offset": "0",
        }
    ]
    assert len(frame) == 6
    assert frame.columns[0] == "gas_day"
    assert frame["operator_key"].tolist() == ["ES-TSO-9001"] * 3 + ["FR-TSO-9001"] * 3
    assert frame["gas_day"].dt.day.tolist() == [1, 2, 3, 1, 2, 3]
    assert str(frame["period_from"].dt.tz) == "UTC"
    assert frame["period_from"].iloc[0] == pd.Timestamp("2024-01-01T05:00", tz="UTC")
    assert frame["value"].dtype == "float64"
    assert frame["value"].iloc[0] == pytest.approx(512340.0)
    assert "is_cam_relevant" in frame.columns


def test_operational_data_tidy(client: EntsogClient) -> None:
    """The tidy shape has the gas day as date and the shared columns."""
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


def test_operational_data_chunks_by_month(
    client: EntsogClient, fake: FakeEntsog
) -> None:
    """A long range is fetched month by month; empty months are fine."""
    frame = client.operational_data(
        "Physical Flow", "2023-10-29", "2024-01-03", points="ITP-90001"
    )
    calls = fake.data_calls()
    assert [(c["from"], c["to"]) for c in calls] == [
        ("2023-10-29", "2023-10-31"),
        ("2023-11-01", "2023-11-30"),
        ("2023-12-01", "2023-12-31"),
        ("2024-01-01", "2024-01-03"),
    ]
    assert calls[0]["pointKey"] == "ITP-90001"
    # The stray one-hour record of 29 October is kept in the default frame...
    assert len(frame) == 8
    assert frame["value"].isna().sum() == 1
    # ...and dropped from the tidy shape, leaving one row per key.
    tidy = client.operational_data(
        "Physical Flow", "2023-10-29", "2023-10-29", points="ITP-90001", tidy=True
    )
    assert tidy["value"].tolist() == [120345678.0]


def test_operational_data_hourly(client: EntsogClient, fake: FakeEntsog) -> None:
    """Hourly data asks for one day more and dates hours in UTC."""
    frame = client.operational_data(
        "Physical Flow", "2024-01-01", "2024-01-01", ES_EXIT, period_type="hour"
    )
    call = fake.data_calls()[-1]
    assert (call["periodType"], call["from"], call["to"]) == (
        "hour",
        "2024-01-01",
        "2024-01-02",
    )
    assert len(frame) == 4
    assert set(frame["gas_day"]) == {pd.Timestamp("2024-01-01")}
    tidy = client.operational_data(
        "Physical Flow",
        "2024-01-01",
        "2024-01-02",
        ES_EXIT,
        period_type="hour",
        tidy=True,
    )
    assert tidy["date"].tolist() == [
        pd.Timestamp("2024-01-01T05:00"),
        pd.Timestamp("2024-01-01T22:00"),
        pd.Timestamp("2024-01-01T23:00"),
        pd.Timestamp("2024-01-02T04:00"),
        pd.Timestamp("2024-01-02T05:00"),
    ]
    assert set(tidy["unit"]) == {"kWh/h"}


def test_operational_data_dedupes_and_cuts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows repeated across chunks or outside the asked days are dropped."""
    rows = _rows("operationaldatas_day.json")
    monkeypatch.setattr(
        EntsogClient,
        "_request",
        lambda self, endpoint, params=(): {"meta": {"total": 6}, "x": rows},
    )
    client = EntsogClient(cache_dir=None, requests_per_second=None)
    frame = client.operational_data("Physical Flow", "2023-12-31", "2024-01-02")
    # Two chunks answered the same six rows; the 3 January ones are cut.
    assert len(frame) == 4
    assert frame["gas_day"].max() == pd.Timestamp("2024-01-02")


def test_operational_data_filters_and_errors(
    client: EntsogClient, fake: FakeEntsog
) -> None:
    """Operators and direction reach the query; bad arguments are errors."""
    frame = client.operational_data(
        ["Allocation", "allocation"],
        "2024-01-01",
        "2024-01-01",
        operators="ES-TSO-9001",
        direction="EXIT",
    )
    assert frame.empty
    assert "gas_day" in frame.columns
    call = fake.data_calls()[-1]
    assert call["indicator"] == "Allocation"
    assert (call["operatorKey"], call["directionKey"]) == ("ES-TSO-9001", "exit")
    assert client.operational_data(
        "Allocation", "2024-01-01", "2024-01-01", tidy=True
    ).empty
    with pytest.raises(ValueError, match="at least one indicator"):
        client.operational_data([], "2024-01-01")
    with pytest.raises(ValueError, match="period_type"):
        client.operational_data("GCV", "2024-01-01", period_type=cast("Any", "week"))
    with pytest.raises(ValueError, match="direction"):
        client.operational_data("GCV", "2024-01-01", direction="up")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("point_directions", []),
        ("point_directions", pd.Series([], dtype="string")),
        ("point_directions", pd.Series([pd.NA, pd.NA], dtype="string")),
        ("points", ""),
        ("operators", [None, float("nan")]),
    ],
)
def test_operational_data_refuses_empty_filters(
    client: EntsogClient, fake: FakeEntsog, name: str, value: Any
) -> None:
    """A point filter given but empty raises instead of querying all of Europe."""
    with pytest.raises(ValueError, match=f"{name} was given but holds no value"):
        client.physical_flows("2024-01-01", "2024-01-02", **{name: value})
    assert not fake.data_calls()


def test_operational_data_refuses_an_empty_interconnection_column(
    client: EntsogClient, fake: FakeEntsog
) -> None:
    """A column of interconnections() with no keys left is refused."""
    every = client.interconnections()
    none = every[every["point_key"] == "DIS-90001"]["to_point_direction"]
    with pytest.raises(ValueError, match="point_directions was given"):
        client.physical_flows("2024-01-01", "2024-01-01", point_directions=none)
    assert not fake.data_calls()


def test_physical_flows_and_capacities(client: EntsogClient, fake: FakeEntsog) -> None:
    """The helpers send their indicators."""
    flows = client.physical_flows("2024-01-01", "2024-01-03", ES_EXIT, as_polars=True)
    assert isinstance(flows, pl.DataFrame)
    assert flows.height == 3
    client.capacities("2024-01-01", "2024-01-03", FR_ENTRY)
    assert fake.data_calls()[-1]["indicator"] == ",".join(CAPACITY_INDICATORS)
    client.capacities("2024-01-01", "2024-01-01", indicators="firm technical")
    assert fake.data_calls()[-1]["indicator"] == "Firm Technical"
    tidy = client.capacities("2024-01-01", "2024-01-01", as_polars=True, tidy=True)
    assert isinstance(tidy, pl.DataFrame)


def test_operational_data_polars(client: EntsogClient) -> None:
    """as_polars returns polars, tidy or not."""
    frame = client.operational_data(
        "Physical Flow", "2024-01-01", "2024-01-03", FR_ENTRY, tidy=True, as_polars=True
    )
    assert isinstance(frame, pl.DataFrame)
    assert frame.columns[0] == "date"


def test_polars_missing_gives_hint(
    client: EntsogClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without polars, as_polars explains how to install it."""
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(ImportError, match=r"entsog-api\[polars\]"):
        client.physical_flows("2024-01-01", "2024-01-01", ES_EXIT, as_polars=True)


# --------------------------------------------------------------------------- #
# Zone data
# --------------------------------------------------------------------------- #
def test_aggregated_data(client: EntsogClient, fake: FakeEntsog) -> None:
    """Zone data resolves zones and sends its filters."""
    frame = client.aggregated_data(
        "2024-01-01",
        "2024-01-01",
        zones="ES",
        countries="es",
        operators="ES-TSO-9001",
        direction="exit",
        adjacent_systems="TransmissionFR----------",
        indicators="physical flow",
    )
    call = fake.data_calls("aggregateddata")[-1]
    assert call == {
        "indicator": "Physical Flow",
        "bzKey": "ES---------",
        "countryKey": "ES",
        "operatorKey": "ES-TSO-9001",
        "adjacentSystemsKey": "TransmissionFR----------",
        "directionKey": "exit",
        "periodType": "day",
        "from": "2024-01-01",
        "to": "2024-01-01",
        "limit": "5000",
        "offset": "0",
    }
    assert frame["value"].tolist() == [512340.0]
    assert frame["gas_day"].iloc[0] == pd.Timestamp("2024-01-01")
    assert frame["count_point_presents"].iloc[0] == "1"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("zones", []),
        ("countries", ""),
        ("operators", pd.Series([pd.NA], dtype="string")),
        ("adjacent_systems", []),
    ],
)
def test_aggregated_data_refuses_empty_filters(
    client: EntsogClient, fake: FakeEntsog, name: str, value: Any
) -> None:
    """A zone-data filter given but empty raises instead of querying all of Europe."""
    with pytest.raises(ValueError, match=f"{name} was given but holds no value"):
        client.aggregated_data("2024-01-01", "2024-01-01", **{name: value})
    assert not fake.data_calls("aggregateddata")


def test_cli_refuses_empty_filters(cli: Any, fake: FakeEntsog) -> None:
    """A CLI filter of separators only is an error, not an unfiltered query."""
    with pytest.raises(ValueError, match="zones was given but holds no value"):
        fire.Fire(
            cli,
            command=["aggregated-data", "--start", "2024-01-01", "--zones", ";"],
        )
    assert not fake.data_calls("aggregateddata")


def test_aggregated_data_tidy(client: EntsogClient) -> None:
    """Zone data in the tidy shape, sorted by its dimensions."""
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
# Generic endpoint and paging
# --------------------------------------------------------------------------- #
def test_query(client: EntsogClient, fake: FakeEntsog) -> None:
    """Any endpoint is read into a snake_case frame."""
    frame = client.query(
        "/Interruptions/",
        {"pointKey": "ITP-90001", "lang": ["en", "fr"], "page": 1, "skip": None},
    )
    assert list(frame.columns) == ["period_from", "point_key"]
    assert len(frame) == 5
    endpoint, call = fake.calls[-1]
    assert endpoint == "interruptions"
    assert (call["lang"], call["page"]) == ("en,fr", "1")
    assert "skip" not in call
    assert len(client.query("interruptions", max_rows=2)) == 2
    assert client.query("nothinghere").empty


def test_query_rejects_bad_arguments(client: EntsogClient) -> None:
    """Malformed endpoints, manual paging and bad max_rows are errors."""
    with pytest.raises(ValueError, match="plain name"):
        client.query("operationaldatas.csv")
    with pytest.raises(ValueError, match="max_rows"):
        client.query("interruptions", {"limit": 5})
    with pytest.raises(ValueError, match="at least 1"):
        client.query("interruptions", max_rows=0)


def test_paging_follows_the_raw_total(monkeypatch: pytest.MonkeyPatch) -> None:
    """A short page with a full raw total does not end the paging."""
    monkeypatch.setattr(core, "_PAGE_SIZE", 3)
    pages = [
        {"meta": {"count": 2, "total": 3}, "x": [{"id": 1}, {"id": 2}]},
        {"meta": {"count": 3, "total": 3}, "x": [{"id": 3}, {"id": 4}, {"id": 5}]},
        {"meta": {"count": 1, "total": 2}, "x": [{"id": 6}]},
    ]
    seen: list[dict[str, str]] = []

    def answer(self: EntsogClient, endpoint: str, params: Any = ()) -> Any:
        seen.append(dict(params))
        return pages[len(seen) - 1]

    monkeypatch.setattr(EntsogClient, "_request", answer)
    client = EntsogClient(cache_dir=None)
    rows = client._rows("x", [("a", "b")])
    assert [r["id"] for r in rows] == [1, 2, 3, 4, 5, 6]
    assert [p["offset"] for p in seen] == ["0", "3", "6"]
    seen.clear()
    assert len(client._rows("x", max_rows=4)) == 4
    assert [p["limit"] for p in seen] == ["3", "2"]


# --------------------------------------------------------------------------- #
# HTTP layer and cache
# --------------------------------------------------------------------------- #
class FakeResponse:
    """A minimal stand-in for :class:`requests.Response`."""

    def __init__(self, status: int, body: Any = None, text: str = "") -> None:
        """Set up the fake."""
        self.status_code = status
        self._body = body
        self.text = text if body is None else json.dumps(body)
        self.reason = "Reason"
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        """Return the decoded body, or fail like a non-JSON answer."""
        if self._body is None:
            msg = "not JSON"
            raise ValueError(msg)
        return self._body


class FakeSession:
    """Answers GETs from a queue of responses and records the calls."""

    def __init__(self, *responses: FakeResponse) -> None:
        """Set up the fake."""
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """Return the next queued response."""
        self.calls.append({"url": url, **kwargs})
        return self.responses.pop(0)


def _session_client(
    session: FakeSession, tmp_path: Path | None = None, **kwargs: Any
) -> EntsogClient:
    """Build a client on a fake session (the test's sleeps are recorded)."""
    return EntsogClient(
        cache_dir=tmp_path,
        requests_per_second=None,
        session=cast("requests.Session", session),
        **kwargs,
    )


_HEAVY_PAGE = """<!DOCTYPE html><html><head><title>500 Internal Server Error</title>
<style>p { color: red; }</style></head><body><div class="container">
<h1>500 Internal Server Error</h1>
<p class="description">
    Please adjust your API queries to improve efficiency.
</p><ul><li>Use the <code>pointDirection</code> parameter.</li></ul>
</div></body></html>"""


def test_request_caches_answers(tmp_path: Path) -> None:
    """Answers, "No result found" included, are cached on disk."""
    session = FakeSession(
        FakeResponse(200, {"meta": {}, "x": [{"a": 1}]}),
        FakeResponse(404, {"message": "No result found"}),
    )
    client = _session_client(session, tmp_path)
    params = [("limit", "5")]
    assert client._request("operators", params) == {"meta": {}, "x": [{"a": 1}]}
    call = session.calls[0]
    assert call["url"] == "https://transparency.entsog.eu/api/v1/operators"
    assert call["params"] == params
    assert client._request("operators", [("limit", "6")]) is None
    again = _session_client(session, tmp_path)
    assert again._request("operators", params) == {"meta": {}, "x": [{"a": 1}]}
    assert again._request("operators", [("limit", "6")]) is None
    assert len(session.calls) == 2
    assert len(list(tmp_path.iterdir())) == 2


def test_default_session_and_cache_dir(fake_home: Path) -> None:
    """Default session, cache directory and repr."""
    client = EntsogClient()
    assert client.cache_dir == fake_home / ".cache" / "pyentsog"
    assert "entsog-api" in str(client.session.headers["User-Agent"])
    assert repr(client).endswith("chunk_months=1)")
    with pytest.raises(ValueError, match="chunk_months"):
        EntsogClient(chunk_months=0)


def test_http_errors_are_short() -> None:
    """Error answers become one-line messages."""
    session = FakeSession(
        FakeResponse(
            400,
            {
                "type": "x",
                "title": "An error occurred",
                "status": 400,
                "detail": "Bad Request",
            },
        ),
        FakeResponse(500, None, _HEAVY_PAGE),
        FakeResponse(502, None, "plain text"),
        FakeResponse(403, None, ""),
        FakeResponse(400, ["odd"]),
        FakeResponse(400, {"status": 400}),
        FakeResponse(200, None, "<html>maintenance</html>"),
        FakeResponse(200, ["not", "an", "object"]),
    )
    client = _session_client(session, max_retries=0)
    with pytest.raises(
        RuntimeError, match=r"HTTP 400\) for nosuch: An error occurred: Bad Request"
    ):
        client._request("nosuch")
    with pytest.raises(RuntimeError) as heavy:
        client._request("operationaldatas")
    text = str(heavy.value)
    assert "500 Internal Server Error: Please adjust your API queries" in text
    assert "narrow the query" in text
    assert "color" not in text
    with pytest.raises(RuntimeError, match="plain text"):
        client._request("x")
    with pytest.raises(RuntimeError, match=r"HTTP 403.*Reason"):
        client._request("x")
    with pytest.raises(RuntimeError, match=r"\['odd'\]"):
        client._request("x")
    with pytest.raises(RuntimeError, match="'status': 400"):
        client._request("x")
    with pytest.raises(RuntimeError, match="Unexpected answer for x: <html>"):
        client._request("x")
    with pytest.raises(RuntimeError, match="Unexpected answer"):
        client._request("x")


def test_retries_but_not_on_heavy_queries() -> None:
    """503 is retried; the 500 "query too heavy" page is not."""
    session = FakeSession(
        FakeResponse(503, {"message": "busy"}),
        FakeResponse(200, {"meta": {}, "x": []}),
        FakeResponse(500, None, _HEAVY_PAGE),
    )
    client = _session_client(session, max_retries=2)
    assert client._request("x") == {"meta": {}, "x": []}
    assert len(session.calls) == 2
    with pytest.raises(RuntimeError, match="HTTP 500"):
        client._request("y")
    assert len(session.calls) == 3


# --------------------------------------------------------------------------- #
# Request limit
# --------------------------------------------------------------------------- #
def test_rate_limit_default_and_ceiling() -> None:
    """The default rate is the limit; slower is allowed, faster raises."""
    assert RATE_LIMIT.interval == pytest.approx(1.0)
    assert "no published limit" in RATE_LIMIT.source
    assert "Terms_and_Conditions_of_Use.pdf" in RATE_LIMIT.source
    assert EntsogClient(cache_dir=None)._throttle.interval == pytest.approx(1.0)
    for off in (None, 0):
        client = EntsogClient(cache_dir=None, requests_per_second=off)
        assert client._throttle.interval == pytest.approx(1.0)
    slower = EntsogClient(cache_dir=None, requests_per_second=0.5)
    assert slower._throttle.interval == pytest.approx(2.0)
    with pytest.raises(RateLimitError, match="exceeds the provider's limit"):
        EntsogClient(cache_dir=None, requests_per_second=2.0)


def test_every_attempt_and_page_waits(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    """Retries and pages each wait their turn; cache hits do not."""
    monkeypatch.setattr(core, "_PAGE_SIZE", 1)
    retry = FakeResponse(429, {"message": "slow down"})
    retry.headers["Retry-After"] = "7"
    session = FakeSession(
        retry,
        FakeResponse(200, {"meta": {"total": 1}, "x": [{"id": 1}]}),
        FakeResponse(200, {"meta": {"total": 1}, "x": [{"id": 2}]}),
        FakeResponse(404, {"message": "No result found"}),
    )
    turns: list[Throttle] = []
    wait = Throttle.wait

    def counted(self: Throttle) -> None:
        turns.append(self)
        wait(self)

    monkeypatch.setattr(Throttle, "wait", counted)
    client = _session_client(session)
    assert [r["id"] for r in client._rows("x")] == [1, 2]
    assert len(turns) == len(session.calls) == 4
    # Retry-After 7 s is honoured in full, then the throttle spaces each
    # attempt by up to 1 s.
    assert sleeps[0] == pytest.approx(7.0)
    assert len(sleeps) == 4
    assert all(0.5 < s <= 1.0 for s in sleeps[1:])


def test_month_chunks_share_one_budget(sleeps: list[float], tmp_path: Path) -> None:
    """Each month chunk waits; two clients share the budget; hits are free."""
    session = FakeSession(
        *(FakeResponse(404, {"message": "No result found"}) for _ in range(3))
    )
    client = _session_client(session, tmp_path)
    frame = client.operational_data("Physical Flow", "2024-01-01", "2024-02-29")
    assert frame.empty
    assert len(session.calls) == 2
    other = _session_client(session, tmp_path)
    other.operational_data("Physical Flow", "2024-01-01", "2024-02-29")
    assert len(session.calls) == 2  # cache hits: no request, no wait
    other._request("operators")
    assert len(sleeps) == 2
    assert all(0.5 < s <= 1.0 for s in sleeps)


# --------------------------------------------------------------------------- #
# Writers and incremental updates
# --------------------------------------------------------------------------- #
def test_writers(client: EntsogClient, tmp_path: Path) -> None:
    """Each writer fetches and writes its format."""
    args: dict[str, Any] = {
        "indicators": "Physical Flow",
        "start": "2024-01-01",
        "end": "2024-01-03",
    }
    csv = client.to_csv(tmp_path / "f.csv", "operational", **args, as_polars=True)
    assert len(pd.read_csv(csv)) == 6
    xlsx = client.to_excel(tmp_path / "f.xlsx", "operational", **args)
    assert len(pd.read_excel(xlsx)) == 6
    parquet = client.to_parquet(
        tmp_path / "f.parquet", "operational", **args, tidy=True
    )
    assert len(pd.read_parquet(parquet)) == 6
    zones = client.to_json(
        tmp_path / "z.json", "aggregated", start="2024-01-01", end="2024-01-01"
    )
    assert len(json.loads(zones.read_text("utf-8"))) == 4


def test_new_observations(client: EntsogClient, tmp_path: Path) -> None:
    """Only rows missing from (or revised against) the extract are returned."""
    args: dict[str, Any] = {
        "indicators": "Physical Flow",
        "start": "2024-01-01",
        "end": "2024-01-03",
    }
    full = client.operational_data(**args, tidy=True)
    old = full.iloc[:4].copy()
    old.loc[0, "value"] = 1.0
    new = client.new_observations(old, "operational", **args)
    assert len(new) == 3
    assert (
        len(
            client.new_observations(old, "operational", include_revisions=False, **args)
        )
        == 2
    )
    assert (
        len(client.new_observations(tmp_path / "none.csv", "operational", **args)) == 6
    )


def test_update_csv_cycle(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """Create, no-op, then pick up a revision with the look-back window."""
    path = tmp_path / "flows.csv"
    args: dict[str, Any] = {
        "indicators": "Physical Flow",
        "point_directions": [ES_EXIT, FR_ENTRY],
    }
    with pytest.raises(ValueError, match="give a start date"):
        client.update_csv(path, "operational", **args)
    created = client.update_csv(
        path, "operational", start="2024-01-01", end="2024-01-02", **args
    )
    assert len(created) == 4
    stored = pd.read_csv(path)
    assert list(stored.columns)[:2] == ["date", "indicator"]
    # The look-back reaches back 90 days and finds an older day.
    before = len(fake.data_calls())
    older = client.update_csv(path, "operational", end="2024-01-02", **args)
    assert older["date"].tolist() == [pd.Timestamp("2023-10-29")]
    assert fake.data_calls()[before]["from"] == "2023-10-04"
    assert client.update_csv(path, "operational", end="2024-01-02", **args).empty
    # A revision and a new day arrive.
    fake.tables["daily"][1]["value"] = 5
    delta = client.update_csv(path, "operational", end="2024-01-03", **args)
    assert len(delta) == 3
    stored = pd.read_csv(path)
    assert len(stored) == 7
    revised = stored[
        (stored["date"] == "2024-01-02") & (stored["operator_key"] == "ES-TSO-9001")
    ]
    assert revised["value"].tolist() == [5.0]
    # Sorted by the tidy dims, then date.
    assert stored["operator_key"].tolist() == ["ES-TSO-9001"] * 4 + ["FR-TSO-9001"] * 3
    assert stored["date"].iloc[0] == "2023-10-29"


def test_update_csv_zone_data(client: EntsogClient, tmp_path: Path) -> None:
    """Zone data updates on its own keys."""
    path = tmp_path / "zones.csv"
    created = client.update_csv(
        path, "aggregated", start="2024-01-01", end="2024-01-01", zones="ES"
    )
    assert len(created) == 4
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="give a start date"):
        client.update_csv(path, "aggregated", zones="ES")


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
@pytest.fixture
def cli(client: EntsogClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The CLI class, building the fake-backed client, run from ``tmp_path``."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core, "EntsogClient", lambda: client)
    return core._Cli


def test_cli_reference(cli: Any, tmp_path: Path) -> None:
    """Reference commands print tables or write files."""
    assert "Wobbe Index" in fire.Fire(cli, command=["indicators"])
    assert "Alfagas" in fire.Fire(cli, command=["operators", "--country", "ES"])
    assert "bz_eic_code" in fire.Fire(cli, command=["balancing-zones"])
    assert "tp_map_x" in fire.Fire(cli, command=["balancing-zones", "--full"])
    assert "VIP NORTE" in fire.Fire(cli, command=["connection-points"])
    text = fire.Fire(
        cli, command=["interconnections", "--from-zone", "ES", "--to-zone", "FR"]
    )
    assert ES_EXIT in text
    assert "valid_from" not in text
    status = fire.Fire(cli, command=["interconnections", "--out", "ic.csv"])
    assert status == f"Wrote 5 rows -> {Path('outputs') / 'ic.csv'}"
    assert "valid_from" in (tmp_path / "outputs" / "ic.csv").read_text("utf-8")
    text = fire.Fire(
        cli, command=["point-directions", "--point", "ITP-90001", "--has-data"]
    )
    assert FR_ENTRY in text


def test_cli_operational(cli: Any, fake: FakeEntsog, tmp_path: Path) -> None:
    """Point-data commands split their lists and keep the compact columns."""
    text = fire.Fire(
        cli,
        command=[
            "operational-data",
            "Physical Flow;Nomination",
            "2024-01-01",
            "--end",
            "2024-01-03",
            "--point-directions",
            f"{ES_EXIT},{FR_ENTRY}",
        ],
    )
    assert "512340.0" in text
    assert "tso_eic_code" not in text
    call = fake.data_calls()[-1]
    assert call["indicator"] == "Physical Flow,Nomination"
    assert call["pointDirection"] == f"{ES_EXIT},{FR_ENTRY}"
    tidy = fire.Fire(
        cli,
        command=[
            "physical-flows",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--tidy",
        ],
    )
    assert "point_label" in tidy
    fire.Fire(
        cli,
        command=[
            "physical-flows",
            "--start",
            "2024",
            "--points",
            "ITP-90001",
            "--period-type",
            "HOUR",
            "--end",
            "2024-01-01",
            "--out",
            "h.parquet",
        ],
    )
    assert len(pd.read_parquet(tmp_path / "outputs" / "h.parquet")) == 4
    fire.Fire(
        cli, command=["capacities", "--start", "2024-01-01", "--end", "2024-01-01"]
    )
    assert fake.data_calls()[-1]["indicator"] == ",".join(CAPACITY_INDICATORS)
    fire.Fire(
        cli,
        command=[
            "capacities",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--indicators",
            "Firm Booked",
            "--direction",
            "exit",
        ],
    )
    assert fake.data_calls()[-1]["indicator"] == "Firm Booked"


def test_cli_zone_and_query(cli: Any, fake: FakeEntsog) -> None:
    """Zone data and the generic query from the command line."""
    text = fire.Fire(
        cli,
        command=[
            "aggregated-data",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--zones",
            "ES",
        ],
    )
    assert "LNG Terminals" in text
    assert "bz_long" not in text
    tidy = fire.Fire(
        cli,
        command=[
            "aggregated-data",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--tidy",
        ],
    )
    assert "adjacent_systems_key" in tidy
    text = fire.Fire(
        cli,
        command=[
            "query",
            "interruptions",
            "--params",
            "pointKey=ITP-90001;from=2024-01-01",
            "--max-rows",
            "2",
        ],
    )
    assert "ITP-90001" in text
    assert fake.calls[-1][1]["pointKey"] == "ITP-90001"
    assert fake.calls[-1][1]["from"] == "2024-01-01"
    assert "ITP-90001" in fire.Fire(cli, command=["query", "interruptions"])


def test_cli_update_csv(cli: Any, tmp_path: Path, fake: FakeEntsog) -> None:
    """update-csv creates the file, then applies the look-back."""
    command = [
        "update-csv",
        "flows.csv",
        "operational",
        "--indicators",
        "Physical Flow",
        "--point-directions",
        ES_EXIT,
        "--start",
        "2024-01-01",
    ]
    status = fire.Fire(cli, command=command)
    assert status.startswith("Wrote 3 new/revised rows")
    assert (tmp_path / "outputs" / "flows.csv").exists()
    assert fake.data_calls()[0]["from"] == "2024-01-01"
    before = len(fake.data_calls())
    fire.Fire(cli, command=[*command, "--period-type", "day"])
    # On later runs the look-back applies, not --start.
    assert fake.data_calls()[before]["from"] == "2023-10-05"
    with pytest.raises(ValueError, match="--zones do"):
        fire.Fire(cli, command=[*command, "--zones", "ES"])


def test_split_and_period() -> None:
    """Multi-value arguments split on ; or , and period types are checked."""
    assert core._split(None) is None
    assert core._split("a; b,,c") == ["a", "b", "c"]
    assert core._split(("ES", "FR")) == ["ES", "FR"]
    assert core._period(" Day ") == "day"
    assert core._period("hour") == "hour"
    with pytest.raises(ValueError, match="period_type"):
        core._period("week")


def test_main_turns_errors_into_exit_code(
    cli: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expected errors print one line and exit 1."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["entsog-api", "aggregated-data", "--start", "2024", "--zones", "XX"],
    )
    with pytest.raises(SystemExit) as excinfo:
        core.main()
    assert excinfo.value.code == 1
    assert "Error: Unknown balancing zone 'XX'" in capsys.readouterr().err


def test_main_runs_and_logs_to_file(
    cli: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """main() runs a command and writes the log file."""
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "x",
            "physical-flows",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-03",
            "--log-file",
            "run.log",
            "--log-level",
            "info",
        ],
    )
    core.main()
    log = (tmp_path / "outputs" / "run.log").read_text("utf-8")
    assert "operational: fetched 6 rows in 1 chunk(s)" in log


# --------------------------------------------------------------------------- #
# Packaging
# --------------------------------------------------------------------------- #
def test_version_matches_citation() -> None:
    """The version in pyproject.toml and CITATION.cff agree."""
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text("utf-8")
    citation = (root / "CITATION.cff").read_text("utf-8")
    version = pyproject.split('version = "', 1)[1].split('"', 1)[0]
    assert f'version: "{version}"' in citation


# --------------------------------------------------------------------------- #
# Live smoke test (opt in with -m live)
# --------------------------------------------------------------------------- #
@pytest.mark.live
def test_live_pirineos_flows(tmp_path: Path) -> None:
    """VIP Pirineos flows and Spanish zone data from the real API."""
    es_exit = "ES-TSO-0006ITP-00304exit"  # the real key; the fixtures are synthetic
    client = EntsogClient(cache_dir=tmp_path)
    ic = client.interconnections(from_zone="ES", to_zone="FR")
    assert es_exit in set(ic["from_point_direction"])
    flows = client.physical_flows("2024-01-01", "2024-01-03", es_exit, tidy=True)
    assert flows["date"].tolist() == list(pd.date_range("2024-01-01", "2024-01-03"))
    assert set(flows["unit"]) == {"kWh/d"}
    zone = client.aggregated_data(
        "2024-01-01", "2024-01-01", zones="ES", direction="exit", tidy=True
    )
    assert "TransmissionFR----------" in set(zone["adjacent_systems_key"])
