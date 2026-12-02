from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from charset_normalizer import detect, from_bytes
from charset_normalizer.rollover import (
    RolloverConfigError,
    RolloverError,
    canonical_codec,
    convert_encoding,
    extract_body,
    find_head_meta_charset,
    read_two_stations,
    read_with_meta_station,
    read_with_normalizer_station,
    rollover,
    rollover_file,
    transcode,
)
from charset_normalizer.utils import any_specified_encoding

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "rollover"
FLAGSHIP_PAGE = (FIXTURE_DIR / "legacy-comment-cp1252.html").read_bytes()
CLEAN_UTF8_PAGE = (FIXTURE_DIR / "clean-utf8-short.html").read_bytes()

LEGACY_COMMENT = b"<!-- charset=windows-1252 -->"
FLAGSHIP_SOURCE_TEXT = FLAGSHIP_PAGE.decode("cp1252")
FLAGSHIP_BODY = extract_body(FLAGSHIP_SOURCE_TEXT)


def _run_cli(
    *arguments: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    src_dir = Path(__file__).parent.parent / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_dir) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "charset_normalizer.cli.rollover", *arguments],
        capture_output=True,
        text=True,
        cwd=str(cwd or Path(__file__).parent.parent),
        env=env,
        timeout=60,
    )


class TestReadingStations:
    def test_normalizer_station_uses_existing_lookup_and_sees_leading_comment(self):
        assert any_specified_encoding(FLAGSHIP_PAGE) == "cp1252"
        reading = read_with_normalizer_station(FLAGSHIP_PAGE)
        assert reading.station.endswith("any_specified_encoding")
        assert reading.encoding == "cp1252"
        assert reading.decoded_ok
        assert reading.body() == FLAGSHIP_BODY == "<p>€</p>"

    def test_head_meta_station_reads_first_real_meta_and_ignores_comments(self):
        site = find_head_meta_charset(FLAGSHIP_PAGE)
        assert site is not None
        assert site.raw_value == "windows-1252"
        assert site.canonical == "cp1252"
        assert site.attribute == "meta-charset-attribute"

        reading = read_with_meta_station(FLAGSHIP_PAGE)
        assert reading.declaration_raw == "windows-1252"
        assert reading.encoding == "cp1252"
        assert reading.decoded_ok
        assert reading.body() == "<p>€</p>"

    def test_head_meta_ignores_charset_hidden_inside_comment(self):
        page = (
            b"<!-- <meta charset=iso-8859-1> -->\n"
            b"<head><meta charset=utf-8></head>\n"
            b"<body><p>caf\xc3\xa9</p></body>\n"
        )
        site = find_head_meta_charset(page)
        assert site is not None
        assert site.raw_value == "utf-8"
        reading = read_with_meta_station(page)
        assert reading.encoding == "utf-8"
        assert reading.body() == "<p>café</p>"

    def test_two_stations_return_independent_readings(self):
        station_a, station_b = read_two_stations(FLAGSHIP_PAGE)
        assert station_a.encoding == "cp1252"
        assert station_b.declaration_raw == "windows-1252"
        assert station_a.body() == station_b.body() == "<p>€</p>"


class TestFlagshipRollover:
    def test_ordered_batch_publishes_windows_1252_with_comment_frozen(self):
        result = rollover(
            FLAGSHIP_PAGE,
            source_encoding="windows-1252",
            target_encodings=["utf-8", "iso-8859-1", "windows-1252"],
            protected_regions=[LEGACY_COMMENT],
        )

        assert result.ok, result.message
        assert result.selected_index == 2
        assert result.selected_target == "windows-1252"
        assert result.selected_canonical == "cp1252"
        assert result.declaration_label == "windows-1252"

        # The winning same-encoding volume is the original bytes: the meta
        # label spelling is untouched and the protected comment is byte-identical.
        assert result.data == FLAGSHIP_PAGE
        assert LEGACY_COMMENT in result.data

        protected = result.regions[0]
        assert protected.start == 0
        assert protected.end == len(LEGACY_COMMENT)
        assert protected.slice(result.data) == LEGACY_COMMENT

        # Both stations must decode the finished product from the declaration
        # each of them actually finds and recover the exact original body.
        station_a, station_b = read_two_stations(result.data)
        assert station_a.encoding == "cp1252"
        assert station_a.body() == FLAGSHIP_BODY
        assert station_b.declaration_raw == "windows-1252"
        assert station_b.encoding == "cp1252"
        assert station_b.body() == FLAGSHIP_BODY
        assert station_a.text == FLAGSHIP_SOURCE_TEXT
        assert station_b.text == FLAGSHIP_SOURCE_TEXT

        stages = [
            (attempt.target, attempt.accepted, attempt.stage)
            for attempt in result.attempts
        ]
        assert stages == [
            ("utf-8", False, "declaration_equivalence"),
            ("iso-8859-1", False, "encode"),
            ("windows-1252", True, None),
        ]

    def test_utf8_candidate_relabels_meta_but_old_station_reads_comment(self):
        result = rollover(
            FLAGSHIP_PAGE,
            source_encoding="cp1252",
            target_encodings=["utf-8"],
            protected_regions=[LEGACY_COMMENT],
        )
        assert not result.ok
        attempt = result.attempts[0]
        assert attempt.stage == "declaration_equivalence"
        assert attempt.product is not None
        assert b"<meta charset=utf-8>" in attempt.product
        assert LEGACY_COMMENT in attempt.product

        station_a = attempt.station_a
        station_b = attempt.station_b
        assert station_a is not None and station_a.declaration_raw == "cp1252"
        assert station_a.body() != "<p>€</p>"
        assert "€" not in (station_a.body() or "")
        assert station_b is not None and station_b.declaration_raw == "utf-8"
        assert station_b.body() == "<p>€</p>"

    def test_iso8859_1_reports_euro_byte_without_question_mark(self):
        result = rollover(
            FLAGSHIP_PAGE,
            source_encoding="cp1252",
            target_encodings=["iso-8859-1"],
            protected_regions=[LEGACY_COMMENT],
        )
        assert not result.ok
        attempt = result.attempts[0]
        assert attempt.stage == "encode"
        assert attempt.product is None
        detail = attempt.detail
        assert detail["character"] == "€"
        assert detail["codepoint"] == "U+20AC"
        assert detail["source_byte_hex"] == "80"
        assert detail["target_canonical"] == "iso8859-1"
        assert "strict encoding refused" in attempt.message
        assert "can't encode character" in detail["encoder_error"]
        assert attempt.product is None

        with pytest.raises(RolloverError) as exc_info:
            result.raise_for_failure()
        assert exc_info.value.result is result
        report = json.dumps(result.to_report(), ensure_ascii=False)
        assert "U+20AC" in report and '"source_byte_hex": "80"' in report

    def test_removing_last_allowed_permission_publishes_nothing(self, tmp_path):
        output = tmp_path / "new-volume.html"
        result = rollover(
            FLAGSHIP_PAGE,
            source_encoding="cp1252",
            target_encodings=["utf-8", "iso-8859-1"],
            protected_regions=[LEGACY_COMMENT],
            output_path=output,
        )
        assert not result.ok
        assert result.data is None
        assert not output.exists()
        assert [attempt.stage for attempt in result.attempts] == [
            "declaration_equivalence",
            "encode",
        ]
        assert result.error is not None

    def test_empty_targets_and_unknown_source_are_config_errors(self):
        with pytest.raises(RolloverConfigError):
            rollover(FLAGSHIP_PAGE, source_encoding="cp1252", target_encodings=[])
        with pytest.raises(RolloverConfigError):
            rollover(
                FLAGSHIP_PAGE, source_encoding="not-a-codec", target_encodings=["utf-8"]
            )
        with pytest.raises(RolloverConfigError):
            rollover(
                FLAGSHIP_PAGE,
                source_encoding="cp1252",
                target_encodings=["utf-8"],
                protected_regions=[b"this exact snippet is absent"],
            )


class TestCleanUtf8ShortPage:
    def test_clean_utf8_page_both_stations_and_protected_comment(self):
        protected_marker = (
            b"<!-- protected-audit-marker GSB1109-PERSONAL-59924 "
            b"keep this region verbatim -->"
        )
        assert protected_marker in CLEAN_UTF8_PAGE

        result = rollover(
            CLEAN_UTF8_PAGE,
            source_encoding="utf-8",
            target_encodings=["utf-8"],
            protected_regions=["comments"],
        )
        assert result.ok, result.message
        assert result.selected_canonical == "utf-8"
        assert result.data == CLEAN_UTF8_PAGE

        original_text = CLEAN_UTF8_PAGE.decode("utf-8")
        station_a, station_b = read_two_stations(result.data)
        assert canonical_codec(station_a.encoding) == "utf-8"
        assert station_b.declaration_raw == "utf-8"
        assert station_b.encoding == "utf-8"
        assert station_a.body() == extract_body(original_text)
        assert station_b.body() == extract_body(original_text)
        assert "你好，世界" in (station_b.body() or "")
        assert protected_marker in result.data
        assert all(
            region.slice(result.data) == region.slice(CLEAN_UTF8_PAGE)
            for region in result.regions
        )

    def test_clean_utf8_fixture_transcodes_to_gb18030_multibyte(self):
        original_body = extract_body(CLEAN_UTF8_PAGE.decode("utf-8"))
        result = rollover(
            CLEAN_UTF8_PAGE,
            source_encoding="utf-8",
            target_encodings=["gb18030"],
            protected_regions=["comments"],
        )
        assert result.ok, result.message
        assert result.selected_canonical == "gb18030"
        product = result.data or b""

        assert b'<meta charset="gb18030">' in product
        assert "你好，世界".encode("gb18030") in product
        assert "你好，世界".encode("utf-8") not in product
        assert (
            b"<!-- protected-audit-marker GSB1109-PERSONAL-59924 "
            b"keep this region verbatim -->"
        ) in product

        station_a, station_b = read_two_stations(product)
        assert canonical_codec(station_a.encoding) == "gb18030"
        assert station_b.declaration_raw == "gb18030"
        assert station_a.body() == original_body
        assert station_b.body() == original_body

    def test_clean_page_real_transcode_to_cp1252_keeps_quotes_and_comment(self):
        page = (
            '<!DOCTYPE html>\n<html><head><meta charset="utf-8"></head>\n'
            "<body><p>café €</p>\n"
            "<!-- keep this protected line byte-for-byte --></body></html>\n"
        ).encode("utf-8")
        protected = b"<!-- keep this protected line byte-for-byte -->"

        result = rollover(
            page,
            source_encoding="utf-8",
            target_encodings=["iso-8859-1", "windows-1252"],
            protected_regions=[protected],
        )
        assert result.ok, result.message
        assert result.selected_target == "windows-1252"
        product = result.data or b""

        assert b'<meta charset="windows-1252">' in product
        assert protected in product
        assert b"caf\xe9 \x80" in product
        assert "€".encode("utf-8") not in product

        station_a, station_b = read_two_stations(product)
        assert canonical_codec(station_a.encoding) == "cp1252"
        assert station_b.declaration_raw == "windows-1252"
        expected_body = extract_body(page.decode("utf-8"))
        assert station_a.body() == expected_body
        assert station_b.body() == expected_body

    def test_all_head_meta_sites_can_be_relabelled(self):
        page = (
            b"<html><head>"
            b'<meta charset="utf-8"><meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
            b"</head><body><p>x</p></body></html>"
        )
        result = rollover(
            page,
            source_encoding="utf-8",
            target_encodings=["windows-1252"],
            modifiable_declarations="all-head-meta",
        )
        assert result.ok, result.message
        assert b'<meta charset="windows-1252">' in result.data
        assert b'content="text/html; charset=windows-1252"' in result.data


class TestRolloverCli:
    def test_help_exits_zero(self):
        completed = _run_cli("--help")
        assert completed.returncode == 0, completed.stderr
        assert "rollover" in completed.stdout

    def test_cli_flagship_success_writes_volume_and_report(self, tmp_path):
        output = tmp_path / "published.html"
        report = tmp_path / "report.json"
        completed = _run_cli(
            str(FIXTURE_DIR / "legacy-comment-cp1252.html"),
            "--source-encoding",
            "windows-1252",
            "--targets",
            "utf-8,iso-8859-1,windows-1252",
            "--protect",
            "literal:<!-- charset=windows-1252 -->",
            "--output",
            str(output),
            "--report",
            str(report),
        )
        assert completed.returncode == 0, completed.stderr
        assert output.exists()
        assert output.read_bytes() == FLAGSHIP_PAGE
        payload = json.loads(report.read_text(encoding="utf-8"))
        assert payload["ok"] is True
        assert payload["selected"]["target_encoding"] == "windows-1252"
        assert "[OK]" in completed.stderr

        station_a, station_b = read_two_stations(output.read_bytes())
        assert station_a.body() == "<p>€</p>"
        assert station_b.body() == "<p>€</p>"

    def test_cli_failure_returns_three_and_writes_report(self, tmp_path):
        output = tmp_path / "should-not-exist.html"
        report = tmp_path / "failure-report.json"
        completed = _run_cli(
            str(FIXTURE_DIR / "legacy-comment-cp1252.html"),
            "--source-encoding",
            "cp1252",
            "--targets",
            "utf-8,iso-8859-1",
            "--protect-comments",
            "--output",
            str(output),
            "--report",
            str(report),
            "--json",
        )
        assert completed.returncode == 3, completed.stdout + completed.stderr
        assert not output.exists()
        payload = json.loads(completed.stdout)
        assert payload["ok"] is False
        assert [attempt["rejected_at"] for attempt in payload["attempts"]] == [
            "declaration_equivalence",
            "encode",
        ]
        assert "U+20AC" in completed.stdout
        assert json.loads(report.read_text(encoding="utf-8"))["ok"] is False

    def test_cli_clean_utf8_page_via_module_invocation(self, tmp_path):
        output_dir = tmp_path / "volumes"
        completed = _run_cli(
            str(FIXTURE_DIR / "clean-utf8-short.html"),
            "-s",
            "utf-8",
            "-t",
            "utf-8",
            "--protect",
            "comments",
            "--output-dir",
            str(output_dir),
        )
        assert completed.returncode == 0, completed.stderr
        produced = list(output_dir.glob("*.html"))
        assert len(produced) == 1
        assert produced[0].read_bytes() == CLEAN_UTF8_PAGE


class TestLegacyEntryPointsUnchanged:
    def test_detect_and_from_bytes_still_work(self):
        payload = "Bonjour, déjà l’été. François aime le café.".encode("cp1252")
        assert detect(payload)["encoding"] is not None
        match = from_bytes(payload).best()
        assert match is not None
        assert "café" in str(match)


class TestFileEntryAndAliases:
    def test_rollover_file_derives_named_volume_next_to_source(self, tmp_path):
        source = tmp_path / "notice.html"
        source.write_bytes(FLAGSHIP_PAGE)
        result = rollover_file(
            source,
            source_encoding="cp1252",
            target_encodings=["utf-8", "iso-8859-1", "windows-1252"],
            protected_regions=[LEGACY_COMMENT],
        )
        assert result.ok, result.message
        expected_destination = tmp_path / "notice.windows-1252.html"
        assert expected_destination.exists()
        assert expected_destination.read_bytes() == FLAGSHIP_PAGE
        assert result.output_path == str(expected_destination)

    def test_rollover_file_output_dir_and_explicit_path(self, tmp_path):
        source = tmp_path / "notice.html"
        source.write_bytes(CLEAN_UTF8_PAGE)
        output_dir = tmp_path / "volumes"
        result = rollover_file(
            source,
            source_encoding="utf-8",
            target_encodings=["utf-8"],
            protected_regions=["comments"],
            output_dir=output_dir,
        )
        assert result.ok
        produced = list(output_dir.glob("*.html"))
        assert len(produced) == 1
        assert produced[0].read_bytes() == CLEAN_UTF8_PAGE

        explicit = tmp_path / "explicit.html"
        result_explicit = rollover_file(
            source,
            source_encoding="utf-8",
            target_encodings=["utf-8"],
            output_path=explicit,
        )
        assert result_explicit.ok
        assert explicit.read_bytes() == CLEAN_UTF8_PAGE

    @pytest.mark.parametrize("entry", [rollover, transcode, convert_encoding])
    def test_entry_aliases_share_behavior(self, entry):
        result = entry(
            FLAGSHIP_PAGE,
            source_encoding="cp1252",
            target_encodings=["windows-1252"],
            protected_regions=[LEGACY_COMMENT],
        )
        assert result.ok, result.message
        assert result.data == FLAGSHIP_PAGE

    def test_keyword_aliases_are_accepted(self):
        result = rollover(
            FLAGSHIP_PAGE,
            source_charset="cp1252",
            targets=["windows-1252"],
            protected=[LEGACY_COMMENT],
            modifiable="first-head-meta",
        )
        assert result.ok, result.message
        assert result.selected_target == "windows-1252"
