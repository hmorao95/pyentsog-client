"""
Typed records of :mod:`pyentsog`: the time-series datasets and the period type.

:class:`Dataset` describes one time-series dataset (point or zone data), and
:data:`DATASETS` holds them by key (``operational``, ``aggregated``).
"""

from __future__ import annotations

from dataclasses import dataclass  # Builds the immutable Dataset value type.
from typing import Literal

# Shared plumbing of the wrappers (logging, retries, frames, CLI).


#: Granularity of point data: ``"day"`` (gas days) or ``"hour"``.
PeriodType = Literal["day", "hour"]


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
