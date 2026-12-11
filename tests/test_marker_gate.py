# -*- coding: utf-8 -*-
"""Marker selection, ambiguity gate, locks, review artifacts and CLI."""

import json
import os

import pytest

from note_swap import process_batch, swap_file, BatchUnderReview
from note_swap.cli import main as cli_main
from conftest import run_cli


AMBIG_SOURCE = (
    b"id,note,note\n"
    b"a,dev-a,?\n"
    b"b,dev-b, ?\n"
    b"c,dev-c,ordinary\n"
)

SPACE_MARKER_SOURCE = (
    b"id,note,note\n"
    b"s1,dev1, ?\n"
    b"s2,dev2,?\n"
    b"s3,dev3,plain\n"
)

ONE_NOTE_SOURCE = b"id,note,area\nr1,x,z\n"


def write(path, data):
    path.write_bytes(data)
    return str(path)


def test_unapproved_space_lookalike_blocks_whole_batch(tmp_path):
    source = write(tmp_path / "ambig.csv", AMBIG_SOURCE)
    archive = str(tmp_path / "arch")
    report = process_batch(source, archive, marker="?", block_size=3)

    assert report.status == "review"
    assert report.blocker_total == 1
    blocker = report.blockers[0]
    assert blocker["code"] == "marker_ambiguity"
    cell = blocker["cell"]
    assert cell["data_row"] == 2
    assert cell["role"] == "manual"
    assert cell["offset_start"] == 31
    assert cell["raw_hex"] == "203f"
    assert cell["strict_parsed"] == " ?"
    assert cell["lenient_parsed"] == "?"
    assert blocker["detail"]["skip_initial_space_observed"] is True

    assert not os.path.exists(os.path.join(archive, "swapped.csv"))
    assert os.path.exists(os.path.join(archive, "review.json"))
    assert os.path.exists(os.path.join(archive, "blockers.jsonl"))
    leftovers = [name for name in os.listdir(archive) if name.startswith(".swapped.tmp-")]
    assert leftovers == []

    review = json.load(open(os.path.join(archive, "review.json"), encoding="utf-8"))
    assert review["status"] == "review"
    assert review["blocker_total"] == 1


def test_review_via_swap_file_preserves_previous_complete_product(tmp_path):
    source = write(tmp_path / "ambig.csv", AMBIG_SOURCE)
    destination = tmp_path / "keep.csv"
    destination.write_bytes(b"id,note,note\nOLD,keep,readable\n")

    with pytest.raises(BatchUnderReview) as excinfo:
        swap_file(source, str(destination), marker="?")
    assert excinfo.value.report.status == "review"
    assert destination.read_bytes() == b"id,note,note\nOLD,keep,readable\n"
    assert list(tmp_path.glob(".swap-tmp-*")) == []


def test_marker_required_when_customer_chooses_none(tmp_path):
    source = write(tmp_path / "basic.csv", b"id,note,note\nr1,a,b\n")
    archive = str(tmp_path / "arch")
    report = process_batch(source, archive)
    assert report.status == "review"
    assert report.blockers[0]["code"] == "marker_not_selected"
    assert not os.path.exists(os.path.join(archive, "swapped.csv"))


def test_header_without_two_notes_is_named_and_held(tmp_path):
    source = write(tmp_path / "one.csv", ONE_NOTE_SOURCE)
    archive = str(tmp_path / "arch")
    report = process_batch(source, archive, marker="?")
    assert report.status == "review"
    blocker = report.blockers[0]
    assert blocker["code"] == "header_note_count_invalid"
    assert blocker["detail"]["header_note_positions"] == [1]
    assert blocker["detail"]["header_values"] == ["id", "note", "area"]
    assert not os.path.exists(os.path.join(archive, "swapped.csv"))


def test_space_marker_is_authorized_and_preserves_leading_space(tmp_path):
    source = write(tmp_path / "space.csv", SPACE_MARKER_SOURCE)
    archive = str(tmp_path / "arch")
    report = process_batch(source, archive, marker=" ?", block_size=4)
    assert report.status == "ready", report.blockers
    product = open(os.path.join(archive, "swapped.csv"), "rb").read()
    assert product == (
        b"id,note,note\n"
        b"s1, ?,dev1\n"
        b"s2,?,dev2\n"
        b"s3,plain,dev3\n"
    )
    rb = report.readback
    assert rb["ok"]
    assert rb["form_counts"].get("marker") == 1
    manifest = json.load(open(os.path.join(archive, "manifest.json"), encoding="utf-8"))
    assert manifest["policy"]["selected_marker"] == " ?"
    assert manifest["port_checks"]["space_normalization_confirmed"] is True


def test_quoted_marker_wording_stays_text_even_with_chosen_marker(tmp_path):
    source = write(
        tmp_path / "quoted.csv",
        b'id,note,note\nr1,"?"," ?"\n',
    )
    archive = str(tmp_path / "arch")
    report = process_batch(source, archive, marker="?")
    assert report.status == "ready", report.blockers
    product = open(os.path.join(archive, "swapped.csv"), "rb").read()
    assert product == b'id,note,note\nr1," ?","?"\n'
    forms = report.readback["form_counts"]
    assert forms["quoted_text"] == 2
    assert forms.get("marker") is None


def test_locked_space_wording_with_question_marker_delivers(tmp_path):
    source = write(tmp_path / "locked.csv", AMBIG_SOURCE)
    locks = tmp_path / "locks.json"
    locks.write_text(
        json.dumps({"locks": [{"row": 2, "role": "manual", "reason": "approved leading space"}]}),
        encoding="utf-8",
    )
    archive = str(tmp_path / "arch")
    report = process_batch(source, archive, marker="?", lock_file=str(locks))
    assert report.status == "ready", report.blockers
    product = open(os.path.join(archive, "swapped.csv"), "rb").read()
    assert b"b, ?,dev-b\n" in product
    assert report.readback["locked_verbatim_total"] == 1
    assert report.readback["form_counts"]["locked_verbatim"] == 1


def test_cli_process_review_exit_code_and_json(tmp_path, capsys):
    source = write(tmp_path / "ambig.csv", AMBIG_SOURCE)
    archive = tmp_path / "arch"
    exit_code = cli_main(["process", source, "--archive", str(archive), "--marker", "?"])
    assert exit_code == 3
    assert not (archive / "swapped.csv").exists()
    captured = capsys.readouterr()
    assert "待核" in captured.out
    assert "marker_ambiguity" in captured.out


def test_cli_process_ready_and_verify_and_locate(tmp_path):
    source = write(
        tmp_path / "ok.csv",
        b"id,note,note\nr1,dev,?\nr2,\"\",\"\"\n",
    )
    archive = tmp_path / "arch"
    assert cli_main(["process", str(source), "--archive", str(archive), "--marker", "?"]) == 0
    assert (archive / "swapped.csv").is_file()
    assert cli_main(["verify", str(archive), "--json"]) == 0
    assert cli_main(["locate", str(archive), "--row", "1", "--role", "manual"]) == 0
    assert cli_main(["block-check", str(source), "--sizes", "1,7,64"]) == 0


def test_cli_rejects_unknown_marker(tmp_path):
    source = write(tmp_path / "x.csv", b"id,note,note\nr1,a,b\n")
    with pytest.raises(SystemExit):
        cli_main(["process", str(source), "--marker", "N/A"])


def test_many_blocking_cells_are_all_named_but_kept_streaming(tmp_path):
    rows = [b"id,note,note\n"]
    for index in range(600):
        rows.append(f"r{index},dev{index}, ?\n".encode())
    source = write(tmp_path / "many.csv", b"".join(rows))
    archive = str(tmp_path / "arch")
    report = process_batch(source, archive, marker="?", block_size=17)
    assert report.status == "review"
    assert report.blocker_total == 600
    assert len(report.blockers) == 500
    blocker_lines = [
        line for line in open(os.path.join(archive, "blockers.jsonl"), "rb").read().splitlines() if line
    ]
    assert len(blocker_lines) == 600
    assert not os.path.exists(os.path.join(archive, "swapped.csv"))
    review = json.load(open(os.path.join(archive, "review.json"), encoding="utf-8"))
    assert review["blocker_total"] == 600
    assert len(review["blockers"]) == 500
