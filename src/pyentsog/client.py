"""
This module provides the client and helpers for the ENTSOG Transparency Platform API.

ENTSOG, the European Network of Transmission System Operators for Gas,
publishes the gas transmission data that EU regulation 715/2009 requires on
its Transparency Platform, ``https://transparency.entsog.eu``. A keyless REST
API at ``/api/v1/<endpoint>`` serves it as JSON: per point and operator, the
physical flows, nominations, renominations, allocations, firm and
interruptible capacities, interruptions and gas quality
(``operationaldatas``); per balancing zone, aggregated flows
(``aggregateddata``); and the reference lists of operators, points, balancing
zones and interconnections.

The API has habits this module smooths over:

  * Every answer is ``{"meta": {...}, "<endpoint>": [rows]}``, 100 rows unless
    ``limit`` says otherwise, and a query that matches nothing is an HTTP 404
    whose body is ``{"message": "No result found"}``, not an empty list.
  * ``limit``/``offset`` page over the rows *before* the server drops some of
    them, so a page can hold fewer rows than ``limit`` although more follow;
    ``meta.total`` counts the page's rows before that filter and says whether
    the last page has been reached.
  * Queries must finish in under 60 seconds (heavy ones get an HTML "500
    Internal Server Error" page), and ENTSOG asks for monthly windows, so
    long date ranges are fetched in month-sized chunks.
  * Dates are gas days (06:00 to 06:00 Central European time). ``to`` is
    inclusive for daily data but exclusive for hourly data; times come back
    with CET/CEST offsets.
  * Field names mix camelCase spellings (``tSOCountry``, ``isCAMRelevant``,
    ``validto``); they become snake_case columns here.

:class:`EntsogClient` lists the reference data (:meth:`~EntsogClient.operators`,
:meth:`~EntsogClient.balancing_zones`, :meth:`~EntsogClient.connection_points`,
:meth:`~EntsogClient.interconnections`, :meth:`~EntsogClient.point_directions`),
fetches point data (:meth:`~EntsogClient.operational_data`,
:meth:`~EntsogClient.physical_flows`, :meth:`~EntsogClient.capacities`) and zone
data (:meth:`~EntsogClient.aggregated_data`) into typed pandas frames with an
opt-in tidy shape and polars output, reads any other endpoint
(:meth:`~EntsogClient.query`), writes CSV/Excel/Parquet/JSON, keeps a tidy CSV
current (:meth:`~EntsogClient.update_csv`). Nothing is cached on disk.

The command-line interface built on it lives in :mod:`pyentsog.cli`.

Data source (no API key needed):
    https://transparency.entsog.eu/

Example:
    >>> from pyentsog import EntsogClient
    >>> client = EntsogClient()
    >>> pirineos = client.interconnections(from_zone="ES", to_zone="FR")
    >>> client.physical_flows(
    ...     "2024-01", "2024-03", point_directions=pirineos["from_point_direction"]
    ... )
    >>> client.aggregated_data("2024", zones="ES", tidy=True)

Command line:
    pyentsog-client interconnections --from-zone ES --to-zone FR
    pyentsog-client physical-flows --start 2024-01 --point-directions ES-TSO-0006ITP-00304exit
    pyentsog-client update-csv flows.csv operational --indicators "Physical Flow" --start 2023
"""

from __future__ import annotations  # For postponed evaluation of annotations

import re  # For endpoint names and HTML error pages
import warnings  # For telling the user about archived gas days
from collections.abc import Iterator  # For filters given as iterators
from pathlib import Path  # For the output paths
from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For loose JSON and filter types
    Literal,  # For the as_polars overload flags
    overload,  # For the signatures per output type
    override,  # For marking the BaseClient hooks
)

import pandas as pd  # For the data frames returned

# Shared plumbing of the wrappers (the client base, logging, retries, frames, CLI).
from wrapkit.client import BaseClient  # For the shared HTTP client base
from wrapkit.frames import as_polars as _to_polars  # For the polars conversion
from wrapkit.http import RateLimit, RetryPolicy  # For the rate limit and retry rules
from wrapkit.incremental import (
    read_existing,  # For reading the stored extract
    select_new,  # For picking new and revised rows
    update_frame,  # For updating the stored CSV in one call
)
from wrapkit.io import write_frame  # For writing datasets to files
from wrapkit.log import package_logger  # For the package's logger

from pyentsog.frames import (
    _INTERCONNECTION_COLUMNS,  # For the curated interconnection columns
    _OPERATOR_COLUMNS,  # For the curated operator columns
    _POINT_COLUMNS,  # For the curated point columns
    _POINT_DIRECTION_COLUMNS,  # For the curated point-direction columns
    _ZONE_COLUMNS,  # For the curated zone columns
    _data_frame,  # For typing time-series rows
    _keep,  # For keeping the curated columns
    _last_gas_day,  # For the last gas day a record holds
    _point_direction,  # For building point-direction keys
    _to_tidy,  # For the tidy shape
)
from pyentsog.incremental import (
    _BATCH,  # For splitting many late series
    _asked,  # For the filter values an update names
    _held,  # For the filter values an extract holds
    _late_filters,  # For asking for late series alone
    _late_series,  # For stored series that end before the look-back window
    _names,  # For naming series in a warning
    _newest,  # For the date the look-back window counts from
    _quiet,  # For late series without newer rows
    _refuse_first_days,  # For files that hold capacities on their first day only
    _refuse_other_period,  # For files of the other period type
    _some,  # For naming a few series in the log
    _split_added,  # For telling added filter values from stored ones
    _split_ended,  # For leaving out series that ended long ago
    _stored_rows,  # For the rows of the file to update
    _warn_new_series,  # For warning about series without their history
)
from pyentsog.indicators import (
    _INDICATOR_GROUPS,  # For the indicators table's groups
    CAPACITY_INDICATORS,  # For the default capacity indicators
    INDICATORS,  # For the indicator hint in errors
    ZONE_INDICATORS,  # For the zone indicators in the table
    _indicator,  # For the API's spelling of an indicator
)
from pyentsog.models import DATASETS, _dataset  # For the datasets and their lookup
from pyentsog.parsing import (
    _as_list,  # For normalising filter values to lists
    _days,  # For the first and last gas day
    _direction,  # For validating a flow direction
    _filter,  # For refusing empty filters
    _frame,  # For building frames from rows
    _is_archived,  # For spotting gas days the platform has archived
    _is_many,  # For telling several filter values from one
    _is_no_data,  # For spotting no-data answers
    _iso_day,  # For the API's date format
    _matches,  # For filtering key columns
    _month_chunks,  # For splitting ranges into months
    _page_size,  # For a page's raw row count
    _records,  # For the rows of an answer
    _strip_key,  # For comparing zone keys loosely
)

if TYPE_CHECKING:
    # Imported only for type checking; these names are used purely in annotations.
    import datetime as dt  # For date bounds in annotations
    from collections.abc import (
        Iterable,  # For filter values given as lists
        Mapping,  # For query filters and answers
        Sequence,  # For query parameters
    )

    import polars as pl  # For the polars return types
    import requests  # For the session and response types
    from wrapkit.io import FrameFormat  # For the output format type

    from pyentsog.models import Dataset, PeriodType  # For the dataset and period types


# Package name.
_PACKAGE = "pyentsog"

# Distribution name, for the polars install hint.
_DIST = "pyentsog-client"

#: Root of the ENTSOG Transparency Platform API.
BASE_URL = "https://transparency.entsog.eu/api/v1"

#: The request limit this client enforces. ENTSOG publishes no number: its
#: terms of use allow API download under limits set in the API User Manual
#: (art. 5.7), bar extraction that reduces the platform's performance and let
#: it block users who download 7.5 times more than the average user (art.
#: 5.6), so the client keeps to one request per second.
RATE_LIMIT = RateLimit(
    requests_per_second=1.0,
    source=(
        "no published limit; client default. ENTSOG TP terms of use "
        "(LAG0689-26 Rev. 3), art. 5.6-5.7: "
        "https://www.entsog.eu/privacy-policy-and-terms-use (read 2026-12-19)"
    ),
)

# Throttle key: every client in this process shares one request budget.
_RATE_KEY = "transparency.entsog.eu"

# Rows asked for per page. Pages of this size answer in a couple of seconds,
# well inside the platform's 60-second limit.
_PAGE_SIZE = 5_000

# Safety cap on the pages read for one request.
_MAX_PAGES = 1_000

# Statuses worth another try. A 500 is left out on purpose: the platform
# answers a query that is too heavy with a 500 page, and repeating it would
# only add load.
_RETRY_STATUSES = frozenset({429, 502, 503, 504})

# Retries with exponential back-off from 2 s; the ``max_retries`` argument sets
# their number.
_RETRY_POLICY = RetryPolicy(statuses=_RETRY_STATUSES, backoff=2.0)


# An endpoint name: letters only (``operationaldatas``, ``cmpAuctions``).
_ENDPOINT = re.compile(r"^[A-Za-z]+$")

# The package logger. As a library it only emits records; the NullHandler keeps
# them silent until an application (or the CLI) attaches a handler.
_log = package_logger(_PACKAGE)


def _squash(text: str) -> str:
    """
    This function strips HTML tags and collapses whitespace.

    Args:
        text (str): A fragment of HTML or text.

    Returns:
        str: Plain text on one line.
    """
    return " ".join(re.sub(r"<[^>]+>", " ", text).split())


def _error_text(resp: requests.Response) -> str:
    """
    This function extracts a short message from an error answer.

    The API answers bad requests with JSON (``{"title": ..., "detail": ...}``)
    and heavy queries with an HTML page whose heading and first paragraph
    say what went wrong.

    Args:
        resp (requests.Response): The failed answer.

    Returns:
        str: The message.
    """
    try:
        body = resp.json()
    except ValueError:
        text = resp.text or ""
        found = [
            _squash(m.group(1))
            for tag in ("h1", "p")
            if (
                m := re.search(
                    rf"<{tag}[^>]*>(.*?)</{tag}>", text, re.DOTALL | re.IGNORECASE
                )
            )
        ]
        message = ": ".join(f for f in found if f) or _squash(text)
        return message[:300] or resp.reason or "no details"
    if isinstance(body, dict):
        parts = [str(body[k]) for k in ("title", "detail", "message") if body.get(k)]
        if parts:
            return ": ".join(parts)[:300]
    return str(body)[:200]


class _ArchivedError(RuntimeError):
    """This class is the error for a request that starts before the gas days ENTSOG still serves."""


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class EntsogClient(BaseClient):
    """
    This class is the client for the ENTSOG Transparency Platform API.

    One instance lists the reference data (operators, points, balancing
    zones, interconnections, operator point directions) and pulls point and
    zone time series into typed DataFrames, chunking long date ranges by
    month and paging within each chunk. Retries and a request throttle are
    handled internally; nothing is cached, so every call asks the API. No API key is
    needed. The session, User-Agent, timeout, throttle and retries come from
    :class:`wrapkit.client.BaseClient`.

    Args:
        timeout (float): Per-request timeout in seconds. The platform stops
            any query after 60 seconds.
        requests_per_second (float | None): Network-request rate. ``None`` or ``0`` means
            :data:`RATE_LIMIT`, one request per second; a slower rate is
            allowed, a faster one raises ``RateLimitError``. The throttle
            cannot be turned off and is shared by every client in the
            process, and it gates every attempt, retries and pages included.
        max_retries (int): Retries after a 429/502/503/504 answer or a
            dropped connection, with exponential back-off.
        chunk_months (int): Calendar months per request for time series;
            ENTSOG recommends monthly windows.
        session (requests.Session | None): Optional pre-configured session.
            A session given with its own User-Agent keeps it.
    """

    distribution = _DIST
    project_url = "https://github.com/hmorao95/pyentsog-client"
    default_base_url = BASE_URL
    default_timeout = 90.0
    rate_limit = RATE_LIMIT
    throttle_key = _RATE_KEY
    retry_policy = _RETRY_POLICY
    logger = _log
    # A session passed in with its own User-Agent keeps it, as it always has;
    # the client's User-Agent replaces only the stock ``python-requests`` one.
    force_user_agent = False
    # Answers are decoded as requests decides (their charset, else a guess),
    # as before.
    response_encoding = None

    def __init__(
        self,
        timeout: float = 90.0,
        requests_per_second: float | None = None,
        max_retries: int = 4,
        chunk_months: int = 1,
        session: requests.Session | None = None,
    ) -> None:
        """
        This method initialises the client; it performs no network access.

        Args:
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network-request rate;
                ``None`` for :data:`RATE_LIMIT`, never faster.
            max_retries (int): Retries for 429/502/503/504 answers and
                transport errors.
            chunk_months (int): Calendar months per time-series request.
            session (requests.Session | None): Optional pre-built HTTP session.

        Raises:
            ValueError: If ``chunk_months`` is below 1, or (as wrapkit's
                ``RateLimitError``) if ``requests_per_second`` is faster than
                :data:`RATE_LIMIT`.
        """
        if chunk_months < 1:
            msg = f"chunk_months must be at least 1, got {chunk_months}."
            raise ValueError(msg)
        self.chunk_months = chunk_months
        # BaseClient owns the session (closed by close() and ``with`` when it
        # created it), the User-Agent and the throttle: one per host, shared
        # by every client in the process, gating every attempt.
        super().__init__(
            timeout=timeout,
            session=session,
            requests_per_second=requests_per_second,
            max_retries=max_retries,
        )

    @override
    def _repr_fields(self) -> dict[str, object]:
        """
        This method returns what ``repr`` shows: ``EntsogClient(chunk_months=...)``.

        Returns:
            dict[str, object]: ``chunk_months`` alone.
        """
        return {"chunk_months": self.chunk_months}

    # ------------------------------------------------------------------ #
    # HTTP
    # ------------------------------------------------------------------ #
    @override
    def _check(self, resp: requests.Response, label: str) -> None:
        """
        This method turns an HTTP error into a short message; "No result found" passes.

        The "No result found" 404 is not an error: :meth:`_request` reads it
        as an empty answer.

        Args:
            resp (requests.Response): The answer.
            label (str): The endpoint.

        Raises:
            _ArchivedError: If the gas days asked for are archived.
            RuntimeError: If the API answers with another HTTP error.
        """
        if resp.status_code < 400:  # ruff: ignore[magic-value-comparison] - HTTP error statuses
            return
        try:
            body = resp.json()
        except ValueError:
            body = None
        if _is_no_data(body):
            return
        msg = f"ENTSOG API error (HTTP {resp.status_code}) for {label}: {_error_text(resp)}"
        if resp.status_code == 500:  # ruff: ignore[magic-value-comparison] - the "query too heavy" page
            msg += " (narrow the query: point directions, a shorter range, fewer indicators)"
        if _is_archived(body):
            msg += " (ENTSOG no longer serves these gas days: give a later start)"
            raise _ArchivedError(msg)
        raise RuntimeError(msg)

    def _request(
        self, endpoint: str, params: Sequence[tuple[str, str]] = ()
    ) -> dict[str, Any] | None:
        """
        This method performs one GET below :data:`BASE_URL` and returns the decoded JSON.

        Calls the API (retrying 429/502/503/504 answers and dropped
        connections) and turns an HTTP error into a short message. The "No
        result found" 404 is not an error: it comes back as ``None``.

        Args:
            endpoint (str): Endpoint below the base URL, e.g.
                ``"operationaldatas"``.
            params (Sequence[tuple[str, str]]): Query parameters.

        Returns:
            dict[str, Any] | None: The decoded answer, or ``None`` when the
            query matched nothing.

        Raises:
            RuntimeError: If the API answers with an HTTP error or something
                other than a JSON object.
        """
        # BaseClient's _send throttles, retries, logs the request line and
        # runs _check, which raises for an HTTP error.
        resp = self._send("GET", endpoint, params=list(params), label=endpoint)
        payload: dict[str, Any] | None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if _is_no_data(body):
            payload = None
        elif isinstance(body, dict):
            payload = body
        else:
            msg = f"Unexpected answer for {endpoint}: {(resp.text or '')[:200]}"
            raise RuntimeError(msg)
        return payload

    def _rows(
        self,
        endpoint: str,
        params: Sequence[tuple[str, str]] = (),
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        This method fetches every row of a query, page by page.

        A page may hold fewer rows than asked for although more follow (the
        server filters each page after cutting it), so paging stops when
        ``meta.total`` falls short of the page size or the API says "No
        result found".

        Args:
            endpoint (str): The endpoint.
            params (Sequence[tuple[str, str]]): Filters (without ``limit`` and
                ``offset``).
            max_rows (int | None): Stop after this many rows.

        Returns:
            list[dict[str, Any]]: The rows.
        """
        rows: list[dict[str, Any]] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            limit = (
                _PAGE_SIZE
                if max_rows is None
                else min(_PAGE_SIZE, max_rows - len(rows))
            )
            query = [*params, ("limit", str(limit)), ("offset", str(offset))]
            payload = self._request(endpoint, query)
            if payload is None:
                break
            page = _records(payload, endpoint)
            rows.extend(page)
            _log.debug(
                "%s: page of %d rows (%d so far)", endpoint, len(page), len(rows)
            )
            if _page_size(payload, len(page)) < limit:
                break
            if max_rows is not None and len(rows) >= max_rows:
                break
            offset += limit
        return rows if max_rows is None else rows[:max_rows]

    def query(
        self,
        endpoint: str,
        params: Mapping[str, object] | None = None,
        max_rows: int | None = None,
    ) -> pd.DataFrame:
        """
        This method reads any endpoint into a DataFrame, paging automatically.

        For the endpoints without a dedicated method: ``interruptions``,
        ``urgentmarketmessages``, ``cmpauctions``, ``cmpunavailables``,
        ``cmpunsuccessfulrequests``, ``tariffsfulls``,
        ``tariffssimulations``, ``aggregateinterconnections``, ... Every field
        of an endpoint can be used as an equality filter; several values are
        separated by commas. Values are case-sensitive. Columns come back in
        snake_case, values as the API sends them.

        Args:
            endpoint (str): The endpoint name, e.g. ``"interruptions"``.
            params (Mapping[str, object] | None): Filters such as
                ``{"from": "2024-01-01", "to": "2024-01-31",
                "operatorKey": "ES-TSO-0006"}``; ``None`` values are skipped.
            max_rows (int | None): Stop after this many rows.

        Returns:
            pd.DataFrame: The rows (empty when nothing matched).

        Raises:
            ValueError: For a malformed endpoint, ``limit``/``offset`` in
                ``params`` (use ``max_rows``) or ``max_rows`` below 1.
        """
        name = str(endpoint).strip().strip("/")
        if not _ENDPOINT.match(name):
            msg = f"Endpoint must be a plain name such as 'interruptions', got {endpoint!r}."
            raise ValueError(msg)
        options = {str(k): v for k, v in (params or {}).items() if v is not None}
        if {"limit", "offset"} & {k.lower() for k in options}:
            msg = "Paging is automatic: drop limit/offset and use max_rows."
            raise ValueError(msg)
        if max_rows is not None and max_rows < 1:
            msg = f"max_rows must be at least 1, got {max_rows}."
            raise ValueError(msg)
        pairs = [
            (k, ",".join(_as_list(v)) if _is_many(v) else str(v))
            for k, v in options.items()
        ]
        rows = self._rows(name.lower(), pairs, max_rows)
        _log.info("%s: fetched %d rows", name, len(rows))
        return _frame(rows)

    # ------------------------------------------------------------------ #
    # Reference data
    # ------------------------------------------------------------------ #
    @staticmethod
    def indicators() -> pd.DataFrame:
        """
        This method lists the indicators, spelled as the API expects.

        Indicator names are case-sensitive on the platform; the methods of this
        client accept any capitalisation of these names and fix it.

        Returns:
            pd.DataFrame: Columns ``[indicator, dataset, group]``: the point
            indicators of ``operational`` data (groups ``flow``, ``capacity``,
            ``interruption``, ``quality``, ``cmp``), then the zone indicators
            of ``aggregated`` data.
        """
        rows = [
            {"indicator": i, "dataset": "operational", "group": group}
            for group, names in _INDICATOR_GROUPS
            for i in names
        ]
        rows += [
            {"indicator": i, "dataset": "aggregated", "group": "flow"}
            for i in ZONE_INDICATORS
        ]
        return pd.DataFrame(rows)

    def operators(
        self, country: str | None = None, *, full: bool = False
    ) -> pd.DataFrame:
        """
        This method lists the operators: TSOs, storage and LNG operators, and others.

        Args:
            country (str | None): Keep operators of this country (``"ES"``).
            full (bool): Return every field (about 130: contacts, tariff and
                balancing rules) instead of the main ones.

        Returns:
            pd.DataFrame: One row per operator, keyed by ``operator_key``
            (``ES-TSO-0006``).
        """
        frame = _frame(self._rows("operators"))
        if country is not None and "operator_country_key" in frame.columns:
            frame = frame[_matches(frame["operator_country_key"], [country])]
        return _keep(frame, _OPERATOR_COLUMNS, full=full)

    def balancing_zones(self, *, full: bool = False) -> pd.DataFrame:
        """
        This method lists the balancing zones.

        Zone keys are padded with dashes (``ES---------``, ``FR----------``);
        wherever this client takes a zone, the key without the dashes
        (``"ES"``, ``"DE-THE"``) works too.

        Args:
            full (bool): Return every field instead of the main ones.

        Returns:
            pd.DataFrame: One row per zone, keyed by ``bz_key``.
        """
        return _keep(_frame(self._rows("balancingzones")), _ZONE_COLUMNS, full=full)

    def connection_points(self, *, full: bool = False) -> pd.DataFrame:
        """
        This method lists the main points shown on the platform's map.

        Interconnection points (``ITP-``), LNG terminals (``LNG-``), storage
        (``UGS-``), production (``PRD-``), distribution (``DIS-``), final
        consumers (``FNC-``) and virtual trading points (``VTP-``). Sub-points
        are only in :meth:`point_directions`.

        Args:
            full (bool): Return every field instead of the main ones.

        Returns:
            pd.DataFrame: One row per point, keyed by ``point_key``.
        """
        return _keep(_frame(self._rows("connectionpoints")), _POINT_COLUMNS, full=full)

    def interconnections(
        self,
        country: str | None = None,
        from_country: str | None = None,
        to_country: str | None = None,
        from_zone: str | None = None,
        to_zone: str | None = None,
        *,
        full: bool = False,
    ) -> pd.DataFrame:
        """
        This method lists the interconnections: each links an exit system to an entry system.

        One row per point and flow direction, from the exiting operator and
        balancing zone to the entering one. ``from_point_direction`` and
        ``to_point_direction`` are the keys that :meth:`physical_flows` and
        the other point-data methods take, so the cross-border points
        between two zones are one call away::

            ic = client.interconnections(from_zone="ES", to_zone="FR")
            client.physical_flows("2024", point_directions=ic["from_point_direction"])

        Filters combine with AND; country and zone keys ignore case and the
        zone keys' trailing dashes.

        Args:
            country (str | None): Keep rows with this country on either side.
            from_country (str | None): Country of the exit side.
            to_country (str | None): Country of the entry side.
            from_zone (str | None): Balancing zone of the exit side (``"ES"``).
            to_zone (str | None): Balancing zone of the entry side (``"FR"``).
            full (bool): Return every field instead of the main ones.

        Returns:
            pd.DataFrame: The interconnections.
        """
        frame = _frame(self._rows("interconnections"))
        frame["from_point_key"] = frame.reindex(columns=["from_point_key"])[
            "from_point_key"
        ].fillna(frame.reindex(columns=["point_key"])["point_key"])
        frame["from_point_direction"] = _point_direction(
            frame, "from_operator_key", "from_point_key", "from_direction_key"
        )
        frame["to_point_direction"] = _point_direction(
            frame, "to_operator_key", "to_point_key", "to_direction_key"
        )
        filters = {
            "from_country_key": from_country,
            "to_country_key": to_country,
            "from_bz_key": from_zone,
            "to_bz_key": to_zone,
        }
        mask = pd.Series(data=True, index=frame.index)
        for column, wanted in filters.items():
            if wanted is not None:
                mask &= _matches(frame.reindex(columns=[column])[column], [wanted])
        if country is not None:
            sides = frame.reindex(columns=["from_country_key", "to_country_key"])
            mask &= _matches(sides["from_country_key"], [country]) | _matches(
                sides["to_country_key"], [country]
            )
        return _keep(frame[mask], _INTERCONNECTION_COLUMNS, full=full)

    def point_directions(
        self,
        operator: str | None = None,
        point: str | None = None,
        *,
        has_data: bool | None = None,
        full: bool = False,
    ) -> pd.DataFrame:
        """
        This method lists the operator point directions (``operatorpointdirections``).

        Every known combination of operator, point and flow direction,
        sub-points included: the platform's network model. ``point_direction``
        is the key the point-data methods take.

        Args:
            operator (str | None): Keep this operator (``"ES-TSO-0006"``).
            point (str | None): Keep this point (``"ITP-00304"``).
            has_data (bool | None): ``True`` keeps the directions of TSOs that
                publish data, ``False`` the others; all when ``None``.
            full (bool): Return every field instead of the main ones.

        Returns:
            pd.DataFrame: One row per operator, point and direction.
        """
        params: list[tuple[str, str]] = []
        if operator is not None:
            params.append(("operatorKey", str(operator).strip()))
        if point is not None:
            params.append(("pointKey", str(point).strip()))
        if has_data is not None:
            params.append(("hasData", "1" if has_data else "0"))
        frame = _frame(self._rows("operatorpointdirections", params))
        frame["point_direction"] = _point_direction(
            frame, "operator_key", "point_key", "direction_key"
        )
        return _keep(frame, _POINT_DIRECTION_COLUMNS, full=full)

    def _zone_keys(self, zones: str | Iterable[str] | None) -> list[str]:
        """
        This method turns balancing zones given loosely (``"ES"``) into exact keys.

        Args:
            zones (str | Iterable[str] | None): Zone keys, with or without
                their trailing dashes, any case.

        Returns:
            list[str]: The exact keys (``ES---------``).

        Raises:
            ValueError: If a zone is unknown.
        """
        wanted = _as_list(zones)
        if not wanted:
            return []
        known = {_strip_key(k): str(k) for k in self.balancing_zones()["bz_key"]}
        keys: list[str] = []
        for zone in wanted:
            key = known.get(_strip_key(zone))
            if key is None:
                msg = (
                    f"Unknown balancing zone {zone!r}; see balancing_zones() "
                    f"(known: {', '.join(sorted(known))})."
                )
                raise ValueError(msg)
            keys.append(key)
        return keys

    # ------------------------------------------------------------------ #
    # Time series
    # ------------------------------------------------------------------ #
    def _series(
        self,
        spec: Dataset,
        params: Sequence[tuple[str, str]],
        start: str | dt.date,
        end: str | dt.date | None,
        period_type: str,
        *,
        tidy: bool,
    ) -> pd.DataFrame:
        """
        This method fetches a time series in month chunks and types it.

        Daily ``to`` is inclusive, hourly ``to`` exclusive, so hourly chunks
        ask for one day more. Rows repeated across chunks are dropped (by
        ``id``) and so are records that hold on none of the requested gas days.

        Args:
            spec (Dataset): The dataset.
            params (Sequence[tuple[str, str]]): Filters (no dates).
            start (str | dt.date): Inclusive first period.
            end (str | dt.date | None): Inclusive last period; today if ``None``.
            period_type (str): ``day`` or ``hour``.
            tidy (bool): Return the tidy long shape.

        Returns:
            pd.DataFrame: The typed rows (see :func:`_data_frame`), or their
            tidy shape (see :func:`_to_tidy`).
        """
        first, last = _days(start, end)
        chunks = _month_chunks(first, last, self.chunk_months)
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for number, (low, high) in enumerate(chunks, start=1):
            upper = high + pd.Timedelta(days=1) if period_type == "hour" else high
            query = [
                *params,
                ("periodType", period_type),
                ("from", _iso_day(low)),
                ("to", _iso_day(upper)),
            ]
            fresh = 0
            for row in self._rows(spec.endpoint, query):
                ident = row.get("id")
                if ident is not None and str(ident) in seen:
                    continue
                if ident is not None:
                    seen.add(str(ident))
                rows.append(row)
                fresh += 1
            _log.debug(
                "%s: chunk %d of %d (%s to %s), %d rows",
                spec.key,
                number,
                len(chunks),
                low.date(),
                high.date(),
                fresh,
            )
        frame = _data_frame(rows, spec, period_type)
        inside = (frame["gas_day"] <= last) & (_last_gas_day(frame) >= first)
        frame = frame[inside | frame["gas_day"].isna()].reset_index(drop=True)
        _log.info(
            "%s: fetched %d rows in %d chunk(s)", spec.key, len(frame), len(chunks)
        )
        if tidy:
            return _to_tidy(frame, spec, period_type, first, last)
        return frame

    @staticmethod
    def _point_params(
        indicators: str | Iterable[str],
        point_directions: str | Iterable[str] | None,
        points: str | Iterable[str] | None,
        operators: str | Iterable[str] | None,
        direction: str | None,
    ) -> list[tuple[str, str]]:
        """
        This method builds the filters of a point-data query.

        Args:
            indicators (str | Iterable[str]): Indicators (any case).
            point_directions (str | Iterable[str] | None): Point-direction keys.
            points (str | Iterable[str] | None): Point keys.
            operators (str | Iterable[str] | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.

        Returns:
            list[tuple[str, str]]: The parameters.

        Raises:
            ValueError: If no indicator is given, a filter is given but empty
                or the direction is invalid.
        """
        names = [_indicator(i) for i in _as_list(indicators)]
        if not names:
            msg = f"Give at least one indicator, e.g. one of: {', '.join(INDICATORS[:4])}."
            raise ValueError(msg)
        params = [("indicator", ",".join(dict.fromkeys(names)))]
        for name, arg, values in (
            ("pointDirection", "point_directions", point_directions),
            ("pointKey", "points", points),
            ("operatorKey", "operators", operators),
        ):
            if items := _filter(values, arg):
                params.append((name, ",".join(items)))
        if (way := _direction(direction)) is not None:
            params.append(("directionKey", way))
        return params

    @overload
    def operational_data(
        self,
        indicators: str | Iterable[str],
        start: str | dt.date,
        end: str | dt.date | None = ...,
        point_directions: str | Iterable[str] | None = ...,
        points: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        period_type: PeriodType = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...

    @overload
    def operational_data(
        self,
        indicators: str | Iterable[str],
        start: str | dt.date,
        end: str | dt.date | None = ...,
        point_directions: str | Iterable[str] | None = ...,
        points: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        period_type: PeriodType = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...

    def operational_data(
        self,
        indicators: str | Iterable[str],
        start: str | dt.date,
        end: str | dt.date | None = None,
        point_directions: str | Iterable[str] | None = None,
        points: str | Iterable[str] | None = None,
        operators: str | Iterable[str] | None = None,
        direction: str | None = None,
        period_type: PeriodType = "day",
        *,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        This method fetches point data: flows, nominations, allocations, capacities, quality.

        The ``operationaldatas`` endpoint, by point, operator and direction.
        Dates are inclusive gas days (06:00 to 06:00 CET): ``2024``,
        ``2024-Q2``, ``2024-06`` or a day; ``end="2024"`` runs through gas day
        2024-12-31, and no ``end`` means today. The range is fetched one
        calendar month at a time (``chunk_months``).

        Filter as tightly as you can: ENTSOG cuts queries off after 60 seconds
        and recommends ``point_directions`` (keys such as
        ``ES-TSO-0006ITP-00304exit``, from :meth:`interconnections` or
        :meth:`point_directions`) over ``points`` without ``operators``.
        ``None`` leaves a filter out; a filter given but empty (``[]``, or
        only missing values) raises rather than query all of Europe.

        Values are in the units the operators report: ``kWh/d`` for daily
        and ``kWh/h`` for hourly energy, ``kWh/Nm3`` for calorific values.
        The default frame keeps every field, in snake_case, with ``gas_day``
        first and the period bounds and update times as UTC timestamps;
        records without a value (exemptions, stray one-hour records) are
        kept. ``tidy=True`` returns ``date``, ``indicator``, ``point_key``,
        ``point_label``, ``operator_key``, ``operator_label``,
        ``direction_key``, ``value`` and ``unit``, without the empty records;
        ``date`` is the gas day, or for hourly data the hour's start in UTC.

        A capacity record holds for days, months or years. The default frame
        keeps it as one row that holds from ``gas_day`` up to ``period_to``, so
        one already in force on ``start`` has an earlier ``gas_day``. The tidy
        shape has it on every gas day from ``start`` to ``end`` that it holds.

        Args:
            indicators (str | Iterable[str]): One or more of
                :data:`INDICATORS` (any case).
            start (str | dt.date): Inclusive first gas day or period.
            end (str | dt.date | None): Inclusive last gas day or period.
            point_directions (str | Iterable[str] | None): Point-direction keys.
            points (str | Iterable[str] | None): Point keys (``ITP-00304``).
            operators (str | Iterable[str] | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            period_type (PeriodType): ``day`` or ``hour``.
            tidy (bool): Return the tidy long shape.
            as_polars (bool): Return a polars DataFrame (needs the ``polars``
                extra).

        Returns:
            pd.DataFrame | pl.DataFrame: The records (empty when none match).

        Raises:
            ValueError: For a missing indicator, a filter given but empty, a
                bad date, direction or period type.
        """
        if period_type not in {"day", "hour"}:
            msg = f"period_type must be 'day' or 'hour', got {period_type!r}."
            raise ValueError(msg)
        spec = DATASETS["operational"]
        params = self._point_params(
            indicators, point_directions, points, operators, direction
        )
        frame = self._series(spec, params, start, end, period_type, tidy=tidy)
        return _to_polars(frame, _DIST) if as_polars else frame

    @overload
    def physical_flows(
        self,
        start: str | dt.date,
        end: str | dt.date | None = ...,
        point_directions: str | Iterable[str] | None = ...,
        points: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        period_type: PeriodType = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...

    @overload
    def physical_flows(
        self,
        start: str | dt.date,
        end: str | dt.date | None = ...,
        point_directions: str | Iterable[str] | None = ...,
        points: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        period_type: PeriodType = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...

    def physical_flows(
        self,
        start: str | dt.date,
        end: str | dt.date | None = None,
        point_directions: str | Iterable[str] | None = None,
        points: str | Iterable[str] | None = None,
        operators: str | Iterable[str] | None = None,
        direction: str | None = None,
        period_type: PeriodType = "day",
        *,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        This method fetches physical gas flows by point, operator and direction.

        :meth:`operational_data` for the ``Physical Flow`` indicator. Both
        operators at a cross-border point report it (one the exit, the other
        the entry), so pick one side to avoid counting the flow twice.

        Args:
            start (str | dt.date): Inclusive first gas day or period.
            end (str | dt.date | None): Inclusive last gas day or period.
            point_directions (str | Iterable[str] | None): Point-direction keys.
            points (str | Iterable[str] | None): Point keys.
            operators (str | Iterable[str] | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            period_type (PeriodType): ``day`` or ``hour``.
            tidy (bool): Return the tidy long shape.
            as_polars (bool): Return polars.

        Returns:
            pd.DataFrame | pl.DataFrame: The flows.
        """
        frame = self.operational_data(
            "Physical Flow",
            start,
            end,
            point_directions,
            points,
            operators,
            direction,
            period_type,
            tidy=tidy,
        )
        return _to_polars(frame, _DIST) if as_polars else frame

    @overload
    def capacities(
        self,
        start: str | dt.date,
        end: str | dt.date | None = ...,
        point_directions: str | Iterable[str] | None = ...,
        points: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        indicators: str | Iterable[str] = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...

    @overload
    def capacities(
        self,
        start: str | dt.date,
        end: str | dt.date | None = ...,
        point_directions: str | Iterable[str] | None = ...,
        points: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        indicators: str | Iterable[str] = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...

    def capacities(
        self,
        start: str | dt.date,
        end: str | dt.date | None = None,
        point_directions: str | Iterable[str] | None = None,
        points: str | Iterable[str] | None = None,
        operators: str | Iterable[str] | None = None,
        direction: str | None = None,
        indicators: str | Iterable[str] = CAPACITY_INDICATORS,
        *,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        This method fetches daily firm and interruptible capacities by point, operator and direction.

        :meth:`operational_data` for the technical, booked and available
        capacities (:data:`CAPACITY_INDICATORS`), in ``kWh/d``. By default a
        row is a record that holds from ``gas_day`` up to ``period_to``;
        ``tidy=True`` gives one row per gas day.

        Args:
            start (str | dt.date): Inclusive first gas day or period.
            end (str | dt.date | None): Inclusive last gas day or period.
            point_directions (str | Iterable[str] | None): Point-direction keys.
            points (str | Iterable[str] | None): Point keys.
            operators (str | Iterable[str] | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            indicators (str | Iterable[str]): The capacity indicators to fetch.
            tidy (bool): Return the tidy long shape.
            as_polars (bool): Return polars.

        Returns:
            pd.DataFrame | pl.DataFrame: The capacities.
        """
        frame = self.operational_data(
            indicators,
            start,
            end,
            point_directions,
            points,
            operators,
            direction,
            "day",
            tidy=tidy,
        )
        return _to_polars(frame, _DIST) if as_polars else frame

    @overload
    def aggregated_data(
        self,
        start: str | dt.date,
        end: str | dt.date | None = ...,
        zones: str | Iterable[str] | None = ...,
        countries: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        adjacent_systems: str | Iterable[str] | None = ...,
        indicators: str | Iterable[str] = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...

    @overload
    def aggregated_data(
        self,
        start: str | dt.date,
        end: str | dt.date | None = ...,
        zones: str | Iterable[str] | None = ...,
        countries: str | Iterable[str] | None = ...,
        operators: str | Iterable[str] | None = ...,
        direction: str | None = ...,
        adjacent_systems: str | Iterable[str] | None = ...,
        indicators: str | Iterable[str] = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...

    def aggregated_data(
        self,
        start: str | dt.date,
        end: str | dt.date | None = None,
        zones: str | Iterable[str] | None = None,
        countries: str | Iterable[str] | None = None,
        operators: str | Iterable[str] | None = None,
        direction: str | None = None,
        adjacent_systems: str | Iterable[str] | None = None,
        indicators: str | Iterable[str] = "Physical Flow",
        *,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        This method fetches zone data: daily flows summed by balancing zone (``aggregateddata``).

        One row per gas day, zone, operator, direction and adjacent system:
        the neighbouring zone (``TransmissionFR----------``), or ``LNG
        Terminals``, ``Storage``, ``Production``, ``Final Consumers``,
        ``Distribution``, ... ``count_point_presents`` and ``points_names`` say
        which points were summed. Exit flows from Spain to France are
        ``zones="ES", direction="exit", adjacent_systems="TransmissionFR----------"``.

        Dates work as in :meth:`operational_data`; values are in ``kWh/d``.
        Give at least a zone, country or operator: unfiltered zone queries
        are slow. ``tidy=True`` returns ``date`` (the gas day),
        ``indicator``, ``bz_key``, ``bz_short``, ``operator_key``,
        ``operator_label``, ``direction_key``, ``adjacent_systems_key``,
        ``adjacent_systems_label``, ``value`` and ``unit``.

        Args:
            start (str | dt.date): Inclusive first gas day or period.
            end (str | dt.date | None): Inclusive last gas day or period.
            zones (str | Iterable[str] | None): Balancing zones (``"ES"`` or
                ``"ES---------"``).
            countries (str | Iterable[str] | None): Country codes (``"ES"``).
            operators (str | Iterable[str] | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            adjacent_systems (str | Iterable[str] | None): Adjacent-system keys
                as the API spells them.
            indicators (str | Iterable[str]): One or more of
                :data:`ZONE_INDICATORS` (any case).
            tidy (bool): Return the tidy long shape.
            as_polars (bool): Return polars.

        Returns:
            pd.DataFrame | pl.DataFrame: The zone flows.

        Raises:
            ValueError: For an unknown zone, a missing indicator, a filter
                given but empty, a bad date or direction.
        """
        spec = DATASETS["aggregated"]
        names = [_indicator(i) for i in _as_list(indicators)]
        if not names:
            msg = f"Give at least one indicator: {', '.join(ZONE_INDICATORS)}."
            raise ValueError(msg)
        params = [("indicator", ",".join(dict.fromkeys(names)))]
        for name, values in (
            ("bzKey", self._zone_keys(_filter(zones, "zones"))),
            ("countryKey", [v.upper() for v in _filter(countries, "countries") or []]),
            ("operatorKey", _filter(operators, "operators")),
            ("adjacentSystemsKey", _filter(adjacent_systems, "adjacent_systems")),
        ):
            if values:
                params.append((name, ",".join(values)))
        if (way := _direction(direction)) is not None:
            params.append(("directionKey", way))
        frame = self._series(spec, params, start, end, "day", tidy=tidy)
        return _to_polars(frame, _DIST) if as_polars else frame

    def _fetch(self, dataset: str, kwargs: Mapping[str, Any]) -> pd.DataFrame:
        """
        This method runs the data method of a dataset for a pandas result.

        Args:
            dataset (str): ``operational`` or ``aggregated``.
            kwargs (Mapping[str, Any]): Arguments of :meth:`operational_data`
                or :meth:`aggregated_data` (``as_polars`` is ignored).

        Returns:
            pd.DataFrame: The rows.
        """
        spec = _dataset(dataset)
        options = {k: v for k, v in kwargs.items() if k != "as_polars"}
        if spec.key == "operational":
            return self.operational_data(**options, as_polars=False)
        return self.aggregated_data(**options, as_polars=False)

    # ------------------------------------------------------------------ #
    # Export
    # ------------------------------------------------------------------ #
    def _write(
        self,
        path: str | Path,
        fmt: FrameFormat,
        dataset: str,
        kwargs: Mapping[str, Any],
    ) -> Path:
        """
        This method fetches a dataset and writes the result.

        Args:
            path (str | Path): Destination.
            fmt (FrameFormat): Output format.
            dataset (str): ``operational`` or ``aggregated``.
            kwargs (Mapping[str, Any]): Arguments of the dataset's method.

        Returns:
            Path: The path written.
        """
        frame = self._fetch(dataset, kwargs)
        written = write_frame(frame, path, fmt)
        _log.info("Wrote %d rows to %s", len(frame), written)
        return written

    def to_csv(self, path: str | Path, dataset: str, **kwargs: Any) -> Path:
        """
        This method fetches a dataset and writes a CSV.

        Args:
            path (str | Path): Destination ``.csv`` path.
            dataset (str): ``operational`` or ``aggregated``.
            **kwargs (Any): Arguments of :meth:`operational_data` or
                :meth:`aggregated_data`.

        Returns:
            Path: The path written.
        """
        return self._write(path, "csv", dataset, kwargs)

    def to_excel(self, path: str | Path, dataset: str, **kwargs: Any) -> Path:
        """
        This method fetches a dataset and writes an Excel workbook (sheet ``data``).

        Timestamps are written without their time zone (in UTC).

        Args:
            path (str | Path): Destination ``.xlsx`` path.
            dataset (str): ``operational`` or ``aggregated``.
            **kwargs (Any): Arguments of the dataset's method.

        Returns:
            Path: The path written.
        """
        return self._write(path, "excel", dataset, kwargs)

    def to_parquet(self, path: str | Path, dataset: str, **kwargs: Any) -> Path:
        """
        This method fetches a dataset and writes a Parquet file.

        Args:
            path (str | Path): Destination ``.parquet`` path.
            dataset (str): ``operational`` or ``aggregated``.
            **kwargs (Any): Arguments of the dataset's method.

        Returns:
            Path: The path written.
        """
        return self._write(path, "parquet", dataset, kwargs)

    def to_json(self, path: str | Path, dataset: str, **kwargs: Any) -> Path:
        """
        This method fetches a dataset and writes JSON records (ISO dates).

        Args:
            path (str | Path): Destination ``.json`` path.
            dataset (str): ``operational`` or ``aggregated``.
            **kwargs (Any): Arguments of the dataset's method.

        Returns:
            Path: The path written.
        """
        return self._write(path, "json", dataset, kwargs)

    # ------------------------------------------------------------------ #
    # Incremental update
    # ------------------------------------------------------------------ #
    def new_observations(
        self,
        existing: pd.DataFrame | str | Path,
        dataset: str,
        *,
        include_revisions: bool = True,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        This method fetches only the tidy rows missing from an already-extracted set.

        The file-free building block behind :meth:`update_csv`: it fetches the
        tidy shape and returns the rows whose key (``date`` plus the
        dataset's keys, see :data:`DATASETS`) is not in ``existing``, plus,
        with ``include_revisions``, rows whose value has since been revised
        (provisional flows are often corrected).

        Args:
            existing (pd.DataFrame | str | Path): The prior tidy extract, or a
                path to its CSV (a missing file counts as empty).
            dataset (str): ``operational`` or ``aggregated``.
            include_revisions (bool): Also return revised rows.
            **kwargs (Any): Arguments of :meth:`operational_data` or
                :meth:`aggregated_data` (``start`` is required).

        Returns:
            pd.DataFrame: The new (and revised) rows.
        """
        spec = _dataset(dataset)
        keys = ["date", *spec.keys]
        fresh = self._fetch(spec.key, {**kwargs, "tidy": True})
        prior = read_existing(existing, fresh, ["value"])
        new = select_new(
            fresh, prior, keys, ["value", "unit"], include_revisions=include_revisions
        )
        _log.info(
            "%s: %d new/revised rows versus the existing extract", spec.key, len(new)
        )
        return new

    def _fetch_for(
        self,
        path: Path,
        spec: Dataset,
        stored: pd.DataFrame,
        options: Mapping[str, Any],
        series: str | None = None,
    ) -> pd.DataFrame:
        """
        This method fetches the tidy rows an update compares with a stored file.

        ENTSOG archives gas days older than about five years and refuses a
        request that starts among them. With ``series`` the months refused are
        left out and a ``UserWarning`` says so; without it (a ``start`` the
        user gave) the error stands.

        A file that holds capacities on the first day of their period only, as
        versions up to 0.3.0 wrote them, is refused (see
        :func:`_refuse_first_days`).

        Args:
            path (Path): The stored CSV.
            spec (Dataset): Its dataset.
            stored (pd.DataFrame): Its rows, read as text.
            options (Mapping[str, Any]): Arguments of the dataset's method,
                with ``start``.
            series (str | None): What is fetched, for the warning.

        Returns:
            pd.DataFrame: The tidy rows.

        Raises:
            _ArchivedError: If every month is archived, or the first one when
                ``series`` is not given.
        """
        asked, last = _days(options["start"], options.get("end"))
        first = asked
        while True:
            whole = {**options, "start": _iso_day(first), "tidy": False}
            try:
                records = self._fetch(spec.key, whole)
                break
            except _ArchivedError:
                first += pd.offsets.MonthBegin(1)
                if series is None or first > last:
                    raise
        archived = first > asked
        _refuse_first_days(path, stored, records, spec, first, last, archived=archived)
        if archived:
            until = first - pd.Timedelta(days=1)
            msg = (
                f"ENTSOG refused the months before {first.date()} as archived, so "
                f"{path} gets no rows from {asked.date()} to {until.date()} ({series})."
            )
            inside = str(Path(__file__).parent)
            warnings.warn(msg, UserWarning, skip_file_prefixes=(inside,))
        period_type = options.get("period_type", "day")
        return _to_tidy(records, spec, period_type, first, last)

    def _fetch_late(
        self,
        path: Path,
        spec: Dataset,
        stored: pd.DataFrame,
        recent: pd.DataFrame,
        options: dict[str, Any],
        start: pd.Timestamp,
    ) -> list[pd.DataFrame]:
        """
        This method re-reads the stored series that end before the look-back window.

        They are asked for together (``_BATCH`` at a time, those that end last
        first), from the earliest of their last dates, so no hole is left
        between their last stored rows and the window. One that ended more
        than a year before the window is left alone unless the window has rows
        of it.

        Args:
            path (Path): The stored CSV.
            spec (Dataset): The dataset.
            stored (pd.DataFrame): The rows of the file, read as text.
            recent (pd.DataFrame): The rows fetched for the window.
            options (dict[str, Any]): Arguments of the dataset's method,
                without ``start`` and without values the file does not hold.
            start (pd.Timestamp): The first day of the window.

        Returns:
            list[pd.DataFrame]: The tidy rows; no frame when no series is late.
        """
        asked = _asked(options, _held(stored, spec))
        late, ended = _split_ended(
            _late_series(stored, spec, asked, start), recent, spec.keys, start
        )
        if ended:
            _log.info(
                "%s: %d series ended more than a year before %s and are not asked "
                "for (%s). A start before their last date asks for them",
                spec.key,
                len(ended),
                start.date(),
                _some(ended),
            )
        frames: list[pd.DataFrame] = []
        for number in range(0, len(late), _BATCH):
            batch = late.iloc[number : number + _BATCH]
            first = batch["date"].min()
            if options.get("period_type") == "hour":
                # The hours after midnight belong to the gas day before.
                first -= pd.Timedelta(days=1)
            since = str(first.date())
            _log.info(
                "%s: %d series end before %s: fetching them from %s on",
                spec.key,
                len(batch),
                start.date(),
                since,
            )
            narrowed = _late_filters(batch, spec, asked)
            found = self._fetch_for(
                path,
                spec,
                stored,
                {**options, **narrowed, "start": since},
                _some(_names(batch, spec.keys)),
            )
            if quiet := _quiet(batch, found, spec.keys):
                _log.info(
                    "%s: no newer rows for %d series (%s) from %s on. Updates "
                    "ask for them again until they are a year late",
                    spec.key,
                    len(quiet),
                    _some(quiet),
                    since,
                )
            frames.append(found)
        return frames

    def _fetch_update(
        self,
        path: Path,
        spec: Dataset,
        stored: pd.DataFrame,
        options: dict[str, Any],
        lookback_days: int,
    ) -> pd.DataFrame:
        """
        This method fetches what :meth:`update_csv` compares with a stored file.

        Filter values the file does not hold are fetched from its first stored
        date, one request range per filter that has any; the rest of the
        selection from ``lookback_days`` before the last stored date (before
        today, if the file reaches into the future) but not from before the first
        one, and the series that end before that day from their own last date
        (see :meth:`_fetch_late`).

        Args:
            path (Path): The stored CSV.
            spec (Dataset): Its dataset.
            stored (pd.DataFrame): Its rows, read as text.
            options (dict[str, Any]): Arguments of the dataset's method,
                without ``start``.
            lookback_days (int): Days re-fetched before the last stored date.

        Returns:
            pd.DataFrame: The tidy rows.
        """
        dates = pd.to_datetime(stored["date"].dropna(), format="ISO8601")
        # Capacities are published ahead; what is revised lies around today.
        first, last = dates.min().normalize(), _newest(dates)
        # Not before the file begins, or every run would add earlier rows.
        start = max(min(first, last), last - pd.Timedelta(days=lookback_days))
        origin = str(min(first, start).date())
        held = _held(stored, spec)
        added, rest = _split_added(_asked(options, held), held)
        frames: list[pd.DataFrame] = []
        for name, values, narrowed in added:
            names = ", ".join(values)
            _log.info(
                "%s holds no rows for %s %s: fetching them from %s on",
                path,
                name,
                names,
                origin,
            )
            history = self._fetch_for(
                path,
                spec,
                stored,
                {**options, **narrowed, "start": origin},
                f"{name} {names}",
            )
            got = _held(history, spec)[name]
            if absent := [v for v in values if v.casefold() not in got]:
                _log.warning(
                    "%s: no rows came back for %s %s from %s on. Until some do, "
                    "every update asks for that whole range again; leave them "
                    "out to avoid it",
                    spec.key,
                    name,
                    ", ".join(absent),
                    origin,
                )
            frames.append(history)
        if rest is not None:
            recent = self._fetch_for(
                path,
                spec,
                stored,
                {**options, **rest, "start": str(start.date())},
                "the look-back window",
            )
            _warn_new_series(
                path, stored, recent, spec.keys, first=first, start=start, last=last
            )
            frames.append(recent)
            frames += self._fetch_late(
                path, spec, stored, recent, {**options, **rest}, start
            )
        filled = [frame for frame in frames if not frame.empty]
        return pd.concat(filled, ignore_index=True) if filled else frames[0]

    def update_csv(
        self,
        path: str | Path,
        dataset: str,
        lookback_days: int = 90,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        This method updates a tidy CSV incrementally with new and revised rows.

        The CSV always holds the tidy shape. On the first run the full extract
        from ``start`` is written. Later runs re-fetch only from
        ``lookback_days`` before the last stored date, or before today if the
        file reaches into the future (operators revise provisional data for
        weeks, and capacities are published ahead), but never from before the
        file's first date (give a ``start`` for that), then upsert on ``date`` and
        the dataset's keys: new rows are appended and changed values overwrite
        stale ones; stored history is kept. No row is ever deleted, so a value
        that ENTSOG withdraws without a replacement stays. The update is wrapkit's
        ``update_frame``, so the file has the same bytes on every run, and a
        stored file with other columns (another dataset) or of the other
        ``period_type`` raises ``wrapkit.incremental.SchemaChangeError``.

        A value of ``indicators``, ``point_directions``, ``points``,
        ``zones``, ``operators``, ``direction`` or ``adjacent_systems`` that
        the file does not hold yet is fetched from the file's first date. One
        without any data is asked for again, over that whole range, on every
        run; a log warning says so. When another change of the filters brings
        in series the file does not hold (``countries``, a filter left out),
        only their rows of the look-back window are fetched and a
        ``UserWarning`` says how to add the earlier ones. Gas days that ENTSOG
        has archived since are left out, with a ``UserWarning``.

        A series whose own last date is before the window (an operator that
        reports late) is read again from that date. One that ended more than a
        year before the window is read again only when the window holds new
        rows of it; until then an info line in the log names it.

        A file that holds capacities on the first gas day of their period only,
        as versions up to 0.3.0 wrote them, raises
        ``wrapkit.incremental.SchemaChangeError``; the message says how to
        complete it.

        Args:
            path (str | Path): CSV to create or update in place.
            dataset (str): ``operational`` or ``aggregated``.
            lookback_days (int): Days re-fetched before the last stored date.
            **kwargs (Any): Arguments of :meth:`operational_data` or
                :meth:`aggregated_data` (``indicators``, ``point_directions``,
                ``zones``, ...). ``start`` is needed on the first run; given
                later, it overrides the look-back.

        Returns:
            pd.DataFrame: The rows newly added or revised; empty when the file
            was already up to date.

        Raises:
            ValueError: If the file does not exist or holds no rows yet and no
                ``start`` is given.
        """
        path = Path(path)
        spec = _dataset(dataset)
        keys = ["date", *spec.keys]
        # An iterator would be used up before the request is built from it.
        options = {
            name: list(value) if isinstance(value, Iterator) else value
            for name, value in {**kwargs, "tidy": True}.items()
        }
        stored = _stored_rows(path, spec)
        if stored is None:
            if "start" not in options:
                msg = f"{path} holds no rows yet: give a start date for the first run."
                raise ValueError(msg)
            fresh = self._fetch(spec.key, options)
        else:
            _refuse_other_period(path, stored, str(options.get("period_type", "day")))
            if "start" in options:
                fresh = self._fetch_for(path, spec, stored, options)
            else:
                fresh = self._fetch_update(path, spec, stored, options, lookback_days)
        # wrapkit's update_frame reads the stored rows, picks the new and
        # revised ones (``value`` or ``unit`` changed), upserts them and writes
        # the file with the same bytes on every run. The tidy shape sorts by
        # its dimensions first, then by date.
        result = update_frame(
            path,
            fresh,
            keys,
            [*spec.dims, "date"],
            value_cols=["value", "unit"],
            number_cols=["value"],
        )
        if result.created:
            _log.info("Created %s with %d rows", path, result.rows)
        elif not result.written:
            _log.info("%s is already up to date", path)
        else:
            _log.info(
                "Upserted %d new/revised rows into %s (%d rows total)",
                len(result.changes),
                path,
                result.rows,
            )
        return result.changes
