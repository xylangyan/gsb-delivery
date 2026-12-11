Caching Reads
-------------

.. currentmodule:: graphql

When the same queries are run repeatedly, for example by data collection jobs
that produce different reports, you can reuse successful read responses with
the :class:`ResponseCache` from :mod:`graphql.utilities`.

The cache never keys on the query text alone. A cache entry is identified by
the root field identity, which combines:

* the object type that owns the field,
* the field name,
* the frozen coerced arguments (the *qualification scope*),
* the directives on the field, and
* the selected sub-fields.

Only successful root ``Query`` reads are cached, each entry carries an expiry
time, and every request keeps an auditable record of the reads it performed.

Basic usage
~~~~~~~~~~~

Create a cache and execute queries through ``execute_sync`` (or the
asynchronous :meth:`ResponseCache.execute`)::

    from graphql import build_schema, ResponseCache

    schema = build_schema("""
        type Account { region: String!, balance: Int! }
        type Query { account(region: String!): Account }
    """)

    class Root:
        def account(self, info, region):
            return {"region": region, "balance": {"cn": 100, "us": 200}[region]}

    cache = ResponseCache(default_ttl=300)
    query = "query ($r: String!) { account(region: $r) { region balance } }"

    first = cache.execute_sync(schema, query, {"r": "cn"}, root_value=Root())
    second = cache.execute_sync(schema, query, {"r": "cn"}, root_value=Root())

The second request confirms exactly the same scope, so it is served from the
cache and makes no new backend call:

* ``first.fetch_count`` is ``1`` and ``first.hit_count`` is ``0``,
* ``second.fetch_count`` is ``0`` and ``second.hit_count`` is ``1``,
* both display identical ``data``.

Reuse boundaries
~~~~~~~~~~~~~~~~

Identical query text with different variables does not share results, because
the arguments are part of the identity. Running the query above with
``{"r": "us"}`` fetches independently and can never return the ``cn`` balance.

A field or fragment skipped with ``@skip``/``@include`` or a non-matching
fragment condition is not executed. It is recorded in the plan with
``included=False``; its absence must not be mistaken for an empty value that
was actually read.

The same field requested through different qualification scopes, for example
``account(region: "cn", scope: "vip")`` versus ``account(region: "cn")``, gets a
different identity and is fetched independently, even if the backend happens
to return equal values.

Entries past their time to live are never served. You can pass a custom
``clock`` for deterministic tests or a ``ttl`` callable for per-field freshness
windows::

    cache = ResponseCache(
        default_ttl=300,
        ttl=lambda identity: 5 if identity[1] == "account" else 300,
    )

Audit trail
~~~~~~~~~~~

Every result is a :class:`CachedExecutionResult` exposing the actual call
counts, the planned :class:`FieldScope` values, the recorded
:class:`CachedRead` entries and human-readable boundary messages. Use
:meth:`ResponseCache.explain` for a plain summary, and
:meth:`ResponseCache.find_report` to reopen an old report even after its entry
has expired::

    summary = cache.explain(second)
    summary["backend_calls"]  # 0
    summary["cache_hits"]     # 1

Each :class:`CachedRead` records ``source_request_id``, so a reused value can be
traced back to the request that originally fetched it.

Operations that cannot be cached safely (mutations, subscriptions, fragment
variable definitions and ``@defer``/``@stream``) are executed plainly. Call
:meth:`ResponseCache.bypass_reason` before running a request to learn why.
