"""
This module shapes API rows into frames, with no HTTP.

The column lists say what the reference lists keep unless ``full=True``;
the helpers build the ``pointDirection`` keys, the local gas day, the typed
time-series frame and its tidy shape.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import TYPE_CHECKING, Any  # For type-only imports and loose Series types

import pandas as pd  # For the frames shaped

# Shared plumbing of the wrappers (logging, retries, frames, CLI).
from wrapkit.frames import tidy_frame  # For the shared tidy layout

from pyentsog.parsing import _frame  # For building frames from rows

if TYPE_CHECKING:
    # Imported only for type checking; these names are used purely in annotations.
    from collections.abc import Mapping, Sequence  # For row and column types

    from pyentsog.models import Dataset  # For the dataset type in annotations


# A gas day starts at 06:00 Central European (summer) time, the wall-clock
# time in which the API writes its periods. It dates the hours of hourly data.
_GAS_DAY_START = pd.Timedelta(hours=6)

# A daily record is dated by the day the operator wrote, whatever the hour:
# Romania and Finland start some gas days at 05:00, France at 07:00 or 08:00.
# Only a day that starts before this hour (at midnight, in the records seen)
# belongs to the gas day under way, under which ENTSOG files it.
_NIGHT_ENDS = 3

# Fields that hold yes or no, or an empty text in the records of exempted points.
_YES_NO = ("is_cmp_relevant", "is_cam_relevant", "is_archived")

# A period longer than this holds for several gas days; a single one lasts 23
# to 25 hours.
_ONE_DAY = pd.Timedelta(hours=36)

# Stands for the last gas day of a record that ends later than this.
_FAR = pd.Timestamp("2200-01-01")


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


def _point_direction(
    frame: pd.DataFrame, operator: str, point: str, direction: str
) -> pd.Series[Any]:
    """
    This function builds the ``pointDirection`` key: operator, point and direction run together.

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
    This function keeps the curated reference columns that are present, unless ``full``.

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


def _written(times: pd.Series[Any]) -> pd.Series[Any]:
    """
    This function reads the wall-clock time the API wrote, without its offset.

    Args:
        times (pd.Series[Any]): ISO times such as
            ``2024-01-01T06:00:00+01:00``.

    Returns:
        pd.Series[Any]: The local times, timezone-naive.
    """
    return pd.to_datetime(
        times.astype("string").str.slice(0, 19),
        errors="coerce",
        format="%Y-%m-%dT%H:%M:%S",
    )


def _gas_day(frame: pd.DataFrame, period_type: str) -> pd.Series[Any]:
    """
    This function returns the gas day on which each record starts.

    An hour belongs to the gas day that runs from 06:00 to 06:00 local time. A
    daily record keeps the date written in ``period_from``, as not every
    operator starts its day at 06:00 (see ``_NIGHT_ENDS`` for days that start
    at midnight).

    Args:
        frame (pd.DataFrame): Rows with ``period_from`` and ``period_to`` as
            the API wrote them.
        period_type (str): ``day`` or ``hour``.

    Returns:
        pd.Series[Any]: The gas days, ``datetime64[ns]`` at midnight.
    """
    start = _written(frame["period_from"])
    if period_type == "hour":
        day = (start - _GAS_DAY_START).dt.normalize()
    else:
        single = _written(frame["period_to"]) - start <= _ONE_DAY
        night = single & (start.dt.hour < _NIGHT_ENDS)
        day = start.dt.normalize() - pd.to_timedelta(night.astype("int64"), unit="D")
    return day.astype("datetime64[ns]")


def _data_frame(
    rows: Sequence[Mapping[str, Any]], spec: Dataset, period_type: str
) -> pd.DataFrame:
    """
    This function types the rows of a time-series answer.

    Adds a ``gas_day`` column first; ``period_from``, ``period_to`` and
    ``last_update_date_time`` become UTC timestamps, ``value`` float and the
    yes/no fields nullable booleans (an empty text is a missing value). Rows
    are sorted by the dataset's keys and period start.

    Args:
        rows (Sequence[Mapping[str, Any]]): The decoded rows.
        spec (Dataset): The dataset they belong to.
        period_type (str): ``day`` or ``hour``.

    Returns:
        pd.DataFrame: The typed rows.
    """
    frame = _frame(rows)
    base = ["period_from", "period_to", *spec.dims, "value", "unit"]
    for col in base:
        if col not in frame.columns:
            frame[col] = pd.Series(pd.NA, index=frame.index, dtype="object")
    frame.insert(0, "gas_day", _gas_day(frame, period_type))
    for col in ("period_from", "period_to", "last_update_date_time"):
        if col in frame.columns:
            frame[col] = pd.to_datetime(
                frame[col], utc=True, errors="coerce", format="ISO8601"
            )
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce").astype("float64")
    for col in _YES_NO:
        if col in frame.columns:
            known = frame[col].mask(frame[col].eq(""))
            if pd.api.types.infer_dtype(known, skipna=True) in {"boolean", "empty"}:
                frame[col] = known.astype("boolean")
    order = [*spec.keys, "period_from"]
    return frame.sort_values(order, kind="stable").reset_index(drop=True)


def _last_gas_day(frame: pd.DataFrame) -> pd.Series[Any]:
    """
    This function returns the last gas day each record holds.

    Capacities hold for weeks, months or years: from ``gas_day`` to the day
    before the one written in ``period_to``. An end in the evening counts for
    its own day. Every other record holds for its ``gas_day`` alone.

    Args:
        frame (pd.DataFrame): Rows from :func:`_data_frame`.

    Returns:
        pd.Series[Any]: The gas days, ``datetime64[ns]`` at midnight.
    """
    several = frame["period_to"] - frame["period_from"] > _ONE_DAY
    # Back to the clock the API writes: an end before noon (06:00 as a rule,
    # midnight at some operators) closes the gas day before.
    end = frame["period_to"].dt.tz_convert("CET").dt.tz_localize(None)
    last: pd.Series[Any] = (end - pd.Timedelta(hours=12)).dt.normalize()
    # An end such as the year 9999 is beyond what nanoseconds can hold.
    last = last.mask(last > _FAR, _FAR)
    return last.where(several, frame["gas_day"]).astype("datetime64[ns]")


def _on_each_gas_day(
    frame: pd.DataFrame, first: pd.Timestamp, last: pd.Timestamp
) -> pd.DataFrame:
    """
    This function repeats records that hold for several gas days, once per day asked for.

    Args:
        frame (pd.DataFrame): Rows from :func:`_data_frame` that hold on some
            day from ``first`` to ``last``, with a unique index.
        first (pd.Timestamp): The first gas day asked for.
        last (pd.Timestamp): The last gas day asked for.

    Returns:
        pd.DataFrame: The rows, with ``gas_day`` the day each stands for.
    """
    begin, end = frame["gas_day"], _last_gas_day(frame)
    begin, end = begin.mask(begin < first, first), end.mask(end > last, last)
    days = (end - begin).dt.days + 1
    # A record without a readable period has no gas day and stays one row.
    each = frame.assign(gas_day=begin)
    each = each.loc[each.index.repeat(days.fillna(1).astype("int64"))]
    offset = pd.to_timedelta(each.groupby(level=0).cumcount(), unit="D")
    return each.assign(gas_day=each["gas_day"] + offset).reset_index(drop=True)


def _to_tidy(
    frame: pd.DataFrame,
    spec: Dataset,
    period_type: str,
    first: pd.Timestamp,
    last: pd.Timestamp,
) -> pd.DataFrame:
    """
    This function reshapes typed rows to the tidy long shape.

    ``date`` is the gas day for daily data and the hour's start in UTC
    (timezone-naive) for hourly data. A daily record that holds for longer,
    such as a capacity, gives one row per gas day asked for. Rows without a
    value (exemptions and the platform's stray one-hour records) are dropped;
    if a key still repeats, the most recently updated row wins.

    Args:
        frame (pd.DataFrame): Rows from :func:`_data_frame`.
        spec (Dataset): Their dataset.
        period_type (str): ``day`` or ``hour``.
        first (pd.Timestamp): The first gas day asked for.
        last (pd.Timestamp): The last gas day asked for.

    Returns:
        pd.DataFrame: ``date``, the dataset's dims, ``value``, ``unit``.
    """
    # Only what is needed here, as repeated rows add up.
    needed = ("gas_day", "period_from", "period_to", "last_update_date_time")
    columns = [c for c in needed if c in frame.columns]
    data = frame[[*columns, *spec.dims, "value", "unit"]].dropna(subset=["value"])
    if period_type == "hour":
        hours = data["period_from"].dt.tz_convert("UTC").dt.tz_localize(None)
        data = data.assign(date=hours)
    else:
        data = _on_each_gas_day(data, first, last)
        data = data.assign(date=data["gas_day"])
    if "last_update_date_time" in data.columns:
        data = data.sort_values("last_update_date_time", kind="stable")
    data = data.drop_duplicates(subset=["date", *spec.keys], keep="last")
    return tidy_frame(data, spec.dims)
