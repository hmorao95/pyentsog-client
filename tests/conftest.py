"""
Shared pytest fixtures.

An autouse fixture gives every test a fresh request budget and records the
throttle's sleeps instead of sleeping.
"""

from __future__ import annotations

import pytest
import wrapkit.http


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
