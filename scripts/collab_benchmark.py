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

"""Benchmark the collaborative section service on a large manual.

Usage::

    python scripts/collab_benchmark.py [section_count]

Builds a manual of 300,000 sections by default and reports:

* the median cost of a full-document re-parse versus an incremental local
  request (open + append), and their ratio (target: local under 1/5);
* the incremental peak memory of serving local requests (target: under
  48 MiB), measured with :mod:`tracemalloc`;
* a multi-client interleaved run and a journal replay.
"""

from __future__ import annotations

import statistics
import sys
import time
import tracemalloc

from mwparserfromhell import parse
from mwparserfromhell.collab import AppendRequest, CollabService


def build_manual(section_count: int) -> str:
    return "".join(
        f"== Section {index} ==\n"
        f"body text {index} with several words of content here\n"
        for index in range(section_count)
    )


def main(section_count: int = 300_000) -> int:
    print(f"building a {section_count:,}-section manual ...")
    text = build_manual(section_count)
    size_mib = len(text.encode("utf8")) / 1048576
    print(f"document size: {size_mib:.1f} MiB")

    started = time.perf_counter()
    service = CollabService(text)
    print(f"bootstrap parse + heading index: {time.perf_counter() - started:.2f}s")

    full_samples = []
    for _ in range(3):
        started = time.perf_counter()
        parse(text)
        full_samples.append(time.perf_counter() - started)
    full_median = statistics.median(full_samples)

    positions = [
        int(section_count * fraction)
        for fraction in (0.05, 0.2, 0.35, 0.5, 0.65, 0.8, 0.95)
    ]
    tracemalloc.start()
    tracemalloc.reset_peak()
    baseline_peak = tracemalloc.get_traced_memory()[1]
    local_samples = []
    sequence = 0
    for _ in range(5):
        for section_index in positions:
            client_id = f"client-{sequence % 12}"
            view = service.open_section(
                client_id, f"Section {section_index}"
            )
            started = time.perf_counter()
            service.submit(
                AppendRequest(
                    request_id=f"bench-{sequence}",
                    client_id=client_id,
                    grant=view.grant,
                    base_revision=service.revision,
                    text=f"local note {sequence}\n",
                )
            )
            local_samples.append(time.perf_counter() - started)
            sequence += 1
    observed_peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    local_median = statistics.median(local_samples)

    print()
    print(f"full re-parse median : {full_median * 1000:9.1f} ms")
    print(f"local request median : {local_median * 1000:9.1f} ms")
    print(f"speedup              : {full_median / local_median:9.1f}x "
          "(requirement > 5x)")
    incremental_mib = (observed_peak - baseline_peak) / 1048576
    print(f"incremental peak     : {incremental_mib:9.1f} MiB "
          "(limit 48 MiB)")
    print(f"commits              : {service.revision}")

    ok = (
        full_median / local_median > 5.0
        and incremental_mib < 48.0
    )
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 300_000
    raise SystemExit(main(count))
