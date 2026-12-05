"""
Tests for the versioned iXBRL continuation archive console (``xbrl.archive``).

The canonical F/G/A/B/K/M scenario from the task brief is exercised together
with byte-accurate source locators, signed-version immutability, atomic
connection corrections, re-occupation/cycle/missing-edge diagnostics and the
parse-once / cached-index performance contract.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from xbrl.archive import (
    Archive,
    ContinuationCycleError,
    ContinuationOccupiedError,
    MissingOriginalError,
    WindowRangeError,
    demo_self_check,
    main,
    write_canonical_fixtures,
    canonical_manifest_v1,
    canonical_manifest_v2,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "tests" / "data" / "archive_continuation"


def write_file(directory: Path, name: str, content: str) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


def canonical_archive(tmp_path: Path) -> tuple[Archive, Path]:
    paths = write_canonical_fixtures(tmp_path / "canonical")
    archive = Archive()
    archive.register_manifest(canonical_manifest_v1(paths))
    return archive, paths["entry"].parent


# ---------------------------------------------------------------------------
# Canonical scenario from the brief
# ---------------------------------------------------------------------------


def test_committed_manifest_files_drive_exact_scenario() -> None:
    archive = Archive()
    archive.register_manifest(DATA_DIR / "manifest-v1.json")
    archive.register_manifest(DATA_DIR / "manifest-v2-swap.json")

    assert archive.length("v1-old", "F") == 8
    assert archive.text("v1-old", "F") == "甲乙丙丁戊己庚辛"

    old_window = archive.window("v1-old", "F", 4, 7)
    assert old_window.text == "戊己庚"
    assert [piece.text for piece in old_window.pieces] == ["戊", "己庚"]
    entry_raw = (DATA_DIR / "entry.xml").read_bytes()
    exclude_end = entry_raw.index(b"</ix:exclude>") + len(b"</ix:exclude>")
    wu_offset = entry_raw.index("戊".encode("utf-8"), exclude_end)
    wu_piece = old_window.pieces[0]
    assert (wu_piece.byte_start, wu_piece.byte_end) == (wu_offset, wu_offset + 3)
    assert entry_raw[wu_piece.byte_start : wu_piece.byte_end].decode("utf-8") == "戊"

    k_raw = (DATA_DIR / "K.xml").read_bytes()
    k_piece = old_window.pieces[1]
    assert Path(k_piece.source.path).name == "K.xml"
    assert k_piece.source.sha256 == hashlib.sha256(k_raw).hexdigest()
    assert k_raw[k_piece.byte_start : k_piece.byte_end] == "己庚".encode("utf-8")
    assert (k_piece.start, k_piece.end) == (5, 7)

    new_window = archive.window("v2-swap", "F", 4, 7)
    assert new_window.text == "戊己庚"
    assert archive.length("v2-swap", "F") == 8
    assert archive.text("v2-swap", "F") == "甲乙丙丁戊己庚辛"
    assert Path(new_window.pieces[1].source.path).name == "M.xml"

    old_again = archive.window("v1-old", "F", 4, 7)
    assert Path(old_again.pieces[1].source.path).name == "K.xml"


def test_canonical_demo_self_check_all_pass(tmp_path: Path) -> None:
    checks = demo_self_check(tmp_path / "demo-root")
    assert checks, "demo self-check produced no checks"
    failures = [check for check in checks if not check.ok]
    assert failures == [], "\n".join(f"{check.label}: {check.detail}" for check in failures)


def test_fact_opening_counts_only_visible_codepoints(tmp_path: Path) -> None:
    entry = write_file(
        tmp_path,
        "entry.xml",
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<root xmlns:ix="u">'
        '<ix:nonNumeric name="F">'
        "甲<em><b>乙</b>丙</em>丁<ix:exclude>隐</ix:exclude>戊"
        "</ix:nonNumeric>"
        "</root>",
    )
    archive = Archive()
    archive.register_version("v", {"entry": entry}, [], base_dir=tmp_path)
    assert archive.length("v", "F") == 5
    assert archive.text("v", "F") == "甲乙丙丁戊"
    window = archive.window("v", "F", 0, 5)
    assert window.text == "甲乙丙丁戊"
    assert [piece.text for piece in window.pieces] == ["甲", "乙", "丙", "丁", "戊"]
    assert all("隐" not in piece.text for piece in window.pieces)
    assert [piece.start for piece in window.pieces] == [0, 1, 2, 3, 4]


def test_window_half_open_boundaries_and_range_error(tmp_path: Path) -> None:
    archive, _ = canonical_archive(tmp_path)
    assert archive.window("v1-old", "F", 4, 5).text == "戊"
    assert archive.window("v1-old", "F", 5, 8).text == "己庚辛"
    assert archive.window("v1-old", "F", 0, 0).text == ""
    assert archive.window("v1-old", "F", 5, 5).text == ""
    assert archive.window("v1-old", "F", 8, 8).text == ""
    boundary = archive.window("v1-old", "F", 5, 6)
    assert boundary.text == "己" and boundary.pieces[0].node_id == "K"
    with pytest.raises(WindowRangeError):
        archive.window("v1-old", "F", 0, 9)
    with pytest.raises(WindowRangeError):
        archive.window("v1-old", "F", -1, 3)


def test_fact_view_slicing_api(tmp_path: Path) -> None:
    archive, _ = canonical_archive(tmp_path)
    fact = archive.fact_view("v1-old", "F")
    assert len(fact) == 8
    assert fact.text == "甲乙丙丁戊己庚辛"
    assert fact[4:7].text == "戊己庚"
    assert fact[5:].pieces[-1].source.source_id == "K"
    assert str(fact) == "甲乙丙丁戊己庚辛"
    with pytest.raises(TypeError):
        fact[0]  # type: ignore[index]


# ---------------------------------------------------------------------------
# Version switching and atomic corrections
# ---------------------------------------------------------------------------


def test_full_swap_manifest_keeps_old_version_on_k(tmp_path: Path) -> None:
    paths = write_canonical_fixtures(tmp_path / "case")
    archive = Archive()
    archive.register_manifest(canonical_manifest_v1(paths))
    archive.register_manifest(canonical_manifest_v2(paths))

    old_piece = archive.window("v1-old", "F", 5, 7).pieces[0]
    new_piece = archive.window("v2-swap", "F", 5, 7).pieces[0]
    assert Path(old_piece.source.path).name == "K.xml"
    assert Path(new_piece.source.path).name == "M.xml"
    assert old_piece.source.sha256 != new_piece.source.sha256


def test_correction_group_applies_both_lines_together(tmp_path: Path) -> None:
    archive, _ = canonical_archive(tmp_path)
    version = archive.issue_correction(
        "v1-old", [{"from": "A", "to": "M"}, {"from": "B", "to": "K"}], new_version="v-corrected"
    )
    assert version.id == "v-corrected"
    assert archive.length("v-corrected", "F") == 8
    window = archive.window("v-corrected", "F", 4, 7)
    assert window.text == "戊己庚"
    assert Path(window.pieces[-1].source.path).name == "M.xml"
    assert Path(archive.window("v1-old", "F", 4, 7).pieces[-1].source.path).name == "K.xml"
    assert set(archive.version_ids()) == {"v1-old", "v-corrected"}


def test_partial_correction_slip_causes_reoccupation_and_old_version_lives(tmp_path: Path) -> None:
    archive, _ = canonical_archive(tmp_path)
    with pytest.raises(ContinuationOccupiedError) as exc_info:
        archive.issue_correction("v1-old", [{"from": "A", "to": "M"}], new_version="v-partial")
    error = exc_info.value
    assert error.continuation_id == "M"
    assert error.version_id == "v-partial"
    assert "A → M" in str(error) and "B → M" in str(error)
    assert {ref.owner for ref in error.occupants} == {"A", "B"}
    assert "v-partial" not in archive.version_ids()

    old_window = archive.window("v1-old", "F", 4, 7)
    assert old_window.text == "戊己庚"
    assert Path(old_window.pieces[-1].source.path).name == "K.xml"

    report = archive.validate("v1-old")
    assert {item.fact for item in report} == {"F", "G"}


def test_partial_manifest_as_standalone_version_reports_owed_edge(tmp_path: Path) -> None:
    paths = write_canonical_fixtures(tmp_path / "case")
    archive = Archive()
    archive.register_manifest(canonical_manifest_v1(paths))
    # A complete-looking new slip that only carries the A correction and no B edge.
    partial_standalone = {
        "version": "v-half",
        "sources": {"entry": str(paths["entry"]), "K": str(paths["K"]), "M": str(paths["M"])},
        "connections": [{"from": "A", "to": "M"}],
    }
    archive.register_manifest(partial_standalone)
    f_window = archive.window("v-half", "F", 4, 7)
    assert f_window.text == "戊己庚"
    assert Path(f_window.pieces[-1].source.path).name == "M.xml"
    with pytest.raises(MissingOriginalError) as exc_info:
        archive.window("v-half", "G", 0, 10)
    assert exc_info.value.edge == ("B", None)
    assert exc_info.value.target == "B"
    assert Path(archive.window("v1-old", "G", 1, 4).pieces[-1].source.path).name == "M.xml"


def test_duplicate_version_id_is_rejected(tmp_path: Path) -> None:
    archive, _ = canonical_archive(tmp_path)
    with pytest.raises(Exception):
        archive.register_manifest(canonical_manifest_v1(tmp_path / "canonical"))


# ---------------------------------------------------------------------------
# Fault diagnosis: cycles, missing authorized originals, cross-version ids
# ---------------------------------------------------------------------------


def test_cycle_error_names_closing_edge(tmp_path: Path) -> None:
    entry = write_file(
        tmp_path,
        "cycle.xml",
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<root>"
        '<ix:nonNumeric name="FC" continuedAt="H">环首</ix:nonNumeric>'
        '<ix:continuation id="H"></ix:continuation>'
        '<ix:continuation id="C1"></ix:continuation>'
        '<ix:continuation id="C2"></ix:continuation>'
        "</root>",
    )
    archive = Archive()
    archive.register_version(
        "v-cycle", {"entry": entry}, [{"from": "H", "to": "C1"}, {"from": "C1", "to": "C2"}, {"from": "C2", "to": "C1"}]
    )
    with pytest.raises(ContinuationCycleError) as exc_info:
        archive.window("v-cycle", "FC", 0, 10)
    error = exc_info.value
    assert error.cycle == ["C1", "C2", "C1"]
    assert error.closing_edge == ("C2", "C1")
    assert error.edge == ("C2", "C1")
    with pytest.raises(ContinuationCycleError):
        archive.validate("v-cycle")


def test_missing_original_error_names_owed_edge_and_authorized_sources(tmp_path: Path) -> None:
    entry = write_file(
        tmp_path,
        "missing.xml",
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<root>"
        '<ix:nonNumeric name="FM" continuedAt="A">缺边</ix:nonNumeric>'
        '<ix:continuation id="A"></ix:continuation>'
        "</root>",
    )
    archive = Archive()
    archive.register_version("v-missing", {"entry": entry}, [{"from": "A", "to": "GHOST"}])
    with pytest.raises(MissingOriginalError) as exc_info:
        archive.window("v-missing", "FM", 0, 10)
    error = exc_info.value
    assert error.edge == ("A", "GHOST")
    assert error.target == "GHOST"
    assert "entry" in error.authorized_sources
    assert "A → GHOST" in str(error)


def test_cross_version_same_id_stays_version_scoped(tmp_path: Path) -> None:
    entry = write_file(
        tmp_path,
        "entry.xml",
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<root>"
        '<ix:nonNumeric name="FX" continuedAt="X">头</ix:nonNumeric>'
        "</root>",
    )
    file_a = write_file(tmp_path, "a.xml", '<?xml version="1.0"?><r>甲片内容</r>')
    file_b = write_file(tmp_path, "b.xml", '<?xml version="1.0"?><r>乙片内容</r>')
    archive = Archive()
    archive.register_version("v-a", {"entry": entry, "X": file_a}, [])
    archive.register_version("v-b", {"entry": entry, "X": file_b}, [])

    assert archive.text("v-a", "FX") == "头甲片内容"
    assert archive.text("v-b", "FX") == "头乙片内容"
    piece_a = archive.window("v-a", "FX", 1, 3).pieces[0]
    piece_b = archive.window("v-b", "FX", 1, 3).pieces[0]
    assert Path(piece_a.source.path).name == "a.xml"
    assert Path(piece_b.source.path).name == "b.xml"
    assert archive.library.get(file_a) is not archive.library.get(file_b)

    bad_entry = write_file(
        tmp_path,
        "bad-entry.xml",
        '<?xml version="1.0"?><root><ix:nonNumeric name="FB" continuedAt="A">坏</ix:nonNumeric></root>',
    )
    archive.register_version("v-bad", {"entry": bad_entry}, [])
    with pytest.raises(MissingOriginalError) as exc_info:
        archive.window("v-bad", "FB", 0, 5)
    assert exc_info.value.edge == ("FB", "A")
    assert "v1-old" not in exc_info.value.other_versions
    assert archive.versions_defining_id("X") == ["v-a", "v-b"]


# ---------------------------------------------------------------------------
# Character accounting and byte ranges with XML escapes
# ---------------------------------------------------------------------------


def test_xml_escapes_map_to_real_byte_ranges(tmp_path: Path) -> None:
    raw_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<root>"
        '<ix:nonNumeric name="E">'
        "a&amp;b&#x4e9a;c&lt;d"
        "</ix:nonNumeric>"
        "</root>"
    ).encode("utf-8")
    entry = tmp_path / "escape.xml"
    entry.write_bytes(raw_xml)
    archive = Archive()
    archive.register_version("v", {"entry": entry}, [])
    window = archive.window("v", "E", 0, 7)
    assert window.text == "a&b亚c<d"
    by_text = {piece.text: piece for piece in window.pieces}
    amp_piece = by_text["&"]
    assert raw_xml[amp_piece.byte_start : amp_piece.byte_end] == b"&amp;"
    ya_piece = by_text["亚"]
    assert raw_xml[ya_piece.byte_start : ya_piece.byte_end] == "&#x4e9a;".encode("ascii")
    lt_piece = by_text["<"]
    assert raw_xml[lt_piece.byte_start : lt_piece.byte_end] == b"&lt;"
    assert archive.length("v", "E") == 7


def test_supplementary_plane_codepoint_is_one_character_four_bytes(tmp_path: Path) -> None:
    fragment = write_file(tmp_path, "emoji.xml", '<?xml version="1.0"?><r id="EM">A😀B</r>')
    entry = write_file(
        tmp_path,
        "entry.xml",
        '<?xml version="1.0"?><root><ix:nonNumeric name="M" continuedAt="EM">起</ix:nonNumeric></root>',
    )
    archive = Archive()
    archive.register_version("v", {"entry": entry, "EM": fragment}, [])
    window = archive.window("v", "M", 2, 3)
    assert window.text == "😀"
    piece = window.pieces[0]
    raw = fragment.read_bytes()
    assert raw[piece.byte_start : piece.byte_end] == "😀".encode("utf-8")
    assert piece.byte_end - piece.byte_start == 4
    assert archive.length("v", "M") == 4


def test_plain_text_original_has_utf8_byte_ranges(tmp_path: Path) -> None:
    plain = write_file(tmp_path, "K.txt", "己庚辛")
    entry = write_file(
        tmp_path,
        "entry.xml",
        '<?xml version="1.0"?><root><ix:nonNumeric name="T" continuedAt="A">首</ix:nonNumeric>'
        '<ix:continuation id="A"></ix:continuation></root>',
    )
    archive = Archive()
    archive.register_version("v", {"entry": entry, "K": plain}, [{"from": "A", "to": "K"}])
    window = archive.window("v", "T", 1, 4)
    assert window.text == "己庚辛"
    piece = window.pieces[0]
    assert piece.source.format == "text"
    assert plain.read_bytes()[piece.byte_start : piece.byte_end] == "己庚辛".encode("utf-8")


# ---------------------------------------------------------------------------
# Performance / structural sharing contract
# ---------------------------------------------------------------------------


def test_large_appendix_window_is_indexed_and_original_parsed_once(tmp_path: Path) -> None:
    character_count = 20_000
    k_text = "".join(chr(0x4E00 + (index % 900)) for index in range(character_count))
    m_text = "".join(chr(0x5200 + (index % 900)) for index in range(character_count))
    big_k = write_file(tmp_path, "bigK.xml", f'<?xml version="1.0"?><root><n id="LK">{k_text}</n></root>')
    big_m = write_file(tmp_path, "bigM.xml", f'<?xml version="1.0"?><root><n id="LM">{m_text}</n></root>')
    entry = write_file(
        tmp_path,
        "entry.xml",
        '<?xml version="1.0"?><root>'
        '<ix:nonNumeric name="F" continuedAt="A">甲乙丙丁戊</ix:nonNumeric>'
        '<ix:nonNumeric name="G" continuedAt="B">G</ix:nonNumeric>'
        '<ix:continuation id="A"></ix:continuation>'
        '<ix:continuation id="B"></ix:continuation>'
        "</root>",
    )
    sources = {"entry": entry, "LK": big_k, "LM": big_m}
    archive = Archive()
    archive.register_version("v1", sources, [{"from": "A", "to": "LK"}, {"from": "B", "to": "LM"}])
    archive.register_version("v2", sources, [{"from": "A", "to": "LM"}, {"from": "B", "to": "LK"}])

    hops_before_correction = archive.chain_hop_visits
    archive.issue_correction("v1", [{"from": "A", "to": "LK"}], new_version="v3")
    assert archive.chain_hop_visits == hops_before_correction

    deep = 12_345
    first = archive.window("v1", "F", 5 + deep, 5 + deep + 3)
    assert first.text == k_text[deep : deep + 3]
    assert Path(first.pieces[-1].source.path).name == "bigK.xml"
    raw_k = big_k.read_bytes()
    for piece in first.pieces:
        assert raw_k[piece.byte_start : piece.byte_end].decode("utf-8") == piece.text

    hops_after_first_build = archive.chain_hop_visits
    for _ in range(6):
        repeated = archive.window("v1", "F", 5 + deep, 5 + deep + 3)
        assert repeated.text == k_text[deep : deep + 3]
    assert archive.chain_hop_visits == hops_after_first_build

    swapped = archive.window("v2", "F", 5 + deep, 5 + deep + 3)
    assert swapped.text == m_text[deep : deep + 3]
    assert Path(swapped.pieces[-1].source.path).name == "bigM.xml"

    assert archive.library.parse_count_by_path[str(big_k.resolve())] == 1
    assert archive.library.parse_count_by_path[str(big_m.resolve())] == 1
    assert archive.version("v1").sources["LK"].parsed is archive.version("v2").sources["LK"].parsed

    full_text = archive.text("v1", "F")
    assert len(full_text) == 5 + character_count
    assert full_text[5:] == k_text
    assert archive.window("v1", "F", 0, 5 + character_count).text == full_text


def test_long_multihop_chain_keeps_order_and_caches_index(tmp_path: Path) -> None:
    hop_count = 40
    sources: dict[str, Path] = {}
    connections = []
    for index in range(hop_count):
        node_id = f"N{index}"
        char = chr(0x4E00 + index)
        fragment = write_file(tmp_path, f"f{index:02d}.xml", f'<?xml version="1.0"?><r>{char}</r>')
        sources[node_id] = fragment
        if index == 0:
            connections.append({"from": "H", "to": node_id})
        else:
            connections.append({"from": f"N{index - 1}", "to": node_id})
    entry = write_file(
        tmp_path,
        "entry.xml",
        '<?xml version="1.0"?><root><ix:nonNumeric name="C" continuedAt="H">头</ix:nonNumeric>'
        '<ix:continuation id="H"></ix:continuation></root>',
    )
    sources["entry"] = entry
    archive = Archive()
    archive.register_version("chain", sources, connections)

    assert archive.length("chain", "C") == 1 + hop_count
    window = archive.window("chain", "C", 1 + 10, 1 + 13)
    assert window.text == "".join(chr(0x4E00 + index) for index in range(10, 13))
    assert [piece.node_id for piece in window.pieces] == ["N10", "N11", "N12"]
    hops = archive.chain_hop_visits
    for _ in range(4):
        archive.window("chain", "C", 1 + 10, 1 + 13)
    assert archive.chain_hop_visits == hops
    report = archive.validate("chain")
    assert report[0].nodes[0] == "C" and report[0].nodes[-1] == f"N{hop_count - 1}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_demo_command(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    return_code = main(["demo", "--dir", str(tmp_path / "cli-demo")])
    captured = capsys.readouterr()
    assert return_code == 0
    assert "DEMO RESULT: 16/16 checks passed" in captured.out
    assert "[FAIL]" not in captured.out


def test_cli_query_command_json(capsys: pytest.CaptureFixture[str]) -> None:
    return_code = main(["query", str(DATA_DIR / "manifest-v1.json"), "v1-old", "F", "4", "7"])
    captured = capsys.readouterr()
    assert return_code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["text"] == "戊己庚"
    assert payload["total_length"] == 8
    assert Path(payload["pieces"][-1]["source"]["path"]).name == "K.xml"


def test_cli_query_subprocess_module_entry() -> None:
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "xbrl.archive",
            "query",
            str(DATA_DIR / "manifest-v2-swap.json"),
            "v2-swap",
            "F",
            "4",
            "7",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    payload = json.loads(process.stdout)
    assert payload["text"] == "戊己庚"
    assert Path(payload["pieces"][-1]["source"]["path"]).name == "M.xml"
