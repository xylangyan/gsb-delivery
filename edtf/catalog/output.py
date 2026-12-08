"""Read issued delivery rows back through the legacy EDTF entry point."""

from __future__ import annotations

from typing import TYPE_CHECKING

from edtf import parse_edtf
from edtf.catalog.labels import expand_edtf
from edtf.convert import old_specs_to_new_specs_expression

if TYPE_CHECKING:
    from edtf.catalog.store import CatalogStore


def read_issued_label(text: str, legacy: bool = False):
    expression = old_specs_to_new_specs_expression(text) if legacy else text
    return parse_edtf(expression)


def read_delivery(
    store: CatalogStore,
    version: int | None = None,
    recipient_ids: list[str] | None = None,
    legacy: bool = True,
) -> dict:
    """Re-open a stored product and validate every row by re-parsing it."""

    index = store.read_index()
    if version is None:
        version = index["current_version"]
    entry = next(
        (item for item in index["versions"] if item["version"] == version),
        None,
    )
    if entry is None:
        raise KeyError(f"unknown version: {version}")
    requested = recipient_ids or sorted(entry["deliveries"])
    rows_by_recipient = {}
    errors = []
    for recipient_id in requested:
        delivery_id = entry["deliveries"].get(recipient_id)
        if not delivery_id:
            errors.append(
                {"recipient": recipient_id, "error": "no delivery for recipient"}
            )
            continue
        record = store.read_delivery(delivery_id)
        rows = []
        for row in record["rows"]:
            text = row.get("edtf")
            if text is None:
                rows.append(dict(row))
                continue
            try:
                parsed = read_issued_label(str(text), legacy=legacy)
                coverage = expand_edtf(str(text))
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "recipient": recipient_id,
                        "row_id": row.get("row_id"),
                        "edtf": text,
                        "error": str(exc),
                    }
                )
                continue
            rows.append(
                {
                    **row,
                    "parsed": str(parsed),
                    "parsed_type": type(parsed).__name__,
                    "coverage": coverage.to_json(),
                }
            )
        rows_by_recipient[recipient_id] = rows
    return {
        "version": version,
        "snapshot": entry["snapshot"],
        "recipients": rows_by_recipient,
        "errors": errors,
        "ok": not errors,
    }
