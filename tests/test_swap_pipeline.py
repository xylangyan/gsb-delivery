# -*- coding: utf-8 -*-
"""End-to-end swap, three-state classification, archive and read-back."""

import csv
import json
import os

import pytest

from note_swap import process_batch, swap_file, readback_product, locate_cell
from note_swap.policy import (
    STATE_EXPLICIT_CLEARED,
    STATE_BLANK_UNTRANSCRIBED,
    STATE_PHYSICAL_MISSING,
    STATE_LEGACY_MARKER,
    STATE_LITERAL_QUOTED,
    STATE_LOCKED_LITERAL,
)
from conftest import CANONICAL_SOURCE, CANONICAL_EXPECTED_SWAPPED, CANONICAL_LOCKS


def load_jsonl(path):
    rows = []
    with open(path, "rb") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line.decode("utf-8")))
    return rows


def test_canonical_batch_delivers_exact_swapped_bytes(canonical_file, tmp_path):
    archive = str(tmp_path / "arch")
    report = process_batch(
        canonical_file["source"],
        archive,
        marker="?",
        lock_file=canonical_file["locks"],
        block_size=7,
    )
    assert report.status == "ready", report.blockers
    assert report.blocker_total == 0
    with open(os.path.join(archive, "swapped.csv"), "rb") as handle:
        assert handle.read() == CANONICAL_EXPECTED_SWAPPED

    with open(os.path.join(archive, "source.csv"), "rb") as handle:
        assert handle.read() == CANONICAL_SOURCE

    manifest = json.load(open(os.path.join(archive, "manifest.json"), encoding="utf-8"))
    assert manifest["status"] == "ready"
    assert manifest["tool"] == "note_swap"
    assert manifest["source"]["encoding"] == "utf-8"
    assert manifest["policy"]["selected_marker"] == "?"
    assert [occ["role"] for occ in manifest["header"]["note_occurrences"]] == ["device", "manual"]
    assert manifest["header"]["note_positions"] == [1, 3]
    assert manifest["readback"]["ok"] is True
    assert manifest["readback"]["note_cells_checked"] == 16


def test_three_source_states_are_recorded_with_identity_and_offsets(canonical_file, tmp_path):
    archive = str(tmp_path / "arch")
    report = process_batch(
        canonical_file["source"], archive, marker="?", lock_file=canonical_file["locks"], block_size=5
    )
    assert report.status == "ready"
    records = load_jsonl(os.path.join(archive, "records.jsonl"))
    data = {row["data_row"]: row for row in records if row.get("kind") == "data"}

    row2 = data[2]["notes"]
    assert row2["device"]["state"] == STATE_EXPLICIT_CLEARED
    assert row2["device"]["raw_hex"] == "2222"
    assert row2["device"]["quoted"] is True
    assert row2["device"]["output"]["output_column_index"] == 3
    assert row2["device"]["output"]["out_form"] == "quoted_empty_clear"

    row3 = data[3]["notes"]
    assert row3["manual"]["state"] == STATE_BLANK_UNTRANSCRIBED
    assert row3["manual"]["raw_hex"] == ""
    assert row3["manual"]["raw_start"] == row3["manual"]["raw_end"]
    assert row3["manual"]["output"]["output_column_index"] == 1

    row4 = data[4]["notes"]
    assert row4["manual"]["present"] is False
    assert row4["manual"]["state"] == STATE_PHYSICAL_MISSING
    assert row4["manual"]["out_token_hex"] == "3f"
    assert row4["device"]["output"]["output_column_index"] == 3

    row5 = data[5]["notes"]
    assert row5["manual"]["state"] == STATE_LEGACY_MARKER
    assert row5["manual"]["strict_marker"] is True

    row6 = data[6]["notes"]
    assert row6["device"]["state"] == STATE_LITERAL_QUOTED
    assert row6["device"]["quoted"] is True
    assert row6["device"]["strict_parsed"] == "?"

    row8 = data[8]["notes"]
    assert row8["manual"]["state"] == STATE_LOCKED_LITERAL
    assert row8["manual"]["lock"]["row"] == 8
    assert row8["manual"]["output"]["out_form"] == "locked_verbatim"


def test_plain_csv_readers_both_read_product(canonical_file, tmp_path):
    archive = str(tmp_path / "arch")
    process_batch(
        canonical_file["source"], archive, marker="?", lock_file=canonical_file["locks"]
    )
    product = os.path.join(archive, "swapped.csv")

    with open(product, newline="", encoding="utf-8") as handle:
        default_rows = list(csv.reader(handle))
    assert default_rows[0] == ["id", "note", "area", "note"]
    assert default_rows[1] == ["r1", "manualB", "zone1", "deviceA"]
    assert default_rows[7] == ["r7", "line1\nline2", "zone7", "dev7"]
    assert default_rows[8][1] == " ?"

    import unicodecsv

    with open(product, "rb") as handle:
        skip_rows = list(unicodecsv.reader(handle, encoding="utf-8", skipinitialspace=True))
    assert skip_rows[8][1] == "?"
    assert skip_rows[7][1] == "line1\nline2"


def test_readback_distinguishes_quoted_text_and_single_form_locked(canonical_file, tmp_path):
    archive = str(tmp_path / "arch")
    report = process_batch(
        canonical_file["source"], archive, marker="?", lock_file=canonical_file["locks"]
    )
    rb = report.readback
    forms = rb["form_counts"]
    assert forms["quoted_text"] == 2  # quoted "?" and the multiline text
    assert forms["locked_verbatim"] == 1
    assert forms["quoted_empty_clear"] == 1
    assert forms["bare_empty"] == 1
    assert forms["marker"] == 2
    locked = rb["locked_verbatim_cells"][0]
    assert locked["raw_hex"] == "203f"
    assert locked["parsed"] == " ?"
    quoted_forms = {(cell["data_row"], cell["raw_hex"]) for cell in rb["quoted_text_cells"]}
    assert (6, "223f22") in quoted_forms
    assert any(row == 7 and "0a" in raw for row, raw in quoted_forms)


def test_block_size_and_parallel_modes_produce_identical_product(canonical_file, tmp_path):
    products = {}
    for block_size in (1, 3, 64):
        archive = str(tmp_path / f"arch-b{block_size}")
        report = process_batch(
            canonical_file["source"], archive, marker="?",
            lock_file=canonical_file["locks"], block_size=block_size,
        )
        assert report.status == "ready", report.blockers
        products[f"serial-{block_size}"] = open(os.path.join(archive, "swapped.csv"), "rb").read()

    archive_par = str(tmp_path / "arch-par")
    report_par = process_batch(
        canonical_file["source"], archive_par, marker="?",
        lock_file=canonical_file["locks"], block_size=13, parallel_ports=True,
    )
    assert report_par.status == "ready", report_par.blockers
    products["parallel"] = open(os.path.join(archive_par, "swapped.csv"), "rb").read()

    assert len(set(products.values())) == 1
    assert products["serial-1"] == CANONICAL_EXPECTED_SWAPPED


def test_locate_cell_reopens_source_and_product(canonical_file, tmp_path):
    archive = str(tmp_path / "arch")
    process_batch(
        canonical_file["source"], archive, marker="?", lock_file=canonical_file["locks"]
    )
    located = locate_cell(archive, 4, "manual")
    assert located["source_cell"]["state"] == STATE_PHYSICAL_MISSING
    assert located["source_reopen"] is None
    assert located["product_reopen"]["exact_hex"] == "3f"

    located_device = locate_cell(archive, 2, "device")
    assert located_device["source_reopen"]["exact_hex"] == "2222"
    assert located_device["product_reopen"]["exact_hex"] == "2222"


def test_swap_file_atomic_and_matches_archive(canonical_file, tmp_path):
    destination = str(tmp_path / "repair" / "swapped.csv")
    report = swap_file(
        canonical_file["source"], destination, marker="?", lock_file=canonical_file["locks"]
    )
    assert report.status == "ready"
    assert open(destination, "rb").read() == CANONICAL_EXPECTED_SWAPPED
    assert not list((tmp_path / "repair").glob(".swap-tmp-*"))


def test_sidecar_locks_are_auto_discovered(canonical_file, tmp_path):
    sidecar = canonical_file["source"] + ".locks.json"
    with open(sidecar, "w", encoding="utf-8") as handle:
        json.dump({"locks": CANONICAL_LOCKS}, handle)
    archive = str(tmp_path / "arch-sidecar")
    report = process_batch(canonical_file["source"], archive, marker="?")
    assert report.status == "ready", report.blockers
    assert report.readback["locked_verbatim_total"] == 1
