Incremental results
===================

When a GraphQL operation uses ``@defer`` or ``@stream``, the server sends an
initial result followed by subsequent payloads.  Pending identifiers are only
unique within one operation: two operations can both announce a pending result
with the id ``"0"`` at the same response path.  Use
:class:`~graphql.IncrementalResultConsumer` to keep the results of several
operations apart while consuming them on the client.

.. code:: python

    from graphql import IncrementalResultConsumer, experimental_execute_incrementally

    consumer = IncrementalResultConsumer()
    page_a = consumer.open("A")
    page_b = consumer.open("B")

    result_a = experimental_execute_incrementally(schema, document, data_a)
    result_b = experimental_execute_incrementally(schema, document, data_b)

    page_a.apply(result_a.initial_result)
    page_b.apply(result_b.initial_result)

    # A payload carrying id "0" only updates the state it is applied to.
    page_b.apply(await anext(result_b.subsequent_results))
    page_a.apply(await anext(result_a.subsequent_results))

    assert page_a.data["orders"][0]["address"] == "address A"
    assert page_b.data["orders"][0]["address"] == "address B"

The consumer accepts both the execution result objects and their formatted JSON
dictionaries.  :func:`~graphql.consume_incremental_results` drains an
``ExperimentalIncrementalExecutionResults`` object and all its subsequent
payloads into one state.

Response paths are authoritative.  A page may sort the data for presentation,
but :class:`~graphql.IncrementalResultState` applies each update at the response
path where it was produced and records the order identifier that owns that path.
An update therefore never moves to another order just because the visible list
was sorted.

A position that has been announced but not delivered returns
:data:`~graphql.PENDING`; a position that does not exist returns
:data:`~graphql.MISSING`.  This allows a page to show an order while indicating
that its address has not arrived yet.

Every effective update is recorded in
:attr:`~graphql.IncrementalResultState.updates` as an
:class:`~graphql.IncrementalUpdate`.  Each update exposes the operation, the
original response path, the order identifier, and the position of the received
payload (the payload number and the index inside its ``incremental`` list).
Errors reported by a deferred address are kept on the operation that produced
them and can be queried with
:meth:`~graphql.IncrementalResultState.errors_at` or
:meth:`~graphql.IncrementalResultState.errors_for_order`.

Closing one page state does not affect another.  A normal, non-incremental
``ExecutionResult`` is stored unchanged and leaves no pending work.
