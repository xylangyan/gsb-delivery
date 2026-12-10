"""Rtree spatial entry for the inspection application.

The survey workflow keeps using the ordinary Rtree API unchanged:

* one :class:`rtree.index.Index` stores every original order rectangle with an
  integer entry id;
* another stores every manifest permission region (a permission without an
  explicit region is stored over the inspection domain);
* a third stores revocation rectangles.

Whole-window and point inspection first call ``intersection`` on these trees
(the "原有 Rtree 巡检入口").  Rtree works on floating point doubles and uses
closed bounds, so the returned ids are only candidates: the exact rational
half-open predicates in :mod:`surveyinspect.model` adjudicate every match.
Query boxes are inflated by a tiny relative amount to avoid boundary rounding
misses; extra candidates are harmless because they are re-checked exactly.

If the editable ``rtree`` checkout cannot find ``libspatialindex_c``, this
module also looks for the usual wheel/cache locations before importing it.
"""

from __future__ import annotations

import glob
import os
from pathlib import Path
from typing import Any

from .geometry import Edge, Point, Rect, point_rtree_box, rect_rtree_query_box
from .model import Ledger, Permission, Revocation


def ensure_native_library() -> None:
    """Best-effort discovery of ``libspatialindex_c`` before importing rtree."""
    if os.environ.get("SPATIALINDEX_C_LIBRARY"):
        return

    candidates: list[Path] = []
    home = Path.home()
    patterns = [
        home
        / ".cache"
        / "uv"
        / "archive-v0"
        / "*"
        / "rtree"
        / "lib"
        / "libspatialindex_c.dylib",
        home
        / ".cache"
        / "uv"
        / "archive-v0"
        / "*"
        / "rtree"
        / "lib"
        / "libspatialindex_c.so",
        home
        / ".cache"
        / "pip"
        / "wheels"
        / "*"
        / "rtree"
        / "rtree"
        / "lib"
        / "libspatialindex_c.dylib",
        Path("/opt/homebrew/lib/libspatialindex_c.dylib"),
        Path("/usr/local/lib/libspatialindex_c.dylib"),
        Path("/usr/lib/x86_64-linux-gnu/libspatialindex_c.so"),
        Path("/usr/lib/libspatialindex_c.so"),
    ]
    for pattern in patterns:
        candidates.extend(Path(p) for p in glob.glob(str(pattern)))
    # Last resort for sandboxes where HOME is redirected but the real user
    # cache lives under /Users/<user>.
    candidates.extend(
        Path(p)
        for p in glob.glob(
            "/Users/*/.cache/uv/archive-v0/*/rtree/lib/libspatialindex_c.dylib"
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            os.environ["SPATIALINDEX_C_LIBRARY"] = str(candidate)
            return


def load_rtree_index_module() -> Any:
    ensure_native_library()
    from rtree import index  # imported after the library hint is set

    return index


class RtreeCatalog:
    """Ordinary Rtree indexes over a ledger, with exact candidate adjudication."""

    def __init__(self, ledger: Ledger, domain: Rect) -> None:
        self.ledger = ledger
        self.domain = domain
        index_mod = load_rtree_index_module()
        self._index = index_mod.Index

        self.order_tree = self._index()
        self.permission_tree = self._index()
        self.revocation_tree = self._index()

        self._order_uid: dict[int, str] = {}
        self._permission_uid: dict[int, Permission] = {}
        self._revocation_uid: dict[int, Revocation] = {}

        uid = 0
        for oid in sorted(ledger.orders):
            order = ledger.orders[oid]
            self.order_tree.insert(uid, order.rect.rtree_bbox())
            self._order_uid[uid] = oid
            uid += 1

        puid = 0
        for permission in ledger.permissions:
            region = permission.region if permission.region is not None else domain
            self.permission_tree.insert(puid, region.rtree_bbox())
            self._permission_uid[puid] = permission
            puid += 1

        ruid = 0
        for revocation in ledger.revocations:
            self.revocation_tree.insert(ruid, revocation.region.rtree_bbox())
            self._revocation_uid[ruid] = revocation
            ruid += 1

    # -- raw Rtree queries (the inspection entry) --------------------------
    def order_ids_intersecting(self, rect: Rect) -> list[str]:
        uids = self.order_tree.intersection(rect_rtree_query_box(rect))
        return [self._order_uid[int(uid)] for uid in uids]

    def order_ids_at(self, point: Point) -> list[str]:
        uids = self.order_tree.intersection(point_rtree_box(point))
        return [self._order_uid[int(uid)] for uid in uids]

    def permissions_intersecting(self, rect: Rect) -> list[Permission]:
        uids = self.permission_tree.intersection(rect_rtree_query_box(rect))
        return [self._permission_uid[int(uid)] for uid in uids]

    def permissions_at(self, point: Point) -> list[Permission]:
        uids = self.permission_tree.intersection(point_rtree_box(point))
        return [self._permission_uid[int(uid)] for uid in uids]

    def revocations_at(self, point: Point) -> list[Revocation]:
        uids = self.revocation_tree.intersection(point_rtree_box(point))
        return [self._revocation_uid[int(uid)] for uid in uids]

    # -- exact adjudication of Rtree candidates ---------------------------
    def active_edges_at(self, point: Point) -> set[Edge]:
        """Rtree point query then exact half-open legality filter."""
        candidate_permissions = self.permissions_at(point)
        edges: set[Edge] = set()
        for permission in candidate_permissions:
            edge = permission.edge
            # The Rtree boxes are closed and slightly inflated; the exact
            # predicate adjudicates order coverage, permit region and denials.
            if self.ledger.edge_is_active(edge, point):
                edges.add(edge)
        return edges

    def raw_order_candidates_at(self, point: Point) -> list[str]:
        """Unfiltered Rtree hits, useful to demonstrate boundary semantics."""
        return self.order_ids_at(point)

    def stats(self) -> dict[str, int]:
        return {
            "order_entries": len(self._order_uid),
            "permission_entries": len(self._permission_uid),
            "revocation_entries": len(self._revocation_uid),
        }
