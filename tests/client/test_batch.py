# -*- coding: utf-8; -*-
#
# Licensed to CRATE Technology GmbH ("Crate") under one or more contributor
# license agreements.  See the NOTICE file distributed with this work for
# additional information regarding copyright ownership.  Crate licenses
# this file to you under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.  You may
# obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.  See the
# License for the specific language governing permissions and limitations
# under the License.

import pytest

from crate.client._batch import (
    BatchPlan,
    TypedParam,
    plan_batch,
    scan_placeholders,
    send_batch_plan,
)
from crate.client.cursor import _convert_named_bulk_params
from crate.client.exceptions import ProgrammingError
from crate.testing.double import RecordingClient

SQL = (
    "SELECT %(a)s, %(a)s, %(b)s, "
    "'%(fake_literal)s' AS lit, "
    '"%(fake_ident)s" AS ident, '
    "-- line %(fake_line)s\n"
    "/* block %(fake_block)s */ "
    "FROM wide_table WHERE c = %(c)s"
)

CLEAN_SQL = "SELECT %(a)s, %(a)s, %(b)s FROM wide_table WHERE c = %(c)s"

INT_PARAMS = [
    TypedParam("a", "int"),
    TypedParam("b", "int"),
    TypedParam("c", "int"),
]

ROWS = [
    {"a": 1, "b": 1, "c": 2},
    {"a": 3, "b": 3, "c": 4},
    {"a": 5, "b": 6, "c": 6},
]


def test_scan_ignores_literals_identifiers_and_comments():
    placeholders = scan_placeholders(SQL)
    assert [item.name for item in placeholders] == ["a", "a", "b", "c"]
    assert [item.ordinal for item in placeholders] == [1, 2, 3, 4]
    # Every non-placeholder byte, including the fake placeholders, is real.
    assert "'%(fake_literal)s'" in SQL
    assert '"%(fake_ident)s"' in SQL
    assert "-- line %(fake_line)s" in SQL
    assert "/* block %(fake_block)s */" in SQL


def test_scan_handles_escaped_quotes_and_nested_comments():
    sql = (
        "SELECT 'it''s %(fake)s', \"q\"\"%(fake)s\", "
        "/* outer /* inner %(fake)s */ still comment */ "
        "%(real)s -- trailing %(fake)s"
    )
    placeholders = scan_placeholders(sql)
    assert [item.name for item in placeholders] == ["real"]


def test_scan_reports_unterminated_regions():
    with pytest.raises(ProgrammingError, match="Unterminated quoted"):
        scan_placeholders("SELECT '%(a)s")
    with pytest.raises(ProgrammingError, match="Unterminated block comment"):
        scan_placeholders("/* %(a)s")


def test_plan_minimal_requests_with_longest_early_segment():
    plan = plan_batch([(SQL, INT_PARAMS)], ROWS, slot_limit=2)

    assert plan.rejected is None
    assert len(plan.requests) == 2
    first, second = plan.requests

    # First request keeps the longest prefix that stays within two slots.
    assert [row.index for row in first.rows] == [0, 1]
    assert [row.index for row in second.rows] == [2]

    first_sql = first.statements[0].sql
    assert first_sql == (
        "SELECT $1, $1, $1, "
        "'%(fake_literal)s' AS lit, "
        '"%(fake_ident)s" AS ident, '
        "-- line %(fake_line)s\n"
        "/* block %(fake_block)s */ "
        "FROM wide_table WHERE c = $2"
    )
    assert first.statements[0].bulk_args == [[1, 2], [3, 4]]
    assert first.slot_types == {1: "int", 2: "int"}

    second_sql = second.statements[0].sql
    assert second_sql.startswith("SELECT $1, $1, $2, ")
    assert second_sql.endswith("FROM wide_table WHERE c = $2")
    assert second.statements[0].bulk_args == [[5, 6]]


def test_service_double_receives_real_values_and_types_per_position():
    plan = plan_batch([(SQL, INT_PARAMS)], ROWS, slot_limit=2)
    client = RecordingClient()

    sent = send_batch_plan(plan, client)

    assert len(sent) == 2
    assert len(client.receipts) == 2

    first_receipt = client.receipts[0]
    assert first_receipt.bulk_args == [[1, 2], [3, 4]]
    assert [
        (item.value, item.type_name, item.row_index)
        for item in first_receipt.positions
        if item.position == 1
    ] == [(1, "int", 0), (3, "int", 1)]
    assert [
        (item.value, item.type_name, item.row_index)
        for item in first_receipt.positions
        if item.position == 2
    ] == [(2, "int", 0), (4, "int", 1)]

    second_receipt = client.receipts[1]
    assert second_receipt.bulk_args == [[5, 6]]
    assert [
        (item.value, item.type_name, item.row_index)
        for item in second_receipt.positions
        if item.position == 1
    ] == [(5, "int", 0)]
    assert [
        (item.value, item.type_name, item.row_index)
        for item in second_receipt.positions
        if item.position == 2
    ] == [(6, "int", 0)]


def test_named_execution_remains_reference_path_for_clean_sql():
    converted_sql, bulk_args = _convert_named_bulk_params(CLEAN_SQL, ROWS)
    assert converted_sql == "SELECT $1, $1, $2 FROM wide_table WHERE c = $3"
    assert bulk_args == [
        [1, 1, 2],
        [3, 3, 4],
        [5, 6, 6],
    ]


def test_same_display_value_different_type_never_shares_slot():
    sql = "SELECT %(b)s, %(c)s"
    schedule = [TypedParam("b", "int"), TypedParam("c", "str")]
    rows = [{"b": 1, "c": "1"}]

    plan = plan_batch([(sql, schedule)], rows, slot_limit=2)

    assert plan.rejected is None
    request = plan.requests[0]
    assert request.statements[0].sql == "SELECT $1, $2"
    assert request.statements[0].bulk_args == [[1, "1"]]
    assert request.slot_types == {1: "int", 2: "str"}


def test_approved_type_violation_names_parameter_and_sends_nothing():
    client = RecordingClient()
    schedule = [TypedParam("a", "int")]
    with pytest.raises(ProgrammingError, match="Named parameter 'a'"):
        plan_batch(
            [("SELECT %(a)s", schedule)],
            [{"a": "1"}],
            slot_limit=2,
        )
    assert client.receipts == []


def test_none_is_its_own_type_and_does_not_merge():
    schedule = [TypedParam("a", "NoneType"), TypedParam("b", "int")]
    rows = [{"a": None, "b": 1}]
    plan = plan_batch([("SELECT %(a)s, %(b)s", schedule)], rows, slot_limit=2)

    request = plan.requests[0]
    assert request.slot_types == {1: "NoneType", 2: "int"}
    assert request.statements[0].bulk_args == [[None, 1]]

    with pytest.raises(ProgrammingError, match="Named parameter 'a'"):
        plan_batch(
            [("SELECT %(a)s", [TypedParam("a", "int")])],
            [{"a": None}],
            slot_limit=2,
        )


def test_missing_field_is_bad_row_named_origin_no_request():
    client = RecordingClient()
    with pytest.raises(
        ProgrammingError, match="Named parameter 'b' not found in batch row 1"
    ):
        plan_batch(
            [(CLEAN_SQL, INT_PARAMS)],
            [ROWS[0], {"a": 7, "c": 9}],
            slot_limit=2,
        )
    assert client.receipts == []


def test_row_that_does_not_fit_alone_reports_original_location():
    sql = "SELECT %(a)s + %(b)s + %(c)s"
    plan = plan_batch([(sql, INT_PARAMS)], [{"a": 1, "b": 2, "c": 3}], 2)

    assert plan.requests == []
    rejected = plan.rejected
    assert rejected is not None
    assert rejected.param_name == "c"
    assert rejected.required_slots == 3
    assert rejected.slot_limit == 2
    assert rejected.location["statement_index"] == 0
    start = rejected.location["start"]
    end = rejected.location["end"]
    assert sql[start:end] == "%(c)s"
    assert "placeholder #3" in rejected.message

    client = RecordingClient()
    with pytest.raises(ProgrammingError, match="parameter 'c'"):
        send_batch_plan(plan, client)
    assert client.receipts == []


def test_quoted_identifier_is_scanned_not_bound():
    sql = 'SELECT * FROM t WHERE "a" = %(a)s AND "b %(x)s" = %(b)s'
    schedule = [TypedParam("a", "int"), TypedParam("b", "int")]
    plan = plan_batch([(sql, schedule)], [{"a": 1, "b": 1}], 2)

    request = plan.requests[0]
    assert request.statements[0].sql == (
        'SELECT * FROM t WHERE "a" = $1 AND "b %(x)s" = $1'
    )
    assert request.statements[0].bulk_args == [[1]]


def test_two_statements_incompatible_shared_type_rejected_before_batching():
    statements = [
        (
            "INSERT INTO t (a, b) VALUES (%(a)s, %(b)s)",
            [TypedParam("a", "int"), TypedParam("b", "int")],
        ),
        ("SELECT %(a)s", [TypedParam("a", "str")]),
    ]
    with pytest.raises(ProgrammingError, match="Named parameter 'a'"):
        plan_batch(statements, ROWS, slot_limit=2)


def test_transaction_split_when_local_fits_but_joint_slots_exceed():
    statements = [
        (
            "INSERT INTO t (a, b) VALUES (%(a)s, %(b)s)",
            [TypedParam("a", "int"), TypedParam("b", "int")],
        ),
        (
            "SELECT %(a)s, %(c)s",
            [TypedParam("a", "int"), TypedParam("c", "int")],
        ),
    ]
    rows = [
        {"a": 1, "b": 1, "c": 2},
        {"a": 3, "b": 4, "c": 3},
    ]

    plan = plan_batch(statements, rows, slot_limit=2)

    assert plan.rejected is None
    assert len(plan.requests) == 2
    first, second = plan.requests

    # Every request carries both statements of the transaction.
    assert [stmt.index for stmt in first.statements] == [0, 1]
    assert [stmt.index for stmt in second.statements] == [0, 1]

    assert first.statements[0].bulk_args == [[1]]
    assert first.statements[1].bulk_args == [[1, 2]]
    assert second.statements[0].bulk_args == [[3, 4]]
    assert second.statements[1].bulk_args == [[3]]

    client = RecordingClient()
    send_batch_plan(plan, client)

    # The first request succeeding does not complete the transaction.
    assert len(client.receipts) == 4
    assert client.values_for(1) == [
        (1, "int", 0),
        (1, "int", 0),
        (3, "int", 0),
        (3, "int", 0),
    ]


def test_plan_is_plain_data_and_sendable_flag():
    plan = plan_batch([(CLEAN_SQL, INT_PARAMS)], ROWS, slot_limit=2)
    assert isinstance(plan, BatchPlan)
    assert plan.sendable is True

    bad = plan_batch(
        [("SELECT %(a)s, %(b)s, %(c)s", INT_PARAMS)],
        [{"a": 1, "b": 2, "c": 3}],
        slot_limit=2,
    )
    assert bad.sendable is False
