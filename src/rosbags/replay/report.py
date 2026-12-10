# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""Serialize physical manifests, window results and diagnostics.

Two artifacts are produced:

- a JSON bundle containing hashes, physical identities, coverage, divergence
  details and the complete read-event log, suitable for programmatic review;
- a plain text diagnosis that highlights the first divergence per window and
  distinguishes truly delivered previews from prefetch-only probes.

Both are generated from read events and physical manifests, not from timestamp
summaries.

"""

from __future__ import annotations

import json
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Collection

    from .model import (
        Divergence,
        Origin,
        PrefixDecision,
        ReadEvent,
        ShiftResult,
        Window,
        WindowResult,
    )


def _native(obj: object) -> object:
    """Recursively convert named tuples, enums and paths to JSON-native data."""
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, tuple) and hasattr(obj, '_asdict'):
        return {key: _native(value) for key, value in obj._asdict().items()}
    if isinstance(obj, dict):
        return {key: _native(value) for key, value in obj.items()}
    if isinstance(obj, list | tuple):
        return [_native(value) for value in obj]
    return obj


def build_bundle(
    origins: Collection[Origin],
    windows: Collection[Window],
    results: Collection[WindowResult],
    prefix_decisions: Collection[PrefixDecision],
    scan_events: Collection[ReadEvent],
) -> dict[str, object]:
    """Assemble the complete auditable diagnostic bundle."""
    return cast(
        'dict[str, object]',
        _native(
            {
                'schema_version': 1,
                'origins': list(origins),
                'windows': list(windows),
                'window_results': list(results),
                'prefix_decisions': list(prefix_decisions),
                'read_events': list(scan_events),
            },
        ),
    )


def write_json(bundle: dict[str, object], path: Path) -> None:
    """Write the diagnostic bundle as pretty-printed JSON."""
    path.write_text(json.dumps(bundle, indent=2, sort_keys=True))


def _format_divergence(divergence: Divergence | None) -> str:
    if divergence is None:
        return '    no divergence: observed stream matches physical truth'
    if divergence.kind.value == 'error':
        return (
            f'    ERROR after {divergence.output_index} delivered records on shift '
            f'{divergence.shift!r}; next expected origin={divergence.expected_origin_id} '
            f'physical={divergence.expected_physical_no} '
            f'topic={divergence.expected_topic!r} t={divergence.expected_timestamp}\n'
            f'    detail: {divergence.detail}'
        )
    return (
        f'    FIRST DIVERGENCE at output position {divergence.output_index} '
        f'on shift {divergence.shift!r}\n'
        f'      expected origin={divergence.expected_origin_id} '
        f'physical={divergence.expected_physical_no} '
        f'topic={divergence.expected_topic!r} t={divergence.expected_timestamp}\n'
        f'      observed origin={divergence.observed_origin_id} '
        f'physical={divergence.observed_physical_no} '
        f'topic={divergence.observed_topic!r} t={divergence.observed_timestamp}\n'
        f'      detail: {divergence.detail}'
    )


def _origin_line(origin: Origin) -> str:
    return (
        f'- {origin.origin_id} order={origin.order} format={origin.fmt.value} '
        f'indexed={origin.indexed} occurrences={len(origin.occurrences)} '
        f'size={origin.size} sha256={origin.file_sha256[:16]}...'
    )


def _prefetch_lines(events: Collection[ReadEvent]) -> list[str]:
    return [
        f'      prefetch-only: origin={event.origin_id} '
        f'physical={event.physical_no} topic={event.topic!r} t={event.timestamp}'
        for event in events
        if event.kind == 'reader_yield' and event.detail == 'prefetch'
    ]


def _shift_lines(shift_result: ShiftResult) -> list[str]:
    lines = [
        f'  shift {shift_result.shift!r}: completed={shift_result.completed} '
        f'delivered={shift_result.delivered_count} '
        f'prefetched_only={shift_result.prefetched_count}',
    ]
    if shift_result.error:
        lines.append(f'    reader error: {shift_result.error}')
    lines.append(_format_divergence(shift_result.divergence))
    lines.extend(_prefetch_lines(shift_result.events))
    return lines


def _window_lines(result: WindowResult) -> list[str]:
    window = result.window
    lines = [
        f'window {window.name!r} [{window.start}, {window.stop}) '
        f'complete_for_all_shifts={result.complete_for_all_shifts} '
        f'offered={result.offered_count} whole-volume-covered={result.coverage_count}',
    ]
    for shift_result in result.shift_results:
        lines.extend(_shift_lines(shift_result))
    lines.append('')
    return lines


def _decision_lines(decision: PrefixDecision) -> list[str]:
    verdict = 'continue existing report' if decision.continuable else 'open new version'
    return [
        f'- window {decision.window_name!r} report={decision.report_id!r}: {verdict} '
        f'(matched prefix={decision.matched_prefix_len})',
        f'  reason: {decision.reason}',
    ]


def render_text(
    origins: Collection[Origin],
    results: Collection[WindowResult],
    prefix_decisions: Collection[PrefixDecision],
) -> str:
    """Render the human-readable diagnosis."""
    lines: list[str] = [
        'Physical volume manifest (reopened from disk)',
        '=' * 44,
    ]
    lines.extend(_origin_line(origin) for origin in origins)
    lines.extend(
        [
            '',
            'Window diagnosis',
            '=' * 44,
        ],
    )
    for result in results:
        lines.extend(_window_lines(result))

    lines.extend(
        [
            'Report continuation decisions',
            '=' * 44,
        ],
    )
    for decision in prefix_decisions:
        lines.extend(_decision_lines(decision))
    return '\n'.join(lines) + '\n'


def write_text(
    path: Path,
    origins: Collection[Origin],
    results: Collection[WindowResult],
    prefix_decisions: Collection[PrefixDecision],
) -> None:
    """Write the human-readable diagnosis to disk."""
    path.write_text(render_text(origins, results, prefix_decisions))
