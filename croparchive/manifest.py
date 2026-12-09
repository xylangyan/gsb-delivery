"""Audit-sheet (审核单) model and tolerant loader.

The canonical schema is documented in ``README_ARCHIVE.md``.  The loader also
accepts common Chinese field names so a task-provided audit sheet can be driven
directly without a conversion step.  Paths are resolved relative to the
manifest file directory (or ``input_root`` when given).
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .geometry import Rect, normalize_rect

TOP_ALIASES = {
    "quota_new_jpegs": ("quota_new_jpegs", "quota", "max_new_jpegs", "file_quota",
                        "数量限额", "额度", "限额", "本期额度"),
    "coordinate_space": ("coordinate_space", "coords", "坐标空间", "坐标系"),
    "sources": ("sources", "source_photos", "photos", "源照", "原照", "原图", "照片"),
    "crops": ("crops", "crop_specs", "裁片", "裁片区", "裁剪区"),
    "layouts": ("layouts", "pages", "版面", "版式", "页面"),
    "historical": ("historical_catalog", "historical", "history", "catalog",
                   "历史卷", "历史目录", "已发行", "历史档案", "目录"),
    "existing_archive": ("existing_archive", "existing", "draft_archive", "ready_made",
                         "现成档", "现成档案", "待核档", "现有档"),
    "tickets": ("tickets", "late_tickets", "amendments", "签票", "后到签票", "补签", "变更票"),
}

LAYOUT_ALIASES = {
    "id": ("id", "layout_id", "code", "编号", "版面号", "id "),
    "book": ("book", "volume", "book_id", "整本", "册", "卷"),
    "page": ("page", "page_id", "sheet", "页", "页码", "版位"),
    "title": ("title", "name", "标题", "名称"),
    "candidates": ("candidates", "choices", "options", "候选", "候选裁片", "选择"),
    "allowed_orientations": ("allowed_orientations", "orientations", "allowed_exif",
                             "允许方向", "允许的EXIF方向", "允许的方向", "方向许可", "exif方向"),
    "corner_order": ("corner_order", "corner_sequence", "required_corner_sequence",
                     "corner_permutation", "角序", "角次序", "镜像角序", "编号角序", "手性"),
    "chirality": ("chirality", "handedness", "手性要求", "手性"),
    "source_id": ("source_id", "source", "photo", "原照", "照片", "源照"),
    "crop_id": ("crop_id", "crop", "裁片", "裁片号"),
    "rect": ("rect", "crop_rect", "region", "pixel_rect", "像素位置", "原像素位置",
             "像素范围", "裁片区", "裁剪区域", "位置"),
    "corners": ("corners", "corner_labels", "numbered_corners", "编号角", "角标"),
    "affects": ("affects", "affected", "layouts", "关联版面", "影响版面", "作用于"),
    "patch": ("patch", "changes", "updates", "变更", "修改", "补丁"),
    "ticket_id": ("ticket_id", "id", "ticket", "签票号", "票号"),
    "path": ("path", "file", "filename", "路径", "文件"),
    "sha256": ("sha256", "hash", "digest", "checksum", "哈希", "签名", "校验"),
    "orientation": ("orientation", "orient", "exif_orientation", "claimed_orientation",
                    "方向", "exif方向", "声称方向"),
    "layouts_served": ("layouts", "layout_ids", "serves", "关联", "服务版面"),
}


def _pick(d: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in d and d[key] is not None:
            return d[key]
    lowered = {str(k).strip().lower(): v for k, v in d.items()}
    for key in keys:
        if key.lower() in lowered and lowered[key.lower()] is not None:
            return lowered[key.lower()]
    return default


def _alias(d: Dict[str, Any], field_name: str, default: Any = None) -> Any:
    return _pick(d, *LAYOUT_ALIASES.get(field_name, (field_name,)), default=default)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class SourcePhoto:
    id: str
    path: str
    sha256: Optional[str] = None
    declared_orientation: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    actual_orientation: Optional[int] = None
    verified: bool = False
    verify_error: Optional[str] = None


@dataclass
class CropSpec:
    id: str
    source_id: str
    rect: Rect
    # label -> stored corner role ("tl".."bl") when roles are given
    corner_roles: Dict[Any, str] = field(default_factory=dict)
    # label -> [x, y] source stored coordinates when explicit
    corner_coords: Dict[Any, List[int]] = field(default_factory=dict)


@dataclass
class Candidate:
    source_id: str
    rect: Rect
    crop_id: Optional[str] = None
    allowed_orientations: Tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8)
    required_sequences: Tuple[Tuple[Any, ...], ...] = ()
    chirality: Optional[str] = None  # "cw" / "ccw"
    corner_roles: Dict[Any, str] = field(default_factory=dict)
    corner_coords: Dict[Any, List[int]] = field(default_factory=dict)


@dataclass
class Layout:
    id: str
    candidates: List[Candidate]
    book: Optional[str] = None
    page: Optional[str] = None
    title: Optional[str] = None


@dataclass
class HistoricalArtifact:
    id: str
    path: str
    source_id: Optional[str]
    rect: Optional[Rect]
    orientation: Optional[int]
    layouts_served: Tuple[str, ...] = ()
    sha256: Optional[str] = None


@dataclass
class ExistingEntry:
    path: str
    layout_id: Optional[str] = None
    claimed_orientation: Optional[int] = None
    sha256: Optional[str] = None


@dataclass
class Ticket:
    id: str
    affects: Tuple[str, ...]
    patch: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AuditManifest:
    path: str
    base_dir: str
    quota: Optional[int]
    coordinate_space: str
    sources: Dict[str, SourcePhoto]
    crops: Dict[str, CropSpec]
    layouts: List[Layout]
    historical: List[HistoricalArtifact]
    existing: List[ExistingEntry]
    tickets: List[Ticket]
    raw: Dict[str, Any] = field(default_factory=dict)

    def resolve(self, ref: str) -> str:
        if os.path.isabs(ref):
            return ref
        return os.path.normpath(os.path.join(self.base_dir, ref))


def _norm_orientations(value: Any) -> Tuple[int, ...]:
    if value is None:
        return tuple(range(1, 9))
    if isinstance(value, int):
        value = [value]
    out: List[int] = []
    for item in value:
        if isinstance(item, dict):
            item = _pick(item, "orientation", "value", "dir", default=1)
        o = int(item)
        if o not in range(1, 9):
            raise ValueError(f"EXIF orientation must be 1..8, got {o}")
        if o not in out:
            out.append(o)
    return tuple(out)


def _norm_sequence(value: Any) -> Tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, int)):
        return (value,)
    return tuple(value)


def _norm_sequence_set(value: Any) -> Tuple[Tuple[Any, ...], ...]:
    """Normalise a corner-order permission to a tuple of label sequences.

    Accepts a single flat sequence ``[1, 4, 3, 2]`` or a set of sequences
    ``[[1, 2, 3, 4], [2, 1, 4, 3]]``.
    """
    if value is None:
        return ()
    if isinstance(value, (str, int)):
        return ((value,),)
    if isinstance(value, (list, tuple)):
        if len(value) > 0 and isinstance(value[0], (list, tuple)):
            return tuple(tuple(seq) for seq in value)
        return (tuple(value),)
    return ()


def _parse_corners(value: Any) -> Tuple[Dict[Any, str], Dict[Any, List[int]]]:
    roles: Dict[Any, str] = {}
    coords: Dict[Any, List[int]] = {}
    if not value:
        return roles, coords
    if isinstance(value, dict):
        for label, spec in value.items():
            key = label if not str(label).isdigit() else int(label)
            if isinstance(spec, str):
                roles[key] = spec.strip().lower()
            elif isinstance(spec, (list, tuple)) and len(spec) == 2:
                coords[key] = [int(spec[0]), int(spec[1])]
            elif isinstance(spec, dict):
                role = _pick(spec, "corner", "role", "position", "角", default=None)
                xy = _pick(spec, "coord", "coords", "xy", "位置", default=None)
                if role:
                    roles[key] = str(role).strip().lower()
                elif xy:
                    coords[key] = [int(xy[0]), int(xy[1])]
    return roles, coords


def _candidate_from_dict(d: Dict[str, Any], default_orientations,
                         default_sequences, default_chirality,
                         crops: Dict[str, CropSpec]) -> Candidate:
    crop_id = _alias(d, "crop_id")
    source_id = _alias(d, "source_id")
    rect_val = _alias(d, "rect")
    corner_val = _alias(d, "corners")
    orients = _norm_orientations(_alias(d, "allowed_orientations", default=None)) \
        if _alias(d, "allowed_orientations") is not None else default_orientations
    seq_val = _alias(d, "corner_order")
    sequences = _norm_sequence_set(seq_val) if seq_val is not None else default_sequences
    chirality = _alias(d, "chirality", default=default_chirality)

    if crop_id and crop_id in crops:
        crop = crops[str(crop_id)]
        source_id = source_id or crop.source_id
        rect = crop.rect if rect_val is None else normalize_rect(rect_val)
        roles, coords = _parse_corners(corner_val) if corner_val else (crop.corner_roles, crop.corner_coords)
    else:
        if rect_val is None:
            raise ValueError(f"candidate {d!r} has neither crop id nor rect")
        rect = normalize_rect(rect_val)
        roles, coords = _parse_corners(corner_val)

    if source_id is None:
        raise ValueError(f"candidate {d!r} missing source id")
    return Candidate(
        source_id=str(source_id),
        rect=rect,
        crop_id=str(crop_id) if crop_id else None,
        allowed_orientations=orients,
        required_sequences=sequences,
        chirality=str(chirality) if chirality else None,
        corner_roles=roles,
        corner_coords=coords,
    )


def manifest_from_dict(raw: Dict[str, Any], base_dir: str,
                       path: str = "<manifest>") -> AuditManifest:
    if not isinstance(raw, dict):
        raise ValueError("audit manifest must be a JSON object")
    base_dir = os.path.abspath(base_dir)

    def top(name: str, default: Any = None) -> Any:
        return _pick(raw, *TOP_ALIASES[name], default=default)

    quota = top("quota_new_jpegs")
    quota = int(quota) if quota is not None else None
    coordinate_space = str(top("coordinate_space", "stored")).strip().lower()

    sources: Dict[str, SourcePhoto] = {}
    raw_sources = top("sources", []) or []
    source_items = raw_sources.items() if isinstance(raw_sources, dict) else \
        ((None, item) for item in raw_sources)
    for dict_key, item in source_items:
        if isinstance(item, str):
            sid, spath = item, item
            item = {"id": sid, "path": spath}
        sid = str(_pick(item, "id", "source_id", "photo_id", "编号",
                        default=dict_key or item.get("path")))
        spath = str(_pick(item, "path", "file", "src", "路径", "文件", default=sid))
        sources[sid] = SourcePhoto(
            id=sid,
            path=spath,
            sha256=_pick(item, "sha256", "hash", "digest", "签名", "校验", default=None),
            declared_orientation=_pick(item, "orientation", "exif_orientation", "方向", default=None),
        )

    crops: Dict[str, CropSpec] = {}
    raw_crops = top("crops", []) or []
    crop_items = raw_crops.items() if isinstance(raw_crops, dict) else \
        ((None, item) for item in raw_crops)
    for dict_key, item in crop_items:
        if isinstance(item, str):
            cid = item
            item = {"id": cid}
        cid = str(_pick(item, "id", "crop_id", "编号", "裁片号",
                        default=dict_key or item.get("id")))
        source_id = str(_pick(item, "source_id", "source", "photo", "原照", default=""))
        rect = normalize_rect(_pick(item, "rect", "pixel_rect", "位置", "像素位置",
                                    "原像素位置", "裁片区", "区域"))
        roles, coords = _parse_corners(_pick(item, "corners", "corner_labels", "编号角", default=None))
        crops[cid] = CropSpec(id=cid, source_id=source_id, rect=rect,
                              corner_roles=roles, corner_coords=coords)

    layouts: List[Layout] = []
    for item in top("layouts", []) or []:
        lid = str(_alias(item, "id", default=f"L{len(layouts) + 1}"))
        default_orients = _norm_orientations(_alias(item, "allowed_orientations"))
        seq_val = _alias(item, "corner_order")
        default_seqs = _norm_sequence_set(seq_val)
        default_chir = _alias(item, "chirality")
        cand_dicts = _alias(item, "candidates", default=None)
        candidates: List[Candidate] = []
        if cand_dicts:
            for cd in cand_dicts:
                candidates.append(_candidate_from_dict(
                    cd, default_orients, default_seqs, default_chir, crops))
        else:
            candidates.append(_candidate_from_dict(
                item, default_orients, default_seqs, default_chir, crops))
        layouts.append(Layout(
            id=lid,
            candidates=candidates,
            book=_alias(item, "book"),
            page=_alias(item, "page"),
            title=_alias(item, "title"),
        ))

    historical: List[HistoricalArtifact] = []
    for item in top("historical", []) or []:
        if isinstance(item, dict) and "artifacts" in item:
            for art in item.get("artifacts", []) or []:
                historical.append(_historical_from_dict(art))
        elif isinstance(item, dict):
            historical.append(_historical_from_dict(item))
        elif isinstance(item, str):
            historical.append(HistoricalArtifact(id=os.path.basename(item), path=item,
                                                source_id=None, rect=None, orientation=None))

    existing: List[ExistingEntry] = []
    for item in top("existing_archive", []) or []:
        if isinstance(item, str):
            existing.append(ExistingEntry(path=item))
        else:
            existing.append(ExistingEntry(
                path=str(_alias(item, "path")),
                layout_id=_alias(item, "layout_id"),
                claimed_orientation=_alias(item, "orientation"),
                sha256=_alias(item, "sha256"),
            ))

    tickets: List[Ticket] = []
    for item in top("tickets", []) or []:
        affects = _alias(item, "affects", default=[]) or []
        if isinstance(affects, str):
            affects = [affects]
        tickets.append(Ticket(
            id=str(_alias(item, "ticket_id", default=f"T{len(tickets) + 1}")),
            affects=tuple(str(a) for a in affects),
            patch=_alias(item, "patch", default={}) or {},
        ))

    return AuditManifest(
        path=path, base_dir=base_dir, quota=quota, coordinate_space=coordinate_space,
        sources=sources, crops=crops, layouts=layouts, historical=historical,
        existing=existing, tickets=tickets, raw=raw,
    )


def load_manifest(path: str, input_root: Optional[str] = None) -> AuditManifest:
    path = os.path.abspath(path)
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    return manifest_from_dict(raw, input_root or os.path.dirname(path), path)


def _historical_from_dict(item: Dict[str, Any]) -> HistoricalArtifact:
    rect_val = _alias(item, "rect")
    served = _alias(item, "layouts_served", default=[]) or []
    if isinstance(served, str):
        served = [served]
    orient = _alias(item, "orientation")
    return HistoricalArtifact(
        id=str(_alias(item, "id", default=os.path.basename(str(_alias(item, "path"))))),
        path=str(_alias(item, "path")),
        source_id=_alias(item, "source_id"),
        rect=normalize_rect(rect_val) if rect_val else None,
        orientation=int(orient) if orient is not None else None,
        layouts_served=tuple(str(s) for s in served),
        sha256=_alias(item, "sha256"),
    )


def apply_ticket(manifest: AuditManifest, ticket: Ticket) -> AuditManifest:
    """Return a NEW manifest with a late ticket's patches applied to affected layouts.

    Only layouts whose id is in ``ticket.affects`` (or ``"*"``/``"all"``) are
    modified; all other layouts and every source/historical entry are shared by
    reference.  The producer uses this to scope incremental emission.
    """
    import copy

    patched_layouts: List[Layout] = []
    affects_all = any(str(a).lower() in ("*", "all", "全部", "所有版面") for a in ticket.affects)
    for layout in manifest.layouts:
        if affects_all or layout.id in ticket.affects:
            raw_layout = next((l for l in manifest.raw.get("layouts", [])
                               if str(_pick(l, "id", default=None)) == layout.id), {})
            merged = copy.deepcopy(raw_layout) if isinstance(raw_layout, dict) else {}
            merged.update(copy.deepcopy(ticket.patch or {}))
            patched = manifest_from_dict(
                {"layouts": [merged],
                 "sources": manifest.raw.get("sources", []),
                 "crops": manifest.raw.get("crops", [])},
                manifest.base_dir, manifest.path)
            patched_layouts.append(patched.layouts[0])
        else:
            patched_layouts.append(layout)
    return AuditManifest(
        path=manifest.path, base_dir=manifest.base_dir, quota=manifest.quota,
        coordinate_space=manifest.coordinate_space, sources=manifest.sources,
        crops=manifest.crops, layouts=patched_layouts, historical=manifest.historical,
        existing=manifest.existing, tickets=manifest.tickets + [ticket], raw=manifest.raw,
    )
