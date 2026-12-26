"""
This module compares a stored tidy CSV with what the user asks for, so ``update_csv`` fetches missing history.

Pure helpers, no HTTP.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import warnings  # For telling the user that a series' history is missing
from typing import TYPE_CHECKING, Any, NamedTuple  # For type-only imports and records

import pandas as pd  # For reading the stored CSV
from wrapkit.incremental import (
    SchemaChangeError,  # For a file of another dataset
    key_strings,  # For comparing stored and fetched series
)

from pyentsog.frames import (
    _GAS_DAY_START,  # For the gas day version 0.3.0 gave a period
    _ONE_DAY,  # For telling records that hold for several gas days
    _point_direction,  # For building point-direction keys
)
from pyentsog.indicators import _indicator  # For the API's spelling of an indicator
from pyentsog.parsing import (
    _as_list,  # For filter values as lists
    _strip_key,  # For comparing zone keys loosely
)

if TYPE_CHECKING:
    # Imported only for type checking; these names are used purely in annotations.
    from collections.abc import Mapping, Sequence  # For option and key type hints
    from pathlib import Path  # For the CSV path type hint

    from pyentsog.models import Dataset  # For the dataset type hint


# The key column each filter names. ``point_directions`` names three at once
# (see ``_held``); ``countries`` names none, as the tidy shape has no country.
_FILTER_COLUMNS = {
    "indicators": "indicator",
    "points": "point_key",
    "zones": "bz_key",
    "operators": "operator_key",
    "direction": "direction_key",
    "adjacent_systems": "adjacent_systems_key",
}


# How many series a warning names before it only counts the rest.
_SHOWN = 3

# How long before the look-back window a series may end and still be asked for on
# every run. One that ended earlier is asked for only once it has new rows.
_ENDED_AFTER = pd.Timedelta(days=366)

# How many late series one request names, so that its address stays short.
_BATCH = 100


class _Added(NamedTuple):
    """
    This class holds the values of one filter that the stored file does not hold yet.

    Attributes:
        name (str): The filter (``point_directions``).
        values (list[str]): The values to fetch from the file's first date.
        narrowed (dict[str, list[str]]): The filters to change for that
            request; the others stay as the user gave them.
    """

    name: str
    values: list[str]
    narrowed: dict[str, list[str]]


def _stored_rows(path: Path, spec: Dataset) -> pd.DataFrame | None:
    """
    This function reads the rows of a stored tidy CSV as text.

    Args:
        path (Path): The CSV.
        spec (Dataset): The dataset it should hold.

    Returns:
        pd.DataFrame | None: The rows, or ``None`` when the file is missing,
        empty or holds only its header.

    Raises:
        SchemaChangeError: If the file lacks a key column of the dataset.
    """
    if not path.exists() or not path.stat().st_size:
        return None
    stored = pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
    if stored.empty:
        return None
    missing = [c for c in ("date", *spec.keys) if c not in stored.columns]
    if missing:
        msg = (
            f"{path} lacks the column(s) {', '.join(missing)} of the tidy "
            f"{spec.key} data, so it cannot be updated with them. It was left as "
            "it is: update another file, or this one with its own dataset."
        )
        raise SchemaChangeError(msg)
    return stored


def _newest(dates: pd.Series[Any]) -> pd.Timestamp:
    """
    This function returns the day the look-back window counts from.

    Args:
        dates (pd.Series[Any]): The stored dates.

    Returns:
        pd.Timestamp: The last stored date, or today if that is earlier.
    """
    last: pd.Timestamp = dates.max().normalize()
    return min(last, pd.Timestamp.today().normalize())


def _filter_values(frame: pd.DataFrame, spec: Dataset) -> dict[str, pd.Series[Any]]:
    """
    This function returns, row by row, the value each filter has in a tidy extract.

    Args:
        frame (pd.DataFrame): A stored or fetched tidy extract.
        spec (Dataset): Its dataset.

    Returns:
        dict[str, pd.Series[Any]]: The values by filter. Zones are written
        without their trailing dashes.
    """
    columns = {
        name: frame[col] for name, col in _FILTER_COLUMNS.items() if col in spec.keys
    }
    if "point_key" in spec.keys:
        columns["point_directions"] = _point_direction(
            frame, "operator_key", "point_key", "direction_key"
        )
    if "zones" in columns:
        columns["zones"] = columns["zones"].map(_strip_key, na_action="ignore")
    return columns


def _held(frame: pd.DataFrame, spec: Dataset) -> dict[str, set[str]]:
    """
    This function lists the filter values a tidy extract holds, in lower case.

    Args:
        frame (pd.DataFrame): A stored or fetched tidy extract.
        spec (Dataset): Its dataset.

    Returns:
        dict[str, set[str]]: The values by filter, for the filters of
        :func:`_filter_values`.
    """
    return {
        name: {str(v).casefold() for v in column.dropna().unique()}
        for name, column in _filter_values(frame, spec).items()
    }


def _asked(
    options: Mapping[str, Any], held: Mapping[str, set[str]]
) -> dict[str, list[str]]:
    """
    This function lists the values the user names for each filter that ``held`` covers.

    Args:
        options (Mapping[str, Any]): Arguments of the dataset's method.
        held (Mapping[str, set[str]]): The stored values, from :func:`_held`.

    Returns:
        dict[str, list[str]]: The values by filter, without the filters left
        out or given empty.
    """
    asked: dict[str, list[str]] = {}
    for name in held:
        # A comma separates values, as in the request itself.
        parts = [p for v in _as_list(options.get(name)) for p in v.split(",")]
        if parts := _as_list(parts):
            asked[name] = parts
    if "indicators" in asked:
        asked["indicators"] = [_indicator(i) for i in asked["indicators"]]
    if "zones" in asked:
        asked["zones"] = [_strip_key(z) for z in asked["zones"]]
    return asked


def _split_added(
    asked: Mapping[str, list[str]], held: Mapping[str, set[str]]
) -> tuple[list[_Added], dict[str, list[str]] | None]:
    """
    This function separates the filter values a file does not hold from those it does.

    The requests it describes cover the user's selection once: one per filter
    with added values, then one for what is left, the values already stored.

    Args:
        asked (Mapping[str, list[str]]): The values asked for, by filter.
        held (Mapping[str, set[str]]): The stored values, by filter, in lower
            case.

    Returns:
        tuple[list[_Added], dict[str, list[str]] | None]: The added values, and
        the filters to change for the rest of the selection (empty when nothing
        was added), or ``None`` when no stored value is asked for.
    """
    added: list[_Added] = []
    narrowed: dict[str, list[str]] = {}
    for name, values in asked.items():
        new = [v for v in values if v.casefold() not in held[name]]
        if len(new) == len(values):
            added.append(_Added(name, new, dict(narrowed)))
            return added, None
        if new:
            added.append(_Added(name, new, {**narrowed, name: new}))
            narrowed[name] = [v for v in values if v not in new]
    return added, narrowed


def _late_series(
    stored: pd.DataFrame,
    spec: Dataset,
    asked: Mapping[str, list[str]],
    start: pd.Timestamp,
) -> pd.DataFrame:
    """
    This function finds the stored series that end before the look-back window.

    Args:
        stored (pd.DataFrame): The stored rows.
        spec (Dataset): The dataset.
        asked (Mapping[str, list[str]]): The values asked for, by filter: other
            series are left alone.
        start (pd.Timestamp): The first day of the window.

    Returns:
        pd.DataFrame: The last stored row of each such series, the latest first.
    """
    dates = pd.to_datetime(stored["date"], format="ISO8601")
    wanted = dates.notna()
    for name, column in _filter_values(stored, spec).items():
        if name in asked:
            folded = column.astype("string").str.casefold()
            wanted &= folded.isin([v.casefold() for v in asked[name]])
    rows = stored.assign(date=dates)[wanted].sort_values("date", ascending=False)
    last = rows.drop_duplicates([*spec.keys])
    return last[last["date"] < start]


def _late_filters(
    late: pd.DataFrame, spec: Dataset, asked: Mapping[str, list[str]]
) -> dict[str, list[str] | None]:
    """
    This function narrows the filters to the values that the late series have.

    ``point_directions`` names the points of the late series exactly, so it
    replaces ``points``, ``operators`` and ``direction``.

    Args:
        late (pd.DataFrame): The late series, from :func:`_late_series`.
        spec (Dataset): The dataset.
        asked (Mapping[str, list[str]]): The values asked for, by filter.

    Returns:
        dict[str, list[str] | None]: The filters to change. ``direction``
        otherwise stays as it is, since it takes one value. A filter the user
        left out stays out when a value is missing or holds a comma, which
        cannot be asked for, and so do ``zones``: a stored zone that ENTSOG
        no longer lists would be an error.
    """
    values = _filter_values(late, spec)
    values.pop("direction", None)
    narrowed: dict[str, list[str] | None] = {}
    if "point_directions" in values and values["point_directions"].notna().all():
        narrowed = dict.fromkeys(("points", "operators", "direction"))
        del values["points"], values["operators"]
    for name, column in values.items():
        texts = column.unique().tolist()
        if name in asked:
            held = {str(v).casefold() for v in texts}
            narrowed[name] = [v for v in asked[name] if v.casefold() in held]
        elif name != "zones" and not any(pd.isna(v) or "," in v for v in texts):
            narrowed[name] = texts
    return narrowed


def _names(frame: pd.DataFrame, keys: Sequence[str]) -> list[str]:
    """
    This function names the series of each row.

    Args:
        frame (pd.DataFrame): Stored or fetched rows.
        keys (Sequence[str]): The columns that identify a series.

    Returns:
        list[str]: Such as ``FR / BUTTER``, in the order of the rows.
    """
    rows = key_strings(frame, keys).itertuples(index=False, name=None)
    return [" / ".join(part for part in row if part) for row in rows]


def _split_ended(
    late: pd.DataFrame, recent: pd.DataFrame, keys: Sequence[str], start: pd.Timestamp
) -> tuple[pd.DataFrame, list[str]]:
    """
    This function sets apart the late series that ended long ago.

    Args:
        late (pd.DataFrame): The late series, from :func:`_late_series`.
        recent (pd.DataFrame): The rows fetched for the look-back window.
        keys (Sequence[str]): The columns that identify a series.
        start (pd.Timestamp): The first day of the window.

    Returns:
        tuple[pd.DataFrame, list[str]]: The series to read again, which end at
        most ``_ENDED_AFTER`` before the window or have rows in it, and the
        names of the others.
    """
    names = pd.Series(_names(late, keys), index=late.index, dtype="object")
    again = (late["date"] >= start - _ENDED_AFTER) | names.isin(_names(recent, keys))
    return late[again], names[~again].tolist()


def _quiet(late: pd.DataFrame, found: pd.DataFrame, keys: Sequence[str]) -> list[str]:
    """
    This function names the late series that still have no row after their last stored one.

    Args:
        late (pd.DataFrame): The last stored row of each late series.
        found (pd.DataFrame): The rows fetched for them.
        keys (Sequence[str]): The columns that identify a series.

    Returns:
        list[str]: The series.
    """
    rows = found.sort_values("date")
    newest = dict(zip(_names(rows, keys), rows["date"], strict=True))
    return [
        name
        for name, last in zip(_names(late, keys), late["date"], strict=True)
        if name not in newest or newest[name] <= last
    ]


def _refuse_other_period(path: Path, stored: pd.DataFrame, period_type: str) -> None:
    """
    This function stops an update that would mix hours and gas days in one file.

    Both have the same columns, and a gas day is stored as midnight, which is
    also the start of an hour: a day's total would replace that hour.

    Args:
        path (Path): The stored CSV.
        stored (pd.DataFrame): Its rows, read as text.
        period_type (str): The period type asked for.

    Raises:
        SchemaChangeError: If the file holds the other period type.
    """
    dates = pd.to_datetime(stored["date"].dropna(), format="ISO8601")
    held = "hour" if (dates != dates.dt.normalize()).any() else "day"
    if period_type in {"day", "hour"} and period_type != held:
        msg = (
            f"{path} holds period_type='{held}' and this update asks for "
            f"'{period_type}'. It was left as it was: give period_type='{held}' "
            f"(on the command line, --period-type {held}), or write to another file."
        )
        raise SchemaChangeError(msg)


def _refuse_first_days(
    path: Path,
    stored: pd.DataFrame,
    records: pd.DataFrame,
    spec: Dataset,
    start: pd.Timestamp,
    end: pd.Timestamp,
    *,
    archived: bool,
) -> None:
    """
    This function stops an update of a file that holds capacities on their first gas day only.

    Versions up to 0.3.0 wrote a record that holds for months as one row, on
    the first day of its period. Rows for every gas day of the look-back window
    would not fit among those. Such a file has the first day of a period, but
    not the second. An update that fetches every gas day of the file may go on.

    Args:
        path (Path): The stored CSV.
        stored (pd.DataFrame): Its rows, read as text.
        records (pd.DataFrame): The records fetched, in the default shape.
        spec (Dataset): The dataset.
        start (pd.Timestamp): The first gas day fetched.
        end (pd.Timestamp): The last gas day fetched.
        archived (bool): Whether earlier gas days were asked for and refused.

    Raises:
        SchemaChangeError: If the file is of that kind.
    """
    dates = pd.to_datetime(stored["date"], format="ISO8601")
    first, last = dates.min().normalize(), dates.max().normalize()
    if start <= first and end >= last:
        return
    several = records["period_to"] - records["period_from"] > _ONE_DAY
    long = records[several & records["value"].notna()]
    # The gas day those versions gave a period, from the clock the API writes.
    begin = long["period_from"].dt.tz_convert("CET").dt.tz_localize(None)
    begin = (begin - _GAS_DAY_START).dt.normalize()
    day = pd.Timedelta(days=1)
    near = dates.isin([*begin, *(begin + day)])
    held = set(zip(dates[near], _names(stored[near], spec.keys), strict=True))
    old = {
        name: on
        for name, on in zip(_names(long, spec.keys), begin, strict=True)
        if on < last and (on, name) in held and (on + day, name) not in held
    }
    if old:
        back = max((_newest(dates) - first).days, 0)
        way = (
            f"To complete it, run update_csv once with lookback_days={back}, no start "
            f"and an end of {last.date()} or later (on the command line, with "
            f"--lookback-days {back}; no end means today), or delete the file and "
            "fetch it again."
        )
        if archived:
            way = (
                "It cannot be completed, as ENTSOG has archived its first gas days: "
                "write a new extract to another file."
            )
        msg = (
            f"{path} holds {_some([*old])} on the first gas day only, as versions up "
            "to 0.3.0 wrote a value that holds for longer. It was left as it was, "
            f"since rows for every gas day would not fit among those. {way}"
        )
        raise SchemaChangeError(msg)


def _some(names: list[str]) -> str:
    """
    This function lists the first few series for a message and counts the rest.

    Args:
        names (list[str]): The series.

    Returns:
        str: Such as ``FR / BUTTER; DE / BUTTER; IT / BUTTER and 4 more``.
    """
    more = f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else ""
    return "; ".join(names[:_SHOWN]) + more


def _warn_new_series(
    path: Path,
    stored: pd.DataFrame,
    recent: pd.DataFrame,
    keys: Sequence[str],
    *,
    first: pd.Timestamp,
    start: pd.Timestamp,
    last: pd.Timestamp,
) -> None:
    """
    This function warns about fetched series the file does not hold, whose history was not fetched.

    Args:
        path (Path): The stored CSV.
        stored (pd.DataFrame): Its rows.
        recent (pd.DataFrame): The rows fetched from ``start`` on.
        keys (Sequence[str]): The columns that identify a series.
        first (pd.Timestamp): The first stored date.
        start (pd.Timestamp): The first date fetched.
        last (pd.Timestamp): The last stored date.
    """
    if start <= first:
        return
    known = key_strings(stored[[*keys]].drop_duplicates(), keys)
    known_keys = set(known.itertuples(index=False, name=None))
    fetched = key_strings(recent[[*keys]].drop_duplicates(), keys)
    new = [
        row
        for row in fetched.itertuples(index=False, name=None)
        if row not in known_keys
    ]
    if not new:
        return
    shown = _some([" / ".join(part for part in row if part) for row in new])
    msg = (
        f"{path} did not hold {len(new)} of the series fetched ({shown}), "
        f"and only their rows from {start.date()} on were fetched. If a filter "
        f"was added or widened, run update_csv once with start='{first.date()}' "
        "to add their earlier rows (on the command line, with "
        f"--lookback-days {(last - first).days})."
    )
    # The frames above: _fetch_update, update_csv, then the caller.
    warnings.warn(msg, UserWarning, stacklevel=4)
