from __future__ import annotations

from typing import Any

from .__main__ import cli_detect, query_yes_no

__all__ = (
    "cli_detect",
    "cli_rollover",
    "query_yes_no",
)


def __getattr__(name: str) -> Any:
    if name == "cli_rollover":
        from .rollover import cli_rollover

        return cli_rollover
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
