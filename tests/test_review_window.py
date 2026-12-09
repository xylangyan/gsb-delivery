"""Tests for the SCC review-window (审阅窗口 / 审阅本) subsystem.

The scenario mirrors the delivery described in the task: two SCC review
tracks overlap; the high-priority track explicitly clears the screen and a
later fragment is delivered without confirmed receipt; an original-broadcast
track exists but must never be borrowed; roll-up windows can be entered
mid-row; offsets move only intersection boundaries; tiled windows stitch to
the same full version; identical text in different regions resolves to the
real track; and narrow intersections only open the relevant reels.
"""

from __future__ import annotations

import json

from pathlib import Path

import pytest

from pycaption.review import (
    ACTIVE_CLEAR,
    CONTENT,
    MISSING_MATERIAL,
    Manifest,
    ReviewBook,
    ReviewWindow,
    build_review_window,
    read_review_window,
    render_review_html,
    scan_scc_content,
    stitch_windows,
    write_window_artifacts,
)
from pycaption.review.artifacts import export_srt
from pycaption.review.cli import main as cli_main
from pycaption.review.engine import LocalFileSource, coalesce_segments
from pycaption.review.model import TimeRange
from pycaption.scc.constants import CHARACTER_TO_CODE


# ---------------------------------------------------------------------------
# SCC construction helpers
# ---------------------------------------------------------------------------


def encode_words(text: str) -> list[str]:
    """Encode ASCII text into SCC 4-hex codewords using pycaption's tables."""
    bytes_: list[str] = []
    for char in text:
        code = CHARACTER_TO_CODE.get(char)
        if code is None:
            raise ValueError(f"Test helper cannot encode character {char!r}")
        bytes_.append(code)
    if len(bytes_) % 2:
        bytes_.append("20")  # pad with a space so words stay paired
    return [bytes_[i] + bytes_[i + 1] for i in range(0, len(bytes_), 2)]


def tc(seconds: int, frame: int = 0) -> str:
    """Drop-frame-ish timecode 'HH:MM:SS;FF' (wall-clock in the scanner)."""
    return f"00:00:{seconds:02d};{frame:02d}"


def scc_document(
    lines: list[tuple[str, list[str]]], header: str = "Scenarist_SCC V1.0"
) -> str:
    body = [header, ""]
    for timecode, words in lines:
        body.append(f"{timecode}\t" + " ".join(words))
    return "\n".join(body) + "\n"


# Canonical codes used by the scenario (all exist in pycaption's tables).
R14_PLAIN = "94d0"  # row 14, column 0, plain white
R14_ITALIC = "94ce"  # row 14, column 0, white italic
R3_PLAIN = "9240"  # row 3, column 0, plain white
R15_PLAIN = "9470"  # row 15, column 0, plain white
RCL = "9420"
RDC = "9429"
RU2 = "9425"
RU3 = "9426"
EDM = "942c"
EOC = "942f"
CR = "94ad"


SAME_TEXT = "SAME CAPTION LINES"
HIGH_BACK_TEXT = "HIGH IS BACK NOW"
HIGH_FRAG_A = "HIGH FRAGMENT ROW1"
HIGH_FRAG_B = "HIGH FRAGMENT ROW2"
LOW_ROLL_A = "LOW ROLL ALPHA"
LOW_ROLL_B = "LOW ROLL BETA"
LOW_ROLL_C = "LOW ROLL GAMMA"
ORIGINAL_TEXT = "ORIGINAL AUDIO CAPTION"


def write_canonical_scenario(base: Path) -> dict[str, Path]:
    """Write the two review tracks, the unlisted/listed original reel and manifest."""
    files = {
        "high-r1.scc": scc_document(
            [
                (tc(7, 0), [RCL]),
                (tc(7, 0), [R14_ITALIC] + encode_words(SAME_TEXT)),
                (tc(7, 0), [EOC]),
                # High-priority track actively clears the overlap screen.
                (tc(11, 0), [EDM, EDM]),
                # A later display event bounds the clear's validity.
                (tc(12, 15), [RCL]),
                (tc(12, 15), [R14_PLAIN] + encode_words(HIGH_BACK_TEXT)),
                (tc(12, 15), [EOC]),
                # Coverage of reel 1 ends at 14.5s; this clear runs to it.
                (tc(14, 0), [EDM]),
            ]
        ),
        "high-r2.scc": scc_document(
            [
                (tc(16, 0), [RU2, RU2]),
                (tc(16, 15), [R15_PLAIN] + encode_words(HIGH_FRAG_A)),
                (tc(17, 0), [CR]),
                # Fragment ends mid-row without confirmation of receipt.
                (tc(17, 15), [R15_PLAIN] + encode_words(HIGH_FRAG_B)),
            ]
        ),
        "low-r1.scc": scc_document(
            [
                # Track offset +1.5s: local 00:00:06;15 -> program 8.0s.
                (tc(6, 15), [RCL]),
                (tc(6, 15), [R3_PLAIN] + encode_words(SAME_TEXT)),
                (tc(6, 15), [EOC]),
                # Local 11.5s -> program 13.0s.
                (tc(11, 15), [EDM]),
                # Roll block: local 13.5s -> program 15.0s.
                (tc(13, 15), [RU3, RU3]),
                (tc(13, 27), [R15_PLAIN] + encode_words(LOW_ROLL_A)),
                (tc(14, 9), [CR]),
                (tc(14, 15), [R15_PLAIN] + encode_words(LOW_ROLL_B)),
                (tc(14, 27), [CR]),
                (tc(15, 3), [R15_PLAIN] + encode_words(LOW_ROLL_C)),
            ]
        ),
        "orig-broadcast.scc": scc_document(
            [
                (tc(9, 0), [RCL]),
                (tc(9, 0), [R14_PLAIN] + encode_words(ORIGINAL_TEXT)),
                (tc(9, 0), [EOC]),
            ]
        ),
    }
    paths = {}
    for name, content in files.items():
        path = base / name
        path.write_text(content, encoding="utf-8")
        paths[name] = path

    manifest = {
        "schema": "pycaption.review-manifest/1",
        "manifest_id": "GSB1109-PERSONAL-62374-scenario",
        "program_id": "PROG-62374",
        "title": "两条 SCC 审阅轨重合场景",
        "tracks": [
            {
                "track_id": "high-review",
                "label": "高优先审阅轨",
                "role": "review",
                "priority": 100,
                "offset_us": 0,
                "coverage": [
                    {
                        "start": "0s",
                        "end": "14.5s",
                        "confirmed": True,
                        "receipt": "confirmed",
                    },
                    {
                        "start": "16s",
                        "end": "19s",
                        "confirmed": False,
                        "receipt": "fragment_not_confirmed",
                        "note": "清屏之后没有确认收齐的片段",
                    },
                ],
                "reels": [
                    {
                        "reel_id": "high-r1",
                        "path": "high-r1.scc",
                        "coverage_us": ["0s", "14.5s"],
                        "confirmed": True,
                    },
                    {
                        "reel_id": "high-r2",
                        "path": "high-r2.scc",
                        "coverage_us": ["16s", "19s"],
                        "confirmed": False,
                    },
                ],
            },
            {
                "track_id": "low-review",
                "label": "普通审阅轨",
                "role": "review",
                "priority": 10,
                "offset_us": 1_500_000,
                "coverage": [{"start": "6s", "end": "18s", "confirmed": True}],
                "reels": [
                    {
                        "reel_id": "low-r1",
                        "path": "low-r1.scc",
                        "coverage_us": ["6s", "18s"],
                        "confirmed": True,
                    },
                ],
            },
            {
                "track_id": "broadcast-original",
                "label": "原声广播轨",
                "role": "original",
                "priority": 1,
                "offset_us": 0,
                "coverage": [{"start": "0s", "end": "20s", "confirmed": True}],
                "reels": [
                    {
                        "reel_id": "orig-r1",
                        "path": "orig-broadcast.scc",
                        "coverage_us": ["0s", "20s"],
                        "confirmed": True,
                    },
                ],
            },
        ],
    }
    manifest_path = base / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    paths["manifest"] = manifest_path
    return paths


@pytest.fixture()
def scenario(tmp_path: Path) -> dict:
    paths = write_canonical_scenario(tmp_path)
    manifest = Manifest.load(paths["manifest"])
    book = ReviewBook(manifest, file_source=LocalFileSource(tmp_path))
    return {"paths": paths, "manifest": manifest, "book": book, "dir": tmp_path}


def segment_at(window: ReviewWindow, time_us: int):
    for segment in window.segments:
        if segment.start_us <= time_us < segment.end_us:
            return segment
    raise AssertionError(
        f"No segment covers {time_us}; "
        f"ranges={[(s.start_us, s.end_us, s.verdict) for s in window.segments]}"
    )


# ---------------------------------------------------------------------------
# Scanner / replay unit checks
# ---------------------------------------------------------------------------


def test_scanner_decodes_text_position_style_and_source():
    content = scc_document(
        [
            (tc(1, 0), [RCL]),
            (tc(1, 0), [R14_ITALIC] + encode_words("HELLO SCC")),
            (tc(1, 0), [EOC]),
        ]
    )
    stream = scan_scc_content(content, source="unit.scc")
    pac = next(event for event in stream.events if event.semantic == "pac")
    assert (pac.row, pac.column) == (14, 0)
    assert pac.style is not None and pac.style.italic is True
    texts = "".join(
        event.text or "" for event in stream.events if event.semantic == "text"
    )
    assert "HELLO SCC" in texts

    book = ReviewBook(
        Manifest.from_dict(
            {
                "manifest_id": "unit",
                "tracks": [
                    {
                        "track_id": "t",
                        "priority": 1,
                        "scc_path": "unit.scc",
                        "coverage": [{"start_us": 0, "end_us": 10_000_000}],
                    }
                ],
            },
            base_dir=Path("/nonexistent"),
        ),
        file_source=_DictSource({"unit.scc": content}),
    )
    window = book.build_window(0, 5_000_000)
    content_segments = [s for s in window.segments if s.verdict == CONTENT and s.lines]
    assert content_segments, window.segments
    line = content_segments[0].lines[0]
    assert "HELLO SCC" in line.text
    assert line.row == 14 and line.column == 0
    assert any(run.style.italic for run in line.runs)
    assert line.source is not None and line.source.track_id == "t"
    assert line.source.path == "unit.scc" and line.source.scc_line is not None
    assert line.source.timecode == tc(1, 0)


class _DictSource:
    def __init__(self, files: dict[str, str]):
        self.files = files
        self.opened_paths: list[str] = []

    def resolve(self, path: str) -> Path:
        return Path(path)

    def read_text(self, path: str) -> str:
        self.opened_paths.append(path)
        return self.files[path]


# ---------------------------------------------------------------------------
# Main narrative scenario
# ---------------------------------------------------------------------------


def test_overlap_clear_missing_and_provenance(scenario):
    book: ReviewBook = scenario["book"]
    window = book.build_window("7s", "20s")

    verdicts = {segment.verdict for segment in window.segments}
    assert CONTENT in verdicts
    assert ACTIVE_CLEAR in verdicts
    assert MISSING_MATERIAL in verdicts

    # The high-priority track's explicit clear owns the 11.0-12.5s overlap.
    clear_segment = segment_at(window, 11_500_000)
    assert clear_segment.verdict == ACTIVE_CLEAR
    assert clear_segment.authoritative_track_id == "high-review"
    assert clear_segment.lines == []
    audit = clear_segment.clear
    assert audit is not None
    assert audit.clear_us == 11_000_000
    assert audit.next_display_us == 12_500_000
    assert audit.valid_until_us == 12_500_000
    assert audit.coverage_end_us == 14_500_000
    assert audit.recheck == "followed_by_display"
    assert audit.source.track_id == "high-review"
    assert audit.source.reel_id == "high-r1"

    # The low track still carries the same text in that interval, but it is
    # recorded only as an alternative state -- never borrowed as authoritative.
    low_state = next(
        state for state in clear_segment.track_states if state.track_id == "low-review"
    )
    assert any(SAME_TEXT in line.text for line in low_state.lines)
    assert not any(SAME_TEXT in line.text for line in clear_segment.lines)

    # High track content after the clear is authoritative again.
    back_segment = segment_at(window, 13_500_000)
    assert back_segment.verdict == CONTENT
    assert back_segment.authoritative_track_id == "high-review"
    assert any(HIGH_BACK_TEXT in line.text for line in back_segment.lines)
    high_line = next(line for line in back_segment.lines if HIGH_BACK_TEXT in line.text)
    assert high_line.row == 14
    assert high_line.source.reel_id == "high-r1"

    # The unconfirmed post-clear fragment is a distinct missing-material result.
    missing_segment = segment_at(window, 17_000_000)
    assert missing_segment.verdict == MISSING_MATERIAL
    assert missing_segment.authoritative_track_id == "high-review"
    assert "unconfirmed" in missing_segment.reason
    high_state = next(
        state
        for state in missing_segment.track_states
        if state.track_id == "high-review"
    )
    assert high_state.coverage_status == "unconfirmed"
    candidate_text = " ".join(line.text for line in high_state.lines)
    assert HIGH_FRAG_A in candidate_text or HIGH_FRAG_B in candidate_text
    assert all(line.confirmation == "unconfirmed" for line in high_state.lines)

    # Beyond every proven interval: plain no-coverage missing result.
    tail = segment_at(window, 19_500_000)
    assert tail.verdict == MISSING_MATERIAL
    assert "no_coverage" in tail.reason


def test_same_text_different_regions_resolves_actual_track(scenario):
    book: ReviewBook = scenario["book"]
    occurrences = book.find_text(SAME_TEXT, match="exact")
    assert len(occurrences) == 2
    by_track = {occ.track_id: occ for occ in occurrences}
    assert set(by_track) == {"high-review", "low-review"}
    high = by_track["high-review"]
    low = by_track["low-review"]
    assert (high.row, high.column) == (14, 0)
    assert high.style.italic is True
    assert high.source.reel_id == "high-r1"
    assert (low.row, low.column) == (3, 0)
    assert low.style.italic is False
    assert low.source.reel_id == "low-r1"
    # The offset mapping moved the low occurrence to program time 8s.
    assert low.start_us == 8_000_000
    assert high.start_us == 7_000_000

    # Substring search and JSON-serializable occurrence dictionaries.
    assert book.find_text("CAPTION", match="contains")
    payload = [occ.to_dict() for occ in occurrences]
    assert all(item["source"]["track_id"] for item in payload)


def test_original_track_is_never_borrowed(scenario):
    book: ReviewBook = scenario["book"]
    window = book.build_window("7s", "20s")
    serialized = window.to_json()
    assert ORIGINAL_TEXT not in serialized
    assert not any("orig-broadcast" in path for path in window.read_paths)
    assert not any("orig-broadcast" in path for path in book.read_paths)

    # Opting in to original roles does load it and exposes its provenance.
    inclusive = ReviewBook(
        scenario["manifest"],
        file_source=LocalFileSource(scenario["dir"]),
        include_original=True,
    )
    occurrences = inclusive.find_text(ORIGINAL_TEXT, match="exact")
    assert len(occurrences) == 1
    assert occurrences[0].track_id == "broadcast-original"
    assert any("orig-broadcast" in path for path in inclusive.read_paths)


def test_window_json_roundtrip_and_clips_readback(scenario, tmp_path):
    book: ReviewBook = scenario["book"]
    window = book.build_window("7s", "20s")

    json_path = tmp_path / "review-window.json"
    window.save_json(json_path)
    restored = read_review_window(json_path)
    assert isinstance(restored, ReviewWindow)
    assert restored.manifest_id == window.manifest_id
    assert restored.verdict_counts() == window.verdict_counts()
    assert [(s.start_us, s.end_us, s.verdict) for s in restored.segments] == [
        (s.start_us, s.end_us, s.verdict) for s in window.segments
    ]

    clip_texts = [clip.text() for clip in restored.clips]
    assert any(SAME_TEXT in text for text in clip_texts)
    assert any(HIGH_BACK_TEXT in text for text in clip_texts)
    for clip in restored.clips:
        assert clip.lines and clip.track_id
        assert clip.start_us < clip.end_us

    srt = export_srt(restored)
    assert "SAME CAPTION LINES" in srt
    assert "HIGH IS BACK NOW" in srt
    assert " --> " in srt


def test_html_window_is_self_contained_and_reopenable(scenario, tmp_path):
    book: ReviewBook = scenario["book"]
    window = book.build_window("7s", "20s")
    html_text = render_review_html(window)
    assert "application/json" in html_text
    assert SAME_TEXT in html_text
    assert "审阅本主动清空" in html_text
    assert "审阅本缺料" in html_text
    # No external resources: the window must reopen offline from file://.
    assert 'src="http' not in html_text
    assert 'href="http' not in html_text
    assert "<script src=" not in html_text

    paths = write_window_artifacts(window, tmp_path / "out")
    assert paths["json"].exists() and paths["html"].exists()
    reopened = ReviewWindow.load_json(paths["json"])
    assert reopened.manifest_id == window.manifest_id
    assert (tmp_path / "out" / "review-window.html").read_text(
        encoding="utf-8"
    ) == html_text


def test_cli_build_find_readback_export(scenario, tmp_path, capsys):
    manifest = scenario["paths"]["manifest"]
    out_dir = tmp_path / "cli-out"
    rc = cli_main(
        [
            "build",
            str(manifest),
            "--start",
            "7s",
            "--end",
            "20s",
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 0
    json_path = out_dir / "review-window.json"
    html_path = out_dir / "review-window.html"
    assert json_path.exists() and html_path.exists()
    summary = capsys.readouterr().out
    assert "active_clear=" in summary and "missing=" in summary

    rc = cli_main(["find", str(manifest), "--text", SAME_TEXT, "--exact", "--json"])
    assert rc == 0
    found = json.loads(capsys.readouterr().out)
    assert len(found) == 2

    rc = cli_main(["readback", str(json_path)])
    assert rc == 0
    assert "seg-" in capsys.readouterr().out

    srt_path = tmp_path / "clips.srt"
    rc = cli_main(["export", str(json_path), "--format", "srt", "--out", str(srt_path)])
    assert rc == 0
    assert SAME_TEXT in srt_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Mid-roll start preservation
# ---------------------------------------------------------------------------


def test_mid_roll_start_keeps_truly_visible_lines(tmp_path: Path):
    content = scc_document(
        [
            (tc(0, 0), [RU2, RU2]),
            (tc(1, 0), [R15_PLAIN] + encode_words("ROLL A LINE")),
            (tc(2, 0), [CR]),
            (tc(3, 0), [R15_PLAIN] + encode_words("ROLL B LINE")),
            (tc(4, 0), [CR]),
            # Row C is only partially typed when the window starts.
            (tc(5, 0), [R15_PLAIN] + encode_words("ROLL C")),
        ]
    )
    source = _DictSource({"roll.scc": content})
    manifest = Manifest.from_dict(
        {
            "manifest_id": "roll-mid",
            "tracks": [
                {
                    "track_id": "roll-track",
                    "priority": 1,
                    "scc_path": "roll.scc",
                    "coverage": [
                        {"start_us": 0, "end_us": 10_000_000, "confirmed": True}
                    ],
                }
            ],
        }
    )
    book = ReviewBook(manifest, file_source=source)

    # First text word of row C lands one frame after the PAC (5s + 1/30s).
    start = 5_033_333
    window = book.build_window(start, 6_000_000)
    first = window.segments[0]
    visible = [line.trimmed_text() for line in first.lines]
    # Depth 2: committed row B (stacked to R14) plus partial row C at R15.
    assert any("ROLL B LINE" in text for text in visible), visible
    assert any(text.startswith("RO") for text in visible), visible
    # Row A scrolled off the RU2 window and must not be resurrected.
    assert not any("ROLL A LINE" in text for text in visible), visible
    rows = {line.row for line in first.lines}
    assert rows == {14, 15}

    # The same start via direct replay state agrees.
    from pycaption.review.replay import TrackReplay
    from pycaption.review.scc_scan import scan_scc_content

    replay = TrackReplay(scan_scc_content(content), "roll-track", path="roll.scc")
    snapshot = replay.state_at_local(start)
    assert {line.trimmed_text() for line in snapshot.lines} >= {
        "ROLL B LINE",
        "RO",
    }


# ---------------------------------------------------------------------------
# Offset correction and window stitching
# ---------------------------------------------------------------------------


def _offset_boundary_scenario(base: Path) -> Path:
    high = scc_document(
        [
            (tc(2, 0), [RCL]),
            (tc(2, 0), [R14_PLAIN] + encode_words("HIGH CUE")),
            (tc(2, 0), [EOC]),
        ]
    )
    low = scc_document(
        [
            # Local EOC at exactly 5s.
            (tc(5, 0), [RCL]),
            (tc(5, 0), [R3_PLAIN] + encode_words("LOW CUE")),
            (tc(5, 0), [EOC]),
        ]
    )
    (base / "high.scc").write_text(high, encoding="utf-8")
    (base / "low.scc").write_text(low, encoding="utf-8")
    manifest = {
        "manifest_id": "offset-case",
        "tracks": [
            {
                "track_id": "high",
                "priority": 100,
                "offset_us": 0,
                "scc_path": "high.scc",
                "coverage": [{"start_us": 0, "end_us": 10_000_000, "confirmed": True}],
            },
            {
                "track_id": "low",
                "priority": 10,
                "offset_us": 1_000_000,
                "scc_path": "low.scc",
                "coverage": [{"start_us": 0, "end_us": 10_000_000, "confirmed": True}],
            },
        ],
    }
    path = base / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _boundary_times(window: ReviewWindow) -> set[int]:
    times: set[int] = set()
    for segment in window.segments:
        times.add(segment.start_us)
        times.add(segment.end_us)
    return times


def test_offset_correction_only_moves_intersection_boundary(tmp_path: Path):
    manifest_path = _offset_boundary_scenario(tmp_path)
    book = ReviewBook.load(manifest_path)

    original = book.build_window(0, 10_000_000)
    assert 6_000_000 in _boundary_times(original)  # low EOC 5s + offset 1s

    corrected = book.build_window(0, 10_000_000, offset_overrides={"low": 1_500_000})
    assert 6_500_000 in _boundary_times(corrected)
    assert 6_000_000 not in _boundary_times(corrected)
    high_clips = [clip for clip in corrected.clips if clip.track_id == "high"]
    assert any("HIGH CUE" in clip.text() for clip in high_clips)

    # The SCC event stream itself is untouched by the offset correction.
    low_stream = scan_scc_content((tmp_path / "low.scc").read_text(encoding="utf-8"))
    low_eoc = next(
        event for event in low_stream.events if event.semantic == "end_caption"
    )
    assert low_eoc.time_us == 5_000_000

    # A revised manifest carrying the corrected offset maps the same event to
    # the moved boundary and stamps the new offset on its provenance.
    revised_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    revised_data["tracks"][1]["offset_us"] = 1_500_000
    revised_manifest = Manifest.from_dict(revised_data, base_dir=tmp_path)
    revised_book = ReviewBook(revised_manifest, file_source=LocalFileSource(tmp_path))
    revised_window = revised_book.build_window(0, 10_000_000)
    assert 6_500_000 in _boundary_times(revised_window)
    occurrences = revised_book.find_text("LOW CUE", match="exact")
    assert len(occurrences) == 1
    occurrence = occurrences[0]
    assert occurrence.start_us == 6_500_000
    assert occurrence.source.local_time_us == 5_000_000
    assert occurrence.source.offset_us == 1_500_000


def test_tiled_windows_stitch_to_same_full_version(scenario):
    book: ReviewBook = scenario["book"]
    direct = book.build_window(0, 20_000_000)
    tiled = book.build_segment(0, 20_000_000, tile_us=2_000_000)

    def canonical(window: ReviewWindow):
        return [
            (
                segment.start_us,
                segment.end_us,
                segment.verdict,
                segment.authoritative_track_id,
                tuple((line.row, line.column, line.text) for line in segment.lines),
            )
            for segment in window.segments
        ]

    assert canonical(tiled) == canonical(direct)

    # Explicit stitching of independently requested windows is idempotent.
    w1 = book.build_window(0, 10_000_000)
    w2 = book.build_window(10_000_000, 20_000_000)
    stitched = stitch_windows([w1, w2])
    assert canonical(stitched) == canonical(direct)


def test_coalesce_merges_only_identical_state():
    from pycaption.review.model import WindowSegment

    def seg(start, end, verdict=CONTENT, track="t", text="x"):
        from pycaption.review.model import ReviewLine, SourceRef

        return WindowSegment(
            start_us=start,
            end_us=end,
            verdict=verdict,
            authoritative_track_id=track,
            lines=[
                ReviewLine(
                    row=14, column=0, text=text, source=SourceRef(track_id=track)
                )
            ]
            if verdict == CONTENT
            else [],
        )

    merged = coalesce_segments([seg(0, 100), seg(100, 200), seg(200, 300, text="y")])
    assert len(merged) == 2
    assert merged[0].start_us == 0 and merged[0].end_us == 200
    assert merged[1].start_us == 200 and merged[1].end_us == 300


# ---------------------------------------------------------------------------
# Reel-scoped reading / narrow intersections
# ---------------------------------------------------------------------------


def test_narrow_intersection_reads_only_overlapping_reels(tmp_path: Path):
    r1 = scc_document([(tc(1, 0), [RCL, R14_PLAIN] + encode_words("REEL ONE") + [EOC])])
    r2 = scc_document(
        [(tc(1, 0), [RCL, R14_PLAIN] + encode_words("REEL TWO LATER") + [EOC])]
    )
    (tmp_path / "r1.scc").write_text(r1, encoding="utf-8")
    (tmp_path / "r2.scc").write_text(r2, encoding="utf-8")
    manifest = Manifest.from_dict(
        {
            "manifest_id": "reel-skip",
            "tracks": [
                {
                    "track_id": "multi-reel",
                    "priority": 1,
                    "coverage": [{"start_us": 0, "end_us": 200_000_000}],
                    "reels": [
                        {
                            "reel_id": "r1",
                            "path": "r1.scc",
                            "coverage_us": [0, 100_000_000],
                        },
                        {
                            "reel_id": "r2",
                            "path": "r2.scc",
                            "coverage_us": [100_000_000, 200_000_000],
                        },
                    ],
                }
            ],
        },
        base_dir=tmp_path,
    )
    source = LocalFileSource(tmp_path)
    book = ReviewBook(manifest, file_source=source)

    # Very narrow request inside the first reel's coverage.
    window = book.build_window(50_000_000, 50_100_000)
    assert any(path.endswith("r1.scc") for path in book.read_paths)
    assert not any(path.endswith("r2.scc") for path in book.read_paths)
    assert "REEL TWO LATER" not in window.to_json()

    # A narrow request inside the later reel reads that reel and not r1.
    book2 = ReviewBook(manifest, file_source=LocalFileSource(tmp_path))
    window2 = book2.build_window(150_000_000, 150_050_000)
    assert any(path.endswith("r2.scc") for path in book2.read_paths)
    assert not any(path.endswith("r1.scc") for path in book2.read_paths)
    assert "REEL TWO LATER" in window2.to_json()


def test_manifest_requires_tracks_and_parses_times():
    with pytest.raises(ValueError):
        Manifest.from_dict({"manifest_id": "empty", "tracks": []})
    assert TimeRange(1, 2).intersection(TimeRange(2, 3)) is None
    from pycaption.review.timeutils import parse_time

    assert parse_time("1.5s") == 1_500_000
    assert parse_time("250ms") == 250_000
    assert parse_time("00:00:07;00") == 7_000_000
    assert parse_time(123) == 123
    assert parse_time(1.5) == 1_500_000


def test_build_review_window_convenience_writes_artifacts(scenario, tmp_path):
    window = build_review_window(
        scenario["paths"]["manifest"],
        "7s",
        "20s",
        output_dir=tmp_path / "convenience",
    )
    assert isinstance(window, ReviewWindow)
    assert (tmp_path / "convenience" / "review-window.html").exists()
    assert (tmp_path / "convenience" / "review-window.json").exists()


def test_cli_build_json_stdout_is_pure_json(scenario, tmp_path, capsys):
    manifest = scenario["paths"]["manifest"]
    out_dir = tmp_path / "json-cli"
    rc = cli_main(
        [
            "build",
            str(manifest),
            "--start",
            "7s",
            "--end",
            "20s",
            "--out",
            str(out_dir),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["manifest_id"] == "GSB1109-PERSONAL-62374-scenario"
    assert payload["segments"]
    assert (out_dir / "review-window.html").exists()
