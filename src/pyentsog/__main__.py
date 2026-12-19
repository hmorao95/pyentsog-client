"""
This module runs the command-line interface as ``python -m pyentsog``.

The ``pyentsog-client`` console script runs the same :func:`pyentsog.cli.cli`.
"""

from pyentsog.cli import cli  # For the CLI entry point

if __name__ == "__main__":
    cli()
