"""
Structured image-preview extraction.

The generic :class:`~metadata_parser.MetadataParser` metadata stores collapse
repeated OpenGraph image tags into string or list values, which loses the HTML
order and the tag a dimension was originally attached to. This module keeps the
parsing order and the provenance of every value, then selects a preview from
that structure.

Vocabulary used in this module:

* a "source" is one image root, identified by its declared URL (the
  ``og:image`` / ``og:image:url`` / ``image`` root tag)
* each source owns its own ``width`` / ``height`` / ``type`` / ``alt`` columns;
  a dimension only ever applies to the source currently open in HTML order
* a "preview" is a source that passes the page's approval rules

The extraction itself runs in :meth:`MetadataParser.parse`; this module only
holds the data structures, the selection rules, and the product registry used
for incremental re-checks.
"""

# stdlib
from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import hashlib
from itertools import combinations
import json
import os
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple
from typing import Union


# ------------------------------------------------------------------------------
# Approval switches
# ------------------------------------------------------------------------------


#: accepted shapes for an approved-column argument.
Iterableish = Union[str, List[str], Tuple[str, ...], None]


#: the image columns this library knows how to turn on or off per document.
IMAGE_FIELDS: Tuple[str, ...] = (
    "image",
    "image:url",
    "image:secure_url",
    "image:width",
    "image:height",
    "image:type",
    "image:alt",
)

#: columns that open a new image root (a new "section").
IMAGE_ROOT_FIELDS: Tuple[str, ...] = ("image", "image:url", "image:secure_url")

#: dimension columns; each is recorded against its own source, in HTML order.
IMAGE_DIMENSION_FIELDS: Tuple[str, ...] = ("image:width", "image:height")

#: sensible default minimums; a preview must clear both when dimensions exist.
DEFAULT_MIN_WIDTH: int = 200
DEFAULT_MIN_HEIGHT: int = 200


def normalize_image_fields(
    enabled_fields: Optional[Iterableish] = None,
) -> Tuple[str, ...]:
    """
    Normalize the approved image columns into a tuple of canonical field names.

    ``None`` means every known column is approved. A string is treated as a
    single column. Unknown columns raise ``ValueError`` so a typo can never
    silently widen or narrow an approval boundary.
    """
    if enabled_fields is None:
        return IMAGE_FIELDS
    if isinstance(enabled_fields, str):
        enabled_fields = [enabled_fields]
    normalized = []
    for name in enabled_fields:
        canonical = name.strip().lower()
        if canonical not in IMAGE_FIELDS:
            raise ValueError("unknown image field: %s" % name)
        if canonical not in normalized:
            normalized.append(canonical)
    return tuple(normalized)


# ------------------------------------------------------------------------------
# Parsed structures
# ------------------------------------------------------------------------------


@dataclass
class TagOrigin:
    """
    Where a single parsed value came from.

    `tag`
        the HTML tag name, such as ``meta`` or ``link``
    `attribute`
        the attribute carrying the field label (``property`` or ``name``)
    `field`
        the label as written in the document, e.g. ``og:image:width``
    `value_attribute`
        the attribute carrying the value (``content``, ``href``, ...)
    `position`
        zero-based index of the tag among the document's scanned tags
    `line`
        one-based source line when the parser exposes it, otherwise ``None``
    """

    tag: str
    attribute: str
    field: str
    value_attribute: str
    position: int
    line: Optional[int] = None


@dataclass
class Dimension:
    """One width/height value and the exact tag it was read from."""

    field: str
    value: int
    origin: TagOrigin


@dataclass
class PreviewImage:
    """
    One image root and everything declared underneath it.

    `url`
        declared URL exactly as written, before absolute-URL reconstruction
    `root_field`
        which root column opened this source (``image`` / ``image:url`` / ...)
    `origin`
        provenance of the root tag
    `dimensions`
        every width/height tag attached to this source, in HTML order
    `attributes`
        first value per non-dimension column (``image:type``, ``image:alt``),
        each mapped to the tag it came from
    """

    url: str
    root_field: str
    origin: TagOrigin
    dimensions: List[Dimension] = field(default_factory=list)
    attributes: Dict[str, Tuple[str, TagOrigin]] = field(default_factory=dict)

    @property
    def width(self) -> Optional[int]:
        for dimension in self.dimensions:
            if dimension.field == "image:width":
                return dimension.value
        return None

    @property
    def height(self) -> Optional[int]:
        for dimension in self.dimensions:
            if dimension.field == "image:height":
                return dimension.value
        return None

    def dimension_origin(self, field: str) -> Optional[TagOrigin]:
        for dimension in self.dimensions:
            if dimension.field == field:
                return dimension.origin
        return None

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe representation, including every value's origin."""
        return {
            "url": self.url,
            "root_field": self.root_field,
            "origin": _origin_to_dict(self.origin),
            "width": self.width,
            "height": self.height,
            "width_origin": _origin_to_dict(self.dimension_origin("image:width")),
            "height_origin": _origin_to_dict(self.dimension_origin("image:height")),
            "dimensions": [
                {
                    "field": dimension.field,
                    "value": dimension.value,
                    "origin": _origin_to_dict(dimension.origin),
                }
                for dimension in self.dimensions
            ],
            "attributes": {
                key: {"value": value, "origin": _origin_to_dict(origin)}
                for key, (value, origin) in self.attributes.items()
            },
        }


def _origin_to_dict(origin: Optional[TagOrigin]) -> Optional[Dict[str, Any]]:
    if origin is None:
        return None
    return {
        "tag": origin.tag,
        "attribute": origin.attribute,
        "field": origin.field,
        "value_attribute": origin.value_attribute,
        "position": origin.position,
        "line": origin.line,
    }


# ------------------------------------------------------------------------------
# Builder: turns ordered tag events into image sources
# ------------------------------------------------------------------------------


class ImagePreviewSetBuilder:
    """
    Consumes image-related tag events in HTML order.

    A root column opens a new source; dimension and attribute columns attach to
    the source currently open. When the root column for a section is switched
    off, that section has no visible source: subsequent columns stay locked to
    their original position as orphans instead of being reassigned to the
    preceding approved image. Every orphan keeps its full :class:`TagOrigin`.
    """

    def __init__(self, enabled_fields: Optional[Iterableish] = None):
        self.enabled_fields = normalize_image_fields(enabled_fields)
        self.sources: List[PreviewImage] = []
        self.orphan_dimensions: List[Dimension] = []
        self.orphan_attributes: Dict[str, Tuple[str, TagOrigin]] = {}
        self._current: Optional[PreviewImage] = None

    def add(
        self,
        field: str,
        value: str,
        origin: TagOrigin,
    ) -> None:
        """
        Record one tag event.

        Tags whose column is not in the approved set are ignored. Approved
        tags that appear while no approved root is open are retained as
        orphans, never attributed to an earlier image.
        """
        if field not in self.enabled_fields:
            if field in IMAGE_ROOT_FIELDS:
                # the section is closed; later columns belong to this section,
                # not to whatever image preceded it
                self._current = None
            return
        if field in IMAGE_ROOT_FIELDS:
            source = PreviewImage(
                url=value,
                root_field=field,
                origin=origin,
            )
            self.sources.append(source)
            self._current = source
            return
        if field in IMAGE_DIMENSION_FIELDS:
            dimension_value = _coerce_dimension(value)
            if dimension_value is None:
                return
            dimension = Dimension(field=field, value=dimension_value, origin=origin)
            if self._current is not None:
                self._current.dimensions.append(dimension)
            else:
                self.orphan_dimensions.append(dimension)
            return
        # ordinary descriptive column; first occurrence wins, matching the
        # first-wins rule used for root-level metadata elsewhere in the library
        if self._current is not None:
            self._current.attributes.setdefault(field, (value, origin))
        else:
            self.orphan_attributes.setdefault(field, (value, origin))

    def build(self) -> "ImagePreviewSet":
        return ImagePreviewSet(
            sources=self.sources,
            enabled_fields=self.enabled_fields,
            orphan_dimensions=self.orphan_dimensions,
            orphan_attributes=self.orphan_attributes,
        )


def _coerce_dimension(value: str) -> Optional[int]:
    text = value.strip()
    if not text:
        return None
    try:
        dimension = int(text)
    except (TypeError, ValueError):
        return None
    if dimension < 0:
        return None
    return dimension


# ------------------------------------------------------------------------------
# Selection
# ------------------------------------------------------------------------------


@dataclass
class ImageApproval:
    """
    The approval boundary applied when selecting a preview.

    `enabled_fields`
        columns approved for this document; switching a root column off removes
        that source, switching a dimension column off ignores that dimension
    `min_width` / `min_height`
        inclusive minimums. Sources without any declared dimensions are only
        accepted when `require_dimensions` is ``False``
    `require_dimensions`
        when ``True`` (default) a source must declare both width and height
    """

    enabled_fields: Tuple[str, ...] = IMAGE_FIELDS
    min_width: int = DEFAULT_MIN_WIDTH
    min_height: int = DEFAULT_MIN_HEIGHT
    require_dimensions: bool = True

    @classmethod
    def from_options(
        cls,
        enabled_fields: Optional[Iterableish] = None,
        min_width: int = DEFAULT_MIN_WIDTH,
        min_height: int = DEFAULT_MIN_HEIGHT,
        require_dimensions: bool = True,
    ) -> "ImageApproval":
        return cls(
            enabled_fields=normalize_image_fields(enabled_fields),
            min_width=min_width,
            min_height=min_height,
            require_dimensions=require_dimensions,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled_fields": list(self.enabled_fields),
            "min_width": self.min_width,
            "min_height": self.min_height,
            "require_dimensions": self.require_dimensions,
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ImageApproval":
        return cls(
            enabled_fields=tuple(payload["enabled_fields"]),
            min_width=payload["min_width"],
            min_height=payload["min_height"],
            require_dimensions=payload["require_dimensions"],
        )


class ImagePreviewSet:
    """
    The structured image product of one parsed document.

    The set is built once per parse and supports cheap re-selection under a
    changed approval boundary without touching the HTML again. Orphan columns
    are approved tags whose own root section was switched off; they remain
    traceable but never attach to another source.
    """

    def __init__(
        self,
        sources: List[PreviewImage],
        enabled_fields: Tuple[str, ...] = IMAGE_FIELDS,
        orphan_dimensions: Optional[List[Dimension]] = None,
        orphan_attributes: Optional[Dict[str, Tuple[str, TagOrigin]]] = None,
    ):
        self.sources = sources
        self.enabled_fields = enabled_fields
        self.orphan_dimensions = orphan_dimensions or []
        self.orphan_attributes = orphan_attributes or {}

    # -- legacy-compatible access -------------------------------------------

    def first_url(self) -> Optional[str]:
        """The first image root actually read, mirroring the legacy first tag."""
        if not self.sources:
            return None
        return self.sources[0].url

    def first_origin(self) -> Optional[TagOrigin]:
        if not self.sources:
            return None
        return self.sources[0].origin

    # -- new selection -------------------------------------------------------

    def eligible(self, approval: Optional[ImageApproval] = None) -> List[PreviewImage]:
        """All sources passing the approval boundary, still in HTML order."""
        approval = approval or ImageApproval(enabled_fields=self.enabled_fields)
        eligible_sources: List[PreviewImage] = []
        for source in self.sources:
            if source.root_field not in approval.enabled_fields:
                continue
            width = source.width
            height = source.height
            if "image:width" not in approval.enabled_fields:
                width = None
            if "image:height" not in approval.enabled_fields:
                height = None
            if approval.require_dimensions and (width is None or height is None):
                continue
            if width is not None and width < approval.min_width:
                continue
            if height is not None and height < approval.min_height:
                continue
            eligible_sources.append(source)
        return eligible_sources

    def select_preview(
        self,
        approval: Optional[ImageApproval] = None,
    ) -> Optional[PreviewImage]:
        """First eligible source in HTML order, or ``None``."""
        eligible_sources = self.eligible(approval)
        if not eligible_sources:
            return None
        return eligible_sources[0]

    def minimum_approved_fields(
        self,
        approval: Optional[ImageApproval] = None,
    ) -> Tuple[str, ...]:
        """
        The smallest set of columns that still publishes the selected preview.

        Every subset of the approved columns is tried in increasing size, so
        the answer has the minimum possible column count. Ties resolve in the
        canonical :data:`IMAGE_FIELDS` order, keeping the result deterministic.
        An unpublishable document (no selected preview) returns an empty tuple.
        """
        approval = approval or ImageApproval(enabled_fields=self.enabled_fields)
        selected = self.select_preview(approval)
        if selected is None:
            return tuple()
        approved = tuple(
            name for name in IMAGE_FIELDS if name in approval.enabled_fields
        )
        for size in range(1, len(approved) + 1):
            for subset in combinations(approved, size):
                if selected.root_field not in subset:
                    continue
                trial_approval = ImageApproval(
                    enabled_fields=subset,
                    min_width=approval.min_width,
                    min_height=approval.min_height,
                    require_dimensions=approval.require_dimensions,
                )
                if self.select_preview(trial_approval) is selected:
                    return subset
        return tuple()  # pragma: no cover - the full approval always works

    # -- serialization -------------------------------------------------------

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled_fields": list(self.enabled_fields),
            "sources": [source.to_dict() for source in self.sources],
            "orphan_dimensions": [
                {
                    "field": dimension.field,
                    "value": dimension.value,
                    "origin": _origin_to_dict(dimension.origin),
                }
                for dimension in self.orphan_dimensions
            ],
            "orphan_attributes": {
                key: {"value": value, "origin": _origin_to_dict(origin)}
                for key, (value, origin) in self.orphan_attributes.items()
            },
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ImagePreviewSet":
        sources = [
            PreviewImage(
                url=item["url"],
                root_field=item["root_field"],
                origin=_origin_from_dict(item["origin"]),
                dimensions=[
                    Dimension(
                        field=dimension["field"],
                        value=dimension["value"],
                        origin=_origin_from_dict(dimension["origin"]),
                    )
                    for dimension in item["dimensions"]
                ],
                attributes={
                    key: (value["value"], _origin_from_dict(value["origin"]))
                    for key, value in item["attributes"].items()
                },
            )
            for item in payload["sources"]
        ]
        orphan_dimensions = [
            Dimension(
                field=dimension["field"],
                value=dimension["value"],
                origin=_origin_from_dict(dimension["origin"]),
            )
            for dimension in payload.get("orphan_dimensions", [])
        ]
        orphan_attributes = {
            key: (value["value"], _origin_from_dict(value["origin"]))
            for key, value in payload.get("orphan_attributes", {}).items()
        }
        return cls(
            sources=sources,
            enabled_fields=tuple(payload.get("enabled_fields", IMAGE_FIELDS)),
            orphan_dimensions=orphan_dimensions,
            orphan_attributes=orphan_attributes,
        )


def _origin_from_dict(payload: Optional[Dict[str, Any]]) -> TagOrigin:
    if payload is None:  # pragma: no cover - defensive, origins always serialize
        raise ValueError("origin payload is required")
    return TagOrigin(
        tag=payload["tag"],
        attribute=payload["attribute"],
        field=payload["field"],
        value_attribute=payload["value_attribute"],
        position=payload["position"],
        line=payload.get("line"),
    )


# ------------------------------------------------------------------------------
# Product registry: incremental re-checks across approval boundaries
# ------------------------------------------------------------------------------


class ImageProductConflict(Exception):
    """
    Raised when two approval boundaries produce incompatible publications for
    the same document and the caller requires a single shared switch set.
    """

    def __init__(self, document_key: str, first_url: str, second_url: str):
        self.document_key = document_key
        self.first_url = first_url
        self.second_url = second_url
        super().__init__(
            "conflicting previews for document %s: %r vs %r"
            % (document_key, first_url, second_url)
        )


class ImageProductRegistry:
    """
    Persists structured image products on disk and re-checks them locally.

    Each document is keyed by a hash of its fetched bytes plus the requested and
    response URLs, so replaying the same saved product never re-parses HTML.
    Changing one document's approval boundary only re-runs selection for that
    document; every other document reuses its on-disk product.

    The registry deliberately stores plain JSON: a previous build's products can
    be inspected or re-checked with the current library version.
    """

    VERSION = 1

    def __init__(self, directory: str):
        self.directory = directory
        os.makedirs(self.directory, exist_ok=True)

    # -- keys / paths --------------------------------------------------------

    @staticmethod
    def document_key(
        html: str,
        url: Optional[str] = None,
        url_actual: Optional[str] = None,
    ) -> str:
        digest = hashlib.sha256()
        for chunk in (url or "", url_actual or "", html):
            digest.update(chunk.encode("utf-8"))
            digest.update(b"\x1e")
        return digest.hexdigest()

    def _path(self, document_key: str) -> str:
        return os.path.join(self.directory, document_key + ".json")

    # -- write / read --------------------------------------------------------

    def save(
        self,
        document_key: str,
        preview_set: ImagePreviewSet,
        approval: ImageApproval,
        url: Optional[str] = None,
        url_actual: Optional[str] = None,
    ) -> Dict[str, Any]:
        selected = preview_set.select_preview(approval)
        payload = {
            "version": self.VERSION,
            "document_key": document_key,
            "url": url,
            "url_actual": url_actual,
            "approval": approval.to_dict(),
            "product": preview_set.to_dict(),
            "selected": selected.to_dict() if selected is not None else None,
            "minimum_approved_fields": list(
                preview_set.minimum_approved_fields(approval)
            ),
        }
        with open(self._path(document_key), "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
        return payload

    def load(self, document_key: str) -> Optional[Dict[str, Any]]:
        path = self._path(document_key)
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def load_preview_set(self, document_key: str) -> Optional[ImagePreviewSet]:
        payload = self.load(document_key)
        if payload is None:
            return None
        return ImagePreviewSet.from_dict(payload["product"])

    # -- incremental re-check -----------------------------------------------

    def recheck(
        self,
        document_key: str,
        approval: ImageApproval,
        *,
        allow_conflict: bool = False,
    ) -> Dict[str, Any]:
        """
        Re-run selection for one document from its saved product.

        Raises :class:`ImageProductConflict` when the document was published
        under a different preview and ``allow_conflict`` is ``False``; the
        caller can instead collect conflict pages by passing ``True`` and
        inspecting the returned ``conflict`` flag.
        """
        payload = self.load(document_key)
        if payload is None:
            raise KeyError("no saved product for document %s" % document_key)
        preview_set = ImagePreviewSet.from_dict(payload["product"])
        selected = preview_set.select_preview(approval)
        previous = payload.get("selected")
        previous_url = previous["url"] if previous else None
        selected_url = selected.url if selected else None
        conflict = previous_url != selected_url
        if conflict and not allow_conflict:
            raise ImageProductConflict(document_key, previous_url, selected_url)
        return {
            "document_key": document_key,
            "conflict": conflict,
            "previous_url": previous_url,
            "selected_url": selected_url,
            "minimum_approved_fields": preview_set.minimum_approved_fields(approval),
            "selected": selected.to_dict() if selected is not None else None,
        }

    def shared_approval(
        self,
        approvals: Dict[str, ImageApproval],
    ) -> Tuple[ImageApproval, List[str]]:
        """
        Find one switch set every saved document can publish under.

        ``approvals`` maps each document key to the boundary it was generated
        under. The intersection of all approved columns is the only candidate a
        document was not already approved for; documents whose preview changes
        under that intersection are returned as conflict pages.
        """
        if not approvals:
            return ImageApproval(), []
        shared_fields = set(IMAGE_FIELDS)
        baseline: Optional[ImageApproval] = None
        for approval in approvals.values():
            shared_fields &= set(approval.enabled_fields)
            if baseline is None:
                baseline = approval
        assert baseline is not None
        shared_approval = ImageApproval(
            enabled_fields=tuple(sorted(shared_fields)),
            min_width=baseline.min_width,
            min_height=baseline.min_height,
            require_dimensions=baseline.require_dimensions,
        )
        conflicts: List[str] = []
        for document_key in approvals:
            result = self.recheck(document_key, shared_approval, allow_conflict=True)
            if result["conflict"]:
                conflicts.append(document_key)
        return shared_approval, conflicts
