"""Local batched delivery of whole PCD frames.

A surveying shift writes one complete PCD frame at a time, but the inspection
team and the archive warehouse each draw frames through frozen manifests
("checklists"): a manifest always shows the frames and the field layout that
were current when it was issued, and reopening the same manifest yields the
same bytes and the same reading rules.

Two consumers share one continuation sequence:

* ``inspection`` consumes a single ASCII PCD per manifest. A manifest is bound
  to exactly one field layout, so a layout upgrade (e.g. reading the color word
  as ``U4 rgba`` instead of the bit-packed ``F4 rgb``) always produces a new
  manifest while old manifests keep their old reading rules.
* ``archive`` consumes one immutable binary PCD per registered frame that
  preserves every source field. Once a binary has been registered it is never
  overwritten; later manifests reference the already-registered files.

A continuation either becomes visible to both consumers atomically
(``published``), stays invisible after its files were written (``staged``), or
is held back as ``pending`` when a precondition (a layout license, the
previously archived first frame) is missing. Re-sending the same continuation
id is idempotent, so a lost success message never adds a frame twice.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .pypcd4 import (
    Encoding,
    MetaData,
    PathLike,
    PointCloud,
    _compose_pc_data,
    _validate_metadata,
)

INSPECTION = "inspection"
ARCHIVE = "archive"
STAGING = "staging"

CONSUMERS = (INSPECTION, ARCHIVE)

STATE_PENDING = "pending"
STATE_STAGED = "staged"
STATE_PUBLISHED = "published"

_MANIFEST_FILE = "delivery.json"

# The only field-layout change an inspection license may perform: the source
# keeps the bit-packed float color word ``rgb`` (F4), while the inspection
# manifest reinterprets the same four bytes as an unsigned ARGB word ``rgba``
# (U4). Everything else (order, size, count, type) must stay identical.
SOURCE_COLOR_FIELD = ("rgb", 4, "F", 1)
LICENSED_COLOR_FIELD = ("rgba", 4, "U", 1)


def _public_field_name(name: str) -> str:
    """Returns the on-disk PCD field name for an internal field name."""

    return "_" if name.startswith("#$%&~~") else name


def _atomic_write(path: Path, payload: bytes) -> None:
    """Writes ``payload`` to ``path`` atomically and never overwrites in place."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    with temporary.open(mode="wb") as fp:
        fp.write(payload)
        fp.flush()
        os.replace(temporary, path)


def _render_pcd(pc: PointCloud, encoding: Encoding) -> bytes:
    buffer = BytesIO()
    pc.save(buffer, encoding)
    return buffer.getvalue()


@dataclass(frozen=True)
class LayoutSpec:
    """An immutable field layout bound to a delivery manifest.

    Field names always use the public on-disk spelling: underscore fields are
    stored as ``_``, never as the randomized internal names pypcd4 invents when
    parsing headers.
    """

    fields: Tuple[str, ...]
    size: Tuple[int, ...]
    type: Tuple[str, ...]
    count: Tuple[int, ...]

    @classmethod
    def from_metadata(cls, metadata: MetaData) -> LayoutSpec:
        return cls(
            fields=tuple(_public_field_name(name) for name in metadata.fields),
            size=tuple(metadata.size),
            type=tuple(metadata.type),
            count=tuple(metadata.count),
        )

    @classmethod
    def from_json(cls, data: Mapping[str, Sequence[Any]]) -> LayoutSpec:
        return cls(
            fields=tuple(data["fields"]),
            size=tuple(data["size"]),
            type=tuple(data["type"]),
            count=tuple(data["count"]),
        )

    def to_json(self) -> Dict[str, Any]:
        return {
            "fields": list(self.fields),
            "size": list(self.size),
            "type": list(self.type),
            "count": list(self.count),
        }

    def metadata_kwargs(self) -> Dict[str, Any]:
        return {
            "fields": self.fields,
            "size": self.size,
            "type": self.type,
            "count": self.count,
        }


@dataclass(frozen=True)
class SubmissionOutcome:
    """Result of submitting, querying or re-sending a continuation."""

    continuation_id: int
    state: str
    inspection_manifest_id: Optional[str]
    archive_manifest_id: Optional[str]
    reason: Optional[str] = None


@dataclass(frozen=True)
class _PlacedFiles:
    """Where a continuation's PCD files landed and under which manifest ids."""

    inspection_manifest_id: str
    archive_manifest_id: str
    inspection_file: str
    archive_file: str
    staging: Optional[Dict[str, str]]
    state: str


@dataclass(frozen=True)
class _Continuation:
    """Identity and source layout of the frame being delivered."""

    continuation_id: int
    frame_index: int
    source_layout: LayoutSpec
    publish: bool


def _validate_licensed_layout(source: LayoutSpec, licensed: LayoutSpec) -> None:
    """Checks that ``licensed`` reads ``source`` under one fixed layout."""

    if len(source.fields) != len(licensed.fields):
        raise ValueError(
            "Licensed layout must have the same number of fields as the source frame: "
            f"{len(source.fields)} vs. {len(licensed.fields)}"
        )

    for index, (source_entry, licensed_entry) in enumerate(
        zip(
            zip(source.fields, source.size, source.type, source.count),
            zip(licensed.fields, licensed.size, licensed.type, licensed.count),
        )
    ):
        if source_entry == licensed_entry:
            continue

        if source_entry == SOURCE_COLOR_FIELD and licensed_entry == LICENSED_COLOR_FIELD:
            continue

        raise ValueError(
            f"Licensed layout field #{index} {licensed_entry} is not compatible with "
            f"the source frame field {source_entry}; only the F4 rgb -> U4 rgba "
            "color-word replacement is allowed"
        )


def _expanded_field_slices(pc: PointCloud) -> List[Tuple[str, ...]]:
    """Returns the expanded structured-array names for each metadata field."""

    expanded = pc.fields
    slices: List[Tuple[str, ...]] = []
    cursor = 0
    for field_count in pc.metadata.count:
        slices.append(tuple(expanded[cursor : cursor + field_count]))
        cursor += field_count
    return slices


def project_to_layout(pc: PointCloud, layout: LayoutSpec) -> PointCloud:
    """Repackages a frame under a licensed inspection layout.

    The ordinary fields are carried over position by position, so frames whose
    underscore names were randomized while parsing still line up. The licensed
    ``U4 rgba`` color field reinterprets the source ``F4 rgb`` bytes without
    touching them, which keeps NaN-bit color words exact through ASCII output.
    """

    _validate_licensed_layout(LayoutSpec.from_metadata(pc.metadata), layout)

    source_slices = _expanded_field_slices(pc)
    arrays: List[np.ndarray] = []
    for index, (name, size, pcd_type, field_count) in enumerate(
        zip(layout.fields, layout.size, layout.type, layout.count)
    ):
        source_names = source_slices[index]
        source_entry = (
            _public_field_name(pc.metadata.fields[index]),
            pc.metadata.size[index],
            pc.metadata.type[index],
            pc.metadata.count[index],
        )
        if source_entry == SOURCE_COLOR_FIELD and (name, size, pcd_type, field_count) == (
            LICENSED_COLOR_FIELD
        ):
            arrays.append(np.asarray(pc.pc_data[source_names[0]]).view(np.uint32))
            continue

        for source_name in source_names:
            arrays.append(np.asarray(pc.pc_data[source_name]))

    metadata = _validate_metadata(
        {
            **layout.metadata_kwargs(),
            "points": pc.metadata.points,
            "width": pc.metadata.width,
            "height": pc.metadata.height,
            "viewpoint": pc.metadata.viewpoint,
            "data": Encoding.ASCII,
        }
    )
    return PointCloud(metadata, _compose_pc_data(tuple(arrays), metadata))


class DeliveryManifest:
    """A frozen manifest issued to one consumer."""

    def __init__(self, delivery: BatchDelivery, record: Mapping[str, Any]) -> None:
        self._delivery = delivery
        self._record = dict(record)

    @property
    def manifest_id(self) -> str:
        return str(self._record["manifest_id"])

    @property
    def consumer(self) -> str:
        return str(self._record["consumer"])

    @property
    def state(self) -> str:
        return str(self._record["state"])

    @property
    def continuation_id(self) -> int:
        return int(self._record["continuation_id"])

    @property
    def layout(self) -> LayoutSpec:
        return LayoutSpec.from_json(self._record["layout"])

    @property
    def frame_indices(self) -> Tuple[int, ...]:
        return tuple(self._record["frame_indices"])

    @property
    def frame_shapes(self) -> Tuple[Mapping[str, Any], ...]:
        """Per-frame width, height and viewpoint frozen into this manifest."""

        return tuple(dict(shape) for shape in self._record["frame_shapes"])

    def _resolve(self, relative_path: str) -> Path:
        return self._delivery.root / relative_path

    def read_frames(self) -> List[PointCloud]:
        """Reads every frame covered by this manifest in delivery order."""

        if self.consumer == INSPECTION:
            pc = PointCloud.from_path(self._resolve(str(self._record["file"])))
            # A single-point ASCII PCD loads as a 0-d structured scalar.
            data = np.atleast_1d(pc.pc_data)
            boundaries = np.cumsum([0, *self._record["frame_points"]])
            frames: List[PointCloud] = []
            for index, (start, end) in enumerate(zip(boundaries[:-1], boundaries[1:])):
                shape = self._record["frame_shapes"][index]
                metadata = pc.metadata.derive(
                    points=end - start,
                    width=int(shape["width"]),
                    height=int(shape["height"]),
                    viewpoint=tuple(shape["viewpoint"]),
                )
                frames.append(PointCloud(metadata, data[start:end]))
            return frames

        return [
            PointCloud.from_path(self._resolve(str(self._record["frame_files"][str(index)])))
            for index in self.frame_indices
        ]

    def read_all(self) -> PointCloud:
        """Reads the whole manifest as one PointCloud.

        Inspection manifests store every frame in one ASCII PCD, so the whole
        batch is read in one pass. Archive manifests keep one binary per frame
        with per-frame layouts, so callers must use :meth:`read_frames`.
        """

        if self.consumer != INSPECTION:
            raise ValueError(
                "Archive manifests keep one binary per frame; use read_frames() instead"
            )
        pc = PointCloud.from_path(self._resolve(str(self._record["file"])))
        pc.pc_data = np.atleast_1d(pc.pc_data)
        return pc


class BatchDelivery:
    """A local delivery batch backed by a directory on disk.

    The directory holds the per-consumer PCD files, a staging area for
    unpublished continuations and a JSON journal that freezes every issued
    manifest.
    """

    def __init__(self, root: PathLike, batch_id: Optional[str] = None) -> None:
        self.root = Path(root)
        for directory in (INSPECTION, ARCHIVE, STAGING):
            (self.root / directory).mkdir(parents=True, exist_ok=True)

        self._manifest_path = self.root / _MANIFEST_FILE
        if self._manifest_path.exists():
            with self._manifest_path.open(mode="r", encoding="utf-8") as fp:
                self._state: Dict[str, Any] = json.load(fp)
        else:
            self._state = {
                "batch_id": batch_id or uuid.uuid4().hex,
                "next_continuation": 1,
                "active_continuation": 0,
                "frames": [],
                "inspection_layouts": {},
                "manifests": {INSPECTION: [], ARCHIVE: []},
                "submissions": [],
            }
            self._store()

    @classmethod
    def open(cls, root: PathLike) -> BatchDelivery:
        """Reopens a previously created delivery batch."""

        path = Path(root) / _MANIFEST_FILE
        if not path.exists():
            raise FileNotFoundError(f"No delivery batch found at {path}")
        return cls(root)

    @property
    def batch_id(self) -> str:
        return str(self._state["batch_id"])

    def _store(self) -> None:
        _atomic_write(
            self._manifest_path,
            json.dumps(self._state, indent=2, sort_keys=True).encode("utf-8"),
        )

    def _find_submission(self, continuation_id: int) -> Optional[Dict[str, Any]]:
        for record in reversed(self._state["submissions"]):
            if int(record["continuation_id"]) == continuation_id:
                return record
        return None

    def _outcome(self, record: Mapping[str, Any]) -> SubmissionOutcome:
        return SubmissionOutcome(
            continuation_id=int(record["continuation_id"]),
            state=str(record["state"]),
            inspection_manifest_id=record.get("inspection_manifest_id"),
            archive_manifest_id=record.get("archive_manifest_id"),
            reason=record.get("reason"),
        )

    def _hold_pending(
        self, continuation_id: int, frame_index: int, reason: str
    ) -> SubmissionOutcome:
        record = {
            "continuation_id": continuation_id,
            "frame_index": frame_index,
            "state": STATE_PENDING,
            "reason": reason,
            "inspection_manifest_id": None,
            "archive_manifest_id": None,
        }
        self._state["submissions"].append(record)
        self._store()
        return self._outcome(record)

    def _register_archive_frame(self, pc: PointCloud, frame_index: int) -> str:
        relative = f"{ARCHIVE}/frame_{frame_index}_{uuid.uuid4().hex[:8]}.pcd"
        target = self.root / relative
        if target.exists():
            raise FileExistsError(f"Archive binary already registered at {target}")
        _atomic_write(target, _render_pcd(pc, Encoding.BINARY))
        return relative

    def _build_inspection_pcd(
        self, current_pc: PointCloud, frame_index: int, layout: LayoutSpec
    ) -> PointCloud:
        frames: List[PointCloud] = []
        for archived in self._state["frames"]:
            source = PointCloud.from_path(self.root / str(archived["archive_file"]))
            frames.append(project_to_layout(source, layout))
        frames.append(project_to_layout(current_pc, layout))

        if frame_index == 1:
            return frames[0]
        return PointCloud.from_list(frames)

    def _check_preconditions(
        self,
        pc: PointCloud,
        inspection_layout: Optional[LayoutSpec],
        continuation: _Continuation,
    ) -> Optional[SubmissionOutcome]:
        """Returns a pending outcome when the continuation must be held back."""

        continuation_id = continuation.continuation_id
        frame_index = continuation.frame_index
        source_layout = continuation.source_layout

        if inspection_layout is None:
            if frame_index == 1:
                raise ValueError("The first frame requires an inspection layout")
            return self._hold_pending(
                continuation_id,
                frame_index,
                "No inspection layout license for the new continuation",
            )

        try:
            _validate_licensed_layout(source_layout, inspection_layout)
            for archived in self._state["frames"]:
                _validate_licensed_layout(
                    LayoutSpec.from_json(archived["source_layout"]), inspection_layout
                )
        except ValueError as error:
            return self._hold_pending(continuation_id, frame_index, str(error))

        if frame_index > 1:
            first_archive = self.root / str(self._state["frames"][0]["archive_file"])
            try:
                PointCloud.from_path(first_archive)
            except OSError as error:
                return self._hold_pending(
                    continuation_id,
                    frame_index,
                    f"Registered first archive frame cannot back the new inspection "
                    f"manifest: {error}",
                )
        return None

    def _place_files(
        self,
        pc: PointCloud,
        inspection_layout: LayoutSpec,
        archive_relative: str,
        continuation: _Continuation,
    ) -> _PlacedFiles:
        """Writes the inspection PCD and positions the archive binary."""

        frame_index = continuation.frame_index
        publish = continuation.publish
        inspection_manifest_id = uuid.uuid4().hex
        archive_manifest_id = uuid.uuid4().hex
        inspection_pc = self._build_inspection_pcd(pc, frame_index, inspection_layout)
        inspection_payload = _render_pcd(inspection_pc, Encoding.ASCII)

        if publish:
            inspection_relative = f"{INSPECTION}/{inspection_manifest_id}.pcd"
            _atomic_write(self.root / inspection_relative, inspection_payload)
            return _PlacedFiles(
                inspection_manifest_id,
                archive_manifest_id,
                inspection_relative,
                archive_relative,
                None,
                STATE_PUBLISHED,
            )

        inspection_relative = f"{STAGING}/inspection_{inspection_manifest_id}.pcd"
        staged_archive_relative = f"{STAGING}/archive_{archive_manifest_id}_frame_{frame_index}.pcd"
        _atomic_write(self.root / inspection_relative, inspection_payload)
        os.replace(self.root / archive_relative, self.root / staged_archive_relative)
        return _PlacedFiles(
            inspection_manifest_id,
            archive_manifest_id,
            inspection_relative,
            staged_archive_relative,
            {INSPECTION: inspection_relative, ARCHIVE: staged_archive_relative},
            STATE_STAGED,
        )

    def _record_continuation(
        self,
        pc: PointCloud,
        inspection_layout: LayoutSpec,
        placed: _PlacedFiles,
        continuation: _Continuation,
    ) -> SubmissionOutcome:
        continuation_id = continuation.continuation_id
        frame_index = continuation.frame_index
        frame_record = {
            "frame_index": frame_index,
            "continuation_id": continuation_id,
            "points": pc.metadata.points,
            "width": pc.metadata.width,
            "height": pc.metadata.height,
            "viewpoint": list(pc.metadata.viewpoint),
            "source_layout": continuation.source_layout.to_json(),
            "archive_file": placed.archive_file,
        }
        self._state["frames"].append(frame_record)
        self._state["inspection_layouts"][str(continuation_id)] = inspection_layout.to_json()

        frame_indices = [record["frame_index"] for record in self._state["frames"]]
        frame_points = [record["points"] for record in self._state["frames"]]
        frame_shapes = [
            {
                "width": record["width"],
                "height": record["height"],
                "viewpoint": list(record["viewpoint"]),
            }
            for record in self._state["frames"]
        ]

        self._state["manifests"][INSPECTION].append(
            {
                "manifest_id": placed.inspection_manifest_id,
                "consumer": INSPECTION,
                "continuation_id": continuation_id,
                "state": placed.state,
                "layout": inspection_layout.to_json(),
                "frame_indices": frame_indices,
                "frame_points": frame_points,
                "frame_shapes": frame_shapes,
                "file": placed.inspection_file,
            }
        )
        self._state["manifests"][ARCHIVE].append(
            {
                "manifest_id": placed.archive_manifest_id,
                "consumer": ARCHIVE,
                "continuation_id": continuation_id,
                "state": placed.state,
                "layout": continuation.source_layout.to_json(),
                "frame_indices": frame_indices,
                "frame_shapes": frame_shapes,
                "frame_files": {
                    str(record["frame_index"]): str(record["archive_file"])
                    for record in self._state["frames"]
                },
            }
        )

        submission = {
            "continuation_id": continuation_id,
            "frame_index": frame_index,
            "state": placed.state,
            "reason": None,
            "inspection_manifest_id": placed.inspection_manifest_id,
            "archive_manifest_id": placed.archive_manifest_id,
            "staging": placed.staging,
        }
        self._state["submissions"].append(submission)

        if continuation.publish:
            self._state["active_continuation"] = continuation_id
            self._state["next_continuation"] = continuation_id + 1

        self._store()
        return self._outcome(submission)

    def _submit(
        self,
        pc: PointCloud,
        continuation_id: int,
        inspection_layout: Optional[LayoutSpec],
        publish: bool,
    ) -> SubmissionOutcome:
        existing = self._find_submission(continuation_id)
        if existing is not None and existing["state"] != STATE_PENDING:
            # A staged or published continuation is retried through the normal
            # entry points: release a staged one, confirm a published one. The
            # frame is never written a second time.
            if existing["state"] == STATE_STAGED and publish:
                return self.resend(continuation_id)
            return self._outcome(existing)

        if continuation_id != int(self._state["next_continuation"]):
            raise ValueError(
                f"Unexpected continuation id {continuation_id}; "
                f"next expected id is {self._state['next_continuation']}"
            )

        frame_index = len(self._state["frames"]) + 1
        source_layout = LayoutSpec.from_metadata(pc.metadata)
        continuation = _Continuation(continuation_id, frame_index, source_layout, publish)

        pending = self._check_preconditions(pc, inspection_layout, continuation)
        if pending is not None:
            return pending

        assert inspection_layout is not None
        archive_relative = self._register_archive_frame(pc, frame_index)
        placed = self._place_files(pc, inspection_layout, archive_relative, continuation)

        return self._record_continuation(pc, inspection_layout, placed, continuation)

    def publish_frame(
        self,
        pc: PointCloud,
        continuation_id: int,
        inspection_layout: Optional[LayoutSpec] = None,
    ) -> SubmissionOutcome:
        """Publishes a frame so both consumers switch to the new batch at once."""

        return self._submit(pc, continuation_id, inspection_layout, publish=True)

    def stage_frame(
        self,
        pc: PointCloud,
        continuation_id: int,
        inspection_layout: Optional[LayoutSpec] = None,
    ) -> SubmissionOutcome:
        """Writes a continuation without releasing it to the consumers."""

        return self._submit(pc, continuation_id, inspection_layout, publish=False)

    def query_submission(self, continuation_id: int) -> Optional[SubmissionOutcome]:
        """Returns the recorded state of a continuation, if it is known."""

        record = self._find_submission(continuation_id)
        return None if record is None else self._outcome(record)

    def resend(self, continuation_id: int) -> SubmissionOutcome:
        """Re-sends a continuation after an interruption.

        A staged continuation is moved into the consumer directories and
        released; an already published continuation is confirmed as-is so a
        lost success message cannot add the frame twice; a pending
        continuation stays pending.
        """

        record = self._find_submission(continuation_id)
        if record is None:
            raise KeyError(f"Unknown continuation id {continuation_id}")

        if record["state"] != STATE_STAGED:
            return self._outcome(record)

        staging = record["staging"]
        inspection_file = staging[INSPECTION]
        archive_file = staging[ARCHIVE]

        inspection_record = self._manifests(INSPECTION, continuation_id)
        archive_record = self._manifests(ARCHIVE, continuation_id)

        final_inspection = f"{INSPECTION}/{record['inspection_manifest_id']}.pcd"
        frame_index = int(record["frame_index"])
        final_archive = f"{ARCHIVE}/frame_{frame_index}_{uuid.uuid4().hex[:8]}.pcd"
        if (self.root / final_inspection).exists() or (self.root / final_archive).exists():
            raise FileExistsError("Refusing to overwrite an already registered delivery file")

        os.replace(self.root / inspection_file, self.root / final_inspection)
        os.replace(self.root / archive_file, self.root / final_archive)

        inspection_record["state"] = STATE_PUBLISHED
        inspection_record["file"] = final_inspection
        archive_record["state"] = STATE_PUBLISHED

        frame_record = self._state["frames"][frame_index - 1]
        frame_record["archive_file"] = final_archive
        for archived in archive_record["frame_files"]:
            if int(archived) == frame_index:
                archive_record["frame_files"][archived] = final_archive

        record["state"] = STATE_PUBLISHED
        record["staging"] = None
        self._state["active_continuation"] = continuation_id
        self._state["next_continuation"] = continuation_id + 1
        self._store()
        return self._outcome(record)

    def _manifests(self, consumer: str, continuation_id: int) -> Dict[str, Any]:
        for record in reversed(self._state["manifests"][consumer]):
            if int(record["continuation_id"]) == continuation_id:
                return record
        raise KeyError(f"No {consumer} manifest for continuation {continuation_id}")

    def issue_manifest(self, consumer: str) -> DeliveryManifest:
        """Issues the currently released manifest for a consumer."""

        if consumer not in CONSUMERS:
            raise ValueError(f"Unknown consumer {consumer}; expected one of {CONSUMERS}")

        for record in reversed(self._state["manifests"][consumer]):
            if record["state"] == STATE_PUBLISHED:
                return DeliveryManifest(self, record)
        raise LookupError(f"No published manifest for consumer {consumer} yet")

    def open_manifest(self, manifest_id: str) -> DeliveryManifest:
        """Reopens a previously issued manifest by its stable id."""

        for consumer in CONSUMERS:
            for record in self._state["manifests"][consumer]:
                if record["manifest_id"] == manifest_id:
                    return DeliveryManifest(self, record)
        raise KeyError(f"Unknown manifest id {manifest_id}")

    def acknowledge(self, manifest_id: str) -> DeliveryManifest:
        """Confirms receipt of a manifest without changing anything."""

        return self.open_manifest(manifest_id)
