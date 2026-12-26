"""
This module provides the command-line interface of :mod:`pyentsog`, built with python-fire.

:class:`_Cli` maps each subcommand onto an :class:`~pyentsog.EntsogClient`
method; :func:`main` runs it with one-line error messages, and :func:`cli` is
the target of the ``pyentsog-client`` console script and of ``python -m pyentsog``.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import io  # For spotting text streams to reconfigure
import re  # For splitting multi-value arguments
import sys  # For the standard streams
from pathlib import Path  # For the CSV to update
from typing import TYPE_CHECKING, Any  # For type-only imports and loose options
from urllib.parse import parse_qsl  # For reading the query command's filters

import requests  # For the HTTP errors the CLI reports

# Shared plumbing of the wrappers (logging, retries, frames, CLI).
from wrapkit.cli import (
    as_text,  # For passing Fire values on as text
    resolve_out,  # For sending bare file names to outputs/
    run,  # For running the Fire CLI with one-line errors
    set_parse_fns,  # For keeping raw arguments as text
)
from wrapkit.io import write_frame  # For writing a result to a file
from wrapkit.log import configure_logging  # For the CLI's console and file logging

from pyentsog.client import EntsogClient, _log  # For the client and the package logger
from pyentsog.frames import _INTERCONNECTION_COLUMNS  # For the interconnection columns
from pyentsog.incremental import _stored_rows  # For telling a first run from an update
from pyentsog.indicators import (
    CAPACITY_INDICATORS,  # For the default capacity indicators
)
from pyentsog.models import DATASETS, _dataset  # For the datasets and their lookup

if TYPE_CHECKING:
    # Imported only for type checking; these names are used purely in annotations.
    from collections.abc import Sequence  # For the compact column list's type

    import pandas as pd  # For the frame type in annotations

    from pyentsog.models import PeriodType  # For the period type in annotations


# Marks the handlers the CLI installs, so reconfiguring replaces them.
_CLI_HANDLER_FLAG = "_pyentsog_cli_handler"


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
# Bare boolean flags pinned to True by main(), so ``--tidy`` works anywhere.
_BOOL_FLAGS = ("tidy", "full", "has_data")

# CLI arguments kept as typed: python-fire would read ``ES,FR`` as a tuple and
# ``ITP-00304`` could look like arithmetic, and the month ``2026.10`` would become
# the number 2026.1. Several values are separated by ``;`` or ``,``.
_RAW_TEXT_ARGS = (
    "start",
    "end",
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
    This function splits a CLI multi-value argument on ``;`` or ``,``.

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
    This class is the command-line facade over :class:`EntsogClient`, exposed through python-fire.

    Each method becomes a subcommand. Tables are returned as text; with
    ``--out`` the result is written instead (the suffix picks CSV, Excel,
    Parquet or JSON) and a bare filename goes into ``outputs/``. Arguments
    taking several values separate them with ``;`` or ``,``.

    The constructor's parameters become global flags, accepted with any
    command: ``--log-level`` and ``--log-file``.
    """

    def __init__(self, log_level: str = "WARNING", log_file: str | None = None) -> None:
        """
        This method sets up CLI logging and a default :class:`EntsogClient`.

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
        This method renders a frame as text, or writes it to ``out``.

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
        This method lists the indicators, spelled as the API expects.

        Returns:
            str: The table rendered as text.
        """
        return self._client.indicators().to_string(index=False)

    def operators(
        self, country: str | None = None, out: str | None = None, *, full: bool = False
    ) -> str:
        """
        This method lists the operators.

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
        This method lists the balancing zones.

        Args:
            out (str | None): Write here instead of printing.
            full (bool): Every field instead of the main ones.

        Returns:
            str: The table, or a status line when ``out`` is used.
        """
        return self._show(self._client.balancing_zones(full=full), out)

    def connection_points(self, out: str | None = None, *, full: bool = False) -> str:
        """
        This method lists the main points on the platform's map.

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
        This method lists the interconnections, with their point-direction keys.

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
        This method lists the operator point directions.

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
        This method fetches point data for any indicators.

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
        This method fetches physical flows by point, operator and direction.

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
        This method fetches daily firm and interruptible capacities.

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
        This method fetches daily zone data by balancing zone.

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
        This method reads any endpoint (interruptions, urgentmarketmessages, cmpauctions, ...).

        Args:
            endpoint (str): The endpoint name.
            params (str | None): Filters as ``name=value`` pairs separated
                by ``&`` or ``;``, e.g. ``"from=2024-01-01&to=2024-01-31"``.
            max_rows (int | None): Stop after this many rows.
            out (str | None): Write here instead of printing.

        Returns:
            str: The table, or a status line when ``out`` is used.

        Raises:
            ValueError: If a filter has no value or is given twice.
        """
        pairs = [p for p in re.split(r"[&;]", str(params or "")) if p.strip()]
        given = parse_qsl("&".join(pairs), keep_blank_values=True)
        options = dict(given)
        names = [name for name, _ in given]
        if twice := sorted({name for name in names if names.count(name) > 1}):
            msg = (
                f"{', '.join(twice)} given more than once in --params; write "
                "several values in one, separated by commas (operatorKey=A,B)."
            )
            raise ValueError(msg)
        if empty := [name for name, value in options.items() if not value.strip()]:
            msg = (
                f"No value for {', '.join(empty)} in --params; leave a filter out "
                "to query without it."
            )
            raise ValueError(msg)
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
        This method updates a tidy CSV incrementally and reports the row count.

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
        if start and _stored_rows(Path(path), spec) is None:
            kwargs["start"] = as_text(start)
        changed = self._client.update_csv(
            path, spec.key, lookback_days=lookback_days, **kwargs
        )
        return f"Wrote {len(changed):,} new/revised rows -> {path}"


def _period(value: object) -> PeriodType:
    """
    This function validates a CLI period type.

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
    This function runs the Fire-generated command-line interface.

    An expected error (bad date, zone or indicator, HTTP failure) prints a
    concise ``Error: ...`` message on stderr and exits with code 1 (a
    :class:`SystemExit`); the traceback goes to the log.
    """
    run(
        _Cli,
        name="pyentsog-client",
        logger=_log,
        expected=(ValueError, RuntimeError, requests.RequestException),
        bool_flags=_BOOL_FLAGS,
    )


def _utf8_pipes() -> None:
    """
    This function writes UTF-8 to stdout and stderr when they are pipes or files.

    On Windows, Python writes to a pipe or a file in the ANSI code page
    (cp1252), so non-ASCII text (accented operator and point names) piped
    to another program or redirected to a file arrives garbled or fails to
    encode. An interactive console is left alone: Python already writes
    Unicode to it. The original streams are changed, as colorama (imported
    with colorlog) wraps ``sys.stdout`` on Windows and writes through to
    them.
    """
    for stream in (sys.__stdout__, sys.__stderr__):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def cli() -> None:
    """
    This function runs the ``pyentsog-client`` console script (and ``python -m pyentsog``).

    The console-script wrapper passes the entry point's return value to
    ``sys.exit``; this returns ``None``, so a successful command exits 0
    after Fire has printed its output. Piped output is UTF-8.
    """
    _utf8_pipes()
    main()
