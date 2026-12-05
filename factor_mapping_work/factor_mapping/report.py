"""Render mapping results into a readable report and JSON payload."""

from __future__ import annotations

import json
from pathlib import Path

from .model import MappingResult
from .rds_reader import ColumnSpec


def render_text(
    title: str,
    columns: list[ColumnSpec],
    result: MappingResult,
) -> str:
    """Render one scenario as deterministic plain text."""
    lines = [f"=== {title} ===", ""]
    lines.append("mapping by original code:")
    for column in sorted(columns, key=lambda item: item.name):
        lines.append(f"  [{column.name}] ordered={column.ordered}")
        for original_level in column.levels:
            assignment = next(
                item
                for item in result.assignments
                if item.column == column.name
                and item.original_level == original_level
            )
            occurrence = (
                "observed" if assignment.observed else "never observed"
            )
            fee_note = (
                f" fee={assignment.fee}" if assignment.fee else " free"
            )
            lines.append(
                f"    {original_level!r:>10} -> {assignment.new_level!r}"
                f" ({occurrence}, candidate #{assignment.candidate_index}"
                f"{fee_note})"
            )
        if column.na_count:
            lines.append(f"    <NA> x{column.na_count} (no category item)")
    lines.append("")
    lines.append(
        "actual shared dictionary order: "
        + " < ".join(result.dictionary)
    )
    lines.append(
        "ordering edges checked: "
        + ", ".join(
            f"{left} < {right}" for left, right in result.ordering_edges
        )
    )
    paid = result.fee_lines()
    if paid:
        lines.append("paid aliases:")
        for column_name, original_level, new_level, fee in paid:
            lines.append(
                f"  {column_name}.{original_level} -> {new_level} ({fee})"
            )
    else:
        lines.append("paid aliases: none (each column splits for free)")
    lines.append(f"total fee: {result.total_fee}")
    lines.append("")
    return "\n".join(lines)


def render_json(
    title: str,
    columns: list[ColumnSpec],
    result: MappingResult,
) -> str:
    """Render one scenario as stable JSON."""
    payload = {
        "scenario": title,
        "mapping": result.mapping,
        "dictionary": list(result.dictionary),
        "positions": result.positions,
        "ordering_edges": [list(edge) for edge in result.ordering_edges],
        "total_fee": result.total_fee,
        "columns": [
            {
                "name": column.name,
                "ordered": column.ordered,
                "levels": list(column.levels),
                "unseen": list(column.unseen),
                "na_count": column.na_count,
                "length": column.length,
            }
            for column in sorted(columns, key=lambda item: item.name)
        ],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def write_reports(
    out_dir: str | Path,
    slug: str,
    title: str,
    columns: list[ColumnSpec],
    result: MappingResult,
) -> tuple[Path, Path]:
    """Write ``<slug>.txt`` and ``<slug>.json`` into ``out_dir``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    text_path = out / f"{slug}.txt"
    json_path = out / f"{slug}.json"
    text_path.write_text(
        render_text(title, columns, result), encoding="utf-8"
    )
    json_path.write_text(
        render_json(title, columns, result), encoding="utf-8"
    )
    return text_path, json_path
