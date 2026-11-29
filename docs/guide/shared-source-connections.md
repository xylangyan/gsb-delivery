---
title: Shared source connections
order: 10
---

A task may poll an external collection source and keep using one connection
for a whole batch even when the partner switches configuration. This feature
is opt-in per task. Tasks that don't opt in keep the regular dependency and
result flow.

The receiver reads the source and opt-in labels after `pre_execute` and binds
the configuration version that is effective at that moment to the delivery.
The task, its dependencies, `Context`, `on_error`, `post_execute` and
`post_save` all see the same connection and version. Changing labels later in
the task never replaces the bound connection.

## Provider

Provide a local provider with open, close and version methods. Open and close
may be sync or async. Version changes are independent of the old batch: new
tasks immediately use the new version while old tasks finish on their
connection.

```python
class FeedConnections:
    def __init__(self) -> None:
        self.versions = {"feeds": "v1"}

    def get_version(self, source: str) -> str:
        return self.versions[source]

    async def open(self, source: str, version: str) -> FeedClient:
        return await FeedClient.connect(source, version)

    async def close(self, source: str, version: str, client: FeedClient) -> None:
        await client.close()
```

Register the provider on the broker:

```python
from taskiq import InMemoryBroker

broker = InMemoryBroker().with_connection_leases(FeedConnections())
```

`with_connection_leases(...)`, `with_connection_provider(...)` and
`with_connections(...)` are equivalent. Passing `connection_provider=` to the
`Receiver` constructor also works.

## Opting a task in

Opt in with a `shared_connection` label and name the source with a
connection-specific label such as `connection_source`:

```python
@broker.task(shared_connection="true", connection_source="feeds")
async def collect_feed(context: Context = TaskiqDepends()) -> None:
    connection = context.connection
    version = context.connection_version
    ...
```

The generic `source` label alone does not enable sharing. It is accepted as
the source name only together with an opt-in label.

## Accessing the binding

Tasks receive the binding through `Context` or dependency injection:

```python
@broker.task
async def collect_feed(
    lease: ConnectionLease = TaskiqDepends(),
) -> None:
    assert lease.version == "v1"
    assert lease.batch == "batch-v1"
    ...
```

`ConnectionLease`, `ConnectionVersion`, `ConnectionBatch` and
`CollectionSource` are injectable per delivery. Middleware callbacks read the
same values from `message.connection_lease` (or `message.connection`
and `message.connection_version`).

## Lifecycle guarantees

- One open per source and version, shared by every concurrent waiter.
- A cancelled waiter leaves its own slot only; it never cancels or releases
  another delivery's connection.
- Open failures are shared by the waiters of that attempt. The next delivery
  may retry the still-effective version.
- The connection closes once after the last delivery's `post_save` returns,
  including when that callback raises.
- Switching versions never waits for the old batch to finish.
