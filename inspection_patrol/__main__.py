"""Allow ``python -m inspection_patrol`` to run the scenario."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
