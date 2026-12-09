"""Parse original request/response packets into independent evidence.

A packet is a JSON document captured by one machine.  It contains the *real*
request that was issued and the *original* bytes returned by the service.  The
archive never contacts the service again; every conclusion must cite packets
that still hash to their stored digest.

Minimal packet shape::

    {
      "packet_id": "node-a/0001",
      "machine": "node-a",
      "request": {
        "method": "GET",
        "url": "http://bucket.example/obj?versions",
        "bucket": "bucket",
        "object": "obj",
        "sent": "2026-01-01T00:00:00Z",
        "received": "2026-01-01T00:00:01Z"
      },
      "response": {
        "status": 200,
        "headers": {"Content-Type": "application/xml"},
        "body": "<ListVersionsResult>...</ListVersionsResult>",
        "received": "2026-01-01T00:00:01Z",
        "body_sha256": "..."
      },
      "clock": {"offset": 30, "uncertainty": 2, "drift": 0}
    }

``body`` may instead be ``body_base64`` for non-UTF-8 payloads, or
``body_file`` relative to the archive root.  If a digest is supplied it is
verified; every evidence row records the digest of the packet as stored.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from .clock import (
    ClockModel,
    ClockRegistry,
    Interval,
    event_interval,
    format_time,
    interval_for_observation,
    parse_time,
)


def canonical_json(value: Any) -> bytes:
    """Canonical JSON used for all persisted evidence and catalogs."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def sha256_hex(value: bytes) -> str:
    """SHA-256 hex digest."""
    return hashlib.sha256(value).hexdigest()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _child(element: ET.Element, name: str) -> Optional[ET.Element]:
    for child in element:
        if _local(child.tag) == name:
            return child
    return None


def _text(element: Optional[ET.Element], name: str) -> Optional[str]:
    node = _child(element, name) if element is not None else None
    if node is None or node.text is None:
        return None
    return node.text


def _find_all(root: ET.Element, name: str) -> list[ET.Element]:
    return [node for node in root.iter() if _local(node.tag) == name]


@dataclass(frozen=True)
class Body:
    """The immutable body identity of a version."""

    etag: Optional[str] = None
    size: Optional[int] = None
    last_modified: Optional[str] = None

    @classmethod
    def from_fields(
            cls,
            etag: Optional[str] = None,
            size: Any = None,
            last_modified: Optional[str] = None,
    ) -> "Body":
        """Normalize optional wire fields."""
        clean_etag = etag.replace('"', "").strip() if etag else None
        try:
            clean_size = int(size) if size is not None else None
        except (TypeError, ValueError):
            clean_size = None
        return cls(clean_etag, clean_size, last_modified or None)

    def key(self) -> tuple[Optional[str], Optional[int]]:
        """Identity deciding whether two body claims describe one body."""
        return self.etag, self.size

    def to_json(self) -> dict[str, Any]:
        """Serialize this body claim."""
        return {
            "etag": self.etag,
            "size": self.size,
            "last_modified": self.last_modified,
        }


@dataclass(frozen=True)
class Evidence:
    """One independently checkable statement recovered from a packet."""

    KIND_VERSION = "version"
    KIND_HEAD = "head"
    KIND_TAG = "tag"
    KIND_TAG_CLEAR = "tag_clear"
    KIND_DELETE_VERSION = "delete_version"
    KIND_DELETE_MARKER = "delete_marker"

    evidence_id: str
    packet_id: str
    packet_hash: str
    machine: str
    bucket: str
    key: str
    kind: str
    version_id: str
    body: Body
    created_low: Optional[float] = None
    created_high: Optional[float] = None
    observed_low: Optional[float] = None
    observed_high: Optional[float] = None
    is_latest: Optional[bool] = None
    delete_marker: bool = False
    tags: Optional[dict[str, str]] = None
    tags_clear: bool = False
    request: dict[str, Any] = field(default_factory=dict)
    response: dict[str, Any] = field(default_factory=dict)
    clock: dict[str, Any] = field(default_factory=dict)
    status: Optional[int] = None
    ordinal: int = 0

    @property
    def created(self) -> Optional[Interval]:
        """Interval during which the version/body existed by this packet."""
        if self.created_low is None or self.created_high is None:
            return None
        return Interval(self.created_low, self.created_high)

    @property
    def observed(self) -> Optional[Interval]:
        """Interval during which this snapshot was true."""
        if self.observed_low is None or self.observed_high is None:
            return None
        return Interval(self.observed_low, self.observed_high)

    def to_row(self) -> dict[str, Any]:
        """Serialize for the SQLite evidence index."""
        tags = (
            json.dumps(self.tags, sort_keys=True) if self.tags is not None
            else None
        )
        return {
            "evidence_id": self.evidence_id,
            "packet_id": self.packet_id,
            "packet_hash": self.packet_hash,
            "machine": self.machine,
            "bucket": self.bucket,
            "key": self.key,
            "kind": self.kind,
            "version_id": self.version_id,
            "etag": self.body.etag,
            "size": self.body.size,
            "last_modified": self.body.last_modified,
            "created_low": self.created_low,
            "created_high": self.created_high,
            "observed_low": self.observed_low,
            "observed_high": self.observed_high,
            "is_latest": self.is_latest,
            "delete_marker": int(self.delete_marker),
            "tags": tags,
            "tags_clear": int(self.tags_clear),
            "request_json": json.dumps(
                self.request, sort_keys=True, default=str),
            "response_json": json.dumps(
                self.response, sort_keys=True, default=str),
            "clock_json": json.dumps(self.clock, sort_keys=True),
            "status": self.status,
            "ordinal": self.ordinal,
        }


def _query(url: str) -> dict[str, list[str]]:
    try:
        return parse_qs(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return {}


def _one(query: Mapping[str, list[str]], *names: str) -> Optional[str]:
    for name in names:
        values = query.get(name)
        if values:
            return values[-1]
    return None


def _split_target(url: str) -> tuple[Optional[str], Optional[str]]:
    parts = urlsplit(url)
    segments = [unquote(part) for part in parts.path.split("/") if part]
    if len(segments) >= 2:
        return segments[0], "/".join(segments[1:])
    if len(segments) == 1:
        return segments[0], None
    return None, None


def _body_bytes(response: Mapping[str, Any]) -> bytes:
    if response.get("body_base64") is not None:
        try:
            return base64.b64decode(response["body_base64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("response body_base64 is invalid") from exc
    body = response.get("body", response.get("body_text"))
    if body is None:
        return b""
    if isinstance(body, (dict, list)):
        return canonical_json(body)
    if isinstance(body, bytes):
        return body
    return str(body).encode("utf-8")


def _canonical_packet(packet: Mapping[str, Any]) -> Any:
    """Canonical packet representation for hashing.

    ``body`` and ``body_base64`` are two representations of the same bytes.
    Normalize them before hashing so a re-encoded packet still matches the
    digest that was recorded when it was first captured.
    """
    normalized = dict(packet)
    response = normalized.get("response")
    if isinstance(response, Mapping):
        response = dict(response)
        if (
            response.get("body_base64") is not None
            and response.get("body") is None
            and response.get("body_sha256") is None
        ):
            try:
                text = base64.b64decode(
                    response["body_base64"], validate=True).decode("utf-8")
            except (binascii.Error, ValueError, UnicodeDecodeError):
                text = None
            if text is not None:
                response["body"] = text
                response.pop("body_base64", None)
        normalized["response"] = response
    return normalized


def packet_digest(packet: Mapping[str, Any]) -> str:
    """Digest of a packet as stored, independent of its stated digest."""
    return sha256_hex(canonical_json(_canonical_packet(packet)))


def _clock_for(
        packet: Mapping[str, Any],
        machines: Optional[ClockRegistry],
) -> tuple[str, ClockModel]:
    machine = str(
        packet.get("machine")
        or packet.get("node")
        or packet.get("host")
        or ""
    )
    override = packet.get("clock")
    registry = machines or ClockRegistry()
    return machine, registry.resolve(machine or None, override)


def _sent(packet: Mapping[str, Any], request: Mapping[str, Any]) -> Any:
    return (
        request.get("sent")
        or request.get("request_time")
        or packet.get("sent")
        or packet.get("request_time")
    )


def _received(packet: Mapping[str, Any], response: Mapping[str, Any]) -> Any:
    return (
        response.get("received")
        or response.get("response_time")
        or packet.get("received")
        or packet.get("response_time")
        or _sent(packet, packet.get("request") or {})
    )


def _wire_timestamp(*values: Any) -> Optional[str]:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)):
            return format_time(float(value))
    return None


def parse_packet(
        packet: Mapping[str, Any],
        machines: Optional[ClockRegistry] = None,
        *,
        root: Any = None,
) -> list[Evidence]:
    """Turn one packet into zero or more independently checkable evidence rows.

    Unsupported operations produce no rows (never guesses).  A packet whose
    stated digest disagrees with its canonical bytes raises ``ValueError``.
    """
    if not isinstance(packet, Mapping):
        raise TypeError("packet must be a JSON object")

    request = packet.get("request") or {}
    response = packet.get("response") or {}
    if not isinstance(request, Mapping) or not isinstance(response, Mapping):
        raise TypeError("packet request/response must be objects")

    stated = packet.get("sha256") or packet.get("packet_sha256")
    digest = packet_digest(packet)
    if stated is not None and str(stated) != digest:
        raise ValueError(
            f"packet {packet.get('packet_id', '?')} digest mismatch")

    packet_id = str(
        packet.get("packet_id")
        or packet.get("id")
        or f"packet-{digest[:16]}"
    )
    machine, clock = _clock_for(packet, machines)

    # Response timestamps (LastModified, etc.) are generated by the service
    # in UTC.  They are *not* read from the capturing machine's clock, so the
    # machine offset must never be applied to them.  A packet may declare a
    # separate server clock bound; by default the service clock is exact UTC.
    server_clock = ClockModel.from_json(packet.get("server_clock"))

    sent = _sent(packet, request)
    received = _received(packet, response)
    try:
        observation = interval_for_observation(clock, sent, received)
    except ValueError as exc:
        raise ValueError(f"packet {packet_id}: {exc}") from exc

    url = str(request.get("url") or request.get("path") or "")
    query = _query(url)
    method = str(request.get("method") or "").upper()
    operation = str(
        request.get("operation") or packet.get("operation") or ""
    ).lower().replace("-", "_")

    bucket = request.get("bucket")
    key = request.get("object") or request.get("key") or request.get("name")
    if bucket is None or key is None:
        url_bucket, url_key = _split_target(url)
        bucket = bucket if bucket is not None else url_bucket
        key = key if key is not None else url_key
    bucket = str(bucket) if bucket is not None else ""
    key = str(key) if key is not None else ""

    headers = {
        str(name).lower(): str(value)
        for name, value in (response.get("headers") or {}).items()
    }
    status_raw = response.get("status", response.get("status_code"))
    try:
        status = int(status_raw) if status_raw is not None else None
    except (TypeError, ValueError):
        status = None

    body_bytes = _body_bytes(response)
    body_digest = sha256_hex(body_bytes)
    stated_body = response.get("body_sha256")
    if stated_body is not None and str(stated_body) != body_digest:
        raise ValueError(f"packet {packet_id}: response body digest mismatch")

    response_view = {
        "status": status,
        "headers": headers,
        "body_sha256": body_digest,
        "received": _wire_timestamp(received),
    }
    if stated_body is not None:
        response_view["body_sha256_verified"] = True
    elif response.get("body") is not None:
        response_view["body"] = str(response["body"])
    request_view = {
        "method": method,
        "url": url,
        "bucket": bucket or None,
        "object": key or None,
        "sent": _wire_timestamp(sent),
    }
    for name in ("version_id", "versionId"):
        if request.get(name) is not None:
            request_view["version_id"] = str(request[name])


    def make(
            *,
            kind: str,
            version_id: Optional[str] = None,
            body: Optional[Body] = None,
            created: Optional[Any] = None,
            is_latest: Optional[bool] = None,
            delete_marker: Optional[bool] = None,
            tags: Optional[Mapping[str, str]] = None,
            tags_clear: bool = False,
            ordinal: int = 0,
            status_override: Optional[int] = None,
    ) -> Evidence:
        if created is None:
            created_interval = observation
        else:
            created_interval = event_interval(
                server_clock,
                created,
                observation=observation,
            )
        vid = "" if version_id is None else str(version_id)
        return Evidence(
            evidence_id=f"{packet_id}#{ordinal}",
            packet_id=packet_id,
            packet_hash=digest,
            machine=machine,
            bucket=bucket,
            key=key,
            kind=kind,
            version_id=vid,
            body=body or Body(),
            created_low=created_interval.low,
            created_high=created_interval.high,
            observed_low=observation.low,
            observed_high=observation.high,
            is_latest=is_latest,
            delete_marker=bool(delete_marker),
            tags=dict(tags) if tags is not None else None,
            tags_clear=tags_clear,
            request=request_view,
            response=response_view,
            clock={
                "capture": clock.to_json(),
                "server": server_clock.to_json(),
            },
            status=status if status_override is None else status_override,
            ordinal=ordinal,
        )

    def decode_user_tags(text: Optional[str]) -> Optional[dict[str, str]]:
        if text is None:
            return None
        tags: dict[str, str] = {}
        for pair in text.split("&"):
            if not pair:
                continue
            name, _, value = pair.partition("=")
            tags[unquote(name)] = unquote(value)
        return tags

    def version_from_element(
            element: ET.Element,
            ordinal: int,
            *,
            forced_marker: Optional[bool] = None,
    ) -> Evidence:
        last_modified = _text(element, "LastModified")
        is_latest_text = _text(element, "IsLatest")
        is_latest = (
            is_latest_text.lower() == "true" if is_latest_text is not None
            else None
        )
        marker = (
            forced_marker if forced_marker is not None
            else _local(element.tag) == "DeleteMarker"
        )
        return make(
            kind=Evidence.KIND_VERSION,
            version_id=_text(element, "VersionId"),
            body=Body.from_fields(
                _text(element, "ETag"),
                _text(element, "Size"),
                last_modified,
            ),
            created=last_modified,
            is_latest=is_latest,
            delete_marker=marker,
            ordinal=ordinal,
        )

    def tags_from_element(
            element: ET.Element,
            ordinal: int,
            version_id: Optional[str],
    ) -> Optional[Evidence]:
        text = _text(element, "UserTags")
        if text is None:
            return None
        return make(
            kind=Evidence.KIND_TAG,
            version_id=version_id,
            tags=decode_user_tags(text) or {},
            ordinal=ordinal,
        )

    def content_from_element(element: ET.Element, ordinal: int) -> Evidence:
        last_modified = _text(element, "LastModified")
        return make(
            kind=Evidence.KIND_VERSION,
            version_id=_text(element, "VersionId") or _one(
                query, "versionId", "version-id"),
            body=Body.from_fields(
                _text(element, "ETag"),
                _text(element, "Size"),
                last_modified,
            ),
            created=last_modified,
            is_latest=True,
            ordinal=ordinal,
        )

    def tags_from_body(ordinal: int, version_id: Optional[str]) -> Evidence:
        tags: dict[str, str] = {}
        if body_bytes:
            try:
                tree = ET.fromstring(body_bytes.decode("utf-8"))
            except (ET.ParseError, UnicodeDecodeError) as exc:
                raise ValueError(
                    f"packet {packet_id}: invalid tagging XML") from exc
            for tag in _find_all(tree, "Tag"):
                name = _text(tag, "Key")
                value = _text(tag, "Value")
                if name is not None:
                    tags[name] = value if value is not None else ""
        return make(
            kind=Evidence.KIND_TAG,
            version_id=version_id,
            tags=tags,
            ordinal=ordinal,
        )

    def delete_marker_version(ordinal: int) -> Evidence:
        marker_id = headers.get("x-amz-version-id")
        return make(
            kind=Evidence.KIND_DELETE_MARKER,
            version_id=marker_id,
            delete_marker=True,
            is_latest=True,
            ordinal=ordinal,
        )

    is_tagging = "tagging" in query or operation in ("get_object_tags",
                                                      "set_object_tags",
                                                      "delete_object_tags")
    if is_tagging:
        requested_version = str(
            request.get("version_id")
            or request.get("versionId")
            or _one(query, "versionId", "version-id")
            or headers.get("x-amz-version-id")
            or ""
        )
        if method == "GET":
            return [tags_from_body(0, requested_version)]
        if method in ("PUT", "POST"):
            return [tags_from_body(0, requested_version)]
        if method == "DELETE":
            return [make(
                kind=Evidence.KIND_TAG_CLEAR,
                version_id=requested_version,
                tags_clear=True,
                ordinal=0,
            )]
        return []

    if method == "DELETE" or operation in ("remove_object", "delete_object"):
        requested_version = str(
            request.get("version_id")
            or request.get("versionId")
            or _one(query, "versionId", "version-id")
            or ""
        )
        if not key:
            return []
        if not requested_version and body_bytes:
            try:
                tree = ET.fromstring(body_bytes.decode("utf-8"))
            except (ET.ParseError, UnicodeDecodeError):
                tree = None
            if tree is not None:
                rows = []
                for ordinal, deleted in enumerate(_find_all(tree, "Deleted")):
                    deleted_key = _text(deleted, "Key") or key
                    explicit = _text(deleted, "VersionId")
                    marker_version = _text(deleted, "DeleteMarkerVersionId")
                    marker_text = _text(deleted, "DeleteMarker")
                    marker = (
                        marker_text.lower() == "true"
                        if marker_text is not None else False
                    )
                    seen_versions: set[str] = set()
                    for version, is_marker in (
                            (explicit, marker and not marker_version),
                            (marker_version, True),
                    ):
                        if not version or version in seen_versions:
                            continue
                        seen_versions.add(version)
                        copied = make(
                            kind=(
                                Evidence.KIND_DELETE_MARKER
                                if is_marker else Evidence.KIND_DELETE_VERSION
                            ),
                            version_id=version,
                            delete_marker=is_marker,
                            ordinal=ordinal,
                        )
                        copied = replace(copied, key=str(deleted_key),
                                         evidence_id=(
                                             f"{packet_id}#{ordinal}:{version}"
                                         ))
                        rows.append(copied)
                return rows
        if requested_version:
            return [make(
                kind=Evidence.KIND_DELETE_VERSION,
                version_id=requested_version,
                ordinal=0,
            )]
        if headers.get("x-amz-delete-marker", "").lower() == "true":
            return [delete_marker_version(0)]
        return []

    if method == "HEAD" or operation in (
            "stat_object", "head_object", "get_object_attributes"):
        if not key:
            return []
        marker = headers.get("x-amz-delete-marker", "").lower() == "true"
        version = (
            request.get("version_id")
            or request.get("versionId")
            or _one(query, "versionId", "version-id")
            or headers.get("x-amz-version-id")
            or ""
        )
        last_modified = headers.get("last-modified")
        return [make(
            kind=(Evidence.KIND_DELETE_MARKER if marker
                  else Evidence.KIND_HEAD),
            version_id=version,
            body=Body.from_fields(
                headers.get("etag"),
                headers.get("content-length"),
                last_modified,
            ),
            created=last_modified,
            is_latest=True if version == "" else None,
            delete_marker=marker,
            ordinal=0,
        )]

    is_listing = (
        operation in ("list_object_versions", "list_objects",
                      "list_objects_v2", "list_versions")
        or "versions" in query
        or "list-type" in query
    )
    if body_bytes and is_listing:
        try:
            tree = ET.fromstring(body_bytes.decode("utf-8"))
        except (ET.ParseError, UnicodeDecodeError):
            tree = None
        if tree is not None:
            rows = []
            ordinal = 0
            for element in _find_all(tree, "Version"):
                version_row = version_from_element(element, ordinal)
                rows.append(version_row)
                tag_row = tags_from_element(
                    element, ordinal + 1, version_row.version_id)
                if tag_row is not None:
                    rows.append(tag_row)
                    ordinal += 1
                ordinal += 1
            for element in _find_all(tree, "DeleteMarker"):
                rows.append(version_from_element(
                    element, ordinal, forced_marker=True))
                ordinal += 1
            for element in _find_all(tree, "Contents"):
                content_row = content_from_element(element, ordinal)
                rows.append(content_row)
                tag_row = tags_from_element(
                    element, ordinal + 1, content_row.version_id)
                if tag_row is not None:
                    rows.append(tag_row)
                    ordinal += 1
                ordinal += 1
            if rows:
                return rows

    if method in ("PUT", "POST") and operation not in (
            "list_object_versions", "list_objects", "list_objects_v2"):
        if not key:
            return []
        version = headers.get("x-amz-version-id")
        if (
            method == "POST"
            and headers.get("x-amz-delete-marker", "").lower() == "true"
        ):
            return [delete_marker_version(0)]
        if version or status in (200, 201, 204):
            tags = None
            tag_header = request.get("headers", {}).get("x-amz-tagging")
            if tag_header:
                tags = {}
                for pair in str(tag_header).split("&"):
                    name, _, value = pair.partition("=")
                    if name:
                        tags[unquote(name)] = unquote(value)
            return [make(
                kind=Evidence.KIND_VERSION,
                version_id=version,
                body=Body.from_fields(
                    headers.get("etag"),
                    headers.get("content-length"),
                    headers.get("last-modified"),
                ),
                created=headers.get("last-modified"),
                is_latest=True,
                tags=tags,
                ordinal=0,
            )]

    # Tagging is also inferable from a version-specific tagging response.
    if headers.get("x-amz-version-id") and "tag-set" in (
            headers.get("content-type") or ""):
        return [tags_from_body(0, headers.get("x-amz-version-id"))]

    return []


def verify_packet(
        packet: Mapping[str, Any],
        machines: Optional[ClockRegistry] = None,
) -> list[Evidence]:
    """Parse a packet and verify its stated digests.

    This is the public "can this be checked independently?" entry point.
    """
    return parse_packet(packet, machines)


def evidence_json(rows: Iterable[Evidence]) -> list[dict[str, Any]]:
    """Serialize evidence for diagnostics."""
    return [row.to_row() for row in rows]
