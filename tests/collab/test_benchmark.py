# Copyright (C) 2012-2025 Ben Kurtovic <ben.kurtovic@gmail.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Large-scale performance and memory tests on a 300,000-section manual.

These tests are marked ``slow`` because they parse and hold a very large
document. Run them explicitly with ``pytest -m slow``; the default suite
deselects them.
"""

from __future__ import annotations

import statistics
import time
import tracemalloc

import pytest

from mwparserfromhell import parse
from mwparserfromhell.collab import AppendRequest, CollabService

from .conftest import build_manual

SECTION_COUNT = 300_000
INCREMENTAL_PEAK_LIMIT_MIB = 48.0
SPEEDUP_REQUIRED = 5.0


@pytest.mark.slow
def test_local_request_is_faster_than_full_reparse():
    text = build_manual(SECTION_COUNT)
    service = CollabService(text)

    full_samples = []
    for _ in range(3):
        start = time.perf_counter()
        parse(text)
        full_samples.append(time.perf_counter() - start)
    full_median = statistics.median(full_samples)

    positions = [
        int(SECTION_COUNT * fraction)
        for fraction in (0.05, 0.2, 0.35, 0.5, 0.65, 0.8, 0.95)
    ]
    local_samples = []
    sequence = 0
    for _ in range(5):
        for section_index in positions:
            view = service.open_section(
                f"client-{sequence % 12}", f"Section {section_index}"
            )
            start = time.perf_counter()
            service.submit(
                AppendRequest(
                    request_id=f"bench-{sequence}",
                    client_id=f"client-{sequence % 12}",
                    grant=view.grant,
                    base_revision=service.revision,
                    text=f"local note {sequence}\n",
                )
            )
            local_samples.append(time.perf_counter() - start)
            sequence += 1
    local_median = statistics.median(local_samples)

    speedup = full_median / local_median
    assert speedup > SPEEDUP_REQUIRED, (
        f"local request only {speedup:.1f}x faster than full re-parse"
    )


@pytest.mark.slow
def test_incremental_peak_memory_within_budget():
    text = build_manual(SECTION_COUNT)
    service = CollabService(text)

    tracemalloc.start()
    try:
        # Baseline includes the parsed tree and the heading index.
        tracemalloc.reset_peak()
        baseline_peak = tracemalloc.get_traced_memory()[1]
        sequence = 0
        for fraction in (0.1, 0.3, 0.5, 0.7, 0.9):
            section_index = int(SECTION_COUNT * fraction)
            view = service.open_section(
                f"client-{sequence}", f"Section {section_index}"
            )
            service.submit(
                AppendRequest(
                    request_id=f"mem-{sequence}",
                    client_id=f"client-{sequence}",
                    grant=view.grant,
                    base_revision=service.revision,
                    text=f"memory note {sequence}\n",
                )
            )
            sequence += 1
        observed_peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    incremental_mib = (observed_peak - baseline_peak) / 1048576
    assert incremental_mib < INCREMENTAL_PEAK_LIMIT_MIB, (
        f"incremental peak {incremental_mib:.1f} MiB exceeds budget"
    )


@pytest.mark.slow
def test_interleaved_edits_on_full_manual_remain_consistent():
    text = build_manual(SECTION_COUNT)
    service = CollabService(text)
    client_count = 16

    for sequence in range(client_count):
        section_index = (sequence * 17_041) % SECTION_COUNT
        view = service.open_section(
            f"client-{sequence}", f"Section {section_index}"
        )
        service.submit(
            AppendRequest(
                request_id=f"interleave-{sequence}",
                client_id=f"client-{sequence}",
                grant=view.grant,
                base_revision=service.revision,
                text=f"interleaved note {sequence}\n",
            )
        )

    assert service.revision == client_count
    rendered = service.document_text()
    # The authoritative text round-trips through a fresh full re-parse.
    assert str(parse(rendered)) == rendered
    for sequence in range(client_count):
        assert rendered.count(f"interleaved note {sequence}\n") == 1
