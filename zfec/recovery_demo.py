"""Worked recovery-audit scenarios for the GSB1109-PERSONAL-62523 brief.

Batch one
    Two two-byte volumes AB and CD, each encoded with k=2, m=3.  Disks X, Y
    and Z hold share numbers 0, 1 and 2.  Both of Z's share-2 bytes were
    changed by one byte.  Only the first byte A of AB is signed in the core
    case; the control also signs the tail byte D of CD.

Batch two
    Three independent two-byte volumes AB, CD and EF.  For each volume share
    numbers 0 and 1 are on normal disks X_i and Y_i, while share number 2 is
    on Z_i and its check byte was changed.  The four mutually exclusive
    incident sheets are (Z0,Z1,Z2), (Z0,X1,Z2), (X0,Z1,Z2) and (X0,Z1,X2).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Dict, List, Mapping, Optional, Sequence

import zfec
from zfec import recovery_audit as audit


# ---------------------------------------------------------------------------
# zfec helpers


def _encode_share_bytes(original: bytes, k: int, m: int) -> List[bytes]:
    encoder = zfec.Encoder(k, m)
    chunksize = (len(original) + k - 1) // k
    padded = original + b"\x00" * (k * chunksize - len(original))
    chunks = [padded[i * chunksize : (i + 1) * chunksize] for i in range(k)]
    return encoder.encode(chunks)


def _altered(share: bytes, delta: int = 1) -> bytes:
    if not share:
        raise ValueError("empty share")
    return bytes([(share[0] + delta) & 0xFF]) + share[1:]


def _segment(name: str, k: int, m: int, length: int, alias_of: Optional[str] = None) -> audit.Segment:
    return audit.Segment(name=name, k=k, m=m, length=length, alias_of=alias_of)


def _share(batch: audit.Batch, segment: str, sharenum: int) -> audit.Share:
    for share in batch.shares_for(segment):
        if share.sharenum == sharenum and share.readable and share.trusted_source:
            return share
    raise KeyError((segment, sharenum))


# ---------------------------------------------------------------------------
# Batch one


def build_batch_one(
    include_tail_signature: bool = True,
    include_short_segment: bool = True,
) -> dict:
    """Build the two-volume batch with both Z share-2 bytes altered."""

    segments = [_segment("AB", 2, 3, 2), _segment("CD", 2, 3, 2)]
    shares: List[audit.Share] = []

    for segname, original in (("AB", b"AB"), ("CD", b"CD")):
        sh = _encode_share_bytes(original, 2, 3)
        shares.extend(
            [
                audit.Share(segname, 0, "X", sh[0]),
                audit.Share(segname, 1, "Y", sh[1]),
                audit.Share(segname, 2, "Z", _altered(sh[2])),
            ]
        )

    if include_short_segment:
        # A third volume claims to be a copy of the first.  It only has share
        # number 0, and only as two copies of the same number, so it has one
        # distinct share number and cannot meet k=2.  It stays pending and
        # must not override the already recovered AB.
        segments.append(_segment("AB-short", 2, 3, 2, alias_of="AB"))
        shares.extend(
            [
                audit.Share("AB-short", 0, "X", b"A"),
                audit.Share("AB-short", 0, "W", b"A"),
            ]
        )

    hypotheses = [
        audit.Hypothesis(
            id="X",
            bad={"AB": frozenset({0}), "CD": frozenset({0})},
            description="share number 0 / disk X is the damaged source",
        ),
        audit.Hypothesis(
            id="Y",
            bad={"AB": frozenset({1}), "CD": frozenset({1})},
            description="share number 1 / disk Y is the damaged source",
        ),
        audit.Hypothesis(
            id="Z",
            bad={"AB": frozenset({2}), "CD": frozenset({2})},
            description="share number 2 / disk Z is the damaged source",
        ),
    ]

    signed = [audit.SignedByte("AB", 0, ord("A"), "A")]
    if include_tail_signature:
        signed.append(audit.SignedByte("CD", 1, ord("D"), "D"))

    return {
        "batch": audit.Batch(
            name="batch-one-%s" % ("signed-AD" if include_tail_signature else "signed-A-only",),
            segments=segments,
            shares=shares,
            unrelated_volumes=["unrelated-ledger-volumes-not-in-this-audit"],
        ),
        "hypotheses": hypotheses,
        "signed": signed,
        "truth": {"AB": b"AB", "CD": b"CD"},
    }


def batch_one_report(include_tail_signature: bool = True, include_short_segment: bool = True) -> dict:
    built = build_batch_one(include_tail_signature, include_short_segment)
    report = audit.evaluate_batch(
        built["batch"],
        built["hypotheses"],
        built["signed"],
        truth=built["truth"],
    )
    report["global_suspects"] = {
        "AB": audit.segment_suspects(
            built["batch"], built["hypotheses"], "AB", built["signed"]
        ),
        "CD": audit.segment_suspects(
            built["batch"], built["hypotheses"], "CD", built["signed"]
        ),
    }
    report["single_signature_checks"] = _single_signature_checks(built)
    report["reopened"] = _reopened(report, built)
    report["reopened_by_hypothesis"] = _reopened_by_hypothesis(report, built)
    report["missing_evidence"] = _missing_from_report(report)
    report["short_segment_readback"] = _short_segment_readback(report)
    return report


def _short_segment_readback(report: dict) -> List[dict]:
    out = []
    for pending in report["consensus"]["pending_segments"]:
        statuses = {
            hyp["id"]: {
                "status": hyp["segments"][pending["segment"]]["status"],
                "trusted_sharenums": hyp["segments"][pending["segment"]]["trusted_sharenums"],
                "duplicate_sharenums": hyp["segments"][pending["segment"]]["duplicate_sharenums"],
                "reason": hyp["segments"][pending["segment"]].get("reason"),
            }
            for hyp in report["hypotheses"]
        }
        out.append({"segment": pending["segment"], "statuses": statuses})
    return out


def _single_signature_checks(built: dict) -> dict:
    """Replay the prose: A alone suspects Y or Z, D alone suspects X or Z."""

    batch = built["batch"]
    hypotheses = built["hypotheses"]
    a_only = [audit.SignedByte("AB", 0, ord("A"), "A")]
    d_only = [audit.SignedByte("CD", 1, ord("D"), "D")]
    ab = audit.segment_suspects(batch, hypotheses, "AB", a_only)
    cd = audit.segment_suspects(batch, hypotheses, "CD", d_only)
    return {
        "AB-first-A": {"segment": "AB", "suspects": ab},
        "CD-tail-D": {"segment": "CD", "suspects": cd},
        "intersection": sorted(set(ab) & set(cd)),
    }


# ---------------------------------------------------------------------------
# Batch two


def build_batch_two() -> dict:
    segments = [_segment("AB", 2, 3, 2), _segment("CD", 2, 3, 2), _segment("EF", 2, 3, 2)]
    shares: List[audit.Share] = []

    for index, (segname, original) in enumerate((("AB", b"AB"), ("CD", b"CD"), ("EF", b"EF"))):
        sh = _encode_share_bytes(original, 2, 3)
        altered = _altered(sh[2])
        shares.extend(
            [
                audit.Share(segname, 0, "X%d" % index, sh[0]),
                audit.Share(segname, 1, "Y%d" % index, sh[1]),
                audit.Share(segname, 2, "Z%d" % index, altered),
            ]
        )

    hypotheses = [
        audit.Hypothesis("H1", {"AB": frozenset({2}), "CD": frozenset({2}), "EF": frozenset({2})},
                         "(Z0,Z1,Z2): all three share-2 sources damaged"),
        audit.Hypothesis("H2", {"AB": frozenset({2}), "CD": frozenset({0}), "EF": frozenset({2})},
                         "(Z0,X1,Z2): AB and EF share-2, CD share-0"),
        audit.Hypothesis("H3", {"AB": frozenset({0}), "CD": frozenset({2}), "EF": frozenset({2})},
                         "(X0,Z1,Z2): AB share-0, CD and EF share-2"),
        audit.Hypothesis("H4", {"AB": frozenset({0}), "CD": frozenset({2}), "EF": frozenset({0})},
                         "(X0,Z1,X2): AB and EF share-0, CD share-2"),
    ]

    return {
        "batch": audit.Batch(
            "batch-two-four-incidents",
            segments,
            shares,
            unrelated_volumes=["unrelated-ledger-volumes-not-in-this-audit"],
        ),
        "hypotheses": hypotheses,
        "signed": [],
        "truth": {"AB": b"AB", "CD": b"CD", "EF": b"EF"},
    }


def batch_two_report() -> dict:
    built = build_batch_two()
    batch = built["batch"]
    report = audit.evaluate_batch(
        batch,
        built["hypotheses"],
        built["signed"],
        truth=built["truth"],
    )
    report["reopened"] = _reopened(report, built)
    report["reopened_by_hypothesis"] = _reopened_by_hypothesis(report, built)
    report["complete_candidates"] = {
        seg.name: audit.complete_candidates(batch, seg.name)
        for seg in batch.segments
    }
    report["exclude_zero_redecode"] = {
        seg.name: _exclude_zero(batch, seg) for seg in batch.segments
    }
    report["missing_evidence"] = _missing_from_report(report)

    predictions = audit.first_byte_predictions(batch, built["hypotheses"])
    report["first_byte_predictions"] = {
        hid: {seg: ("0x%02x" % v if v is not None else None) for seg, v in row.items()}
        for hid, row in predictions.items()
    }
    plan = audit.plan_checks(
        batch,
        predictions,
        [h.id for h in built["hypotheses"]],
        allowed_segments=["AB", "CD", "EF"],
    )
    report["check_plan"] = _plan_json(plan)
    report["check_plan"]["worst_case_checks"] = plan["worst_case_checks"]
    report["check_plan"]["first_branch_summary"] = _branch_summary(plan)

    # Concrete counterexample: segment 0 came back as its altered candidate,
    # and the check on segment 2 is not approved.  H3 and H4 remain fully
    # consistent, and disagree on segment 2's real first byte.
    altered_ab = predictions["H3"]["AB"]
    remaining = audit.apply_observation(
        predictions, [h.id for h in built["hypotheses"]], "AB", altered_ab
    )
    report["counterexample"] = {
        "observed": {"segment": "AB", "first_byte": "0x%02x" % (altered_ab,)},
        "denied_check": {"segment": "EF", "index": 0},
        "explanations": [
            {
                "hypothesis": hid,
                "first_bytes": {
                    seg: "0x%02x" % (predictions[hid][seg],)
                    for seg in ("AB", "CD", "EF")
                },
                "segment_2_first_byte": "0x%02x" % (predictions[hid]["EF"],),
                "used_shares": report["reopened_by_hypothesis"][hid],
            }
            for hid in remaining
        ],
        "still_consistent": remaining,
        "differ_on": "EF[0]",
        "values": sorted({"0x%02x" % (predictions[hid]["EF"],) for hid in remaining}),
    }
    return report


def _exclude_zero(batch: audit.Batch, seg: audit.Segment) -> dict:
    """Decode using real share numbers 1 and 2, excluding original 0."""

    records = [_share(batch, seg.name, 1), _share(batch, seg.name, 2)]
    original = audit._decode(seg, records)
    return {
        "sharenums": [1, 2],
        "disks": [records[0].disk, records[1].disk],
        "original": original.hex(),
        "first_byte": "0x%02x" % (original[0],),
    }


def _branch_summary(plan: dict) -> List[dict]:
    summary = []
    for branch in plan.get("branches", ()):
        child = branch["next"]
        summary.append(
            {
                "observed_first_byte": branch["value"],
                "remaining_hypotheses": branch["hypotheses"],
                "next_check": child.get("check"),
                "remaining_worst_case_checks": child.get("worst_case_checks"),
            }
        )
    return summary


# ---------------------------------------------------------------------------
# Shared report helpers


def _reopened(report: dict, built: dict) -> List[dict]:
    selection = report["selection"]
    if not selection["unique"]:
        return []
    chosen = next(h for h in report["hypotheses"] if h["id"] == selection["hypothesis"])
    out = []
    for seg in built["batch"].segments:
        result = chosen["segments"][seg.name]
        if result["status"] != "recovered":
            continue
        nums = result["used_sharenums"]
        disks = [_share(built["batch"], seg.name, num).disk for num in nums]
        out.append(
            {
                "segment": seg.name,
                "sharenums": nums,
                "disks": disks,
                "original": result["original"],
            }
        )
    return out


def _reopened_by_hypothesis(report: dict, built: dict) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for hyp in report["hypotheses"]:
        rows = []
        for seg in built["batch"].segments:
            result = hyp["segments"][seg.name]
            if result["status"] != "recovered":
                continue
            nums = result["used_sharenums"]
            rows.append(
                {
                    "segment": seg.name,
                    "sharenums": nums,
                    "disks": [
                        _share(built["batch"], seg.name, num).disk for num in nums
                    ],
                    "original": result["original"],
                }
            )
        out[hyp["id"]] = rows
    return out


def _missing_from_report(report: dict) -> List[dict]:
    missing: List[dict] = []
    for pending in report["consensus"]["pending_segments"]:
        missing.append({"kind": "pending_segment", **pending})
    for variable in report["consensus"]["variable_positions"]:
        missing.append(
            {
                "kind": "variable_position",
                "segment": variable["segment"],
                "index": variable["index"],
                "candidates": variable["candidates"],
                "needed": "approved first-byte check",
            }
        )
    return missing


def _plan_json(node: dict) -> dict:
    if node.get("check") is None:
        return {
            "check": None,
            "worst_case_checks": node.get("worst_case_checks"),
            "hypotheses": node.get("hypotheses", []),
            "resolved": node.get("worst_case_checks") != audit.INF,
            "predicted_first_bytes": node.get("predicted_first_bytes"),
            "reason": node.get("reason"),
        }
    return {
        "check": node["check"],
        "cost": node["cost"],
        "worst_case_checks": node["worst_case_checks"],
        "hypotheses": node["hypotheses"],
        "branches": [
            {
                "value": branch["value"],
                "byte": branch["byte"],
                "hypotheses": branch["hypotheses"],
                "next": _plan_json(branch["next"]),
            }
            for branch in node["branches"]
        ],
    }


def build_demo(outdir: str) -> dict:
    os.makedirs(outdir, exist_ok=True)
    one = batch_one_report(include_tail_signature=True)
    control = batch_one_report(include_tail_signature=False)
    two = batch_two_report()

    payload = {
        "batch-one": one,
        "batch-one-control-no-tail-signature": control,
        "batch-two": two,
    }
    for name, report in payload.items():
        with open(os.path.join(outdir, name + ".json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, sort_keys=True)

    summary = {
        "batch-one": {
            "valid_hypotheses": one["valid_hypotheses"],
            "single_signature_checks": one["single_signature_checks"],
            "reopened": one["reopened"],
            "pending": [p["segment"] for p in one["consensus"]["pending_segments"]],
            "confirmed": [
                {"segment": c["segment"], "index": c["index"], "value": c["value"]}
                for c in one["consensus"]["confirmed_region"]
            ],
        },
        "batch-one-control": {
            "valid_hypotheses": control["valid_hypotheses"],
            "confirmed": [
                {"segment": c["segment"], "index": c["index"], "value": c["value"]}
                for c in control["consensus"]["confirmed_region"]
            ],
            "variable_positions": [
                {
                    "segment": v["segment"],
                    "index": v["index"],
                    "candidates": v["candidates"],
                    "true_value": v.get("true_value"),
                }
                for v in control["consensus"]["variable_positions"]
            ],
        },
        "batch-two": {
            "valid_hypotheses": two["valid_hypotheses"],
            "worst_case_checks": two["check_plan"]["worst_case_checks"],
            "first_branch_summary": two["check_plan"]["first_branch_summary"],
            "counterexample": two["counterexample"],
        },
        "unrelated_volumes_skipped": sorted(
            set(one["unrelated_volumes_skipped"]) | set(two["unrelated_volumes_skipped"])
        ),
    }
    with open(os.path.join(outdir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2, sort_keys=True)
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the recovery-audit demo.")
    parser.add_argument("--out", default="recovery-audit-out", help="output directory")
    parser.add_argument("--quiet", action="store_true", help="write files without printing the summary")
    args = parser.parse_args(argv)
    summary = build_demo(args.out)
    if args.quiet:
        return 0
    json.dump(summary, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
