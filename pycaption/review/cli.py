"""Command line interface for the SCC review-window subsystem.

Examples
--------
Build a reopenable window from a delivery manifest::

    python -m pycaption.review build manifest.json --start 6s --end 20s --out review-out

Locate identical text across tracks/regions::

    python -m pycaption.review find manifest.json --text "重合字幕" --json

Read a saved window back and export its clips to SRT::

    python -m pycaption.review readback review-out/review-window.json
    python -m pycaption.review export review-window.json --format srt -o clips.srt
"""

from __future__ import annotations

import argparse
import json
import sys

from pathlib import Path

from .artifacts import export_srt, write_window_artifacts
from .engine import ReviewBook
from .model import read_review_window
from .timeutils import format_clock, parse_time


def _parse_offset_pair(value: str) -> tuple[str, int]:
    if "=" not in value:
        raise argparse.ArgumentTypeError(
            f"Offset must be TRACK=TIME (e.g. high-review=1.5s), got {value!r}"
        )
    track_id, raw_time = value.split("=", 1)
    return track_id.strip(), parse_time(raw_time.strip())


def _add_time_argument(parser: argparse.ArgumentParser, name: str) -> None:
    parser.add_argument(
        f"--{name}",
        dest=name.replace("-", "_"),
        default=None,
        help=(
            "Time in microseconds (int), seconds (bare number or '12.5s'), "
            "milliseconds ('250ms'), or SCC timecode ('00:00:12:15')."
        ),
    )


def _cmd_build(args: argparse.Namespace) -> int:
    offsets = dict(args.offset or [])
    start = parse_time(args.start) if args.start is not None else None
    end = parse_time(args.end) if args.end is not None else None

    book = ReviewBook.load(args.manifest, include_original=args.include_original)
    if args.tile:
        window = book.build_segment(
            start if start is not None else book.manifest.full_range().start_us,
            end if end is not None else book.manifest.full_range().end_us,
            tile_us=parse_time(args.tile),
            offset_overrides=offsets or None,
        )
    else:
        window = book.build_window(start, end, offset_overrides=offsets or None)

    out_dir = Path(args.out)
    paths = write_window_artifacts(
        window,
        out_dir,
        stem=args.stem,
        write_html=not args.no_html,
        write_json=not args.no_json,
    )

    if args.json:
        # Machine-friendly: stdout is only the window JSON; the artifacts
        # were still written to --out.
        print(json.dumps(window.to_dict(), ensure_ascii=False, indent=2))
        return 0

    counts = window.verdict_counts()
    print(f"Manifest      : {window.manifest_id}")
    print(
        f"Window        : {format_clock(window.start_us)} -> "
        f"{format_clock(window.end_us)} ({len(window.segments)} segments, "
        f"{len(window.clips)} clips)"
    )
    print(
        "Verdicts      : "
        f"content={counts['content']} active_clear={counts['active_clear']} "
        f"missing={counts['missing_material']}"
    )
    print(f"Clear audits  : {len(window.clear_audits)}")
    print(f"Reels read    : {len(window.read_paths)}")
    for path in window.read_paths:
        print(f"  - {path}")
    for kind, path in paths.items():
        print(f"Artifact {kind:4s}: {path}")
    return 0


def _cmd_find(args: argparse.Namespace) -> int:
    book = ReviewBook.load(args.manifest, include_original=args.include_original)
    start = parse_time(args.start) if args.start is not None else None
    end = parse_time(args.end) if args.end is not None else None
    occurrences = book.find_text(
        args.text, start, end, match="exact" if args.exact else "contains"
    )
    if args.json:
        print(
            json.dumps(
                [occ.to_dict() for occ in occurrences], ensure_ascii=False, indent=2
            )
        )
    else:
        if not occurrences:
            print(f"No occurrence of {args.text!r}")
            return 1
        for occ in occurrences:
            source = occ.source.short() if occ.source else ""
            print(
                f"{format_clock(occ.start_us)} {occ.track_id} "
                f"R{occ.row}C{occ.column} [{occ.reel_id}] {occ.text!r} "
                f"-- {source}"
            )
    return 0


def _cmd_readback(args: argparse.Namespace) -> int:
    window = read_review_window(args.window)
    if args.json:
        print(json.dumps(window.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(f"Manifest : {window.manifest_id}")
    print(
        f"Window   : {format_clock(window.start_us)} -> {format_clock(window.end_us)}"
    )
    for segment in window.segments:
        preview = " / ".join(
            line.trimmed_text() for line in segment.lines if line.trimmed_text()
        )
        print(
            f"  {segment.segment_id or '-'} {format_clock(segment.start_us)} "
            f"{segment.verdict:16s} {segment.authoritative_track_id or '-':16s} "
            f"{preview[:80]}"
        )
    print(f"Clips ({len(window.clips)}):")
    for clip in window.clips:
        print(
            f"  {clip.clip_id} {clip.track_id} {format_clock(clip.start_us)} "
            f"-> {format_clock(clip.end_us)} :: {clip.text()[:80]!r}"
        )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    window = read_review_window(args.window)
    if args.format == "srt":
        output = export_srt(window)
    else:
        print(f"Unsupported export format: {args.format}", file=sys.stderr)
        return 2
    out_path = Path(args.out) if args.out else Path("review-clips.srt")
    out_path.write_text(output, encoding="utf-8")
    print(f"Wrote {len(window.clips)} clips to {out_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pycaption.review",
        description="Build and inspect reopenable SCC review windows.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="Assemble a review window from a manifest")
    build.add_argument("manifest", help="Path to the inbound manifest JSON")
    _add_time_argument(build, "start")
    _add_time_argument(build, "end")
    build.add_argument("--out", default="review-window-out", help="Output directory")
    build.add_argument("--stem", default="review-window", help="Artifact file stem")
    build.add_argument(
        "--offset",
        action="append",
        type=_parse_offset_pair,
        default=[],
        metavar="TRACK=TIME",
        help="Corrected program offset for a track (repeatable)",
    )
    build.add_argument(
        "--tile",
        default=None,
        help="Tile the segment into windows of this duration and stitch",
    )
    build.add_argument(
        "--include-original",
        action="store_true",
        help="Also load tracks with role 'original' (excluded by default)",
    )
    build.add_argument(
        "--no-html", action="store_true", help="Do not write the HTML window"
    )
    build.add_argument(
        "--no-json", action="store_true", help="Do not write the JSON bundle"
    )
    build.add_argument(
        "--json", action="store_true", help="Also print the full window JSON"
    )
    build.set_defaults(func=_cmd_build)

    find = sub.add_parser("find", help="Find text on its actual track/region")
    find.add_argument("manifest", help="Path to the inbound manifest JSON")
    find.add_argument("--text", required=True, help="Text to locate")
    _add_time_argument(find, "start")
    _add_time_argument(find, "end")
    find.add_argument(
        "--exact", action="store_true", help="Exact line equality instead of substring"
    )
    find.add_argument("--include-original", action="store_true")
    find.add_argument("--json", action="store_true")
    find.set_defaults(func=_cmd_find)

    readback = sub.add_parser("readback", help="Read a saved review-window JSON back")
    readback.add_argument("window", help="Path to review-window.json")
    readback.add_argument("--json", action="store_true")
    readback.set_defaults(func=_cmd_readback)

    export = sub.add_parser("export", help="Export read-back clips to another format")
    export.add_argument("window", help="Path to review-window.json")
    export.add_argument("--format", choices=["srt"], default="srt")
    export.add_argument("--out", default=None, help="Output file path")
    export.set_defaults(func=_cmd_export)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
