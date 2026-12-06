"""Pre-review planning: turn interval requests into verified signed tilings.

Hard rules enforced here:

* Every tile must be a cryptographically valid signed slice for the *current*
  volume version -- a proof from another version is rejected even if its bytes
  happen to be a prefix of the current volume.
* A member's tiles must be a real, exact, non-overlapping, contiguous tiling of
  its ``[start, end)`` interval.  Two overlapping intervals whose union happens
  to be complete can never be spliced into a member checksum.
* For plain requests the cheapest exact tiling is found with a shortest-path
  DP over byte offsets; for every identical slice range the cheapest valid
  offer (lowest signing fee) wins.  Chosen proofs are shared across members.
* A reference member reuses an earlier member's original range and tiling.
"""

from __future__ import annotations

import heapq
from typing import Dict, List, Optional, Sequence, Tuple

from .model import (
    MemberRequest,
    PlannedMember,
    Rejection,
    SignedSlice,
    VolumeVersion,
    crc32_bytes,
)
from .signing import ProofPool, SigningAuthority
from .errors import ProofError, TilingError


def validate_claimed_package(
    start: int,
    end: int,
    proofs: Sequence[SignedSlice],
    volume: VolumeVersion,
    authority: Optional[SigningAuthority] = None,
    expected_crc32: Optional[int] = None,
) -> List[SignedSlice]:
    """Validate a submitted proof package as an exact tiling of ``[start,end)``.

    Returns the tiles in contiguous order.  Raises :class:`TilingError` with a
    machine-readable ``code`` on any rule violation.
    """
    if not proofs:
        raise TilingError("EMPTY_PACKAGE", f"member [{start},{end}) carries no signed slices")

    ordered = sorted(proofs, key=lambda p: (p.start, p.end, p.proof_id))

    for proof in ordered:
        if proof.volume_id != volume.volume_id or proof.version != volume.version:
            raise TilingError(
                "VERSION_MISMATCH",
                f"proof {proof.proof_id} is signed for "
                f"{proof.volume_id}/{proof.version} but the review batch is "
                f"{volume.volume_id}/{volume.version}",
            )
        if authority is not None:
            try:
                authority.verify(proof)
            except ProofError as exc:
                raise TilingError("PROOF_INVALID", str(exc)) from exc
        elif not proof.self_consistent():
            raise TilingError(
                "PROOF_INVALID", f"proof {proof.proof_id} fails payload self-check"
            )
        if proof.start < 0 or proof.end > volume.length:
            raise TilingError(
                "RANGE_OUT_OF_VOLUME",
                f"proof {proof.proof_id} range [{proof.start},{proof.end}) outside "
                f"volume length {volume.length}",
            )

    first = ordered[0]
    if first.start != start:
        if first.start < start:
            raise TilingError(
                "OVERLAPPING_SLICE",
                f"first slice {first.proof_id} starts at {first.start} before member "
                f"start {start}: it covers bytes outside the member (overlap/over-cover); "
                "union completeness cannot splice overlapping checksums",
            )
        raise TilingError(
            "GAP_AT_START",
            f"first slice {first.proof_id} starts at {first.start} after member "
            f"start {start}: gap [{start},{first.start})",
        )

    for prev, cur in zip(ordered, ordered[1:]):
        if prev.end > cur.start:
            raise TilingError(
                "OVERLAPPING_SLICES",
                f"slices {prev.proof_id} [{prev.start},{prev.end}) and {cur.proof_id} "
                f"[{cur.start},{cur.end}) overlap on [{cur.start},{prev.end}); "
                "overlapping intervals cannot have their checksums concatenated",
            )
        if prev.end < cur.start:
            raise TilingError(
                "GAP",
                f"gap [{prev.end},{cur.start}) between {prev.proof_id} and {cur.proof_id}",
            )

    last = ordered[-1]
    if last.end != end:
        if last.end > end:
            raise TilingError(
                "OVERHANG",
                f"last slice {last.proof_id} ends at {last.end} after member end {end}: "
                f"it covers [{end},{last.end}) outside the member",
            )
        raise TilingError(
            "GAP_AT_END",
            f"last slice {last.proof_id} ends at {last.end} before member end {end}",
        )

    body = b"".join(p.payload for p in ordered)
    computed_crc = crc32_bytes(body)
    if expected_crc32 is not None and (expected_crc32 & 0xFFFFFFFF) != computed_crc:
        raise TilingError(
            "CRC_SPLICE_MISMATCH",
            f"declared member CRC32={expected_crc32:08x} does not equal CRC32 of the "
            f"exactly tiled bytes={computed_crc:08x}; a spliced/union checksum is not valid",
        )

    return ordered


class Planner:
    """Builds the emission plan for a review batch."""

    def __init__(self, authority: SigningAuthority, pool: ProofPool):
        self.authority = authority
        self.pool = pool

    def plan(
        self,
        volume: VolumeVersion,
        requests: Sequence[MemberRequest],
    ) -> Tuple[List[PlannedMember], List[Rejection]]:
        planned_by_name: Dict[str, PlannedMember] = {}
        rejected: List[Rejection] = []
        deferred_refs: List[MemberRequest] = []

        for request in requests:
            if request.reference is not None:
                deferred_refs.append(request)
                continue
            member = self._plan_direct(request, volume, rejected)
            if member is not None:
                planned_by_name[request.name] = member

        for request in deferred_refs:
            target = planned_by_name.get(request.reference or "")
            if target is None:
                rejected.append(
                    Rejection(
                        name=request.name,
                        interval=(request.start, request.end),
                        code="REFERENCE_TARGET_MISSING",
                        reason=f"referenced member {request.reference!r} was not accepted",
                        attached_proof_ids=tuple(p.proof_id for p in request.claimed_proofs),
                    )
                )
                continue
            if (request.start, request.end) != target.interval:
                rejected.append(
                    Rejection(
                        name=request.name,
                        interval=(request.start, request.end),
                        code="REFERENCE_RANGE_MISMATCH",
                        reason=(
                            f"reference to {target.name!r} original range "
                            f"{target.interval} does not match requested "
                            f"[{request.start},{request.end})"
                        ),
                    )
                )
                continue
            member = PlannedMember(
                order=-1,
                request=request,
                tiles=list(target.tiles),
                member_length=target.member_length,
                member_crc32=target.member_crc32,
                via_reference=target.name,
                proof_ids=list(target.proof_ids),
                chosen_fees=list(target.chosen_fees),
            )
            planned_by_name[request.name] = member

        ordered = self._order(planned_by_name, requests)
        for index, member in enumerate(ordered):
            member.order = index

        # Preserve input-order rejection reporting but keep stable details.
        return ordered, rejected

    def _plan_direct(
        self,
        request: MemberRequest,
        volume: VolumeVersion,
        rejected: List[Rejection],
    ) -> Optional[PlannedMember]:
        if request.claimed_proofs:
            try:
                tiles = validate_claimed_package(
                    request.start,
                    request.end,
                    request.claimed_proofs,
                    volume,
                    authority=self.authority,
                    expected_crc32=request.claimed_crc32,
                )
            except TilingError as exc:
                rejected.append(
                    Rejection(
                        name=request.name,
                        interval=(request.start, request.end),
                        code=exc.code,
                        reason=str(exc),
                        attached_proof_ids=tuple(p.proof_id for p in request.claimed_proofs),
                    )
                )
                return None
            return self._make_member(request, tiles)

        tiles = self._cheapest_tiling(request, volume)
        if tiles is None:
            rejected.append(
                Rejection(
                    name=request.name,
                    interval=(request.start, request.end),
                    code="NO_EXACT_TILING",
                    reason=(
                        f"no chain of valid current-version signed slices tiles exactly "
                        f"[{request.start},{request.end}); overlapping/coarse proofs cannot "
                        "be spliced"
                    ),
                )
            )
            return None
        return self._make_member(request, tiles)

    def _make_member(self, request: MemberRequest, tiles: List[SignedSlice]) -> PlannedMember:
        body = b"".join(tile.payload for tile in tiles)
        return PlannedMember(
            order=-1,
            request=request,
            tiles=tiles,
            member_length=len(body),
            member_crc32=crc32_bytes(body),
            proof_ids=[tile.proof_id for tile in tiles],
            chosen_fees=[tile.fee for tile in tiles],
        )

    def _cheapest_tiling(
        self, request: MemberRequest, volume: VolumeVersion
    ) -> Optional[List[SignedSlice]]:
        lo, hi = request.start, request.end
        if lo < 0 or hi > volume.length or lo > hi:
            return None

        # Best (cheapest) offer for every exact range present in the pool.
        best_edge: Dict[Tuple[int, int], SignedSlice] = {}
        for proof in self.pool.verified(volume):
            if proof.start < lo or proof.end > hi:
                continue
            key = (proof.start, proof.end)
            current = best_edge.get(key)
            if current is None or (proof.fee, proof.proof_id) < (current.fee, current.proof_id):
                best_edge[key] = proof

        edges_at_start: Dict[int, List[SignedSlice]] = {}
        for (start, _end), proof in best_edge.items():
            edges_at_start.setdefault(start, []).append(proof)

        # DP over integer offsets.  State: (total_fee, tile_count, id_tuple, path).
        best: Dict[int, Tuple[int, int, Tuple[str, ...], List[SignedSlice]]] = {
            lo: (0, 0, (), [])
        }
        for pos in range(lo, hi):
            state = best.get(pos)
            if state is None:
                continue
            base_fee, base_count, base_ids, base_path = state
            for proof in edges_at_start.get(pos, []):
                if proof.end > hi or proof.end <= pos:
                    continue
                candidate = (
                    base_fee + proof.fee,
                    base_count + 1,
                    base_ids + (proof.proof_id,),
                    base_path + [proof],
                )
                old = best.get(proof.end)
                if old is None or (candidate[0], candidate[1], candidate[2]) < (
                    old[0],
                    old[1],
                    old[2],
                ):
                    best[proof.end] = candidate

        target = best.get(hi)
        if target is None:
            return None
        return target[3]

    def _order(
        self,
        planned_by_name: Dict[str, PlannedMember],
        requests: Sequence[MemberRequest],
    ) -> List[PlannedMember]:
        """Topological order honoring reference dependencies, keyed by interval."""
        dependents: Dict[str, List[str]] = {name: [] for name in planned_by_name}
        indegree: Dict[str, int] = {name: 0 for name in planned_by_name}
        for member in planned_by_name.values():
            target = member.via_reference
            if target is not None and target in planned_by_name:
                dependents[target].append(member.name)
                indegree[member.name] += 1

        def heap_key(name: str) -> Tuple[int, int, str]:
            member = planned_by_name[name]
            return (member.request.start, member.request.end, name)

        ready: List[Tuple[Tuple[int, int, str], str]] = [
            (heap_key(name), name) for name, deg in indegree.items() if deg == 0
        ]
        heapq.heapify(ready)
        ordered: List[PlannedMember] = []
        while ready:
            _key, name = heapq.heappop(ready)
            ordered.append(planned_by_name[name])
            for dep in dependents[name]:
                indegree[dep] -= 1
                if indegree[dep] == 0:
                    heapq.heappush(ready, (heap_key(dep), dep))
        if len(ordered) != len(planned_by_name):  # pragma: no cover - guarded by validation
            raise RuntimeError("reference dependency cycle in member ordering")
        return ordered
