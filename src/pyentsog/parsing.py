"""
This module provides pure helpers that read the ENTSOG API's answers and the caller's filters, with no HTTP.

They turn field names into snake_case, normalise filter values, split date
ranges into gas days and month-sized chunks, and pull the rows and the page
size out of an answer.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import math  # For spotting NaN filter values
import re  # For recognising acronym-prefixed field names
from collections.abc import Iterable  # For telling one filter value from several
from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For loose JSON and Series types
    TypeGuard,  # For narrowing in _is_many
)

import pandas as pd  # For dates, missing values and frames

# Shared plumbing of the wrappers (logging, retries, frames, CLI).
from wrapkit.frames import (
    period_end,  # For the end of a period label
    period_start,  # For the start of a period label
    snake,  # For snake_case field names
)

if TYPE_CHECKING:
    # Imported only for type checking; these names are used purely in annotations.
    import datetime as dt  # For date bounds in annotations
    from collections.abc import Mapping, Sequence  # For answer and row types


# The body of the 404 answer to a query that matches nothing.
_NO_DATA = "no result found"

# Part of the 404 answer to a request for gas days the platform has archived.
_ARCHIVED = "archived on a rolling basis"


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
# Field names no casing rule can split.
_SNAKE_FIXES = {"validto": "valid_to"}


def _snake(name: str) -> str:
    """
    This function converts an ENTSOG field name to snake_case.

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
    This function normalises a filter value to a list of non-empty strings.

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
    This function normalises an optional filter argument, refusing an empty one.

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
    This function tells whether a scalar is a missing value.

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
    This function tells a list of filter values from a single one.

    Args:
        value (object): A filter value.

    Returns:
        TypeGuard[Iterable[object]]: ``True`` for an iterable other than text.
    """
    return isinstance(value, Iterable) and not isinstance(value, (str, bytes))


def _strip_key(value: object) -> str:
    """
    This function normalises a balancing-zone or country key for comparison.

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
    This function flags the cells of a key column that equal one of the wanted keys.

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
    This function validates a flow direction.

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
    This function turns inclusive period bounds into the first and last gas day.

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
    This function splits an inclusive range of days at calendar-month boundaries.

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
    This function formats a day as the API's ``YYYY-MM-DD``.

    Args:
        stamp (pd.Timestamp): The day.

    Returns:
        str: The date text.
    """
    return stamp.strftime("%Y-%m-%d")


def _is_no_data(body: object) -> bool:
    """
    This function tells whether an answer is the platform's "No result found" message.

    Args:
        body (object): The decoded JSON.

    Returns:
        bool: ``True`` for ``{"message": "No result found"}``.
    """
    return isinstance(body, dict) and _NO_DATA in str(body.get("message", "")).lower()


def _is_archived(body: object) -> bool:
    """
    This function tells whether an answer says that the gas days asked for are archived.

    Args:
        body (object): The decoded JSON.

    Returns:
        bool: ``True`` for ``{"message": "Data on the TP is archived on a
        rolling basis. ..."}``.
    """
    return isinstance(body, dict) and _ARCHIVED in str(body.get("message", "")).lower()


def _records(payload: Mapping[str, Any], endpoint: str) -> list[dict[str, Any]]:
    """
    This function pulls the list of rows out of an answer.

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
    This function returns how many rows a page held before the server's own filtering.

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
    This function builds a DataFrame from API rows with snake_case column names.

    Args:
        rows (Sequence[Mapping[str, Any]]): The decoded rows.

    Returns:
        pd.DataFrame: One row per record, columns renamed.
    """
    frame = pd.DataFrame(list(rows))
    return frame.rename(columns={c: _snake(str(c)) for c in frame.columns})
