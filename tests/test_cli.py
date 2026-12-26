"""This module tests :mod:`pyentsog.cli`; the network is faked throughout."""

from __future__ import annotations  # For postponed evaluation of annotations

import sys  # For faking the command-line arguments and streams
from pathlib import Path  # For the output paths
from typing import Any  # For the CLI fixture's loose type

import fire  # For running the CLI class through Fire
import pandas as pd  # For reading back the Parquet output
import pytest  # For fixtures, monkeypatching and raises checks

from fakes import (
    ES_EXIT,  # For the Spanish exit point direction
    FR_ENTRY,  # For the French entry point direction
    FakeEntsog,  # For the fake service
)
from pyentsog import CAPACITY_INDICATORS  # For the default capacity indicators
from pyentsog import cli as entsog_cli  # For the CLI module under test


def test_cli_refuses_empty_filters(cli: Any, fake: FakeEntsog) -> None:
    """This function checks that a CLI filter of separators only is an error, not an unfiltered query."""
    with pytest.raises(ValueError, match="zones was given but holds no value"):
        fire.Fire(
            cli,
            command=["aggregated-data", "--start", "2024-01-01", "--zones", ";"],
        )
    assert not fake.data_calls("aggregateddata")


def test_cli_reference(cli: Any, tmp_path: Path) -> None:
    """This function checks that reference commands print tables or write files."""
    assert "Wobbe Index" in fire.Fire(cli, command=["indicators"])
    assert "Alfagas" in fire.Fire(cli, command=["operators", "--country", "ES"])
    assert "bz_eic_code" in fire.Fire(cli, command=["balancing-zones"])
    assert "tp_map_x" in fire.Fire(cli, command=["balancing-zones", "--full"])
    assert "VIP NORTE" in fire.Fire(cli, command=["connection-points"])
    text = fire.Fire(
        cli, command=["interconnections", "--from-zone", "ES", "--to-zone", "FR"]
    )
    assert ES_EXIT in text
    assert "valid_from" not in text
    status = fire.Fire(cli, command=["interconnections", "--out", "ic.csv"])
    assert status == f"Wrote 5 rows -> {Path('outputs') / 'ic.csv'}"
    assert "valid_from" in (tmp_path / "outputs" / "ic.csv").read_text("utf-8")
    text = fire.Fire(
        cli, command=["point-directions", "--point", "ITP-90001", "--has-data"]
    )
    assert FR_ENTRY in text


def test_cli_operational(cli: Any, fake: FakeEntsog, tmp_path: Path) -> None:
    """This function checks that point-data commands split their lists and keep the compact columns."""
    text = fire.Fire(
        cli,
        command=[
            "operational-data",
            "Physical Flow;Nomination",
            "2024-01-01",
            "--end",
            "2024-01-03",
            "--point-directions",
            f"{ES_EXIT},{FR_ENTRY}",
        ],
    )
    assert "512340.0" in text
    assert "tso_eic_code" not in text
    call = fake.data_calls()[-1]
    assert call["indicator"] == "Physical Flow,Nomination"
    assert call["pointDirection"] == f"{ES_EXIT},{FR_ENTRY}"
    tidy = fire.Fire(
        cli,
        command=[
            "physical-flows",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--tidy",
        ],
    )
    assert "point_label" in tidy
    fire.Fire(
        cli,
        command=[
            "physical-flows",
            "--start",
            "2024",
            "--points",
            "ITP-90001",
            "--period-type",
            "HOUR",
            "--end",
            "2024-01-01",
            "--out",
            "h.parquet",
        ],
    )
    assert len(pd.read_parquet(tmp_path / "outputs" / "h.parquet")) == 4
    fire.Fire(
        cli, command=["capacities", "--start", "2024-01-01", "--end", "2024-01-01"]
    )
    assert fake.data_calls()[-1]["indicator"] == ",".join(CAPACITY_INDICATORS)
    fire.Fire(
        cli,
        command=[
            "capacities",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--indicators",
            "Firm Booked",
            "--direction",
            "exit",
        ],
    )
    assert fake.data_calls()[-1]["indicator"] == "Firm Booked"


def test_cli_zone_and_query(cli: Any, fake: FakeEntsog) -> None:
    """This function checks that zone data and the generic query work from the command line."""
    text = fire.Fire(
        cli,
        command=[
            "aggregated-data",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--zones",
            "ES",
        ],
    )
    assert "LNG Terminals" in text
    assert "bz_long" not in text
    tidy = fire.Fire(
        cli,
        command=[
            "aggregated-data",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-01",
            "--tidy",
        ],
    )
    assert "adjacent_systems_key" in tidy
    text = fire.Fire(
        cli,
        command=[
            "query",
            "interruptions",
            "--params",
            "pointKey=ITP-90001;from=2024-01-01",
            "--max-rows",
            "2",
        ],
    )
    assert "ITP-90001" in text
    assert fake.calls[-1][1]["pointKey"] == "ITP-90001"
    assert fake.calls[-1][1]["from"] == "2024-01-01"
    assert "ITP-90001" in fire.Fire(cli, command=["query", "interruptions"])


def test_cli_update_csv(cli: Any, tmp_path: Path, fake: FakeEntsog) -> None:
    """This function checks that update-csv creates the file, then applies the look-back."""
    command = [
        "update-csv",
        "flows.csv",
        "operational",
        "--indicators",
        "Physical Flow",
        "--point-directions",
        ES_EXIT,
        "--start",
        "2024-01-01",
    ]
    status = fire.Fire(cli, command=command)
    assert status.startswith("Wrote 3 new/revised rows")
    assert (tmp_path / "outputs" / "flows.csv").exists()
    assert fake.data_calls()[0]["from"] == "2024-01-01"
    before = len(fake.data_calls())
    fire.Fire(cli, command=[*command, "--period-type", "day", "--lookback-days", "1"])
    # On later runs the look-back applies, not --start.
    assert fake.data_calls()[before]["from"] == "2024-01-02"
    with pytest.raises(ValueError, match="--zones do"):
        fire.Fire(cli, command=[*command, "--zones", "ES"])


def test_cli_update_csv_after_an_empty_first_run(cli: Any, fake: FakeEntsog) -> None:
    """This function checks that --start still counts when the first run found nothing and wrote only a header."""
    command = [
        "update-csv",
        "flows.csv",
        "operational",
        "--indicators",
        "Physical Flow",
        "--start",
        "2024-01-01",
    ]
    rows, fake.tables["daily"] = fake.tables["daily"], []
    assert fire.Fire(cli, command=command).startswith("Wrote 0 new/revised rows")
    fake.tables["daily"] = rows
    assert fire.Fire(cli, command=command).startswith("Wrote 6 new/revised rows")
    assert fake.data_calls()[-1]["from"] >= "2024-01-01"


@pytest.mark.parametrize(
    "params", ["pointKey=&from=2024-01-01", "from=2024-01-01;pointKey", "pointKey= "]
)
def test_cli_query_refuses_a_filter_without_value(
    cli: Any, fake: FakeEntsog, params: str
) -> None:
    """This function checks that a filter without a value is an error, not a query without that filter."""
    with pytest.raises(ValueError, match="pointKey"):
        fire.Fire(cli, command=["query", "interruptions", "--params", params])
    assert not fake.calls


def test_cli_month_written_with_a_dot(cli: Any, fake: FakeEntsog) -> None:
    """This function checks that --start and --end keep the 0 of a month such as 2023.10."""
    for month in ("2023-10", "2023.10"):
        command = ["physical-flows", "--start", month, "--end", month]
        fire.Fire(cli, command=command)
    dash, dot = fake.data_calls()
    assert dot == dash
    assert (dash["from"], dash["to"]) == ("2023-10-01", "2023-10-31")


def test_cli_query_refuses_a_filter_given_twice(cli: Any, fake: FakeEntsog) -> None:
    """This function checks that a filter given twice is an error, not a query for its last value."""
    params = "operatorKey=ES-TSO-9001&from=2024-01-01&operatorKey=FR-TSO-9001"
    with pytest.raises(ValueError, match="operatorKey given more than once"):
        fire.Fire(cli, command=["query", "interruptions", "--params", params])
    assert not fake.calls


def test_cli_query_ignores_a_trailing_separator(cli: Any, fake: FakeEntsog) -> None:
    """This function checks that a separator with nothing after it changes nothing."""
    params = "pointKey=ITP-90001&;"
    fire.Fire(cli, command=["query", "interruptions", "--params", params])
    assert fake.calls[-1][1]["pointKey"] == "ITP-90001"


def test_split_and_period() -> None:
    """This function checks that multi-value arguments split on ; or , and period types are checked."""
    assert entsog_cli._split(None) is None
    assert entsog_cli._split("a; b,,c") == ["a", "b", "c"]
    assert entsog_cli._split(("ES", "FR")) == ["ES", "FR"]
    assert entsog_cli._period(" Day ") == "day"
    assert entsog_cli._period("hour") == "hour"
    with pytest.raises(ValueError, match="period_type"):
        entsog_cli._period("week")


def test_main_turns_errors_into_exit_code(
    cli: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that expected errors print one line and exit 1."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["pyentsog-client", "aggregated-data", "--start", "2024", "--zones", "XX"],
    )
    with pytest.raises(SystemExit) as excinfo:
        entsog_cli.main()
    assert excinfo.value.code == 1
    assert "Error: Unknown balancing zone 'XX'" in capsys.readouterr().err


def test_main_runs_and_logs_to_file(
    cli: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that main() runs a command and writes the log file."""
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "x",
            "physical-flows",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-03",
            "--log-file",
            "run.log",
            "--log-level",
            "info",
        ],
    )
    entsog_cli.main()
    log = (tmp_path / "outputs" / "run.log").read_text("utf-8")
    assert "operational: fetched 6 rows in 1 chunk(s)" in log


def test_utf8_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that piped standard streams are switched to UTF-8."""

    class Stream:
        def __init__(self) -> None:
            """This method starts in the Windows ANSI code page."""
            self.encoding = "cp1252"

        @staticmethod
        def isatty() -> bool:
            """This method pretends to be a pipe."""
            return False

        def reconfigure(self, encoding: str) -> None:
            """This method takes the new encoding."""
            self.encoding = encoding

    piped = Stream()
    monkeypatch.setattr("pyentsog.cli.io.TextIOWrapper", Stream)
    monkeypatch.setattr(sys, "__stdout__", piped)
    monkeypatch.setattr(sys, "__stderr__", None)
    entsog_cli._utf8_pipes()
    assert piped.encoding == "utf-8"


def test_cli_runs_main_and_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the console-script target sets up the pipes, runs main and returns None."""
    calls: list[str] = []
    monkeypatch.setattr(entsog_cli, "_utf8_pipes", lambda: calls.append("pipes"))
    monkeypatch.setattr(entsog_cli, "main", lambda: calls.append("main"))
    entsog_cli.cli()
    assert calls == ["pipes", "main"]
