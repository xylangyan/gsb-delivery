#!/usr/bin/env python3
"""End-to-end verification for the cold-backup archive entry point.

This driver is the executable specification of the brief.  It builds the
``ABCDEF`` volume and the exact interval batch from the task:

* genuine pre-review intervals ``[0,2)`` (``AB``) and ``[2,6)`` (``CDEF``);
* the seemingly-covering overlapping intervals ``[0,4)`` (``ABCD``) and
  ``[3,6)`` (``DEF``), each backed by a real exact tiling of contiguous signed
  slices -- never by splicing overlapping checksum packages;
* a member referencing the same tail segment (``TAIL-REF -> DEF``);
* a stale proof signed by the previous volume version (``OLD-PROOF``);
* explicit spliced/overlap proof packages that the pre-review gate must reject.

It then exercises, against a filesystem local-object-store double and the
standard library ``zipfile`` plus direct STORE-ZIP local-header parsing:

1. the happy archive: member order, cheapest proof selection, cache occupancy,
   part commits/readback, formal object credential and manifest switch;
2. a network disconnect after the last part arrived and before the commit
   result returned, followed by *two* recoveries under the same write
   credential -- exactly one object version, one manifest promotion;
3. a no-error but late commit receipt, with the same double-recovery
   idempotency guarantee;
4. a one-byte source mutation (``ABCDEF -> ABCDEG``): even though complete
   parts reach the store, CRC verification blocks commit and no new current
   version appears; recovery refuses the partial session and the previous
   manifest still opens the verified ``ABCDEF`` release.

Run:  ``.venv/bin/python verify_cold_archive.py [root_dir]``
Pytest: ``.venv/bin/pytest test_cold_archive.py -q``
"""

from __future__ import annotations

import sys
import tempfile
import zlib
from dataclasses import dataclass, field, replace as dc_replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from zipfile import ZipFile

from stream_zip import NO_COMPRESSION_32, stream_zip

from cold_archive import (
    ArchiveOutcome,
    Check,
    LocalObjectStore,
    MemberRequest,
    NetworkSim,
    ObjectCredential,
    ProofPool,
    RecoveryOutcome,
    SigningAuthority,
    VolumeVersion,
    WriteCredential,
    archive_from_review,
)
from cold_archive.archive import recover_writes
from cold_archive.errors import TilingError
from cold_archive.store import (
    CommitReceiptLate,
    CommitResultLost,
    ManifestConflict,
    PartConflictError,
)
from cold_archive.zipverify import collect_zip_checks, parse_local_headers

VOLUME_ID = "vol-ABCDEF"
CURRENT_VERSION = "v2"
OLD_VERSION = "v1"
VOLUME_BYTES = b"ABCDEF"
MUTATED_BYTES = b"ABCDEG"

EXPECTED_ORDER = ["AB", "ABCD", "CDEF", "DEF", "TAIL-REF"]
EXPECTED_REJECTIONS = {
    "OLD-PROOF": "VERSION_MISMATCH",
    "SPLICE-ABCD": "OVERHANG",
    "SPLICE-DEF": "OVERLAPPING_SLICE",
    "UNION-OVERLAP": "OVERLAPPING_SLICES",
}


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


@dataclass
class Fixtures:
    authority: SigningAuthority
    volume: VolumeVersion
    old_volume: VolumeVersion
    pool: ProofPool
    requests: List[MemberRequest]
    proofs: Dict[str, Any]


def build_fixtures() -> Fixtures:
    authority = SigningAuthority(
        {"review-signer": 1, "standard-signer": 1, "premium-signer": 5}
    )
    volume = VolumeVersion(VOLUME_ID, CURRENT_VERSION, VOLUME_BYTES)
    old_volume = VolumeVersion(VOLUME_ID, OLD_VERSION, b"ABCDE")

    # The two original pre-review signed intervals (coarse proofs).
    p_ab_review = authority.sign_slice(
        volume, 0, 2, signer="review-signer", proof_id="proof-v2-[0,2)-review", fee=1
    )
    p_cdef_review = authority.sign_slice(
        volume, 2, 6, signer="review-signer", proof_id="proof-v2-[2,6)-review", fee=2
    )
    # Fine contiguous slices produced by the one-time read so overlapping
    # intervals can each be tiled by real contiguous signed pieces.
    p_c = authority.sign_slice(
        volume, 2, 3, signer="standard-signer", proof_id="proof-v2-[2,3)-std", fee=1
    )
    p_d = authority.sign_slice(
        volume, 3, 4, signer="standard-signer", proof_id="proof-v2-[3,4)-std", fee=1
    )
    p_ef = authority.sign_slice(
        volume, 4, 6, signer="standard-signer", proof_id="proof-v2-[4,6)-std", fee=1
    )
    # A more expensive duplicate offer for the same [0,2) slice.
    p_ab_std = authority.sign_slice(
        volume, 0, 2, signer="standard-signer", proof_id="proof-v2-[0,2)-std", fee=3
    )
    # Two offers for the shared tail segment [3,6) DEF: premium vs cheap.
    p_tail_premium = authority.sign_slice(
        volume, 3, 6, signer="premium-signer", proof_id="proof-v2-[3,6)-premium", fee=4
    )
    p_tail_cheap = authority.sign_slice(
        volume, 3, 6, signer="standard-signer", proof_id="proof-v2-[3,6)-tail-cheap", fee=2
    )
    # A direct [0,4) proof used only by the overlap-union negative package.
    p_abcd_direct = authority.sign_slice(
        volume, 0, 4, signer="premium-signer", proof_id="proof-v2-[0,4)-direct-prem", fee=9
    )
    # A genuinely signed proof for the previous version (bytes ABCDE).
    p_old_v1 = authority.sign_slice(
        old_volume, 0, 5, signer="review-signer", proof_id="proof-v1-[0,5)-old", fee=1
    )

    pool = ProofPool(
        authority,
        [
            p_ab_review,
            p_cdef_review,
            p_c,
            p_d,
            p_ef,
            p_ab_std,
            p_tail_premium,
            p_tail_cheap,
            p_abcd_direct,
            p_old_v1,
        ],
    )

    requests = [
        MemberRequest("AB", 0, 2, note="pre-review partition interval"),
        MemberRequest("CDEF", 2, 6, note="pre-review partition interval"),
        MemberRequest("ABCD", 0, 4, note="seemingly covering overlap interval"),
        MemberRequest("DEF", 3, 6, note="seemingly covering tail interval"),
        MemberRequest(
            "TAIL-REF", 3, 6, reference="DEF", note="references DEF original range"
        ),
        MemberRequest(
            "OLD-PROOF", 0, 5, claimed_proofs=[p_old_v1], note="another version old proof"
        ),
        MemberRequest(
            "SPLICE-ABCD",
            0,
            4,
            claimed_proofs=[p_ab_review, p_cdef_review],
            claimed_crc32=crc32(b"AB" + b"CDEF"),
            note="naive splice of the two coarse interval proofs",
        ),
        MemberRequest(
            "SPLICE-DEF", 3, 6, claimed_proofs=[p_cdef_review],
            note="coarse [2,6) proof over-covers [3,6)",
        ),
        MemberRequest(
            "UNION-OVERLAP",
            0,
            6,
            claimed_proofs=[p_abcd_direct, p_tail_cheap],
            note="[0,4)+[3,6) union complete but overlapping at [3,4)",
        ),
    ]

    return Fixtures(
        authority=authority,
        volume=volume,
        old_volume=old_volume,
        pool=pool,
        requests=requests,
        proofs={
            "p_ab_review": p_ab_review,
            "p_cdef_review": p_cdef_review,
            "p_c": p_c,
            "p_d": p_d,
            "p_ef": p_ef,
            "p_ab_std": p_ab_std,
            "p_tail_premium": p_tail_premium,
            "p_tail_cheap": p_tail_cheap,
            "p_abcd_direct": p_abcd_direct,
            "p_old_v1": p_old_v1,
        },
    )


@dataclass
class ScenarioReport:
    root: Path
    checks: List[Check] = field(default_factory=list)
    outcomes: Dict[str, ArchiveOutcome] = field(default_factory=dict)
    recoveries: Dict[str, List[RecoveryOutcome]] = field(default_factory=dict)
    stores: Dict[str, LocalObjectStore] = field(default_factory=dict)
    old_credentials: Dict[str, ObjectCredential] = field(default_factory=dict)
    fixtures: Optional[Fixtures] = None


def _checks(report: ScenarioReport) -> Tuple[Any, List[Check]]:
    return report, report.checks


def record(checks: List[Check], name: str, ok: bool, detail: str = "") -> bool:
    checks.append(Check(name=name, ok=bool(ok), detail=detail))
    return bool(ok)


def seed_old_release(
    store: LocalObjectStore, credential_id: str, member_name: str, content: bytes
) -> ObjectCredential:
    mtime = datetime(2026, 1, 1, tzinfo=timezone.utc)
    zip_bytes = b"".join(
        stream_zip(
            [
                (
                    member_name,
                    mtime,
                    0o644,
                    NO_COMPRESSION_32(len(content), crc32(content)),
                    (content,),
                )
            ],
            chunk_size=32,
        )
    )
    credential = WriteCredential(
        credential_id=credential_id, batch_id=f"seed-{credential_id}",
        object_key=f"legacy/{credential_id}.zip",
    )
    store.begin_write(credential)
    for index, start in enumerate(range(0, len(zip_bytes), 32)):
        store.put_part(credential_id, index, zip_bytes[start:start + 32])
    committed = store.commit(credential_id, member_count=1, now_iso="2026-01-01T00:00:00Z")
    store.publish_manifest(committed)
    return committed


def open_revision_object(store: LocalObjectStore, revision: int) -> Tuple[ObjectCredential, bytes]:
    manifest = store.load_revision(revision)
    credential = ObjectCredential(**manifest["current"])
    return credential, store.read_committed_object(credential)


def run_all_checks(base_dir: Path | str) -> ScenarioReport:
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    report = ScenarioReport(root=base)
    checks = report.checks
    fixtures = build_fixtures()
    report.fixtures = fixtures
    proofs = fixtures.proofs
    auth = fixtures.authority

    # ------------------------------------------------------------------ gates
    from cold_archive.planner import validate_claimed_package

    def expect_tiling_error(name: str, target: Tuple[int, int], package: List[Any], code: str) -> None:
        try:
            validate_claimed_package(
                target[0], target[1], package, fixtures.volume, authority=auth
            )
        except TilingError as exc:
            record(checks, f"gate:{name}", exc.code == code, f"raised {exc.code}: {exc}")
            return
        record(checks, f"gate:{name}", False, f"expected TilingError[{code}] but package passed")

    expect_tiling_error(
        "splice-[0,2)+[2,6)->[0,4)",
        (0, 4), [proofs["p_ab_review"], proofs["p_cdef_review"]], "OVERHANG",
    )
    expect_tiling_error(
        "coarse-[2,6)->[3,6)", (3, 6), [proofs["p_cdef_review"]], "OVERLAPPING_SLICE",
    )
    expect_tiling_error(
        "union-[0,4)+[3,6)->[0,6)",
        (0, 6), [proofs["p_abcd_direct"], proofs["p_tail_cheap"]], "OVERLAPPING_SLICES",
    )
    expect_tiling_error(
        "old-version-proof-on-current-v2",
        (0, 5), [proofs["p_old_v1"]], "VERSION_MISMATCH",
    )

    try:
        validate_claimed_package(
            0, 3, [proofs["p_ab_review"], proofs["p_c"]], fixtures.volume,
            authority=auth, expected_crc32=0xDEADBEEF,
        )
        record(checks, "gate:wrong-claimed-crc", False, "bad CRC claim was accepted")
    except TilingError as exc:
        record(
            checks, "gate:wrong-claimed-crc", exc.code == "CRC_SPLICE_MISMATCH",
            f"raised {exc.code}",
        )

    full_tiles = validate_claimed_package(
        0, 6,
        [proofs["p_ab_review"], proofs["p_c"], proofs["p_d"], proofs["p_ef"]],
        fixtures.volume, authority=auth,
    )
    record(
        checks, "gate:legitimate-fine-tiling-[0,6)",
        [p.proof_id for p in full_tiles] == [
            proofs["p_ab_review"].proof_id, proofs["p_c"].proof_id,
            proofs["p_d"].proof_id, proofs["p_ef"].proof_id,
        ],
        "four adjacent non-overlapping signed slices tile ABCDEF exactly",
    )

    tampered = dc_replace(proofs["p_tail_cheap"], signature="0" * 64)
    record(
        checks, "gate:tampered-signature-rejected",
        not auth.is_valid(tampered),
        "a proof with an altered signature fails HMAC verification",
    )

    # ------------------------------------------------- Scenario 1: happy release
    store1 = LocalObjectStore(base / "store-release")
    report.stores["release"] = store1
    happy = archive_from_review(
        batch_id="batch-abcdef-001",
        volume=fixtures.volume,
        requests=fixtures.requests,
        authority=auth,
        pool=fixtures.pool,
        store=store1,
        credential_id="wc-release-001",
        part_size=64,
        overlap_cache_bytes=4,
        network=NetworkSim(None),
    )
    report.outcomes["release"] = happy

    record(checks, "release:status-published", happy.status == "published", happy.error or happy.status)
    record(checks, "release:member-order", happy.member_order == EXPECTED_ORDER, str(happy.member_order))
    rejected_map = {r.name: r.code for r in happy.rejected}
    record(checks, "release:rejection-codes", rejected_map == EXPECTED_REJECTIONS, str(rejected_map))

    by_name = {m.name: m for m in happy.accepted}
    record(
        checks, "plan:AB-uses-cheapest-[0,2)-offer",
        by_name["AB"].proof_ids == ["proof-v2-[0,2)-review"],
        str(by_name["AB"].proof_ids),
    )
    record(
        checks, "plan:CDEF-uses-coarse-review-proof",
        by_name["CDEF"].proof_ids == ["proof-v2-[2,6)-review"] and by_name["CDEF"].chosen_fees == [2],
        f"{by_name['CDEF'].proof_ids} fees={by_name['CDEF'].chosen_fees}",
    )
    record(
        checks, "plan:ABCD-fine-tiling",
        by_name["ABCD"].proof_ids == [
            "proof-v2-[0,2)-review", "proof-v2-[2,3)-std", "proof-v2-[3,4)-std",
        ],
        str(by_name["ABCD"].proof_ids),
    )
    record(
        checks, "plan:DEF-picks-cheapest-tail-offer",
        by_name["DEF"].proof_ids == ["proof-v2-[3,6)-tail-cheap"] and by_name["DEF"].chosen_fees == [2],
        f"{by_name['DEF'].proof_ids} fees={by_name['DEF'].chosen_fees} (premium offer fee=4)",
    )
    record(
        checks, "plan:TAIL-REF-references-DEF",
        by_name["TAIL-REF"].via_reference == "DEF"
        and by_name["TAIL-REF"].proof_ids == by_name["DEF"].proof_ids
        and by_name["TAIL-REF"].reference_hits == 1,
        f"via={by_name['TAIL-REF'].via_reference} ref_hits={by_name['TAIL-REF'].reference_hits}",
    )
    record(
        checks, "plan:cost-minimization-and-sharing",
        happy.signing_cost_distinct == 7 and happy.signing_cost_per_member_naive == 10,
        f"distinct={happy.signing_cost_distinct} naive-per-member={happy.signing_cost_per_member_naive}",
    )
    record(checks, "source:read-once", happy.source_read_passes == 1, f"read_passes={happy.source_read_passes}")

    record(
        checks, "parts:all-arrived-and-readback-ok",
        len(happy.parts) >= 8 and all(p.arrived and p.size > 0 for p in happy.parts)
        and all(r.ok for r in happy.readbacks),
        f"{len(happy.parts)} parts; readback={[r.ok for r in happy.readbacks]}",
    )
    assert happy.credential is not None
    record(
        checks, "parts:bytes-sum-to-formal-object",
        sum(p.size for p in happy.parts) == happy.credential.size,
        f"sum={sum(p.size for p in happy.parts)} credential_size={happy.credential.size}",
    )
    reassembled = store1.assemble_parts(happy.credential.credential_id)
    import hashlib
    record(
        checks, "parts:reassembled-sha-matches-credential",
        hashlib.sha256(reassembled).hexdigest() == happy.credential.sha256,
        happy.credential.version_id,
    )
    record(
        checks, "manifest:release-revision-1",
        happy.manifest_revision == 1 and store1.current_revision() == 1
        and store1.current_credential().credential_id == "wc-release-001",
        f"rev={happy.manifest_revision} current={store1.current_credential().credential_id}",
    )

    obj_release = store1.read_committed_object(happy.credential)
    zip_checks = collect_zip_checks(obj_release, happy.accepted)
    report.checks.extend(zip_checks)
    record(
        checks, "zip:all-header-content-checks-pass",
        all(c.ok for c in zip_checks),
        f"{sum(c.ok for c in zip_checks)}/{len(zip_checks)} checks passed",
    )
    headers_release = parse_local_headers(obj_release)
    record(
        checks, "zip:legacy-local-headers-first-order",
        [h.name for h in headers_release] == EXPECTED_ORDER
        and all(not h.has_data_descriptor and h.compression == 0 for h in headers_release)
        and all(h.crc_matches_body(obj_release) for h in headers_release),
        "local headers parsed before bodies; STORED with final CRC/sizes and no descriptor",
    )
    with ZipFile(BytesIO(obj_release)) as zf:
        record(checks, "zip:standard-zipfile-testzip", zf.testzip() is None, "zipfile CRC scan clean")
        contents = {name: zf.read(name) for name in zf.namelist()}
    record(
        checks, "zip:member-contents-ABCDEF-ranges",
        contents == {
            "AB": b"AB", "ABCD": b"ABCD", "CDEF": b"CDEF",
            "DEF": b"DEF", "TAIL-REF": b"DEF",
        },
        str({k: v for k, v in contents.items()}),
    )
    record(
        checks, "cache:bounded-occupancy-timeline",
        happy.cache_peak_occupancy == 4
        and happy.cache_occupancy_after_member == [
            ("AB", 2), ("ABCD", 4), ("CDEF", 4), ("DEF", 3), ("TAIL-REF", 3),
        ]
        and any("cache-hit" in event for event in happy.cache_events)
        and any("cache-evict" in event for event in happy.cache_events),
        f"peak={happy.cache_peak_occupancy} marks={happy.cache_occupancy_after_member}",
    )

    # ----------------------------- Scenario 2: disconnect + lost commit result
    store2 = LocalObjectStore(base / "store-recover-lost")
    report.stores["recover-lost"] = store2
    old_lost = seed_old_release(store2, "wc-old-manifest-000", "LEGACY/old", b"OLD-VOLUME-v1")
    report.old_credentials["recover-lost"] = old_lost

    out_lost = archive_from_review(
        batch_id="batch-recover-lost-002",
        volume=fixtures.volume,
        requests=fixtures.requests,
        authority=auth,
        pool=fixtures.pool,
        store=store2,
        credential_id="wc-recover-lost-002",
        part_size=64,
        overlap_cache_bytes=4,
        network=NetworkSim("drop_response_after_commit"),
    )
    report.outcomes["recover-lost"] = out_lost
    record(
        checks, "recovery-lost:archive-reports-commit-unknown",
        out_lost.status == "commit_unknown" and out_lost.error_type == "CommitResultLost",
        f"status={out_lost.status} error={out_lost.error_type}",
    )
    state_lost = store2.get_session_state("wc-recover-lost-002")
    record(
        checks, "recovery-lost:server-state-already-committed",
        state_lost.status == "committed" and state_lost.committed is not None
        and len(store2.committed_version_ids("wc-recover-lost-002")) == 1,
        f"status={state_lost.status} versions={store2.committed_version_ids('wc-recover-lost-002')}",
    )

    r_lost_1 = recover_writes(store2.root, "wc-recover-lost-002")
    r_lost_2 = recover_writes(Path(store2.root), "wc-recover-lost-002")
    report.recoveries["recover-lost"] = [r_lost_1, r_lost_2]
    record(
        checks, "recovery-lost:two-recoveries-one-version",
        r_lost_1.status == "adopted_committed" and r_lost_2.status == "adopted_committed"
        and r_lost_1.credential is not None and r_lost_2.credential is not None
        and r_lost_1.credential.version_id == r_lost_2.credential.version_id
        and r_lost_1.manifest_revision == 2 and r_lost_1.manifest_published is True
        and r_lost_2.manifest_revision == 2 and r_lost_2.manifest_published is False
        and len(store2.committed_version_ids("wc-recover-lost-002")) == 1
        and store2.current_revision() == 2,
        f"r1={r_lost_1.status}/rev{r_lost_1.manifest_revision}/pub{r_lost_1.manifest_published} "
        f"r2={r_lost_2.status}/rev{r_lost_2.manifest_revision}/pub{r_lost_2.manifest_published} "
        f"version={r_lost_1.credential.version_id if r_lost_1.credential else None}",
    )
    record(
        checks, "recovery-lost:readbacks-all-ok-no-retransmit",
        all(rb.ok for rb in r_lost_1.readbacks) and r_lost_1.parts_reused == len(out_lost.parts),
        f"readbacks={len(r_lost_1.readbacks)} parts={len(out_lost.parts)}",
    )

    old_cred_rev1, old_obj = open_revision_object(store2, 1)
    with ZipFile(BytesIO(old_obj)) as zf_old:
        old_names = zf_old.namelist()
        old_content = zf_old.read("LEGACY/old")
        old_bad = zf_old.testzip()
    record(
        checks, "recovery-lost:old-manifest-rev1-still-opens",
        old_cred_rev1.credential_id == "wc-old-manifest-000"
        and old_names == ["LEGACY/old"] and old_content == b"OLD-VOLUME-v1" and old_bad is None,
        f"rev1 -> {old_names} {old_content!r}",
    )
    cur_cred, cur_obj = open_revision_object(store2, 2)
    with ZipFile(BytesIO(cur_obj)) as zf_cur:
        cur_names = zf_cur.namelist()
        cur_cdef = zf_cur.read("CDEF")
    record(
        checks, "recovery-lost:current-manifest-rev2-opens-abcdef",
        cur_cred.credential_id == "wc-recover-lost-002" and cur_names == EXPECTED_ORDER
        and cur_cdef == b"CDEF",
        f"rev2 -> {cur_names} CDEF={cur_cdef!r}",
    )

    part0_bytes = store2._part_path("wc-recover-lost-002", 0).read_bytes()
    reuse_receipt = store2.put_part("wc-recover-lost-002", 0, part0_bytes)
    record(checks, "store:received-part-retransmit-is-idempotent", reuse_receipt.reused is True,
           f"part0 sha={reuse_receipt.sha256[:12]} reused={reuse_receipt.reused}")
    conflict_raised = False
    try:
        store2.put_part("wc-recover-lost-002", 0, b"Z" * len(part0_bytes))
    except PartConflictError:
        conflict_raised = True
    record(checks, "store:different-bytes-cannot-overwrite-part", conflict_raised, "PartConflictError")
    stale_blocked = False
    try:
        store2.publish_manifest(old_lost, expected_revision=1)
    except ManifestConflict:
        stale_blocked = True
    record(checks, "manifest:stale-old-manifest-cannot-overwrite", stale_blocked, "ManifestConflict@rev2")

    # ----------------------------- Scenario 3: late commit receipt (no error)
    store3 = LocalObjectStore(base / "store-recover-late")
    report.stores["recover-late"] = store3
    seed_old_release(store3, "wc-old-manifest-000", "LEGACY/old", b"OLD-VOLUME-v1")
    out_late = archive_from_review(
        batch_id="batch-recover-late-003",
        volume=fixtures.volume,
        requests=fixtures.requests,
        authority=auth,
        pool=fixtures.pool,
        store=store3,
        credential_id="wc-recover-late-003",
        part_size=64,
        network=NetworkSim("late_receipt"),
    )
    report.outcomes["recover-late"] = out_late
    record(
        checks, "recovery-late:receipt-late-classified",
        out_late.status == "commit_unknown" and out_late.error_type == "CommitReceiptLate",
        f"status={out_late.status} error={out_late.error_type}",
    )
    r_late_1 = recover_writes(store3.root, "wc-recover-late-003")
    r_late_2 = recover_writes(Path(store3.root), "wc-recover-late-003")
    report.recoveries["recover-late"] = [r_late_1, r_late_2]
    record(
        checks, "recovery-late:two-recoveries-one-version",
        r_late_1.credential is not None and r_late_2.credential is not None
        and r_late_1.credential.version_id == r_late_2.credential.version_id
        and r_late_1.manifest_revision == 2 and r_late_1.manifest_published is True
        and r_late_2.manifest_revision == 2 and r_late_2.manifest_published is False
        and len(store3.committed_version_ids("wc-recover-late-003")) == 1,
        f"version={r_late_1.credential.version_id if r_late_1.credential else None} "
        f"rev={r_late_1.manifest_revision}",
    )

    # ----------------------------- Scenario 4: one-byte mutation must not release
    mutated_volume = VolumeVersion(VOLUME_ID, CURRENT_VERSION, MUTATED_BYTES)
    out_mut = archive_from_review(
        batch_id="batch-mutate-004",
        volume=mutated_volume,
        requests=fixtures.requests,
        authority=auth,
        pool=fixtures.pool,
        store=store1,
        credential_id="wc-mutate-004",
        part_size=64,
        overlap_cache_bytes=4,
        network=NetworkSim(None),
    )
    report.outcomes["mutation"] = out_mut
    record(
        checks, "mutation:verification-failed-no-publish",
        out_mut.status == "failed_verification"
        and out_mut.error_type in ("SliceCrcMismatch", "CRC32IntegrityError", "ObjectVerificationError"),
        f"status={out_mut.status} type={out_mut.error_type} detail={out_mut.error[:120] if out_mut.error else None}",
    )
    record(
        checks, "mutation:complete-parts-still-arrived-and-readback",
        len(out_mut.parts) >= 1 and all(p.size > 0 for p in out_mut.parts)
        and all(r.ok for r in out_mut.readbacks),
        f"parts={[p.size for p in out_mut.parts]} readback_ok={[r.ok for r in out_mut.readbacks]}",
    )
    mut_state = store1.get_session_state("wc-mutate-004")
    record(
        checks, "mutation:temp-session-not-committed",
        mut_state.status == "writing"
        and store1.committed_version_ids("wc-mutate-004") == []
        and not (base / "store-release" / "sessions" / "wc-mutate-004" / "credential.json").exists(),
        f"status={mut_state.status} versions={store1.committed_version_ids('wc-mutate-004')}",
    )
    r_mut = recover_writes(store1.root, "wc-mutate-004")
    report.recoveries["mutation"] = [r_mut]
    record(
        checks, "mutation:recovery-blocked",
        r_mut.status == "blocked" and r_mut.credential is None and r_mut.manifest_published is False,
        r_mut.message[:160],
    )
    record(
        checks, "mutation:current-manifest-still-abcdef-release",
        store1.current_revision() == 1
        and store1.current_credential().credential_id == "wc-release-001",
        f"rev={store1.current_revision()} current={store1.current_credential().credential_id}",
    )
    good_cred = store1.current_credential()
    good_obj = store1.read_committed_object(good_cred)
    with ZipFile(BytesIO(good_obj)) as zf_good:
        good_contents = {name: zf_good.read(name) for name in zf_good.namelist()}
        good_bad = zf_good.testzip()
    record(
        checks, "mutation:old-current-version-opens-without-mutation",
        good_bad is None and good_contents["CDEF"] == b"CDEF" and good_contents["DEF"] == b"DEF"
        and MUTATED_BYTES not in b"".join(good_contents.values()),
        f"CDEF={good_contents['CDEF']!r} all={good_contents}",
    )
    record(checks, "mutation:separate-source-read-pass", out_mut.source_read_passes == 1,
           f"mutation attempt source_read_passes={out_mut.source_read_passes}")

    return report


# --------------------------------------------------------------------------- printing

def _line(char: str = "-", width: int = 96) -> str:
    return char * width


def print_report(report: ScenarioReport) -> None:
    checks = report.checks
    print()
    print("=" * 96)
    print("冷备库归档入口核验：预审区间 -> 签认片 -> stream-zip STORE -> 部件 -> 提交 -> 当前清单 -> 恢复")
    print("本地对象存储替身根目录:", report.root)
    print("源卷:", f"{VOLUME_ID}/{CURRENT_VERSION} = {VOLUME_BYTES!r}；旧版本 {OLD_VERSION} = {b'ABCDE'!r}；"
          f"末字节篡改后 = {MUTATED_BYTES!r}")
    print("=" * 96)

    happy = report.outcomes["release"]
    fx = report.fixtures

    print("\n[1] 实际成员顺序 / 签认片选用 / 签认费用（费用最低且跨成员共享）")
    print(f"    {'#':>2} {'ZIP 成员':<12} {'区间':<10} {'长度':>4} {'CRC32':>10} {'费用':>4}  签认片 / 引用")
    for member in happy.accepted:
        interval = f"[{member.request.start},{member.request.end})"
        ref = f" 引用->{member.via_reference}" if member.via_reference else ""
        print(f"    {member.order:>2} {member.name:<12} {interval:<10} {member.member_length:>4} "
              f"0x{member.member_crc32:08x} {sum(member.chosen_fees):>4}  {', '.join(member.proof_ids)}{ref}")
    print(f"    跨成员去重后签认费用合计 = {happy.signing_cost_distinct}；"
          f"若每个成员各自付费（含引用件重复计费）= {happy.signing_cost_per_member_naive}")
    print("    同片复用关系:", {pid: names for pid, names in happy.proof_usage.items()})
    print("    预审拒绝:")
    for rej in happy.rejected:
        print(f"      - {rej.name:<14} {rej.interval} {rej.code:<20} {rej.reason}")

    print("\n[2] 重叠/旧证闸门的直接判定（重叠区间不得只因并集完整就拼校验值）")
    for check in checks:
        if check.name.startswith("gate:"):
            mark = "PASS" if check.ok else "FAIL"
            print(f"    [{mark}] {check.name}  -- {check.detail}")

    print("\n[3] 缓存占用（冷端有限已读重叠字节，容量 4B，LRU）")
    print("    各成员服务后占用:", happy.cache_occupancy_after_member, " 峰值:", happy.cache_peak_occupancy)
    print("    缓存事件:")
    for event in happy.cache_events:
        print("      ", event)

    print("\n[4] 部件提交与按部件核读（对象端写入成功只表示部件到达）")
    print(f"    {'part':>4} {'size':>5} {'sha256(前12)':<14} {'reused':<7} {'readback':<9}")
    for receipt, rb in zip(happy.parts, happy.readbacks):
        print(f"    {receipt.index:>4} {receipt.size:>5} {receipt.sha256[:12]:<14} "
              f"{str(receipt.reused):<7} {'OK' if rb.ok else 'BAD':<9}")

    print("\n[5] STORE ZIP 本地头（旧恢复程序先看本地头再开正文）与标准 ZIP 核读")
    obj = report.stores["release"].read_committed_object(happy.credential)  # type: ignore[arg-type]
    for header in parse_local_headers(obj):
        print(f"    {header.name:<12} off={header.header_offset:<4} bodyOff={header.body_offset:<4} "
              f"CRC=0x{header.crc32:08x} cSize={header.compressed_size} uSize={header.uncompressed_size} "
              f"comp={header.compression} desc={header.has_data_descriptor} "
              f"bodyCRC={'OK' if header.crc_matches_body(obj) else 'BAD'}")
    zip_checks = collect_zip_checks(obj, happy.accepted)
    zip_failures = [c for c in zip_checks if not c.ok]
    print(f"    本地头逐字段 + 正文 CRC + 标准 zipfile 交叉校验: "
          f"{sum(c.ok for c in zip_checks)}/{len(zip_checks)} 通过；失败 {len(zip_failures)}")

    print("\n[6] 正式对象凭据与当前清单")
    cred = happy.credential
    print(f"    credential_id   = {cred.credential_id}")
    print(f"    object_key       = {cred.object_key}")
    print(f"    object_version   = {cred.version_id}")
    print(f"    sha256           = {cred.sha256}")
    print(f"    size             = {cred.size} bytes; members = {cred.member_count}")
    print(f"    manifest revision= {happy.manifest_revision}")
    for store_name in ("recover-lost", "recover-late"):
        out = report.outcomes[store_name]
        recs = report.recoveries[store_name]
        store = report.stores[store_name]
        print(f"\n[7] 恢复幂等性 — {store_name}（网络故障脚本: {out.error_type}）")
        print(f"    归档入口结果: status={out.status} ({out.error_type})；已到达部件 {len(out.parts)} 个")
        state = store.get_session_state(out.credential_id)
        print(f"    同凭据实际状态: session={state.status}；已提交版本文件="
              f"{store.committed_version_ids(out.credential_id)}；清单修订={store.current_revision()}")
        for i, rec in enumerate(recs, 1):
            print(f"    第 {i} 次恢复: status={rec.status} rev={rec.manifest_revision} "
                  f"published={rec.manifest_published} version={rec.credential.version_id if rec.credential else None}")
            print(f"      {rec.message}")
        old_cred, old_obj = open_revision_object(store, 1)
        with ZipFile(BytesIO(old_obj)) as zf:
            print(f"    按旧清单 rev-1 打开: {old_cred.credential_id} -> {zf.namelist()} -> "
                  f"{zf.read(zf.namelist()[0])!r} (testzip={zf.testzip()})")
        cur_cred, cur_obj = open_revision_object(store, 2)
        with ZipFile(BytesIO(cur_obj)) as zf:
            print(f"    按当前清单 rev-2 打开: {cur_cred.credential_id} -> {zf.namelist()} "
                  f"AB={zf.read('AB')!r} CDEF={zf.read('CDEF')!r}")

    mut = report.outcomes["mutation"]
    mut_rec = report.recoveries["mutation"][0]
    print("\n[8] 末字节篡改（ABCDEF -> ABCDEG）：完整部件已到达也不发布新当前版本")
    print(f"    归档结果: status={mut.status} type={mut.error_type}")
    print(f"    错误: {mut.error}")
    print(f"    已到达部件: {[p.size for p in mut.parts]}；按部件读回: {[r.ok for r in mut.readbacks]}")
    mstate = report.stores["release"].get_session_state("wc-mutate-004")
    print(f"    篡改会话状态: {mstate.status}；正式版本: {report.stores['release'].committed_version_ids('wc-mutate-004')}")
    print(f"    恢复判定: {mut_rec.status} — {mut_rec.message}")
    print(f"    当前清单仍为 rev={report.stores['release'].current_revision()} "
          f"指向 {report.stores['release'].current_credential().credential_id}")
    good = report.stores["release"].current_credential()
    good_obj = report.stores["release"].read_committed_object(good)
    with ZipFile(BytesIO(good_obj)) as zf:
        print(f"    旧当前版本复核: {zf.namelist()} CDEF={zf.read('CDEF')!r} "
              f"TAIL-REF={zf.read('TAIL-REF')!r} testzip={zf.testzip()}")

    failed = [c for c in checks if not c.ok]
    print("\n" + "=" * 96)
    print(f"核验项合计 {len(checks)}；通过 {len(checks) - len(failed)}；失败 {len(failed)}")
    if failed:
        print("失败项:")
        for check in failed:
            print(f"  FAIL {check.name}: {check.detail}")
        print("=" * 96)
        return 1
    print("全部核验通过：归档入口、签认闸门、部件核读、提交凭据、清单切换、两次恢复幂等与篡改阻断均符合预期。")
    print("=" * 96)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    root = Path(argv[0]) if argv else Path(tempfile.mkdtemp(prefix="cold-archive-verify-"))
    report = run_all_checks(root)
    return print_report(report)


if __name__ == "__main__":
    raise SystemExit(main())
