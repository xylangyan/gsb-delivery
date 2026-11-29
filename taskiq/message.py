from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from taskiq.labels import parse_label


class TaskiqMessage(BaseModel):
    """
    Message abstractions.

    This an internal class used
    by brokers. Every remote call
    receive such messages.
    """

    task_id: str
    task_name: str
    labels: dict[str, Any]
    labels_types: dict[str, int] | None = None
    args: list[Any]
    kwargs: dict[str, Any]

    # Connection state is bound by the receiver to one delivery.
    # It is never serialized to the broker and never changes labels.
    connection_source: str | None = Field(default=None, exclude=True)
    connection_version: Any = Field(default=None, exclude=True)
    connection_lease: Any = Field(default=None, exclude=True)
    connection_batch: Any = Field(default=None, exclude=True)
    connection_leases: dict[str, Any] = Field(default_factory=dict, exclude=True)

    model_config = ConfigDict(arbitrary_types_allowed=True)

    @property
    def connection_versions(self) -> dict[str, Any]:
        """Versions bound to each collection source of this delivery."""
        return {
            source: getattr(lease, "version", None)
            for source, lease in self.connection_leases.items()
        }

    @property
    def lease(self) -> Any:
        """Connection lease bound to this delivery."""
        return self.connection_lease

    @property
    def connection(self) -> Any:
        """Connection bound to this delivery."""
        lease = self.connection_lease
        return None if lease is None else lease.connection

    @property
    def source(self) -> str | None:
        """Collection source bound to this delivery."""
        return self.connection_source

    @property
    def batch(self) -> Any:
        """Batch marker of the connection bound to this delivery."""
        return self.connection_batch

    def bind_connection_lease(self, lease: Any) -> None:
        """Bind one lease and its source, version and batch to this delivery."""
        self.connection_lease = lease
        self.connection_source = lease.source
        self.connection_version = lease.version
        self.connection_batch = lease.batch
        leases = dict(self.connection_leases)
        leases[lease.source] = lease
        self.connection_leases = leases

    def parse_labels(self) -> None:
        """
        Parse labels.

        :return: None
        """
        if self.labels_types is None:
            return

        for label, label_type in self.labels_types.items():
            if label in self.labels:
                self.labels[label] = parse_label(self.labels[label], label_type)


class BrokerMessage(BaseModel):
    """Format of messages for brokers."""

    task_id: str
    task_name: str
    message: bytes
    labels: dict[str, Any]
