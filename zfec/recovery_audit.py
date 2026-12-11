"""Deterministic audit of zfec backup-recovery evidence.

The audit keeps the three pieces of evidence separate:

* real zfec share numbers and the disk on which each share was found;
* the few signed bytes that survived in the originals;
* one incident hypothesis for a whole batch of related volumes.

A share is usable only while it is readable, its source is still trusted, and
the batch hypothesis does not mark that share number as damaged.  Duplicate
share numbers are folded to one copy.  A segment with fewer than ``k`` distinct
usable share numbers is *pending*: it is neither recovered by borrowing a
suspect disk nor allowed to invalidate another segment in the same batch.

The module also plans first-byte checks.  A check reveals the first original
byte of one segment at unit cost, and the planner returns a minimax decision
tree.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

import zfec
from zfec import easyfec


class AuditError(Exception):
    """Raised when evidence cannot be represented or a batch has no hypothesis."""


@dataclass(frozen=True)
class Share:
    """One readable copy of a zfec share."""

    segment: str
    sharenum: int
    disk: str
    data: bytes
    readable: bool = True
    trusted_source: bool = True


@dataclass(frozen=True)
class Segment:
    """A two-or-more byte original split with zfec parameters k and m."""

    name: str
    k: int
    m: int
    length: int
    alias_of: Optional[str] = None


@dataclass(frozen=True)
class SignedByte:
    """A surviving signed byte of an original segment."""

    segment: str
    index: int
    value: int
    label: str = ""


@dataclass(frozen=True)
class Hypothesis:
    """One incident hypothesis for a whole batch.

    ``bad`` maps a segment name to the set of share numbers that the incident
    says are damaged for that segment.
    """

    id: str
    bad: Mapping[str, FrozenSet[int]]
    description: str = ""

    def bad_for(self, segment: str) -> FrozenSet[int]:
        return frozenset(self.bad.get(segment, ()))


@dataclass
class SegmentResult:
    segment: str
    status: str
    original: Optional[bytes]
    used_sharenums: Tuple[int, ...]
    verified_sharenums: Tuple[int, ...]
    bad_sharenums: Tuple[int, ...]
    inconsistent_sharenums: Tuple[int, ...]
    trusted_sharenums: Tuple[int, ...]
    available_sharenums: Tuple[int, ...]
    readable_sharenums: Tuple[int, ...] = ()
    duplicate_sharenums: Tuple[int, ...] = ()
    untrusted_sharenums: Tuple[int, ...] = ()
    unreadable_sharenums: Tuple[int, ...] = ()
    reason: Optional[str] = None

    def to_json(self) -> dict:
        out = {
            "segment": self.segment,
            "status": self.status,
            "original": None if self.original is None else self.original.hex(),
            "used_sharenums": list(self.used_sharenums),
            "verified_sharenums": list(self.verified_sharenums),
            "bad_sharenums": list(self.bad_sharenums),
            "trusted_sharenums": list(self.trusted_sharenums),
            "available_sharenums": list(self.available_sharenums),
            "readable_sharenums": list(self.readable_sharenums),
            "duplicate_sharenums": list(self.duplicate_sharenums),
            "untrusted_sharenums": list(self.untrusted_sharenums),
            "unreadable_sharenums": list(self.unreadable_sharenums),
        }
        if self.inconsistent_sharenums:
            out["inconsistent_sharenums"] = list(self.inconsistent_sharenums)
        if self.reason:
            out["reason"] = self.reason
        return out


@dataclass
class Batch:
    name: str
    segments: List[Segment]
    shares: List[Share]
    unrelated_volumes: List[str] = field(default_factory=list)

    def shares_for(self, segment: str) -> List[Share]:
        return [s for s in self.shares if s.segment == segment]

    def segment(self, name: str) -> Segment:
        for seg in self.segments:
            if seg.name == name:
                return seg
        raise KeyError(name)


def _canonical_records(batch: Batch, segment: str) -> Tuple[Dict[int, Share], Dict[int, Tuple[bytes, ...]]]:
    """Fold readable copies by share number.

    Returns one canonical copy per share number plus, for numbers that have
    more than one distinct byte string, the conflicting values.
    """

    by_num: Dict[int, List[Share]] = {}
    for share in batch.shares_for(segment):
        if not share.readable or not share.trusted_source:
            continue
        by_num.setdefault(share.sharenum, []).append(share)

    canonical: Dict[int, Share] = {}
    conflicts: Dict[int, Tuple[bytes, ...]] = {}
    for sharenum, copies in by_num.items():
        copies = sorted(copies, key=lambda s: (s.disk, s.data))
        canonical[sharenum] = copies[0]
        values = tuple(sorted({c.data for c in copies}))
        if len(values) > 1:
            conflicts[sharenum] = values
    return canonical, conflicts


def _decode(seg: Segment, records: Sequence[Share]) -> bytes:
    """Decode a complete candidate using the actual share numbers."""

    blocks = [r.data for r in records]
    if not blocks:
        raise AuditError("cannot decode %s without shares" % (seg.name,))
    if len({len(b) for b in blocks}) != 1:
        raise AuditError("share lengths differ for %s" % (seg.name,))
    padlen = seg.k * len(blocks[0]) - seg.length
    if padlen < 0:
        raise AuditError("share length is too small for %s" % (seg.name,))
    decoder = easyfec.Decoder(seg.k, seg.m)
    original = decoder.decode(blocks, [r.sharenum for r in records], padlen)
    if len(original) != seg.length:
        raise AuditError("decoded length mismatch for %s" % (seg.name,))
    return original


def _expected_shares(seg: Segment, original: bytes) -> List[bytes]:
    return easyfec.Encoder(seg.k, seg.m).encode(original)


def _inventory(batch: Batch, segment: str) -> dict:
    """Share-number inventory before any hypothesis is applied."""

    shares = batch.shares_for(segment)
    readable = [s for s in shares if s.readable]
    readable_nums = tuple(sorted({s.sharenum for s in readable}))
    unreadable_nums = tuple(
        sorted({s.sharenum for s in shares if not s.readable} - set(readable_nums))
    )
    duplicate_nums = tuple(
        sorted(
            num
            for num in readable_nums
            if sum(1 for s in readable if s.sharenum == num) > 1
        )
    )
    trusted_nums = tuple(
        sorted({s.sharenum for s in readable if s.trusted_source})
    )
    untrusted_only = tuple(sorted(set(readable_nums) - set(trusted_nums)))
    return {
        "readable": readable_nums,
        "unreadable": unreadable_nums,
        "duplicates": duplicate_nums,
        "untrusted": untrusted_only,
    }


def evaluate_segment(
    batch: Batch,
    seg: Segment,
    hypothesis: Hypothesis,
    signed: Sequence[SignedByte] = (),
) -> SegmentResult:
    """Evaluate one segment under one hypothesis."""

    bad = hypothesis.bad_for(seg.name)
    inv = _inventory(batch, seg.name)
    canonical, conflicts = _canonical_records(batch, seg.name)
    available = tuple(sorted(canonical))
    trusted = {num: rec for num, rec in canonical.items() if num not in bad}
    trusted_nums = tuple(sorted(trusted))
    bad_present = tuple(sorted(set(available) & set(bad)))

    common = dict(
        segment=seg.name,
        bad_sharenums=bad_present,
        trusted_sharenums=trusted_nums,
        available_sharenums=available,
        readable_sharenums=inv["readable"],
        duplicate_sharenums=inv["duplicates"],
        untrusted_sharenums=inv["untrusted"],
        unreadable_sharenums=inv["unreadable"],
    )

    conflicting_trusted = tuple(sorted(num for num in conflicts if num not in bad))
    if conflicting_trusted:
        return SegmentResult(
            status="invalid",
            original=None,
            used_sharenums=(),
            verified_sharenums=(),
            inconsistent_sharenums=conflicting_trusted,
            reason="conflicting_duplicate_share:%s" % (",".join(map(str, conflicting_trusted)),),
            **common
        )

    if len(trusted) < seg.k:
        return SegmentResult(
            status="pending",
            original=None,
            used_sharenums=(),
            verified_sharenums=(),
            inconsistent_sharenums=(),
            reason="insufficient_distinct_trusted_shares:%d<%d" % (len(trusted), seg.k),
            **common
        )

    used_nums = trusted_nums[: seg.k]
    used_records = [trusted[num] for num in used_nums]
    try:
        original = _decode(seg, used_records)
    except (AuditError, zfec.Error) as exc:
        return SegmentResult(
            status="invalid",
            original=None,
            used_sharenums=used_nums,
            verified_sharenums=(),
            inconsistent_sharenums=(),
            reason="decode_failed:%s" % (exc,),
            **common
        )

    expected = _expected_shares(seg, original)
    inconsistent = tuple(
        num for num, rec in trusted.items() if expected[num] != rec.data
    )
    if inconsistent:
        return SegmentResult(
            status="invalid",
            original=None,
            used_sharenums=used_nums,
            verified_sharenums=tuple(sorted(set(trusted_nums) - set(inconsistent))),
            inconsistent_sharenums=inconsistent,
            reason="trusted_share_disagrees_with_recovery",
            **common
        )

    for sign in signed:
        if sign.segment != seg.name:
            continue
        if sign.index >= len(original) or original[sign.index] != sign.value:
            return SegmentResult(
                status="invalid",
                original=None,
                used_sharenums=used_nums,
                verified_sharenums=trusted_nums,
                inconsistent_sharenums=(),
                reason="signed_byte_mismatch:%s@%d" % (sign.label or "signed", sign.index),
                **common
            )

    return SegmentResult(
        status="recovered",
        original=original,
        used_sharenums=used_nums,
        verified_sharenums=trusted_nums,
        inconsistent_sharenums=(),
        **common
    )


def evaluate_hypothesis(
    batch: Batch,
    hypothesis: Hypothesis,
    signed: Sequence[SignedByte] = (),
) -> dict:
    """Evaluate every canonical segment under one batch-wide hypothesis."""

    results = {}
    invalid = []
    for seg in batch.segments:
        result = evaluate_segment(batch, seg, hypothesis, signed)
        results[seg.name] = result
        if result.status == "invalid":
            invalid.append({"segment": seg.name, "reason": result.reason})
    return {
        "id": hypothesis.id,
        "description": hypothesis.description,
        "valid": not invalid,
        "invalid": invalid,
        "segments": results,
    }


def segment_suspects(
    batch: Batch,
    hypotheses: Sequence[Hypothesis],
    segment: str,
    signed: Sequence[SignedByte] = (),
) -> List[str]:
    """Hypotheses that remain possible when only one segment is considered."""

    seg = batch.segment(segment)
    return [
        hyp.id
        for hyp in hypotheses
        if evaluate_segment(batch, seg, hyp, signed).status != "invalid"
    ]


def evaluate_batch(
    batch: Batch,
    hypotheses: Sequence[Hypothesis],
    signed: Sequence[SignedByte] = (),
    truth: Optional[Mapping[str, bytes]] = None,
) -> dict:
    """Evaluate all hypotheses and return one coherent batch selection."""

    evaluations = [evaluate_hypothesis(batch, hyp, signed) for hyp in hypotheses]
    valid_ids = [ev["id"] for ev in evaluations if ev["valid"]]
    if not valid_ids:
        raise AuditError("no incident hypothesis is consistent with the batch evidence")

    by_id = {ev["id"]: ev for ev in evaluations}
    consensus = _consensus(batch, valid_ids, by_id, signed, truth)

    return {
        "batch": batch.name,
        "segments": [
            {"name": seg.name, "k": seg.k, "m": seg.m, "length": seg.length}
            for seg in batch.segments
        ],
        "signed_bytes": [
            {
                "segment": sign.segment,
                "index": sign.index,
                "value": "0x%02x" % (sign.value,),
                "label": sign.label,
            }
            for sign in signed
        ],
        "hypotheses": [_evaluation_json(ev) for ev in evaluations],
        "valid_hypotheses": valid_ids,
        "selection": {
            "unique": len(valid_ids) == 1,
            "hypothesis": valid_ids[0] if len(valid_ids) == 1 else None,
            "candidates": valid_ids,
        },
        "consensus": consensus,
        "unrelated_volumes_skipped": list(batch.unrelated_volumes),
    }


def _evaluation_json(ev: dict) -> dict:
    return {
        "id": ev["id"],
        "description": ev["description"],
        "valid": ev["valid"],
        "invalid": ev["invalid"],
        "segments": {name: result.to_json() for name, result in ev["segments"].items()},
    }


def _consensus(
    batch: Batch,
    valid_ids: Sequence[str],
    by_id: Mapping[str, dict],
    signed: Sequence[SignedByte],
    truth: Optional[Mapping[str, bytes]],
) -> dict:
    signed_index = {(s.segment, s.index) for s in signed}
    confirmed = []
    variable = []
    pending = []

    for seg in batch.segments:
        results = [by_id[hid]["segments"][seg.name] for hid in valid_ids]
        recovered = [r for r in results if r.status == "recovered"]
        if len(recovered) != len(results):
            candidates = []
            for r in recovered:
                if r.original is not None:
                    candidates.append(r.original.hex())
            pending.append(
                {
                    "segment": seg.name,
                    "reason": "not_recovered_under_every_valid_hypothesis",
                    "recovered_candidates": sorted(set(candidates)),
                }
            )
            continue

        for index in range(seg.length):
            values = sorted({r.original[index] for r in recovered})
            if len(values) == 1:
                value = values[0]
                evidence = []
                if (seg.name, index) in signed_index:
                    evidence.append("signed")
                if len(valid_ids) > 1:
                    evidence.append("consensus_across_hypotheses")
                if not evidence:
                    evidence.append("single_selected_hypothesis")
                confirmed.append(
                    {
                        "segment": seg.name,
                        "index": index,
                        "value": "0x%02x" % (value,),
                        "byte": value,
                        "evidence": evidence,
                    }
                )
            else:
                entry = {
                    "segment": seg.name,
                    "index": index,
                    "candidates": ["0x%02x" % (v,) for v in values],
                    "candidate_bytes": values,
                }
                if truth is not None and seg.name in truth:
                    true_value = truth[seg.name][index]
                    entry["true_value"] = "0x%02x" % (true_value,)
                    entry["true_candidate_present"] = true_value in values
                variable.append(entry)

    return {
        "confirmed_region": confirmed,
        "variable_positions": variable,
        "pending_segments": pending,
    }


def complete_candidates(
    batch: Batch,
    segment: str,
    pairs: Sequence[Sequence[int]] = ((0, 1), (1, 2)),
) -> List[dict]:
    """Reopen every requested share-number pair with its real share numbers."""

    seg = batch.segment(segment)
    canonical, conflicts = _canonical_records(batch, seg.name)
    if conflicts:
        raise AuditError("cannot enumerate candidates with duplicate conflicts")
    out = []
    for pair in pairs:
        nums = tuple(sorted(set(pair)))
        if len(set(nums)) != len(nums) or len(nums) != seg.k:
            continue
        if any(num not in canonical for num in nums):
            continue
        records = [canonical[num] for num in nums]
        original = _decode(seg, records)
        out.append(
            {
                "segment": segment,
                "sharenums": list(nums),
                "disks": [r.disk for r in records],
                "original": original.hex(),
                "first_byte": "0x%02x" % (original[0],),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Check planning


INF = 10**6


def first_byte_predictions(
    batch: Batch,
    hypotheses: Sequence[Hypothesis],
    signed: Sequence[SignedByte] = (),
) -> Dict[str, Dict[str, Optional[int]]]:
    """Predicted first original byte of every segment under each hypothesis."""

    predictions: Dict[str, Dict[str, Optional[int]]] = {}
    for hyp in hypotheses:
        row: Dict[str, Optional[int]] = {}
        for seg in batch.segments:
            result = evaluate_segment(batch, seg, hyp, signed)
            row[seg.name] = (
                result.original[0]
                if result.status == "recovered" and result.original
                else None
            )
        predictions[hyp.id] = row
    return predictions


def plan_checks(
    batch: Batch,
    predictions: Mapping[str, Mapping[str, Optional[int]]],
    hypothesis_ids: Iterable[str],
    allowed_segments: Optional[Iterable[str]] = None,
) -> dict:
    """Minimax first-byte check tree.

    A check reveals one segment's first original byte.  The goal is to know the
    first byte of every segment; once the remaining hypotheses agree on a byte
    it is known without another check.
    """

    hypothesis_ids = tuple(sorted(hypothesis_ids))
    allowed = (
        tuple(seg.name for seg in batch.segments)
        if allowed_segments is None
        else tuple(allowed_segments)
    )
    memo: Dict[FrozenSet[str], dict] = {}

    def unanimous(state: FrozenSet[str]) -> bool:
        for seg in batch.segments:
            values = {predictions[hid][seg.name] for hid in state}
            if len(values) != 1 or None in values:
                return False
        return True

    def solve(state: FrozenSet[str]) -> dict:
        if state in memo:
            return memo[state]
        if unanimous(state):
            leaf = {
                "check": None,
                "worst_case_checks": 0,
                "hypotheses": sorted(state),
                "predicted_first_bytes": {
                    seg.name: "0x%02x" % (predictions[next(iter(state))][seg.name],)
                    for seg in batch.segments
                },
            }
            memo[state] = leaf
            return leaf

        best = None
        for seg in batch.segments:
            if seg.name not in allowed:
                continue
            values = {predictions[hid][seg.name] for hid in state}
            if len(values) == 1:
                continue
            if None in values:
                continue
            outcomes: Dict[int, List[str]] = {}
            for hid in state:
                outcomes.setdefault(predictions[hid][seg.name], []).append(hid)
            branches = []
            worst = 0
            feasible = True
            for value in sorted(outcomes):
                child_ids = frozenset(outcomes[value])
                child = solve(child_ids)
                if child["worst_case_checks"] >= INF:
                    feasible = False
                    break
                worst = max(worst, child["worst_case_checks"])
                branches.append(
                    {
                        "value": "0x%02x" % (value,),
                        "byte": value,
                        "hypotheses": sorted(child_ids),
                        "next": child,
                    }
                )
            if not feasible:
                continue
            node = {
                "check": {"segment": seg.name, "index": 0},
                "cost": 1,
                "worst_case_checks": 1 + worst,
                "hypotheses": sorted(state),
                "branches": branches,
            }
            key = (node["worst_case_checks"], [s.name for s in batch.segments].index(seg.name))
            if best is None or key < best[0]:
                best = (key, node)

        if best is None:
            node = {
                "check": None,
                "worst_case_checks": INF,
                "hypotheses": sorted(state),
                "unresolved": True,
                "reason": "no_allowed_check_can_distinguish_or_confirm_the_remaining_bytes",
            }
        else:
            node = best[1]
        memo[state] = node
        return node

    return solve(frozenset(hypothesis_ids))


def apply_observation(
    predictions: Mapping[str, Mapping[str, Optional[int]]],
    hypothesis_ids: Iterable[str],
    segment: str,
    value: int,
) -> List[str]:
    return sorted(
        hid for hid in hypothesis_ids if predictions[hid][segment] == value
    )


def plan_branch(plan: dict, value: int) -> Optional[dict]:
    for branch in plan.get("branches", ()):
        if branch["byte"] == value:
            return branch["next"]
    return None
