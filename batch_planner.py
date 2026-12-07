"""
MessagePack 仪器记录分包规划器。

两条读取路径：

* 老仓：冻结版 ``umsgpack.unpackb`` 普通入口，Timestamp 扩展（type -1）被
  读成 ``datetime``，纳秒按整除 1000 落到微秒；老仓键为
  ``(设备名, 读出的 datetime)``。
* 精确目录：通过 ``ext_handlers={-1: ...}`` 显式收回 Timestamp 原扩展，
  保留有符号秒、整纳秒与原始编码宽度（4/8/12 字节）。

规划过程只搬运原扩展字节，绝不重新 ``packb(datetime)``，因此原始宽度与
纳秒原样保留。约束：

* 每条原记录只发一次；包内沿源顺序。
* 同一签收组（可多张重叠）的记录必须同包，用并查集兑现。
* 同包记录不得碰同一老仓键；若签收把碰键的两条原记录锁进同一组，
  抛出 :class:`LegacyKeyCollision`，整批不出包，并给出碰撞双方与连接它们
  的签收单链。

冲突图只可能在同一老仓键桶内产生边，长批先按实际键分桶；超点冲突图用
位掩码邻接，着色为 DSATUR 精确分支定界，次级目标（包号字典序）用定源顺序
的单次回溯取得。
"""

import struct
from collections import deque

import umsgpack

TIMESTAMP_EXT_TYPE = -1

__all__ = [
    "RawTimestamp",
    "InstrumentRecord",
    "LegacyKeyCollision",
    "BatchPlan",
    "plan_batch",
    "read_legacy",
    "read_precise",
    "serialize_package",
    "timestamp_ext_data",
    "timestamp_ext_frame",
    "parse_timestamp_ext",
    "verify_plan",
]


##############################################################################
# Timestamp 原扩展
##############################################################################


def timestamp_ext_data(seconds, nanos, width=8):
    """按规范生成 Timestamp 扩展的原始 data 字节（不含 ext 帧头）。

    Args:
        seconds (int): 有符号秒。
        nanos (int): 整纳秒，``0 <= nanos <= 999_999_999``。
        width (int): 编码宽度，4/8/12；小卷默认 8（64 位 Timestamp）。
    """
    if not 0 <= nanos <= 999_999_999:
        raise ValueError("nanos out of range: {:d}".format(nanos))
    if width == 4:
        if nanos != 0 or not 0 <= seconds <= 0xFFFFFFFF:
            raise ValueError("32-bit timestamp needs nanos == 0 and 32-bit seconds")
        return struct.pack(">I", seconds)
    if width == 8:
        if not 0 <= seconds <= 0x3FFFFFFFF:
            raise ValueError("64-bit timestamp needs 34-bit non-negative seconds")
        return struct.pack(">Q", (nanos << 34) | seconds)
    if width == 12:
        if not -(2 ** 63) <= seconds <= 2 ** 63 - 1:
            raise ValueError("96-bit timestamp needs signed 64-bit seconds")
        return struct.pack(">I", nanos) + struct.pack(">q", seconds)
    raise ValueError("unsupported timestamp width: {:d}".format(width))


def parse_timestamp_ext(data):
    """解析 Timestamp 原扩展 data，返回 ``(有符号秒, 整纳秒)``。"""
    width = len(data)
    if width == 4:
        return struct.unpack(">I", data)[0], 0
    if width == 8:
        value = struct.unpack(">Q", data)[0]
        return value & 0x3FFFFFFFF, value >> 34
    if width == 12:
        nanos = struct.unpack(">I", data[0:4])[0]
        seconds = struct.unpack(">q", data[4:12])[0]
        return seconds, nanos
    raise umsgpack.UnsupportedTimestampException(
        "unsupported timestamp with data length {:d}".format(width))


class RawTimestamp(object):
    """精确目录读口收回的 Timestamp 原扩展（显式 ext handler）。"""

    def __init__(self, ext_data):
        self.data = bytes(ext_data)
        self.width = len(ext_data)
        self.seconds, self.nanos = parse_timestamp_ext(self.data)

    def __eq__(self, other):
        return isinstance(other, RawTimestamp) and self.data == other.data

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash(self.data)

    def __repr__(self):
        return "RawTimestamp(width={:d}, seconds={:d}, nanos={:d})".format(
            self.width, self.seconds, self.nanos)


##############################################################################
# 原记录
##############################################################################


class InstrumentRecord(object):
    """一条入档原记录，持有原始 Timestamp 扩展字节与老仓实际键。"""

    def __init__(self, record_id, device, seconds, nanos, payload, width=8):
        self.id = record_id
        self.device = device
        self.seconds = seconds
        self.nanos = nanos
        self.width = width
        self.payload = payload

        ts_data = timestamp_ext_data(seconds, nanos, width)
        self.ts_ext = umsgpack.Ext(TIMESTAMP_EXT_TYPE, ts_data)
        self.body = {
            "id": record_id,
            "device": device,
            "ts": self.ts_ext,
            "payload": payload,
        }
        # 原入口可读的单记录编码；Ext 直接走 _pack_ext，原字节不重打包。
        self.blob = umsgpack.packb(self.body)
        # 老仓实际键：真正走一遍冻结 umsgpack 普通入口得到 datetime。
        legacy = umsgpack.unpackb(self.blob)
        self.legacy_datetime = legacy["ts"]
        self.legacy_key = (device, self.legacy_datetime)

    def __repr__(self):
        return "InstrumentRecord(id={!r}, device={!r}, s={:d}, ns={:d}, w={:d})".format(
            self.id, self.device, self.seconds, self.nanos, self.width)


def read_legacy(blob):
    """老仓读口：普通 umsgpack 入口，Timestamp 读成 datetime。"""
    return umsgpack.unpackb(blob)


def read_precise(blob):
    """精确目录读口：显式接收 Timestamp 原扩展，保留秒/纳秒/宽度。"""
    return umsgpack.unpackb(
        blob,
        ext_handlers={TIMESTAMP_EXT_TYPE: lambda ext: RawTimestamp(ext.data)},
    )


def serialize_package(records):
    """把一组原记录打成一份原入口可读的记录数组。"""
    return umsgpack.packb([record.body for record in records])


def timestamp_ext_frame(record):
    """返回记录 Timestamp 在包内的完整线上帧（含 ext 帧头），供查证。"""
    width = record.width
    if width == 4:
        return b"\xd6\xff" + record.ts_ext.data
    if width == 8:
        return b"\xd7\xff" + record.ts_ext.data
    if width == 12:
        return b"\xc7\x0c\xff" + record.ts_ext.data
    raise ValueError("unsupported timestamp width: {:d}".format(width))


##############################################################################
# 碰撞证据
##############################################################################


class LegacyKeyCollision(Exception):
    """签收组把碰同一老仓键的原记录锁进同包，整批无法出包。"""

    def __init__(self, evidences):
        self.evidences = evidences
        detail = "; ".join(
            "key={!r} records=({!r},{!r}) ext_frames=({},{}) signoff_chain={!r}".format(
                key, id_a, id_b, frame_a.hex(), frame_b.hex(), chain)
            for key, id_a, id_b, frame_a, frame_b, chain in evidences
        )
        super(LegacyKeyCollision, self).__init__(detail)


##############################################################################
# 并查集 + 签收图
##############################################################################


class _DSU(object):
    def __init__(self, n):
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1


def _signoff_path(graph, src, dst):
    """BFS 求签收图上 src -> dst 的签收单（组号）链。"""
    prev = {src: None}
    queue = deque([src])
    while queue:
        node = queue.popleft()
        if node == dst:
            break
        for neighbor, group_id in graph[node]:
            if neighbor not in prev:
                prev[neighbor] = (node, group_id)
                queue.append(neighbor)
    if dst not in prev:
        return []
    chain = []
    node = dst
    while prev[node] is not None:
        parent, group_id = prev[node]
        chain.append(group_id)
        node = parent
    chain.reverse()
    return chain


##############################################################################
# 位掩码图着色
##############################################################################


def _iter_bits(mask):
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


def _dsatur_greedy(node_count, adj_mask, precolor):
    """DSATUR 贪心着色，给出色数上界。"""
    color = dict(precolor)
    blocked = [0] * node_count
    for node, assigned in precolor.items():
        bit = 1 << assigned
        for neighbor in _iter_bits(adj_mask[node]):
            blocked[neighbor] |= bit

    while len(color) < node_count:
        choice = -1
        choice_key = None
        for node in range(node_count):
            if node in color:
                continue
            key = (blocked[node].bit_count(),
                   adj_mask[node].bit_count(), -node)
            if choice_key is None or key > choice_key:
                choice_key = key
                choice = node

        assigned = 0
        while blocked[choice] & (1 << assigned):
            assigned += 1
        color[choice] = assigned
        bit = 1 << assigned
        for neighbor in _iter_bits(adj_mask[choice]):
            blocked[neighbor] |= bit
    return color


def _k_colorable(node_count, adj_mask, k, precolor):
    """预着色前提下判断是否可 k 着色（DSATUR 迭代回溯）。"""
    if any(assigned >= k for assigned in precolor.values()):
        return False

    color = [-1] * node_count
    blocked = [0] * node_count
    for node, assigned in precolor.items():
        color[node] = assigned
    for node, assigned in precolor.items():
        bit = 1 << assigned
        for neighbor in _iter_bits(adj_mask[node]):
            blocked[neighbor] |= bit

    remaining = node_count - len(precolor)
    stack = []

    def choose_node():
        choice = -1
        choice_key = None
        for node in range(node_count):
            if color[node] >= 0:
                continue
            key = (blocked[node].bit_count(),
                   adj_mask[node].bit_count(), -node)
            if choice_key is None or key > choice_key:
                choice_key = key
                choice = node
        return choice

    def first_available(node, start):
        assigned = start
        while assigned < k and blocked[node] & (1 << assigned):
            assigned += 1
        return assigned

    while remaining > 0:
        node = choose_node()
        assigned = first_available(node, 0)

        while assigned == k:
            if not stack:
                return False
            prev_node, prev_assigned, changed = stack.pop()
            for neighbor in changed:
                blocked[neighbor] &= ~(1 << prev_assigned)
            color[prev_node] = -1
            remaining += 1
            node = prev_node
            assigned = first_available(prev_node, prev_assigned + 1)

        bit = 1 << assigned
        color[node] = assigned
        changed = []
        for neighbor in _iter_bits(adj_mask[node]):
            if not blocked[neighbor] & bit:
                blocked[neighbor] |= bit
                changed.append(neighbor)
        stack.append((node, assigned, changed))
        remaining -= 1

    return True


def _lex_min_coloring(node_count, adj_mask, k, order):
    """固定超点源顺序下的字典序最小 k 着色，迭代回溯 + 邻居前向检查。"""
    color = [-1] * node_count
    blocked = [0] * node_count
    full_mask = (1 << k) - 1
    next_color = [0] * node_count
    stack = []

    step = 0
    while step < node_count:
        node = order[step]
        assigned = next_color[step]
        while assigned < k and blocked[node] & (1 << assigned):
            assigned += 1

        if assigned == k:
            next_color[step] = 0
            step -= 1
            if step < 0:
                break
            prev_node, prev_assigned, changed = stack.pop()
            for neighbor in changed:
                blocked[neighbor] &= ~(1 << prev_assigned)
            color[prev_node] = -1
            next_color[step] = prev_assigned + 1
            continue

        color[node] = assigned
        bit = 1 << assigned
        changed = []
        for neighbor in _iter_bits(adj_mask[node]):
            if not blocked[neighbor] & bit:
                blocked[neighbor] |= bit
                changed.append(neighbor)

        feasible = all(
            blocked[neighbor] != full_mask
            for neighbor in _iter_bits(adj_mask[node])
            if color[neighbor] < 0
        )
        if feasible:
            stack.append((node, assigned, changed))
            step += 1
        else:
            for neighbor in changed:
                blocked[neighbor] &= ~bit
            color[node] = -1
            next_color[step] = assigned + 1

    if step < 0:
        raise RuntimeError("lexicographic coloring failed")
    return color


##############################################################################
# 规划结果
##############################################################################


class BatchPlan(object):
    def __init__(self, records, signoffs, packages, record_package,
                 group_package, supernode_of):
        self.records = records
        self.signoffs = signoffs
        self.packages = packages
        self.record_package = record_package
        self.group_package = group_package
        self.supernode_of = supernode_of
        self.package_blobs = [serialize_package(pkg) for pkg in packages]

    @property
    def package_count(self):
        return len(self.packages)


def plan_batch(records, signoffs):
    """把原记录分成最少个可重开包。

    Args:
        records (list[InstrumentRecord]): 源顺序原记录，编号唯一。
        signoffs (list[sequence]): 签收组，每组为记录编号序列；同组必须
            同包，重叠组通过并查集同时兑现。组号按输入顺序从 1 计。

    Returns:
        BatchPlan: 最少包数方案；包按包内最早记录的源顺序编号。

    Raises:
        LegacyKeyCollision: 签收把碰同一老仓键的两条原记录锁进同包。
    """
    index_of = {}
    for pos, record in enumerate(records):
        if record.id in index_of:
            raise ValueError("duplicate record id: {!r}".format(record.id))
        index_of[record.id] = pos
    for group in signoffs:
        for record_id in group:
            if record_id not in index_of:
                raise ValueError("unknown record id in signoff: {!r}".format(record_id))

    n = len(records)
    if n == 0:
        return BatchPlan([], signoffs, [], {}, {}, {})

    dsu = _DSU(n)
    graph = [[] for _ in range(n)]
    for group_id, group in enumerate(signoffs, start=1):
        members = [index_of[record_id] for record_id in group]
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                dsu.union(a, b)
                graph[a].append((b, group_id))
                graph[b].append((a, group_id))

    # 按老仓实际键分桶，先查签收导致的同包碰撞，再建超点冲突图。
    buckets = {}
    for pos, record in enumerate(records):
        buckets.setdefault(record.legacy_key, []).append(pos)

    evidences = []
    for key, members in buckets.items():
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                if dsu.find(a) == dsu.find(b):
                    chain = _signoff_path(graph, a, b)
                    evidences.append((
                        key,
                        records[a].id,
                        records[b].id,
                        timestamp_ext_frame(records[a]),
                        timestamp_ext_frame(records[b]),
                        chain,
                    ))
    if evidences:
        raise LegacyKeyCollision(evidences)

    root_first = {}
    for pos in range(n):
        root = dsu.find(pos)
        if root not in root_first:
            root_first[root] = pos
    roots = sorted(root_first, key=lambda root: root_first[root])
    supernode_of = {root: idx for idx, root in enumerate(roots)}
    node_count = len(roots)

    adj_mask = [0] * node_count
    bucket_lower_bound = 0
    for members in buckets.values():
        nodes = []
        for pos in members:
            node = supernode_of[dsu.find(pos)]
            if node not in nodes:
                nodes.append(node)
        bucket_lower_bound = max(bucket_lower_bound, len(nodes))
        for i, a in enumerate(nodes):
            for b in nodes[i + 1:]:
                adj_mask[a] |= 1 << b
                adj_mask[b] |= 1 << a

    # 本图边只在同桶内产生，任何团必被某个桶包含，故桶大小即团数下界。
    lower_bound = bucket_lower_bound
    greedy = _dsatur_greedy(node_count, adj_mask, {})
    upper_bound = max(greedy.values()) + 1

    k = upper_bound
    for candidate in range(lower_bound, upper_bound):
        if _k_colorable(node_count, adj_mask, candidate, {}):
            k = candidate
            break

    # 超点按最早成员源顺序定序，取每条记录包编号序列字典序最小的着色。
    order = sorted(range(node_count),
                   key=lambda node: root_first[roots[node]])
    assignment = _lex_min_coloring(node_count, adj_mask, k, order)

    # 包号按包内最早记录首次出现顺序规范化。
    first_seen = {}
    for pos in range(n):
        node = supernode_of[dsu.find(pos)]
        first_seen.setdefault(assignment[node], pos)
    remap = {old: new for new, old in enumerate(
        sorted(first_seen, key=lambda old: first_seen[old]))}

    packages = [[] for _ in range(k)]
    record_package = {}
    for pos, record in enumerate(records):
        node = supernode_of[dsu.find(pos)]
        package_no = remap[assignment[node]]
        packages[package_no].append(record)
        record_package[record.id] = package_no + 1

    group_package = {}
    for group_id, group in enumerate(signoffs, start=1):
        package_numbers = {record_package[record_id] for record_id in group}
        assert len(package_numbers) == 1
        group_package[group_id] = package_numbers.pop()

    return BatchPlan(records, signoffs, packages, record_package,
                     group_package, supernode_of)


##############################################################################
# 复核
##############################################################################


def verify_plan(plan):
    """用两条读口复核方案，返回人类可读的核查结论。"""
    findings = []

    seen = []
    for package_no, blob in enumerate(plan.package_blobs, start=1):
        legacy_array = read_legacy(blob)
        precise_array = read_precise(blob)

        if not isinstance(legacy_array, list):
            raise AssertionError("package {:d} is not a record array".format(package_no))
        if len(legacy_array) != len(precise_array):
            raise AssertionError("read port length mismatch on package {:d}".format(package_no))

        legacy_keys = set()
        for legacy_record, precise_record, original in zip(
                legacy_array, precise_array, plan.packages[package_no - 1]):
            seen.append(original.id)

            if legacy_record["id"] != original.id:
                raise AssertionError("id mismatch")
            if legacy_record["payload"] != original.payload:
                raise AssertionError("payload changed on {!r}".format(original.id))

            key = (legacy_record["device"], legacy_record["ts"])
            if key in legacy_keys:
                raise AssertionError(
                    "duplicate legacy key within package {:d}: {!r}".format(package_no, key))
            legacy_keys.add(key)
            if key != original.legacy_key:
                raise AssertionError("legacy key drift on {!r}".format(original.id))

            raw_ts = precise_record["ts"]
            if not isinstance(raw_ts, RawTimestamp):
                raise AssertionError("precise port did not yield raw timestamp")
            if raw_ts.data != original.ts_ext.data:
                raise AssertionError("raw timestamp ext bytes rewritten on {!r}".format(original.id))
            if (raw_ts.seconds, raw_ts.nanos, raw_ts.width) != (
                    original.seconds, original.nanos, original.width):
                raise AssertionError("timestamp seconds/nanos/width drift on {!r}".format(original.id))

        findings.append(
            "package {:d}: {:d} records, legacy keys unique, raw ext bytes identical".format(
                package_no, len(legacy_array)))

    if sorted(seen) != sorted(record.id for record in plan.records):
        raise AssertionError("each record must be sent exactly once")
    if len(seen) != len(set(seen)):
        raise AssertionError("record sent more than once")

    for group_id, group in enumerate(plan.signoffs, start=1):
        package_numbers = {plan.record_package[record_id] for record_id in group}
        if len(package_numbers) != 1:
            raise AssertionError("signoff group {:d} split across packages".format(group_id))
        findings.append(
            "signoff {:d} {!r} -> package {:d}".format(
                group_id, list(group), package_numbers.pop()))

    return findings
