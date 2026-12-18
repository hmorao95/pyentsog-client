"""
This module provides shared pytest fixtures.

An autouse fixture gives every test a fresh request budget and records the
throttle's sleeps instead of sleeping; another closes the log handlers a CLI
run attached. ``client`` is a client answered by the fake ENTSOG service
(``fake``), and ``cli`` the CLI class built on it.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For resetting the package logger
from typing import TYPE_CHECKING, Any  # For type-only imports and the CLI's loose type

import pytest  # For the fixtures
import wrapkit.http  # For clearing the shared throttle state

from fakes import FakeEntsog  # For the fake service
from pyentsog import EntsogClient  # For the client the fixtures build
from pyentsog import cli as entsog_cli  # For the CLI module and its handler flag

if TYPE_CHECKING:
    from collections.abc import Iterator  # For the generator fixture's type
    from pathlib import Path  # For the temporary working folder


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """
    This function starts each test with an empty throttle history and records sleeps.

    Throttles with the same key share their history across the process, so
    without a reset one test's requests would delay the next test.

    Args:
        monkeypatch (pytest.MonkeyPatch): Patches wrapkit's shared state and
            ``time.sleep``.

    Returns:
        list[float]: The sleeps (throttle and retry waits) of the test.
    """
    monkeypatch.setattr(wrapkit.http, "_SHARED", {})
    waits: list[float] = []
    monkeypatch.setattr("wrapkit.http.time.sleep", waits.append)
    return waits


@pytest.fixture(autouse=True)
def _close_cli_log_handlers() -> Iterator[None]:
    """This function removes the handlers a CLI run attached, so no log file stays open."""
    yield
    logger = logging.getLogger("pyentsog")
    for handler in list(logger.handlers):
        if getattr(handler, entsog_cli._CLI_HANDLER_FLAG, False):
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(logging.NOTSET)


@pytest.fixture
def fake() -> FakeEntsog:
    """This function returns the fake service behind the ``client`` fixture."""
    return FakeEntsog()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, fake: FakeEntsog) -> EntsogClient:
    """This function returns a client answered by the fake service."""
    monkeypatch.setattr(
        EntsogClient,
        "_request",
        lambda self, endpoint, params=(): fake.request(endpoint, params),
    )
    return EntsogClient(requests_per_second=None)


@pytest.fixture
def cli(client: EntsogClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """This function returns the CLI class, building the fake-backed client, run from ``tmp_path``."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entsog_cli, "EntsogClient", lambda: client)
    return entsog_cli._Cli
