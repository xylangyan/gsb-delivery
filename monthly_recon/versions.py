"""Versioned publication replay and reopenable packages.

Every issued edition gets a self-contained package containing the table as
issued, a deterministic reconstruction from its pinned cutoff/attribution,
the audit-corrected basis, and a manifest with SHA-256 integrity hashes.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .bundle import CaseBundle
from .provenance import resolve_cell
from .render import sha256_file, write_csv, write_json, write_text

VERSION_TABLE_FIELDS = [
    "dataset_id",
    "period",
    "region",
    "series",
    "displayed_value",
    "displayed_text",
    "value_kind",
    "source_kind",
    "source_ref",
    "occurrence_ids",
    "doc_ids",
    "convention_id",
]

DIFF_FIELDS = [
    "version",
    "comparison",
    "dataset_id",
    "period",
    "region",
    "series",
    "issued_value",
    "issued_text",
    "issued_kind",
    "issued_source",
    "rebuilt_value",
    "rebuilt_text",
    "rebuilt_kind",
    "rebuilt_source",
    "value_changed",
    "source_changed",
]


def normalize_issued_rows(
    publication: dict[str, Any], raw_rows: list[dict[str, str]]
) -> list[dict[str, Any]]:
    normalized = []
    for row in raw_rows:
        normalized.append(
            {
                "dataset_id": row.get("dataset_id", ""),
                "period": row.get("period", ""),
                "region": row.get("region", ""),
                "series": row.get("series", ""),
                "displayed_value": row.get("displayed_value", ""),
                "displayed_text": row.get("displayed_text", ""),
                "value_kind": row.get("value_kind", ""),
                "source_kind": row.get("published_source_kind", ""),
                "source_ref": row.get("published_source_ref", ""),
                "occurrence_ids": row.get("value_occurrence_id", ""),
                "doc_ids": row.get("doc_id", ""),
                "convention_id": row.get("convention_id", ""),
            }
        )
    return normalized


def flatten_pins(publication: dict[str, Any]) -> dict[str, str]:
    assignments: dict[str, str] = {}
    for pin in publication.get("attribution_pins", {}).values():
        assignments.update(pin)
    return assignments


def reconstruct_pinned(
    bundle: CaseBundle, publication: dict[str, Any], issued_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    assignments = flatten_pins(publication)
    cutoff = publication.get("cutoff_at")
    rebuilt = []
    for row in issued_rows:
        cell = resolve_cell(
            bundle,
            row["dataset_id"],
            row["period"],
            row["region"],
            row["series"],
            cutoff_at=cutoff,
            assignments=assignments,
            convention_id=row.get("convention_id") or None,
        )
        rebuilt.append(
            {
                "dataset_id": cell.dataset_id,
                "period": cell.period,
                "region": cell.region,
                "series": cell.series,
                "displayed_value": "" if cell.value is None else f"{cell.value:.1f}",
                "displayed_text": cell.displayed_text,
                "value_kind": cell.value_kind,
                "source_kind": cell.source_kind,
                "source_ref": cell.source_ref,
                "occurrence_ids": "|".join(cell.occurrence_ids),
                "doc_ids": "|".join(cell.doc_ids),
                "convention_id": cell.convention_id,
            }
        )
    return rebuilt


def compare_tables(
    version: str,
    comparison: str,
    left: list[dict[str, Any]],
    right: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    right_index = {
        (row["dataset_id"], row["period"], row["region"], row["series"]): row
        for row in right
    }
    diffs: list[dict[str, Any]] = []
    for left_row in left:
        key = (
            left_row["dataset_id"],
            left_row["period"],
            left_row["region"],
            left_row["series"],
        )
        right_row = right_index.get(key)
        if right_row is None:
            diffs.append(_diff_row(version, comparison, left_row, {}))
            continue
        value_changed = (
            left_row.get("displayed_text") or left_row.get("displayed_value")
        ) != (right_row.get("displayed_text") or right_row.get("displayed_value"))
        source_changed = (left_row.get("source_kind"), left_row.get("source_ref")) != (
            right_row.get("source_kind"),
            right_row.get("source_ref"),
        )
        if value_changed or source_changed:
            diffs.append(
                _diff_row(
                    version,
                    comparison,
                    left_row,
                    right_row,
                    value_changed,
                    source_changed,
                )
            )
    return diffs


def _diff_row(
    version: str,
    comparison: str,
    left: dict[str, Any],
    right: dict[str, Any],
    value_changed: bool = True,
    source_changed: bool = True,
) -> dict[str, Any]:
    return {
        "version": version,
        "comparison": comparison,
        "dataset_id": left.get("dataset_id", ""),
        "period": left.get("period", ""),
        "region": left.get("region", ""),
        "series": left.get("series", ""),
        "issued_value": left.get("displayed_value", ""),
        "issued_text": left.get("displayed_text", ""),
        "issued_kind": left.get("value_kind", ""),
        "issued_source": f"{left.get('source_kind', '')}:{left.get('source_ref', '')}",
        "rebuilt_value": right.get("displayed_value", ""),
        "rebuilt_text": right.get("displayed_text", ""),
        "rebuilt_kind": right.get("value_kind", ""),
        "rebuilt_source": f"{right.get('source_kind', '')}:{right.get('source_ref', '')}",
        "value_changed": value_changed,
        "source_changed": source_changed,
    }


def current_rows_for_periods(
    table_rows: list[dict[str, Any]], periods: list[str]
) -> list[dict[str, Any]]:
    normalized = []
    for row in table_rows:
        if row["period"] not in periods:
            continue
        if row["section"] == "HISTORICAL_CONFLICT" and not row["region_id"]:
            continue
        normalized.append(
            {
                "dataset_id": row["dataset_id"],
                "period": row["period"],
                "region": row["region_id"],
                "series": row["series_id"],
                "displayed_value": row["displayed_value"],
                "displayed_text": row["displayed_text"],
                "value_kind": row["value_kind"],
                "source_kind": row["effective_source_kind"],
                "source_ref": row["effective_source_ref"],
                "occurrence_ids": row["occurrence_ids"]
                or row["candidate_occurrence_ids"],
                "doc_ids": row["original_doc_ids"],
                "convention_id": row["convention_id"],
            }
        )
    return normalized


def build_version_package(
    bundle: CaseBundle,
    publication: dict[str, Any],
    package_dir: Path,
    current_table_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    package_dir.mkdir(parents=True, exist_ok=True)
    version = publication["version"]
    raw_issued = (
        bundle.issued_table(publication) if publication.get("issued_table_file") else []
    )
    issued = normalize_issued_rows(publication, raw_issued)

    artifacts: dict[str, str] = {}
    if issued:
        issued_path = write_csv(
            package_dir / "as_issued.csv", issued, VERSION_TABLE_FIELDS
        )
        artifacts["as_issued_csv"] = sha256_file(issued_path)
        source_file = bundle.root / publication["issued_table_file"]
        if source_file.exists():
            copied = package_dir / "source_issued.csv"
            shutil.copyfile(source_file, copied)
            artifacts["source_issued_csv"] = sha256_file(copied)

        pinned = reconstruct_pinned(bundle, publication, issued)
        pinned_path = write_csv(
            package_dir / "reconstructed_pinned.csv", pinned, VERSION_TABLE_FIELDS
        )
        artifacts["reconstructed_pinned_csv"] = sha256_file(pinned_path)

        pinned_diffs = compare_tables(
            version, "as_issued_vs_pinned_replay", issued, pinned
        )
        write_csv(package_dir / "reopen_diff_pinned.csv", pinned_diffs, DIFF_FIELDS)

        audit_periods = publication.get("covers_periods", [])
        audit = current_rows_for_periods(current_table_rows, audit_periods)
        audit_path = write_csv(
            package_dir / "audit_corrected.csv", audit, VERSION_TABLE_FIELDS
        )
        artifacts["audit_corrected_csv"] = sha256_file(audit_path)

        audit_diffs = compare_tables(
            version, "as_issued_vs_current_reconciled", issued, audit
        )
        write_csv(package_dir / "audit_diff.csv", audit_diffs, DIFF_FIELDS)
    else:
        current = current_rows_for_periods(
            current_table_rows,
            publication.get("covers_periods", bundle.meta["reporting_months"]),
        )
        current_path = write_csv(
            package_dir / "current_table.csv", current, VERSION_TABLE_FIELDS
        )
        artifacts["current_table_csv"] = sha256_file(current_path)

    input_hashes = {
        rel: sha256_file(bundle.root / rel)
        for rel in [
            "case.json",
            "occurrences.jsonl",
            "groups.json",
            "default_rules.json",
            "handover.json",
            "receipts.jsonl",
            "events.jsonl",
            "publications.json",
            "legacy_defects.json",
        ]
        if (bundle.root / rel).exists()
    }

    manifest = {
        "publication_id": publication["publication_id"],
        "version": version,
        "title": publication.get("title", ""),
        "dataset_id": publication.get("dataset_id"),
        "covers_periods": publication.get("covers_periods", []),
        "published_at": publication.get("published_at"),
        "cutoff_at": publication.get("cutoff_at"),
        "pipeline_generation": publication.get("pipeline_generation"),
        "attribution_pins": publication.get("attribution_pins", {}),
        "signoffs": publication.get("signoffs", []),
        "reopen_command": f"python -m monthly_recon reopen --case {bundle.root.name} --version {version}",
        "integrity": {"artifacts": artifacts, "input_bundle_sha256": input_hashes},
        "reopen_note": publication.get("reopen_note", ""),
    }
    write_json(package_dir / "manifest.json", manifest)
    write_text(package_dir / "REOPEN.md", _reopen_markdown(manifest, bool(issued)))
    return manifest


def verify_package(package_dir: Path) -> dict[str, Any]:
    manifest = _read_json(package_dir / "manifest.json")
    results = {}
    for name, expected_hash in (
        manifest.get("integrity", {}).get("artifacts", {}).items()
    ):
        # Artifact names map directly to file stems used by the builder.
        mapping = {
            "as_issued_csv": "as_issued.csv",
            "source_issued_csv": "source_issued.csv",
            "reconstructed_pinned_csv": "reconstructed_pinned.csv",
            "audit_corrected_csv": "audit_corrected.csv",
            "current_table_csv": "current_table.csv",
        }
        path = package_dir / mapping.get(name, name)
        results[name] = {
            "exists": path.exists(),
            "sha256_match": path.exists() and sha256_file(path) == expected_hash,
        }
    return {
        "manifest": manifest,
        "verification": results,
        "ok": all(item["sha256_match"] for item in results.values()),
    }


def _read_json(path: Path) -> dict[str, Any]:
    import json

    return json.loads(path.read_text(encoding="utf-8"))


def _reopen_markdown(manifest: dict[str, Any], has_issued: bool) -> str:
    lines = [
        f"# 重开包 {manifest['version']} · {manifest['publication_id']}",
        "",
        f"- 标题：{manifest['title']}",
        f"- 发布时间：{manifest.get('published_at')}",
        f"- 重放截止点：{manifest.get('cutoff_at')}",
        f"- 覆盖月份：{', '.join(manifest.get('covers_periods', []))}",
        f"- 重开命令：`{manifest['reopen_command']}`",
        "",
        "## 包内文件",
        "",
    ]
    if has_issued:
        lines += [
            "- `as_issued.csv`：当时实际发布的月表（原样规范化）",
            "- `source_issued.csv`：交接件中的原始发布 CSV（逐字节副本）",
            "- `reconstructed_pinned.csv`：按该版截止点与归属钉选的确定性重放",
            "- `reopen_diff_pinned.csv`：发布表 vs 钉选重放（应一致，证明可真正重开）",
            "- `audit_corrected.csv`：按现行稽核依据纠正后的同期间表",
            "- `audit_diff.csv`：发布表 vs 稽核纠正（串源/错月/归属差异）",
        ]
    else:
        lines += [
            "- `current_table.csv`：v4 现行有效月表（由引擎按最新依据确定性生成）"
        ]
    lines += ["- `manifest.json`：版本元数据、签认记录与 SHA-256 完整性清单", ""]
    if manifest.get("signoffs"):
        lines += ["## 历史签认", ""]
        for signoff in manifest["signoffs"]:
            lines.append(
                f"- {signoff['region']} / {signoff['period']}：{signoff.get('signed_by', '')} "
                f"于 {signoff.get('signed_at', '')} 按 {signoff.get('convention_id', '')} 签认，状态 {signoff.get('status', '')}"
            )
        lines.append("")
    lines += [f"> {manifest.get('reopen_note', '')}", ""]
    return "\n".join(lines)
