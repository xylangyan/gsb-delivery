"""Regression tests for distinguishing measured readings from configured defaults."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from graphql import (
    ExecutionResult,
    GraphQLSchema,
    build_schema,
    graphql,
    graphql_sync,
    parse,
    print_ast,
    print_schema,
)
from graphql.execution import get_variable_values
from graphql.language import (
    FieldNode,
    NullValueNode,
    ObjectValueNode,
    OperationDefinitionNode,
    VariableNode,
)
from graphql.pyutils import Undefined

pytestmark = pytest.mark.anyio

ARGUMENT_DEFAULT = 12
MEMBER_DEFAULT = 12

SCHEMA_TEMPLATE = """
input TemperatureInput {
  temperature: Int = __MEMBER_DEFAULT__
  unit: String = "C"
  probe: String
}

type Reading {
  temperature: Int
  unit: String
  origin: String!
  measured: Boolean!
}

type Query {
  scalarReading(temperature: Int = __ARGUMENT_DEFAULT__): Reading
  objectReading(
    input: TemperatureInput = {
      temperature: __ARGUMENT_DEFAULT__
      unit: "C"
    }
  ): Reading
}
"""

MEASUREMENT_ORIGINS = frozenset(("literal", "variable-input"))


def build_temperature_schema(member_default: int = MEMBER_DEFAULT) -> GraphQLSchema:
    source = SCHEMA_TEMPLATE.replace("__MEMBER_DEFAULT__", str(member_default))
    source = source.replace("__ARGUMENT_DEFAULT__", str(ARGUMENT_DEFAULT))
    return build_schema(source)


def argument_node(info: Any, name: str) -> Any:
    return next(
        (
            argument
            for argument in info.field_nodes[0].arguments or ()
            if argument.name.value == name
        ),
        None,
    )


def variable_origin(info: Any, name: str) -> str:
    source = info.variable_values.sources.get(name)
    if source is None or (
        source.value is Undefined and source.signature.default is None
    ):
        return "unbound-variable"
    if source.value is Undefined:
        return "variable-default"
    if source.value is None:
        return "explicit-null"
    return "variable-input"


def scalar_origin(info: Any, arg_name: str = "temperature") -> str:
    node = argument_node(info, arg_name)
    if node is None:
        return "argument-default"
    value = node.value
    if isinstance(value, VariableNode):
        origin = variable_origin(info, value.name.value)
        return "argument-default" if origin == "unbound-variable" else origin
    if isinstance(value, NullValueNode):
        return "explicit-null"
    return "literal"


def object_origin(info: Any, arg_name: str = "input") -> str:
    node = argument_node(info, arg_name)
    if node is None:
        return "argument-default"
    value = node.value
    if isinstance(value, VariableNode):
        origin = variable_origin(info, value.name.value)
        if origin == "unbound-variable":
            return "argument-default"
        if origin in ("variable-default", "explicit-null"):
            return origin
        source = info.variable_values.sources[value.name.value]
        if isinstance(source.value, dict) and "temperature" not in source.value:
            return "input-field-default"
        return "variable-input"
    if isinstance(value, NullValueNode):
        return "explicit-null"
    if isinstance(value, ObjectValueNode):
        field = next(
            (field for field in value.fields if field.name.value == "temperature"),
            None,
        )
        if field is None:
            return "input-field-default"
        field_value = field.value
        if isinstance(field_value, VariableNode):
            origin = variable_origin(info, field_value.name.value)
            return "input-field-default" if origin == "unbound-variable" else origin
        if isinstance(field_value, NullValueNode):
            return "explicit-null"
        return "literal"
    return "unknown"


def reading_origin(info: Any) -> str:
    return (
        object_origin(info)
        if info.field_name == "objectReading"
        else scalar_origin(info)
    )


class Ledger:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def record(
        self,
        request: str,
        info: Any,
        value: int | None,
        unit: str | None,
        delivered: bool = True,
    ) -> dict[str, Any]:
        origin = reading_origin(info)
        entry = {
            "request": request,
            "alias": info.path.key,
            "field": info.field_name,
            "value": value,
            "unit": unit,
            "origin": origin,
            "delivered": delivered,
            "measured": (
                delivered and origin in MEASUREMENT_ORIGINS and value is not None
            ),
        }
        self.entries.append(entry)
        return entry

    def for_request(self, request: str) -> list[dict[str, Any]]:
        return [entry for entry in self.entries if entry["request"] == request]

    def measurements(self, request: str | None = None) -> list[dict[str, Any]]:
        entries = self.entries if request is None else self.for_request(request)
        return [entry for entry in entries if entry["measured"]]

    def total(self, request: str | None = None) -> int:
        return sum(entry["value"] for entry in self.measurements(request))

    def aliases(self, request: str | None = None) -> list[str]:
        entries = self.entries if request is None else self.for_request(request)
        return [entry["alias"] for entry in entries]


def make_resolver(ledger: Ledger, request: str = "request"):
    def resolve(source: Any, info: Any, **args: Any) -> Any:
        if info.parent_type.name == "Reading":
            return source[info.field_name]

        if info.field_name == "objectReading":
            value = args["input"]
            if value is None:
                temperature = unit = probe = None
            else:
                temperature = value["temperature"]
                unit = value["unit"]
                probe = value.get("probe")
        else:
            temperature = args["temperature"]
            unit = "C"
            probe = None

        entry = ledger.record(request, info, temperature, unit)

        if probe == "unreachable":
            entry["delivered"] = False
            entry["measured"] = False
            raise RuntimeError(f"temperature probe {info.path.key} unreachable")

        return {
            "temperature": temperature,
            "unit": unit,
            "origin": entry["origin"],
            "measured": entry["measured"],
        }

    return resolve


def make_async_resolver(ledger: Ledger, request: str, barrier: AsyncBarrier):
    def resolve(source: Any, info: Any, **args: Any) -> Any:
        if info.parent_type.name == "Reading":
            return source[info.field_name]

        if info.field_name == "objectReading":
            value = args["input"]
            if value is None:
                temperature = unit = probe = None
            else:
                temperature = value["temperature"]
                unit = value["unit"]
                probe = value.get("probe")
        else:
            temperature = args["temperature"]
            unit = "C"
            probe = None

        entry = ledger.record(request, info, temperature, unit)

        if probe == "unreachable":
            entry["delivered"] = False
            entry["measured"] = False
            raise RuntimeError(f"temperature probe {info.path.key} unreachable")

        async def deliver() -> dict[str, Any]:
            await barrier.wait()
            return {
                "temperature": temperature,
                "unit": unit,
                "origin": entry["origin"],
                "measured": entry["measured"],
            }

        return deliver()

    return resolve


def requested_aliases(source: str) -> list[str]:
    operation = parse(source).definitions[0]
    assert isinstance(operation, OperationDefinitionNode)
    return [
        selection.alias.value if selection.alias else selection.name.value
        for selection in operation.selection_set.selections
        if isinstance(selection, FieldNode)
    ]


class AsyncBarrier:
    def __init__(self, parties: int) -> None:
        self.parties = parties
        self.arrived = 0
        self.event = asyncio.Event()

    async def wait(self) -> None:
        self.arrived += 1
        if self.arrived >= self.parties:
            self.event.set()
        await self.event.wait()


def describe_temperature_reading_provenance():
    def describe_variable_defaults():
        def omitted_variable_uses_default_and_is_not_measured():
            schema = build_temperature_schema()
            ledger = Ledger()
            source = """
                query ($temperature: Int = 12) {
                  reading: scalarReading(temperature: $temperature) {
                    temperature
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(
                schema,
                source,
                field_resolver=make_resolver(ledger),
                variable_values={},
            )

            assert result == (
                {
                    "reading": {
                        "temperature": 12,
                        "origin": "variable-default",
                        "measured": False,
                    }
                },
                None,
            )
            assert ledger.measurements() == []
            assert ledger.total() == 0

        def explicit_variable_value_is_measured():
            schema = build_temperature_schema()
            ledger = Ledger()
            source = """
                query ($temperature: Int = 12) {
                  reading: scalarReading(temperature: $temperature) {
                    temperature
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(
                schema,
                source,
                field_resolver=make_resolver(ledger),
                variable_values={"temperature": 12},
            )

            assert result == (
                {
                    "reading": {
                        "temperature": 12,
                        "origin": "variable-input",
                        "measured": True,
                    }
                },
                None,
            )
            assert ledger.measurements() == [
                {
                    "request": "request",
                    "alias": "reading",
                    "field": "scalarReading",
                    "value": 12,
                    "unit": "C",
                    "origin": "variable-input",
                    "delivered": True,
                    "measured": True,
                }
            ]
            assert ledger.total() == 12

        def coerced_values_match_but_sources_differ():
            schema = build_temperature_schema()
            document = parse(
                "query ($temperature: Int = 12) {"
                " scalarReading(temperature: $temperature) }"
            )
            operation = document.definitions[0]
            assert isinstance(operation, OperationDefinitionNode)
            variable_definitions = operation.variable_definitions or ()

            omitted = get_variable_values(schema, variable_definitions, {})
            provided = get_variable_values(
                schema, variable_definitions, {"temperature": 12}
            )
            assert not isinstance(omitted, list)
            assert not isinstance(provided, list)

            assert omitted.coerced == provided.coerced == {"temperature": 12}
            omitted_source = omitted.sources["temperature"]
            provided_source = provided.sources["temperature"]
            assert omitted_source.value is Undefined
            assert omitted_source.signature.default is not None
            assert print_ast(omitted_source.signature.default.literal) == "12"
            assert provided_source.value == 12
            assert provided_source.signature.default is not None
            assert print_ast(provided_source.signature.default.literal) == "12"

        def explicit_null_variable_gets_no_default_and_is_not_measured():
            schema = build_temperature_schema()
            ledger = Ledger()
            source = """
                query ($temperature: Int = 12) {
                  reading: scalarReading(temperature: $temperature) {
                    temperature
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(
                schema,
                source,
                field_resolver=make_resolver(ledger),
                variable_values={"temperature": None},
            )

            assert result == (
                {
                    "reading": {
                        "temperature": None,
                        "origin": "explicit-null",
                        "measured": False,
                    }
                },
                None,
            )
            assert ledger.measurements() == []
            assert ledger.total() == 0

    def describe_argument_and_input_field_defaults():
        def omitted_argument_and_omitted_member_use_the_two_defaults():
            schema = build_temperature_schema(member_default=13)
            ledger = Ledger()
            source = """
                {
                  omittedArgument: objectReading {
                    temperature
                    unit
                    origin
                    measured
                  }
                  omittedMember: objectReading(input: {unit: "C"}) {
                    temperature
                    unit
                    origin
                    measured
                  }
                  explicitNullMember: objectReading(
                    input: {temperature: null, unit: "C"}
                  ) {
                    temperature
                    unit
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(schema, source, field_resolver=make_resolver(ledger))

            assert result == (
                {
                    "omittedArgument": {
                        "temperature": 12,
                        "unit": "C",
                        "origin": "argument-default",
                        "measured": False,
                    },
                    "omittedMember": {
                        "temperature": 13,
                        "unit": "C",
                        "origin": "input-field-default",
                        "measured": False,
                    },
                    "explicitNullMember": {
                        "temperature": None,
                        "unit": "C",
                        "origin": "explicit-null",
                        "measured": False,
                    },
                },
                None,
            )
            assert ledger.measurements() == []
            assert ledger.total() == 0

        def explicit_null_whole_argument_gets_no_temperature_default():
            schema = build_temperature_schema()
            ledger = Ledger()
            source = """
                query ($input: TemperatureInput) {
                  reading: objectReading(input: null) {
                    temperature
                    unit
                    origin
                    measured
                  }
                  variable: objectReading(input: $input) {
                    temperature
                    unit
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(
                schema,
                source,
                field_resolver=make_resolver(ledger),
                variable_values={"input": None},
            )

            assert result == (
                {
                    "reading": {
                        "temperature": None,
                        "unit": None,
                        "origin": "explicit-null",
                        "measured": False,
                    },
                    "variable": {
                        "temperature": None,
                        "unit": None,
                        "origin": "explicit-null",
                        "measured": False,
                    },
                },
                None,
            )
            assert ledger.measurements() == []
            assert ledger.total() == 0

        def unbound_variable_does_not_inherit_the_variable_default():
            schema = build_temperature_schema(member_default=13)
            ledger = Ledger()
            source = """
                query ($temperature: Int, $input: TemperatureInput) {
                  argumentDefault: scalarReading(temperature: $temperature) {
                    temperature
                    origin
                    measured
                  }
                  memberDefault: objectReading(input: {unit: "C"}) {
                    temperature
                    origin
                    measured
                  }
                  objectArgumentDefault: objectReading(input: $input) {
                    temperature
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(
                schema,
                source,
                field_resolver=make_resolver(ledger),
                variable_values={},
            )

            assert result == (
                {
                    "argumentDefault": {
                        "temperature": 12,
                        "origin": "argument-default",
                        "measured": False,
                    },
                    "memberDefault": {
                        "temperature": 13,
                        "origin": "input-field-default",
                        "measured": False,
                    },
                    "objectArgumentDefault": {
                        "temperature": 12,
                        "origin": "argument-default",
                        "measured": False,
                    },
                },
                None,
            )
            assert ledger.measurements() == []
            assert ledger.total() == 0

    def describe_literal_and_invalid_inputs():
        def valid_scalar_literal_is_measured_and_calls_the_resolver():
            schema = build_temperature_schema()
            ledger = Ledger()
            source = """
                {
                  reading: scalarReading(temperature: 12) {
                    temperature
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(schema, source, field_resolver=make_resolver(ledger))

            assert result == (
                {
                    "reading": {
                        "temperature": 12,
                        "origin": "literal",
                        "measured": True,
                    }
                },
                None,
            )
            assert ledger.aliases() == ["reading"]
            assert ledger.total() == 12

        def invalid_variable_returns_an_error_without_calling_the_resolver():
            schema = build_temperature_schema()
            ledger = Ledger()
            source = """
                query ($temperature: Int) {
                  reading: scalarReading(temperature: $temperature) {
                    temperature
                  }
                }
                """

            result = graphql_sync(
                schema,
                source,
                field_resolver=make_resolver(ledger),
                variable_values={"temperature": "12"},
            )

            assert result.data is None
            assert result.errors is not None
            assert len(result.errors) == 1
            assert (
                "Variable '$temperature' has invalid value" in result.errors[0].message
            )
            assert "Int cannot represent non-integer value" in result.errors[0].message
            assert ledger.entries == []

        def invalid_scalar_literal_returns_an_error_without_calling_the_resolver():
            schema = build_temperature_schema()
            ledger = Ledger()

            result = graphql_sync(
                schema,
                '{ reading: scalarReading(temperature: "12") { temperature } }',
                field_resolver=make_resolver(ledger),
            )

            assert result.data is None
            assert result.errors is not None
            assert len(result.errors) == 1
            assert "Int cannot represent non-integer value" in result.errors[0].message
            assert ledger.entries == []

    def describe_member_default_variant():
        def only_inputs_using_the_member_default_change():
            source = """
                query (
                  $scalarDefault: Int = 12
                  $scalarValue: Int
                  $objectDefault: TemperatureInput
                  $objectValue: TemperatureInput
                ) {
                  omittedScalarArgument: scalarReading {
                    temperature
                    origin
                    measured
                  }
                  literalScalar: scalarReading(temperature: 12) {
                    temperature
                    origin
                    measured
                  }
                  variableDefaultScalar: scalarReading(
                    temperature: $scalarDefault
                  ) {
                    temperature
                    origin
                    measured
                  }
                  variableInputScalar: scalarReading(temperature: $scalarValue) {
                    temperature
                    origin
                    measured
                  }
                  omittedObjectArgument: objectReading {
                    temperature
                    origin
                    measured
                  }
                  memberDefaultObject: objectReading(input: {unit: "C"}) {
                    temperature
                    origin
                    measured
                  }
                  literalObject: objectReading(
                    input: {temperature: 12, unit: "C"}
                  ) {
                    temperature
                    origin
                    measured
                  }
                  variableMemberDefaultObject: objectReading(
                    input: $objectDefault
                  ) {
                    temperature
                    origin
                    measured
                  }
                  variableInputObject: objectReading(input: $objectValue) {
                    temperature
                    origin
                    measured
                  }
                }
                """
            variables = {
                "scalarValue": 12,
                "objectDefault": {"unit": "C"},
                "objectValue": {"temperature": 12, "unit": "C"},
            }

            baseline_ledger = Ledger()
            baseline = graphql_sync(
                build_temperature_schema(member_default=12),
                source,
                field_resolver=make_resolver(baseline_ledger, "baseline"),
                variable_values=variables,
            )
            variant_ledger = Ledger()
            variant = graphql_sync(
                build_temperature_schema(member_default=13),
                source,
                field_resolver=make_resolver(variant_ledger, "variant"),
                variable_values=variables,
            )

            assert baseline.errors is None
            assert variant.errors is None
            assert baseline.data is not None
            assert variant.data is not None

            baseline_by_alias = baseline.data
            variant_by_alias = variant.data
            assert {
                alias: reading["temperature"]
                for alias, reading in baseline_by_alias.items()
            } == {
                "omittedScalarArgument": 12,
                "literalScalar": 12,
                "variableDefaultScalar": 12,
                "variableInputScalar": 12,
                "omittedObjectArgument": 12,
                "memberDefaultObject": 12,
                "literalObject": 12,
                "variableMemberDefaultObject": 12,
                "variableInputObject": 12,
            }
            assert {
                alias: reading["temperature"]
                for alias, reading in variant_by_alias.items()
                if alias in ("memberDefaultObject", "variableMemberDefaultObject")
            } == {
                "memberDefaultObject": 13,
                "variableMemberDefaultObject": 13,
            }
            for alias in baseline_by_alias:
                expected = (
                    13
                    if alias in ("memberDefaultObject", "variableMemberDefaultObject")
                    else 12
                )
                assert variant_by_alias[alias]["temperature"] == expected
                assert (
                    variant_by_alias[alias]["origin"]
                    == baseline_by_alias[alias]["origin"]
                )

            assert {
                alias: reading["origin"] for alias, reading in baseline_by_alias.items()
            } == {
                "omittedScalarArgument": "argument-default",
                "literalScalar": "literal",
                "variableDefaultScalar": "variable-default",
                "variableInputScalar": "variable-input",
                "omittedObjectArgument": "argument-default",
                "memberDefaultObject": "input-field-default",
                "literalObject": "literal",
                "variableMemberDefaultObject": "input-field-default",
                "variableInputObject": "variable-input",
            }
            assert baseline_ledger.total() == 48
            assert variant_ledger.total() == 48
            assert baseline_ledger.total() == variant_ledger.total()

    def describe_parallel_requests():
        async def parallel_requests_keep_measured_and_default_readings_separate():
            schema = build_temperature_schema()
            ledger = Ledger()
            barrier = AsyncBarrier(2)

            alpha_source = """
                {
                  alphaMeasured: objectReading(
                    input: {temperature: 12, unit: "C"}
                  ) {
                    temperature
                    unit
                    origin
                    measured
                  }
                  alphaUnreachable: objectReading(
                    input: {
                      temperature: 12
                      unit: "C"
                      probe: "unreachable"
                    }
                  ) {
                    temperature
                    unit
                    origin
                    measured
                  }
                }
                """
            beta_source = """
                {
                  betaDefault: objectReading {
                    temperature
                    unit
                    origin
                    measured
                  }
                }
                """
            charlie_source = """
                query Charlie {
                  charlieSkipped: scalarReading(temperature: 12)
                    @skip(if: true) {
                    temperature
                    origin
                    measured
                  }
                }
                """

            alpha_result, beta_result, charlie_result = await asyncio.gather(
                graphql(
                    schema,
                    alpha_source,
                    field_resolver=make_async_resolver(ledger, "alpha", barrier),
                ),
                graphql(
                    schema,
                    beta_source,
                    field_resolver=make_async_resolver(ledger, "beta", barrier),
                ),
                graphql(schema, charlie_source),
            )

            assert barrier.arrived == 2
            assert isinstance(alpha_result, ExecutionResult)
            assert isinstance(beta_result, ExecutionResult)
            assert isinstance(charlie_result, ExecutionResult)

            assert alpha_result.data == {
                "alphaMeasured": {
                    "temperature": 12,
                    "unit": "C",
                    "origin": "literal",
                    "measured": True,
                },
                "alphaUnreachable": None,
            }
            assert alpha_result.errors is not None
            assert len(alpha_result.errors) == 1
            assert alpha_result.errors[0].path == ["alphaUnreachable"]
            assert "unreachable" in alpha_result.errors[0].message

            assert beta_result == (
                {
                    "betaDefault": {
                        "temperature": 12,
                        "unit": "C",
                        "origin": "argument-default",
                        "measured": False,
                    }
                },
                None,
            )
            assert charlie_result == ({}, None)

            assert ledger.aliases("alpha") == [
                "alphaMeasured",
                "alphaUnreachable",
            ]
            assert ledger.aliases("beta") == ["betaDefault"]
            assert ledger.aliases("charlie") == []
            assert ledger.measurements("alpha") == [
                {
                    "request": "alpha",
                    "alias": "alphaMeasured",
                    "field": "objectReading",
                    "value": 12,
                    "unit": "C",
                    "origin": "literal",
                    "delivered": True,
                    "measured": True,
                }
            ]
            assert ledger.total("alpha") == 12
            assert ledger.measurements("beta") == []
            assert ledger.total("beta") == 0
            assert ledger.total() == 12

            charlie_receipt = {
                "request": charlie_source,
                "requested_aliases": requested_aliases(charlie_source),
                "completed_aliases": (
                    list(charlie_result.data) if charlie_result.data else []
                ),
                "measured_aliases": [
                    entry["alias"] for entry in ledger.measurements("charlie")
                ],
                "calibration_total": ledger.total("charlie"),
            }
            assert charlie_receipt == {
                "request": charlie_source,
                "requested_aliases": ["charlieSkipped"],
                "completed_aliases": [],
                "measured_aliases": [],
                "calibration_total": 0,
            }

    def describe_published_schema():
        def republished_schema_only_counts_measured_readings():
            schema = build_temperature_schema()
            published = print_schema(schema)
            assert "temperature: Int = 12" in published
            assert 'input: TemperatureInput = { temperature: 12, unit: "C" }' in (
                published
            )
            republished = build_schema(published)

            ledger = Ledger()
            source = """
                query RoundTrip(
                  $defaulted: Int = 12
                  $provided: Int
                ) {
                  literal: scalarReading(temperature: 12) {
                    temperature
                    origin
                    measured
                  }
                  providedVariable: scalarReading(temperature: $provided) {
                    temperature
                    origin
                    measured
                  }
                  argumentDefault: scalarReading {
                    temperature
                    origin
                    measured
                  }
                  memberDefault: objectReading(input: {unit: "C"}) {
                    temperature
                    origin
                    measured
                  }
                  variableDefault: scalarReading(temperature: $defaulted) {
                    temperature
                    origin
                    measured
                  }
                  explicitNull: scalarReading(temperature: null) {
                    temperature
                    origin
                    measured
                  }
                  skipped: scalarReading(temperature: 12) @skip(if: true) {
                    temperature
                    origin
                    measured
                  }
                }
                """

            result = graphql_sync(
                republished,
                source,
                field_resolver=make_resolver(ledger),
                variable_values={"provided": 12},
            )

            assert result.errors is None
            assert result.data is not None
            assert "skipped" not in result.data
            assert result.data == {
                "literal": {
                    "temperature": 12,
                    "origin": "literal",
                    "measured": True,
                },
                "providedVariable": {
                    "temperature": 12,
                    "origin": "variable-input",
                    "measured": True,
                },
                "argumentDefault": {
                    "temperature": 12,
                    "origin": "argument-default",
                    "measured": False,
                },
                "memberDefault": {
                    "temperature": 12,
                    "origin": "input-field-default",
                    "measured": False,
                },
                "variableDefault": {
                    "temperature": 12,
                    "origin": "variable-default",
                    "measured": False,
                },
                "explicitNull": {
                    "temperature": None,
                    "origin": "explicit-null",
                    "measured": False,
                },
            }
            assert {
                alias: reading["origin"] for alias, reading in result.data.items()
            } == {
                "literal": "literal",
                "providedVariable": "variable-input",
                "argumentDefault": "argument-default",
                "memberDefault": "input-field-default",
                "variableDefault": "variable-default",
                "explicitNull": "explicit-null",
            }
            assert ledger.measurements() == [
                {
                    "request": "request",
                    "alias": "literal",
                    "field": "scalarReading",
                    "value": 12,
                    "unit": "C",
                    "origin": "literal",
                    "delivered": True,
                    "measured": True,
                },
                {
                    "request": "request",
                    "alias": "providedVariable",
                    "field": "scalarReading",
                    "value": 12,
                    "unit": "C",
                    "origin": "variable-input",
                    "delivered": True,
                    "measured": True,
                },
            ]
            assert ledger.total() == 24

            invalid_ledger = Ledger()
            invalid_result = graphql_sync(
                republished,
                "query ($temperature: Int) {"
                " reading: scalarReading(temperature: $temperature) {"
                " temperature } }",
                field_resolver=make_resolver(invalid_ledger),
                variable_values={"temperature": "12"},
            )
            assert invalid_result.data is None
            assert invalid_result.errors is not None
            assert len(invalid_result.errors) == 1
            assert "Variable '$temperature' has invalid value" in (
                invalid_result.errors[0].message
            )
            assert invalid_ledger.entries == []

            measured_receipt = {
                "status": "measured",
                "aliases": [entry["alias"] for entry in ledger.measurements()],
                "calibration_total": ledger.total(),
            }
            default_receipt = {
                "status": "default",
                "statuses": [
                    entry["origin"]
                    for entry in ledger.entries
                    if entry["origin"]
                    in (
                        "argument-default",
                        "input-field-default",
                        "variable-default",
                    )
                ],
                "calibration_total": 0,
            }
            not_called_aliases = sorted(
                set(requested_aliases(source)) - set(result.data or ())
            )
            not_called_receipt = {
                "status": "not-called",
                "aliases": not_called_aliases,
                "calibration_total": sum(
                    entry["value"]
                    for entry in ledger.measurements()
                    if entry["alias"] in not_called_aliases
                ),
            }
            type_invalid_receipt = {
                "status": "type-invalid",
                "message": invalid_result.errors[0].message,
                "calls": invalid_ledger.entries,
                "calibration_total": invalid_ledger.total(),
            }

            assert measured_receipt == {
                "status": "measured",
                "aliases": ["literal", "providedVariable"],
                "calibration_total": 24,
            }
            assert default_receipt == {
                "status": "default",
                "statuses": [
                    "argument-default",
                    "input-field-default",
                    "variable-default",
                ],
                "calibration_total": 0,
            }
            assert not_called_receipt == {
                "status": "not-called",
                "aliases": ["skipped"],
                "calibration_total": 0,
            }
            assert type_invalid_receipt["status"] == "type-invalid"
            assert type_invalid_receipt["calls"] == []
            assert type_invalid_receipt["calibration_total"] == 0
            assert (
                len(
                    {
                        measured_receipt["status"],
                        default_receipt["status"],
                        not_called_receipt["status"],
                        type_invalid_receipt["status"],
                    }
                )
                == 4
            )
