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

from pyentsog.frames import _point_direction  # For building point-direction keys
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


def _held(frame: pd.DataFrame, spec: Dataset) -> dict[str, set[str]]:
    """
    This function lists the filter values a tidy extract holds, in lower case.

    Args:
        frame (pd.DataFrame): A stored or fetched tidy extract.
        spec (Dataset): Its dataset.

    Returns:
        dict[str, set[str]]: The values by filter. Zones are written without
        their trailing dashes.
    """
    columns = {
        name: frame[col] for name, col in _FILTER_COLUMNS.items() if col in spec.keys
    }
    if "point_key" in spec.keys:
        columns["point_directions"] = _point_direction(
            frame, "operator_key", "point_key", "direction_key"
        )
    held = {
        name: {str(v).casefold() for v in col.dropna().unique()}
        for name, col in columns.items()
    }
    if "zones" in held:
        held["zones"] = {_strip_key(v).casefold() for v in held["zones"]}
    return held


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
    shown = "; ".join(" / ".join(part for part in row if part) for row in new[:_SHOWN])
    more = f" and {len(new) - _SHOWN} more" if len(new) > _SHOWN else ""
    msg = (
        f"{path} did not hold {len(new)} of the series fetched ({shown}{more}), "
        f"and only their rows from {start.date()} on were fetched. If a filter "
        f"was added or widened, run update_csv once with start='{first.date()}' "
        "to add their earlier rows (on the command line, with "
        f"--lookback-days {(last - first).days})."
    )
    # The frames above: _fetch_update, update_csv, then the caller.
    warnings.warn(msg, UserWarning, stacklevel=4)
