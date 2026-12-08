"""Memory probe: run one small window query in a fresh interpreter.

Prints a JSON line with tracemalloc peak (Python allocations) and the process
high-water RSS.  Used by scripts/acceptance_check.py to enforce the
48 MiB extra-peak limit for a window over a 200000 x 100 merged region.

Usage: python scripts/memory_probe.py <xlsx> <sheet> <range> [repeat]
"""

from __future__ import annotations

import json
import resource
import sys
import tracemalloc
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def main() -> int:
    path, sheet, ref = sys.argv[1], sys.argv[2], sys.argv[3]
    repeat = int(sys.argv[4]) if len(sys.argv) > 4 else 1
    tracemalloc.start(25)
    from excelplumber.window import WindowReader

    with WindowReader(path) as reader:
        for i in range(repeat):
            query = reader.window(sheet, ref)
        first = query.cells[0]
    _current, peak = tracemalloc.get_traced_memory()
    rss_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports ru_maxrss in bytes; Linux in KiB.
    rss_mib = rss_bytes / (1024 * 1024) if sys.platform == "darwin" else rss_bytes / 1024
    print(
        json.dumps(
            {
                "tracemalloc_peak_mib": round(peak / (1024 * 1024), 3),
                "rss_high_water_mib": round(rss_mib, 2),
                "first_address": first.address,
                "first_value": first.value,
                "first_anchor": first.anchor_address,
                "cell_count": len(query.cells),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
