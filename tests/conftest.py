"""
Shared pytest fixtures.

An autouse fixture gives every test a fresh request budget and records the
throttle's sleeps instead of sleeping; another closes the log handlers a CLI
run attached. ``client`` is a client answered by the fake ENTSOG service
(``fake``), and ``cli`` the CLI class built on it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
import wrapkit.http

from fakes import FakeEntsog
from pyentsog import EntsogClient
from pyentsog import cli as entsog_cli

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """
    Start each test with an empty throttle history and record sleeps.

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
    """Remove the handlers a CLI run attached, so no log file stays open."""
    yield
    logger = logging.getLogger("pyentsog")
    for handler in list(logger.handlers):
        if getattr(handler, entsog_cli._CLI_HANDLER_FLAG, False):
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(logging.NOTSET)


@pytest.fixture
def fake() -> FakeEntsog:
    """The fake service behind the ``client`` fixture."""
    return FakeEntsog()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, fake: FakeEntsog) -> EntsogClient:
    """A client answered by the fake service."""
    monkeypatch.setattr(
        EntsogClient,
        "_request",
        lambda self, endpoint, params=(): fake.request(endpoint, params),
    )
    return EntsogClient(requests_per_second=None)


@pytest.fixture
def cli(client: EntsogClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The CLI class, building the fake-backed client, run from ``tmp_path``."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entsog_cli, "EntsogClient", lambda: client)
    return entsog_cli._Cli
