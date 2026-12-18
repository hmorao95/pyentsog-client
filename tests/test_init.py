"""This module tests the package interface: exports and versions."""

from __future__ import annotations  # For postponed evaluation of annotations

from pathlib import Path  # For the repository root

import pyentsog  # For the package's version and exports
from pyentsog import cli  # For the CLI's main function


def test_version_matches_citation() -> None:
    """This function checks that the version in pyproject.toml, CITATION.cff and the package agree."""
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text("utf-8")
    citation = (root / "CITATION.cff").read_text("utf-8")
    version = pyproject.split('version = "', 1)[1].split('"', 1)[0]
    assert f'version: "{version}"' in citation
    assert pyentsog.__version__ == version


def test_public_names() -> None:
    """This function checks that the package exports the same names as before the move to modules."""
    assert sorted(pyentsog.__all__) == [
        "BASE_URL",
        "CAPACITY_INDICATORS",
        "DATASETS",
        "Dataset",
        "EntsogClient",
        "INDICATORS",
        "RATE_LIMIT",
        "ZONE_INDICATORS",
        "main",
    ]
    assert pyentsog.main is cli.main
