"""
Module entry point enabling ``python -m pyentsog``.

Running the package as a module delegates to :func:`pyentsog.core.main`, which
launches the Fire-generated command-line interface, the same as the
``entsog-api`` console script.
"""

from __future__ import annotations

from pyentsog.core import main

if __name__ == "__main__":
    main()
