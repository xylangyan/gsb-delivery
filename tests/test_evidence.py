import pytest

from construct import (
    Array, Byte, Check, Const, Struct, this,
    ColdStorage, EvidenceError, EvidenceField, EvidenceFormat,
    EvidenceRelation, EvidenceStore, EvidenceVariant, FetchPlanner,
    StorageBlock,
)


def reel_format(channels):
    n = channels
    layout = Struct(
        "device" / Const(42, Byte),
        "R" / Byte,
        "K" / Array(n, Byte),
        "X0" / Array(n, Byte),
        "Y0" / Array(n, Byte),
        "X1" / Array(n, Byte),
        "Y1" / Array(n, Byte),
        Check(this.R in (0, 1)),
    )
    offsets = {"device": [0], "R": [1]}
    base = 2
    for name in ("K", "X0", "Y0", "X1", "Y1"):
        offsets[name] = [base + i for i in range(n)]
        base += n
    binary = (0, 1)
    fields = [
        EvidenceField("device", offsets["device"], range(256), Byte),
        EvidenceField("R", offsets["R"], binary, Byte),
        EvidenceField("K", offsets["K"], binary, Byte, array=True),
        EvidenceField("X0", offsets["X0"], binary, Byte, array=True),
        EvidenceField("Y0", offsets["Y0"], binary, Byte, array=True),
        EvidenceField("X1", offsets["X1"], binary, Byte, array=True),
        EvidenceField("Y1", offsets["Y1"], binary, Byte, array=True),
    ]
    variant_a = EvidenceVariant("A", [
        EvidenceRelation("X0", "==", "K", this.R == 0, ("R",)),
        EvidenceRelation("Y0", "==", "K", this.R == 0, ("R",)),
        EvidenceRelation("X1", "==", "K", this.R == 1, ("R",)),
        EvidenceRelation("Y1", "==", "K", this.R == 1, ("R",)),
    ])
    variant_b = EvidenceVariant("B", [
        EvidenceRelation("X0", "==", "K", this.R == 0, ("R",)),
        EvidenceRelation("Y0", "!=", "K", this.R == 0, ("R",)),
        EvidenceRelation("X1", "==", "K", this.R == 1, ("R",)),
        EvidenceRelation("Y1", "!=", "K", this.R == 1, ("R",)),
    ])
    format = EvidenceFormat("reel", layout, fields, [variant_a, variant_b])
    return format, offsets


def reel_blocks(offsets, channels, closed=()):
    blocks = [StorageBlock("R", offsets["R"][0], offsets["R"][0] + 1, 1)]
    for name in ("K", "X0", "Y0", "X1", "Y1"):
        start = offsets[name][0]
        blocks.append(StorageBlock(
            name, start, start + channels, 2,
            available=name not in closed))
    return blocks


def single_store(closed=("K",)):
    format, offsets = reel_format(1)
    data = bytes([42, 0, 1, 0, 1, 0, 0])
    storage = ColdStorage(data, reel_blocks(offsets, 1, closed))
    store = EvidenceStore(format, storage)
    store.observe("device", 42)
    return format, offsets, storage, store


def test_worst_case_fee_and_first_block():
    _, _, _, store = single_store()
    planner = FetchPlanner(store)
    assert planner.worst_case_fee() == 5
    assert planner.recommend().name == "R"
    assert "K" not in [block.name for block in planner.relevant_blocks()]


def test_individual_regions_stay_ambiguous():
    _, _, _, store = single_store()
    store.fetch("R")
    store.fetch("X0")
    assert store.possible_variants() == ["A", "B"]

    _, _, _, other = single_store()
    other.fetch("R")
    other.fetch("Y0")
    assert other.possible_variants() == ["A", "B"]


def test_combined_readout_confirms_b_with_evidence_offsets():
    format, offsets, _, store = single_store()
    store.fetch("R")
    store.fetch("X0")
    store.fetch("Y0")
    verdicts = store.evaluate_variants()
    assert verdicts["B"].confirmed
    assert not verdicts["A"].possible
    # A is ruled out transitively through the unread K, so no single
    # observed relation fails outright and the relations stay undecided
    assert verdicts["A"].failures == ()
    assert verdicts["A"].undecided
    assert store.possible_variants() == ["B"]
    assert store.support("X0[0]") == (offsets["X0"][0],)
    assert store.support("Y0[0]") == (offsets["Y0"][0],)
    assert store.verdict_support("B") == (
        offsets["R"][0], offsets["X0"][0], offsets["Y0"][0])
    assert store.failure_evidence("A") == (
        offsets["X0"][0], offsets["Y0"][0])


def test_confirmed_fields_only_hold_read_bytes():
    _, offsets, _, store = single_store()
    store.fetch("R")
    store.fetch("X0")
    confirmed = store.confirmed_fields()
    assert set(confirmed) == {"device", "R", "X0[0]"}
    assert confirmed["X0[0]"].value == 0
    assert confirmed["X0[0]"].offsets == (offsets["X0"][0],)


def test_signoff_infers_calibration_and_audits():
    _, _, _, store = single_store()
    for name in ("R", "X0", "Y0"):
        store.fetch(name)
    signoff = store.signoff("B")
    assert signoff.observed["R"] == 0
    assert signoff.inferred == {"K[0]": 0}
    assert store.audit_signoff(signoff).still_holds


def test_construct_roundtrip_uses_same_bytes():
    format, _, _, store = single_store()
    for name in ("R", "X0", "Y0"):
        store.fetch(name)
    data, obj = store.completion("B")
    assert format.construct.parse(data) == obj
    parsed = store.parse_completion("B")
    assert parsed.device == 42
    assert parsed.K == [0]
    assert parsed.X0 == [0]
    assert parsed.Y0 == [1]
    # the spare pair is unconstrained, so it is not a forced value
    assert set(store.forced_values("B")) == {"K[0]"}


def test_late_replica_conflicts_but_signed_conclusion_holds():
    _, _, storage, store = single_store()
    for name in ("R", "X0", "Y0"):
        store.fetch(name)
    signoff = store.signoff("B")
    storage.block("K").available = True
    store.fetch("K")
    conflicts = store.conflicts()
    assert len(conflicts) == 1
    assert conflicts[0].field == "K[0]"
    assert conflicts[0].signed == 0 and conflicts[0].current == 1
    assert conflicts[0].inferred
    assert store.audit_signoff(signoff).still_holds
    assert store.possible_variants() == []
    assert store.failure_evidence("B")
    assert store.failure_evidence("A")


def test_closed_and_unknown_blocks_refused():
    _, _, _, store = single_store(closed=("K",))
    with pytest.raises(EvidenceError):
        store.fetch("K")
    with pytest.raises(EvidenceError):
        store.fetch("no-such-block")
    thinned = ColdStorage(
        storage_data(store),
        [block for block in store.storage.blocks if block.name in ("R",)])
    store2 = EvidenceStore(store.format, thinned)
    planner = FetchPlanner(store2)
    assert planner.recommend().name == "R"
    store2.fetch("R")
    # no region block is authorized, so the question cannot be settled
    assert FetchPlanner(store2).recommend() is None
    assert FetchPlanner(store2).worst_case_fee() == 0


def storage_data(store):
    return store.storage.data


def test_illegal_and_duplicate_bytes_rejected():
    format, offsets = reel_format(1)
    bad = ColdStorage(bytes([42, 0, 0, 9, 0, 0, 0]),
                      reel_blocks(offsets, 1))
    with pytest.raises(EvidenceError):
        EvidenceStore(format, bad).fetch("X0")

    good = ColdStorage(bytes([42, 0, 0, 0, 0, 0, 0]),
                       reel_blocks(offsets, 1))
    store = EvidenceStore(format, good)
    store.observe("X0[0]", 1)
    with pytest.raises(EvidenceError):
        store.fetch("X0")


def test_variant_a_with_r_one_uses_selected_pair():
    format, offsets = reel_format(1)
    # R=1, K=0, spare X0/Y1 arbitrary, selected X1=Y1=K=0 (standard A)
    data = bytes([42, 1, 0, 1, 1, 0, 0])
    store = EvidenceStore(
        format, ColdStorage(data, reel_blocks(offsets, 1, closed=("K",))))
    store.observe("device", 42)
    store.fetch("R")
    store.fetch("X0")
    store.fetch("Y0")
    assert store.possible_variants() == ["A", "B"]
    store.fetch("X1")
    store.fetch("Y1")
    assert store.possible_variants() == ["A"]
    assert store.signoff("A").inferred == {"K[0]": 0}


def test_64_channel_reel(tmp_path):
    n = 64
    format, offsets = reel_format(n)
    calibration = [i % 2 for i in range(n)]
    x0 = list(calibration)
    y0 = [1 - k for k in calibration]
    x1 = [0] * n
    y1 = [1] * n
    data = bytes([42, 0] + calibration + x0 + y0 + x1 + y1)
    storage = ColdStorage(data, reel_blocks(offsets, n, closed=("K",)))
    store = EvidenceStore(format, storage)
    store.observe("device", 42)
    planner = FetchPlanner(store)
    assert planner.worst_case_fee() == 5
    assert planner.recommend().name == "R"

    store.fetch("R")
    assert FetchPlanner(store).recommend().name in ("X0", "Y0", "X1", "Y1")
    store.fetch("X0")
    assert store.possible_variants() == ["A", "B"]
    assert FetchPlanner(store).worst_case_fee() == 2
    store.fetch("Y0")
    assert store.possible_variants() == ["B"]

    confirmed = store.confirmed_fields()
    assert len(confirmed) == 2 + 2 * n
    parsed = store.parse_completion("B")
    assert list(parsed.X0) == x0
    assert list(parsed.Y0) == y0
    assert list(parsed.K) == calibration

    # overlapping block keeps evidence but charges again
    overlap = StorageBlock("rescue", offsets["X0"][0],
                           offsets["X0"][-1] + 1, 2)
    storage.blocks.append(overlap)
    spent = store.spent
    store.fetch("rescue")
    assert store.spent == spent + 2
    assert store.confirmed_fields()["X0[7]"].value == x0[7]

    # a contradicting replica arrives for the still-closed K region
    signoff = store.signoff("B")
    flipped = bytearray(data)
    for i in range(n):
        flipped[offsets["K"][i]] = 1 - calibration[i]
    store.storage = ColdStorage(bytes(flipped), storage.blocks)
    store.storage.block("K").available = True
    store.fetch("K")
    assert len(store.conflicts()) == n
    assert store.audit_signoff(signoff).still_holds
    assert store.possible_variants() == []


def test_64_channel_unauthorized_range_not_readable():
    n = 64
    format, offsets = reel_format(n)
    data = bytes(format.layout_size())
    thin_blocks = [block for block in reel_blocks(offsets, n)
                   if block.name in ("R", "X0", "Y0")]
    store = EvidenceStore(format, ColdStorage(data, thin_blocks))
    store.observe("device", 42)
    planner = FetchPlanner(store)
    assert "K" not in [block.name for block in planner.relevant_blocks()]
    for name in ("R", "X0", "Y0"):
        store.fetch(name)
    assert FetchPlanner(store).recommend() is None
