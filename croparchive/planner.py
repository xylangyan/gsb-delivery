"""Minimum-number-of-physical-JPEG sharing planner.

A physical archive file is uniquely identified by
``(source photo, crop rectangle in stored pixels, EXIF orientation)``; the
displayed numbered-corner sequence is derived from that tuple.  A layout is
satisfied by any feasible signature in its candidate set.  The planner chooses
the smallest set of signatures that covers every layout, reusing verified
historical volumes at zero quota cost, and reports the permission clashes that
make the minimum count exceed the issue quota.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .geometry import (
    Rect,
    corner_labels_from_coordinates,
    displayed_corner_sequence,
    sequence_chirality,
)
from .manifest import AuditManifest, Candidate, Layout


@dataclass(frozen=True)
class ArtifactSig:
    sig_id: str
    source_id: str
    rect: Rect
    orientation: int
    corner_sequence: Tuple[object, ...]
    cost: int  # 0 for a verified historical reuse, 1 for a new JPEG
    historical_id: Optional[str] = None
    historical_path: Optional[str] = None
    sha256: Optional[str] = None

    def key_tuple(self) -> Tuple[str, int, int, int, int, int]:
        return (self.source_id, self.rect.x, self.rect.y,
                self.rect.w, self.rect.h, self.orientation)


@dataclass
class LayoutOption:
    layout_id: str
    sig: ArtifactSig


@dataclass
class Conflict:
    kind: str  # "infeasible_layout" | "quota_exceeded" | "share_clash"
    message: str
    layout_ids: List[str] = field(default_factory=list)
    details: Dict[str, object] = field(default_factory=dict)


@dataclass
class Assignment:
    layout_id: str
    sig_id: str
    source_id: str
    rect: List[int]
    orientation: int
    corner_sequence: List[object]
    reused_historical: Optional[str]
    emits_new_file: bool


@dataclass
class Plan:
    assignments: List[Assignment]
    signatures: Dict[str, ArtifactSig]
    chosen_sig_ids: List[str]
    new_sig_ids: List[str]
    historical_sig_ids: List[str]
    min_new_count: int
    quota: Optional[int]
    quota_ok: bool
    conflicts: List[Conflict]
    sharing_groups: Dict[str, List[str]]

    def to_dict(self) -> Dict[str, object]:
        return {
            "min_new_jpegs": self.min_new_count,
            "quota": self.quota,
            "quota_ok": self.quota_ok,
            "new_file_count": len(self.new_sig_ids),
            "historical_reuse_count": len(self.historical_sig_ids),
            "chosen_signatures": [
                {
                    "sig_id": sid,
                    "source_id": self.signatures[sid].source_id,
                    "rect": self.signatures[sid].rect.as_list(),
                    "orientation": self.signatures[sid].orientation,
                    "corner_sequence": list(self.signatures[sid].corner_sequence),
                    "cost": self.signatures[sid].cost,
                    "historical_id": self.signatures[sid].historical_id,
                    "historical_path": self.signatures[sid].historical_path,
                    "sha256": self.signatures[sid].sha256,
                }
                for sid in self.chosen_sig_ids
            ],
            "assignments": [a.__dict__ for a in self.assignments],
            "sharing_groups": self.sharing_groups,
            "conflicts": [c.__dict__ for c in self.conflicts],
        }


def _label_map_for_candidate(cand: Candidate, rect: Rect) -> Dict[str, object]:
    if cand.corner_roles:
        return dict(cand.corner_roles)
    if cand.corner_coords:
        return corner_labels_from_coordinates(cand.corner_coords, rect)
    return {}


def candidate_orientations(cand: Candidate,
                           label_map: Dict[str, object]) -> List[int]:
    """Orientations of this candidate that satisfy every corner constraint."""
    if not cand.required_sequences and not cand.chirality:
        return list(cand.allowed_orientations)
    accepted: List[int] = []
    required = {tuple(seq) for seq in cand.required_sequences}
    stored_cw = displayed_corner_sequence(label_map, 1) if label_map else ()
    for o in cand.allowed_orientations:
        seq = displayed_corner_sequence(label_map, o) if label_map else ()
        if cand.required_sequences and seq not in required:
            continue
        if cand.chirality:
            want = cand.chirality.lower()
            got = sequence_chirality(seq, stored_cw if stored_cw else None)
            if got != want:
                continue
        accepted.append(o)
    return accepted


def enumerate_layout_options(manifest: AuditManifest,
                             historical_sigs: Optional[Dict[Tuple, ArtifactSig]] = None
                             ) -> Tuple[Dict[str, List[LayoutOption]], Dict[str, ArtifactSig], List[Conflict]]:
    """Build every feasible signature per layout.

    ``historical_sigs`` maps ``(source, x,y,w,h,orientation)`` to a verified
    historical artifact signature (cost 0); matching producible tuples merge
    with the historical one so reuse is preferred.
    """
    historical_sigs = historical_sigs or {}
    options: Dict[str, List[LayoutOption]] = {}
    sig_pool: Dict[str, ArtifactSig] = {}
    conflicts: List[Conflict] = []

    for layout in manifest.layouts:
        layout_opts: List[LayoutOption] = []
        seen_sig_ids: Set[str] = set()
        for cand in layout.candidates:
            label_map = _label_map_for_candidate(cand, cand.rect)
            for o in candidate_orientations(cand, label_map):
                seq = displayed_corner_sequence(label_map, o) if label_map else ()
                key_tuple = (cand.source_id, cand.rect.x, cand.rect.y,
                             cand.rect.w, cand.rect.h, o)
                sig_id = "|".join([
                    cand.source_id,
                    f"{cand.rect.x},{cand.rect.y},{cand.rect.w},{cand.rect.h}",
                    f"o{o}",
                ])
                hist = historical_sigs.get(key_tuple)
                if hist is not None:
                    sig = replace(hist, corner_sequence=seq)
                    sig_pool[sig.sig_id] = sig
                    sig_id = sig.sig_id
                else:
                    if sig_id not in sig_pool:
                        sig_pool[sig_id] = ArtifactSig(
                            sig_id=sig_id, source_id=cand.source_id, rect=cand.rect,
                            orientation=o, corner_sequence=seq, cost=1)
                    sig = sig_pool[sig_id]
                if sig_id not in seen_sig_ids:
                    seen_sig_ids.add(sig_id)
                    layout_opts.append(LayoutOption(layout_id=layout.id, sig=sig))
        options[layout.id] = layout_opts
        if not layout_opts:
            conflicts.append(Conflict(
                kind="infeasible_layout",
                message=(f"版面 {layout.id} 没有任何候选同时满足源照、裁片区、"
                         f"允许 EXIF 方向与编号角序/手性约束"),
                layout_ids=[layout.id],
                details={"book": layout.book, "page": layout.page}))
    return options, sig_pool, conflicts


def build_historical_sigs(manifest: AuditManifest,
                          verified_paths: Optional[Set[str]] = None
                          ) -> Dict[Tuple, ArtifactSig]:
    """Index historical catalog artifacts by their physical signature tuple."""
    out: Dict[Tuple, ArtifactSig] = {}
    verified_paths = verified_paths or set()
    for art in manifest.historical:
        if art.rect is None or art.orientation is None or art.source_id is None:
            continue
        if verified_paths and art.path not in verified_paths:
            continue
        sig_id = f"hist-{art.id}"
        # Corner sequence unknown from catalog alone; leave empty and let the
        # option enumeration attach the sequence from the matching candidate.
        sig = ArtifactSig(
            sig_id=sig_id, source_id=art.source_id, rect=art.rect,
            orientation=art.orientation, corner_sequence=(), cost=0,
            historical_id=art.id, historical_path=art.path, sha256=art.sha256)
        out[sig.key_tuple()] = sig
    return out


def _solve_cover(layout_ids: List[str],
                 options: Dict[str, List[LayoutOption]]) -> Optional[Tuple[List[str], Set[str]]]:
    """Exact minimum distinct-signature cover via MRV DFS + branch and bound.

    Returns ``(assignment_sig_id_per_layout, chosen_sig_ids)`` for the optimal
    (minimum new-file cost first, then minimum total files) solution, or None
    if some layout has no option.
    """
    if any(not options.get(lid) for lid in layout_ids):
        return None

    # Order layouts by fewest options (MRV) for pruning.
    ordered = sorted(layout_ids, key=lambda lid: (len(options[lid]), lid))
    opt_map = {lid: [o.sig.sig_id for o in options[lid]] for lid in layout_ids}
    # Build cost map from any option's sig object.
    cost_of: Dict[str, int] = {}
    sig_obj: Dict[str, ArtifactSig] = {}
    for lid in layout_ids:
        for opt in options[lid]:
            cost_of[opt.sig.sig_id] = opt.sig.cost
            sig_obj[opt.sig.sig_id] = opt.sig

    best: Optional[Tuple[int, Tuple[str, ...], frozenset]] = None
    # incumbent: greedy solution for an upper bound
    greedy_assign: Dict[str, str] = {}
    chosen: Set[str] = set()
    for lid in ordered:
        # pick the option whose sig is already chosen if possible, else cheapest
        choice = None
        for sid in opt_map[lid]:
            if sid in chosen:
                choice = sid
                break
        if choice is None:
            choice = min(opt_map[lid], key=lambda s: (cost_of[s], s))
        greedy_assign[lid] = choice
        chosen.add(choice)
    greedy_new = sum(cost_of[s] for s in chosen if cost_of[s] == 1)
    best = (greedy_new, tuple(greedy_assign[lid] for lid in layout_ids), frozenset(chosen))

    assignment: Dict[str, str] = {}
    chosen_set: Set[str] = set()

    def dfs(index: int, new_cost: int, total_cost: int) -> None:
        nonlocal best
        if new_cost > best[0]:
            return
        if index == len(ordered):
            if new_cost < best[0] or (new_cost == best[0] and total_cost < len(best[2])):
                best = (new_cost, tuple(assignment[lid] for lid in layout_ids),
                        frozenset(chosen_set))
            return
        lid = ordered[index]
        # Lower bound: layouts remaining each need a signature; extra new cost
        # is at least 0; prune if even assigning all remaining for free cannot
        # beat incumbent on total file count tie-break is handled loosely.
        for sid in opt_map[lid]:
            was_chosen = sid in chosen_set
            added_new = 0 if was_chosen else cost_of[sid]
            assignment[lid] = sid
            if not was_chosen:
                chosen_set.add(sid)
            dfs(index + 1, new_cost + added_new,
                total_cost + (0 if was_chosen else 1))
            if not was_chosen:
                chosen_set.discard(sid)
            del assignment[lid]

    dfs(0, 0, 0)
    assert best is not None
    _, assign_tuple, chosen_fs = best
    assignment_by_layout = {lid: sid for lid, sid in zip(layout_ids, assign_tuple)}
    return [assignment_by_layout[lid] for lid in layout_ids], set(chosen_fs)


def plan(manifest: AuditManifest,
         historical_sigs: Optional[Dict[Tuple, ArtifactSig]] = None) -> Plan:
    options, sig_pool, conflicts = enumerate_layout_options(manifest, historical_sigs)
    layout_ids = [l.id for l in manifest.layouts]

    solved = _solve_cover(layout_ids, options)
    assignments: List[Assignment] = []
    chosen_ids: List[str] = []
    new_ids: List[str] = []
    hist_ids: List[str] = []
    sharing: Dict[str, List[str]] = {lid: [] for lid in layout_ids}

    if solved is not None:
        assign_sids, chosen_set = solved
        for lid, sid in zip(layout_ids, assign_sids):
            sig = sig_pool.get(sid) or _sig_from_options(options, lid, sid)
            if sig is None:  # pragma: no cover
                raise RuntimeError(f"missing signature {sid}")
            if sid not in chosen_ids:
                chosen_ids.append(sid)
            sharing[sid] = sharing.get(sid, [])
            sharing[sid].append(lid)
            is_hist = sig.cost == 0
            if is_hist:
                if sid not in hist_ids:
                    hist_ids.append(sid)
            else:
                if sid not in new_ids:
                    new_ids.append(sid)
            assignments.append(Assignment(
                layout_id=lid, sig_id=sid, source_id=sig.source_id,
                rect=sig.rect.as_list(), orientation=sig.orientation,
                corner_sequence=list(sig.corner_sequence),
                reused_historical=sig.historical_id,
                emits_new_file=not is_hist))
        sharing_groups = {sid: lids for sid, lids in sharing.items() if sid in chosen_ids}
    else:
        sharing_groups = {}

    min_new = len(new_ids)
    quota = manifest.quota
    quota_ok = quota is None or min_new <= quota
    if not quota_ok:
        clashes = _compute_share_clashes(layout_ids, options, assign_sids if solved else [])
        conflicts.append(Conflict(
            kind="quota_exceeded",
            message=(f"本期额度 {quota} 个新 JPEG，但满足全部版面最少需要 {min_new} 个；"
                     "以下版面的许可（源照/裁区/方向/镜像角序）无法共用同一物理档"),
            layout_ids=[lid for pair in clashes for lid in pair][:20],
            details={"quota": quota, "minimum_new": min_new,
                     "shortfall": min_new - (quota or 0),
                     "non_shareable_pairs": clashes}))
    # Explicit share-clash findings for pairs that cannot share any signature.
    for lid_a in layout_ids:
        for lid_b in layout_ids:
            if lid_a >= lid_b:
                continue
            fa = {o.sig.sig_id for o in options.get(lid_a, [])}
            fb = {o.sig.sig_id for o in options.get(lid_b, [])}
            if fa and fb and not (fa & fb):
                conflicts.append(Conflict(
                    kind="share_clash",
                    message=f"版面 {lid_a} 与 {lid_b} 的允许裁片/方向/角序集合不相交，必须各用独立物理档",
                    layout_ids=[lid_a, lid_b],
                    details={"options_a": sorted(fa), "options_b": sorted(fb)}))

    return Plan(
        assignments=assignments,
        signatures=sig_pool,
        chosen_sig_ids=chosen_ids,
        new_sig_ids=new_ids,
        historical_sig_ids=hist_ids,
        min_new_count=min_new,
        quota=quota,
        quota_ok=quota_ok,
        conflicts=conflicts,
        sharing_groups=sharing_groups,
    )


def _sig_from_options(options: Dict[str, List[LayoutOption]], layout_id: str,
                      sig_id: str) -> Optional[ArtifactSig]:
    for opt in options.get(layout_id, []):
        if opt.sig.sig_id == sig_id:
            return opt.sig
    return None


def _compute_share_clashes(layout_ids: List[str],
                           options: Dict[str, List[LayoutOption]],
                           assigned_sids: List[str]) -> List[List[str]]:
    pairs: List[List[str]] = []
    for i, la in enumerate(layout_ids):
        for lb in layout_ids[i + 1:]:
            fa = {o.sig.key_tuple() for o in options.get(la, [])}
            fb = {o.sig.key_tuple() for o in options.get(lb, [])}
            if not (fa & fb):
                pairs.append([la, lb])
    return pairs
