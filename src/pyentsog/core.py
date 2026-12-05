"""
Client and helpers for the ENTSOG Transparency Platform API.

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
current (:meth:`~EntsogClient.update_csv`) and caches raw answers on disk.

The module also defines a small :class:`_Cli` facade that `python-fire
<https://github.com/google/python-fire>`_ turns into a command-line interface.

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
    entsog-api interconnections --from-zone ES --to-zone FR
    entsog-api physical-flows --start 2024-01 --point-directions ES-TSO-0006ITP-00304exit
    entsog-api update-csv flows.csv operational --indicators "Physical Flow" --start 2020
"""

from __future__ import annotations

import math  # Spots NaN filter values.
import re  # Field-name casing, endpoint names and error pages.
from collections.abc import Iterable  # Tells one filter value from several.
from dataclasses import dataclass  # Builds the immutable Dataset value type.
from pathlib import Path  # Cross-platform paths for the cache and outputs.
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, overload
from urllib.parse import parse_qsl  # Reads the CLI's query filters.

import pandas as pd  # The tabular data type returned throughout.
import requests  # HTTP client for the ENTSOG API.

# Shared plumbing of the wrappers (logging, cache, retries, frames, CLI).
from wrapkit.cache import DEFAULT_CACHE_DIR, DiskCache, resolve_cache_dir
from wrapkit.cli import as_text, resolve_out, run, set_parse_fns
from wrapkit.frames import as_polars as _to_polars
from wrapkit.frames import period_end, period_start, snake, tidy_frame
from wrapkit.http import (
    RateLimit,
    RetryPolicy,
    Throttle,
    get_with_retries,
    user_agent,
)
from wrapkit.incremental import read_existing, select_new, upsert
from wrapkit.io import write_frame
from wrapkit.log import configure_logging, loggable, package_logger

if TYPE_CHECKING:
    # Imported only for type checking; these names are used purely in annotations.
    import datetime as dt
    from collections.abc import Mapping, Sequence

    import polars as pl
    from wrapkit.cache import CacheDir
    from wrapkit.io import FrameFormat

# Only the public surface is exported; helpers and the CLI facade stay private.
__all__ = [
    "BASE_URL",
    "CAPACITY_INDICATORS",
    "DATASETS",
    "DEFAULT_CACHE_DIR",
    "INDICATORS",
    "RATE_LIMIT",
    "ZONE_INDICATORS",
    "Dataset",
    "EntsogClient",
    "main",
]

# Package name, also the cache directory under ``~/.cache``.
_PACKAGE = "pyentsog"

# Distribution name, for the polars install hint.
_DIST = "entsog-api"

#: Root of the ENTSOG Transparency Platform API.
BASE_URL = "https://transparency.entsog.eu/api/v1"

#: The request limit this client enforces. ENTSOG publishes no number: clause
#: 4.7 of its terms of use bars automatic extraction that reduces the
#: platform's performance and lets it block users who download 7.5 times more
#: than the average user, so the client keeps to one request per second.
RATE_LIMIT = RateLimit(
    requests_per_second=1.0,
    source=(
        "no published limit; client default. ENTSOG terms of use, clause 4.7: "
        "https://transparency.entsog.eu/pdf/Terms_and_Conditions_of_Use.pdf "
        "(read 2026-12-05)"
    ),
)

# Throttle key: every client in this process shares one request budget.
_RATE_KEY = "transparency.entsog.eu"

# Browser-like User-Agent naming this project.
_USER_AGENT = user_agent("entsog-api", "0.1", "https://github.com/hmorao95/entsog-api")

# Rows asked for per page. Pages of this size answer in a couple of seconds,
# well inside the platform's 60-second limit.
_PAGE_SIZE = 5_000

# Safety cap on the pages read for one request.
_MAX_PAGES = 1_000

# Statuses worth another try. A 500 is left out on purpose: the platform
# answers a query that is too heavy with a 500 page, and repeating it would
# only add load.
_RETRY_STATUSES = frozenset({429, 502, 503, 504})

# A gas day starts at 06:00 Central European (summer) time, the wall-clock
# time in which the API writes its periods.
_GAS_DAY_START = pd.Timedelta(hours=6)

# The body of the 404 answer to a query that matches nothing.
_NO_DATA = "no result found"

# An endpoint name: letters only (``operationaldatas``, ``cmpAuctions``).
_ENDPOINT = re.compile(r"^[A-Za-z]+$")

# The package logger. As a library it only emits records; the NullHandler keeps
# them silent until an application (or the CLI) attaches a handler.
_log = package_logger(_PACKAGE)

# Marks the handlers the CLI installs, so reconfiguring replaces them.
_CLI_HANDLER_FLAG = "_pyentsog_cli_handler"

#: Granularity of point data: ``"day"`` (gas days) or ``"hour"``.
PeriodType = Literal["day", "hour"]


# --------------------------------------------------------------------------- #
# Indicators
# --------------------------------------------------------------------------- #
# Point indicators by group, spelled as the API expects (values are
# case-sensitive). Checked against the live API and the API manual v3.0.
_INDICATOR_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("flow", ("Physical Flow", "Nomination", "Renomination", "Allocation")),
    (
        "capacity",
        (
            "Firm Technical",
            "Firm Booked",
            "Firm Available",
            "Interruptible Total",
            "Interruptible Booked",
            "Interruptible Available",
        ),
    ),
    (
        "interruption",
        (
            "Planned interruption of firm capacity",
            "Unplanned interruption of firm capacity",
            "Planned interruption of interruptible capacity",
            "Actual interruption of interruptible capacity",
        ),
    ),
    (
        "quality",
        ("GCV", "Wobbe Index", "Methane Content", "Hydrogen Content", "Oxygen Content"),
    ),
    (
        "cmp",
        (
            "Available through Oversubscription",
            "Available through Surrender",
            "Available through UIOLI long-term",
            "Available through UIOLI short-term",
        ),
    ),
)

#: The point indicators of ``operationaldatas``, spelled as the API expects.
INDICATORS: tuple[str, ...] = tuple(i for _, group in _INDICATOR_GROUPS for i in group)

#: The capacity indicators :meth:`EntsogClient.capacities` fetches by default.
CAPACITY_INDICATORS: tuple[str, ...] = dict(_INDICATOR_GROUPS)["capacity"]

#: The balancing-zone indicators of ``aggregateddata``.
ZONE_INDICATORS: tuple[str, ...] = (
    "Physical Flow",
    "Nomination/Renomination",
    "Allocation",
)

# Lower-case spelling to the API's spelling, plus the plural the old manual
# printed ("Nominations"), which the API does not know.
_CANONICAL: dict[str, str] = {
    **{i.lower(): i for i in (*INDICATORS, *ZONE_INDICATORS)},
    "nominations": "Nomination",
    "renominations": "Renomination",
    "allocations": "Allocation",
    "physical flows": "Physical Flow",
}


def _indicator(name: str) -> str:
    """
    Return an indicator in the API's spelling.

    Matching ignores case and surrounding spaces; an unknown name is passed on
    unchanged, so indicators added to the platform later still work.

    Args:
        name (str): The indicator as given.

    Returns:
        str: The API spelling.
    """
    text = str(name).strip()
    return _CANONICAL.get(text.lower(), text)


# --------------------------------------------------------------------------- #
# Datasets (point and zone data)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Dataset:
    """
    Describe one of the two time-series datasets: point or zone data.

    Attributes:
        key (str): Short name used throughout the package (``operational``).
        endpoint (str): The API endpoint (``operationaldatas``).
        title (str): Human-readable description.
        keys (tuple[str, ...]): Columns that identify a row besides its date;
            with ``date``, the upsert key of :meth:`EntsogClient.update_csv`.
        dims (tuple[str, ...]): The dimension columns of the tidy shape: the
            keys plus readable labels.
        compact (tuple[str, ...]): The columns the CLI prints.
    """

    key: str
    endpoint: str
    title: str
    keys: tuple[str, ...]
    dims: tuple[str, ...]
    compact: tuple[str, ...]


_DATASET_LIST = (
    Dataset(
        "operational",
        "operationaldatas",
        "Point data: flows, nominations, allocations, capacities, gas quality",
        ("indicator", "point_key", "operator_key", "direction_key"),
        (
            "indicator",
            "point_key",
            "point_label",
            "operator_key",
            "operator_label",
            "direction_key",
        ),
        (
            "gas_day",
            "period_from",
            "indicator",
            "operator_key",
            "point_key",
            "point_label",
            "direction_key",
            "value",
            "unit",
            "flow_status",
        ),
    ),
    Dataset(
        "aggregated",
        "aggregateddata",
        "Zone data: flows, nominations and allocations by balancing zone",
        (
            "indicator",
            "bz_key",
            "operator_key",
            "direction_key",
            "adjacent_systems_key",
        ),
        (
            "indicator",
            "bz_key",
            "bz_short",
            "operator_key",
            "operator_label",
            "direction_key",
            "adjacent_systems_key",
            "adjacent_systems_label",
        ),
        (
            "gas_day",
            "indicator",
            "bz_key",
            "operator_key",
            "direction_key",
            "adjacent_systems_label",
            "value",
            "unit",
            "flow_status",
        ),
    ),
)

#: The time-series datasets by short key: ``operational`` and ``aggregated``.
DATASETS: dict[str, Dataset] = {d.key: d for d in _DATASET_LIST}


def _dataset(name: str) -> Dataset:
    """
    Return a dataset by key.

    Args:
        name (str): ``operational`` or ``aggregated``.

    Returns:
        Dataset: Its description.

    Raises:
        ValueError: If the key is unknown.
    """
    spec = DATASETS.get(str(name).strip().lower())
    if spec is None:
        msg = f"Unknown dataset {name!r}: use one of {', '.join(DATASETS)}."
        raise ValueError(msg)
    return spec


# --------------------------------------------------------------------------- #
# Reference lists: the columns kept unless full=True
# --------------------------------------------------------------------------- #
_OPERATOR_COLUMNS = (
    "operator_key",
    "operator_label",
    "operator_label_long",
    "operator_country_key",
    "operator_country_label",
    "operator_type_label",
    "operator_type_label_long",
    "tso_eic_code",
    "tso_display_name",
    "membership_label",
    "gas_day_start_hour",
    "last_update_date_time",
)

_ZONE_COLUMNS = (
    "bz_key",
    "bz_label",
    "bz_label_long",
    "bz_eic_code",
    "bz_manager_key",
    "bz_manager_label",
    "is_deactivated",
    "replaced_by",
    "replaced_since",
)

_POINT_COLUMNS = (
    "point_key",
    "point_label",
    "point_type",
    "commercial_type",
    "infrastructure_label",
    "is_cross_border",
    "eu_crossing",
    "is_interconnection",
    "is_import",
    "import_from_country_key",
    "has_virtual_point",
    "virtual_point_key",
    "virtual_point_label",
    "has_data",
    "is_planned",
    "is_invalid",
    "point_eic_code",
)

_INTERCONNECTION_COLUMNS = (
    "point_key",
    "point_label",
    "from_country_key",
    "from_bz_key",
    "from_bz_label",
    "from_operator_key",
    "from_operator_label",
    "from_direction_key",
    "from_point_direction",
    "from_has_data",
    "to_country_key",
    "to_bz_key",
    "to_bz_label",
    "to_operator_key",
    "to_operator_label",
    "to_direction_key",
    "to_point_direction",
    "to_has_data",
    "from_infrastructure_type_label",
    "to_infrastructure_type_label",
    "valid_from",
    "valid_to",
    "is_invalid",
)

_POINT_DIRECTION_COLUMNS = (
    "point_key",
    "point_label",
    "operator_key",
    "operator_label",
    "direction_key",
    "point_direction",
    "has_data",
    "tso_eic_code",
    "tso_item_identifier",
    "tso_country",
    "tso_balancing_zone",
    "adjacent_operator_key",
    "adjacent_country",
    "adjacent_zones",
    "cross_border_point_type",
    "eu_relationship",
    "point_type",
    "valid_from",
    "valid_to",
)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
# Field names no casing rule can split.
_SNAKE_FIXES = {"validto": "valid_to"}


def _snake(name: str) -> str:
    """
    Convert an ENTSOG field name to snake_case.

    Keeps acronyms together, including the platform's lower-case-first
    spellings: ``tSOCountry`` becomes ``tso_country``, ``isCAMRelevant``
    ``is_cam_relevant`` and ``tpTsoGCVMin`` ``tp_tso_gcv_min``.

    Args:
        name (str): The raw field name.

    Returns:
        str: The snake_case column name.
    """
    if name in _SNAKE_FIXES:
        return _SNAKE_FIXES[name]
    # ENTSOG writes some acronyms with a lower-case first letter (tSOCountry).
    if re.match(r"^[a-z][A-Z]{2}", name):
        name = name[:1].upper() + name[1:]
    return snake(name, acronyms=True)


def _as_list(values: str | Iterable[object] | None) -> list[str]:
    """
    Normalise a filter value to a list of non-empty strings.

    A single string is one value. ``None`` gives an empty list, and missing
    entries (``None``, ``NaN``, ``pd.NA``, as in a column of
    :meth:`EntsogClient.interconnections`) are skipped.

    Args:
        values (str | Iterable[object] | None): One value, several, or none.

    Returns:
        list[str]: The values as trimmed strings.
    """
    if values is None:
        return []
    items = [values] if isinstance(values, str) else list(values)
    texts = [str(v).strip() for v in items if not _missing(v)]
    return [t for t in texts if t]


def _filter(values: str | Iterable[object] | None, name: str) -> list[str] | None:
    """
    Normalise an optional filter argument, refusing an empty one.

    ``None`` means no filter. A filter that is given but holds no value (an
    empty list or string, or only missing entries, as in an empty column of
    :meth:`EntsogClient.interconnections`) would otherwise be dropped and the
    query would cover all of Europe.

    Args:
        values (str | Iterable[object] | None): The filter, or ``None``.
        name (str): The argument name, for the error message.

    Returns:
        list[str] | None: The values as trimmed strings, or ``None``.

    Raises:
        ValueError: If the filter is given but empty.
    """
    if values is None:
        return None
    items = _as_list(values)
    if not items:
        msg = (
            f"{name} was given but holds no value (it is empty or all missing); "
            "pass None for no filter."
        )
        raise ValueError(msg)
    return items


def _missing(value: object) -> bool:
    """
    Tell whether a scalar is a missing value.

    Args:
        value (object): Any value.

    Returns:
        bool: ``True`` for ``None``, ``NaN``, ``NaT`` and ``pd.NA``.
    """
    if value is None or value is pd.NA or value is pd.NaT:
        return True
    return isinstance(value, float) and math.isnan(value)


def _is_many(value: object) -> TypeGuard[Iterable[object]]:
    """
    Tell a list of filter values from a single one.

    Args:
        value (object): A filter value.

    Returns:
        TypeGuard[Iterable[object]]: ``True`` for an iterable other than text.
    """
    return isinstance(value, Iterable) and not isinstance(value, (str, bytes))


def _strip_key(value: object) -> str:
    """
    Normalise a balancing-zone or country key for comparison.

    Zone keys are padded with dashes to different lengths (``ES---------``,
    ``FR----------``), so ``"ES"`` and ``"es"`` should match ``ES---------``.

    Args:
        value (object): A key.

    Returns:
        str: The key upper-cased, without trailing dashes.
    """
    return str(value).strip().rstrip("-").upper()


def _matches(series: pd.Series[Any], wanted: Iterable[str]) -> pd.Series[bool]:
    """
    Flag the cells of a key column that equal one of the wanted keys.

    Args:
        series (pd.Series[Any]): A key column (missing cells never match).
        wanted (Iterable[str]): Keys, compared with :func:`_strip_key`.

    Returns:
        pd.Series[bool]: The mask.
    """
    targets = {_strip_key(w) for w in wanted}
    text = series.astype("string").str.rstrip("-").str.upper()
    return text.isin(targets).fillna(value=False).astype(bool)


def _direction(value: str | None) -> str | None:
    """
    Validate a flow direction.

    Args:
        value (str | None): ``entry``, ``exit`` (any case) or ``None``.

    Returns:
        str | None: The lower-case direction, or ``None``.

    Raises:
        ValueError: If the value is neither.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if text not in {"entry", "exit"}:
        msg = f"direction must be 'entry' or 'exit', got {value!r}."
        raise ValueError(msg)
    return text


def _days(
    start: str | dt.date, end: str | dt.date | None
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """
    Turn inclusive period bounds into the first and last gas day.

    A bound is a period: ``2024``, ``2024-Q2``, ``2024-06`` or a day. ``start``
    is the first day of its period and ``end`` the last day of its period
    (``end="2024"`` runs through 2024-12-31); no ``end`` means today.

    Args:
        start (str | dt.date): Inclusive lower bound.
        end (str | dt.date | None): Inclusive upper bound, or ``None``.

    Returns:
        tuple[pd.Timestamp, pd.Timestamp]: The first and last gas day.

    Raises:
        ValueError: If a bound cannot be parsed or ``start`` is after ``end``.
    """
    first = period_start(str(start)).normalize()
    if end is None:
        last = pd.Timestamp.today().normalize()
    else:
        text = str(end)
        upper = period_end(text)
        # A day or timestamp parses to itself and is inclusive; a year,
        # quarter or month label ends the day before its exclusive bound.
        last = (
            upper.normalize()
            if upper == period_start(text)
            else upper - pd.Timedelta(days=1)
        )
    if first > last:
        msg = f"start ({start}) is after end ({end})."
        raise ValueError(msg)
    return first, last


def _month_chunks(
    first: pd.Timestamp, last: pd.Timestamp, months: int
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """
    Split an inclusive range of days at calendar-month boundaries.

    Args:
        first (pd.Timestamp): First day.
        last (pd.Timestamp): Last day (inclusive).
        months (int): Calendar months per chunk.

    Returns:
        list[tuple[pd.Timestamp, pd.Timestamp]]: Consecutive inclusive
        ``(first, last)`` day pairs covering the range.
    """
    chunks: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    low = first
    while low <= last:
        boundary = pd.Timestamp(year=low.year, month=low.month, day=1) + pd.DateOffset(
            months=months
        )
        high = min(boundary - pd.Timedelta(days=1), last)
        chunks.append((low, high))
        low = high + pd.Timedelta(days=1)
    return chunks


def _iso_day(stamp: pd.Timestamp) -> str:
    """
    Format a day as the API's ``YYYY-MM-DD``.

    Args:
        stamp (pd.Timestamp): The day.

    Returns:
        str: The date text.
    """
    return stamp.strftime("%Y-%m-%d")


def _is_no_data(body: object) -> bool:
    """
    Tell whether an answer is the platform's "No result found" message.

    Args:
        body (object): The decoded JSON.

    Returns:
        bool: ``True`` for ``{"message": "No result found"}``.
    """
    return isinstance(body, dict) and _NO_DATA in str(body.get("message", "")).lower()


def _records(payload: Mapping[str, Any], endpoint: str) -> list[dict[str, Any]]:
    """
    Pull the list of rows out of an answer.

    Args:
        payload (Mapping[str, Any]): The decoded ``{"meta": ..., name: [...]}``.
        endpoint (str): The endpoint, for the error message.

    Returns:
        list[dict[str, Any]]: The rows (empty for a "No result found" answer).

    Raises:
        RuntimeError: If the answer holds no list of rows.
    """
    for key, value in payload.items():
        if key != "meta" and isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
    if _is_no_data(payload):
        return []
    msg = f"Unexpected answer for {endpoint}: {str(payload)[:200]}"
    raise RuntimeError(msg)


def _page_size(payload: Mapping[str, Any], default: int) -> int:
    """
    Return how many rows a page held before the server's own filtering.

    Args:
        payload (Mapping[str, Any]): The decoded page.
        default (int): Fallback when ``meta.total`` is missing or odd.

    Returns:
        int: ``meta.total``, or ``default``.
    """
    meta = payload.get("meta")
    total = meta.get("total") if isinstance(meta, dict) else None
    try:
        return int(total) if total is not None else default
    except (TypeError, ValueError):
        return default


def _frame(rows: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    """
    Build a DataFrame from API rows with snake_case column names.

    Args:
        rows (Sequence[Mapping[str, Any]]): The decoded rows.

    Returns:
        pd.DataFrame: One row per record, columns renamed.
    """
    frame = pd.DataFrame(list(rows))
    return frame.rename(columns={c: _snake(str(c)) for c in frame.columns})


def _point_direction(
    frame: pd.DataFrame, operator: str, point: str, direction: str
) -> pd.Series[Any]:
    """
    Build the ``pointDirection`` key: operator, point and direction run together.

    Args:
        frame (pd.DataFrame): The reference rows.
        operator (str): Column holding the operator key.
        point (str): Column holding the point key.
        direction (str): Column holding ``entry`` or ``exit``.

    Returns:
        pd.Series[Any]: Keys such as ``ES-TSO-0006ITP-00304exit``; missing when
        a part is missing.
    """
    parts = frame.reindex(columns=[operator, point, direction]).astype("string")
    return parts[operator] + parts[point] + parts[direction]


def _keep(frame: pd.DataFrame, columns: Sequence[str], *, full: bool) -> pd.DataFrame:
    """
    Keep the curated reference columns that are present, unless ``full``.

    Args:
        frame (pd.DataFrame): The full reference frame.
        columns (Sequence[str]): The curated columns, in order.
        full (bool): Return every column instead.

    Returns:
        pd.DataFrame: The frame with a fresh index.
    """
    if not full:
        frame = frame[[c for c in columns if c in frame.columns]]
    return frame.reset_index(drop=True)


def _local_gas_day(period_from: pd.Series[Any]) -> pd.Series[Any]:
    """
    Return the gas day of each period start.

    The API writes times in Central European (summer) time, and a gas day runs
    from 06:00 to 06:00 local time, so the gas day is the date of the local
    start time six hours earlier.

    Args:
        period_from (pd.Series[Any]): ISO times such as
            ``2024-01-01T06:00:00+01:00``.

    Returns:
        pd.Series[Any]: The gas days, ``datetime64[ns]`` at midnight.
    """
    local = pd.to_datetime(
        period_from.astype("string").str.slice(0, 19),
        errors="coerce",
        format="%Y-%m-%dT%H:%M:%S",
    )
    return (local - _GAS_DAY_START).dt.normalize().astype("datetime64[ns]")


def _data_frame(rows: Sequence[Mapping[str, Any]], spec: Dataset) -> pd.DataFrame:
    """
    Type the rows of a time-series answer.

    Adds a ``gas_day`` column first; ``period_from``, ``period_to`` and
    ``last_update_date_time`` become UTC timestamps and ``value`` float. Rows
    are sorted by the dataset's keys and period start.

    Args:
        rows (Sequence[Mapping[str, Any]]): The decoded rows.
        spec (Dataset): The dataset they belong to.

    Returns:
        pd.DataFrame: The typed rows.
    """
    frame = _frame(rows)
    base = ["period_from", "period_to", *spec.dims, "value", "unit"]
    for col in base:
        if col not in frame.columns:
            frame[col] = pd.Series(pd.NA, index=frame.index, dtype="object")
    frame.insert(0, "gas_day", _local_gas_day(frame["period_from"]))
    for col in ("period_from", "period_to", "last_update_date_time"):
        if col in frame.columns:
            frame[col] = pd.to_datetime(
                frame[col], utc=True, errors="coerce", format="ISO8601"
            )
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce").astype("float64")
    order = [*spec.keys, "period_from"]
    return frame.sort_values(order, kind="stable").reset_index(drop=True)


def _to_tidy(frame: pd.DataFrame, spec: Dataset, period_type: str) -> pd.DataFrame:
    """
    Reshape typed rows to the tidy long shape.

    ``date`` is the gas day for daily data and the hour's start in UTC
    (timezone-naive) for hourly data. Rows without a value (exemptions and
    the platform's stray one-hour records) are dropped; if a key still
    repeats, the most recently updated row wins.

    Args:
        frame (pd.DataFrame): Rows from :func:`_data_frame`.
        spec (Dataset): Their dataset.
        period_type (str): ``day`` or ``hour``.

    Returns:
        pd.DataFrame: ``date``, the dataset's dims, ``value``, ``unit``.
    """
    data = frame.dropna(subset=["value"])
    date = (
        data["period_from"].dt.tz_convert("UTC").dt.tz_localize(None)
        if period_type == "hour"
        else data["gas_day"]
    )
    data = data.assign(date=date)
    if "last_update_date_time" in data.columns:
        data = data.sort_values("last_update_date_time", kind="stable")
    data = data.drop_duplicates(subset=["date", *spec.keys], keep="last")
    return tidy_frame(data, spec.dims)


def _squash(text: str) -> str:
    """
    Strip HTML tags and collapse whitespace.

    Args:
        text (str): A fragment of HTML or text.

    Returns:
        str: Plain text on one line.
    """
    return " ".join(re.sub(r"<[^>]+>", " ", text).split())


def _error_text(resp: requests.Response) -> str:
    """
    Extract a short message from an error answer.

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


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class EntsogClient:
    """
    Client for the ENTSOG Transparency Platform API.

    One instance lists the reference data (operators, points, balancing
    zones, interconnections, operator point directions) and pulls point and
    zone time series into typed DataFrames, chunking long date ranges by
    month and paging within each chunk. Retries, a request throttle and an
    on-disk cache of raw answers are handled internally. No API key is
    needed.

    Args:
        cache_dir (str | Path | None): Directory for cached JSON answers.
            Defaults to :data:`DEFAULT_CACHE_DIR`, i.e. ``~/.cache/pyentsog``
            (resolved when the client is built). ``None`` (or ``""``)
            disables on-disk caching.
        cache_ttl_hours (float): How long a cached answer stays fresh.
        timeout (float): Per-request timeout in seconds. The platform stops
            any query after 60 seconds.
        requests_per_second (float | None): Network-request rate (cache hits
            are never throttled). ``None`` or ``0`` means
            :data:`RATE_LIMIT`, one request per second; a slower rate is
            allowed, a faster one raises ``RateLimitError``. The throttle
            cannot be turned off and is shared by every client in the
            process, and it gates every attempt, retries and pages included.
        max_retries (int): Retries after a 429/502/503/504 answer or a
            dropped connection, with exponential back-off.
        chunk_months (int): Calendar months per request for time series;
            ENTSOG recommends monthly windows.
        session (requests.Session | None): Optional pre-configured session.
    """

    def __init__(
        self,
        cache_dir: CacheDir = DEFAULT_CACHE_DIR,
        cache_ttl_hours: float = 24.0,
        timeout: float = 90.0,
        requests_per_second: float | None = None,
        max_retries: int = 4,
        chunk_months: int = 1,
        session: requests.Session | None = None,
    ) -> None:
        """
        Initialise the client; performs no network access.

        Args:
            cache_dir (str | Path | None): Where to cache answers; omit it (or
                pass :data:`DEFAULT_CACHE_DIR`) for the default, ``None`` to
                disable disk caching.
            cache_ttl_hours (float): Freshness window for cached answers.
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
        self.cache_dir = resolve_cache_dir(cache_dir, _PACKAGE)
        self._cache = DiskCache(self.cache_dir, cache_ttl_hours * 3600.0, logger=_log)
        self.timeout = timeout
        self.chunk_months = chunk_months
        self._policy = RetryPolicy(
            max_retries=max_retries, statuses=_RETRY_STATUSES, backoff=2.0
        )
        if session is None:
            session = requests.Session()
            session.headers["User-Agent"] = _USER_AGENT
        self.session = session
        self._throttle = Throttle(
            requests_per_second, _log, limit=RATE_LIMIT, key=_RATE_KEY
        )

    def __repr__(self) -> str:
        """
        Describe the client.

        Returns:
            str: ``EntsogClient(cache_dir=..., chunk_months=...)``.
        """
        return (
            f"EntsogClient(cache_dir={self.cache_dir!r}, "
            f"chunk_months={self.chunk_months})"
        )

    # ------------------------------------------------------------------ #
    # HTTP + cache
    # ------------------------------------------------------------------ #
    def _request(
        self, endpoint: str, params: Sequence[tuple[str, str]] = ()
    ) -> dict[str, Any] | None:
        """
        Perform one GET below :data:`BASE_URL` and return the decoded JSON.

        Serves a fresh cached answer when one exists; otherwise calls the API
        (retrying 429/502/503/504 answers and dropped connections), turns an
        HTTP error into a short message and caches the answer. The "No result
        found" 404 is not an error: it comes back (and is cached) as ``None``.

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
        url = f"{BASE_URL}/{endpoint}"
        hit, cached = self._cache.get(url, params)
        if hit:
            return cached if isinstance(cached, dict) else None
        _log.debug("GET %s %s", endpoint, loggable(params, ()))
        resp = get_with_retries(
            self.session,
            url,
            policy=self._policy,
            throttle=self._throttle,
            logger=_log,
            label=endpoint,
            params=list(params),
            timeout=self.timeout,
        )
        payload: dict[str, Any] | None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if _is_no_data(body):
            payload = None
        elif resp.status_code >= 400:  # ruff: ignore[magic-value-comparison] - HTTP error statuses
            msg = f"ENTSOG API error (HTTP {resp.status_code}) for {endpoint}: {_error_text(resp)}"
            if resp.status_code == 500:  # ruff: ignore[magic-value-comparison] - the "query too heavy" page
                msg += " (narrow the query: point directions, a shorter range, fewer indicators)"
            raise RuntimeError(msg)
        elif isinstance(body, dict):
            payload = body
        else:
            msg = f"Unexpected answer for {endpoint}: {(resp.text or '')[:200]}"
            raise RuntimeError(msg)
        self._cache.put(url, params, payload)
        return payload

    def _rows(
        self,
        endpoint: str,
        params: Sequence[tuple[str, str]] = (),
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Fetch every row of a query, page by page.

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
        Read any endpoint into a DataFrame, paging automatically.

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
        List the indicators, spelled as the API expects.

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
        List the operators: TSOs, storage and LNG operators, and others.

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
        List the balancing zones.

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
        List the main points shown on the platform's map.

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
        List the interconnections: each links an exit system to an entry system.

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
        List the operator point directions (``operatorpointdirections``).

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
        Turn balancing zones given loosely (``"ES"``) into exact keys.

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
    ) -> pd.DataFrame:
        """
        Fetch a time series in month chunks and type it.

        Daily ``to`` is inclusive, hourly ``to`` exclusive, so hourly chunks
        ask for one day more. Rows repeated across chunks are dropped (by
        ``id``) and rows outside the requested gas days are cut.

        Args:
            spec (Dataset): The dataset.
            params (Sequence[tuple[str, str]]): Filters (no dates).
            start (str | dt.date): Inclusive first period.
            end (str | dt.date | None): Inclusive last period; today if ``None``.
            period_type (str): ``day`` or ``hour``.

        Returns:
            pd.DataFrame: The typed rows (see :func:`_data_frame`).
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
        frame = _data_frame(rows, spec)
        inside = frame["gas_day"].between(first, last) | frame["gas_day"].isna()
        frame = frame[inside].reset_index(drop=True)
        _log.info(
            "%s: fetched %d rows in %d chunk(s)", spec.key, len(frame), len(chunks)
        )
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
        Build the filters of a point-data query.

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
        Fetch point data: flows, nominations, allocations, capacities, quality.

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
        frame = self._series(spec, params, start, end, period_type)
        if tidy:
            frame = _to_tidy(frame, spec, period_type)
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
        Physical gas flows by point, operator and direction.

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
        Daily firm and interruptible capacities by point, operator and direction.

        :meth:`operational_data` for the technical, booked and available
        capacities (:data:`CAPACITY_INDICATORS`), in ``kWh/d``.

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
        Fetch zone data: daily flows summed by balancing zone (``aggregateddata``).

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
        frame = self._series(spec, params, start, end, "day")
        if tidy:
            frame = _to_tidy(frame, spec, "day")
        return _to_polars(frame, _DIST) if as_polars else frame

    def _fetch(self, dataset: str, kwargs: Mapping[str, Any]) -> pd.DataFrame:
        """
        Run the data method of a dataset for a pandas result.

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
        Fetch a dataset and write the result.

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
        Fetch a dataset and write a CSV.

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
        Fetch a dataset and write an Excel workbook (sheet ``data``).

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
        Fetch a dataset and write a Parquet file.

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
        Fetch a dataset and write JSON records (ISO dates).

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
        Fetch only the tidy rows missing from an already-extracted set.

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

    def update_csv(
        self,
        path: str | Path,
        dataset: str,
        lookback_days: int = 90,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        Incrementally update a tidy CSV with new and revised rows.

        The CSV always holds the tidy shape. On the first run the full extract
        from ``start`` is written. Later runs re-fetch only from
        ``lookback_days`` before the last stored date (operators revise
        provisional data for weeks), then upsert on ``date`` and the dataset's
        keys: new rows are appended and changed values overwrite stale ones;
        stored history is kept.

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
            ValueError: If the file does not exist yet and no ``start`` is given.
        """
        path = Path(path)
        spec = _dataset(dataset)
        keys = ["date", *spec.keys]
        options = {**kwargs, "tidy": True}
        if "start" not in options and path.exists() and path.stat().st_size:
            dates = pd.read_csv(path, usecols=["date"], dtype=str)["date"].dropna()
            if not dates.empty:
                last = pd.to_datetime(dates, format="ISO8601").max().normalize()
                options["start"] = (last - pd.Timedelta(days=lookback_days)).date()
        if "start" not in options:
            msg = f"{path} does not exist yet: give a start date for the first run."
            raise ValueError(msg)
        fresh = self._fetch(spec.key, options)
        prior = read_existing(path, fresh, ["value"])
        if prior.empty:
            write_frame(fresh, path, "csv")
            _log.info("Created %s with %d rows", path, len(fresh))
            return fresh
        delta = select_new(fresh, prior, keys, ["value", "unit"])
        if delta.empty:
            _log.info("%s is already up to date", path)
            return delta
        # The tidy shape sorts by its dimensions first, then by date.
        combined = upsert(prior, fresh, keys, [*spec.dims, "date"])
        write_frame(combined, path, "csv")
        _log.info(
            "Upserted %d new/revised rows into %s (%d rows total)",
            len(delta),
            path,
            len(combined),
        )
        return delta


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
# Bare boolean flags pinned to True by main(), so ``--tidy`` works anywhere.
_BOOL_FLAGS = ("tidy", "full", "has_data")

# CLI arguments kept as typed: python-fire would read ``ES,FR`` as a tuple and
# ``ITP-00304`` could look like arithmetic. Several values are separated by
# ``;`` or ``,``.
_RAW_TEXT_ARGS = (
    "dataset",
    "endpoint",
    "params",
    "country",
    "from_country",
    "to_country",
    "from_zone",
    "to_zone",
    "operator",
    "point",
    "indicators",
    "point_directions",
    "points",
    "operators",
    "direction",
    "zones",
    "countries",
    "adjacent_systems",
    "period_type",
)

# The keyword arguments update-csv forwards to each dataset's method.
_UPDATE_ARGS: dict[str, frozenset[str]] = {
    "operational": frozenset(
        {
            "indicators",
            "point_directions",
            "points",
            "operators",
            "direction",
            "period_type",
        }
    ),
    "aggregated": frozenset(
        {
            "indicators",
            "zones",
            "countries",
            "operators",
            "direction",
            "adjacent_systems",
        }
    ),
}


def _split(value: object) -> list[str] | None:
    """
    Split a CLI multi-value argument on ``;`` or ``,``.

    Args:
        value (object): The raw argument (a string, or a tuple Fire made).

    Returns:
        list[str] | None: The trimmed values, or ``None`` when not given.
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = ",".join(str(v) for v in value)
    return [v.strip() for v in re.split(r"[;,]", str(value)) if v.strip()]


class _Cli:
    """
    Command-line facade over :class:`EntsogClient`, exposed through python-fire.

    Each method becomes a subcommand. Tables are returned as text; with
    ``--out`` the result is written instead (the suffix picks CSV, Excel,
    Parquet or JSON) and a bare filename goes into ``outputs/``. Arguments
    taking several values separate them with ``;`` or ``,``.

    The constructor's parameters become global flags, accepted with any
    command: ``--log-level`` and ``--log-file``.
    """

    def __init__(self, log_level: str = "WARNING", log_file: str | None = None) -> None:
        """
        Set up CLI logging and a default :class:`EntsogClient`.

        Tests replace ``_client`` with a client fed by a fake API.

        Args:
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
        """
        configure_logging(
            _log,
            log_level,
            resolve_out(log_file) if log_file else None,
            flag=_CLI_HANDLER_FLAG,
        )
        self._client = EntsogClient()

    @staticmethod
    def _show(frame: pd.DataFrame, out: str | None, compact: Sequence[str] = ()) -> str:
        """
        Render a frame as text, or write it to ``out``.

        Args:
            frame (pd.DataFrame): The result.
            out (str | None): Destination; the suffix picks the format.
            compact (Sequence[str]): Columns to print (all when empty); a file
                always gets every column.

        Returns:
            str: The table, or a status line naming the file written.
        """
        if out:
            written = write_frame(frame, resolve_out(out))
            _log.info("Wrote %d rows to %s", len(frame), written)
            return f"Wrote {len(frame):,} rows -> {written}"
        if compact:
            frame = frame[[c for c in compact if c in frame.columns]]
        return frame.to_string(index=False)

    def indicators(self) -> str:
        """
        List the indicators, spelled as the API expects.

        Returns:
            str: The table rendered as text.
        """
        return self._client.indicators().to_string(index=False)

    def operators(
        self, country: str | None = None, out: str | None = None, *, full: bool = False
    ) -> str:
        """
        List the operators.

        Args:
            country (str | None): Keep operators of this country.
            out (str | None): Write here instead of printing.
            full (bool): Every field instead of the main ones.

        Returns:
            str: The table, or a status line when ``out`` is used.
        """
        return self._show(self._client.operators(country, full=full), out)

    def balancing_zones(self, out: str | None = None, *, full: bool = False) -> str:
        """
        List the balancing zones.

        Args:
            out (str | None): Write here instead of printing.
            full (bool): Every field instead of the main ones.

        Returns:
            str: The table, or a status line when ``out`` is used.
        """
        return self._show(self._client.balancing_zones(full=full), out)

    def connection_points(self, out: str | None = None, *, full: bool = False) -> str:
        """
        List the main points on the platform's map.

        Args:
            out (str | None): Write here instead of printing.
            full (bool): Every field instead of the main ones.

        Returns:
            str: The table, or a status line when ``out`` is used.
        """
        return self._show(self._client.connection_points(full=full), out)

    def interconnections(
        self,
        country: str | None = None,
        from_country: str | None = None,
        to_country: str | None = None,
        from_zone: str | None = None,
        to_zone: str | None = None,
        out: str | None = None,
        *,
        full: bool = False,
    ) -> str:
        """
        List the interconnections, with their point-direction keys.

        Args:
            country (str | None): A country on either side.
            from_country (str | None): Country of the exit side.
            to_country (str | None): Country of the entry side.
            from_zone (str | None): Balancing zone of the exit side.
            to_zone (str | None): Balancing zone of the entry side.
            out (str | None): Write here instead of printing.
            full (bool): Every field instead of the main ones.

        Returns:
            str: The table, or a status line when ``out`` is used.
        """
        frame = self._client.interconnections(
            country, from_country, to_country, from_zone, to_zone, full=full
        )
        compact = () if full or out else _INTERCONNECTION_COLUMNS[:18]
        return self._show(frame, out, compact)

    def point_directions(
        self,
        operator: str | None = None,
        point: str | None = None,
        out: str | None = None,
        *,
        has_data: bool = False,
        full: bool = False,
    ) -> str:
        """
        List the operator point directions.

        Args:
            operator (str | None): An operator key.
            point (str | None): A point key.
            out (str | None): Write here instead of printing.
            has_data (bool): Only directions of TSOs that publish data.
            full (bool): Every field instead of the main ones.

        Returns:
            str: The table, or a status line when ``out`` is used.
        """
        frame = self._client.point_directions(
            operator, point, has_data=True if has_data else None, full=full
        )
        return self._show(frame, out)

    def operational_data(
        self,
        indicators: str,
        start: str,
        end: str | None = None,
        point_directions: str | None = None,
        points: str | None = None,
        operators: str | None = None,
        direction: str | None = None,
        period_type: str = "day",
        out: str | None = None,
        *,
        tidy: bool = False,
    ) -> str:
        """
        Fetch point data for any indicators.

        Args:
            indicators (str): Indicators, e.g. ``"Physical Flow;Nomination"``.
            start (str): Inclusive first gas day or period.
            end (str | None): Inclusive last gas day or period (today if not
                given).
            point_directions (str | None): Point-direction keys.
            points (str | None): Point keys.
            operators (str | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            period_type (str): ``day`` or ``hour``.
            out (str | None): Write here instead of printing.
            tidy (bool): Return the tidy long shape.

        Returns:
            str: The table (main columns), or a status line when ``out`` is
            used.
        """
        frame = self._client.operational_data(
            _split(indicators) or [],
            str(as_text(start)),
            as_text(end),
            _split(point_directions),
            _split(points),
            _split(operators),
            direction,
            _period(period_type),
            tidy=tidy,
        )
        compact = () if tidy else DATASETS["operational"].compact
        return self._show(frame, out, compact)

    def physical_flows(
        self,
        start: str,
        end: str | None = None,
        point_directions: str | None = None,
        points: str | None = None,
        operators: str | None = None,
        direction: str | None = None,
        period_type: str = "day",
        out: str | None = None,
        *,
        tidy: bool = False,
    ) -> str:
        """
        Fetch physical flows by point, operator and direction.

        Args:
            start (str): Inclusive first gas day or period.
            end (str | None): Inclusive last gas day or period.
            point_directions (str | None): Point-direction keys.
            points (str | None): Point keys.
            operators (str | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            period_type (str): ``day`` or ``hour``.
            out (str | None): Write here instead of printing.
            tidy (bool): Return the tidy long shape.

        Returns:
            str: The table (main columns), or a status line when ``out`` is
            used.
        """
        return self.operational_data(
            "Physical Flow",
            start,
            end,
            point_directions,
            points,
            operators,
            direction,
            period_type,
            out,
            tidy=tidy,
        )

    def capacities(
        self,
        start: str,
        end: str | None = None,
        point_directions: str | None = None,
        points: str | None = None,
        operators: str | None = None,
        direction: str | None = None,
        indicators: str | None = None,
        out: str | None = None,
        *,
        tidy: bool = False,
    ) -> str:
        """
        Fetch daily firm and interruptible capacities.

        Args:
            start (str): Inclusive first gas day or period.
            end (str | None): Inclusive last gas day or period.
            point_directions (str | None): Point-direction keys.
            points (str | None): Point keys.
            operators (str | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            indicators (str | None): Capacity indicators (all six when not
                given).
            out (str | None): Write here instead of printing.
            tidy (bool): Return the tidy long shape.

        Returns:
            str: The table (main columns), or a status line when ``out`` is
            used.
        """
        return self.operational_data(
            ";".join(_split(indicators) or CAPACITY_INDICATORS),
            start,
            end,
            point_directions,
            points,
            operators,
            direction,
            "day",
            out,
            tidy=tidy,
        )

    def aggregated_data(
        self,
        start: str,
        end: str | None = None,
        zones: str | None = None,
        countries: str | None = None,
        operators: str | None = None,
        direction: str | None = None,
        adjacent_systems: str | None = None,
        indicators: str = "Physical Flow",
        out: str | None = None,
        *,
        tidy: bool = False,
    ) -> str:
        """
        Fetch daily zone data by balancing zone.

        Args:
            start (str): Inclusive first gas day or period.
            end (str | None): Inclusive last gas day or period.
            zones (str | None): Balancing zones (``ES``, ``FR``, ``DE-THE``).
            countries (str | None): Country codes.
            operators (str | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            adjacent_systems (str | None): Adjacent-system keys.
            indicators (str): Zone indicators.
            out (str | None): Write here instead of printing.
            tidy (bool): Return the tidy long shape.

        Returns:
            str: The table (main columns), or a status line when ``out`` is
            used.
        """
        frame = self._client.aggregated_data(
            str(as_text(start)),
            as_text(end),
            _split(zones),
            _split(countries),
            _split(operators),
            direction,
            _split(adjacent_systems),
            _split(indicators) or [],
            tidy=tidy,
        )
        compact = () if tidy else DATASETS["aggregated"].compact
        return self._show(frame, out, compact)

    def query(
        self,
        endpoint: str,
        params: str | None = None,
        max_rows: int | None = None,
        out: str | None = None,
    ) -> str:
        """
        Read any endpoint (interruptions, urgentmarketmessages, cmpauctions, ...).

        Args:
            endpoint (str): The endpoint name.
            params (str | None): Filters as ``name=value`` pairs separated
                by ``&`` or ``;``, e.g. ``"from=2024-01-01&to=2024-01-31"``.
            max_rows (int | None): Stop after this many rows.
            out (str | None): Write here instead of printing.

        Returns:
            str: The table, or a status line when ``out`` is used.
        """
        options = dict(
            parse_qsl(str(params or "").replace(";", "&"), strict_parsing=False)
        )
        return self._show(self._client.query(endpoint, options, max_rows), out)

    def update_csv(
        self,
        path: str,
        dataset: str,
        start: str | None = None,
        lookback_days: int = 90,
        indicators: str | None = None,
        point_directions: str | None = None,
        points: str | None = None,
        operators: str | None = None,
        direction: str | None = None,
        period_type: str | None = None,
        zones: str | None = None,
        countries: str | None = None,
        adjacent_systems: str | None = None,
    ) -> str:
        """
        Incrementally update a tidy CSV and report the row count.

        Args:
            path (str): CSV to create or update; a bare name goes to ``outputs/``.
            dataset (str): ``operational`` or ``aggregated``.
            start (str | None): First gas day on the initial run.
            lookback_days (int): Days re-fetched before the last stored date.
            indicators (str | None): Indicators.
            point_directions (str | None): Point-direction keys (operational).
            points (str | None): Point keys (operational).
            operators (str | None): Operator keys.
            direction (str | None): ``entry`` or ``exit``.
            period_type (str | None): ``day`` or ``hour`` (operational).
            zones (str | None): Balancing zones (aggregated).
            countries (str | None): Country codes (aggregated).
            adjacent_systems (str | None): Adjacent-system keys (aggregated).

        Returns:
            str: A status line with the number of rows added or revised.

        Raises:
            ValueError: If an option does not apply to the dataset.
        """
        spec = _dataset(dataset)
        given: dict[str, Any] = {
            "indicators": _split(indicators),
            "point_directions": _split(point_directions),
            "points": _split(points),
            "operators": _split(operators),
            "direction": direction,
            "period_type": _period(period_type) if period_type else None,
            "zones": _split(zones),
            "countries": _split(countries),
            "adjacent_systems": _split(adjacent_systems),
        }
        kwargs = {k: v for k, v in given.items() if v is not None}
        if extra := sorted(set(kwargs) - _UPDATE_ARGS[spec.key]):
            flags = ", ".join("--" + e.replace("_", "-") for e in extra)
            msg = f"{flags} do(es) not apply to the {spec.key} dataset."
            raise ValueError(msg)
        path = resolve_out(path)
        if start and not Path(path).exists():
            kwargs["start"] = as_text(start)
        changed = self._client.update_csv(
            path, spec.key, lookback_days=lookback_days, **kwargs
        )
        return f"Wrote {len(changed):,} new/revised rows -> {path}"


def _period(value: object) -> PeriodType:
    """
    Validate a CLI period type.

    Args:
        value (object): ``day`` or ``hour``, any case.

    Returns:
        PeriodType: The period type.

    Raises:
        ValueError: For anything else.
    """
    text = str(value).strip().lower()
    if text == "day":
        return "day"
    if text == "hour":
        return "hour"
    msg = f"period_type must be 'day' or 'hour', got {value!r}."
    raise ValueError(msg)


# Fire stores parse functions on the methods themselves; registering them here
# means fire.Fire(_Cli, ...) behaves the same in tests as through main().
set_parse_fns(_Cli, dict.fromkeys(_RAW_TEXT_ARGS, str))


def main() -> None:
    """
    Run the Fire-generated command-line interface.

    An expected error (bad date, zone or indicator, HTTP failure) prints a
    concise ``Error: ...`` message on stderr and exits with code 1 (a
    :class:`SystemExit`); the traceback goes to the log.
    """
    run(
        _Cli,
        name="entsog-api",
        logger=_log,
        expected=(ValueError, RuntimeError, requests.RequestException),
        bool_flags=_BOOL_FLAGS,
    )


if __name__ == "__main__":
    main()
