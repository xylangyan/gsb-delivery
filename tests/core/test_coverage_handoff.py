"""Tests for coverage-aware partition state handoffs."""

from __future__ import annotations

import copy

import pytest

from singer_sdk.helpers._coverage import (
    ConfirmedKeyReceipt,
    CoverageHandoff,
    CoverageReceipt,
    ResidualScanRange,
    ScanRange,
    build_handoff_from_logs,
    build_partition_coverage,
    read_legacy_receipts,
    read_partition_coverage,
    record_runtime_key,
    update_partition_coverage,
)

A = {"country": "A"}
B = {"country": "B"}
R1_ANNUAL = {"region": "R1", "contract_type": "annual"}
R1_RENEWAL = {"region": "R1", "contract_type": "renewal"}
R2_ANNUAL = {"region": "R2", "contract_type": "annual"}

UPDATED_AT = "updated_at"
T_1700 = "2026-12-03T17:00:00Z"
T_1759 = "2026-12-03T17:59:59Z"
T_1800 = "2026-12-03T18:00:00Z"


@pytest.fixture
def legacy_state() -> dict:
    """Return a state with the old per-country bookmarks."""
    return {
        "bookmarks": {
            "contracts": {
                "partitions": [
                    {
                        "context": A,
                        "replication_key": UPDATED_AT,
                        "replication_key_value": T_1800,
                    },
                    {
                        "context": B,
                        "replication_key": UPDATED_AT,
                        "replication_key_value": T_1700,
                    },
                ],
            },
        },
    }


@pytest.fixture
def receipts() -> list[CoverageReceipt]:
    """Return receipts matching the scenario's documented scan evidence."""
    return [
        CoverageReceipt(
            source_context=A,
            targets=(R1_ANNUAL, R1_RENEWAL),
            replication_key=UPDATED_AT,
            watermark=T_1800,
            fully_scanned=(
                ScanRange(start=None, end=T_1800, include_end=True),
            ),
            confirmed_keys={T_1800: ("contract-1", "contract-2")},
            boundary_complete=False,
            categories=("annual",),
        ),
        CoverageReceipt(
            source_context=B,
            targets=(R1_RENEWAL,),
            replication_key=UPDATED_AT,
            watermark=T_1700,
            fully_scanned=(
                ScanRange(start=None, end=T_1700, include_end=True),
            ),
            categories=("renewal",),
        ),
    ]


def test_takeover_uses_furthest_safe_boundary(
    receipts: list[CoverageReceipt],
) -> None:
    """The merged partition keeps the later safe boundary, not the earlier one."""
    coverage = build_partition_coverage(R1_ANNUAL, receipts)
    assert coverage is not None
    assert coverage.replication_key_value == T_1800


def test_lagging_category_gets_local_backfill(
    receipts: list[CoverageReceipt],
) -> None:
    """Only the category sourced from B is re-read below the main cursor."""
    coverage = build_partition_coverage(R1_RENEWAL, receipts)
    assert coverage is not None
    assert coverage.replication_key_value == T_1800

    backfills = [rng for rng in coverage.residual_ranges if rng.reason == "backfill"]
    assert len(backfills) == 1
    backfill = backfills[0]
    assert backfill.start == T_1700
    assert backfill.end == T_1800
    assert backfill.include_start is False
    assert backfill.categories == ("renewal",)


def test_fully_confirmed_boundary_is_not_reread(
    receipts: list[CoverageReceipt],
) -> None:
    """A category that A completed at 18:00 does not need a boundary re-read."""
    annual = build_partition_coverage(R1_ANNUAL, receipts)
    assert annual is not None
    partial = [
        rng for rng in annual.residual_ranges if rng.reason == "partial-boundary"
    ]
    assert len(partial) == 1
    assert partial[0].start == T_1800
    assert partial[0].confirmed_keys == ("contract-1", "contract-2")


def test_partial_boundary_excludes_proven_same_second_keys(
    receipts: list[CoverageReceipt],
) -> None:
    """Proven keys at the shared second are skipped; the rest of the second is not."""
    coverage = build_partition_coverage(R1_ANNUAL, receipts)
    assert coverage is not None

    def belongs(record: dict) -> bool:
        return coverage.contains(record, ("id",))

    assert not belongs({"id": "contract-1", UPDATED_AT: T_1800})
    assert belongs({"id": "contract-3", UPDATED_AT: T_1800})
    assert belongs({"id": "contract-4", UPDATED_AT: T_1800})


def test_apply_preserves_legacy_partitions(
    legacy_state: dict,
    receipts: list[CoverageReceipt],
) -> None:
    """Applying a handoff must leave the old grouping byte-for-byte intact."""
    stream_state = legacy_state["bookmarks"]["contracts"]
    before = copy.deepcopy(stream_state["partitions"])

    CoverageHandoff(stream_name="contracts", receipts=receipts).apply(stream_state)

    assert stream_state["partitions"][: len(before)] == before
    assert read_partition_coverage(stream_state, A) is None
    assert read_partition_coverage(stream_state, B) is None


def test_switch_back_reads_both_legacy_progresses(
    legacy_state: dict,
    receipts: list[CoverageReceipt],
) -> None:
    """Toggling layouts leaves each old partition's progress readable."""
    stream_state = legacy_state["bookmarks"]["contracts"]
    handoff = CoverageHandoff(stream_name="contracts", receipts=receipts)
    handoff.apply(stream_state)

    stream_state["bookmarks"] = {}  # simulate reading the old config again
    reloaded = legacy_state["bookmarks"]["contracts"]

    a_state = next(p for p in reloaded["partitions"] if p["context"] == A)
    b_state = next(p for p in reloaded["partitions"] if p["context"] == B)
    assert a_state["replication_key_value"] == T_1800
    assert b_state["replication_key_value"] == T_1700
    assert read_partition_coverage(reloaded, R1_ANNUAL) is not None


def test_intermediate_same_second_progress_is_additive(
    legacy_state: dict,
    receipts: list[CoverageReceipt],
) -> None:
    """Writing one same-second key adds no bookmark and does not advance the cursor."""
    stream_state = legacy_state["bookmarks"]["contracts"]
    CoverageHandoff(stream_name="contracts", receipts=receipts).apply(stream_state)

    before = read_partition_coverage(stream_state, R1_ANNUAL)
    assert before is not None

    assert record_runtime_key(
        stream_state,
        R1_ANNUAL,
        replication_key_value=T_1800,
        key="contract-3",
    )
    after = read_partition_coverage(stream_state, R1_ANNUAL)
    assert after is not None
    assert after.replication_key_value == before.replication_key_value
    assert after.confirmed_keys_at(T_1800) == (
        *before.confirmed_keys_at(T_1800),
        "contract-3",
    )
    assert len(stream_state["partitions"]) == len(
        legacy_state["bookmarks"]["contracts"]["partitions"],
    )


def test_consuming_ranges_keeps_evidence(
    legacy_state: dict,
    receipts: list[CoverageReceipt],
) -> None:
    """Completing the local ranges drops them but keeps confirmed keys."""
    stream_state = legacy_state["bookmarks"]["contracts"]
    CoverageHandoff(stream_name="contracts", receipts=receipts).apply(stream_state)

    update_partition_coverage(stream_state, R1_RENEWAL, residual_ranges=())
    coverage = read_partition_coverage(stream_state, R1_RENEWAL)
    assert coverage is not None
    assert coverage.is_complete
    assert coverage.confirmed_keys_at(T_1800) == ("contract-1", "contract-2")
    assert coverage.replication_key_value == T_1800


def test_moved_keys_stay_confirmed_with_local_gap(
    receipts: list[CoverageReceipt],
) -> None:
    """Keys moved to R2 remain confirmed while their second is a local range."""
    key_receipts = [
        ConfirmedKeyReceipt(
            key=key,
            replication_key_value=T_1800,
            targets=(R2_ANNUAL,),
            replication_key=UPDATED_AT,
            source_context=A,
            evidence={"source_receipt": "A"},
        )
        for key in ("contract-1", "contract-2")
    ]
    coverage = build_partition_coverage(R2_ANNUAL, receipts, key_receipts)
    assert coverage is not None
    assert coverage.replication_key_value == T_1800
    assert coverage.boundary_complete is False
    assert coverage.confirmed_keys_at(T_1800) == ("contract-1", "contract-2")

    moved = [
        rng
        for rng in coverage.residual_ranges
        if rng.start == T_1800 and "contract-1" in rng.confirmed_keys
    ]
    assert len(moved) == 1
    assert set(moved[0].confirmed_keys) == {"contract-1", "contract-2"}
    assert moved[0].include_start is True

    def belongs(record: dict) -> bool:
        return coverage.contains(record, ("id",))

    assert not belongs({"id": "contract-1", UPDATED_AT: T_1800})
    assert belongs({"id": "contract-3", UPDATED_AT: T_1800})
    # Values below the fully scanned boundary came from A's complete range and
    # do not need to be read again for this category.
    assert not belongs({"id": "contract-4", UPDATED_AT: T_1759})


def test_key_only_receipt_without_base_receipt_is_conservative() -> None:
    """A moved key with no base receipt keeps its second in the residual scope."""
    coverage = build_partition_coverage(
        R2_ANNUAL,
        (),
        (
            ConfirmedKeyReceipt(
                key="contract-1",
                replication_key_value=T_1800,
                targets=(R2_ANNUAL,),
                replication_key=UPDATED_AT,
                source_context=A,
            ),
        ),
    )
    assert coverage is not None
    assert coverage.replication_key_value == T_1800
    assert coverage.confirmed_keys_at(T_1800) == ("contract-1",)
    assert coverage.residual_ranges[0].confirmed_keys == ("contract-1",)


def test_handoff_serializes_and_restores(
    legacy_state: dict,
    receipts: list[CoverageReceipt],
) -> None:
    """Stored receipts and plans survive a JSON round trip."""
    stream_state = legacy_state["bookmarks"]["contracts"]
    handoff = CoverageHandoff(stream_name="contracts", receipts=receipts)
    handoff.apply(stream_state)

    restored = CoverageHandoff.from_state(stream_state, stream_name="contracts")
    assert restored.receipts == handoff.receipts
    assert restored.partition(R1_ANNUAL).to_dict() == handoff.partition(
        R1_ANNUAL,
    ).to_dict()

    legacy = read_legacy_receipts(stream_state, A)
    assert len(legacy) == 1
    assert legacy[0].confirmed_keys_at(T_1800) == ("contract-1", "contract-2")


def test_partial_categories_force_boundary_reread() -> None:
    """A category only partially obtained must re-read the boundary itself."""
    receipt = CoverageReceipt(
        source_context=A,
        targets=(R1_ANNUAL,),
        replication_key=UPDATED_AT,
        fully_scanned=(ScanRange(start=None, end=T_1800, include_end=True),),
        categories=("annual",),
        partial_categories=("renewal",),
    )
    coverage = build_partition_coverage(R1_ANNUAL, (receipt,))
    assert coverage is not None
    assert coverage.residual_ranges[0].start == T_1800
    assert coverage.residual_ranges[0].include_start is True


def test_residual_scope_is_preserved_for_sql_pushdown() -> None:
    """Scoped ranges carry their category scope as a serializable predicate."""
    range_ = ResidualScanRange(
        start=T_1700,
        end=T_1800,
        include_start=False,
        scope={"contract_type": ("renewal",)},
    )
    data = range_.to_dict()
    assert data["scope"] == {"contract_type": ["renewal"]}
    assert ResidualScanRange.from_dict(data).scope == {"contract_type": ("renewal",)}


def test_build_handoff_from_log_receipts(
    receipts: list[CoverageReceipt],
) -> None:
    """Receipt dictionaries parsed from logs can be handed to the SDK directly."""
    handoff = build_handoff_from_logs(
        receipts=[receipt.to_dict() for receipt in receipts],
    )
    assert handoff.partition(R1_ANNUAL).replication_key_value == T_1800
    assert handoff.partition(R1_RENEWAL).replication_key_value == T_1800


def test_build_handoff_requires_replication_key() -> None:
    """A receipt without a replication key is rejected before it can be stored."""
    receipt = CoverageReceipt(source_context=A, targets=(R1_ANNUAL,))
    with pytest.raises(ValueError, match="replication key"):
        build_handoff_from_logs(receipts=[receipt.to_dict()])

