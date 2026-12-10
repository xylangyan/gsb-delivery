# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""Load replay job specifications from JSON."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, NamedTuple

from .engine import CommittedPrefix
from .model import Window

if TYPE_CHECKING:
    from pathlib import Path


class PrefetchRule(NamedTuple):
    """Per-window prefetch declaration."""

    shifts: tuple[str, ...]
    budget: int | None


class JobSpec(NamedTuple):
    """Complete replay job specification."""

    base_dir: Path
    sources: tuple[tuple[str, Path], ...]
    windows: tuple[Window, ...]
    prefixes: tuple[CommittedPrefix, ...]
    prefetch: dict[str, PrefetchRule]


def load_spec(path: Path) -> JobSpec:
    """Parse and validate a replay job specification file."""
    data = json.loads(path.read_text())
    base_dir = path.parent

    sources = tuple(
        (entry['origin_id'], (base_dir / entry['path']).resolve()) for entry in data['sources']
    )
    seen_ids: set[str] = set()
    for origin_id, source_path in sources:
        if origin_id in seen_ids:
            msg = f'Duplicate source origin id {origin_id!r}.'
            raise ValueError(msg)
        seen_ids.add(origin_id)
        if not source_path.exists():
            msg = f'Source volume {source_path} does not exist.'
            raise ValueError(msg)

    windows = tuple(
        Window(
            entry['name'],
            int(entry['start']),
            int(entry['stop']),
            {shift: tuple(topics) for shift, topics in entry['shift_topics'].items()},
        )
        for entry in data['windows']
    )

    prefixes = tuple(
        CommittedPrefix(
            entry['report_id'],
            entry['shift'],
            tuple((origin_id, int(physical_no)) for origin_id, physical_no in entry['identities']),
        )
        for entry in data.get('prefixes', ())
    )

    prefetch = {
        name: PrefetchRule(
            tuple(rule.get('shifts', ())),
            rule.get('budget'),
        )
        for name, rule in data.get('prefetch', {}).items()
    }

    return JobSpec(base_dir, sources, windows, prefixes, prefetch)
