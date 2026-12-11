"""Assemble and serialize the patrol deliverable report.

The report is the "出件" required by the task: it carries every actual
start/end receipt, every confirmation result, every scoped cancellation
receipt, the receipt-derived real in-flight peak and the evidence counters
for idempotent recovery and direct rereads.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .coordinator import PatrolCoordinator
from .gateway import ScriptedInspectionGateway
from .ledger import ReceiptLedger
from .model import ReceiptKind


def build_report(
    *,
    scenario: str,
    coordinator: PatrolCoordinator,
    gateway: ScriptedInspectionGateway,
    load_check: dict[str, Any] | None = None,
    requirement_checks: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the JSON-serializable report dictionary."""
    ledger = coordinator.ledger
    sweep_peak = ReceiptLedger.peak_from_intervals(ledger.intervals)
    peak_timeline = ReceiptLedger.peak_timeline(ledger.intervals)
    peak = max(sweep_peak, ledger.observed_peak)

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "scenario": scenario,
        "title": ("南北区 GraphQL 巡检订阅：幂等恢复、有界在途与回执对账出件"),
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "bounds": {
            "max_pending_events": coordinator.max_pending,
            "global_across_subscriptions": True,
            "semantics": (
                "A start receipt is emitted only after global admission; "
                "queued events are not counted as in-flight."
            ),
        },
        "peak_in_flight": {
            "sweep_from_start_end_receipts": sweep_peak,
            "observed_high_water": ledger.observed_peak,
            "gate_active_high_water": coordinator.gate.peak_active,
            "queue_waiting_high_water": coordinator.gate.peak_waiting,
            "limit": coordinator.max_pending,
            "true_peak": peak,
            "within_limit": peak <= coordinator.max_pending,
            "sweep_timeline": peak_timeline,
        },
        "receipts": [receipt.to_dict() for receipt in ledger.receipts],
        "in_flight_intervals": list(ledger.intervals),
        "confirmations": [
            confirmation.to_dict() for confirmation in coordinator.confirmations
        ],
        "cancellation_receipts": [
            receipt.to_dict()
            for receipt in ledger.receipts
            if receipt.kind == ReceiptKind.CANCELLATION.value
        ],
        "rereads": list(coordinator.reread_results),
        "upstream_requests": {
            "header": list(gateway.header_requests),
            "details": list(gateway.detail_requests),
        },
        "archive": coordinator.archive.snapshot(),
        "load_check": load_check,
        "requirement_checks": requirement_checks or {},
    }
    return report


def write_report(path: str | Path, report: dict[str, Any]) -> Path:
    """Write the report as UTF-8 JSON with stable, readable formatting."""
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output


def console_summary(report: dict[str, Any]) -> str:
    """Render a compact human-readable summary for the CLI."""
    peak = report["peak_in_flight"]
    lines = [
        f"场景: {report['scenario']}",
        f"真实在途峰值: {peak['true_peak']} "
        f"(回执扫算={peak['sweep_from_start_end_receipts']}, "
        f"计数高水位={peak['observed_high_water']}, "
        f"上限={peak['limit']}, 合规={peak['within_limit']})",
        "",
        "确认结果:",
    ]
    for confirmation in report["confirmations"]:
        lines.append(
            f"  - {confirmation['event_id']:<4} "
            f"{confirmation['subscription_id']:<6} "
            f"{confirmation['status']:<20} persisted={confirmation['persisted']} "
            f"rows={confirmation['rows']}"
        )
    lines.append("")
    lines.append("取消回执:")
    for cancellation in report["cancellation_receipts"]:
        lines.append(
            f"  - seq={cancellation['seq']} "
            f"subscription={cancellation.get('subscription_id')} "
            f"reason={cancellation.get('reason')} "
            f"affected={cancellation.get('affected', [])}"
        )
    lines.append("")
    lines.append(
        f"上游请求 header={report['upstream_requests']['header']} "
        f"details={report['upstream_requests']['details']}"
    )
    lines.append(
        "归档记录: "
        + ", ".join(sorted(report["archive"]["records"].keys()))
        + "；N0 写入次数="
        + str(
            sum(
                1
                for entry in report["archive"]["write_log"]
                if entry.get("kind") == "record" and entry.get("event_id") == "N0"
            )
        )
    )
    checks = report.get("requirement_checks", {})
    if checks:
        lines.append("")
        lines.append("需求核验:")
        for name, check in checks.items():
            marker = "PASS" if check.get("passed") else "FAIL"
            lines.append(f"  [{marker}] {name}: {check.get('evidence', '')}")
    load = report.get("load_check")
    if load:
        lines.append("")
        lines.append(
            f"负载压测: events={load['total_events']} "
            f"completed={load['completed_confirmations']} "
            f"peak={load['peak_in_flight']} "
            f"waiting_peak={load['queue_waiting_high_water']} "
            f"passed={load['passed']}"
        )
    return "\n".join(lines)
