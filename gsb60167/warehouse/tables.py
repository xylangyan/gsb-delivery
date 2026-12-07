"""读取批准表（CSV）与旧票清单（JSON）。"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .model import AllowedDestination, ApprovalRow, Ticket


def load_approval_table(csv_path: str | Path) -> list[ApprovalRow]:
    rows: list[ApprovalRow] = []
    with open(csv_path, "r", encoding="utf-8", newline="") as handle:
        for record in csv.DictReader(handle):
            rows.append(
                ApprovalRow(
                    approval_id=record["approval_id"].strip(),
                    decision=record["decision"].strip().lower(),
                    source_directory=record["source_directory"].strip(),
                    source_file=record["source_file"].strip(),
                    object_path=record["object_path"].strip(),
                    cycle=int(record["cycle"]),
                    content_marker=int(record["content_marker"]),
                    hist_class=record.get("hist_class", "TH1D").strip() or "TH1D",
                    note=record.get("note", "").strip(),
                )
            )
    for row in rows:
        if row.cycle <= 0:
            raise ValueError(f"批准表 {row.approval_id} 的周期必须是正整数，收到 {row.cycle}")
    return rows


def load_tickets(json_path: str | Path) -> list[Ticket]:
    with open(json_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    tickets: list[Ticket] = []
    for raw in payload["tickets"]:
        reassignment = raw.get("reassignment") or {}
        attestation = raw.get("attestation") or {}
        destinations = tuple(
            AllowedDestination(
                target_path=item["target_path"],
                target_cycle=int(item["target_cycle"]),
                approval_ref=item["approval_ref"],
                priority=int(item.get("priority", 99)),
                note=item.get("note", ""),
            )
            for item in reassignment.get("allowed_destinations", [])
        )
        tickets.append(
            Ticket(
                ticket_id=raw["ticket_id"],
                approval_id=raw["approval_id"],
                source_directory=raw["source_directory"],
                source_file=raw["source_file"],
                original_query=raw["original_query"],
                object_path=raw["object_path"],
                policy=raw["policy"],
                content_marker=int(raw["content_marker"]),
                cycle_on_ticket=raw.get("cycle_on_ticket"),
                attested_source_cycle=raw.get("attested_source_cycle"),
                lock_note=raw.get("lock_note", ""),
                signature_ref=(
                    attestation.get("signature_ref")
                    or reassignment.get("signature_ref")
                ),
                signed_by=attestation.get("signed_by") or reassignment.get("signed_by"),
                signed_at=attestation.get("signed_at") or reassignment.get("signed_at"),
                consent_statement=(
                    attestation.get("statement") or reassignment.get("statement")
                ),
                allowed_destinations=sorted(destinations, key=lambda d: d.priority),
            )
        )
    return tickets


def approved_rows(rows: list[ApprovalRow]) -> list[ApprovalRow]:
    return [r for r in rows if r.decision == "approved"]


def denied_rows(rows: list[ApprovalRow]) -> list[ApprovalRow]:
    return [r for r in rows if r.decision != "approved"]
