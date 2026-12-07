import datetime
import itertools
import random

import pytest
import umsgpack

from batch_planner import (
    InstrumentRecord,
    LegacyKeyCollision,
    RawTimestamp,
    _DSU,
    parse_timestamp_ext,
    plan_batch,
    read_legacy,
    read_precise,
    serialize_package,
    timestamp_ext_data,
    timestamp_ext_frame,
    verify_plan,
)

SAME_SECOND = 1_700_000_000


def make_record(record_id, device="S", second=SAME_SECOND, nanos=100,
                payload=None, width=8):
    return InstrumentRecord(record_id, device, second, nanos,
                            {"v": record_id} if payload is None else payload,
                            width=width)


##############################################################################
# Timestamp 原扩展
##############################################################################


def test_timestamp_ext_widths_roundtrip():
    cases = [
        (SAME_SECOND, 0, 4),
        (SAME_SECOND, 100, 8),
        (SAME_SECOND, 999_999_999, 8),
        (0, 0, 8),
        (-1, 123_456_789, 12),
        (-2 ** 63, 1, 12),
    ]
    for seconds, nanos, width in cases:
        data = timestamp_ext_data(seconds, nanos, width)
        assert len(data) == width
        assert parse_timestamp_ext(data) == (seconds, nanos)


def test_64bit_timestamp_matches_spec_encoding():
    data = timestamp_ext_data(SAME_SECOND, 100, 8)
    assert data == b"\x00\x00\x01\x90\x65\x53\xf1\x00"
    assert parse_timestamp_ext(data) == (SAME_SECOND, 100)


def test_timestamp_ext_frame_headers_for_every_width():
    narrow = make_record("a", nanos=0, width=4)
    medium = make_record("b", nanos=100, width=8)
    wide = make_record("c", second=-1, nanos=100, width=12)
    assert timestamp_ext_frame(narrow)[:2] == b"\xd6\xff"
    assert timestamp_ext_frame(medium)[:2] == b"\xd7\xff"
    frame = timestamp_ext_frame(wide)
    assert frame[:3] == b"\xc7\x0c\xff"
    assert frame[3:] == wide.ts_ext.data
    # 完整帧本身可被普通入口读成 datetime，也可被精确入口收回原扩展。
    assert isinstance(umsgpack.unpackb(frame), datetime.datetime)
    assert read_precise(wide.blob)["ts"].data == frame[3:]


def test_invalid_timestamp_arguments():
    with pytest.raises(ValueError):
        timestamp_ext_data(SAME_SECOND, 1_000_000_000, 8)
    with pytest.raises(ValueError):
        timestamp_ext_data(-1, 0, 4)
    with pytest.raises(ValueError):
        timestamp_ext_data(2 ** 34, 0, 8)
    with pytest.raises(ValueError):
        timestamp_ext_data(SAME_SECOND, 0, 7)


def test_legacy_port_truncates_nanos_to_microseconds():
    record = make_record("r1", nanos=200)
    legacy = read_legacy(record.blob)
    precise = read_precise(record.blob)
    assert isinstance(legacy["ts"], datetime.datetime)
    assert legacy["ts"].microsecond == 0
    assert isinstance(precise["ts"], RawTimestamp)
    assert precise["ts"].nanos == 200
    assert precise["ts"].width == 8
    assert precise["ts"].seconds == SAME_SECOND


def test_two_nanosecond_values_share_one_legacy_key():
    r100 = make_record("a", nanos=100)
    r200 = make_record("b", nanos=200)
    assert r100.legacy_key == r200.legacy_key
    precise_a = read_precise(r100.blob)["ts"]
    precise_b = read_precise(r200.blob)["ts"]
    assert precise_a.nanos != precise_b.nanos
    assert precise_a.data != precise_b.data


##############################################################################
# 小卷场景
##############################################################################


def small_records():
    return [
        make_record("r1", "S", nanos=100),
        make_record("r2", "T", nanos=100),
        make_record("r3", "S", nanos=200),
        make_record("r4", "U", nanos=100),
        make_record("r5", "T", nanos=200),
        make_record("r6", "U", nanos=200),
    ]


SIGNOFFS = [["r1", "r2"], ["r3", "r4"], ["r5", "r6"]]


def test_scenario_a_three_signoffs_need_three_packages():
    plan = plan_batch(small_records(), SIGNOFFS)
    assert plan.package_count == 3
    assert plan.group_package == {1: 1, 2: 2, 3: 3}
    assert plan.record_package == {
        "r1": 1, "r2": 1, "r3": 2, "r4": 2, "r5": 3, "r6": 3}
    for pkg in plan.packages:
        ids = [r.id for r in pkg]
        assert ids == sorted(ids, key=lambda rid: int(rid[1:]))
    verify_plan(plan)


def test_scenario_b_one_device_two_records_need_two_packages():
    records = [r for r in small_records() if r.device == "S"]
    plan = plan_batch(records, [])
    assert plan.package_count == 2
    assert [r.id for r in plan.packages[0]] == ["r1"]
    assert [r.id for r in plan.packages[1]] == ["r3"]
    verify_plan(plan)


def test_scenario_c_dropping_third_signoff_allows_two_packages():
    plan = plan_batch(small_records(), SIGNOFFS[:2])
    assert plan.package_count == 2
    assert plan.record_package["r5"] != plan.record_package["r2"]
    assert plan.record_package["r6"] != plan.record_package["r4"]
    assert plan.record_package["r1"] == plan.record_package["r2"]
    assert plan.record_package["r3"] == plan.record_package["r4"]
    verify_plan(plan)


def test_scenario_d_signoff_locks_colliding_records_aborts_batch():
    with pytest.raises(LegacyKeyCollision) as excinfo:
        plan_batch(small_records(), SIGNOFFS + [["r1", "r3"]])
    evidences = excinfo.value.evidences
    assert len(evidences) == 1
    key, id_a, id_b, frame_a, frame_b, chain = evidences[0]
    assert key[0] == "S"
    assert {id_a, id_b} == {"r1", "r3"}
    assert chain == [4]
    records_by_id = {r.id: r for r in small_records()}
    assert frame_a == timestamp_ext_frame(records_by_id[id_a])
    assert frame_b == timestamp_ext_frame(records_by_id[id_b])
    assert frame_a[:2] == frame_b[:2] == b"\xd7\xff"


def test_collision_chain_through_overlapping_signoffs():
    records = small_records()
    # r1 与 r3 碰同一老仓键；两张重叠签收单 r1-r2、r2-r3 把它们锁进同一组。
    with pytest.raises(LegacyKeyCollision) as excinfo:
        plan_batch(records, [["r1", "r2"], ["r2", "r3"]])
    key, id_a, id_b, frame_a, frame_b, chain = excinfo.value.evidences[0]
    assert {id_a, id_b} == {"r1", "r3"}
    assert chain == [1, 2]
    records_by_id = {r.id: r for r in records}
    assert frame_a == timestamp_ext_frame(records_by_id[id_a])
    assert frame_b == timestamp_ext_frame(records_by_id[id_b])


def test_scenario_e_different_widths_same_instant_never_merged():
    w8 = make_record("w8", nanos=123_456_789, width=8)
    w12 = make_record("w12", nanos=123_456_789, width=12)
    assert w8.legacy_key == w12.legacy_key
    repacked_8 = umsgpack.packb(umsgpack.unpackb(w8.blob)["ts"])
    repacked_12 = umsgpack.packb(umsgpack.unpackb(w12.blob)["ts"])
    assert repacked_8 == repacked_12
    assert repacked_12 != b"\xc7\x0c\xff" + w12.ts_ext.data

    plan = plan_batch([w8, w12], [])
    assert plan.package_count == 2
    for package_no, blob in enumerate(plan.package_blobs):
        precise = read_precise(blob)[0]["ts"]
        original = plan.packages[package_no][0]
        assert precise.data == original.ts_ext.data
        assert precise.width == original.width
    verify_plan(plan)


##############################################################################
# 编号规则与包内顺序
##############################################################################


def test_package_numbering_and_lexicographic_tie_break():
    # 仅 r1、r3 碰同一老仓键；最省为 2 包，字典序最小序列为 1,1,2,1。
    records = [
        make_record("r1", "S", nanos=100),
        make_record("r2", "T", nanos=100),
        make_record("r3", "S", nanos=200),
        make_record("r4", "U", nanos=100),
    ]
    plan = plan_batch(records, [])
    assert plan.package_count == 2
    sequence = [plan.record_package[r.id] for r in records]
    assert sequence == [1, 1, 2, 1]
    first_positions = [
        min(i for i, r in enumerate(records)
            if plan.record_package[r.id] == package_no)
        for package_no in (1, 2)
    ]
    assert first_positions == sorted(first_positions)


def test_records_stay_in_source_order_inside_package():
    records = [
        make_record("r1", "S", nanos=100),
        make_record("r2", "S", nanos=100),
        make_record("r3", "T", nanos=100),
    ]
    # r1、r2 同键分包；r3 与两者都不撞，字典序最小应与 r1 同包。
    plan = plan_batch(records, [])
    assert plan.package_count == 2
    assert [r.id for r in plan.packages[0]] == ["r1", "r3"]
    assert [r.id for r in plan.packages[1]] == ["r2"]


def test_empty_batch_and_single_record():
    empty = plan_batch([], [])
    assert empty.package_count == 0
    assert empty.package_blobs == []

    single = plan_batch([make_record("only")], [])
    assert single.package_count == 1
    assert read_legacy(single.package_blobs[0])[0]["id"] == "only"


##############################################################################
# 落盘与流式旧入口
##############################################################################


def test_stream_reopen_with_plain_unpack(tmp_path):
    plan = plan_batch(small_records(), SIGNOFFS)
    for package_no, blob in enumerate(plan.package_blobs, start=1):
        path = tmp_path / "package_{:d}.msgpack".format(package_no)
        path.write_bytes(blob)
        with open(str(path), "rb") as fp:
            reopened = umsgpack.unpack(fp)
        assert [item["id"] for item in reopened] == [
            r.id for r in plan.packages[package_no - 1]]
        assert all(isinstance(item["ts"], datetime.datetime) for item in reopened)


def test_precise_port_uses_native_ext_handler():
    record = make_record("r1", nanos=42)
    result = umsgpack.unpackb(
        record.blob,
        ext_handlers={-1: lambda ext: RawTimestamp(ext.data)})
    assert result["ts"] == RawTimestamp(record.ts_ext.data)


##############################################################################
# 暴力最优性核对
##############################################################################


def brute_force_min_packages(records, signoffs):
    n = len(records)
    index_of = {r.id: i for i, r in enumerate(records)}
    dsu = _DSU(n)
    for group in signoffs:
        members = [index_of[rid] for rid in group]
        for other in members[1:]:
            dsu.union(members[0], other)

    roots = sorted({dsu.find(i) for i in range(n)})
    comp_of = {root: idx for idx, root in enumerate(roots)}
    edges = set()
    buckets = {}
    for pos, record in enumerate(records):
        buckets.setdefault(record.legacy_key, []).append(pos)
    for members in buckets.values():
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                ca, cb = comp_of[dsu.find(a)], comp_of[dsu.find(b)]
                if ca != cb:
                    edges.add((min(ca, cb), max(ca, cb)))

    component_count = len(roots)
    record_component = [comp_of[dsu.find(i)] for i in range(n)]
    best = None
    for k in range(1, component_count + 1):
        for assignment in itertools.product(range(k), repeat=component_count):
            if any(assignment[a] == assignment[b] for a, b in edges):
                continue
            # 按颜色首次出现顺序规范化包号，再展开为每条记录的包号序列。
            rename = {}
            sequence = []
            for component in record_component:
                color = assignment[component]
                if color not in rename:
                    rename[color] = len(rename) + 1
                sequence.append(rename[color])
            candidate = (k, tuple(sequence))
            if best is None or candidate < best:
                best = candidate
        if best is not None and best[0] == k:
            return best
    return best


def _random_instance(rng):
    n = rng.randint(1, 7)
    records = []
    for i in range(n):
        records.append(make_record(
            "r{:d}".format(i),
            device=rng.choice(["S", "T", "U"]),
            nanos=rng.choice([0, 100, 200, 999_999_999]),
        ))
    signoffs = []
    if n >= 2:
        for _ in range(rng.randint(0, 3)):
            size = rng.randint(2, min(3, n))
            signoffs.append(rng.sample([r.id for r in records], size))
    return records, signoffs


def test_random_small_batches_match_brute_force():
    rng = random.Random(20261208)
    checked = 0
    for _ in range(300):
        records, signoffs = _random_instance(rng)
        try:
            plan = plan_batch(records, signoffs)
        except LegacyKeyCollision as collision:
            index_of = {r.id: i for i, r in enumerate(records)}
            dsu = _DSU(len(records))
            for group in signoffs:
                members = [index_of[rid] for rid in group]
                for other in members[1:]:
                    dsu.union(members[0], other)
            for key, id_a, id_b, _fa, _fb, _chain in collision.evidences:
                a = index_of[id_a]
                b = index_of[id_b]
                assert records[a].legacy_key == records[b].legacy_key == key
                assert dsu.find(a) == dsu.find(b)
            continue
        assert plan.package_count == brute_force_min_packages(records, signoffs)[0]
        expected_k, expected_sequence = brute_force_min_packages(records, signoffs)
        actual_sequence = tuple(plan.record_package[r.id] for r in records)
        assert actual_sequence == expected_sequence
        verify_plan(plan)
        checked += 1
    assert checked > 100


def test_long_batch_with_many_duplicate_keys():
    rng = random.Random(4242)
    records = [
        make_record(
            "r{:04d}".format(i),
            device=rng.choice(["S", "T", "U", "V"]),
            nanos=rng.choice([100, 200, 300]),
        )
        for i in range(200)
    ]
    signoffs = []
    ids = [r.id for r in records]
    for _ in range(25):
        a, b = rng.sample(range(len(ids)), 2)
        signoffs.append([ids[a], ids[b]])

    try:
        plan = plan_batch(records, signoffs)
    except LegacyKeyCollision:
        return

    verify_plan(plan)
    largest_bucket = max(
        sum(1 for r in records if r.legacy_key == key)
        for key in {r.legacy_key for r in records})
    assert plan.package_count >= largest_bucket
    for blob in plan.package_blobs:
        assert isinstance(read_legacy(blob), list)
        assert isinstance(read_precise(blob), list)


def test_identical_display_content_distinct_ids_still_count_separately():
    a = make_record("id-A", "S", nanos=100, payload={"same": True})
    b = make_record("id-B", "S", nanos=100, payload={"same": True})
    # 时间戳扩展字节相同、正文相同，但原编号不同：老仓键相同，必须各算一条。
    assert a.ts_ext.data == b.ts_ext.data
    assert a.legacy_key == b.legacy_key
    plan = plan_batch([a, b], [])
    assert plan.package_count == 2
    reopened_ids = [
        read_legacy(blob)[0]["id"] for blob in plan.package_blobs]
    assert sorted(reopened_ids) == ["id-A", "id-B"]
    verify_plan(plan)


def test_serialize_package_preserves_original_ext_bytes():
    r1 = make_record("r1", "S", nanos=100)
    r2 = make_record("r2", "T", nanos=100)
    blob = serialize_package([r1, r2])
    precise = read_precise(blob)
    assert precise[0]["ts"].data == r1.ts_ext.data
    assert precise[1]["ts"].data == r2.ts_ext.data
    assert blob == umsgpack.packb([r1.body, r2.body])
