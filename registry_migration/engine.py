"""Migration orchestration: archive + revisions -> two versioned indexes.

The engine materialises each archive version (base sheet plus ordered
revision patches that only delete or replace named registrations), builds
the WHATWG and RFC read-key groups with yarl URL equality, classifies each
key by the physically verified file numbers, and persists both native
SQLite indexes plus the machine-readable reports.

Segment-level grouping contributions are content-addressed and cached in
each index: applying a single cancellation only recomputes the segments
that contain a named registration; unrelated segments reuse their cached
key groups and are merged unchanged.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yarl import __version__ as yarl_version

from .archive import Sheet, parse_archive, parse_revision
from .model import ReaderMode, Registration, Revision, Segment, VersionState
from .reading import ClassifiedGroup, KeyView, group_records
from .report import write_report_artifacts
from .store import IndexStore, json_dumps, utc_now_iso

MASTER_DB_NAMES = {
    ReaderMode.WHATWG: "whatwg_index.sqlite",
    ReaderMode.RFC: "rfc_index.sqlite",
}
SNAPSHOT_DIRNAME = "snapshots"
TOOL_VERSION = "1.0.0"


@dataclass(slots=True)
class BuildOutcome:
    outdir: Path
    archive_path: Path | None
    revision_paths: list[Path]
    index_paths: dict[ReaderMode, Path]
    report_path: Path
    conflict_path: Path
    shared_path: Path
    versions: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# Version materialisation
# ---------------------------------------------------------------------------


def materialize_versions(sheet: Sheet, revisions: list[Revision]) -> list[VersionState]:
    """Build the ordered version states from the base sheet and patches."""

    active: dict[str, Registration] = {}
    for record in sheet.records:
        if record.reg_id in active:
            raise ValueError(
                f"archive contains duplicate registration number {record.reg_id!r}"
            )
        active[record.reg_id] = record

    states: list[VersionState] = [
        VersionState(
            version_id="v1",
            label="原始登记档案",
            parent_version_id=None,
            records=dict(active),
            origin="archive",
        )
    ]
    previous = states[0]
    for revision in revisions:
        new_active = dict(previous.records)
        deleted: set[str] = set()
        for reg_id in revision.delete:
            if reg_id not in new_active:
                raise ValueError(
                    f"revision {revision.version_id!r} deletes unknown "
                    f"registration {reg_id!r}"
                )
            del new_active[reg_id]
            deleted.add(reg_id)
        for replacement in revision.replace:
            existing = previous.records.get(replacement.reg_id)
            if existing is None:
                raise ValueError(
                    f"revision {revision.version_id!r} replaces unknown "
                    f"registration {replacement.reg_id!r}"
                )
            replacement = replacement.with_position(
                segment_id=existing.segment_id,
                line_no=existing.line_no,
                ordinal=existing.ordinal,
            )
            new_active[replacement.reg_id] = replacement
        state = VersionState(
            version_id=revision.version_id,
            label=revision.label or revision.version_id,
            parent_version_id=previous.version_id,
            records=new_active,
            deleted_reg_ids=frozenset(deleted),
            revision=revision,
            origin="revision",
        )
        states.append(state)
        previous = state
    return states


def segments_from_registrations(records: list[Registration]) -> list[Segment]:
    """Reconstruct the stable segment layout from stored version rows."""

    order: list[str] = []
    members: dict[str, list[Registration]] = {}
    for record in sorted(records, key=lambda r: r.ordinal):
        if record.segment_id not in members:
            members[record.segment_id] = []
            order.append(record.segment_id)
        members[record.segment_id].append(record)
    return [
        Segment(
            segment_id=segment_id,
            reg_ids=[record.reg_id for record in members[segment_id]],
        )
        for segment_id in order
    ]


def apply_patch_to_state(current: VersionState, revision: Revision) -> VersionState:
    """Apply one revision to a materialised state (used by ``apply-revision``)."""

    new_active = dict(current.records)
    deleted: set[str] = set()
    for reg_id in revision.delete:
        if reg_id not in new_active:
            raise ValueError(
                f"revision {revision.version_id!r} deletes unknown "
                f"registration {reg_id!r} in version {current.version_id!r}"
            )
        del new_active[reg_id]
        deleted.add(reg_id)
    for replacement in revision.replace:
        existing = current.records.get(replacement.reg_id)
        if existing is None:
            raise ValueError(
                f"revision {revision.version_id!r} replaces unknown "
                f"registration {replacement.reg_id!r}"
            )
        replacement = replacement.with_position(
            segment_id=existing.segment_id,
            line_no=existing.line_no,
            ordinal=existing.ordinal,
        )
        new_active[replacement.reg_id] = replacement
    return VersionState(
        version_id=revision.version_id,
        label=revision.label or revision.version_id,
        parent_version_id=current.version_id,
        records=new_active,
        deleted_reg_ids=frozenset(deleted),
        revision=revision,
        origin="revision",
    )


# ---------------------------------------------------------------------------
# Segment-cached grouping and merging
# ---------------------------------------------------------------------------


def segment_content_hash(records: list[Registration]) -> str:
    canonical = json_dumps(
        [
            [record.reg_id, record.uri_text, record.file_no]
            for record in sorted(records, key=lambda r: r.ordinal)
        ]
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_segment_payload(
    records: list[Registration], mode: ReaderMode
) -> dict[str, Any]:
    """Parse one segment in one pass and serialise its key groups."""

    payload_groups: list[dict[str, Any]] = []
    for group in group_records(records, mode):
        view = group.view
        payload_groups.append(
            {
                "signature": view.signature,
                "key_text": view.key_text,
                "scheme": view.scheme,
                "netloc": view.netloc,
                "path": view.path,
                "query": view.query,
                "fragment": view.fragment,
                "empty_flag": view.empty_flag,
                "members": [
                    {
                        "reg_id": member.reg_id,
                        "ordinal": member.ordinal,
                        "segment_id": member.segment_id,
                        "line_no": member.line_no,
                        "file_no": member.file_no,
                        "uri_text": member.uri_text,
                    }
                    for member in sorted(group.members, key=lambda r: r.ordinal)
                ],
            }
        )
    return {"groups": payload_groups}


def build_classified_for_version(
    store: IndexStore,
    state: VersionState,
    segments: list[Segment],
    mode: ReaderMode,
    *,
    use_cache: bool = True,
) -> list[ClassifiedGroup]:
    """Merge per-segment URL-equality groups into classified key groups."""

    merged: dict[str, dict[str, Any]] = {}
    for segment in segments:
        effective = [
            state.records[reg_id]
            for reg_id in segment.reg_ids
            if reg_id in state.records
        ]
        if not effective:
            continue
        content_hash = segment_content_hash(effective)
        payload = (
            store.get_segment_payload(segment.segment_id, content_hash)
            if use_cache
            else None
        )
        if payload is None:
            payload = compute_segment_payload(effective, mode)
            if use_cache:
                store.put_segment_payload(segment.segment_id, content_hash, payload)
        for raw_group in payload["groups"]:
            signature = raw_group["signature"]
            accumulator = merged.get(signature)
            if accumulator is None:
                accumulator = {
                    "view_fields": {
                        "signature": signature,
                        "key_text": raw_group["key_text"],
                        "scheme": raw_group["scheme"],
                        "netloc": raw_group["netloc"],
                        "path": raw_group["path"],
                        "query": raw_group["query"],
                        "fragment": raw_group["fragment"],
                        "empty_flag": raw_group["empty_flag"],
                    },
                    "member_ids": [],
                }
                merged[signature] = accumulator
            for member in raw_group["members"]:
                accumulator["member_ids"].append(member["reg_id"])

    classified: list[ClassifiedGroup] = []
    for accumulator in merged.values():
        member_ids = sorted(
            accumulator["member_ids"],
            key=lambda reg_id: state.records[reg_id].ordinal,
        )
        members = [state.records[reg_id] for reg_id in member_ids]
        key_view = KeyView(**accumulator["view_fields"])
        file_nos: list[str] = []
        seen_file_nos: set[str] = set()
        for member in members:
            if member.file_no not in seen_file_nos:
                seen_file_nos.add(member.file_no)
                file_nos.append(member.file_no)
        classified.append(
            ClassifiedGroup(view=key_view, members=members, file_nos=file_nos)
        )
    classified.sort(key=lambda group: min(member.ordinal for member in group.members))
    return classified


def build_single_version_store(
    dest: Path,
    mode: ReaderMode,
    state: VersionState,
    segments: list[Segment],
) -> IndexStore:
    """Create a frozen single-version snapshot index."""

    store = IndexStore(dest, mode, create=True, tool_version=TOOL_VERSION)
    store.set_meta("archive_source", state.origin)
    store.record_version(state)
    classified = build_classified_for_version(store, state, segments, mode)
    store.write_version_index(state, classified)
    store.set_current_version(state.version_id)
    store.commit()
    return store


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def _cross_shared(
    version_id: str,
    whatwg_groups: list[dict],
    rfc_groups: list[dict],
    ordinal_of: dict[str, int],
) -> dict[str, Any]:
    edges: list[dict[str, Any]] = []
    for wg in whatwg_groups:
        w_ids = set(wg["member_reg_ids"])
        for rg in rfc_groups:
            shared = w_ids & set(rg["member_reg_ids"])
            if shared:
                ordered = sorted(shared, key=lambda rid: ordinal_of.get(rid, 0))
                edges.append(
                    {
                        "whatwg_key_text": wg["key_text"],
                        "rfc_key_text": rg["key_text"],
                        "shared_reg_ids": ordered,
                    }
                )
    whatwg_of = {
        reg_id: group for group in whatwg_groups for reg_id in group["member_reg_ids"]
    }
    rfc_of = {
        reg_id: group for group in rfc_groups for reg_id in group["member_reg_ids"]
    }
    reg_ids = sorted(
        set(whatwg_of) | set(rfc_of), key=lambda rid: ordinal_of.get(rid, 0)
    )
    reg_mapping = []
    for reg_id in reg_ids:
        wg = whatwg_of.get(reg_id)
        rg = rfc_of.get(reg_id)
        w_members = list(wg["member_reg_ids"]) if wg else []
        r_members = list(rg["member_reg_ids"]) if rg else []
        reg_mapping.append(
            {
                "reg_id": reg_id,
                "whatwg_key_text": wg["key_text"] if wg else None,
                "rfc_key_text": rg["key_text"] if rg else None,
                "whatwg_group_members": w_members,
                "rfc_group_members": r_members,
                "grouping_changed": set(w_members) != set(r_members),
            }
        )
    return {
        "version_id": version_id,
        "correspondence_edges": edges,
        "reg_mapping": reg_mapping,
    }


def assemble_report(
    *,
    outdir: Path,
    archive_source: str | None,
    archive_sha256: str | None,
    archive_record_count: int,
    archive_segment_count: int,
    stores: dict[ReaderMode, IndexStore],
    generated_at: str | None = None,
) -> dict[str, Any]:
    generated = generated_at or utc_now_iso()
    version_ids: list[str] = []
    for store in stores.values():
        for version in store.list_versions():
            if version["version_id"] not in version_ids:
                version_ids.append(version["version_id"])
    version_ids.sort(
        key=lambda vid: (
            int(vid[1:]) if vid.startswith("v") and vid[1:].isdigit() else 10**9
        )
    )

    versions_report: list[dict[str, Any]] = []
    ordinal_of: dict[str, int] = {}
    for version_id in version_ids:
        mode_payload: dict[str, Any] = {}
        groups_by_mode: dict[ReaderMode, list[dict]] = {}
        for mode, store in stores.items():
            groups = store.load_groups(version_id)
            conflicts = store.load_conflicts(version_id)
            groups_by_mode[mode] = groups
            for group in groups:
                for member in group["members"]:
                    ordinal_of.setdefault(member["reg_id"], member["ordinal"])
            mode_payload[mode.value] = {"groups": groups, "conflicts": conflicts}
        version_rows = stores[ReaderMode.WHATWG].list_versions()
        meta_row = next(
            (v for v in version_rows if v["version_id"] == version_id), None
        )
        cross = _cross_shared(
            version_id,
            groups_by_mode[ReaderMode.WHATWG],
            groups_by_mode[ReaderMode.RFC],
            ordinal_of,
        )
        versions_report.append(
            {
                "version_id": version_id,
                "label": meta_row["label"] if meta_row else version_id,
                "origin": meta_row["origin"] if meta_row else "unknown",
                "note": meta_row["note"] if meta_row else "",
                "parent_version_id": meta_row["parent_version_id"]
                if meta_row
                else None,
                "active_count": meta_row["active_count"] if meta_row else 0,
                "modes": mode_payload,
                "cross_mode_shared": cross,
            }
        )

    primary_conflict_numbers: list[str] = []
    primary_conflict = None
    if versions_report:
        base = versions_report[0]
        whatwg_conflicts = base["modes"]["whatwg"]["conflicts"]
        if whatwg_conflicts:
            primary_conflict = whatwg_conflicts[0]
            primary_conflict_numbers = list(primary_conflict["conflict_reg_ids"])

    return {
        "task_id": "GSB1109-PERSONAL-60176",
        "tool": "registry_migration",
        "tool_version": TOOL_VERSION,
        "generated_at": generated,
        "yarl_version": yarl_version,
        "readers": {
            ReaderMode.WHATWG.value: {
                "name": "旧读取端 / WHATWG",
                "api": "yarl.URL(uri_text)",
                "mode": "whatwg",
                "index_file": MASTER_DB_NAMES[ReaderMode.WHATWG],
            },
            ReaderMode.RFC.value: {
                "name": "新读取端 / RFC 3986",
                "api": "yarl.URL(uri_text, mode='rfc')",
                "mode": "rfc",
                "index_file": MASTER_DB_NAMES[ReaderMode.RFC],
            },
        },
        "archive": {
            "source": archive_source,
            "sha256": archive_sha256,
            "record_count": archive_record_count,
            "segment_count": archive_segment_count,
        },
        "deliverables": {
            "whatwg_index": str(Path(outdir) / MASTER_DB_NAMES[ReaderMode.WHATWG]),
            "rfc_index": str(Path(outdir) / MASTER_DB_NAMES[ReaderMode.RFC]),
            "conflicts": str(Path(outdir) / "conflict_originals.json"),
            "cross_shared": str(Path(outdir) / "cross_mode_shared.json"),
            "report": str(Path(outdir) / "migration_report.md"),
        },
        "primary_conflict_original_reg_ids": primary_conflict_numbers,
        "primary_conflict": primary_conflict,
        "versions": versions_report,
    }


def regenerate_reports(outdir: str | Path) -> dict[str, Any]:
    """Reopen the two indexes and rewrite all report artifacts."""

    outdir = Path(outdir)
    stores = {
        mode: IndexStore(outdir / MASTER_DB_NAMES[mode], mode, create=False)
        for mode in (ReaderMode.WHATWG, ReaderMode.RFC)
    }
    try:
        whatwg_meta = stores[ReaderMode.WHATWG].meta_all()
        report = assemble_report(
            outdir=outdir,
            archive_source=whatwg_meta.get("archive_source"),
            archive_sha256=whatwg_meta.get("archive_sha256"),
            archive_record_count=int(whatwg_meta.get("archive_record_count", "0") or 0),
            archive_segment_count=int(
                whatwg_meta.get("archive_segment_count", "0") or 0
            ),
            stores=stores,
        )
        write_report_artifacts(outdir, report)
        return report
    finally:
        for store in stores.values():
            store.close()


# ---------------------------------------------------------------------------
# Build / apply entry points
# ---------------------------------------------------------------------------


def _prepare_outdir(outdir: Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    for mode in ReaderMode:
        db_path = outdir / MASTER_DB_NAMES[mode]
        if db_path.exists():
            db_path.unlink()
        for sidecar in (
            db_path.with_suffix(db_path.suffix + "-wal"),
            db_path.with_suffix(db_path.suffix + "-shm"),
        ):
            if sidecar.exists():
                sidecar.unlink()
    snapshot_dir = outdir / SNAPSHOT_DIRNAME
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    for old_snapshot in snapshot_dir.glob("*.sqlite"):
        old_snapshot.unlink()


def run_build(
    archive_path: str | Path,
    revision_paths: list[str | Path] | None = None,
    outdir: str | Path = "deliverables",
) -> BuildOutcome:
    archive_path = Path(archive_path)
    revision_paths = [Path(p) for p in (revision_paths or [])]
    outdir = Path(outdir)
    _prepare_outdir(outdir)

    sheet = parse_archive(archive_path)
    revisions = [parse_revision(path) for path in revision_paths]
    states = materialize_versions(sheet, revisions)

    stores: dict[ReaderMode, IndexStore] = {}
    index_paths: dict[ReaderMode, Path] = {}
    for mode in (ReaderMode.WHATWG, ReaderMode.RFC):
        db_path = outdir / MASTER_DB_NAMES[mode]
        store = IndexStore(db_path, mode, create=True, tool_version=TOOL_VERSION)
        store.set_meta("archive_source", str(archive_path))
        store.set_meta("archive_sha256", sheet.raw_sha256)
        store.set_meta("archive_record_count", str(len(sheet.records)))
        store.set_meta("archive_segment_count", str(len(sheet.segments)))
        stores[mode] = store
        index_paths[mode] = db_path

    snapshot_dir = outdir / SNAPSHOT_DIRNAME
    try:
        for state in states:
            for mode, store in stores.items():
                store.record_version(state)
                classified = build_classified_for_version(
                    store, state, sheet.segments, mode
                )
                store.write_version_index(state, classified)
            for mode in (ReaderMode.WHATWG, ReaderMode.RFC):
                snapshot_path = snapshot_dir / f"{mode.value}_{state.version_id}.sqlite"
                snapshot_store = build_single_version_store(
                    snapshot_path, mode, state, sheet.segments
                )
                snapshot_store.close()
        final_version = states[-1].version_id
        for store in stores.values():
            store.set_current_version(final_version)
            store.commit()

        report = assemble_report(
            outdir=outdir,
            archive_source=str(archive_path),
            archive_sha256=sheet.raw_sha256,
            archive_record_count=len(sheet.records),
            archive_segment_count=len(sheet.segments),
            stores=stores,
        )
        paths = write_report_artifacts(outdir, report)
    finally:
        for store in stores.values():
            store.close()

    return BuildOutcome(
        outdir=outdir,
        archive_path=archive_path,
        revision_paths=revision_paths,
        index_paths=index_paths,
        report_path=paths["report"],
        conflict_path=paths["conflicts"],
        shared_path=paths["shared"],
        versions=report["versions"],
    )


def apply_revision(outdir: str | Path, revision_path: str | Path) -> dict[str, Any]:
    """Append one revision to an existing indexed migration.

    Only segments touched by the named registrations recompute their read
    keys; the segment cache in each index serves every unrelated segment.
    """

    outdir = Path(outdir)
    revision = parse_revision(revision_path)
    stores = {
        mode: IndexStore(outdir / MASTER_DB_NAMES[mode], mode, create=False)
        for mode in (ReaderMode.WHATWG, ReaderMode.RFC)
    }
    try:
        whatwg = stores[ReaderMode.WHATWG]
        current_id = whatwg.current_version_id()
        versions = whatwg.list_versions()
        if current_id is None and versions:
            current_id = versions[-1]["version_id"]
        if current_id is None:
            raise ValueError(f"{outdir}: no existing index versions to revise")
        current_records = whatwg.load_registrations(current_id)
        current_state = VersionState(
            version_id=current_id,
            label=next(v["label"] for v in versions if v["version_id"] == current_id),
            parent_version_id=None,
            records={record.reg_id: record for record in current_records},
            origin="archive",
        )
        new_state = apply_patch_to_state(current_state, revision)
        segments = segments_from_registrations(current_records)

        for mode, store in stores.items():
            store.record_version(new_state)
            classified = build_classified_for_version(store, new_state, segments, mode)
            store.write_version_index(new_state, classified)
            store.set_current_version(new_state.version_id)
            store.commit()
            snapshot_path = (
                outdir
                / SNAPSHOT_DIRNAME
                / f"{mode.value}_{new_state.version_id}.sqlite"
            )
            snapshot_store = build_single_version_store(
                snapshot_path, mode, new_state, segments
            )
            snapshot_store.close()

        report = assemble_report(
            outdir=outdir,
            archive_source=whatwg.get_meta("archive_source"),
            archive_sha256=whatwg.get_meta("archive_sha256"),
            archive_record_count=int(whatwg.get_meta("archive_record_count", "0") or 0),
            archive_segment_count=int(
                whatwg.get_meta("archive_segment_count", "0") or 0
            ),
            stores=stores,
        )
        write_report_artifacts(outdir, report)
        return {
            "new_version": new_state.version_id,
            "label": new_state.label,
            "deleted": list(revision.delete),
            "replaced": [r.reg_id for r in revision.replace],
            "cached_segments_whatwg": stores[ReaderMode.WHATWG].cached_segment_count(),
            "cached_segments_rfc": stores[ReaderMode.RFC].cached_segment_count(),
        }
    finally:
        for store in stores.values():
            store.close()
