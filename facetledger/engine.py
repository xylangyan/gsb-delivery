"""Facet ledger reconciliation engine.

The engine separates three kinds of evidence:

* frozen old-version results that every saved strip must reproduce;
* approved relocation / reuse grants that authorize moving old buckets into the
  new facet order (per bucket, independently);
* incoming new-version pages and batch sign-offs, admitted only when their
  request constraints match the original query, they are not duplicate
  resends, and their result number is authorized.

Page positions always come from the wire parameters recorded with the packet
(``<facet>.facetOffset`` as sent by pygbif).  The top-level record paging meta
(``endOfRecords`` etc. of a ``limit=0`` reply) never decides facet completion.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from .store import Packet, load_json_file, load_packets
from .wire import (
    compress_intervals,
    constraint_signature,
    dotted_wire_params,
    gap_intervals,
    signature_diff,
    signature_key,
)

APPROVED_STATUSES = {"approved", "granted", "confirmed", "ok", "通过", "批准", "核准"}


# ---------------------------------------------------------------------------
# Artifact loading
# ---------------------------------------------------------------------------

def load_query(path: str | Path) -> dict[str, Any]:
    query = load_json_file(path)
    if not isinstance(query, dict):
        raise ValueError(f"query file must be a JSON object: {path}")
    query.setdefault("facet_fields", sorted(query.get("filters", {}).get("facet", []) or []))
    query.setdefault("filters", {})
    return query


def load_frozen(path: str | Path) -> dict[str, Any]:
    frozen = load_json_file(path)
    if not isinstance(frozen, dict) or "facets" not in frozen:
        raise ValueError(f"frozen manifest must contain 'facets': {path}")
    frozen.setdefault("corpus", "old")
    return frozen


def _normalise_grant(raw: dict[str, Any], table: dict[str, Any], source_path: str) -> dict[str, Any]:
    return {
        "approval_id": str(raw.get("approval_id") or raw.get("id") or table.get("table_id") or source_path),
        "table_id": table.get("table_id"),
        "facet": str(raw.get("facet") or table.get("facet")),
        "bucket": str(raw.get("bucket") or raw.get("name")),
        "old_index": raw.get("old_index", raw.get("from_index")),
        "new_index": int(raw.get("new_index", raw.get("to_index"))),
        "reuse_count": bool(raw.get("reuse_count", raw.get("carry_count", False))),
        "old_count": raw.get("old_count", raw.get("count")),
        "status": str(raw.get("status") or table.get("status") or "approved"),
        "batch_id": raw.get("batch_id") or table.get("batch_id"),
        "authorized_result_numbers": [
            str(item)
            for item in (raw.get("authorized_result_numbers") or raw.get("result_numbers") or [])
        ],
        "authorized_packet_ids": [
            str(item) for item in (raw.get("authorized_packet_ids") or raw.get("packet_ids") or [])
        ],
        "note": raw.get("note") or table.get("note"),
        "source_path": source_path,
    }


def load_grant_tables(approvals_dir: str | Path) -> list[dict[str, Any]]:
    root = Path(approvals_dir)
    tables: list[dict[str, Any]] = []
    if not root.exists():
        return tables
    for path in sorted(root.rglob("*.json")):
        data = load_json_file(path)
        if not isinstance(data, dict):
            continue
        if isinstance(data.get("grants"), list):
            tables.append(data)
        elif "approval_id" in data or ("bucket" in data and "new_index" in data):
            tables.append({"table_id": data.get("table_id", path.stem), "status": data.get("status", "approved"), "grants": [data]})
    return tables


def flatten_grants(tables: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    grants: list[dict[str, Any]] = []
    for table in tables:
        source = str(table.get("source_path", table.get("table_id", "approvals")))
        for raw in table.get("grants", []):
            grants.append(_normalise_grant(raw, table, source))
    return grants


def load_signoffs(signoffs_dir: str | Path) -> list[dict[str, Any]]:
    root = Path(signoffs_dir)
    signoffs: list[dict[str, Any]] = []
    if not root.exists():
        return signoffs
    for path in sorted(root.rglob("*.json")):
        data = load_json_file(path)
        if isinstance(data, dict):
            data["_path"] = str(path)
            signoffs.append(data)
    return signoffs


def load_brief(path: str | Path | None) -> dict[str, Any] | None:
    if not path:
        return None
    path = Path(path)
    if not path.exists():
        return None
    data = load_json_file(path)
    return data if isinstance(data, dict) else None


def _is_approved(status: str | None) -> bool:
    return str(status or "approved").strip().lower() in APPROVED_STATUSES


def authorization_sets(grants: list[dict[str, Any]], signoffs: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    result_numbers: set[str] = set()
    packet_ids: set[str] = set()
    for grant in grants:
        if not _is_approved(grant["status"]):
            continue
        result_numbers.update(grant["authorized_result_numbers"])
        packet_ids.update(grant["authorized_packet_ids"])
    for signoff in signoffs:
        if not _is_approved(signoff.get("status", "approved")):
            continue
        result_numbers.update(str(item) for item in signoff.get("authorized_result_numbers", []) or [])
        packet_ids.update(str(item) for item in signoff.get("authorized_packet_ids", []) or [])
        for entry in signoff.get("entries", []) or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("result_number"):
                result_numbers.add(str(entry["result_number"]))
            if entry.get("packet_id"):
                packet_ids.add(str(entry["packet_id"]))
    return result_numbers, packet_ids


# ---------------------------------------------------------------------------
# Frozen result re-check
# ---------------------------------------------------------------------------

def recheck_frozen(packets: list[Packet], frozen: dict[str, Any]) -> dict[str, Any]:
    frozen_corpus = frozen.get("corpus", "old")
    old_packets = [packet for packet in packets if packet.corpus == frozen_corpus]
    facets_report: dict[str, Any] = {}

    for facet, spec in frozen.get("facets", {}).items():
        expected_order = spec.get("order", [])
        slots: dict[int, dict[str, Any]] = {}
        duplicates: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []

        for packet in sorted(old_packets, key=lambda item: item.path):
            strip = packet.strips.get(facet)
            if strip is None:
                continue
            for bucket in strip.buckets:
                evidence = {
                    "packet_id": packet.packet_id,
                    "result_number": packet.result_number,
                    "path": packet.path,
                    "wire_offset_key": strip.offset_key,
                    "wire_offset": strip.wire_offset,
                    "position_source": strip.position_source,
                }
                existing = slots.get(bucket.index)
                claim = {"name": bucket.name, "count": bucket.count, "evidence": evidence}
                if existing is None:
                    slots[bucket.index] = {"name": bucket.name, "count": bucket.count, "evidence": [evidence]}
                    continue
                same = existing["name"] == bucket.name and existing["count"] == bucket.count
                if same:
                    duplicates.append(
                        {
                            "index": bucket.index,
                            "bucket": bucket.name,
                            "duplicate_packet_id": packet.packet_id,
                            "duplicate_result_number": packet.result_number,
                            "first_packet_id": existing["evidence"][0]["packet_id"],
                            "reason": "相同页位与相同桶内容的重复重送",
                        }
                    )
                    existing["evidence"].append(evidence)
                else:
                    conflicts.append(
                        {
                            "index": bucket.index,
                            "first": {"name": existing["name"], "count": existing["count"], "packet_id": existing["evidence"][0]["packet_id"]},
                            "new": {"name": bucket.name, "count": bucket.count, "packet_id": packet.packet_id},
                        }
                    )

        mismatches: list[dict[str, Any]] = []
        for expected in expected_order:
            index = int(expected["index"])
            observed = slots.get(index)
            if observed is None:
                mismatches.append({"index": index, "problem": "缺少对应回条页位", "expected": expected})
                continue
            if observed["name"] != expected.get("name"):
                mismatches.append(
                    {"index": index, "problem": "桶名不一致", "expected": expected.get("name"), "observed": observed["name"]}
                )
            expected_count = expected.get("count")
            if expected_count is not None and observed["count"] != expected_count:
                mismatches.append(
                    {"index": index, "problem": "计数不一致", "expected": expected_count, "observed": observed["count"]}
                )

        expected_indices = {int(item["index"]) for item in expected_order}
        for index in sorted(set(slots) - expected_indices):
            mismatches.append({"index": index, "problem": "冻结表之外的额外页位", "observed": slots[index]["name"]})

        positions_from_wire = all(
            evidence["position_source"] == "request-param"
            for slot in slots.values()
            for evidence in slot["evidence"]
        )
        ok = not mismatches and not conflicts and positions_from_wire and len(slots) == len(expected_order)

        facets_report[facet] = {
            "ok": ok,
            "expected_order": expected_order,
            "observed_order": [
                {"index": index, "name": slots[index]["name"], "count": slots[index]["count"]}
                for index in sorted(slots)
            ],
            "slot_evidence": {
                str(index): slots[index]["evidence"] for index in sorted(slots)
            },
            "duplicate_resends": duplicates,
            "content_conflicts": conflicts,
            "mismatches": mismatches,
            "positions_from_request_params": positions_from_wire,
        }

    return {
        "frozen_id": frozen.get("frozen_id"),
        "corpus": frozen_corpus,
        "completion_rule": (
            "分面收齐按实际发送参数 <facet>.facetOffset 的页位连续覆盖冻结次序判定；"
            "不使用响应顶层 offset/limit/endOfRecords（limit=0 时它们描述记录分页，不描述分面）"
        ),
        "facets": facets_report,
        "all_ok": all(facet["ok"] for facet in facets_report.values()) if facets_report else False,
    }


# ---------------------------------------------------------------------------
# New-version reconciliation
# ---------------------------------------------------------------------------

def _old_locators(packets: list[Packet]) -> dict[str, dict[str, Any]]:
    by_result: dict[str, dict[str, Any]] = {}
    by_packet: dict[str, dict[str, Any]] = {}
    for packet in packets:
        locator = {
            "packet_id": packet.packet_id,
            "result_number": packet.result_number,
            "path": packet.path,
            "params": packet.params,
            "strips": {
                facet: {"wire_offset": strip.wire_offset, "offset_key": strip.offset_key}
                for facet, strip in packet.strips.items()
            },
        }
        if packet.result_number:
            by_result.setdefault(packet.result_number, locator)
        by_packet.setdefault(packet.packet_id, locator)
    return {"by_result": by_result, "by_packet": by_packet}


def _brief_index_map(brief: dict[str, Any] | None, facet: str) -> dict[int, dict[str, Any]]:
    if not brief:
        return {}
    order = (brief.get("new_version", {}).get(facet) or {}).get("order", [])
    return {int(item["index"]): item for item in order if "index" in item}


def compute_facet_state(
    facet: str,
    packets: list[Packet],
    grants: list[dict[str, Any]],
    authorized_results: set[str],
    authorized_packets: set[str],
    brief: dict[str, Any] | None,
    old_locators: dict[str, dict[str, Any]],
    admitted_packet_ids: set[str] | None = None,
) -> dict[str, Any]:
    facet_grants = [grant for grant in grants if grant["facet"] == facet and _is_approved(grant["status"])]

    claims: list[dict[str, Any]] = []
    for packet in packets:
        if admitted_packet_ids is not None and packet.packet_id not in admitted_packet_ids:
            continue
        strip = packet.strips.get(facet)
        if strip is None:
            continue
        packet_authorized = (
            packet.corpus != "new"
            or (packet.result_number in authorized_results)
            or (packet.packet_id in authorized_packets)
        )
        for bucket in strip.buckets:
            claims.append(
                {
                    "facet": facet,
                    "index": bucket.index,
                    "name": bucket.name,
                    "count": bucket.count,
                    "packet_id": packet.packet_id,
                    "result_number": packet.result_number,
                    "corpus": packet.corpus,
                    "batch_id": packet.batch_id,
                    "offset_key": strip.offset_key,
                    "wire_offset": strip.wire_offset,
                    "position_source": strip.position_source,
                    "authorized": packet_authorized,
                }
            )

    slots: dict[int, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []

    def slot(index: int) -> dict[str, Any]:
        return slots.setdefault(
            index,
            {"index": index, "name": None, "count": None, "state": "empty", "sources": [], "conflict": False},
        )

    # 1) Approved relocation / reuse grants place authoritative old buckets.
    for grant in facet_grants:
        index = int(grant["new_index"])
        target = slot(index)
        old_locator = None
        for result_number in grant["authorized_result_numbers"]:
            old_locator = old_locators["by_result"].get(result_number)
            if old_locator:
                break
        if old_locator is None:
            for packet_id in grant["authorized_packet_ids"]:
                old_locator = old_locators["by_packet"].get(packet_id)
                if old_locator:
                    break
        if target["name"] is None:
            target["name"] = grant["bucket"]
            target["count"] = grant["old_count"] if grant["reuse_count"] else None
            target["state"] = "reused-approved"
        target["sources"].append(
            {
                "kind": "relocation-grant",
                "approval_id": grant["approval_id"],
                "table_id": grant["table_id"],
                "old_index": grant["old_index"],
                "new_index": index,
                "reuse_count": grant["reuse_count"],
                "old_count": grant["old_count"],
                "batch_id": grant["batch_id"],
                "old_packet": old_locator
                and {
                    "packet_id": old_locator["packet_id"],
                    "result_number": old_locator["result_number"],
                    "path": old_locator["path"],
                    "wire": old_locator["strips"].get(facet),
                },
                "note": grant["note"],
            }
        )

    # 2) Authorized new-version pages corroborate or fill slots.
    for claim in claims:
        if claim["corpus"] != "new" or not claim["authorized"]:
            continue
        target = slot(claim["index"])
        evidence = {
            "kind": "new-page",
            "packet_id": claim["packet_id"],
            "result_number": claim["result_number"],
            "batch_id": claim["batch_id"],
            "wire_param": claim["offset_key"],
            "wire_offset": claim["wire_offset"],
            "count": claim["count"],
        }
        if target["name"] is None:
            target["name"] = claim["name"]
            target["count"] = claim["count"]
            target["state"] = "new-confirmed"
            target["sources"].append(evidence)
        elif target["name"] == claim["name"] and (target["count"] is None or target["count"] == claim["count"]):
            if target["count"] is None and claim["count"] is not None:
                target["count"] = claim["count"]
            target["sources"].append(evidence)
            if target["state"] == "reused-approved":
                target["state"] = "reused-corroborated"
        else:
            target["conflict"] = True
            target["sources"].append(evidence)
            conflicts.append(
                {
                    "type": "slot-content-mismatch",
                    "index": claim["index"],
                    "authoritative": {"name": target["name"], "count": target["count"]},
                    "new_page": {"name": claim["name"], "count": claim["count"], "packet_id": claim["packet_id"]},
                }
            )

    # 3) Unauthorized new claims are never placed, but their assertions remain
    #    visible so duplicate-bucket contradictions cannot be hidden.
    unauthorized_claims = [claim for claim in claims if claim["corpus"] == "new" and not claim["authorized"]]

    assertions: list[dict[str, Any]] = []
    for grant in facet_grants:
        assertions.append(
            {
                "bucket": grant["bucket"],
                "index": int(grant["new_index"]),
                "ref": f"grant:{grant['approval_id']}",
                "authoritative": True,
            }
        )
    for claim in claims:
        if claim["corpus"] == "new":
            assertions.append(
                {
                    "bucket": claim["name"],
                    "index": claim["index"],
                    "ref": f"packet:{claim['packet_id']}",
                    "result_number": claim["result_number"],
                    "authoritative": claim["authorized"],
                }
            )
    bucket_indices: dict[str, set[int]] = defaultdict(set)
    bucket_claims: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for assertion in assertions:
        bucket_indices[assertion["bucket"]].add(assertion["index"])
        bucket_claims[assertion["bucket"]].append(assertion)
    duplicate_bucket_conflicts = [
        {
            "type": "duplicate-bucket-across-slots",
            "bucket": bucket,
            "indices": sorted(indices),
            "assertions": bucket_claims[bucket],
        }
        for bucket, indices in sorted(bucket_indices.items())
        if len(indices) > 1
    ]
    conflicts.extend(duplicate_bucket_conflicts)

    referenced_indices = [item["index"] for item in assertions]
    domain_max = max(referenced_indices) if referenced_indices else -1
    covered = {index for index, target in slots.items() if target["name"] is not None and not target["conflict"]}
    gaps = gap_intervals(domain_max, covered) if domain_max >= 0 else []

    brief_map = _brief_index_map(brief, facet)
    order: list[dict[str, Any]] = []
    brief_alignment: list[dict[str, Any]] = []
    for index in range(0, max(domain_max, max(brief_map, default=-1)) + 1):
        target = slots.get(index)
        brief_entry = brief_map.get(index)
        if target is not None and target["name"] is not None:
            order.append(
                {
                    "index": index,
                    "name": target["name"],
                    "count": target["count"],
                    "state": target["state"],
                    "conflict": target["conflict"],
                    "evidence_refs": [
                        source.get("approval_id") or source.get("packet_id") for source in target["sources"]
                    ],
                }
            )
            if brief_entry:
                matches = target["name"] == brief_entry.get("name") and (
                    brief_entry.get("count") is None or target["count"] == brief_entry.get("count")
                )
                brief_alignment.append(
                    {
                        "index": index,
                        "brief": {"name": brief_entry.get("name"), "count": brief_entry.get("count")},
                        "ledger": {"name": target["name"], "count": target["count"], "state": target["state"]},
                        "status": "confirmed" if matches else "mismatch",
                    }
                )
            else:
                brief_alignment.append(
                    {
                        "index": index,
                        "brief": None,
                        "ledger": {"name": target["name"], "count": target["count"], "state": target["state"]},
                        "status": "evidence-only",
                    }
                )
        else:
            gap_entry = next((gap for gap in gaps if gap["start"] <= index <= gap["end"]), None)
            annotation = {
                "index": index,
                "brief": brief_entry or None,
                "ledger": None,
                "status": "pending-evidence" if brief_entry else "unexplained-gap",
                "gap_interval": [gap_entry["start"], gap_entry["end"]] if gap_entry else None,
            }
            brief_alignment.append(annotation)

    for gap in gaps:
        for index in gap["indices"]:
            if index in brief_map:
                gap["brief_expected"] = {
                    "name": brief_map[index].get("name"),
                    "count": brief_map[index].get("count"),
                    "source": (brief or {}).get("source", "task-brief"),
                }

    authoritative_duplicates = [
        conflict
        for conflict in duplicate_bucket_conflicts
        if len({item["index"] for item in conflict["assertions"] if item["authoritative"]}) > 1
    ]
    slot_mismatch_conflicts = [
        conflict for conflict in conflicts if conflict.get("type") == "slot-content-mismatch"
    ]
    blocking_conflicts = slot_mismatch_conflicts + authoritative_duplicates
    complete = (
        not gaps
        and not blocking_conflicts
        and all(item["count"] is not None for item in order)
    )

    reused = [
        {
            "facet": facet,
            "new_index": index,
            "bucket": target["name"],
            "count": target["count"],
            "state": target["state"],
            "sources": target["sources"],
        }
        for index, target in sorted(slots.items())
        if target["name"] is not None and any(source["kind"] == "relocation-grant" for source in target["sources"])
    ]

    return {
        "facet": facet,
        "complete": complete,
        "domain_max_index": domain_max,
        "order": order,
        "brief_alignment": brief_alignment,
        "reused": reused,
        "gaps": gaps,
        "conflicts": conflicts,
        "blocking_conflicts": blocking_conflicts,
        "unauthorized_claims": [
            {
                "packet_id": claim["packet_id"],
                "result_number": claim["result_number"],
                "index": claim["index"],
                "bucket": claim["name"],
                "count": claim["count"],
                "wire_param": claim["offset_key"],
            }
            for claim in unauthorized_claims
        ],
    }


def reconcile(
    packets: list[Packet],
    query: dict[str, Any],
    grant_tables: list[dict[str, Any]],
    signoffs: list[dict[str, Any]],
    brief: dict[str, Any] | None = None,
    only_facets: list[str] | None = None,
) -> dict[str, Any]:
    target_signature = constraint_signature(query.get("filters", {}) or {})
    grants = flatten_grants(grant_tables)
    authorized_results, authorized_packets = authorization_sets(grants, signoffs)
    old_locators = _old_locators(packets)

    rejections: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    accepted: list[Packet] = []
    seen_fingerprints: dict[str, str] = {}

    for packet in sorted(packets, key=lambda item: (item.path, item.packet_id)):
        diffs = signature_diff(target_signature, packet.signature)
        if diffs:
            rejections.append(
                {
                    "code": "constraint_mismatch",
                    "packet_id": packet.packet_id,
                    "result_number": packet.result_number,
                    "corpus": packet.corpus,
                    "path": packet.path,
                    "reason": "请求筛选约束与原分面查询不一致，不能用于填洞",
                    "diffs": diffs,
                }
            )
            continue
        if packet.content_fingerprint in seen_fingerprints:
            duplicates.append(
                {
                    "code": "duplicate_resend",
                    "packet_id": packet.packet_id,
                    "result_number": packet.result_number,
                    "path": packet.path,
                    "duplicate_of": seen_fingerprints[packet.content_fingerprint],
                    "reason": "与已收录回条内容指纹相同的重复重送",
                }
            )
            continue
        seen_fingerprints[packet.content_fingerprint] = packet.packet_id
        accepted.append(packet)

    for packet in accepted:
        if packet.corpus == "new" and not (
            packet.result_number in authorized_results or packet.packet_id in authorized_packets
        ):
            rejections.append(
                {
                    "code": "unauthorized_result",
                    "packet_id": packet.packet_id,
                    "result_number": packet.result_number,
                    "corpus": packet.corpus,
                    "path": packet.path,
                    "reason": "结果号未出现在任何已批准搬迁单或批量签认的授权清单中",
                }
            )

    universe = list(query.get("facet_fields") or sorted({facet for packet in packets for facet in packet.strips}))
    if only_facets is not None:
        universe = [facet for facet in universe if facet in set(only_facets)]

    admitted_packet_ids = {packet.packet_id for packet in accepted}
    facet_reports = {
        facet: compute_facet_state(
            facet,
            packets,
            grants,
            authorized_results,
            authorized_packets,
            brief,
            old_locators,
            admitted_packet_ids,
        )
        for facet in universe
    }

    return {
        "query_id": query.get("query_id"),
        "target_constraint_signature": target_signature,
        "target_constraint_signature_key": signature_key(target_signature),
        "authorized_result_numbers": sorted(authorized_results),
        "authorized_packet_ids": sorted(authorized_packets),
        "facets": facet_reports,
        "rejections": rejections,
        "duplicate_resends": duplicates,
        "all_facets_complete": all(report["complete"] for report in facet_reports.values()) if facet_reports else False,
    }


def verify_batch(
    batch: dict[str, Any],
    packets: list[Packet],
    query: dict[str, Any],
    grant_tables: list[dict[str, Any]],
    signoffs: list[dict[str, Any]],
    brief: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Incremental verification scoped to the facets a batch sign-off touches."""
    universe = list(query.get("facet_fields") or [])
    affected = list(batch.get("scope_facets") or [])
    if not affected:
        touched: set[str] = set()
        for entry in batch.get("entries", []) or []:
            if isinstance(entry, dict) and entry.get("facet"):
                touched.add(str(entry["facet"]))
        for result_number in batch.get("authorized_result_numbers", []) or []:
            for packet in packets:
                if packet.result_number == str(result_number):
                    touched.update(packet.strips)
        affected = sorted(touched) or universe
    affected = [facet for facet in affected if facet in universe or True]
    scoped = reconcile(packets, query, grant_tables, signoffs, brief, only_facets=affected)
    return {
        "batch_id": batch.get("batch_id") or batch.get("id"),
        "arrived_at": batch.get("arrived_at"),
        "decision": batch.get("decision", batch.get("status", "approved")),
        "affected_facets": affected,
        "skipped_facets": [facet for facet in universe if facet not in affected],
        "mode": "incremental-scoped",
        "facet_reports": scoped["facets"],
        "verdict": {
            facet: {
                "complete": report["complete"],
                "gaps": report["gaps"],
                "conflicts": len(report["conflicts"]),
                "blocking_conflicts": len(report["blocking_conflicts"]),
            }
            for facet, report in scoped["facets"].items()
        },
    }


# ---------------------------------------------------------------------------
# Pre-send full-table plan
# ---------------------------------------------------------------------------

def build_full_table_plan(query: dict[str, Any], facet_limit: int = 100) -> dict[str, Any]:
    facets = list(query.get("facet_fields") or [])
    kwargs: dict[str, Any] = {"facet": facets, "limit": 0}
    for facet in facets:
        kwargs[f"{facet}_facetLimit"] = int(facet_limit)
    wire_params = dotted_wire_params(kwargs)

    checks: list[dict[str, Any]] = []

    def add_check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add_check("facet-only-limit-zero", kwargs.get("limit") == 0, "limit=0，不取回记录，只取分面")
    add_check(
        "all-original-facets-requested",
        set(facets) == set(query.get("facet_fields") or []),
        f"facet={facets}",
    )
    target_signature = constraint_signature(query.get("filters", {}) or {})
    plan_signature = constraint_signature(wire_params)
    diffs = signature_diff(target_signature, plan_signature)
    add_check(
        "original-constraints-preserved",
        not diffs,
        "筛选约束指纹一致" if not diffs else "; ".join(diffs),
    )
    missing_limit = [facet for facet in facets if not isinstance(kwargs.get(f"{facet}_facetLimit"), int)]
    add_check(
        "per-facet-full-page-limit",
        not missing_limit and facet_limit > 0,
        f"每个分面以 <facet>.facetLimit={facet_limit} 整表取回，长缺口按区间处理而非逐格翻页",
    )
    offsets = [key for key in wire_params if key.endswith(".facetOffset")]
    add_check(
        "starts-at-page-zero",
        not offsets or all(wire_params[key] == 0 for key in offsets),
        "新整表从各分面 offset=0 开始",
    )
    return {
        "pygbif_kwargs": kwargs,
        "wire_params_preview": wire_params,
        "checks": checks,
        "ok": all(check["ok"] for check in checks),
        "note": "真正发出前必须全部检查通过；本计划只描述参数，不发起网络请求",
    }


def interval_paging_ranges(facet_report: dict[str, Any], page_size: int = 100) -> list[dict[str, Any]]:
    """Turn compressed gap intervals into bulk paging ranges (no cell-by-cell walk)."""
    ranges: list[dict[str, Any]] = []
    for gap in facet_report.get("gaps", []):
        start, end = gap["start"], gap["end"]
        offset = start
        while offset <= end:
            chunk_end = min(end, offset + page_size - 1)
            ranges.append(
                {
                    "facet": facet_report["facet"],
                    "offset": offset,
                    "limit": chunk_end - offset + 1,
                    "interval": [start, end],
                }
            )
            offset = chunk_end + 1
    return ranges
