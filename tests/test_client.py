"""This module tests :mod:`pyentsog.client`; the network is faked throughout."""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For reading back JSON output
import sys  # For hiding polars from imports
from pathlib import Path  # For the temporary output paths
from typing import Any, cast  # For loose types and a deliberately bad argument

import pandas as pd  # For the expected timestamps and NA checks
import polars as pl  # For checking the polars results
import pytest  # For fixtures, raises checks and approx
from wrapkit.http import RateLimitError, Throttle  # For limit errors and throttle waits
from wrapkit.incremental import SchemaChangeError  # For the shape-change error
from wrapkit.testing import FakeSession as WrapkitSession  # For a caller's own session

from fakes import (
    ES_EXIT,  # For the Spanish exit point direction
    FR_ENTRY,  # For the French entry point direction
    HEAVY_PAGE,  # For the query-too-heavy error page
    FakeEntsog,  # For the fake service
    FakeResponse,  # For queued fake answers
    FakeSession,  # For a session answering from a queue
    fixture_rows,  # For the rows of a fixture
    session_client,  # For a client on a fake session
)
from pyentsog import (
    CAPACITY_INDICATORS,  # For the default capacity indicators
    RATE_LIMIT,  # For checking the published limit
    EntsogClient,  # For the client under test
    frames,  # For the curated operator columns
)
from pyentsog import client as entsog_client  # For patching the page size


# --------------------------------------------------------------------------- #
# Reference data
# --------------------------------------------------------------------------- #
def test_operators(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that operators come back curated and snake_case, filtered by country."""
    frame = client.operators()
    assert list(frame.columns) == [
        c for c in frames._OPERATOR_COLUMNS if c in frame.columns
    ]
    assert "tso_long_name" not in frame.columns
    assert len(frame) == 3
    spain = client.operators("es")
    assert spain["operator_key"].tolist() == ["ES-TSO-9001"]
    full = client.operators(full=True)
    assert "bm_hourly_imbalance_tolerance_is_applied" in full.columns
    assert fake.calls[0] == ("operators", {"limit": "5000", "offset": "0"})


def test_balancing_zones_and_points(client: EntsogClient) -> None:
    """This function checks that zones and connection points keep their main columns."""
    zones = client.balancing_zones()
    assert zones.columns[0] == "bz_key"
    assert "tp_map_x" not in zones.columns
    assert "tp_map_x" in client.balancing_zones(full=True).columns
    points = client.connection_points()
    assert set(points["point_key"]) == {"ITP-90001", "ITP-90002"}
    assert "is_cross_border" in points.columns


def test_interconnections(client: EntsogClient) -> None:
    """This function checks that interconnections carry point-direction keys and filter by zone and country."""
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
    """This function checks that point directions send their filters and build the key column."""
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
    """This function checks that zones given loosely resolve to their padded keys."""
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
    """This function checks that daily point data is typed and sorted, with gas days and the query sent."""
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


def test_operational_data_chunks_by_month(
    client: EntsogClient, fake: FakeEntsog
) -> None:
    """This function checks that a long range is fetched month by month and empty months are fine."""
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
    """This function checks that hourly data asks for one day more and dates hours in UTC."""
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
    """This function checks that rows repeated across chunks or outside the asked days are dropped."""
    rows = fixture_rows("operationaldatas_day.json")
    monkeypatch.setattr(
        EntsogClient,
        "_request",
        lambda self, endpoint, params=(): {"meta": {"total": 6}, "x": rows},
    )
    client = EntsogClient(requests_per_second=None)
    frame = client.operational_data("Physical Flow", "2023-12-31", "2024-01-02")
    # Two chunks answered the same six rows; the 3 January ones are cut.
    assert len(frame) == 4
    assert frame["gas_day"].max() == pd.Timestamp("2024-01-02")


def test_operational_data_filters_and_errors(
    client: EntsogClient, fake: FakeEntsog
) -> None:
    """This function checks that operators and direction reach the query and bad arguments are errors."""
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
    """This function checks that a point filter given but empty raises instead of querying all of Europe."""
    with pytest.raises(ValueError, match=f"{name} was given but holds no value"):
        client.physical_flows("2024-01-01", "2024-01-02", **{name: value})
    assert not fake.data_calls()


def test_operational_data_refuses_an_empty_interconnection_column(
    client: EntsogClient, fake: FakeEntsog
) -> None:
    """This function checks that a column of interconnections() with no keys left is refused."""
    every = client.interconnections()
    none = every[every["point_key"] == "DIS-90001"]["to_point_direction"]
    with pytest.raises(ValueError, match="point_directions was given"):
        client.physical_flows("2024-01-01", "2024-01-01", point_directions=none)
    assert not fake.data_calls()


def test_physical_flows_and_capacities(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that the helpers send their indicators."""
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
    """This function checks that as_polars returns polars, tidy or not."""
    frame = client.operational_data(
        "Physical Flow", "2024-01-01", "2024-01-03", FR_ENTRY, tidy=True, as_polars=True
    )
    assert isinstance(frame, pl.DataFrame)
    assert frame.columns[0] == "date"


def test_exempted_points_to_polars_and_parquet(
    client: EntsogClient, fake: FakeEntsog, tmp_path: Path
) -> None:
    """This function checks that the empty text ENTSOG writes for an exempted point's yes/no fields is a missing value."""
    # One row in three is an exemption, without a value.
    for row in fake.tables["daily"][::3]:
        row.update({"isCmpRelevant": "", "isCamRelevant": None, "value": None})
        del row["isArchived"]
    args: dict[str, Any] = {"start": "2024-01-01", "end": "2024-01-03"}
    frame = client.physical_flows(**args)
    assert frame["is_cmp_relevant"].isna().sum() == 2
    assert frame["is_cmp_relevant"].sum() == 4
    flags = ["is_cmp_relevant", "is_cam_relevant", "is_archived"]
    assert set(frame[flags].dtypes.astype(str)) == {"boolean"}
    polars = client.physical_flows(**args, as_polars=True)
    assert polars["is_cmp_relevant"].null_count() == 2
    path = client.to_parquet(
        tmp_path / "f.parquet", "operational", indicators="Physical Flow", **args
    )
    assert pd.read_parquet(path)["is_cmp_relevant"].isna().sum() == 2


def test_unexpected_yes_no_values_stay(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that a yes/no field with other values comes back as the API sends it."""
    fake.tables["daily"][0]["isCmpRelevant"] = "partly"
    frame = client.physical_flows("2024-01-01", "2024-01-01")
    assert "partly" in frame["is_cmp_relevant"].tolist()


def test_polars_missing_gives_hint(
    client: EntsogClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This function checks that without polars, as_polars explains how to install it."""
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(ImportError, match=r"pyentsog-client\[polars\]"):
        client.physical_flows("2024-01-01", "2024-01-01", ES_EXIT, as_polars=True)


# --------------------------------------------------------------------------- #
# Zone data
# --------------------------------------------------------------------------- #
def test_aggregated_data(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that zone data resolves zones and sends its filters."""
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
    """This function checks that a zone-data filter given but empty raises instead of querying all of Europe."""
    with pytest.raises(ValueError, match=f"{name} was given but holds no value"):
        client.aggregated_data("2024-01-01", "2024-01-01", **{name: value})
    assert not fake.data_calls("aggregateddata")


# --------------------------------------------------------------------------- #
# Generic endpoint and paging
# --------------------------------------------------------------------------- #
def test_query(client: EntsogClient, fake: FakeEntsog) -> None:
    """This function checks that any endpoint is read into a snake_case frame."""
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
    """This function checks that malformed endpoints, manual paging and bad max_rows are errors."""
    with pytest.raises(ValueError, match="plain name"):
        client.query("operationaldatas.csv")
    with pytest.raises(ValueError, match="max_rows"):
        client.query("interruptions", {"limit": 5})
    with pytest.raises(ValueError, match="at least 1"):
        client.query("interruptions", max_rows=0)


def test_paging_follows_the_raw_total(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that a short page with a full raw total does not end the paging."""
    monkeypatch.setattr(entsog_client, "_PAGE_SIZE", 3)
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
    client = EntsogClient()
    rows = client._rows("x", [("a", "b")])
    assert [r["id"] for r in rows] == [1, 2, 3, 4, 5, 6]
    assert [p["offset"] for p in seen] == ["0", "3", "6"]
    seen.clear()
    assert len(client._rows("x", max_rows=4)) == 4
    assert [p["limit"] for p in seen] == ["3", "2"]


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #


def test_request_always_asks_the_api() -> None:
    """This function checks that answers and "No result found" come back and a repeat asks the API again."""
    session = FakeSession(
        FakeResponse(200, {"meta": {}, "x": [{"a": 1}]}),
        FakeResponse(404, {"message": "No result found"}),
        FakeResponse(200, {"meta": {}, "x": [{"a": 1}]}),
    )
    client = session_client(session)
    params = [("limit", "5")]
    assert client._request("operators", params) == {"meta": {}, "x": [{"a": 1}]}
    call = session.calls[0]
    assert call["url"] == "https://transparency.entsog.eu/api/v1/operators"
    assert call["params"] == params
    assert client._request("operators", [("limit", "6")]) is None
    assert client._request("operators", params) == {"meta": {}, "x": [{"a": 1}]}
    assert len(session.calls) == 3


def test_default_session_and_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the client's own session sends its User-Agent, with repr and validation."""
    client = EntsogClient()
    sent: list[dict[str, Any]] = []

    def get(url: str, **kwargs: Any) -> FakeResponse:
        sent.append({"url": url, **kwargs})
        return FakeResponse(200, {"meta": {}, "x": []})

    monkeypatch.setattr(client.session, "get", get)
    client._request("operators")
    agent = sent[0]["headers"]["User-Agent"]
    assert "pyentsog-client/" in agent
    assert agent.endswith("+https://github.com/hmorao95/pyentsog-client)")
    assert sent[0]["timeout"] == pytest.approx(90.0)
    assert repr(client) == "EntsogClient(chunk_months=1)"
    assert repr(EntsogClient(chunk_months=3)) == "EntsogClient(chunk_months=3)"
    with pytest.raises(ValueError, match="chunk_months"):
        EntsogClient(chunk_months=0)


def test_callers_session_keeps_its_user_agent() -> None:
    """This function checks that a session with its own User-Agent keeps it (force_user_agent is off)."""
    session = FakeSession(FakeResponse(200, {"meta": {}, "x": []}))
    session.headers["User-Agent"] = "custom/1.0"
    client = session_client(session)
    client._request("operators")
    assert "User-Agent" not in session.calls[0].get("headers", {})


def test_stock_user_agent_is_replaced() -> None:
    """This function checks that a session with only the python-requests User-Agent sends the client's."""
    session = FakeSession(FakeResponse(200, {"meta": {}, "x": []}))
    session.headers["User-Agent"] = "python-requests/2.32.0"
    client = session_client(session)
    client._request("operators")
    assert "pyentsog-client/" in session.calls[0]["headers"]["User-Agent"]


def test_close_keeps_a_callers_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that ``with`` closes the client's own session, never one passed in."""
    session = WrapkitSession()
    with EntsogClient(session=session):
        pass
    assert not session.closed
    closed: list[bool] = []
    with EntsogClient() as client:
        monkeypatch.setattr(client.session, "close", lambda: closed.append(True))
    assert closed == [True]


def test_http_errors_are_short() -> None:
    """This function checks that error answers become one-line messages."""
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
        FakeResponse(500, None, HEAVY_PAGE),
        FakeResponse(502, None, "plain text"),
        FakeResponse(403, None, ""),
        FakeResponse(400, ["odd"]),
        FakeResponse(400, {"status": 400}),
        FakeResponse(200, None, "<html>maintenance</html>"),
        FakeResponse(200, ["not", "an", "object"]),
    )
    client = session_client(session, max_retries=0)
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
    """This function checks that 503 is retried but the 500 "query too heavy" page is not."""
    session = FakeSession(
        FakeResponse(503, {"message": "busy"}),
        FakeResponse(200, {"meta": {}, "x": []}),
        FakeResponse(500, None, HEAVY_PAGE),
    )
    client = session_client(session, max_retries=2)
    assert client._request("x") == {"meta": {}, "x": []}
    assert len(session.calls) == 2
    with pytest.raises(RuntimeError, match="HTTP 500"):
        client._request("y")
    assert len(session.calls) == 3


# --------------------------------------------------------------------------- #
# Request limit
# --------------------------------------------------------------------------- #
def test_rate_limit_default_and_ceiling() -> None:
    """This function checks that the default rate is the limit, slower is allowed and faster raises."""
    assert RATE_LIMIT.interval == pytest.approx(1.0)
    assert "no published limit" in RATE_LIMIT.source
    assert "LAG0689-26" in RATE_LIMIT.source
    assert EntsogClient()._throttle.interval == pytest.approx(1.0)
    for off in (None, 0):
        client = EntsogClient(requests_per_second=off)
        assert client._throttle.interval == pytest.approx(1.0)
    slower = EntsogClient(requests_per_second=0.5)
    assert slower._throttle.interval == pytest.approx(2.0)
    with pytest.raises(RateLimitError, match="exceeds the provider's limit"):
        EntsogClient(requests_per_second=2.0)


def test_every_attempt_and_page_waits(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    """This function checks that retries and pages each wait their turn."""
    monkeypatch.setattr(entsog_client, "_PAGE_SIZE", 1)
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
    client = session_client(session)
    assert [r["id"] for r in client._rows("x")] == [1, 2]
    assert len(turns) == len(session.calls) == 4
    # Retry-After 7 s is honoured in full, then the throttle spaces each
    # attempt by up to 1 s.
    assert sleeps[0] == pytest.approx(7.0)
    assert len(sleeps) == 4
    assert all(0.5 < s <= 1.0 for s in sleeps[1:])


def test_month_chunks_share_one_budget(sleeps: list[float]) -> None:
    """This function checks that each month chunk waits, two clients share the budget and repeats ask again."""
    session = FakeSession(
        *(FakeResponse(404, {"message": "No result found"}) for _ in range(4))
    )
    client = session_client(session)
    frame = client.operational_data("Physical Flow", "2024-01-01", "2024-02-29")
    assert frame.empty
    assert len(session.calls) == 2
    other = session_client(session)
    other.operational_data("Physical Flow", "2024-01-01", "2024-02-29")
    assert len(session.calls) == 4
    assert len(sleeps) == 3
    assert all(0.5 < s <= 1.0 for s in sleeps)


# --------------------------------------------------------------------------- #
# Writers and incremental updates
# --------------------------------------------------------------------------- #
def test_writers(client: EntsogClient, tmp_path: Path) -> None:
    """This function checks that each writer fetches and writes its format."""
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
    """This function checks that only rows missing from (or revised against) the extract are returned."""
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
    """This function checks that update_csv creates, does nothing, then picks up a revision with the look-back window."""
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
    # The look-back stops at the file's first day; an earlier start adds an older one.
    before = len(fake.data_calls())
    assert client.update_csv(path, "operational", end="2024-01-02", **args).empty
    assert fake.data_calls()[before]["from"] == "2024-01-01"
    older = client.update_csv(
        path, "operational", start="2023-10-29", end="2024-01-02", **args
    )
    assert older["date"].tolist() == [pd.Timestamp("2023-10-29")]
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
    """This function checks that zone data updates on its own keys."""
    path = tmp_path / "zones.csv"
    created = client.update_csv(
        path, "aggregated", start="2024-01-01", end="2024-01-01", zones="ES"
    )
    assert len(created) == 4
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="give a start date"):
        client.update_csv(path, "aggregated", zones="ES")


def test_update_csv_refuses_another_dataset(
    client: EntsogClient, tmp_path: Path
) -> None:
    """This function checks that updating a zone CSV with point data raises and leaves the file as it was."""
    path = tmp_path / "zones.csv"
    client.update_csv(
        path, "aggregated", start="2024-01-01", end="2024-01-01", zones="ES"
    )
    written = path.read_bytes()
    with pytest.raises(SchemaChangeError):
        client.update_csv(
            path,
            "operational",
            start="2024-01-01",
            end="2024-01-02",
            indicators="Physical Flow",
            point_directions=[ES_EXIT, FR_ENTRY],
        )
    assert path.read_bytes() == written
