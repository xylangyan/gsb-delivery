#!/usr/bin/env python

"""
Copyright 2016 Fedele Mantuano (https://twitter.com/fedelemantuano)

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

import json
import os
import shutil
import tracemalloc

import pytest

from mailparser import diagnosis

FIXTURES = os.path.join(os.path.dirname(__file__), "diagnosis")
ORIGINALS = os.path.join(FIXTURES, "originals")
CANDIDATES = os.path.join(FIXTURES, "candidates")
TABLES = [
    os.path.join(FIXTURES, "tables", name)
    for name in ("export_v1.csv", "export_v2.csv", "export_v3.csv")
]
MEMORY_BUDGET = 64 << 20


def run_diagnose(tables=TABLES, originals=None, candidates=None):
    return diagnosis.diagnose(
        tables,
        [ORIGINALS] if originals is None else originals,
        [CANDIDATES] if candidates is None else candidates,
    )


@pytest.fixture(scope="module")
def report():
    return run_diagnose()


def test_column_statuses_and_viable_readings(report):
    columns = report["columns"]
    assert columns["x-route"]["status"] == "resolved"
    assert columns["x-route"]["viable"] == ["value"]
    assert columns["x-route"]["evidence_rows"] == 7
    assert columns["x-single"]["status"] == "ambiguous"
    assert columns["x-single"]["viable"] == ["first_raw", "value"]
    assert columns["x-note"]["status"] == "resolved"
    assert columns["x-note"]["viable"] == ["raw_json"]
    assert columns["x-pair"]["status"] == "ambiguous"
    assert columns["x-pair"]["viable"] == ["raw_json", "value", "value_json"]
    assert columns["x-checksum"]["status"] == "conflicted"
    assert columns["x-checksum"]["viable"] == []
    # No surviving original covers a non-empty x_lucky cell: every
    # reading stays viable and none is picked for it.
    assert columns["x-lucky"]["status"] == "unevidenced"
    assert columns["x-lucky"]["viable"] == sorted(diagnosis.READINGS)
    assert columns["x-lucky"]["evidence_rows"] == 0


def test_counterexamples_carry_actual_values(report):
    eliminated = report["columns"]["x-route"]["eliminated"]
    assert eliminated["first_raw"] == [
        {
            "table": "export_v1",
            "message_id": "<m2@archive>",
            "stored": '["alpha", "beta"]',
            "computed": "alpha",
        }
    ]
    assert eliminated["value_json"] == [
        {
            "table": "export_v1",
            "message_id": "<m1@archive>",
            "stored": "gamma",
            "computed": '"gamma"',
        }
    ]
    assert eliminated["raw_json"] == [
        {
            "table": "export_v1",
            "message_id": "<m1@archive>",
            "stored": "gamma",
            "computed": '["gamma"]',
        }
    ]
    checksum = report["columns"]["x-checksum"]["eliminated"]
    assert checksum["value"] == [
        {
            "table": "export_v2",
            "message_id": "<m1@archive>",
            "stored": "abc123",
            "computed": "abc123EXTRA",
        }
    ]


def test_correctable_tables(report):
    tables = report["tables"]
    assert tables["export_v3"]["correctable"] is True
    assert tables["export_v3"]["columns"] == {"x_route": "resolved"}
    assert tables["export_v1"]["correctable"] is False
    assert tables["export_v1"]["columns"] == {
        "x_route": "resolved",
        "x_single": "ambiguous",
        "x_lucky": "unevidenced",
    }
    assert tables["export_v2"]["correctable"] is False
    assert tables["export_v2"]["columns"] == {
        "x_route": "resolved",
        "x_note": "resolved",
        "x_pair": "ambiguous",
        "x_checksum": "conflicted",
    }


def test_retrieval_selection_is_minimal_and_covering(report):
    retrieval = report["retrieval"]
    assert retrieval["needed"] == ["x-lucky", "x-pair", "x-single"]
    assert retrieval["uncovered"] == []
    assert retrieval["candidates_scanned"] == 4
    selected = retrieval["selected"]
    assert [item["message_id"] for item in selected] == [
        "<m5@archive>",
        "<m9@archive>",
    ]
    assert retrieval["most_valuable"] == selected[0]["path"]
    # Actual disagreeing values are reported per covered column.
    assert selected[0]["covers"]["x-single"] == {
        "first_raw": "five-a",
        "value": '["five-a", "five-b"]',
    }
    assert selected[0]["covers"]["x-pair"] == {
        "raw_json": '["solo5"]',
        "value": "solo5",
        "value_json": '"solo5"',
    }
    assert selected[1]["covers"]["x-lucky"] == {
        "first_raw": "fortune",
        "raw_json": '["fortune"]',
        "value": "fortune",
        "value_json": '"fortune"',
    }
    # m4 also discriminates x-single but is redundant; m7 has no
    # stored cell at all.  Neither is worth retrieving.
    by_id = {item["message_id"]: item["path"] for item in selected}
    assert "<m4@archive>" not in by_id
    assert "<m7@archive>" not in by_id
    discriminators = retrieval["discriminators"]
    assert len(discriminators["x-single"]) == 2
    assert discriminators["x-pair"] == [selected[0]["path"]]
    assert discriminators["x-lucky"] == [selected[1]["path"]]


def test_selection_ignores_post_hoc_cells(tmp_path):
    # Rewriting the not-yet-retrieved stored cells must not change the
    # selection: it is computed without post-hoc retrieval results.
    tables_dir = tmp_path / "tables"
    shutil.copytree(os.path.join(FIXTURES, "tables"), tables_dir)
    modified = tables_dir / "export_v2.csv"
    text = modified.read_text(encoding="utf-8")
    text = text.replace('"[""solo5""]"', "solo5")
    modified.write_text(text, encoding="utf-8")
    changed = run_diagnose(
        tables=[str(tables_dir / name) for name in os.listdir(tables_dir)]
    )
    baseline = run_diagnose()
    changed_sel = changed["retrieval"]["selected"]
    baseline_sel = baseline["retrieval"]["selected"]
    assert [i["message_id"] for i in changed_sel] == [
        i["message_id"] for i in baseline_sel
    ]


def test_retrieval_resolves_columns():
    originals = [ORIGINALS] + [
        os.path.join(CANDIDATES, name) for name in ("m5.eml", "m9.eml")
    ]
    report = run_diagnose(originals=originals, candidates=[])
    columns = report["columns"]
    assert columns["x-single"]["status"] == "resolved"
    assert columns["x-single"]["viable"] == ["first_raw"]
    assert columns["x-pair"]["status"] == "resolved"
    assert columns["x-pair"]["viable"] == ["raw_json"]
    # The stored "fortune" matches both single-occurrence readings;
    # the column narrows but stays ambiguous rather than being forced.
    assert columns["x-lucky"]["status"] == "ambiguous"
    assert columns["x-lucky"]["viable"] == ["first_raw", "value"]
    assert columns["x-checksum"]["status"] == "conflicted"


def test_read_header_block_stops_before_body(tmp_path):
    mail = tmp_path / "big.eml"
    body_size = 2 << 20
    with open(mail, "wb") as handle:
        handle.write(b"Message-ID: <big@archive>\r\nX-Route: eta\r\n\r\n")
        handle.write(b"A" * body_size)
    block = diagnosis.read_header_block(str(mail))
    assert block == b"Message-ID: <big@archive>\r\nX-Route: eta\r\n"
    assert len(block) < body_size
    capped = diagnosis.read_header_block(str(mail), cap=16)
    assert len(capped) <= 16


def test_large_attachment_candidates_stay_within_budget(tmp_path):
    candidates_dir = tmp_path / "candidates"
    candidates_dir.mkdir()
    count = 32
    attachment = b"QUJD" * (2 << 18)  # 2 MiB of base64-like payload
    for index in range(count):
        with open(candidates_dir / f"big{index}.eml", "wb") as handle:
            handle.write(
                f"Message-ID: <big{index}@archive>\r\n"
                f"X-Route: route{index}\r\n\r\n".encode("ascii")
            )
            handle.write(attachment)
    tracemalloc.start()
    try:
        report = run_diagnose(candidates=[str(candidates_dir)])
        # The same bounded path serves originals: no parser is retained.
        run_diagnose(originals=[str(candidates_dir)], candidates=[])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < MEMORY_BUDGET
    io_stats = report["io"]
    assert io_stats["mails_read"] == count + 3
    assert io_stats["bytes_total"] > count * (2 << 20)
    # Nothing close to a full re-open of every attachment happened.
    assert io_stats["bytes_read"] < 1 << 20
    assert report["retrieval"]["candidates_scanned"] == count


def test_report_is_json_serializable(report):
    assert json.loads(json.dumps(report))["columns"]


def test_load_table_json_variant(tmp_path):
    table = tmp_path / "export.json"
    table.write_text(
        json.dumps(
            [
                {"message_id": "<m1@archive>", "x_route": "gamma"},
                {"message_id": "<m2@archive>", "x_route": None},
            ]
        ),
        encoding="utf-8",
    )
    loaded = diagnosis.load_table(str(table))
    assert loaded["columns"] == ["message_id", "x_route"]
    assert loaded["rows"][1]["x_route"] == ""


def test_load_table_requires_id_column(tmp_path):
    table = tmp_path / "bad.csv"
    table.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="id column"):
        diagnosis.load_table(str(table))


def test_header_cap_validation():
    with pytest.raises(ValueError, match="header_cap"):
        diagnosis.diagnose(TABLES, [ORIGINALS], header_cap=1)


def test_cli(capsys):
    diagnosis.main(
        [
            "--table",
            TABLES[0],
            "--table",
            TABLES[1],
            "--table",
            TABLES[2],
            "--original",
            ORIGINALS,
            "--candidate",
            CANDIDATES,
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert report["columns"]["x-route"]["viable"] == ["value"]
    assert report["tables"]["export_v3"]["correctable"] is True
