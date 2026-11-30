"""Tests for cell provenance mapping and stored-output reuse."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nbformat import validate
from nbformat.provenance import (
    LINEAGE_KEY,
    analyze_reuse,
    apply_reuse,
    canonical_source,
    normalize_with_lineage,
    provenance_identity,
    provenance_record,
    read_notebook,
)
from nbformat.v4.nbjson import writes

EXAMPLES = Path(__file__).parents[2] / "examples" / "provenance" / "notebooks"


def load(name: str):
    return read_notebook(EXAMPLES / name)


def code_cell(
    cell_id: str | None,
    source,
    *,
    provenance: dict | None = None,
    outputs=None,
    execution_count=1,
    cell_type="code",
):
    metadata = {} if provenance is None else {"provenance": provenance}
    cell = {
        "cell_type": cell_type,
        "metadata": metadata,
        "source": source,
    }
    if cell_id is not None:
        cell["id"] = cell_id
    if cell_type == "code":
        cell["outputs"] = outputs if outputs is not None else []
        cell["execution_count"] = execution_count
    return cell


def notebook(cells, *, minor=5, extra_metadata=None):
    metadata = {"language_info": {"name": "python", "version": "3.12.13"}}
    if extra_metadata:
        metadata.update(extra_metadata)
    return {
        "cells": cells,
        "metadata": metadata,
        "nbformat": 4,
        "nbformat_minor": minor,
    }


def result(text, count=1):
    return {
        "output_type": "execute_result",
        "execution_count": count,
        "data": {"text/plain": [text]},
        "metadata": {},
    }


def stream(text):
    return {"output_type": "stream", "name": "stdout", "text": [text]}


def mapping_for(report, old_index):
    for mapping in report.mappings:
        if mapping.old is not None and mapping.old.index == old_index:
            return mapping
    raise AssertionError(f"no mapping for old index {old_index}")


def test_monthly_example_moves_outputs_with_identity():
    report = analyze_reuse(
        load("old_month.ipynb"),
        load("new_month.ipynb"),
        old_path="old_month.ipynb",
        new_path="new_month.ipynb",
    )

    x = mapping_for(report, 1)
    y = mapping_for(report, 2)

    assert x.status == "recompute"
    assert x.basis == "provenance"
    assert x.new is not None and x.new.index == 2
    assert x.new.cell_id == "cell-x"
    assert [output.action for output in x.outputs] == ["recompute", "recompute"]
    assert "provenance_record_changed" in x.reasons

    assert y.status == "retained"
    assert y.new is not None and y.new.index == 1
    assert [output.action for output in y.outputs] == ["retain"]

    summary = report.summary()
    assert summary["outputs_retained"] == 1
    assert summary["outputs_recompute"] == 2


def test_monthly_example_carries_only_retained_outputs():
    old = load("old_month.ipynb")
    new = load("new_month.ipynb")
    report = analyze_reuse(old, new)
    reused = apply_reuse(report, old, new)

    assert reused.cells[1]["id"] == "cell-y"
    assert reused.cells[1]["outputs"] == old.cells[2]["outputs"]
    assert reused.cells[1]["execution_count"] == old.cells[2]["execution_count"]

    assert reused.cells[2]["id"] == "cell-x"
    assert reused.cells[2]["outputs"] == []


def test_ambiguous_content_never_claims_stored_outputs():
    report = analyze_reuse(load("ambiguous_old.ipynb"), load("ambiguous_new.ipynb"))

    old_mappings = [m for m in report.mappings if m.old is not None]
    assert len(old_mappings) == 2
    for mapping in old_mappings:
        assert mapping.status == "rejected"
        assert mapping.new is None
        assert mapping.basis is None
        assert "ambiguous_identical_content" in mapping.reasons
        assert "old_cell_id_duplicate" in mapping.reasons
        assert "no_provenance_evidence" in mapping.reasons
        assert [output.action for output in mapping.outputs] == ["reject"]

    assert report.summary()["outputs_retained"] == 0
    assert report.summary()["outputs_rejected"] == 2
    assert report.content_groups[0]["status"] == "ambiguous"


def test_single_content_match_without_identity_is_still_rejected():
    old = notebook([code_cell(None, "value = 1\n", outputs=[result("1")])])
    new = notebook([code_cell("fresh", "value = 1\n")])

    report = analyze_reuse(old, new)
    mapping = mapping_for(report, 0)

    assert mapping.status == "rejected"
    assert mapping.new is None
    assert "content_match_without_identity" in mapping.reasons
    assert mapping.outputs[0].action == "reject"


def test_unique_cell_id_is_enough_when_provenance_is_absent():
    old = notebook([code_cell("stable", "value = 1\n", outputs=[result("1")])])
    new = notebook([code_cell("stable", "value = 1\n")])

    report = analyze_reuse(old, new)
    mapping = mapping_for(report, 0)

    assert mapping.status == "retained"
    assert mapping.basis == "cell_id"
    assert "provenance_absent" in mapping.reasons
    assert mapping.outputs[0].action == "retain"


def test_duplicate_old_ids_do_not_match_unique_new_ids_by_id():
    old = notebook(
        [
            code_cell("shared", "value = 1\n", provenance={"source_id": "X"}, outputs=[result("1")]),
            code_cell("shared", "value = 2\n", provenance={"source_id": "Y"}, outputs=[result("2")]),
        ]
    )
    new = notebook(
        [
            code_cell("shared", "value = 2\n", provenance={"source_id": "Y"}),
            code_cell("other", "value = 1\n", provenance={"source_id": "X"}),
        ]
    )

    report = analyze_reuse(old, new)
    x = mapping_for(report, 0)
    y = mapping_for(report, 1)

    assert x.basis == "provenance"
    assert x.new is not None and x.new.index == 1
    assert x.status == "retained"
    assert y.basis == "provenance"
    assert y.new is not None and y.new.index == 0
    assert y.status == "retained"


def test_duplicate_old_id_cannot_claim_a_unique_new_id_without_provenance():
    old = notebook(
        [
            code_cell("shared", "value = 1\n", provenance={"source_id": "X"}, outputs=[result("1")]),
            code_cell("shared", "value = 2\n", provenance={"source_id": "Y"}, outputs=[result("2")]),
        ]
    )
    new = notebook([code_cell("shared", "value = 1\n")])

    report = analyze_reuse(old, new)
    x = mapping_for(report, 0)

    assert x.basis is None
    assert x.new is None
    assert x.status == "rejected"
    assert "content_match_without_identity" in x.reasons
    assert x.outputs[0].action == "reject"


def test_normalize_with_lineage_keeps_duplicate_and_missing_ids():
    old = notebook(
        [
            code_cell("dup", "a = 1\n"),
            code_cell("dup", "b = 2\n"),
            code_cell(None, "c = 3\n"),
        ]
    )

    result_norm = normalize_with_lineage(old)

    assert result_norm.changes == 2
    assert [item.origin_id for item in result_norm.lineage] == ["dup", "dup", None]
    assert [item.origin_id_unique for item in result_norm.lineage] == [False, False, False]
    assert [item.id_repaired for item in result_norm.lineage] == [False, True, True]
    assert len({cell["id"] for cell in result_norm.notebook.cells}) == 3

    annotated = result_norm.notebook.cells[1]["metadata"][LINEAGE_KEY]
    assert annotated["origin_id"] == "dup"
    assert annotated["origin_id_unique"] is False
    assert annotated["id_repaired"] is True

    assert result_norm.duplicate_groups[0].cell_id == "dup"
    assert result_norm.duplicate_groups[0].indices == [0, 1]
    assert result_norm.warnings


def test_normalization_does_not_mutate_input():
    old = notebook([code_cell("dup", "a = 1\n"), code_cell("dup", "b = 2\n")])

    normalize_with_lineage(old)

    assert [cell["id"] for cell in old["cells"]] == ["dup", "dup"]
    assert LINEAGE_KEY not in old["cells"][0]["metadata"]


def test_markdown_reflow_does_not_invalidate_code_outputs():
    old = notebook(
        [
            code_cell("intro", ["# Report\n", "\n", "Text A.\n"], cell_type="markdown"),
            code_cell(
                "data",
                "summary = 1\n",
                provenance={"source_id": "X", "revision": "1"},
                outputs=[result("1")],
            ),
        ]
    )
    new = notebook(
        [
            code_cell("intro", "# Report\n\nText B.\n", cell_type="markdown"),
            code_cell(
                "data",
                "summary = 1\n",
                provenance={"source_id": "X", "revision": "1"},
            ),
        ]
    )

    report = analyze_reuse(old, new)
    intro = mapping_for(report, 0)
    data = mapping_for(report, 1)

    assert intro.status == "no_outputs"
    assert "non_code_source_changed" in intro.reasons
    assert intro.outputs == []
    assert data.status == "retained"
    assert data.outputs[0].action == "retain"


def test_markdown_line_splitting_is_not_a_semantic_change():
    old = notebook(
        [
            code_cell(
                "intro",
                ["# Report\n", "\n", "Text.\n"],
                cell_type="markdown",
            )
        ]
    )
    new = notebook([code_cell("intro", "# Report\n\nText.\n", cell_type="markdown")])

    report = analyze_reuse(old, new)
    intro = mapping_for(report, 0)

    assert intro.status == "no_outputs"
    assert "non_code_source_changed" not in intro.reasons


def test_spec_minor_upgrade_and_bookkeeping_metadata_are_benign():
    old = notebook(
        [
            code_cell(
                "data",
                "summary = 1\n",
                provenance={"source_id": "X", "revision": "1"},
                outputs=[result("1")],
            )
        ],
        minor=4,
    )
    new = notebook(
        [
            code_cell(
                "data",
                "summary = 1\n",
                provenance={"source_id": "X", "revision": "1"},
            )
        ],
        minor=5,
        extra_metadata={"nbformat_lineage": {"origin_id": "data"}},
    )

    report = analyze_reuse(old, new)
    mapping = mapping_for(report, 0)

    assert mapping.status == "retained"
    assert mapping.outputs[0].action == "retain"
    assert "provenance_unchanged" in mapping.reasons
    assert report.new_normalization is not None


def test_output_source_change_does_not_affect_unrelated_cells():
    old = notebook(
        [
            code_cell(
                "x",
                "read('X')\n",
                provenance={"source_id": "X", "revision": "09"},
                outputs=[stream("X\n"), result("10")],
            ),
            code_cell(
                "y",
                "read('Y')\n",
                provenance={"source_id": "Y", "revision": "09"},
                outputs=[result("20")],
            ),
        ]
    )
    new = notebook(
        [
            code_cell("y", "read('Y')\n", provenance={"source_id": "Y", "revision": "09"}),
            code_cell("x", "read('X')\n", provenance={"source_id": "X", "revision": "10"}),
        ]
    )

    report = analyze_reuse(old, new)
    assert mapping_for(report, 0).status == "recompute"
    assert mapping_for(report, 1).status == "retained"
    assert [out.action for out in mapping_for(report, 0).outputs] == ["recompute", "recompute"]
    assert [out.action for out in mapping_for(report, 1).outputs] == ["retain"]


def test_report_serializes_with_reasons_and_output_decisions():
    report = analyze_reuse(
        load("old_month.ipynb"), load("new_month.ipynb"), old_path="old", new_path="new"
    )

    payload = json.loads(report.to_json())
    assert payload["schema_version"] == 1
    assert payload["summary"]["outputs_retained"] == 1
    assert payload["summary"]["outputs_recompute"] == 2
    for item in payload["mappings"]:
        assert item["reasons"]
        assert item["explanation"]
        for output in item["outputs"]:
            assert output["explanation"]

    markdown = report.to_markdown()
    assert "# Cell reuse report" in markdown
    assert "| Old index | Old id | New index | New id |" in markdown
    assert "stored output must be recomputed" in markdown


def test_provenance_locations_and_identity_precedence():
    assert provenance_record({"metadata": {"provenance": {"source_id": "X"}}}) == {
        "source_id": "X"
    }
    assert provenance_record({"metadata": {"nbformat_provenance": {"source_id": "X"}}}) == {
        "source_id": "X"
    }
    assert provenance_record({"metadata": {"jupyter": {"provenance": {"source_id": "X"}}}}) == {
        "source_id": "X"
    }
    assert provenance_record({"metadata": {}}) == {}

    assert provenance_identity({"dataset_id": "D", "source": "ignored"}) == "dataset_id:D"
    assert provenance_identity({"source": "X", "revision": "1"}) == "source:X"
    assert provenance_identity({"revision": "1"}) is None


def test_canonical_source_normalizes_only_line_endings_and_trailing_space():
    assert canonical_source("a = 1  \r\nb = 2") == "a = 1\nb = 2"
    assert canonical_source(["a = 1\n", "b = 2\n"]) == "a = 1\nb = 2"
    assert canonical_source("if x:\n    y = 1") != canonical_source("if x:\ny = 1")


def test_read_notebook_preserves_duplicate_ids(tmp_path):
    payload = notebook([code_cell("dup", "a = 1\n"), code_cell("dup", "b = 2\n")])
    path = tmp_path / "duplicate.ipynb"
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = read_notebook(path)
    assert [cell["id"] for cell in loaded["cells"]] == ["dup", "dup"]

    with pytest.raises(Exception):  # noqa: B017, PT011 - validation must reject this as-is
        validate(loaded)


def test_apply_reuse_can_clear_non_retained_outputs():
    old = notebook(
        [
            code_cell(
                "x",
                "read('X')\n",
                provenance={"source_id": "X", "revision": "09"},
                outputs=[result("1")],
            ),
            code_cell(
                "y",
                "read('Y')\n",
                provenance={"source_id": "Y", "revision": "09"},
                outputs=[result("2")],
            ),
        ]
    )
    new = notebook(
        [
            code_cell("x", "read('X')\n", provenance={"source_id": "X", "revision": "10"}),
            code_cell("y", "read('Y')\n", provenance={"source_id": "Y", "revision": "09"}),
        ]
    )
    new["cells"][0]["outputs"] = [result("stale placeholder")]
    new["cells"][1]["outputs"] = [result("stale placeholder")]

    report = analyze_reuse(old, new)
    reused = apply_reuse(report, old, new, clear_non_reused=True)

    assert reused.cells[0]["outputs"] == []
    assert reused.cells[1]["outputs"] == old["cells"][1]["outputs"]


def test_notebook_written_output_round_trips_without_reuse(tmp_path):
    old = load("old_month.ipynb")
    new = load("new_month.ipynb")
    report = analyze_reuse(old, new)
    reused = apply_reuse(report, old, new)

    path = tmp_path / "reused.ipynb"
    path.write_text(writes(reused), encoding="utf-8")
    reloaded = read_notebook(path)

    assert reloaded.cells[1]["outputs"][0]["data"]["text/plain"] == "257"


def test_cli_writes_json_markdown_and_reused_notebook(tmp_path):
    from nbformat.provenance import main

    json_path = tmp_path / "report.json"
    markdown_path = tmp_path / "report.md"
    reused_path = tmp_path / "reused.ipynb"

    exit_code = main(
        [
            str(EXAMPLES / "old_month.ipynb"),
            str(EXAMPLES / "new_month.ipynb"),
            "--json",
            str(json_path),
            "--markdown",
            str(markdown_path),
            "--write-reused",
            str(reused_path),
        ]
    )

    assert exit_code == 0
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["summary"]["outputs_retained"] == 1
    assert "Cell reuse report" in markdown_path.read_text(encoding="utf-8")

    reused = read_notebook(reused_path)
    assert [cell["id"] for cell in reused.cells] == ["notes", "cell-y", "cell-x", "intro"]
    assert reused.cells[1]["outputs"][0]["data"]["text/plain"] == "257"
    assert reused.cells[2]["outputs"] == []


def test_new_cell_metadata_does_not_change_decisions():
    old = notebook(
        [
            code_cell(
                "data",
                "summary = 1\n",
                provenance={"source_id": "X", "revision": "1"},
                outputs=[result("1")],
            )
        ]
    )
    new = notebook(
        [
            code_cell(
                "data",
                "summary = 1\n",
                provenance={"source_id": "X", "revision": "1"},
            )
        ]
    )
    new["cells"][0]["metadata"]["execution"] = {
        "iopub.status.busy": "2026-10-01T00:00:00Z"
    }
    new["cells"][0]["metadata"]["tags"] = ["report"]

    report = analyze_reuse(old, new)
    mapping = mapping_for(report, 0)

    assert mapping.status == "retained"
    assert mapping.provenance_changes == []
    assert mapping.outputs[0].action == "retain"
