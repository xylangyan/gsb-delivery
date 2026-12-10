# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""Command line interface for physical-volume replay diagnostics."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .engine import continuation_decision, select_windows
from .report import build_bundle, render_text, write_json, write_text
from .scanner import scan_manifest
from .spec import load_spec

if TYPE_CHECKING:
    from collections.abc import Sequence


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m rosbags.replay',
        description=(
            'Reopen physical rosbag volumes, replay approved windows through the '
            'real readers and produce auditable divergence diagnostics.'
        ),
    )
    parser.add_argument('spec', type=Path, help='Path to the replay job JSON spec.')
    parser.add_argument(
        '--json-out',
        type=Path,
        required=True,
        help='Destination path for the machine-readable JSON bundle.',
    )
    parser.add_argument(
        '--text-out',
        type=Path,
        required=True,
        help='Destination path for the human-readable text diagnosis.',
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the replay diagnostic job and write both reports."""
    args = _build_parser().parse_args(argv)
    spec = load_spec(args.spec)

    origins, scan_events = scan_manifest(iter(spec.sources))
    prefetch_rules = [(name, rule.shifts, rule.budget) for name, rule in spec.prefetch.items()]
    usable, all_results = select_windows(
        origins,
        spec.windows,
        prefetch_rules=prefetch_rules,
    )

    decisions = [
        continuation_decision(origins, window, prefix)
        for window in spec.windows
        for prefix in spec.prefixes
        if prefix.shift in window.shift_topics
    ]

    bundle = build_bundle(origins, spec.windows, all_results, decisions, scan_events)
    bundle['usable_windows_ranked'] = [
        {
            'name': result.window.name,
            'coverage_count': result.coverage_count,
            'offered_count': result.offered_count,
        }
        for result in usable
    ]
    write_json(bundle, args.json_out)
    write_text(args.text_out, origins, all_results, decisions)

    text = render_text(origins, all_results, decisions)
    sys.stdout.write(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
