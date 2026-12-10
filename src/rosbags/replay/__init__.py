# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""Physical-volume replay diagnostics.

Reopen source volumes from disk, replay approved viewing windows through the
shipped rosbag readers, and produce auditable diagnoses of the first
divergence, prefetch-vs-delivery counts, coverage and report continuation.

"""

from .engine import (
    CommittedPrefix,
    canonical_stream,
    continuation_decision,
    evaluate_window,
    replay_shift,
    select_windows,
)
from .model import (
    Divergence,
    DivergenceKind,
    Format,
    Occurrence,
    Origin,
    PrefixDecision,
    ReadEvent,
    ShiftResult,
    Window,
    WindowResult,
)
from .report import build_bundle, render_text, write_json, write_text
from .scanner import scan_manifest, scan_volume

__all__ = [
    'CommittedPrefix',
    'Divergence',
    'DivergenceKind',
    'Format',
    'Occurrence',
    'Origin',
    'PrefixDecision',
    'ReadEvent',
    'ShiftResult',
    'Window',
    'WindowResult',
    'build_bundle',
    'canonical_stream',
    'continuation_decision',
    'evaluate_window',
    'render_text',
    'replay_shift',
    'scan_manifest',
    'scan_volume',
    'select_windows',
    'write_json',
    'write_text',
]
