"""Tests for the response cache with explicit reuse boundaries.

These tests run real GraphQL executions against a simulated regional balance
backend and assert the actual backend call counts, the displayed response
values and the recorded reuse decisions.
"""

from __future__ import annotations

import asyncio

import pytest

from graphql import (
    GraphQLArgument,
    GraphQLBoolean,
    GraphQLField,
    GraphQLInt,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    ResponseCache,
)

pytestmark = pytest.mark.anyio


class FakeClock:
    """Deterministic monotonic clock."""

    def __init__(self) -> None:
        self.time = 0.0

    def __call__(self) -> float:
        return self.time

    def advance(self, seconds: float) -> None:
        self.time += seconds


class BalanceBackend:
    """Simulated backend counting every actual read."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.note_calls = 0
        self.fail_once: dict[str, int] = {}

    def account(self, _root, _info, region: str, scope: str | None = None):
        remaining = self.fail_once.pop(region, 0)
        if remaining:
            self.fail_once[region] = remaining - 1
            raise RuntimeError(f"backend unavailable for {region}")
        self.calls.append((region, scope))
        # Two qualification scopes may coincidentally carry the same balance.
        balances = {
            "cn": 100,
            "us": 200,
        }
        return {
            "region": region,
            "balance": balances[region],
            "scope": scope,
        }

    def note(self, account, _info):
        self.note_calls += 1
        return f"note-{account['region']}"

    def touch(self, _root, _info):
        self.touched = True
        return True


@pytest.fixture
def backend():
    return BalanceBackend()


@pytest.fixture
def schema(backend):
    account_type = GraphQLObjectType(
        "Account",
        {
            "region": GraphQLField(GraphQLNonNull(GraphQLString)),
            "balance": GraphQLField(GraphQLNonNull(GraphQLInt)),
            "scope": GraphQLField(GraphQLString),
            "note": GraphQLField(GraphQLString, resolve=backend.note),
        },
    )
    query_type = GraphQLObjectType(
        "Query",
        {
            "account": GraphQLField(
                account_type,
                args={
                    "region": GraphQLArgument(GraphQLNonNull(GraphQLString)),
                    "scope": GraphQLArgument(GraphQLString),
                },
                resolve=backend.account,
            ),
        },
    )
    mutation_type = GraphQLObjectType(
        "Mutation",
        {"touch": GraphQLField(GraphQLBoolean, resolve=backend.touch)},
    )
    return GraphQLSchema(query=query_type, mutation=mutation_type)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def cache(clock):
    return ResponseCache(default_ttl=10, clock=clock)


BALANCE_QUERY = """
query Balance($region: String!) {
  account(region: $region) { region balance }
}
"""

AUDIT_QUERY = """
query AuditedBalance($region: String!, $withAudit: Boolean!) {
  base: account(region: $region) { region balance }
  ...Audit @include(if: $withAudit)
}
fragment Audit on Query {
  audited: account(region: $region) { region balance scope }
}
"""


def describe_reuse_boundaries():
    async def same_text_with_two_regions_never_mixes_balances(schema, backend, cache):
        cn = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        us = await cache.execute(schema, BALANCE_QUERY, {"region": "us"})
        cn_again = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})

        # Each region keeps its own balance; nothing crosses over.
        assert cn.data == {"account": {"region": "cn", "balance": 100}}
        assert us.data == {"account": {"region": "us", "balance": 200}}
        assert cn_again.data == {"account": {"region": "cn", "balance": 100}}

        # Two distinct regions cost two reads; the repeated region is a hit.
        assert backend.calls == [("cn", None), ("us", None)]
        assert (cn.fetch_count, cn.hit_count) == (1, 0)
        assert (us.fetch_count, us.hit_count) == (1, 0)
        assert (cn_again.fetch_count, cn_again.hit_count) == (0, 1)

        # Qualification scopes differ, so the identities differ as well.
        cn_qualifier = cn.plan[0].qualifier
        us_qualifier = us.plan[0].qualifier
        assert cn_qualifier != us_qualifier
        assert cn.plan[0].identity != us.plan[0].identity

    async def independent_report_on_same_scope_saves_one_read(schema, backend, cache):
        first = await cache.execute(schema, BALANCE_QUERY, {"region": "us"})

        report_query = """
        query RegionalReport($region: String!) {
          account(region: $region) { region balance }
        }
        """
        report = await cache.execute(schema, report_query, {"region": "us"})

        # A different document that confirms the same region and fields is a
        # legitimate cache hit, saving one backend read.
        assert report.data == first.data
        assert report.fetch_count == 0
        assert report.hit_count == 1
        assert len(backend.calls) == 1
        assert report.reads[0].source_request_id == first.request_id

    async def skipped_fragment_is_not_fetched_nor_treated_as_empty(
        schema, backend, cache
    ):
        skipped = await cache.execute(
            schema,
            AUDIT_QUERY,
            {"region": "cn", "withAudit": False},
        )

        # Only the included field is read; the skipped one never reaches the
        # backend and is explicitly marked as not included.
        assert skipped.data == {"base": {"region": "cn", "balance": 100}}
        assert len(backend.calls) == 1
        planned = {scope.response_key: scope for scope in skipped.plan}
        assert set(planned) == {"base", "audited"}
        assert planned["base"].included is True
        assert planned["audited"].included is False
        skipped_scopes = [scope for scope in skipped.plan if not scope.included]
        assert len(skipped_scopes) == 1
        assert "not be treated as fetched empty data" in skipped.boundaries[0]

        # Re-opening with the fragment included must still perform a fresh read
        # for the wider selection instead of reusing an imagined empty value.
        included = await cache.execute(
            schema,
            AUDIT_QUERY,
            {"region": "cn", "withAudit": True},
        )
        assert included.data == {
            "base": {"region": "cn", "balance": 100},
            "audited": {"region": "cn", "balance": 100, "scope": None},
        }
        assert included.fetch_count == 1
        assert included.hit_count == 1

    async def expired_entries_are_refetched_but_old_reports_stay_auditable(
        schema, backend, cache, clock
    ):
        first = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        assert first.fetch_count == 1

        clock.advance(11)  # default TTL is 10
        refreshed = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})

        # Past its validity window, the old result cannot be served.
        assert refreshed.fetch_count == 1
        assert refreshed.hit_count == 0
        assert len(backend.calls) == 2

        # The reopened old report still shows which entry it used at the time.
        old_report = cache.find_report(first.request_id)
        assert old_report is not None
        assert old_report.reads[0].kind == "fetch"
        assert old_report.reads[0].expires_at > old_report.started_at
        explanation = cache.explain(old_report)
        assert explanation["backend_calls"] == 1
        assert explanation["displayed_data"] == first.data

    async def same_field_with_different_qualification_is_fetched_again(
        schema, backend, cache
    ):
        standard_query = """
        query ($region: String!) {
          account(region: $region, scope: "standard") {
            region balance scope
          }
        }
        """
        vip_query = """
        query ($region: String!) {
          account(region: $region, scope: "vip") {
            region balance scope
          }
        }
        """
        standard = await cache.execute(schema, standard_query, {"region": "cn"})
        vip = await cache.execute(schema, vip_query, {"region": "cn"})

        # The displayed balances happen to be equal, yet the qualification
        # scopes differ and each needs its own independent read.
        assert standard.data["account"]["balance"] == (vip.data["account"]["balance"])
        assert standard.plan[0].identity != vip.plan[0].identity
        assert standard.fetch_count == 1
        assert vip.fetch_count == 1
        assert backend.calls == [("cn", "standard"), ("cn", "vip")]

        # Repeating the exact same scope is a hit.
        vip_again = await cache.execute(schema, vip_query, {"region": "cn"})
        assert vip_again.fetch_count == 0
        assert vip_again.hit_count == 1

    async def failed_reads_are_not_cached(schema, backend, cache):
        backend.fail_once["cn"] = 1
        failed = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        assert failed.result.errors
        assert failed.fetch_count == 0
        assert "nothing was cached" in failed.boundaries[0]

        retried = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        assert retried.result.errors is None
        assert retried.fetch_count == 1
        assert len(backend.calls) == 1

    async def nested_fields_still_resolve_from_cached_root(schema, backend, cache):
        query = """
        query ($region: String!) {
          account(region: $region) { region balance note }
        }
        """
        first = await cache.execute(schema, query, {"region": "cn"})
        second = await cache.execute(schema, query, {"region": "cn"})

        # The root read is cached, but nested field resolvers still run to
        # shape the cached object for the response.
        assert first.data == second.data
        assert second.fetch_count == 0
        assert second.hit_count == 1
        assert len(backend.calls) == 1
        assert backend.note_calls == 2

    async def aliases_share_one_backend_read(schema, backend, cache):
        query = """
        query ($region: String!) {
          first: account(region: $region) { region balance }
          second: account(region: $region) { region balance }
        }
        """
        result = await cache.execute(schema, query, {"region": "cn"})
        assert result.data == {
            "first": {"region": "cn", "balance": 100},
            "second": {"region": "cn", "balance": 100},
        }
        assert result.fetch_count == 1
        assert result.hit_count == 1
        assert len(backend.calls) == 1

    async def resolvers_are_restored_after_execution(schema, cache):
        original = schema.query_type.fields["account"].resolve
        await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        assert schema.query_type.fields["account"].resolve is original


def describe_bypasses():
    async def mutations_are_not_cached(schema, backend, cache):
        result = await cache.execute(schema, "mutation { touch }", variable_values={})
        assert result.data == {"touch": True}
        assert result.plan == []
        assert result.fetch_count == 0
        assert "mutation" in result.boundaries[0]
        assert backend.touched is True

    async def incremental_directives_bypass_the_cache(cache):
        query = """
        query ($region: String!) {
          account(region: $region) {
            region
            ...Details @defer
          }
        }
        fragment Details on Account { balance }
        """
        # The plain executor cannot deliver the incremental payload, so the
        # boundary is declared explicitly before any backend call is made.
        reason = cache.bypass_reason(query)
        assert reason is not None
        assert "@defer" in reason

    async def fragment_variables_bypass_the_cache(cache):
        from graphql import parse

        document = parse(
            """
            query ($region: String!) {
              ...Scoped(scope: "vip")
            }
            fragment Scoped($scope: String) on Query {
              account(region: $region, scope: $scope) {
                region balance scope
              }
            }
            """,
            experimental_fragment_arguments=True,
        )
        reason = cache.bypass_reason(document)
        assert reason is not None
        assert "fragment variable" in reason.lower()


def describe_async_resolvers_and_errors():
    async def async_resolver_results_are_cached(schema, backend, cache):
        async def async_account(root, info, region: str, scope: str | None = None):
            return backend.account(root, info, region, scope)

        schema.query_type.fields["account"].resolve = async_account
        first = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        second = await cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        assert first.fetch_count == 1
        assert second.fetch_count == 0
        assert second.hit_count == 1
        assert second.data == first.data
        assert len(backend.calls) == 1

    async def variable_coercion_failures_bypass_caching(schema, backend, cache):
        result = await cache.execute(schema, BALANCE_QUERY, {"region": 123})
        assert result.plan == []
        assert result.fetch_count == 0
        assert result.result.errors
        assert result.boundaries[0].startswith("Variable coercion failed")
        assert len(backend.calls) == 0

    async def skip_if_true_marks_the_field_as_not_included(schema, backend, cache):
        query = """
        query ($skip: Boolean!) {
          account(region: "cn") @skip(if: $skip) { region balance }
        }
        """
        result = await cache.execute(schema, query, {"skip": True})
        # A skipped field is omitted entirely rather than read as null.
        assert result.data == {}
        assert result.fetch_count == 0
        assert result.plan[0].included is False
        assert "not be treated as fetched empty data" in result.boundaries[0]
        assert backend.calls == []

    async def fragment_spread_with_non_matching_type_is_skipped(cache):
        from graphql import (
            GraphQLField as Field,
        )
        from graphql import (
            GraphQLObjectType as Object,
        )
        from graphql import (
            GraphQLSchema as Schema,
        )
        from graphql import (
            GraphQLString,
        )

        other = Object(
            "Other",
            {
                "name": Field(GraphQLString, resolve=lambda *_: "other"),
                "only": Field(GraphQLString, resolve=lambda *_: "only"),
            },
        )
        query_type = Object(
            "Query",
            {
                "account": Field(GraphQLString, resolve=lambda *_: "x"),
                "name": Field(GraphQLString, resolve=lambda *_: "query"),
            },
        )
        local_schema = Schema(query=query_type, types=[other])
        query = """
        query { account ...OnOther }
        fragment OnOther on Other { name only }
        """
        result = await cache.execute(local_schema, query)
        included = {scope.field_name: scope.included for scope in result.plan}
        assert included["account"] is True
        assert included["name"] is False
        assert result.data == {"account": "x"}

    async def matching_inline_fragment_keeps_its_field_included(schema, cache):
        query = """
        query {
          account(region: "cn") { region balance }
          ... on Query { account(region: "cn") { region balance } }
        }
        """
        result = await cache.execute(schema, query)
        assert result.result.errors is None
        assert all(scope.included for scope in result.plan)
        assert result.fetch_count == 1

    async def skipped_inline_fragment_marks_its_field_as_not_included(schema, cache):
        query = """
        query ($skip: Boolean!) {
          account(region: "cn") { region balance }
          ... on Query @skip(if: $skip) {
            other: account(region: "us") { region balance }
          }
        }
        """
        result = await cache.execute(schema, query, {"skip": True})
        included = {scope.response_key: scope.included for scope in result.plan}
        assert included == {"account": True, "other": False}

    async def fields_without_resolver_use_the_default_resolver(cache):
        from graphql import build_schema

        local_schema = build_schema("type Query { greeting: String }")
        result = await cache.execute(
            local_schema, "{ greeting }", root_value={"greeting": "hello"}
        )
        assert result.data == {"greeting": "hello"}
        assert result.fetch_count == 1
        # Wrapping and restoring a field without a resolver keeps it None.
        greeting_field = local_schema.query_type.fields["greeting"]  # type: ignore[union-attr]
        assert greeting_field.resolve is None

    async def list_arguments_are_part_of_the_qualification_scope(cache):
        from graphql import build_schema

        local_schema = build_schema("type Query { totals(regions: [String!]!): [Int] }")

        def totals(_root, _info, regions):
            return [len(region) for region in regions]

        query_type = local_schema.query_type
        assert query_type is not None
        query_type.fields["totals"].resolve = totals
        query = "query ($r: [String!]!) { totals(regions: $r) }"
        first = await cache.execute(local_schema, query, {"r": ["cn", "us"]})
        second = await cache.execute(local_schema, query, {"r": ["cn", "us"]})
        third = await cache.execute(local_schema, query, {"r": ["cn"]})
        assert first.data == {"totals": [2, 2]}
        assert second.hit_count == 1
        # A different list is a different qualification scope.
        assert third.fetch_count == 1
        assert first.plan[0].qualifier

    async def a_custom_ttl_callable_overrides_the_default(schema):
        short_cache = ResponseCache(
            default_ttl=100,
            ttl=lambda identity: 0 if identity[1] == "account" else 100,
        )
        first = await short_cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        second = await short_cache.execute(schema, BALANCE_QUERY, {"region": "cn"})
        # The account entry is born expired, so it is always refetched.
        assert first.fetch_count == 1
        assert second.fetch_count == 1
        assert second.hit_count == 0

    async def an_async_mutation_bypass_runs_through(cache):
        from graphql import (
            GraphQLBoolean,
        )
        from graphql import (
            GraphQLField as Field,
        )
        from graphql import (
            GraphQLObjectType as Object,
        )
        from graphql import (
            GraphQLSchema as Schema,
        )

        async def touch(_root, _info):
            return True

        query_type = Object(
            "Query",
            {"ok": Field(GraphQLBoolean, resolve=lambda *_: True)},
        )
        mutation_type = Object(
            "Mutation",
            {"touch": Field(GraphQLBoolean, resolve=touch)},
        )
        local_schema = Schema(query=query_type, mutation=mutation_type)
        result = await cache.execute(local_schema, "mutation { touch }")
        assert result.data == {"touch": True}
        assert result.plan == []
        assert "mutation" in result.boundaries[0]

    async def cyclic_fragment_does_not_loop(schema, cache):
        query = """
        query { ...Loop }
        fragment Loop on Query {
          account(region: "cn") { region balance }
          ...Loop
        }
        """
        result = await cache.execute(schema, query)
        assert result.result.errors is None
        assert result.fetch_count == 1

    async def sync_mutation_bypass_in_async_execution(schema, cache):
        result = await cache.execute(schema, "mutation { touch }", variable_values={})
        assert result.data == {"touch": True}
        assert result.plan == []
        assert "mutation" in result.boundaries[0]

    async def execution_exception_restores_the_resolvers(cache):
        from graphql import (
            GraphQLField as Field,
        )
        from graphql import (
            GraphQLInterfaceType as Interface,
        )
        from graphql import (
            GraphQLObjectType as Object,
        )
        from graphql import (
            GraphQLSchema as Schema,
        )
        from graphql import (
            GraphQLString,
        )

        base = Interface("Base", {"id": Field(GraphQLString)})
        impl = Object("Impl", {}, interfaces=[base])
        query_type = Object("Query", {"thing": Field(base)})
        invalid_schema = Schema(query=query_type, types=[impl])
        with pytest.raises(TypeError):
            await cache.execute(invalid_schema, "{ thing { id } }")
        # The temporary wrapper must be removed even when execution raises.
        assert query_type.fields["thing"].resolve is None

    def ambiguous_operation_is_rejected(schema, cache):
        query = "{ a: __typename } mutation { __typename }"
        with pytest.raises(ValueError, match="operation"):
            cache.execute_sync(schema, query)

    def a_schema_without_a_query_type_is_rejected(cache):
        from graphql import (
            GraphQLBoolean,
        )
        from graphql import (
            GraphQLField as Field,
        )
        from graphql import (
            GraphQLObjectType as Object,
        )
        from graphql import (
            GraphQLSchema as Schema,
        )

        mutation_type = Object(
            "Mutation",
            {"touch": Field(GraphQLBoolean, resolve=lambda *_: True)},
        )
        mutation_only_schema = Schema(mutation=mutation_type)
        with pytest.raises(TypeError, match="query type"):
            cache.execute_sync(mutation_only_schema, "{ __typename }")

    def stream_directive_is_an_explicit_bypass(cache):
        reason = cache.bypass_reason(
            """
            query {
              __typename
              ... on Query { __typename @stream(initialCount: 1) }
            }
            """
        )
        assert reason is not None
        assert "@stream" in reason


def describe_synchronous_execution():
    def sync_calls_share_the_same_cache(schema, backend, cache):
        first = cache.execute_sync(schema, BALANCE_QUERY, {"region": "cn"})
        second = cache.execute_sync(schema, BALANCE_QUERY, {"region": "cn"})
        assert first.fetch_count == 1
        assert second.fetch_count == 0
        assert second.hit_count == 1
        assert second.data == first.data
        assert len(backend.calls) == 1

    def sync_and_async_entries_are_interchangeable(schema, backend, cache):
        sync_result = cache.execute_sync(schema, BALANCE_QUERY, {"region": "us"})

        async def read_again():
            return await cache.execute(schema, BALANCE_QUERY, {"region": "us"})

        async_result = asyncio.run(read_again())
        assert async_result.hit_count == 1
        assert async_result.data == sync_result.data
        assert len(backend.calls) == 1
