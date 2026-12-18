"""This module tests :mod:`pyentsog.parsing` without the network."""

from __future__ import annotations  # For postponed evaluation of annotations

import datetime as dt  # For date bounds

import pandas as pd  # For the expected timestamps
import pytest  # For parametrisation, monkeypatching and raises checks

from pyentsog import parsing  # For the helpers under test


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "snake"),
    [
        ("operatorKey", "operator_key"),
        ("tSOCountry", "tso_country"),
        ("tSOBalancingZone", "tso_balancing_zone"),
        ("eURelationship", "eu_relationship"),
        ("isCAMRelevant", "is_cam_relevant"),
        ("isCamRelevant", "is_cam_relevant"),
        ("tpTsoGCVMin", "tp_tso_gcv_min"),
        (
            "bMHourlyImbalanceToleranceIsApplied",
            "bm_hourly_imbalance_tolerance_is_applied",
        ),
        ("tsoGasQualityURL", "tso_gas_quality_url"),
        ("lastUpdateDateTime", "last_update_date_time"),
        ("validto", "valid_to"),
        ("id", "id"),
    ],
)
def test_snake(raw: str, snake: str) -> None:
    """This function checks that field names become snake_case, with acronyms kept together."""
    assert parsing._snake(raw) == snake


def test_days_cover_whole_periods(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that start and end are inclusive periods and no end means today."""
    day = pd.Timestamp
    assert parsing._days("2024", "2024") == (day("2024-01-01"), day("2024-12-31"))
    assert parsing._days("2024-Q2", "2024-Q2") == (day("2024-04-01"), day("2024-06-30"))
    assert parsing._days("2024-02", "2024-02") == (day("2024-02-01"), day("2024-02-29"))
    assert parsing._days("2024-01-05", "2024-01-05") == (
        day("2024-01-05"),
        day("2024-01-05"),
    )
    assert parsing._days("2024-01-05", "2024-01-06T12:00")[1] == day("2024-01-06")
    assert parsing._days(dt.date(2024, 1, 1), dt.date(2024, 1, 2))[1] == day(
        "2024-01-02"
    )
    first, last = parsing._days("2020", None)
    assert first == day("2020-01-01")
    assert last == pd.Timestamp.today().normalize()


def test_days_reject_bad_bounds() -> None:
    """This function checks that a reversed range or an unparsable label is an error."""
    with pytest.raises(ValueError, match="after end"):
        parsing._days("2024-02", "2024-01")
    with pytest.raises(ValueError, match="Cannot parse"):
        parsing._days("someday", None)


def test_month_chunks() -> None:
    """This function checks that ranges split at calendar months, the last chunk cut at the end."""
    day = pd.Timestamp
    chunks = parsing._month_chunks(day("2023-12-15"), day("2024-02-10"), 1)
    assert chunks == [
        (day("2023-12-15"), day("2023-12-31")),
        (day("2024-01-01"), day("2024-01-31")),
        (day("2024-02-01"), day("2024-02-10")),
    ]
    two = parsing._month_chunks(day("2024-01-10"), day("2024-04-30"), 2)
    assert two == [
        (day("2024-01-10"), day("2024-02-29")),
        (day("2024-03-01"), day("2024-04-30")),
    ]
    assert parsing._month_chunks(day("2024-01-01"), day("2024-01-01"), 1) == [
        (day("2024-01-01"), day("2024-01-01"))
    ]


def test_small_helpers() -> None:
    """This function checks that the small helpers handle lists, keys, directions, no-data answers and page sizes."""
    assert parsing._as_list(None) == []
    assert parsing._as_list("ES-TSO-9001ITP-90001exit") == ["ES-TSO-9001ITP-90001exit"]
    assert parsing._as_list(pd.Series(["a ", None, "", "b"])) == ["a", "b"]
    assert parsing._as_list(pd.Series(["x", pd.NA], dtype="string")) == ["x"]
    assert parsing._as_list([1, float("nan"), [2], [3, 4]]) == ["1", "[2]", "[3, 4]"]
    assert parsing._strip_key("fr----------") == "FR"
    assert parsing._direction(None) is None
    assert parsing._direction(" Exit ") == "exit"
    with pytest.raises(ValueError, match="entry"):
        parsing._direction("out")
    assert parsing._is_no_data({"message": "No result found"})
    assert not parsing._is_no_data({"message": "other"})
    assert not parsing._is_no_data(["No result found"])
    assert parsing._page_size({"meta": {"total": "7"}}, 3) == 7
    assert parsing._page_size({"meta": {"total": "x"}}, 3) == 3
    assert parsing._page_size({"meta": {}}, 3) == 3
    assert parsing._page_size({}, 3) == 3


def test_records() -> None:
    """This function checks that the row list is found under any key and odd answers are errors."""
    assert parsing._records({"meta": {}, "rows": [{"a": 1}, "junk"]}, "x") == [{"a": 1}]
    assert parsing._records({"message": "No result found"}, "x") == []
    with pytest.raises(RuntimeError, match="Unexpected answer for x"):
        parsing._records({"meta": {}, "rows": {}}, "x")
