"""MX 分包签单引擎：e8m0mxfp 倍率头 + mxint 点字节，原生 bitstring 重开校验。"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from itertools import product, combinations

from bitstring import BitArray, Bits, Reader

F = Fraction

# ---------- 原生两种 bitstring 类型的封装（普通 bitstring 写法照旧） ----------

def e8m0_byte(scale: int) -> int:
    return BitArray(e8m0mxfp=float(scale)).uint


def mxint_native_byte(value: Fraction, scale: int) -> int:
    """普通写法：库里唯一的规范编码（原值不可表示时原生舍入/饱和）。"""
    return BitArray(mxint=float(value / scale)).uint


def mxint_readback(byte: int, scale: int) -> Fraction:
    """原生重开：mxint 字节读值再乘 e8m0 倍率。"""
    m = Bits(uint=byte, length=8).mxint
    return Fraction(m).limit_denominator(10_000) * scale


# ---------- 规格 ----------

@dataclass
class Point:
    name: str
    value: Fraction
    tol: Fraction = Fraction(0)          # 0 表示须精确
    extras: dict[int, list[int]] = field(default_factory=dict)  # 签单另列获准字节


@dataclass
class Spec:
    points: list[Point]
    scales: list[int]
    scale_cost: dict[int, int]
    capacity: int
    seams: list[int]                     # 允许切包的原点序号（在该点之后）
    required_seams: list[int] = field(default_factory=list)
    fixed_scales: list[int] | None = None
    strict_lt: list[tuple[int, int]] = field(default_factory=list)
    ref_equal: list[tuple[int, int]] = field(default_factory=list)
    locked_bytes: dict[int, int] = field(default_factory=dict)
    raw_checks: list[tuple[int, str, int, str]] = field(default_factory=list)
    # (点, 'first'/'last', 另一点, 'first'/'last') 原码必须相同


@dataclass
class Packet:
    scale: int
    rows: list[tuple[int, int, Fraction]]  # (发生号, 字节, 实读值)


# ---------- 候选字节（每点每倍率只重开一次，区间不重复编码） ----------

def candidate_bytes(p: Point, scale: int) -> dict[int, Fraction]:
    """候选 = 普通写法对原值的唯一规范码 ∪ 签单另列的获准码；均须重开满足误差。"""
    cands = {mxint_native_byte(p.value, scale)}
    cands.update(p.extras.get(scale, []))
    out: dict[int, Fraction] = {}
    for b in cands:
        r = mxint_readback(b, scale)
        ok = (r == p.value) if p.tol == 0 else abs(r - p.value) <= p.tol
        if ok:
            out[b] = r
    return out


def solve(spec: Spec):
    n = len(spec.points)
    locks = spec.locked_bytes
    # 预计算每点每倍率候选（允许把每个倍率的实际读回值预先算一次）
    cand: dict[tuple[int, int], dict[int, Fraction]] = {}
    for i, p in enumerate(spec.points):
        for s in spec.scales:
            c = candidate_bytes(p, s)
            if i in locks:
                lb = locks[i]
                c = {lb: c[lb]} if lb in c else {}
            cand[(i, s)] = c

    cuts_allowed = set(spec.seams)
    reasons: list[str] = []

    def packet_feasible(lo: int, hi: int, scale: int, dup: int | None):
        slots = (hi - lo + 1) + (1 if dup is not None else 0)
        if slots > spec.capacity:
            return False, [f"容量签单：{slots} 格超过每包 {spec.capacity} 格"]
        rs = []
        ids = ([dup] if dup is not None else []) + list(range(lo, hi + 1))
        for i in ids:
            if not cand[(i, scale)]:
                rs.append(f"误差签单：{spec.points[i].name} 在倍率 {scale} 无合格字节"
                          f"（原值 {spec.points[i].value}）")
        return not rs, rs

    # 枚举所有切法（允许接缝的子集，含必需接缝）
    optional = [j for j in spec.seams if j not in spec.required_seams]
    plans = []
    for r in range(len(optional) + 1):
        for extra in combinations(optional, r):
            cuts = sorted(set(spec.required_seams) | set(extra))
            bounds = [-1] + cuts + [n - 1]
            ranges = [(bounds[k] + 1, bounds[k + 1]) for k in range(len(bounds) - 1)]
            if spec.fixed_scales and len(ranges) != len(spec.fixed_scales):
                continue
            plans.append((cuts, ranges))

    ranked = []
    rejection_log: dict[int, list[str]] = {j: [] for j in spec.seams}

    for cuts, ranges in plans:
        npk = len(ranges)
        scale_options = ([tuple(spec.fixed_scales)] if spec.fixed_scales
                         else list(product(spec.scales, repeat=npk)))
        for scales in scale_options:
            global_reasons: list[str] = []
            seam_reasons: dict[int, list[str]] = {j: [] for j in cuts}
            # 各包逐点误差 / 容量（布局级原因，归本布局全部接缝）
            per_packet_ids = []
            for k, ((lo, hi), s) in enumerate(zip(ranges, scales)):
                dup = ranges[k - 1][1] if k > 0 else None
                ok, rs = packet_feasible(lo, hi, s, dup)
                per_packet_ids.append(([dup] if dup is not None else []) + list(range(lo, hi + 1)))
                if not ok:
                    global_reasons += rs

            # 每包字节笛卡尔积（同一点在不同包独立选码，由接缝/参考约束联动）
            slot_opts = []
            for k, ((lo, hi), s) in enumerate(zip(ranges, scales)):
                ids = per_packet_ids[k]
                slot_opts.append([sorted(cand[(i, s)]) for i in ids])

            found = None
            for choices in product(*[product(*o) for o in slot_opts]):
                packets = []
                occ: dict[int, list[tuple[int, int, int, Fraction]]] = {i: [] for i in range(n)}
                good = True
                why_global: list[str] = []
                why_seam: dict[int, list[str]] = {j: [] for j in cuts}
                for k, ((lo, hi), s) in enumerate(zip(ranges, scales)):
                    ids = per_packet_ids[k]
                    rows = []
                    for slot, (i, b) in enumerate(zip(ids, choices[k])):
                        r = cand[(i, s)][b]
                        rows.append((i, b, r))
                        occ[i].append((k, slot, b, r))
                    packets.append(Packet(s, rows))

                # 接缝同值签单：同一发生号两侧实际读回必须相等（原因只归该接缝）
                for j in cuts:
                    left, right = occ[j][0], occ[j][1]
                    if left[3] != right[3]:
                        good = False
                        why_seam[j].append(f"接缝同值签单：{spec.points[j].name} 两侧读回 "
                                           f"{left[3]} ≠ {right[3]}（字节 {left[2]:02x}/{right[2]:02x}）")
                # 严格大小关系：只比原次序相邻点，跨包按实际重开值同样成立
                for a, b in spec.strict_lt:
                    if not occ[a][0][3] < occ[b][0][3]:
                        good = False
                        why_global.append(f"严格次序签单：{spec.points[a].name}("
                                          f"{occ[a][0][3]}) < {spec.points[b].name}("
                                          f"{occ[b][0][3]}) 不成立")
                # 远端参考同值签单（两处均取实际重开后的值）
                for a, b in spec.ref_equal:
                    if occ[a][0][3] != occ[b][0][3]:
                        good = False
                        why_global.append(f"远端参考签单：{spec.points[a].name} 读 {occ[a][0][3]} "
                                          f"≠ {spec.points[b].name} 读 {occ[b][0][3]}")
                # 老校表机原码签单（指定 first/last 出现，比一字节原码）
                for a, sa, b, sb in spec.raw_checks:
                    ba = occ[a][0 if sa == 'first' else -1][2]
                    bb = occ[b][0 if sb == 'first' else -1][2]
                    if ba != bb:
                        good = False
                        why_global.append(f"老校表机原码签单：{spec.points[a].name}({sa}) 字节 "
                                          f"{ba:02x} ≠ {spec.points[b].name}({sb}) 字节 {bb:02x}")
                if not good:
                    global_reasons += why_global
                    for j, xs in why_seam.items():
                        seam_reasons[j].extend(xs)
                    continue
                found = packets
                break

            if found is None:
                for j in cuts:
                    rejection_log[j].extend(dict.fromkeys(global_reasons + seam_reasons[j]))
                continue

            cost = sum(spec.scale_cost[s] for s in scales)
            ranked.append((npk, cost, cuts, scales, found))
            break  # 同一切法/倍率组合取最早字节配法即可

    if not ranked:
        return None, rejection_log

    # 优先次序：包数最少 → 倍率成本总和 → 接缝序号从左到右 → 倍率从左到右
    ranked.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    best = ranked[0]
    return best, rejection_log


# ---------- 原生重开审计 ----------

def native_audit(packets: list[Packet], spec: Spec) -> list[list[tuple[int, Fraction, Fraction]]]:
    audit = []
    for pk in packets:
        head = e8m0_byte(pk.scale)
        blob = bytes([head] + [b for _, b, _ in pk.rows])
        r = Reader(Bits(blob))
        s = Fraction(r.read_value('e8m0mxfp')).limit_denominator(10_000)
        assert s == pk.scale
        rows = []
        for i, b, want in pk.rows:
            m = Fraction(r.read_value('mxint')).limit_denominator(10_000)
            got = m * s
            assert got == want and blob[1 + len(rows)] == b
            rows.append((i, m, got))
        audit.append(rows)
    return audit


def evidence(packets: list[Packet], spec: Spec):
    """原生重开证据：复写点（只一次 vs 两侧）的格位、真倍率、实读值与原码。"""
    occ: dict[int, list] = {}
    for k, pk in enumerate(packets):
        for slot, (i, b, r) in enumerate(pk.rows):
            occ.setdefault(i, []).append((k + 1, slot + 1, pk.scale, b, r))
    print("  原生重开证据（Reader 逐字节重开，不重编码）：")
    for i, xs in occ.items():
        p = spec.points[i]
        if len(xs) == 1:
            k, slot, s, b, r = xs[0]
            print(f"    {p.name} 只出现一次：包{k}格{slot}，真倍率 {s}，原码 {b:02X}，实读 {r}")
        else:
            vals = {r for _, _, _, _, r in xs}
            codes = {b for _, _, _, b, _ in xs}
            for k, slot, s, b, r in xs:
                print(f"    {p.name} 跨包复写：包{k}格{slot}，真倍率 {s}，原码 {b:02X}，实读 {r}")
            print(f"      → 两侧实读同值：{vals == {list(vals)[0]}}；原码是否同段：{len(codes) == 1}"
                  f"（{'同码' if len(codes) == 1 else '异码同值，收件票按格位取件'}）")
    for a, sa, b, sb in spec.raw_checks:
        ba = occ[a][0 if sa == 'first' else -1]
        bb = occ[b][0 if sb == 'first' else -1]
        print(f"    老机原码核对：{spec.points[a].name}({sa}) 包{ba[0]}格{ba[1]} 原码 {ba[3]:02X}"
              f" 对 {spec.points[b].name}({sb}) 包{bb[0]}格{bb[1]} 原码 {bb[3]:02X}"
              f" → {'相同，放行' if ba[3] == bb[3] else '不同，挡回'}")


def render(tag: str, spec: Spec):
    print("=" * 78)
    print(tag)
    print("=" * 78)
    best, log = solve(spec)
    if best is None:
        print("结果：拒收，无合格分包。各已允许接缝被挡原因：")
        for j, rs in log.items():
            seen = list(dict.fromkeys(rs))
            print(f"  接缝（{spec.points[j].name} 后）:")
            for x in seen:
                print(f"    - {x}")
        return None
    npk, cost, cuts, scales, packets = best
    print(f"包数={npk}  倍率成本总和={cost}  接缝={[spec.points[j].name + '后' for j in cuts]}")
    audit = native_audit(packets, spec)
    for k, (pk, rows) in enumerate(zip(packets, audit)):
        head = e8m0_byte(pk.scale)
        body = bytes([head] + [b for _, b, _ in pk.rows]).hex(' ').upper()
        ids = [spec.points[i].name for i, _, _ in pk.rows]
        occ = [i for i, _, _ in pk.rows]
        print(f"  包{k + 1} 倍率={pk.scale}（e8m0 头 {head:02X}） 发生号={occ} {ids}")
        print(f"        实字节: {body}")
        for slot, ((i, b, want), (_, m, got)) in enumerate(zip(pk.rows, rows)):
            p = spec.points[i]
            kind = "精确" if p.tol == 0 else f"误差≤{p.tol}"
            extra = " 获准码" if b in p.extras.get(pk.scale, []) else ""
            print(f"        格{slot + 1} {p.name}: 原码 {b:02X} → mxint {m} ×{pk.scale} "
                  f"= 实读 {got}（{kind}）{extra}")
    evidence(packets, spec)
    return best


# ============================== 题面三例 ==============================

def six_points(d_extra_42: bool) -> list[Point]:
    d_extras = {1: [0x42]} if d_extra_42 else {}
    return [
        Point("R0", F(1), F(1, 64)),
        Point("R1", F(65, 64), F(1, 64), extras={1: [0x42], 2: [0x21]}),
        Point("K", F(3, 2)),
        Point("C", F(3)),
        Point("T", F(3, 2)),
        Point("D", F(65, 64), F(1, 64), extras=d_extras),
    ]


def main():
    F = Fraction

    # ---------- 例一：R0 R1 K C ----------
    p1 = Spec(
        points=[Point("R0", F(1), F(1, 64)),
                Point("R1", F(65, 64), F(1, 64)),
                Point("K", F(3, 2)),
                Point("C", F(3))],
        scales=[1, 2], scale_cost={1: 1, 2: 1}, capacity=4,
        seams=[0, 1, 2], strict_lt=[(0, 1)],
    )
    render("例一：正式分包（接缝 R0/R1/K 均许可）", p1)

    p1b = Spec(
        points=p1.points, scales=[1, 2], scale_cost={1: 1, 2: 1}, capacity=4,
        seams=[0, 1], strict_lt=[(0, 1)],
    )
    render("例一：撤掉 K 后接缝许可 → 应收拒并点名挡单", p1b)

    # ---------- 例二：六点，远端参考 R1≡D，授权前后两态 ----------
    p2_before = Spec(
        points=six_points(False), scales=[1, 2], scale_cost={1: 1, 2: 1}, capacity=4,
        seams=[1, 2, 4], required_seams=[4], fixed_scales=[1, 2, 1],
        strict_lt=[(0, 1)], ref_equal=[(1, 5)],
    )
    b_before = render("例二·态 A：D 无额外授权（R1 持 42@s1 / 21@s2）", p2_before)

    p2_after = Spec(
        points=six_points(True), scales=[1, 2], scale_cost={1: 1, 2: 1}, capacity=4,
        seams=[1, 2, 4], required_seams=[4], fixed_scales=[1, 2, 1],
        strict_lt=[(0, 1)], ref_equal=[(1, 5)],
    )
    b_after = render("例二·态 B：补准 D 在倍率 1 可用 42", p2_after)
    print("-" * 78)
    print("远端许可如何改变接缝：")
    print(f"  态 A 接缝={[p2_before.points[j].name + '后' for j in b_before[2]]}"
          f" → 态 B 接缝={[p2_after.points[j].name + '后' for j in b_after[2]]}")
    print("  新增的远端许可「D 在倍率 1 可用 42」让 D 能与 R1 的获准码 42 同段重开为 66/64；")
    print("  在此之前 R1 虽能在 42/21 下读 66/64，远端 D 无同值同段授权，R1 接缝被参考签单挡回，")
    print("  只能在 K 后接；补准后 R1 接缝成为正式答案，T 接缝两侧 T 仍读 3/2 相等。")

    # ---------- 例三：老校表机原码签单，D 真码锁 42 ----------
    def spec3(which: str):
        return Spec(
            points=six_points(True), scales=[1, 2], scale_cost={1: 1, 2: 1}, capacity=4,
            seams=[1, 2, 4], required_seams=[4], fixed_scales=[1, 2, 1],
            strict_lt=[(0, 1)], ref_equal=[(1, 5)],
            locked_bytes={5: 0x42},
            raw_checks=[(1, which, 5, 'first')],
        )

    render("例三·票 A：老机查 R1 最后一次出现 vs D 原码（D 锁 42）", spec3('last'))
    render("例三·票 B：老机改查 R1 最早一次出现 vs D 原码（D 锁 42）", spec3('first'))


if __name__ == "__main__":
    main()
