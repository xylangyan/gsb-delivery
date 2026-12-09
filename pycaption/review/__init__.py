"""SCC review-window subsystem (SCC 审阅窗口 / 审阅本).

Assembles overlapping SCC review tracks from an inbound delivery manifest
(来件清单) into a reopenable window with the actual text, screen position,
style and original-track provenance of every line.

Main entry points
-----------------
* :func:`build_review_window` -- one-call build (and optional artifact write).
* :class:`ReviewBook` -- load a manifest and build queries / search text.
* :class:`Manifest` / :meth:`Manifest.load` -- the delivery list model.
* :func:`read_review_window` -- read a saved ``review-window.json`` back.
* :func:`render_review_html` / :func:`write_window_artifacts` -- the
  reopenable HTML + JSON artifacts.

Command line::

    python -m pycaption.review build manifest.json -s 6s -e 20s -o out/
"""

from .artifacts import (
    export_srt,
    render_review_html,
    window_to_caption_set,
    write_window_artifacts,
)
from .engine import (
    LocalFileSource,
    ReviewBook,
    build_review_window,
    coalesce_segments,
    stitch_windows,
)
from .manifest import Manifest, ReelSpec, TrackSpec, merge_ranges, subtract_range
from .model import (
    ACTIVE_CLEAR,
    CONTENT,
    MISSING_MATERIAL,
    SCHEMA_VERSION,
    ClearAudit,
    CoverageInterval,
    ReviewClip,
    ReviewLine,
    ReviewWindow,
    SourceRef,
    Style,
    TextOccurrence,
    TimeRange,
    WindowSegment,
    read_review_window,
)
from .replay import TrackReplay
from .scc_scan import SccEvent, SccStream, scan_scc_content, scan_scc_file
from .timeutils import format_clock, format_timecode, parse_time


__all__ = [
    "ACTIVE_CLEAR",
    "CONTENT",
    "MISSING_MATERIAL",
    "SCHEMA_VERSION",
    "ClearAudit",
    "CoverageInterval",
    "LocalFileSource",
    "Manifest",
    "ReelSpec",
    "ReviewBook",
    "ReviewClip",
    "ReviewLine",
    "ReviewWindow",
    "SccEvent",
    "SccStream",
    "SourceRef",
    "Style",
    "TextOccurrence",
    "TimeRange",
    "TrackReplay",
    "TrackSpec",
    "WindowSegment",
    "build_review_window",
    "coalesce_segments",
    "export_srt",
    "format_clock",
    "format_timecode",
    "merge_ranges",
    "parse_time",
    "read_review_window",
    "render_review_html",
    "scan_scc_content",
    "scan_scc_file",
    "stitch_windows",
    "subtract_range",
    "window_to_caption_set",
    "write_window_artifacts",
]

__version__ = "1.0.0"
