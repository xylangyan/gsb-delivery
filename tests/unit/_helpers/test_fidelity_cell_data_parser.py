# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import pytest

import google.cloud.bigquery.schema


def create_field(mode="NULLABLE", type_="IGNORED", name="test_field", **kwargs):
    return google.cloud.bigquery.schema.SchemaField(name, type_, mode=mode, **kwargs)


@pytest.fixture
def mut():
    from google.cloud.bigquery import _helpers

    return _helpers


@pytest.fixture
def object_under_test(mut):
    return mut.FIDELITY_CELL_DATA_PARSER


def test_json_to_py_preserves_exact_text(object_under_test, mut):
    coerced = object_under_test.json_to_py(
        ' { "key" :  "value" } ', create_field(type_="JSON")
    )
    assert isinstance(coerced, mut.JsonText)
    assert coerced == ' { "key" :  "value" } '


def test_json_to_py_w_sql_null(object_under_test):
    coerced = object_under_test.json_to_py(None, create_field("NULLABLE", "JSON"))
    assert coerced is None


def test_json_to_py_w_json_null_is_not_sql_null(object_under_test, mut):
    coerced = object_under_test.json_to_py("null", create_field("NULLABLE", "JSON"))
    assert isinstance(coerced, mut.JsonText)
    assert coerced == "null"


def test_json_to_py_w_json_string_null(object_under_test, mut):
    coerced = object_under_test.json_to_py('"null"', create_field("NULLABLE", "JSON"))
    assert isinstance(coerced, mut.JsonText)
    assert coerced == '"null"'


def test_to_py_w_repeated_json(object_under_test, mut):
    field = create_field("REPEATED", "JSON")
    resource = [{"v": "null"}, {"v": '[1,  "2"]'}]
    coerced = object_under_test.to_py(resource, field)
    assert coerced == ["null", '[1,  "2"]']
    assert isinstance(coerced[0], mut.JsonText)
    assert isinstance(coerced[1], mut.JsonText)


def test_record_to_py_preserves_json_text(object_under_test, mut):
    subfield = create_field(type_="JSON", name="json")
    field = create_field(fields=[subfield])
    value = {"f": [{"v": '{"key":  "value"}'}]}
    coerced = object_under_test.record_to_py(value, field)
    assert isinstance(coerced["json"], mut.JsonText)
    assert coerced == {"json": '{"key":  "value"}'}


def test_record_to_py_w_nullable_record_null(object_under_test):
    subfield = create_field(type_="JSON", name="json")
    field = create_field("NULLABLE", "RECORD", fields=[subfield])
    coerced = object_under_test.record_to_py(None, field)
    assert coerced is None


def test_to_py_w_repeated_record_preserves_json_text(object_under_test, mut):
    item_no = create_field("REQUIRED", "INTEGER", name="item_no")
    evidence = create_field("NULLABLE", "JSON", name="evidence")
    field = create_field("REPEATED", "RECORD", fields=[item_no, evidence])
    resource = [
        {"v": {"f": [{"v": "1"}, {"v": "null"}]}},
        {"v": {"f": [{"v": "2"}, {"v": None}]}},
        {"v": {"f": [{"v": "3"}, {"v": ' { "n" : null } '}]}},
    ]
    coerced = object_under_test.to_py(resource, field)
    assert coerced[0] == {"item_no": 1, "evidence": "null"}
    assert isinstance(coerced[0]["evidence"], mut.JsonText)
    assert coerced[1] == {"item_no": 2, "evidence": None}
    assert coerced[2] == {"item_no": 3, "evidence": ' { "n" : null } '}
    assert isinstance(coerced[2]["evidence"], mut.JsonText)


def test_non_json_values_still_native(object_under_test):
    coerced = object_under_test.to_py("42", create_field("NULLABLE", "INTEGER"))
    assert coerced == 42
    assert type(coerced) is int
