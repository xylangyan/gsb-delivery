"""Exceptions raised while expanding deferred include statements."""

from __future__ import annotations

from collections.abc import Iterable

__all__ = ["IncludeCycleError", "IncludeSnapshotError"]


class IncludeCycleError(RuntimeError):
    """A chain of include statements refers back to a file already being read."""

    def __init__(self, include_chain: Iterable[str]):
        self.include_chain = [str(path) for path in include_chain]
        super().__init__("include cycle: " + " -> ".join(self.include_chain))


class IncludeSnapshotError(RuntimeError):
    """An included file changed while one expansion was in progress."""

    def __init__(self, path: str, expected: object, actual: object):
        self.path = str(path)
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"included file changed during expansion: {self.path} "
            f"(expected revision {expected!r}, got {actual!r})"
        )
