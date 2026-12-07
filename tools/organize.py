"""Command-line wrapper for the offline INI organizer.

Usage::

    python -m tools.organize work_order.json --scroll-out scroll.ini \\
        --report-out report.json

The implementation and the work-order schema live in
:mod:`configupdater.organize`.
"""

from __future__ import annotations

from collections.abc import Sequence

from configupdater.organize import main


def run(argv: Sequence[str] | None = None) -> int:
    """Run the organizer CLI and return the process exit code."""
    return main(argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(run())
