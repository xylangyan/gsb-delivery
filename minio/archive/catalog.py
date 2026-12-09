"""Point-in-time catalog construction.

The catalog is built only from evidence rows, and each row points back to an
original packet hash.  Its rules are deliberately conservative:

* body identity is version-scoped;
* tags are separate events and may change without changing a body;
* delete markers are never bodies;
* an event whose real-time interval straddles the audit point produces a
  *possible* conclusion, not a definite one;
* several mutually compatible conclusions at one point are kept as separate
  entries instead of being merged into a line that cannot be true.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from .clock import Interval, format_time, point_interval
from .packet import Body, Evidence, canonical_json, parse_packet, sha256_hex
from .store import EvidenceStore


BEFORE = "before"
AFTER = "after"
AMBIGUOUS = "ambiguous"

DEFINITE = "definite"
POSSIBLE = "possible"
ABSENT = "absent"


def relation(interval: Interval, point: Interval) -> str:
    """Three-valued relation between an event interval and an audit point."""
    if interval.high < point.low:
        return BEFORE
    if interval.low > point.high:
        return AFTER
    return AMBIGUOUS


def can_be_before(interval: Interval, point: Interval) -> bool:
    """Whether some instant in the event interval is at or before the point."""
    return interval.low <= point.high


def can_be_after(interval: Interval, point: Interval) -> bool:
    """Whether some instant in the event interval is at or after the point."""
    return interval.high >= point.low


@dataclass
class BodyClaim:
    """One distinct body identity recovered for a version."""

    body: Body
    intervals: list[Interval] = field(default_factory=list)
    witnesses: list[Evidence] = field(default_factory=list)

    @property
    def interval(self) -> Interval:
        """Hull of all creation claims for this body."""
        return self.intervals[0].hull_many(self.intervals[1:])

    def instance(self) -> Body:
        """A body value with the latest known LastModified."""
        modified = [
            item.created_high for item in self.witnesses
            if item.created_high is not None
        ]
        return Body(
            self.body.etag,
            self.body.size,
            format_time(max(modified)) if modified
            else self.body.last_modified,
        )


@dataclass
class VersionGroup:
    """All evidence about one object version (or one unversioned object)."""

    version_id: str
    bodies: list[BodyClaim] = field(default_factory=list)
    delete_markers: list[Evidence] = field(default_factory=list)
    deletions: list[Evidence] = field(default_factory=list)
    tags: list[Evidence] = field(default_factory=list)
    tag_clears: list[Evidence] = field(default_factory=list)

    @property
    def is_marker(self) -> bool:
        """Whether this version is a delete marker, not a body."""
        return bool(self.delete_markers) and not self.bodies

    @property
    def creation_interval(self) -> Optional[Interval]:
        """Hull of all known creation times for this version."""
        intervals = [claim.interval for claim in self.bodies]
        intervals.extend(
            row.created for row in self.delete_markers
            if row.created is not None)
        if not intervals:
            return None
        return intervals[0].hull_many(intervals[1:])

    def witnesses(self) -> list[Evidence]:
        """All evidence rows belonging to this version."""
        rows: list[Evidence] = []
        for claim in self.bodies:
            rows.extend(claim.witnesses)
        rows.extend(self.delete_markers)
        rows.extend(self.deletions)
        rows.extend(self.tags)
        rows.extend(self.tag_clears)
        return rows


@dataclass
class Presence:
    """Whether a version existed at the audit point."""

    status: str
    body: Optional[BodyClaim] = None
    created: Optional[Interval] = None
    deleting: Optional[Evidence] = None


def _presences(version: VersionGroup, point: Interval) -> list[Presence]:
    """Enumerate body-presence possibilities at the point.

    LastModified may be witnessed after the audit point: a body seen by a
    later listing can still have existed earlier (its creation time is the
    interval's lower bound).  What must precede the point is the observation
    that fixes the tag state, not the body claim itself.
    """
    results: list[Presence] = []
    for claim in version.bodies:
        created = claim.interval
        blocked = [
            deletion for deletion in version.deletions
            if deletion.created is not None
            and deletion.created.high < point.low
        ]
        if blocked:
            continue
        later_delete = [
            deletion for deletion in version.deletions
            if deletion.created is not None
            and can_be_before(deletion.created, point)
        ]
        status = (
            DEFINITE
            if created.high < point.low
            and not later_delete
            and not version.delete_markers
            else POSSIBLE
        )
        results.append(Presence(
            status=status,
            body=claim,
            created=created,
            deleting=later_delete[0] if later_delete else None,
        ))
    if not results and version.bodies:
        results.append(Presence(status=ABSENT))
    return results


def _calc_before(interval: Interval, point: Interval) -> bool:
    """Whether every instant in the interval is before the point."""
    return interval.high < point.low


def _presence_status(version: VersionGroup, point: Interval) -> str:
    presences = _presences(version, point)
    if any(item.status == DEFINITE for item in presences):
        return DEFINITE
    if any(item.status == POSSIBLE for item in presences):
        return POSSIBLE
    if version.delete_markers:
        marker_created = [
            row.created for row in version.delete_markers
            if row.created is not None
        ]
        if marker_created:
            hull = marker_created[0].hull_many(marker_created[1:])
            if _calc_before(hull, point):
                return DEFINITE
            if can_be_before(hull, point):
                return POSSIBLE
    return ABSENT


def _current_flags(
        version: VersionGroup,
        versions: list[VersionGroup],
        point: Interval,
) -> tuple[bool, bool]:
    """Return (can_be_current, definitely_current) for one version.

    A competing version only matters at the point when some evidence for it
    was itself observed at or before the point.  A version first witnessed
    long after the point may well have been created later; it cannot retro-
    actively make an earlier current version uncertain.
    """
    presence = _presence_status(version, point)
    if presence == ABSENT:
        return False, False
    creation = version.creation_interval
    if creation is None:
        return False, False

    def witnessed_by(version_group: VersionGroup) -> bool:
        return any(
            row.observed is not None and row.observed.low <= point.high
            for row in version_group.witnesses()
        )

    can = True
    definite = presence == DEFINITE
    for other in versions:
        if other is version:
            continue
        other_presence = _presence_status(other, point)
        if other_presence == ABSENT:
            continue
        other_creation = other.creation_interval
        if other_creation is None or not witnessed_by(other):
            continue
        if other_creation.low > creation.high:
            definite = False
            if (
                other_presence == DEFINITE
                and other_creation.high <= point.low
            ):
                can = False
                break
        elif other_creation.high < creation.low:
            continue
        else:
            definite = False

    if definite:
        # A body is only definitely current if its own creation was witnessed
        # before the point.  Creation witnessed later only tells us it exists
        # now, not that it was already current at the earlier point.
        if not any(
            row.created is not None and row.created.high < point.low
            and row.observed is not None and row.observed.low <= point.high
            for row in version.witnesses()
        ):
            definite = False
    return can, definite


def _tag_states(
        version: VersionGroup,
        point: Interval,
) -> list[dict[str, Any]]:
    """Enumerate tag states that can hold at the audit point."""
    events = [
        event for event in version.tags + version.tag_clears
        if event.observed is not None and can_be_before(event.observed, point)
    ]
    states: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(tags: Optional[dict[str, str]], known: bool, certainty: str,
            event: Optional[Evidence]) -> None:
        key = canonical_json({
            "tags": tags,
            "known": known,
            "event": event.evidence_id if event else None,
        }).decode()
        if key in seen:
            return
        seen.add(key)
        states.append({
            "tags": tags,
            "known": known,
            "certainty": certainty,
            "event": event,
        })

    def later_candidates(event: Evidence) -> list[Evidence]:
        return [
            other for other in events
            if other is not event
            and other.observed is not None
            and event.observed is not None
            and other.observed.low > event.observed.high
            and can_be_before(other.observed, point)
        ]

    definite_events = []
    for event in events:
        observed = event.observed
        if observed is None:
            continue
        later = later_candidates(event)
        certain = (
            relation(observed, point) == BEFORE
            and not later
        )
        if certain:
            definite_events.append(event)
        if event.tags is not None or event.kind == Evidence.KIND_TAG_CLEAR:
            add(
                {} if event.kind == Evidence.KIND_TAG_CLEAR
                else dict(event.tags or {}),
                True,
                DEFINITE if certain else POSSIBLE,
                event,
            )

    if not definite_events:
        add(None, False, POSSIBLE, None)
    return states


def _entry_id(payload: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(payload))


def _witness_payload(row: Evidence) -> dict[str, Any]:
    return {
        "evidence_id": row.evidence_id,
        "packet_id": row.packet_id,
        "packet_hash": row.packet_hash,
        "machine": row.machine,
        "kind": row.kind,
        "version_id": row.version_id,
        "request": row.request,
        "response": row.response,
        "clock": row.clock,
        "created_range": (
            row.created.to_json() if row.created is not None else None
        ),
        "observed_range": (
            row.observed.to_json() if row.observed is not None else None
        ),
    }


def _merge_witnesses(rows: Iterable[Evidence]) -> list[Evidence]:
    unique: dict[str, Evidence] = {}
    for row in rows:
        unique.setdefault(row.evidence_id, row)
    return list(unique.values())


def _clock_range(rows: Iterable[Evidence], fallback: Interval) -> Interval:
    intervals = []
    for row in rows:
        interval = row.created or row.observed
        if interval is not None:
            intervals.append(interval)
    if not intervals:
        return fallback
    return intervals[0].hull_many(intervals[1:])


def _build_entries(
        version: VersionGroup,
        versions: list[VersionGroup],
        point: Interval,
        *,
        include_hidden: bool,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    presences = _presences(version, point)
    if not presences or all(item.status == ABSENT for item in presences):
        return entries

    can_current, def_current = _current_flags(version, versions, point)
    tag_states = _tag_states(version, point)

    for presence in presences:
        if presence.status == ABSENT:
            continue
        claim = presence.body
        if claim is None:
            continue
        if (
            not include_hidden
            and presence.status == POSSIBLE
            and not any(
                row.observed is not None and row.observed.low <= point.high
                for row in claim.witnesses
            )
        ):
            # The only evidence that ever describes this body is itself
            # later than the point; that says nothing about earlier existence.
            continue
        created = presence.created or claim.interval
        body = claim.instance()
        for tag_state in tag_states:
            rows: list[Evidence] = list(claim.witnesses)
            if tag_state["event"] is not None:
                rows.append(tag_state["event"])
            if presence.deleting is not None:
                rows.append(presence.deleting)
            rows = _merge_witnesses(rows)
            earliest = min(
                [row.created_low for row in rows
                 if row.created_low is not None]
                + [created.low]
            )
            clock_range = _clock_range(
                rows, created).hull(
                    Interval(earliest, min(created.high, point.high)))
            payload = {
                "version_id": version.version_id,
                "etag": body.etag,
                "size": body.size,
                "tags": tag_state["tags"],
                "tags_known": tag_state["known"],
                "current": can_current,
                "current_certainty": (
                    DEFINITE if def_current else
                    POSSIBLE if can_current else "no"
                ),
                "presence": presence.status,
                "created_low": created.low,
                "created_high": created.high,
                "clock_low": clock_range.low,
                "clock_high": clock_range.high,
                "witnesses": sorted(row.evidence_id for row in rows),
            }
            entries.append({
                "entry_id": _entry_id(payload),
                "kind": "body",
                "version_id": version.version_id,
                "body": {
                    "etag": body.etag,
                    "size": body.size,
                    "last_modified": body.last_modified,
                },
                "tags": tag_state["tags"],
                "tags_known": tag_state["known"],
                "tags_certainty": tag_state["certainty"],
                "delete_marker": False,
                "present": True,
                "current": can_current,
                "current_certainty": payload["current_certainty"],
                "presence": presence.status,
                "created_range": created.to_json(),
                "clock_range": clock_range.to_json(),
                "witnesses": [_witness_payload(row) for row in rows],
            })
    return entries


def _marker_entry(
        version: VersionGroup,
        versions: list[VersionGroup],
        point: Interval,
) -> Optional[dict[str, Any]]:
    """Build the entry for a delete-marker-only version."""
    if not version.delete_markers:
        return None
    rows = [row for row in version.delete_markers if row.created]
    if not rows:
        return None
    intervals = [row.created for row in rows if row.created is not None]
    if not intervals:
        return None
    created = intervals[0].hull_many(intervals[1:])
    if not can_be_before(created, point):
        return None
    can_current, def_current = _current_flags(version, versions, point)
    clock_range = _clock_range(rows, created).hull(
        Interval(created.low, min(created.high, point.high)))
    payload = {
        "version_id": version.version_id,
        "delete_marker": True,
        "created_low": created.low,
        "created_high": created.high,
        "clock_low": clock_range.low,
        "clock_high": clock_range.high,
        "current": can_current,
        "witnesses": sorted(row.evidence_id for row in rows),
    }
    presence = DEFINITE if created.high < point.low else POSSIBLE
    return {
        "entry_id": _entry_id(payload),
        "kind": "delete-marker",
        "version_id": version.version_id,
        "body": None,
        "tags": None,
        "tags_known": False,
        "tags_certainty": POSSIBLE,
        "delete_marker": True,
        "present": True,
        "current": can_current,
        "current_certainty": (
            DEFINITE if def_current else POSSIBLE if can_current else "no"),
        "presence": presence,
        "created_range": created.to_json(),
        "clock_range": clock_range.to_json(),
        "witnesses": [_witness_payload(row) for row in rows],
    }


def _group_versions(rows: list[Evidence]) -> list[VersionGroup]:
    groups: dict[str, VersionGroup] = {}
    for row in rows:
        group = groups.setdefault(row.version_id, VersionGroup(row.version_id))
        if row.kind == Evidence.KIND_DELETE_VERSION:
            group.deletions.append(row)
        elif row.kind == Evidence.KIND_DELETE_MARKER:
            group.delete_markers.append(row)
        elif row.kind in (Evidence.KIND_VERSION, Evidence.KIND_HEAD):
            if row.delete_marker:
                group.delete_markers.append(row)
            else:
                _add_body_claim(group, row)
        elif row.kind == Evidence.KIND_TAG:
            group.tags.append(row)
        elif row.kind == Evidence.KIND_TAG_CLEAR:
            group.tag_clears.append(row)

    unversioned_tag_group = groups.get("")
    body_groups = [
        group for version, group in groups.items()
        if version and (group.bodies or group.delete_markers)
    ]
    if unversioned_tag_group is not None and len(body_groups) == 1:
        # A tag response without an explicit version id describes the object
        # itself.  If the archive knows exactly one version for this object,
        # bind that tag evidence to it rather than inventing a "" version.
        target = body_groups[0]
        target.tags.extend(unversioned_tag_group.tags)
        target.tag_clears.extend(unversioned_tag_group.tag_clears)
        if not unversioned_tag_group.bodies and not (
                unversioned_tag_group.delete_markers):
            groups.pop("", None)
    return list(groups.values())


def _add_body_claim(group: VersionGroup, row: Evidence) -> None:
    interval = row.created or row.observed
    if interval is None:
        return
    for claim in group.bodies:
        if claim.body.key() == row.body.key():
            claim.intervals.append(interval)
            claim.witnesses.append(row)
            return
    group.bodies.append(BodyClaim(
        body=row.body,
        intervals=[interval],
        witnesses=[row],
    ))


def _object_states(
        entries: list[dict[str, Any]],
        markers: list[dict[str, Any]],
        point: Interval,
) -> list[dict[str, Any]]:
    states: list[dict[str, Any]] = []
    visible = [
        entry for entry in entries
        if entry.get("current") and not entry.get("delete_marker")
    ]
    for entry in visible:
        states.append({
            "state": "visible",
            "current_version_id": entry["version_id"],
            "certainty": entry.get("current_certainty", POSSIBLE),
            "entries": [entry["entry_id"]],
            "witnesses": sorted(
                witness["evidence_id"] for witness in entry["witnesses"]),
            "clock_range": entry["clock_range"],
        })
    for marker in markers:
        if not marker.get("current"):
            continue
        states.append({
            "state": "deleted",
            "delete_marker_version_id": marker["version_id"],
            "certainty": marker.get("current_certainty", POSSIBLE),
            "entries": [marker["entry_id"]],
            "witnesses": sorted(
                witness["evidence_id"] for witness in marker["witnesses"]),
            "clock_range": marker["clock_range"],
        })

    if not states:
        # Substitute the body that certainly existed at the point even if a
        # later observation makes it non-current.  Only bodies whose creation
        # is certainly before the point and that are not certainly deleted
        # qualify; otherwise we cannot say anything definite.
        latest: Optional[dict[str, Any]] = None
        for entry in entries:
            if entry.get("delete_marker"):
                continue
            created = Interval.from_json(entry["created_range"])
            if created.high >= point.low:
                continue
            deleted = any(
                marker.get("delete_marker")
                and marker.get("presence") == DEFINITE
                for marker in markers
            )
            if deleted:
                continue
            if latest is None or created.high > Interval.from_json(
                    latest["created_range"]).high:
                latest = entry
        if latest is not None:
            states.append({
                "state": "visible",
                "current_version_id": latest["version_id"],
                "certainty": DEFINITE,
                "entries": [latest["entry_id"]],
                "witnesses": sorted(
                    witness["evidence_id"]
                    for witness in latest["witnesses"]),
                "clock_range": latest["clock_range"],
                "substituted": True,
            })
        else:
            states.append({
                "state": "absent",
                "certainty": DEFINITE if entries or markers else POSSIBLE,
                "entries": [],
                "witnesses": [],
                "clock_range": None,
            })
    unique: dict[str, dict[str, Any]] = {}
    for state in states:
        key = canonical_json({
            "state": state["state"],
            "version": state.get("current_version_id")
            or state.get("delete_marker_version_id"),
            "certainty": state["certainty"],
        }).decode()
        unique.setdefault(key, state)
    return list(unique.values())


@dataclass
class Catalog:
    """A signed-ready point-in-time catalog."""

    point: Interval
    entries: list[dict[str, Any]]
    objects: list[dict[str, Any]]
    packets: dict[str, dict[str, Any]]
    signatures: list[dict[str, Any]] = field(default_factory=list)
    generated_at: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        """The signed region of the catalog."""
        return {
            "point": self.point.to_json(),
            "meta": self.meta,
            "entries": self.entries,
            "objects": self.objects,
            "packets": self.packets,
        }

    def document(self) -> dict[str, Any]:
        """The full JSON document."""
        value = dict(self.payload())
        value.update({
            "kind": "minio-archive-catalog",
            "catalog_version": 1,
            "catalog_digest": self.digest(),
            "generated_at": self.generated_at,
            "signatures": self.signatures,
        })
        return value

    def digest(self) -> str:
        """Content digest excluding signatures and generation time."""
        return sha256_hex(canonical_json(self.payload()))

    def to_json(self, *, indent: Optional[int] = 2) -> str:
        """Serialize, including signatures."""
        return json.dumps(
            self.document(), sort_keys=True, indent=indent,
            ensure_ascii=False, default=str)

    @classmethod
    def from_json(cls, value: Any) -> "Catalog":
        """Load a catalog document."""
        if isinstance(value, str):
            value = json.loads(value)
        return cls(
            point=Interval.from_json(value["point"]),
            entries=list(value.get("entries") or []),
            objects=list(value.get("objects") or []),
            packets=dict(value.get("packets") or {}),
            signatures=list(value.get("signatures") or []),
            generated_at=value.get("generated_at"),
            meta=dict(value.get("meta") or {}),
        )


def build_catalog(
        store: EvidenceStore,
        point: Any,
        *,
        objects: Optional[Iterable[Any]] = None,
        prefix: Optional[str] = None,
        include_hidden: bool = False,
        include_packets: bool = True,
) -> Catalog:
    """Build a catalog for an audit point from indexed evidence.

    Only selected ``(bucket, key)`` pairs are read, so a quick query over a
    huge archive touches the matching rows rather than scanning every packet.
    """
    point_window = point_interval(point)

    selected: set[tuple[str, str]] = set()
    if objects is not None:
        for item in objects:
            if isinstance(item, str):
                bucket, _, key = item.partition("/")
            else:
                bucket, key = item
            selected.add((str(bucket), str(key)))

    if selected:
        candidates = sorted(selected)
    elif prefix is not None:
        candidates = [
            (bucket, key) for bucket, key in sorted(store.subjects())
            if f"{bucket}/{key}".startswith(prefix)
        ]
    else:
        candidates = sorted(store.subjects())

    packets: dict[str, dict[str, Any]] = {}
    entries: list[dict[str, Any]] = []
    objects_out: list[dict[str, Any]] = []

    for bucket, key in candidates:
        rows = store.evidence_for(bucket, key)
        if not rows:
            continue
        versions = _group_versions(rows)
        object_entries: list[dict[str, Any]] = []
        for version in versions:
            if version.is_marker:
                marker = _marker_entry(version, versions, point_window)
                if marker is not None:
                    object_entries.append(marker)
                continue
            object_entries.extend(_build_entries(
                version, versions, point_window,
                include_hidden=include_hidden))

        for entry in object_entries:
            entry["bucket"] = bucket
            entry["key"] = key
            for witness in entry["witnesses"]:
                if witness["packet_hash"] not in packets and include_packets:
                    packet = store.packet(witness["packet_hash"])
                    packets[witness["packet_hash"]] = (
                        packet if packet is not None else {
                            "packet_id": witness["packet_id"],
                            "machine": witness["machine"],
                            "request": witness["request"],
                            "response": witness["response"],
                            "sha256": witness["packet_hash"],
                        }
                    )

        markers = [
            entry for entry in object_entries
            if entry["kind"] == "delete-marker"
        ]
        objects_out.append({
            "bucket": bucket,
            "key": key,
            "states": _object_states(object_entries, markers, point_window),
            "entries": sorted(
                entry["entry_id"] for entry in object_entries),
            "evidence": sorted({row.evidence_id for row in rows}),
            "versions": sorted({row.version_id for row in rows}),
        })
        entries.extend(object_entries)

    entries.sort(key=lambda entry: (
        entry["bucket"], entry["key"], entry["version_id"],
        entry["entry_id"]))
    objects_out.sort(key=lambda item: (item["bucket"], item["key"]))

    return Catalog(
        point=point_window,
        entries=entries,
        objects=objects_out,
        packets=packets,
        generated_at=format_time(point_window.high),
        meta={
            "objects": len(objects_out),
            "entries": len(entries),
            "evidence": sum(len(item["evidence"]) for item in objects_out),
            "include_hidden": include_hidden,
            "clocks": store.get_meta("clocks", {}),
        },
    )


def verify_catalog_document(
        value: Any,
        *,
        public_keys: Optional[Iterable[str]] = None,
        machines: Optional[Any] = None,
) -> dict[str, Any]:
    """Re-check a catalog from its own packets, not from the live archive."""
    from .signing import verify_signatures

    if isinstance(value, str):
        value = json.loads(value)
    catalog = Catalog.from_json(value)

    problems: list[str] = []
    stated = value.get("catalog_digest")
    if stated is not None and stated != catalog.digest():
        problems.append("catalog_digest does not match catalog contents")
    if machines is None and catalog.meta.get("clocks"):
        from .clock import ClockRegistry

        machines = ClockRegistry.from_json(catalog.meta["clocks"])
    packet_hashes = catalog.packets
    for entry in catalog.entries:
        for witness in entry.get("witnesses", []):
            packet_hash = witness["packet_hash"]
            packet = packet_hashes.get(packet_hash)
            if packet is None:
                problems.append(
                    f"entry {entry['entry_id']}: missing packet {packet_hash}")
                continue
            from .packet import packet_digest

            if packet_digest(packet) != packet_hash:
                problems.append(
                    f"entry {entry['entry_id']}: packet {packet_hash} "
                    "does not match its digest")
                continue
            rows = parse_packet(packet, machines)
            matches = [
                row for row in rows
                if row.evidence_id == witness["evidence_id"]
            ]
            if not matches:
                problems.append(
                    f"entry {entry['entry_id']}: evidence "
                    f"{witness['evidence_id']} not reproducible")
                continue
            row = matches[0]
            if row.packet_id != witness["packet_id"]:
                problems.append(
                    f"entry {entry['entry_id']}: packet id mismatch")
            if row.kind != witness["kind"]:
                problems.append(
                    f"entry {entry['entry_id']}: kind mismatch")
            if row.version_id != witness.get("version_id"):
                problems.append(
                    f"entry {entry['entry_id']}: version id mismatch")
            created = (
                row.created.to_json() if row.created is not None else None
            )
            observed = (
                row.observed.to_json() if row.observed is not None else None
            )
            if created != witness.get("created_range"):
                problems.append(
                    f"entry {entry['entry_id']}: created range mismatch "
                    f"(catalog clock model was not applied)")
            if observed != witness.get("observed_range"):
                problems.append(
                    f"entry {entry['entry_id']}: observed range mismatch "
                    f"(catalog clock model was not applied)")

    signature_check = None
    if catalog.signatures:
        if public_keys is None:
            problems.append(
                "catalog is signed but no public key was provided")
        else:
            signature_check = verify_signatures(catalog, list(public_keys))
            problems.extend(signature_check["problems"])
    elif public_keys is not None:
        signature_check = {
            "ok": False,
            "problems": ["catalog is not signed"],
            "verified": [],
        }
        problems.append("catalog is not signed")

    return {
        "ok": not problems,
        "problems": problems,
        "digest": catalog.digest(),
        "signatures": len(catalog.signatures),
        "signature_check": signature_check,
    }
