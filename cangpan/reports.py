"""Reports frozen against the catalog directory at their creation time.

A report stores the catalog version it was produced from and snapshots the
positional values it reported.  Reopening a report returns a read-only view of
the catalog at that historical version, so an old report can be re-opened
"according to the directory of its time" even after later moves and swaps.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from .catalog import CatalogView
from .errors import UnknownReportError
from .model import Report, ReportEntry
from .paths import parse_path


@dataclass
class ReopenedReport:
    report: Report
    view: CatalogView

    @property
    def report_id(self) -> str:
        return self.report.report_id

    @property
    def version(self) -> int:
        return self.report.version

    @property
    def entries(self) -> List[ReportEntry]:
        return self.report.entries

    @property
    def catalog_view(self) -> CatalogView:
        return self.view

    def read(self, table: str, path: Any, default: Any = None) -> Any:
        return self.view.read(table, path, default=default)

    def get(self, table: str, path: Any, default: Any = None) -> Any:
        return self.read(table, path, default=default)

    def entry_value(self, entry_id: str) -> Any:
        for entry in self.report.entries:
            if entry.entry_id == entry_id:
                return entry.value
        raise KeyError(entry_id)

    def to_dict(self) -> Dict[str, Any]:
        data = self.report.to_dict()
        data["reopened_version"] = self.view.version
        return data


class ReportBook:
    def __init__(self, system: Any = None, clock: Any = time.time):
        self._system = system
        self._clock = clock
        self._reports: Dict[str, Report] = {}
        self._counter = 0

    def bind(self, system: Any) -> None:
        self._system = system

    def _new_id(self) -> str:
        self._counter += 1
        return f"RPT-{self._counter:04d}"

    # -- creation ---------------------------------------------------------

    def create(
        self,
        title: str = "Inventory report",
        *,
        report_id: Optional[str] = None,
        queries: Optional[Sequence[Any]] = None,
        entries: Optional[Sequence[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        note: str = "",
    ) -> Report:
        if self._system is None:
            raise RuntimeError("ReportBook is not bound to a CangpanSystem")

        catalog = self._system.catalog
        version = catalog.version
        report_entries: List[ReportEntry] = []
        entry_counter = 0

        for spec in queries or []:
            entry_counter += 1
            if isinstance(spec, ReportEntry):
                report_entries.append(spec)
                continue
            table, path, label = self._parse_query_spec(spec)
            ref = parse_path(path)
            try:
                value = catalog.read(table, ref)
            except KeyError:
                value = None
            object_id = self._extract_object_id(value)
            report_entries.append(
                ReportEntry(
                    entry_id=f"E{entry_counter:03d}",
                    label=label or ref.text,
                    path=ref.raw if ref.raw is not None else ref.to_list(),
                    style=ref.style,
                    segments=list(ref.segments),
                    table=table,
                    version=version,
                    value=value,
                    object_id=object_id,
                    source_key=[ref.style, list(ref.segments)],
                    note=note,
                )
            )

        for spec in entries or []:
            entry_counter += 1
            if isinstance(spec, ReportEntry):
                report_entries.append(spec)
            elif isinstance(spec, dict):
                ref = parse_path(spec.get("path"))
                table = spec.get("table") or self._system.default_table
                value = spec.get("value")
                if value is None and spec.get("read", True):
                    try:
                        value = catalog.read(table, ref)
                    except KeyError:
                        value = None
                report_entries.append(
                    ReportEntry(
                        entry_id=spec.get("entry_id") or f"E{entry_counter:03d}",
                        label=spec.get("label") or ref.text,
                        path=spec.get("path", ref.raw),
                        style=ref.style,
                        segments=list(ref.segments),
                        table=table,
                        version=spec.get("version", version),
                        value=value,
                        object_id=spec.get("object_id") or self._extract_object_id(value),
                        source_key=[ref.style, list(ref.segments)],
                        note=spec.get("note", ""),
                    )
                )

        report = Report(
            report_id=report_id or self._new_id(),
            title=title,
            version=version,
            entries=report_entries,
            created_at=self._clock(),
            metadata=dict(metadata or {}),
        )
        if note:
            report.metadata["note"] = note
        self._reports[report.report_id] = report
        self._system.ledger.record_event(
            "report_created",
            "*",
            version=version,
            detail={"report_id": report.report_id, "title": title, "entries": len(report_entries)},
        )
        return report

    def create_report(self, *args: Any, **kwargs: Any) -> Report:
        return self.create(*args, **kwargs)

    # -- reopening --------------------------------------------------------

    def get(self, report_id: str) -> Report:
        try:
            return self._reports[report_id]
        except KeyError:
            raise UnknownReportError(f"unknown report: {report_id!r}") from None

    def reopen(self, report_id: str) -> ReopenedReport:
        report = self.get(report_id)
        view = self._system.catalog.view(report.version)
        self._system.ledger.record_event(
            "report_reopened",
            "*",
            version=report.version,
            detail={"report_id": report.report_id},
        )
        return ReopenedReport(report=report, view=view)

    def reopen_report(self, report_id: str) -> ReopenedReport:
        return self.reopen(report_id)

    def all(self) -> List[Report]:
        return list(self._reports.values())

    def to_dict(self) -> Dict[str, Any]:
        return {"reports": [report.to_dict() for report in self.all()]}

    # -- verb aliases -----------------------------------------------------

    create_report = create
    generate_report = create
    open = reopen
    reopen_report = reopen
    open_report = reopen
    get_report = get
    list_reports = all

    # -- helpers ----------------------------------------------------------

    def _parse_query_spec(self, spec: Any) -> tuple:
        default_table = self._system.default_table
        if isinstance(spec, dict):
            return spec.get("table", default_table), spec["path"], spec.get("label")
        if isinstance(spec, (tuple, list)):
            if len(spec) == 2:
                return spec[0], spec[1], None
            if len(spec) >= 3:
                return spec[0], spec[1], spec[2]
        return default_table, spec, None

    @staticmethod
    def _extract_object_id(value: Any) -> Optional[str]:
        if isinstance(value, dict):
            object_id = value.get("object_id") or value.get("id")
            if isinstance(object_id, str):
                return object_id
        return None
