"""Loading and normalization of locally saved pygbif query replies.

A saved packet may be either:

* a wrapper::

    {"packet_id": ..., "result_number": ..., "corpus": "old|new",
     "request": {"params": { ...actual query params... }},
     "response": { ...raw GBIF SearchResponse... }}

* a raw GBIF JSON response, with request params taken from a sibling
  ``<name>.request.json`` sidecar or from a ``_request.params`` key.

Page positions are always derived from the recorded *request* parameters via
:mod:`facetledger.wire`; the response's record paging meta is retained only for
cross-checking.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .wire import (
    constraint_signature,
    facet_wire_positions,
    normalize_facet_name,
    signature_key,
)

CORPUS_ALIASES = {
    "old": "old",
    "v1": "old",
    "version1": "old",
    "frozen": "old",
    "legacy": "old",
    "旧版": "old",
    "旧": "old",
    "new": "new",
    "v2": "new",
    "version2": "new",
    "current": "new",
    "新版": "new",
    "新": "new",
}


@dataclass
class Bucket:
    name: str
    count: int | None
    index: int
    in_page_position: int


@dataclass
class FacetStrip:
    facet: str
    wire_offset: int
    wire_limit: int | None
    offset_key: str | None
    limit_key: str | None
    position_source: str
    response_offset: int | None
    response_limit: int | None
    response_end_of_records: bool | None
    buckets: list[Bucket] = field(default_factory=list)


@dataclass
class Packet:
    packet_id: str
    result_number: str | None
    corpus: str
    batch_id: str | None
    path: str
    params: dict[str, Any]
    signature: dict[str, Any]
    signature_key: str
    strips: dict[str, FacetStrip]
    response: dict[str, Any]
    content_fingerprint: str

    def facet_claims(self) -> list[tuple[str, FacetStrip, Bucket]]:
        claims: list[tuple[str, FacetStrip, Bucket]] = []
        for facet, strip in self.strips.items():
            for bucket in strip.buckets:
                claims.append((facet, strip, bucket))
        return claims


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_params(data: dict[str, Any], path: Path) -> dict[str, Any]:
    request = data.get("request")
    if isinstance(request, dict) and isinstance(request.get("params"), dict):
        return dict(request["params"])
    if isinstance(data.get("params"), dict):
        return dict(data["params"])
    sidecar = path.parent / (path.stem + ".request.json")
    if sidecar.exists():
        sidecar_data = _read_json(sidecar)
        if isinstance(sidecar_data, dict):
            if isinstance(sidecar_data.get("params"), dict):
                return dict(sidecar_data["params"])
            return dict(sidecar_data)
    embedded = data.get("_request")
    if isinstance(embedded, dict) and isinstance(embedded.get("params"), dict):
        return dict(embedded["params"])
    return {}


def _extract_response(data: dict[str, Any]) -> dict[str, Any]:
    response = data.get("response")
    if isinstance(response, dict):
        return response
    return data


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _normalize_corpus(value: Any) -> str:
    if value is None:
        return "unknown"
    return CORPUS_ALIASES.get(str(value).strip().lower(), str(value).strip().lower())


def build_packet(path: Path, data: dict[str, Any] | None = None) -> Packet:
    data = data if data is not None else _read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"packet {path} must contain a JSON object")

    params = _extract_params(data, path)
    response = _extract_response(data)

    packet_id = _as_str(data.get("packet_id") or data.get("id") or path.stem) or path.stem
    result_number = _as_str(
        data.get("result_number")
        or data.get("resultNumber")
        or data.get("result_id")
        or data.get("resultId")
    )
    corpus = _normalize_corpus(data.get("corpus") or data.get("version") or data.get("generation"))
    batch_id = _as_str(data.get("batch_id") or data.get("batch") or data.get("signoff_batch"))

    positions = facet_wire_positions(params)
    strips: dict[str, FacetStrip] = {}
    raw_facets = response.get("facets")
    if isinstance(raw_facets, list):
        for block in raw_facets:
            if not isinstance(block, dict) or "field" not in block:
                continue
            facet = normalize_facet_name(str(block["field"]))
            position = positions.get(facet) or {"offset": None, "limit": None, "offset_key": None, "limit_key": None}
            response_offset = block.get("offset")
            wire_offset = position["offset"]
            position_source = "request-param"
            if wire_offset is None:
                wire_offset = int(response_offset) if isinstance(response_offset, int) else 0
                position_source = "response-meta-fallback"

            buckets: list[Bucket] = []
            raw_buckets = block.get("facets")
            if isinstance(raw_buckets, list):
                for page_position, raw_bucket in enumerate(raw_buckets):
                    if not isinstance(raw_bucket, dict) or "name" not in raw_bucket:
                        continue
                    count = raw_bucket.get("count")
                    buckets.append(
                        Bucket(
                            name=str(raw_bucket["name"]),
                            count=int(count) if isinstance(count, (int, float)) else None,
                            index=int(wire_offset) + page_position,
                            in_page_position=page_position,
                        )
                    )

            strips[facet] = FacetStrip(
                facet=facet,
                wire_offset=int(wire_offset),
                wire_limit=position["limit"],
                offset_key=position["offset_key"],
                limit_key=position["limit_key"],
                position_source=position_source,
                response_offset=response_offset if isinstance(response_offset, int) else None,
                response_limit=block.get("limit") if isinstance(block.get("limit"), int) else None,
                response_end_of_records=response.get("endOfRecords")
                if isinstance(response, dict)
                else None,
                buckets=buckets,
            )

    signature = constraint_signature(params)
    fingerprint_material = {
        "corpus": corpus,
        "signature": signature,
        "strips": [
            {
                "facet": facet,
                "offset": strip.wire_offset,
                "buckets": [(bucket.name, bucket.count) for bucket in strip.buckets],
            }
            for facet, strip in sorted(strips.items())
        ],
    }
    content_fingerprint = signature_key(fingerprint_material)

    return Packet(
        packet_id=packet_id,
        result_number=result_number,
        corpus=corpus,
        batch_id=batch_id,
        path=str(path),
        params=params,
        signature=signature,
        signature_key=signature_key(signature),
        strips=strips,
        response=response,
        content_fingerprint=content_fingerprint,
    )


def load_packets(packets_dir: str | Path) -> list[Packet]:
    """Load every ``*.json`` packet under ``packets_dir`` (recursive, sorted)."""
    root = Path(packets_dir)
    if not root.exists():
        raise FileNotFoundError(f"packets directory not found: {root}")
    packets: list[Packet] = []
    for path in sorted(root.rglob("*.json")):
        if "out" in path.parts:
            continue
        packets.append(build_packet(path))
    return packets


def load_json_file(path: str | Path) -> Any:
    return _read_json(Path(path))
