"""The `ruptures.exceptions` module includes all custom warnings and error
classes used across ruptures."""

__all__ = [
    "BadSegmentationParameters",
    "NotEnoughPoints",
    "NotEnoughCandidates",
    "CoverageGap",
]


class NotEnoughPoints(Exception):
    """Raise this exception when there is not enough point to calculate a cost
    function."""


class BadSegmentationParameters(Exception):
    """Raise this exception when a segmentation is not possible given the
    parameters."""


class NotEnoughCandidates(Exception):
    """Raise this exception when the requested number of cuts cannot be placed
    because there are fewer admissible candidate cut times than required cuts.

    Used by the real-time, interval-based segmenter
    ([`ruptures.timeseg`][ruptures.timeseg]).
    """


class CoverageGap(Exception):
    """Raise this exception when every way of placing the requested number of
    cuts leaves at least one segment of one channel below its minimum valid
    coverage.

    The exception carries review samples: a few candidate segmentations and,
    for each, the (segment, channel) pairs that do not meet the coverage
    requirement. It is never raised in place of a success with fewer cuts.

    Used by the real-time, interval-based segmenter
    ([`ruptures.timeseg`][ruptures.timeseg]).

    Attributes:
        samples (list[dict]): review samples, each a dictionary with keys
            ``cuts`` (list[float]), ``gaps`` (list[dict]) and ``n_gaps`` (int).
        n_combinations (int): number of complete cut combinations that were
            examined.
    """

    def __init__(self, message: str, samples: list[dict], n_combinations: int) -> None:
        super().__init__(message)
        self.samples = samples
        self.n_combinations = n_combinations
