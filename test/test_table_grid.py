"""Tests for the grid-faithful table engine and its html2text integration.

Coverage map for the handover requirement:

* column-stable Markdown re-readable by column (parse_markdown_tables);
* colspan/rowspan placed at original grid positions (no left slide);
* literal pipes inside cell bodies escaped, also with the pad switch;
* multiple table groups with closed boundaries and spans to group tails;
* empty real cells vs covered cells vs genuinely missing slots;
* source coordinates pointing back into the original HTML;
* small windows whose merged body appears once with source references;
* surrounding body text and the pad switch verified through real output;
* hundreds of thousands of logical cells checked coordinate by coordinate;
* query-phase peak memory under 48 MiB and >= 4x window speed-up.
"""

import gc
import json
import os
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

import html2text
from html2text import table_grid as tg
from html2text.table_grid import (
    COVERED,
    MISSING,
    ORIGIN,
    TableGrid,
    TablePage,
    parse_markdown_tables,
    read_markdown_grid,
)

REPO_ROOT = Path(html2text.__file__).resolve().parent.parent
EXAMPLE_DIR = REPO_ROOT / "examples" / "table_grid"

HANDOVER_HTML = """\
<!DOCTYPE html>
<html lang="zh-CN"><body>
<p>交接说明：运维按原格位带入合并表。</p>
<table id="group-a">
  <caption>第一组：排班</caption>
  <thead><tr><th>组别</th><th>项目</th><th>备注</th></tr></thead>
  <tbody>
    <tr><td rowspan="2">跨两行主格 <code>x | y</code></td>
        <td>甲</td><td>10</td></tr>
    <tr><td>乙</td><td>20</td></tr>
    <tr><td>合计</td><td colspan="2">跨到组尾</td></tr>
  </tbody>
</table>
<p>两组之间的正文。</p>
<table id="group-b">
  <tr><th>列一</th><th>列二</th></tr>
  <tr><td></td><td>真实空单元格</td></tr>
  <tr><td>孤格</td></tr>
  <tr><td colspan="2">B组尾跨格</td></tr>
</table>
<p>表后正文：交接完成，可按列重读。</p>
</body></html>
"""

EMPTY_HTML = """\
<table>
  <tr><th></th><th>H2</th><th>H3</th></tr>
  <tr><td></td><td>   </td><td>c</td></tr>
  <tr><td>only-one</td></tr>
  <tr><td>a</td><td colspan="2"></td></tr>
</table>
"""

MERGE_WINDOW_HTML = """\
<table>
  <tr><th>h0</th><th>h1</th><th>h2</th></tr>
  <tr><td rowspan="3">BIG</td><td>a</td><td>b</td></tr>
  <tr><td>c</td><td>d</td></tr>
  <tr><td>e</td><td>f</td></tr>
  <tr><td colspan="3">TAIL</td></tr>
</table>
"""

PLAIN = lambda inner: inner  # noqa: E731 - fast identity converter for scale


def table_column_counts(markdown: str):
    return [[len(row) for row in table] for table in parse_markdown_tables(markdown)]


# ---------------------------------------------------------------------------
# 1. Main entry point: column-stable Markdown with merge positions
# ---------------------------------------------------------------------------


def test_default_conversion_is_column_stable_and_merge_faithful():
    md = html2text.html2text(HANDOVER_HTML, bodywidth=0)
    tables = parse_markdown_tables(md)

    assert len(tables) == 2
    assert all(len(row) == 3 for row in tables[0])
    assert all(len(row) == 2 for row in tables[1])
    assert table_column_counts(md) == [[3, 3, 3, 3], [2, 2, 2, 2]]

    # The same-source merged body is emitted exactly once in the document.
    assert md.count("跨两行主格") == 1
    assert md.count("B组尾跨格") == 1

    # The row that used to slide left now carries a covered-slot reference
    # at the exact displaced coordinate (origin logical (1,0) -> R2C1).
    assert "↩R2C1" in md
    # The colspan-to-tail cell owns (3,1); its covered slot is R4C2.
    assert "↩R4C2" in md
    # Group B tail span origin (3,0) -> R4C1.
    assert "↩R4C1" in md

    # Literal pipe inside <code> is escaped so one cell cannot split in two.
    assert "`x \\| y`" in md
    first_grid = read_markdown_grid(md, 0)
    assert "x | y" in first_grid[1][0]

    # Body text before, between and after the groups survives real output.
    assert "交接说明：运维按原格位带入合并表。" in md
    assert "两组之间的正文。" in md
    assert "表后正文：交接完成，可按列重读。" in md
    # Caption is preserved as table-adjacent text.
    assert "第一组：排班" in md


def test_pad_switch_keeps_grid_and_aligns():
    unpadded = html2text.HTML2Text(bodywidth=0).handle(HANDOVER_HTML)
    padded = html2text.HTML2Text(bodywidth=0)
    padded.pad_tables = True
    padded_md = padded.handle(HANDOVER_HTML)

    assert table_column_counts(unpadded) == [[3, 3, 3, 3], [2, 2, 2, 2]]
    assert table_column_counts(padded_md) == [[3, 3, 3, 3], [2, 2, 2, 2]]
    assert padded_md != unpadded
    assert "`x \\| y`" in padded_md
    assert "↩R2C1" in padded_md

    # Every parsed row of the padded output still has the logical slot count.
    for table in parse_markdown_tables(padded_md):
        widths = {len(row) for row in table}
        assert len(widths) == 1


def test_legacy_table_switch_still_available():
    legacy = html2text.html2text(HANDOVER_HTML, bodywidth=0, table_grid=False)
    assert "↩" not in legacy
    assert "组别" in legacy and "备注" in legacy and "列一" in legacy
    # The new default path is grid mode.
    assert html2text.HTML2Text().table_grid is True


def test_repeated_handle_calls_are_stable():
    converter = html2text.HTML2Text(bodywidth=0)
    first = converter.handle(HANDOVER_HTML)
    second = converter.handle(HANDOVER_HTML)
    assert first == second
    assert parse_markdown_tables(second)[0][1][0].startswith("跨两行主格")


def test_unclosed_table_at_eof_is_still_placed_on_grid():
    html = (
        "<p>before</p><table>"
        "<tr><th>A</th><th>B</th></tr>"
        "<tr><td rowspan='2'>X</td><td>b1</td></tr>"
        "<tr><td>b2</td>"
    )
    page = TablePage.from_html(html)
    assert len(page.tables) == 1
    grid = page.tables[0]
    assert (grid.nrows, grid.ncols) == (3, 2)
    assert grid.point(2, 0).kind == COVERED
    assert grid.point(2, 0).owner() == (1, 0)

    markdown = html2text.html2text(html, bodywidth=0)
    tables = parse_markdown_tables(markdown)
    assert tables[0] == [["A", "B"], ["X", "b1"], ["↩R2C1", "b2"]]
    assert "before" in markdown


# ---------------------------------------------------------------------------
# 2. Cell states, sources and JSON data
# ---------------------------------------------------------------------------


def test_cell_states_distinguish_empty_covered_missing():
    grid = TableGrid.from_html(EMPTY_HTML)
    assert (grid.nrows, grid.ncols) == (4, 3)

    header_empty = grid.point(0, 0)
    assert header_empty.kind == ORIGIN
    assert header_empty.empty is True
    assert header_empty.state == "empty"

    whitespace_cell = grid.point(1, 1)
    assert whitespace_cell.kind == ORIGIN
    assert whitespace_cell.empty is True

    real_c = grid.point(1, 2)
    assert real_c.kind == ORIGIN
    assert real_c.empty is False
    assert real_c.text.strip() == "c"

    for col in (1, 2):
        missing = grid.point(2, col)
        assert missing.kind == MISSING
        assert missing.state == "missing"
        assert missing.text is None
        assert missing.owner() is None

    empty_span_origin = grid.point(3, 1)
    assert empty_span_origin.kind == ORIGIN
    assert empty_span_origin.empty is True
    covered = grid.point(3, 2)
    assert covered.kind == COVERED
    assert covered.owner() == (3, 1)
    assert covered.owner_cell().is_empty is True

    payload = grid.to_dict()
    assert payload["nrows"] == 4 and payload["ncols"] == 3
    json.dumps(payload, ensure_ascii=False)


def test_source_locators_slice_back_to_original_html():
    page = TablePage.from_html(HANDOVER_HTML)
    assert len(page.tables) == 2
    for grid in page.tables:
        for cell in grid.to_dict()["cells"]:
            source = cell["source"]
            assert cell["tag"] in ("td", "th")
            assert cell["tag"] == source["tag"]
            start = source["offset"]
            tag = source["tag"]
            assert HANDOVER_HTML[start] == "<"
            assert HANDOVER_HTML[start + 1 : start + 1 + len(tag)] == tag
            line_start = HANDOVER_HTML.rfind("\n", 0, start) + 1
            line_end = HANDOVER_HTML.find("\n", start)
            if line_end == -1:
                line_end = len(HANDOVER_HTML)
            line_text = HANDOVER_HTML[line_start:line_end]
            assert source["column_offset"] == start - line_start
            assert line_text.lstrip().startswith("<" + tag) or "<" + tag in line_text


def test_cli_grid_data_window_point_and_switches(tmp_path):
    html_path = tmp_path / "handover.html"
    html_path.write_text(HANDOVER_HTML, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)

    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "html2text", *args, str(html_path)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    data = json.loads(run("--grid-json"))
    assert data["table_count"] == 2
    assert data["tables"][0]["ncols"] == 3
    merged = [c for c in data["tables"][0]["cells"] if "跨两行主格" in c["text"]]
    assert len(merged) == 1
    assert merged[0]["tag"] == "td"
    assert merged[0]["source"]["tag"] == "td"

    window = json.loads(run("--grid-window", "3,0,3,1", "--grid-table", "1"))
    assert window["nrows"] == 1 and window["ncols"] == 2
    assert [slot["kind"] for slot in window["slots"][0]] == [ORIGIN, COVERED]
    assert len(window["sources"]) == 1
    assert "B组尾跨格" in window["sources"][0]["text"]

    point = json.loads(run("--grid-point", "1,0", "--grid-table", "0"))
    assert point["slot"]["kind"] == ORIGIN
    assert "跨两行主格" in point["source_cell"]["text"]

    default_md = run()
    assert "| 组别 | 项目 | 备注 |" in default_md
    assert "↩R2C1" in default_md

    legacy_md = run("--no-grid-tables")
    assert "| 组别 | 项目 | 备注 |" not in legacy_md
    assert "组别" in legacy_md


# ---------------------------------------------------------------------------
# 3. Small windows: one body once, source references, arbitrary order
# ---------------------------------------------------------------------------


def test_window_body_once_and_external_origin_source():
    grid = TableGrid.from_html(MERGE_WINDOW_HTML)
    # Window rows 2..3 cut the BIG rowspan whose origin is row 1 (outside).
    window = grid.window(2, 0, 3, 2)
    payload = window.to_dict()

    assert window.nrows == 2 and window.ncols == 3
    source_ids = [source["id"] for source in payload["sources"]]
    assert len(source_ids) == len(set(source_ids))

    kinds = [[slot["kind"] for slot in row] for row in payload["slots"]]
    assert kinds[0][0] == COVERED and kinds[1][0] == COVERED
    assert payload["slots"][0][0]["owner_row"] == 1
    assert payload["slots"][0][0]["owner_col"] == 0

    source_texts = [source["text"].strip() for source in payload["sources"]]
    assert "BIG" in source_texts
    # The table slice must not duplicate the external body.
    assert window.markdown().count("BIG") == 0
    # The handover rendering surfaces that source body exactly once.
    handover = window.handover_markdown()
    assert handover.count("BIG") == 1
    assert "R2C1" in handover

    # A window containing the origin shows the body in the table once.
    origin_window = grid.window(1, 0, 1, 2)
    assert origin_window.markdown().count("BIG") == 1
    assert len(origin_window.sources()) == 3


def test_windows_in_different_orders_are_consistent():
    page = TablePage.from_html(HANDOVER_HTML)
    specs = [
        (0, 1, 0, 2, 2),
        (1, 1, 0, 2, 1),
        (0, 3, 1, 3, 2),
        (1, 3, 0, 3, 1),
        (0, 0, 0, 0, 2),
    ]
    payloads = []
    for table, r0, c0, r1, c1 in specs:
        window = page.window(table, r0, c0, r1, c1)
        md = window.markdown()
        counts = [len(row) for row in parse_markdown_tables(md)[0]]
        assert counts == [c1 - c0 + 1] * (r1 - r0 + 1)
        payloads.append(window.to_dict())

    # Re-querying the same scattered windows in reverse order yields the
    # same dense slot data.
    for (table, r0, c0, r1, c1), expected in reversed(list(zip(specs, payloads))):
        again = page.window(table, r0, c0, r1, c1).to_dict()
        assert again["slots"] == expected["slots"]
        assert [s["id"] for s in again["sources"]] == [
            s["id"] for s in expected["sources"]
        ]


def test_window_markdown_pad_and_empty_styles():
    grid = TableGrid.from_html(EMPTY_HTML)
    window = grid.window(0, 0, 3, 2)
    compact = window.markdown()
    padded = window.markdown(pad=True)
    assert table_column_counts(compact)[0] == [3, 3, 3, 3]
    assert table_column_counts(padded)[0] == [3, 3, 3, 3]
    empty_refs = window.markdown(covered_style=tg.EMPTY)
    assert "↩" not in empty_refs
    repeated = window.markdown(covered_style=tg.REPEAT)
    # The empty colspan origin body is blank, so no marker and no text leak.
    assert "↩" not in repeated


# ---------------------------------------------------------------------------
# 4. Spec-driven placement oracle (small, exhaustive over merge patterns)
# ---------------------------------------------------------------------------


def reference_place(spec_rows):
    """Brute-force oracle: occupy rectangles from origin cells."""
    occupied = set()
    origins = {}
    for r, row in enumerate(spec_rows):
        c = 0
        for text, rowspan, colspan in row:
            while (r, c) in occupied:
                c += 1
            origins[(r, c)] = (text, rowspan, colspan)
            for dr in range(row and rowspan or 1):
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
    nrows = len(spec_rows)
    ncols = max((c + cs for (r, c), (_, _, cs) in origins.items()), default=0)
    return nrows, ncols, owner_text, owner_origin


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


def test_placement_matches_independent_oracle_on_merge_patterns():
    specs = [
        [
            [("h0", 1, 1), ("h1", 1, 1), ("h2", 1, 1)],
            [("SPAN", 2, 1), ("a", 1, 1), ("b", 1, 1)],
            [("c", 1, 1), ("d", 1, 1)],
            [("tail", 1, 3)],
        ],
        [
            [("wide", 1, 2), ("x", 1, 1)],
            [("y", 1, 1), ("deep", 3, 2)],
            [("z", 1, 1)],
            [("q", 1, 1)],
            [("end", 1, 3)],
        ],
    ]
    html = spec_to_html(specs)
    page = TablePage.from_html(html, cell_converter=PLAIN)
    assert len(page.tables) == 2
    for gi, grid in enumerate(page.tables):
        nrows, ncols, owner_text, owner_origin = reference_place(specs[gi])
        assert (grid.nrows, grid.ncols) == (nrows, ncols)
        for r in range(nrows):
            for c in range(ncols):
                slot = grid.point(r, c)
                if (r, c) in owner_text:
                    assert slot.kind in (ORIGIN, COVERED)
                    assert slot.text == owner_text[(r, c)]
                    assert slot.owner() == owner_origin[(r, c)]
                else:
                    assert slot.kind == MISSING


# ---------------------------------------------------------------------------
# 5. Scale: several groups totaling hundreds of thousands of logical cells
# ---------------------------------------------------------------------------

SCALE_GROUPS = 3
SCALE_ROWS = 700
SCALE_COLS = 200


def build_scale_specs():
    groups = []
    for gi in range(SCALE_GROUPS):
        spec = []
        skip_col0 = 0
        for r in range(SCALE_ROWS):
            if r % 23 == 0 and r + 3 <= SCALE_ROWS:
                row = [(f"SPAN-g{gi}-r{r}", 3, 1)]
                row.extend((f"c{gi}-{r}-{c}", 1, 1) for c in range(1, SCALE_COLS))
                skip_col0 = 2
            elif skip_col0 > 0:
                skip_col0 -= 1
                row = [(f"c{gi}-{r}-{c}", 1, 1) for c in range(1, SCALE_COLS)]
            else:
                row = [(f"c{gi}-{r}-{c}", 1, 1) for c in range(SCALE_COLS)]
            spec.append(row)
        spec.append([(f"GROUP-END-{gi}", 1, SCALE_COLS)])
        groups.append(spec)
    return groups


@pytest.fixture(scope="module")
def scale_world():
    specs = build_scale_specs()
    html = spec_to_html(specs)
    page = TablePage.from_html(html, cell_converter=PLAIN)
    references = [reference_place(spec) for spec in specs]
    return {"specs": specs, "html": html, "page": page, "references": references}


def test_scale_hundreds_of_thousands_cells_verified_coordinate_by_coordinate(
    scale_world,
):
    page = scale_world["page"]
    assert len(page.tables) == SCALE_GROUPS
    total_logical = 0
    for gi, grid in enumerate(page.tables):
        nrows, ncols, owner_text, owner_origin = scale_world["references"][gi]
        assert (grid.nrows, grid.ncols) == (SCALE_ROWS + 1, SCALE_COLS)
        for r in range(nrows):
            for c in range(ncols):
                total_logical += 1
                cell_id = grid._owners[r * ncols + c]
                if (r, c) in owner_text:
                    assert cell_id >= 0
                    assert grid._texts[cell_id] == owner_text[(r, c)]
                    assert (
                        grid._origin_row[cell_id],
                        grid._origin_col[cell_id],
                    ) == owner_origin[(r, c)]
                else:
                    assert cell_id == -1
        # The group-tail span is present and covers the whole last row.
        tail = grid.point(SCALE_ROWS, 0)
        assert tail.kind == ORIGIN
        assert tail.text == f"GROUP-END-{gi}"
        assert grid.point(SCALE_ROWS, SCALE_COLS - 1).kind == COVERED

    assert total_logical == SCALE_GROUPS * (SCALE_ROWS + 1) * SCALE_COLS
    assert total_logical >= 300_000


def test_query_phase_new_peak_memory_under_48_mib(scale_world):
    page = scale_world["page"]
    gc.collect()
    tracemalloc.start()
    try:
        for index in range(24):
            table = index % SCALE_GROUPS
            row_start = (index * 37) % (SCALE_ROWS - 10)
            col_start = (index * 13) % (SCALE_COLS - 12)
            window = page.window(table, row_start, col_start, height=5, width=8)
            markdown = window.markdown()
            assert len(markdown.splitlines()) >= 5
            for point_index in range(10):
                row = (index * 7 + point_index * 13) % (SCALE_ROWS + 1)
                col = (index * 11 + point_index * 17) % SCALE_COLS
                slot = page.point(table, row, col)
                assert slot.kind in (ORIGIN, COVERED, MISSING)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    limit = 48 * 1024 * 1024
    assert peak < limit, f"query-phase peak {peak / 1024 / 1024:.1f} MiB >= 48 MiB"


def test_small_window_reorganization_at_least_4x_faster_than_full_rebuild(
    scale_world,
):
    grid = scale_world["page"].tables[0]
    group_html = scale_world["html"][grid.source_start : grid.source_end]
    window_specs = [
        ((index * 53) % (SCALE_ROWS - 20), (index * 29) % (SCALE_COLS - 20))
        for index in range(12)
    ]

    grid.window(0, 0, height=6, width=9).markdown()  # warm-up

    start = time.perf_counter()
    for row_start, col_start in window_specs:
        window_md = grid.window(row_start, col_start, height=6, width=9).markdown()
        assert len(window_md.splitlines()) >= 6
    window_seconds = time.perf_counter() - start

    start = time.perf_counter()
    full_lengths = []
    for _row_start, _col_start in window_specs:
        rebuilt = TableGrid.from_html(group_html, cell_converter=PLAIN)
        full_md = rebuilt.render_markdown()
        full_lengths.append(len(full_md))
    full_seconds = time.perf_counter() - start

    ratio = full_seconds / window_seconds
    print(
        f"\nwindow={window_seconds * 1000:.1f}ms full_rebuild={full_seconds:.3f}s "
        f"ratio={ratio:.1f}x full_md_chars={full_lengths[0]}"
    )
    assert max(full_lengths) > 1_000_000
    assert ratio >= 4.0, f"window only {ratio:.2f}x faster than full rebuild"


# ---------------------------------------------------------------------------
# 6. Worked example artifacts shipped with the delivery
# ---------------------------------------------------------------------------


def test_shipped_example_artifacts_are_consistent():
    html_path = EXAMPLE_DIR / "handover.html"
    md_path = EXAMPLE_DIR / "handover.md"
    padded_path = EXAMPLE_DIR / "handover_padded.md"
    json_path = EXAMPLE_DIR / "handover_grid.json"
    windows_path = EXAMPLE_DIR / "handover_windows.json"
    for path in (html_path, md_path, padded_path, json_path, windows_path):
        assert path.exists(), path

    html = html_path.read_text(encoding="utf-8")
    markdown = md_path.read_text(encoding="utf-8")
    padded = padded_path.read_text(encoding="utf-8")
    data = json.loads(json_path.read_text(encoding="utf-8"))
    windows = json.loads(windows_path.read_text(encoding="utf-8"))

    page = TablePage.from_html(html)
    assert data["table_count"] == len(page.tables) == 2
    for saved, grid in zip(data["tables"], page.tables):
        assert saved["nrows"] == grid.nrows
        assert saved["ncols"] == grid.ncols

    counts = table_column_counts(markdown)
    assert counts == [[4, 4, 4, 4], [3, 3, 3, 3, 3, 3, 3]]
    assert table_column_counts(padded) == counts
    assert "↩R2C1" in markdown and "↩R7C1" in markdown
    assert "`on-call \\| 24h`" in markdown

    assert len(windows) == 4
    for item in windows:
        if "window" in item:
            window_data = item["window"]
            assert window_data["nrows"] > 0 and window_data["ncols"] > 0
            ids = [source["id"] for source in window_data["sources"]]
            assert len(ids) == len(set(ids))
