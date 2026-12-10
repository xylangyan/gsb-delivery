class AcceptanceError(Exception):
    """Base class for acceptance batch errors."""


class BatchClosedError(AcceptanceError):
    """Raised when mutating a batch that is already committed or blocked."""

    def __init__(self, batch_id, status):
        self.batch_id = batch_id
        self.status = status
        super().__init__(f"Batch {batch_id!r} is {status}, not open.")


class StaleChangeError(AcceptanceError):
    """Raised when a ticket changes a row version that was superseded."""

    def __init__(self, ticket_id, scope, row_id, base_version, head_version):
        self.ticket_id = ticket_id
        self.scope = scope
        self.row_id = row_id
        self.base_version = base_version
        self.head_version = head_version
        super().__init__(
            f"Ticket {ticket_id!r} based {scope}:{row_id} on v{base_version} "
            f"but head is v{head_version}."
        )
