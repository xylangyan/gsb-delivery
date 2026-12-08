"""Incremental product verification with bounded per-row and per-plan caches."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any

from edtf.catalog.model import Catalog
from edtf.catalog.planner import plan_recipient


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


class VerificationCache:
    """Cache verified plans and individual rows until their text changes."""

    def __init__(self, max_bytes: int = 64 * 1024 * 1024, max_entries: int = 4096):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self._plans: OrderedDict[str, tuple[dict, int]] = OrderedDict()
        self._rows: OrderedDict[str, tuple[dict, int]] = OrderedDict()
        self._bytes = 0
        self.stats = {
            "plan_hits": 0,
            "plan_misses": 0,
            "row_hits": 0,
            "row_misses": 0,
            "evictions": 0,
        }

    # -- plan keys -----------------------------------------------------------

    def plan_key(self, catalog: Catalog, recipient_id: str) -> str:
        recipient = catalog.recipients[recipient_id]
        archive = (
            {"start": catalog.archive[0], "end": catalog.archive[1]}
            if catalog.archive
            else None
        )
        relevant_labels = [
            {
                "id": label.id,
                "signature": label.signature,
                "edtf": label.edtf,
                "approval": label.approvals[recipient_id],
            }
            for label in sorted(catalog.labels.values(), key=lambda item: item.id)
            if label.available_for(recipient_id)
        ]
        relevant_signatures = {
            label.signature: catalog.signatures[label.signature].edtf
            for label in catalog.labels.values()
            if label.signature in catalog.signatures
        }
        retained = [
            {
                "row_id": row.row_id,
                "label": row.label,
                "signature": row.signature,
                "edtf": row.edtf,
                "retired": row.retired,
            }
            for row in recipient.retained
        ]
        return _digest(
            {
                "archive": archive,
                "scope": recipient.scope_ranges,
                "targets": recipient.targets.intervals
                if recipient.targets is not None
                else None,
                "retained": retained,
                "labels": relevant_labels,
                "signatures": relevant_signatures,
            }
        )

    def get_plan(self, key: str) -> dict | None:
        entry = self._plans.get(key)
        if entry is None:
            return None
        self._plans.move_to_end(key)
        self.stats["plan_hits"] += 1
        return entry[0]

    def put_plan(self, key: str, plan: dict) -> None:
        self.stats["plan_misses"] += 1
        self._put(self._plans, key, plan, self.max_entries // 2)

    # -- row verification ----------------------------------------------------

    @staticmethod
    def row_key(row: dict) -> str:
        payload = {
            key: value
            for key, value in row.items()
            if key not in {"parsed", "coverage"}
        }
        return _digest(payload)

    def get_row(self, key: str) -> dict | None:
        entry = self._rows.get(key)
        if entry is None:
            return None
        self._rows.move_to_end(key)
        self.stats["row_hits"] += 1
        return entry[0]

    def put_row(self, key: str, verified: dict) -> None:
        self.stats["row_misses"] += 1
        self._put(self._rows, key, verified, self.max_entries)

    # -- storage -------------------------------------------------------------

    def _put(self, store: OrderedDict, key: str, value: dict, limit: int) -> None:
        encoded = _canonical(value)
        size = len(encoded)
        previous = store.pop(key, None)
        if previous is not None:
            self._bytes -= previous[1]
        store[key] = (value, size)
        self._bytes += size
        while len(store) > limit and store:
            _, removed = store.popitem(last=False)
            self._bytes -= removed[1]
            self.stats["evictions"] += 1
        while self._bytes > self.max_bytes and store:
            _, removed = store.popitem(last=False)
            self._bytes -= removed[1]
            self.stats["evictions"] += 1

    @property
    def approximate_bytes(self) -> int:
        return self._bytes

    def clear(self) -> None:
        self._plans.clear()
        self._rows.clear()
        self._bytes = 0
        self.stats = {
            "plan_hits": 0,
            "plan_misses": 0,
            "row_hits": 0,
            "row_misses": 0,
            "evictions": 0,
        }


def _verify_row(row: dict, legacy: bool = True) -> dict | None:
    from edtf.catalog.labels import expand_edtf
    from edtf.catalog.output import read_issued_label

    text = row.get("edtf")
    if text is None:
        return dict(row)
    try:
        parsed = read_issued_label(str(text), legacy=legacy)
        coverage = expand_edtf(str(text))
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "row_id": row.get("row_id"), "edtf": text}
    return {
        **row,
        "parsed": str(parsed),
        "parsed_type": type(parsed).__name__,
        "coverage": coverage.to_json(),
    }


def verify_plans(
    catalog: Catalog,
    cache: VerificationCache | None = None,
    recipient_ids: list[str] | None = None,
    legacy: bool = True,
) -> dict:
    """Plan and verify the requested recipients, re-reading only changed rows."""

    cache = cache or VerificationCache()
    started = time.perf_counter()
    requested = (
        list(recipient_ids) if recipient_ids is not None else list(catalog.recipients)
    )
    recipients = {}
    errors = []
    for recipient_id in requested:
        key = cache.plan_key(catalog, recipient_id)
        plan = cache.get_plan(key)
        if plan is None:
            plan = plan_recipient(catalog, recipient_id).to_json()
            cache.put_plan(key, plan)
        rows = []
        for row in plan["rows"]:
            row_key = cache.row_key(row)
            verified = cache.get_row(row_key)
            if verified is None:
                verified = _verify_row(row, legacy=legacy)
                cache.put_row(row_key, verified)
            if verified and verified.get("error"):
                errors.append({"recipient": recipient_id, **verified})
            rows.append(verified)
        recipients[recipient_id] = {
            "recipient": recipient_id,
            "complete": plan["complete"],
            "row_count": plan["row_count"],
            "gaps": plan["gaps"],
            "conflicts": plan["conflicts"],
            "rows": rows,
        }
    elapsed = time.perf_counter() - started
    stats = dict(cache.stats)
    stats["seconds"] = elapsed
    return {
        "version": catalog.version,
        "recipients": recipients,
        "errors": errors,
        "ok": not errors,
        "complete": all(item["complete"] for item in recipients.values()),
        "stats": stats,
        "timings": stats,
        "cache_bytes": cache.approximate_bytes,
    }
