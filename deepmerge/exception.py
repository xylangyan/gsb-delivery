from __future__ import annotations

from typing import Any

import deepmerge.merger


class DeepMergeException(Exception):
    "Base class for all `deepmerge` Exceptions"


class StrategyNotFound(DeepMergeException):
    "Exception for when a strategy cannot be located"


class InvalidMerge(DeepMergeException):
    "Exception for when unable to complete a merge operation"

    def __init__(
        self,
        strategy_list_name: str,
        config: deepmerge.merger.Merger,
        path: list,
        base: Any,
        nxt: Any,
    ) -> None:
        super().__init__(
            f"Could not merge using {strategy_list_name!r} [{config=}, {path=}, {base=}, {nxt=}]"
        )
        self.strategy_list_name = strategy_list_name
        self.config = config
        self.path = path
        self.base = base
        self.nxt = nxt
        return


class MergeStateError(DeepMergeException):
    "Exception raised when a prepared merge is used in an invalid state."


class MergeConflict(DeepMergeException):
    "Exception raised when the signed scope changed after it was prepared."

    def __init__(
        self,
        path: list,
        expected: Any = None,
        actual: Any = None,
        reason: str = "value changed",
    ) -> None:
        super().__init__(f"Merge conflict at {path!r}: {reason}")
        self.path = path
        self.expected = expected
        self.actual = actual
        self.reason = reason


class MergeRejected(DeepMergeException):
    "Exception raised when trying to sign a merge that was already rejected."
