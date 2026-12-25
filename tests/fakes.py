"""
This module provides a fake ENTSOG service and a fake HTTP session for the tests.

:class:`FakeEntsog` is a small in-memory ENTSOG service, fed with synthetic
answers shaped like the live API's (``tests/fixtures``, see ``NOTICE.md``).
It mimics the endpoints' filters, gas-day date semantics and paging and
answers the client through :meth:`EntsogClient._request` (the single HTTP
choke point). :class:`FakeSession` goes underneath that method instead.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For reading fixtures and encoding bodies
from pathlib import Path  # For the fixtures folder
from typing import Any, cast  # For loose JSON types and casts

import pandas as pd  # For gas days and period filters
import requests  # For the session type the client is given

from pyentsog import EntsogClient  # For the client on a fake session

FIXTURES = Path(__file__).parent / "fixtures"

ES_EXIT = "ES-TSO-9001ITP-90001exit"
FR_ENTRY = "FR-TSO-9001ITP-90001entry"


def load_fixture(name: str) -> dict[str, Any]:
    """This function reads one fixture file."""
    return cast("dict[str, Any]", json.loads((FIXTURES / name).read_text("utf-8")))


def fixture_rows(name: str) -> list[dict[str, Any]]:
    """This function returns the rows of one fixture file."""
    payload = load_fixture(name)
    key = next(k for k in payload if k != "meta")
    return cast("list[dict[str, Any]]", payload[key])


def gas_day(period_from: str) -> pd.Timestamp:
    """This function returns the gas day of an hour, which runs from 06:00 to 06:00 local time."""
    return (pd.Timestamp(period_from[:19]) - pd.Timedelta(hours=6)).normalize()


def utc_day(time: str) -> pd.Timestamp:
    """This function returns the UTC date of a time, by which the platform picks daily records."""
    return pd.Timestamp(time).tz_convert("UTC").tz_localize(None).normalize()


def local(time: object) -> str:
    """This function writes a local time as the platform does; a day alone starts at 06:00."""
    stamp = pd.Timestamp(str(time))
    if len(str(time)) == len("2024-01-01"):
        stamp += pd.Timedelta(hours=6)
    return stamp.tz_localize("CET").isoformat()


def record(first: object, end: object, value: object, **fields: Any) -> dict[str, Any]:
    """This function returns a made-up daily record of the French entry point, from one time to another."""
    known = {
        "indicator": "Firm Technical",
        "operatorKey": "FR-TSO-9001",
        "directionKey": "entry",
        **fields,
    }
    name = "".join(str(v) for v in known.values())
    return {
        **fixture_rows("operationaldatas_day.json")[0],
        **known,
        "id": f"1{name}{first}{end}",
        "periodFrom": local(first),
        "periodTo": local(end),
        "value": value,
    }


# --------------------------------------------------------------------------- #
# A fake ENTSOG service
# --------------------------------------------------------------------------- #
class FakeEntsog:
    """This class is an in-memory stand-in for the ENTSOG endpoints."""

    def __init__(self) -> None:
        """This method loads the fixtures."""
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.tables: dict[str, list[dict[str, Any]]] = {
            name: fixture_rows(f"{name}.json")
            for name in (
                "operators",
                "balancingzones",
                "connectionpoints",
                "interconnections",
                "operatorpointdirections",
                "aggregateddata",
            )
        }
        self.tables["daily"] = fixture_rows("operationaldatas_day.json") + fixture_rows(
            "operationaldatas_dst.json"
        )
        self.tables["hourly"] = fixture_rows("operationaldatas_hour.json")
        self.tables["interruptions"] = [
            {"periodFrom": f"2024-01-0{i}T06:00:00+01:00", "pointKey": "ITP-90001"}
            for i in range(1, 6)
        ]

    def data_calls(self, endpoint: str = "operationaldatas") -> list[dict[str, str]]:
        """This method returns the parameters of the requests to one endpoint so far."""
        return [q for e, q in self.calls if e == endpoint]

    @staticmethod
    def _keep(row: dict[str, Any], query: dict[str, str]) -> bool:
        """This method tells whether a row passes the equality filters of a query."""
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
        """
        This method tells whether a row is in force between ``from`` and ``to``.

        ``to`` is exclusive for hours. A daily record that holds for longer is
        returned whenever its period overlaps the asked days.
        """
        if "from" not in query or "to" not in query:
            return True
        low, high = pd.Timestamp(query["from"]), pd.Timestamp(query["to"])
        if query.get("periodType") == "hour":
            return bool(low <= gas_day(row["periodFrom"]) < high)
        first = utc_day(row["periodFrom"])
        end = max(utc_day(row["periodTo"]), first + pd.Timedelta(days=1))
        return bool(first <= high and end > low)

    def request(self, endpoint: str, params: Any = ()) -> dict[str, Any] | None:
        """This method answers one request like the platform would."""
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


class FakeResponse:
    """This class is a minimal stand-in for :class:`requests.Response`."""

    def __init__(self, status: int, body: Any = None, text: str = "") -> None:
        """This method sets up the fake."""
        self.status_code = status
        self._body = body
        self.text = text if body is None else json.dumps(body)
        self.reason = "Reason"
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        """This method returns the decoded body, or fails like a non-JSON answer."""
        if self._body is None:
            msg = "not JSON"
            raise ValueError(msg)
        return self._body


class FakeSession:
    """This class answers GETs from a queue of responses and records the calls."""

    def __init__(self, *responses: FakeResponse) -> None:
        """This method sets up the fake."""
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """This method returns the next queued response."""
        self.calls.append({"url": url, **kwargs})
        return self.responses.pop(0)


ARCHIVED = {
    "message": "Data on the TP is archived on a rolling basis. Check the TP Archives."
}


class ArchiveSession:
    """This class answers from a fake service, except for the gas days before ``before``, which are archived."""

    def __init__(self, fake: FakeEntsog, before: str) -> None:
        """This method sets up the fake."""
        self.fake = fake
        self.before = before
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """This method returns the service's answer, or the 404 for archived data."""
        if dict(kwargs["params"]).get("from", self.before) < self.before:
            return FakeResponse(404, ARCHIVED)
        payload = self.fake.request(url.rsplit("/", 1)[1], kwargs["params"])
        if payload is None:
            return FakeResponse(404, {"message": "No result found"})
        return FakeResponse(200, payload)


def session_client(
    session: FakeSession | ArchiveSession, **kwargs: Any
) -> EntsogClient:
    """This function builds a client on a fake session (the test's sleeps are recorded)."""
    return EntsogClient(
        requests_per_second=None,
        session=cast("requests.Session", session),
        **kwargs,
    )


HEAVY_PAGE = """<!DOCTYPE html><html><head><title>500 Internal Server Error</title>
<style>p { color: red; }</style></head><body><div class="container">
<h1>500 Internal Server Error</h1>
<p class="description">
    Please adjust your API queries to improve efficiency.
</p><ul><li>Use the <code>pointDirection</code> parameter.</li></ul>
</div></body></html>"""
