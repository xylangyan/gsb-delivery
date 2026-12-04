"""End-to-end scenario pipeline: load evidence, recheck, reconcile, report."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import engine
from .report import write_report
from .store import load_packets


def run_scenario(
    scenario_dir: str | Path,
    out_dir: str | Path | None = None,
    run_wire_check: bool = True,
) -> dict[str, Any]:
    scenario = Path(scenario_dir)
    packets_dir = scenario / "packets"
    query = engine.load_query(scenario / "query.json")
    frozen = engine.load_frozen(scenario / "frozen" / "old_frozen.json")
    grant_tables = engine.load_grant_tables(scenario / "approvals")
    signoffs = engine.load_signoffs(scenario / "signoffs")
    brief = engine.load_brief(scenario / "brief.json")

    packets = load_packets(packets_dir)

    frozen_recheck = engine.recheck_frozen(packets, frozen)
    ledger = engine.reconcile(packets, query, grant_tables, signoffs, brief)
    batch_checks = [
        engine.verify_batch(batch, packets, query, grant_tables, signoffs, brief)
        for batch in signoffs
    ]
    full_table_plan = engine.build_full_table_plan(query)

    wire_check: dict[str, Any]
    if run_wire_check:
        try:
            from .double import wire_check_packets

            wire_check = wire_check_packets(packets)
        except Exception as exc:  # noqa: BLE001 - report environment limitation
            wire_check = {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    else:
        wire_check = {"available": False, "error": "skipped by caller"}

    report = {
        "meta": {
            "scenario": scenario.name,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "scenario_dir": str(scenario),
            "packet_count": len(packets),
        },
        "query": query,
        "frozen_recheck": frozen_recheck,
        "ledger": ledger,
        "batch_checks": batch_checks,
        "full_table_plan": full_table_plan,
        "wire_check": wire_check,
    }

    if out_dir is not None:
        json_path, md_path = write_report(report, out_dir)
        report["_outputs"] = {"report_json": str(json_path), "report_md": str(md_path)}
    return report
