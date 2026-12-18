"""
This module lists the ENTSOG indicators, spelled as the API expects, with no HTTP.

:data:`INDICATORS` lists the point indicators, :data:`CAPACITY_INDICATORS` the
firm and interruptible capacities and :data:`ZONE_INDICATORS` the
balancing-zone ones. :func:`_indicator` maps any casing to the API's spelling.
"""

from __future__ import annotations  # For postponed evaluation of annotations

# Shared plumbing of the wrappers (logging, retries, frames, CLI).


# --------------------------------------------------------------------------- #
# Indicators
# --------------------------------------------------------------------------- #
# Point indicators by group, spelled as the API expects (values are
# case-sensitive). Checked against the live API and the API manual v3.0.
_INDICATOR_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("flow", ("Physical Flow", "Nomination", "Renomination", "Allocation")),
    (
        "capacity",
        (
            "Firm Technical",
            "Firm Booked",
            "Firm Available",
            "Interruptible Total",
            "Interruptible Booked",
            "Interruptible Available",
        ),
    ),
    (
        "interruption",
        (
            "Planned interruption of firm capacity",
            "Unplanned interruption of firm capacity",
            "Planned interruption of interruptible capacity",
            "Actual interruption of interruptible capacity",
        ),
    ),
    (
        "quality",
        ("GCV", "Wobbe Index", "Methane Content", "Hydrogen Content", "Oxygen Content"),
    ),
    (
        "cmp",
        (
            "Available through Oversubscription",
            "Available through Surrender",
            "Available through UIOLI long-term",
            "Available through UIOLI short-term",
        ),
    ),
)

#: The point indicators of ``operationaldatas``, spelled as the API expects.
INDICATORS: tuple[str, ...] = tuple(i for _, group in _INDICATOR_GROUPS for i in group)

#: The capacity indicators :meth:`EntsogClient.capacities` fetches by default.
CAPACITY_INDICATORS: tuple[str, ...] = dict(_INDICATOR_GROUPS)["capacity"]

#: The balancing-zone indicators of ``aggregateddata``.
ZONE_INDICATORS: tuple[str, ...] = (
    "Physical Flow",
    "Nomination/Renomination",
    "Allocation",
)

# Lower-case spelling to the API's spelling, plus the plural the old manual
# printed ("Nominations"), which the API does not know.
_CANONICAL: dict[str, str] = {
    **{i.lower(): i for i in (*INDICATORS, *ZONE_INDICATORS)},
    "nominations": "Nomination",
    "renominations": "Renomination",
    "allocations": "Allocation",
    "physical flows": "Physical Flow",
}


def _indicator(name: str) -> str:
    """
    This function returns an indicator in the API's spelling.

    Matching ignores case and surrounding spaces; an unknown name is passed on
    unchanged, so indicators added to the platform later still work.

    Args:
        name (str): The indicator as given.

    Returns:
        str: The API spelling.
    """
    text = str(name).strip()
    return _CANONICAL.get(text.lower(), text)
