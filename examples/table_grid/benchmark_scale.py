#!/usr/bin/env python3
"""Real-world gate check for the table-grid handover requirements.

Generates several wide table groups spanning hundreds of thousands of
logical cells, builds the page index once, then exercises the exact
handover pattern from the task:

  * a few rows/columns small windows, queried in scattered orders;
  * repeated point queries;
  * query-phase new peak memory must stay under 48 MiB;
  * small-window reorganization must be at least 4x faster than
    reorganizing the whole table on every query;
  * every logical coordinate is checked against a brute-force oracle.

Run from the repository root:

    .venv/bin/python examples/table_grid/benchmark_scale.py

The script exits non-zero if any gate fails.
"""

import gc
import sys
import time
import tracemalloc
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(REPO_ROOT))

from html2text.table_grid import (  # noqa: E402
    ORIGIN,
    TableGrid,
    TablePage,
)

GROUPS = 3
ROWS = 700
COLS = 200
MEMORY_LIMIT_MIB = 48
SPEEDUP_MIN = 4.0
PLAIN = lambda inner: inner  # noqa: E731


def build_specs():
    groups = []
    for gi in range(GROUPS):
        spec = []
        skip = 0
        for r in range(ROWS):
            if r % 23 == 0 and r + 3 <= ROWS:
                row = [(f"SPAN-g{gi}-r{r}", 3, 1)]
                row.extend((f"c{gi}-{r}-{c}", 1, 1) for c in range(1, COLS))
                skip = 2
            elif skip > 0:
                skip -= 1
                row = [(f"c{gi}-{r}-{c}", 1, 1) for c in range(1, COLS)]
            else:
                row = [(f"c{gi}-{r}-{c}", 1, 1) for c in range(COLS)]
            spec.append(row)
        spec.append([(f"GROUP-END-{gi}", 1, COLS)])
        groups.append(spec)
    return groups


def spec_to_html(group_specs):
    parts = ["<html><body>"]
    for gi, rows in enumerate(group_specs):
        parts.append(f'<table id="g{gi}">')
        for row in rows:
            parts.append("<tr>")
            for text, rowspan, colspan in row:
                attrs = ""
                if rowspan > 1:
                    attrs += f' rowspan="{rowspan}"'
                if colspan > 1:
                    attrs += f' colspan="{colspan}"'
                parts.append(f"<td{attrs}>{text}</td>")
            parts.append("</tr>")
        parts.append("</table>")
    parts.append("</body></html>")
    return "".join(parts)


def reference(spec_rows):
    occupied = set()
    origins = {}
    for r, row in enumerate(spec_rows):
        c = 0
        for text, rowspan, colspan in row:
            while (r, c) in occupied:
                c += 1
            origins[(r, c)] = (text, rowspan, colspan)
            for dr in range(rowspan):
                for dc in range(colspan):
                    occupied.add((r + dr, c + dc))
            c += colspan
    owner_text = {}
    owner_origin = {}
    for (r, c), (text, rowspan, colspan) in origins.items():
        for dr in range(rowspan):
            for dc in range(colspan):
                owner_text[(r + dr, c + dc)] = text
                owner_origin[(r + dr, c + dc)] = (r, c)
    return owner_text, owner_origin


def main():
    specs = build_specs()
    html = spec_to_html(specs)
    logical_total = GROUPS * (ROWS + 1) * COLS
    print(
        f"generated {GROUPS} groups, {logical_total:,} logical cells, "
        f"HTML {len(html) / 1024 / 1024:.1f} MiB"
    )

    build_started = time.perf_counter()
    page = TablePage.from_html(html, cell_converter=PLAIN)
    build_seconds = time.perf_counter() - build_started
    print(
        f"index built once in {build_seconds:.2f}s "
        f"({sum(len(g._texts) for g in page.tables):,} origin cells)"
    )

    failures = []

    # --- full coordinate coverage against the oracle ---------------------
    checked = 0
    for gi, grid in enumerate(page.tables):
        owner_text, owner_origin = reference(specs[gi])
        for r in range(grid.nrows):
            for c in range(grid.ncols):
                checked += 1
                cell_id = grid._owners[r * grid.ncols + c]
                if (r, c) in owner_text:
                    if cell_id < 0 or grid._texts[cell_id] != owner_text[(r, c)]:
                        failures.append(f"mismatch g{gi} ({r},{c})")
                    elif (
                        grid._origin_row[cell_id],
                        grid._origin_col[cell_id],
                    ) != owner_origin[(r, c)]:
                        failures.append(f"origin mismatch g{gi} ({r},{c})")
                elif cell_id >= 0:
                    failures.append(f"unexpected cell g{gi} ({r},{c})")
    print(
        f"coordinate coverage checked: {checked:,} "
        f"-> {'OK' if not failures else 'FAIL'}"
    )
    if failures:
        print("first failures:", failures[:5])

    # --- query-phase memory gate -----------------------------------------
    gc.collect()
    tracemalloc.start()
    query_started = time.perf_counter()
    for index in range(24):
        table = index % GROUPS
        row_start = (index * 37) % (ROWS - 10)
        col_start = (index * 13) % (COLS - 12)
        window = page.window(table, row_start, col_start, height=5, width=8)
        window.markdown()
        for point_index in range(10):
            page.point(
                table,
                (index * 7 + point_index * 13) % (ROWS + 1),
                (index * 11 + point_index * 17) % COLS,
            )
    query_seconds = time.perf_counter() - query_started
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    peak_mib = peak / 1024 / 1024
    memory_ok = peak_mib < MEMORY_LIMIT_MIB
    print(
        f"query workload (24 windows + 240 point queries) in "
        f"{query_seconds * 1000:.1f}ms; tracemalloc peak new allocations "
        f"= {peak_mib:.2f} MiB (limit {MEMORY_LIMIT_MIB} MiB) "
        f"-> {'PASS' if memory_ok else 'FAIL'}"
    )
    if not memory_ok:
        failures.append(f"memory peak {peak_mib:.1f} MiB >= 48 MiB")

    # --- speed gate: windows vs full rebuild per query --------------------
    grid = page.tables[0]
    group_html = html[grid.source_start : grid.source_end]
    window_specs = [
        ((index * 53) % (ROWS - 20), (index * 29) % (COLS - 20)) for index in range(12)
    ]
    grid.window(0, 0, height=6, width=9).markdown()

    started = time.perf_counter()
    for row_start, col_start in window_specs:
        grid.window(row_start, col_start, height=6, width=9).markdown()
    window_seconds = time.perf_counter() - started

    started = time.perf_counter()
    full_chars = 0
    for _row_start, _col_start in window_specs:
        rebuilt = TableGrid.from_html(group_html, cell_converter=PLAIN)
        full_chars = len(rebuilt.render_markdown())
    full_seconds = time.perf_counter() - started

    speedup = full_seconds / window_seconds
    speed_ok = speedup >= SPEEDUP_MIN
    print(
        f"small-window reorganization: {window_seconds * 1000:.1f}ms total "
        f"for 12 windows"
    )
    print(
        f"full-table reorganize x12:  {full_seconds:.3f}s total "
        f"(one full Markdown = {full_chars:,} chars)"
    )
    print(
        f"speed-up = {speedup:.1f}x (required >= {SPEEDUP_MIN}) "
        f"-> {'PASS' if speed_ok else 'FAIL'}"
    )
    if not speed_ok:
        failures.append(f"speed-up {speedup:.1f}x < 4x")

    # --- sanity: states used by the query workload ----------------------
    sample = page.window(0, row_start=0, col_start=0, row_end=3, col_end=5).to_dict()
    kinds = {slot["kind"] for row in sample["slots"] for slot in row}
    print(
        "sample window slot kinds:",
        sorted(kinds),
        "| window sources:",
        len(sample["sources"]),
    )
    assert ORIGIN in kinds

    if failures:
        print("\nGATE FAILURES:", failures)
        return 1
    print("\nALL SCALE GATES PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
