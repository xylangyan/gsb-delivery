from typing import Optional


class PostingRecoveryError(Exception):
    """Base class for posting recovery failures."""


class CommitTransportError(PostingRecoveryError):
    """A transport-level failure occurred while delivering or acknowledging COMMIT."""

    def __init__(self, message: str, cause: Optional[BaseException] = None):
        self.cause = cause
        super().__init__(message)


class CommitOutcomeUnknown(PostingRecoveryError):
    """The COMMIT response was lost or the connection died around COMMIT.

    This exception never means that the posting was rolled back.  The caller
    must reconcile the request key against the authoritative primary store.
    """

    def __init__(
        self,
        request_key: str,
        cause: Optional[BaseException] = None,
    ):
        self.request_key = request_key
        self.cause = cause
        message = f"Commit outcome for posting key {request_key!r} is unknown"
        if cause is not None:
            message = f"{message}: {cause}"
        super().__init__(message)


class RequestKeyAlreadyExists(PostingRecoveryError):
    """A concurrent or repeated transaction already committed the key."""

    def __init__(self, request_key: str):
        self.request_key = request_key
        super().__init__(f"Posting request key {request_key!r} already exists")


class ReceiptKeyConflictError(PostingRecoveryError):
    """A recovery payload disagrees with the payload stored for its key."""

    def __init__(self, request_key: str, expected_digest: str, actual_digest: str):
        self.request_key = request_key
        self.expected_digest = expected_digest
        self.actual_digest = actual_digest
        super().__init__(
            f"Payload for posting key {request_key!r} does not match the "
            f"existing receipt ({expected_digest} != {actual_digest})"
        )


class MissingRecoveryRequestError(PostingRecoveryError):
    """An absent key cannot be reconstructed without its original payload."""

    def __init__(self, request_key: str):
        self.request_key = request_key
        super().__init__(
            f"Recovery request {request_key!r} is absent and its original "
            "posting payload was not supplied"
        )


class IncompletePostingError(PostingRecoveryError):
    """A committed key has a partial aggregate.

    Correct atomic writes make this impossible.  The exception exists so a
    formal query never presents a half posting as a valid result.
    """

    def __init__(self, request_key: str, fact_count: int, expected_fact_count: int):
        self.request_key = request_key
        self.fact_count = fact_count
        self.expected_fact_count = expected_fact_count
        super().__init__(
            f"Posting key {request_key!r} is incomplete: "
            f"{fact_count} facts found, expected {expected_fact_count}"
        )
