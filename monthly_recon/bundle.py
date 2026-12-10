"""Case bundle loading and indexed access."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:  # pragma: no cover - guarded input
                raise ValueError(f"{path}:{line_number} invalid JSONL: {exc}") from exc
            rows.append(row)
    return rows


def _read_csv_dicts(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = []
        for raw in reader:
            rows.append(
                {
                    (key or "").strip(): (
                        value.strip() if isinstance(value, str) else value
                    )
                    for key, value in raw.items()
                }
            )
    return rows


def parse_number(value: Any) -> float | None:
    """Parse a numeric cell; empty/NA/None mean an explicit missing token."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text == "" or text.upper() in {"NA", "N/A", "NULL", "NONE"}:
        return None
    return float(text)


@dataclass
class CaseBundle:
    root: Path
    meta: dict[str, Any]
    conventions: dict[str, dict[str, Any]]
    datasets: list[dict[str, Any]]
    regions: list[dict[str, Any]]
    series: list[dict[str, Any]]
    occurrences: list[dict[str, Any]]
    default_rules: list[dict[str, Any]]
    groups: list[dict[str, Any]]
    handover_cases: list[dict[str, Any]]
    receipts: list[dict[str, Any]]
    events: list[dict[str, Any]]
    publications: list[dict[str, Any]]
    legacy_defects: list[dict[str, Any]]
    issued_tables: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    duplicate_rows: list[dict[str, str]] = field(default_factory=list)
    interim_rows: list[dict[str, str]] = field(default_factory=list)
    raw_sdmx_csv: Path | None = None

    # ---- indexes ---------------------------------------------------------
    @property
    def occ_by_id(self) -> dict[str, dict[str, Any]]:
        return {occ["occ_id"]: occ for occ in self.occurrences}

    @property
    def region_names(self) -> dict[str, str]:
        return {region["id"]: region["name"] for region in self.regions}

    @property
    def dataset_names(self) -> dict[str, str]:
        return {dataset["id"]: dataset["name"] for dataset in self.datasets}

    @property
    def series_names(self) -> dict[str, str]:
        return {series["id"]: series["name"] for series in self.series}

    def convention(self, convention_id: str | None) -> dict[str, Any]:
        if not convention_id:
            return {"round_decimals": 1, "rounding": "HALF_UP"}
        return self.conventions.get(
            convention_id, {"round_decimals": 1, "rounding": "HALF_UP"}
        )

    def publication(self, version: str) -> dict[str, Any] | None:
        for publication in self.publications:
            if (
                publication["version"] == version
                or publication["publication_id"] == version
            ):
                return publication
        return None

    def withdrawn_occ_ids(self, cutoff_at: str | None = None) -> set[str]:
        """Occurrences voided by WITHDRAWAL events at or before cutoff."""
        withdrawn: set[str] = set()
        for event in self.events:
            if event["type"] != "WITHDRAWAL":
                continue
            if cutoff_at is not None and event["at"] > cutoff_at:
                continue
            target = event.get("target_id") or event.get("payload", {}).get("occ_id")
            if target:
                withdrawn.add(target.split("@", 1)[0])
        return withdrawn

    def active_occurrences(self, cutoff_at: str | None = None) -> list[dict[str, Any]]:
        withdrawn = self.withdrawn_occ_ids(cutoff_at)
        result = []
        for occ in self.occurrences:
            if occ.get("status") == "withdrawn":
                continue
            if occ["occ_id"] in withdrawn:
                continue
            if cutoff_at is not None and occ.get("available_at", "") > cutoff_at:
                continue
            result.append(occ)
        return result

    def groups_for_cell(
        self,
        dataset_id: str,
        period: str,
        region_id: str,
        series_id: str,
        cutoff_at: str | None = None,
    ) -> list[dict[str, Any]]:
        matches = []
        for group in self.groups:
            if group["dataset_id"] != dataset_id:
                continue
            if period not in group.get("valid_months", []):
                continue
            if cutoff_at is not None and group.get("available_at", "") > cutoff_at:
                continue
            selector = group.get("selector", {})
            if regions := selector.get("regions"):
                if region_id not in regions:
                    continue
            if series_list := selector.get("series"):
                if series_id not in series_list:
                    continue
            matches.append(group)
        return matches

    def default_for_cell(
        self, dataset_id: str, period: str, region_id: str, series_id: str
    ) -> dict[str, Any] | None:
        for rule in self.default_rules:
            if rule["dataset_id"] != dataset_id:
                continue
            if rule["region"] != region_id or rule["series"] != series_id:
                continue
            if period not in rule.get("periods", []):
                continue
            return rule
        return None

    def issued_table(self, publication: dict[str, Any]) -> list[dict[str, str]]:
        key = publication["version"]
        if key not in self.issued_tables:
            rel = publication.get("issued_table_file")
            if rel:
                self.issued_tables[key] = _read_csv_dicts(self.root / rel)
            else:
                self.issued_tables[key] = []
        return self.issued_tables[key]


def load_case(case_dir: str | Path) -> CaseBundle:
    root = Path(case_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"case directory not found: {root}")

    meta = _read_json(root / "case.json")
    conventions = meta.get("conventions", {})
    groups_doc = _read_json(root / "groups.json")
    defaults_doc = _read_json(root / "default_rules.json")
    handover_doc = _read_json(root / "handover.json")
    publications_doc = _read_json(root / "publications.json")
    defects_doc = _read_json(root / "legacy_defects.json")

    bundle = CaseBundle(
        root=root,
        meta=meta,
        conventions=conventions,
        datasets=meta.get("datasets", []),
        regions=meta.get("regions", []),
        series=meta.get("series", []),
        occurrences=_read_jsonl(root / "occurrences.jsonl"),
        default_rules=defaults_doc.get("default_rules", []),
        groups=groups_doc.get("groups", []),
        handover_cases=handover_doc.get("handover_cases", []),
        receipts=_read_jsonl(root / "receipts.jsonl"),
        events=_read_jsonl(root / "events.jsonl"),
        publications=publications_doc.get("publications", []),
        legacy_defects=defects_doc.get("defects", []),
        duplicate_rows=_read_csv_dicts(
            root / "issued" / "legacy_duplicate_rows_2026-10_SH-P.csv"
        ),
        interim_rows=_read_csv_dicts(
            root / "issued" / "legacy_interim_wrong_month.csv"
        ),
        raw_sdmx_csv=root / "raw" / "monthly_observations.sdmx.csv",
    )

    for publication in bundle.publications:
        bundle.issued_table(publication)

    return bundle
