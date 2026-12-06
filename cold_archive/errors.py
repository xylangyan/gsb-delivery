"""Exception hierarchy for the cold-archive workflow."""


class ColdArchiveError(Exception):
    """Base class for all cold-archive errors."""


class SourceAlreadyRead(ColdArchiveError):
    """The one-time source read window was consumed more than once."""


class ProofError(ColdArchiveError):
    """A signed slice failed signature / CRC / length verification."""


class VersionMismatch(ProofError):
    """A proof is bound to a different volume version than the review batch."""


class TilingError(ProofError):
    """Proof ranges do not form an exact, non-overlapping contiguous tiling."""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code


class SliceCrcMismatch(ColdArchiveError):
    """Actual streamed bytes disagree with a signed slice length/CRC32."""


class ObjectVerificationError(ColdArchiveError):
    """Committed object failed part readback or standard-ZIP verification."""


class UnknownWriteCredential(ColdArchiveError):
    """The object store has no session for the supplied write credential."""


class RecoveryBlocked(ColdArchiveError):
    """Recovery queried the real state and refused to publish an unverified session."""


class ManifestConflict(ColdArchiveError):
    """A stale manifest writer tried to move the current pointer backwards."""


class CommitOutcomeUnknown(ColdArchiveError):
    """The commit request may have reached the store but its result was not received."""
