"""题目小卷：同一秒、设备 S/T/U 的 Timestamp 分包演示与复核。"""

import os

import umsgpack

from batch_planner import (
    InstrumentRecord,
    LegacyKeyCollision,
    plan_batch,
    read_legacy,
    read_precise,
    verify_plan,
)

SAME_SECOND = 1_700_000_000


def build_records():
    # 源顺序即首次出现顺序：r1..r6，全部为可正常读取的 64 位 Timestamp。
    return [
        InstrumentRecord("r1", "S", SAME_SECOND, 100, {"v": 1}),
        InstrumentRecord("r2", "T", SAME_SECOND, 100, {"v": 2}),
        InstrumentRecord("r3", "S", SAME_SECOND, 200, {"v": 3}),
        InstrumentRecord("r4", "U", SAME_SECOND, 100, {"v": 4}),
        InstrumentRecord("r5", "T", SAME_SECOND, 200, {"v": 5}),
        InstrumentRecord("r6", "U", SAME_SECOND, 200, {"v": 6}),
    ]


def show(title, plan):
    print("=" * 72)
    print(title)
    print("-" * 72)
    print("最少包数: {:d}".format(plan.package_count))
    for package_no, pkg in enumerate(plan.packages, start=1):
        ids = [r.id for r in pkg]
        keys = sorted({(r.device, str(r.legacy_datetime.time())) for r in pkg})
        print("  包{:d}: {!r:18} 老仓键={}".format(package_no, ids, keys))
    print("  记录 -> 包: {}".format(
        {rid: plan.record_package[rid] for rid in plan.record_package}))
    print("  签收组 -> 包: {}".format(plan.group_package))
    for line in verify_plan(plan):
        print("  复核: {}".format(line))


def main():
    records = build_records()

    print("# 读口差异核对（同设备 S 的两条，老入口落到同一微秒）")
    for record in records:
        legacy = read_legacy(record.blob)
        precise = read_precise(record.blob)
        print("  {id} {dev}: 原64位ext={ext} 精确ns={ns:3d} 老仓datetime={dt} 宽度={w}".format(
            id=record.id, dev=record.device,
            ext=record.ts_ext.data.hex(), ns=precise["ts"].nanos,
            dt=legacy["ts"].time(), w=precise["ts"].width))
    s_key = {r.legacy_key for r in records if r.device == "S"}
    print("  S 两条的老仓键数量: {:d}（精确目录按纳秒可区分: {}）".format(
        len(s_key), len({(r.device, r.seconds, r.nanos) for r in records
                         if r.device == "S"})))

    signoffs = [
        ["r1", "r2"],          # 第一组：S、T 各一条，纳秒 100
        ["r3", "r4"],          # 第二组：S 在 200、U 在 100
        ["r5", "r6"],          # 第三组：T、U 各一条在 200
    ]

    plan_all = plan_batch(records, signoffs)
    show("场景 A：全批三个签收组 -> 必须各用一包", plan_all)
    assert plan_all.package_count == 3

    # 显式构造“同一设备两条”的两包场景（题目：只取任意一台的两条）。
    s_only = [r for r in records if r.device == "S"]
    plan_s = plan_batch(s_only, [])
    show("场景 B：只取设备 S 的两条（无签收，老仓同键必须分包，两包足够）", plan_s)
    assert plan_s.package_count == 2

    plan_relaxed = plan_batch(records, signoffs[:2])
    show("场景 C：撤掉第三组同包签收，两条各自放进不与同设备相撞的原包", plan_relaxed)
    assert plan_relaxed.package_count == 2
    assert plan_relaxed.record_package["r5"] != plan_relaxed.record_package["r2"]
    assert plan_relaxed.record_package["r6"] != plan_relaxed.record_package["r4"]

    print("=" * 72)
    print("场景 D：签收把碰同一老仓键的两条锁进同组 -> 整批不出包")
    print("-" * 72)
    try:
        plan_batch(records, signoffs + [["r1", "r3"]])
    except LegacyKeyCollision as collision:
        for key, id_a, id_b, frame_a, frame_b, chain in collision.evidences:
            print("  碰撞老仓键: {!r}".format(key))
            print("  原记录: {!r} <-> {!r}".format(id_a, id_b))
            print("  可查证原扩展帧: {} <-> {}".format(frame_a.hex(), frame_b.hex()))
            print("  连接签收单(组号链): {!r}".format(chain))
    else:
        raise AssertionError("expected LegacyKeyCollision")

    print("=" * 72)
    print("场景 E：原始不同宽度但同一时刻，不得按 repack(datetime) 相等去重/改纳秒")
    print("-" * 72)
    wide_records = [
        InstrumentRecord("w8", "S", SAME_SECOND, 123_456_789, {"v": 7}, width=8),
        InstrumentRecord("w12", "S", SAME_SECOND, 123_456_789, {"v": 8}, width=12),
    ]
    for record in wide_records:
        repacked = umsgpack.packb(umsgpack.unpackb(record.blob))
        repacked_ts = umsgpack.packb(umsgpack.unpackb(record.blob)["ts"])
        precise = read_precise(record.blob)
        original_ts_frame = b"\xd7\xff" + record.ts_ext.data if record.width == 8 \
            else b"\xc7\x0c\xff" + record.ts_ext.data
        print("  {id}: 原Timestamp帧={frame} 宽度={w} 精确ns={ns}".format(
            id=record.id, frame=original_ts_frame.hex(),
            w=precise["ts"].width, ns=precise["ts"].nanos))
        print("        repack(datetime)帧={rp} 与原帧不同={diff}，原条目不合并、纳秒不改".format(
            rp=repacked_ts.hex(), diff=repacked_ts != original_ts_frame))
        assert precise["ts"].data == record.ts_ext.data
        assert repacked != record.blob or repacked_ts != original_ts_frame
    plan_wide = plan_batch(wide_records, [])
    show("场景 E：同设备同时刻（不同宽度）老仓同键 -> 仍是两包", plan_wide)
    assert plan_wide.package_count == 2

    print("=" * 72)
    print("落盘重开：场景 A 的包写入 out/ 后用流式旧入口 umsgpack.unpack 重开")
    print("-" * 72)
    output_dir = os.path.join(os.path.dirname(__file__), "out")
    os.makedirs(output_dir, exist_ok=True)
    for package_no, blob in enumerate(plan_all.package_blobs, start=1):
        path = os.path.join(output_dir, "package_{:d}.msgpack".format(package_no))
        with open(path, "wb") as fp:
            fp.write(blob)
        with open(path, "rb") as fp:
            reopened = umsgpack.unpack(fp)
        ids = [item["id"] for item in reopened]
        print("  {} -> 流式重开记录 {!r}, 老仓 ts 均为 datetime: {}".format(
            os.path.relpath(path, os.path.dirname(__file__)), ids,
            all(hasattr(item["ts"], "year") for item in reopened)))
        assert ids == [r.id for r in plan_all.packages[package_no - 1]]

    print("=" * 72)
    print("全部场景通过。")


if __name__ == "__main__":
    main()
