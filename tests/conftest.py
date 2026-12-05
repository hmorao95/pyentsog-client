"""
Shared pytest fixtures.

The default ``cache_dir`` resolves to ``Path.home() / ".cache" / "pyentsog"``
when a client is built, so any test that builds a client (or the CLI) without
an explicit cache directory would write to the real home directory. The
autouse fixture below points ``Path.home`` at a fresh temporary directory for
every test, so no test can create or touch the real cache. Another gives
every test a fresh request budget and records the throttle's sleeps instead of
sleeping.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import wrapkit.http


@pytest.fixture(autouse=True)
def fake_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """
    Redirect ``Path.home()`` to an empty per-test temporary directory.

    A separate directory from ``tmp_path``, so tests that inspect
    ``tmp_path`` see only what they wrote there.

    Args:
        tmp_path_factory (pytest.TempPathFactory): Makes the directory.
        monkeypatch (pytest.MonkeyPatch): Patches ``Path.home``.

    Returns:
        Path: The stand-in home directory.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    return home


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
