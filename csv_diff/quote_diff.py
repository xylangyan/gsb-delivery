"""报价单比对：按原记录行匹配，支持少报区域、重复组合键与人工确认。

旧的 :func:`csv_diff.compare` 以键值为字典键，供应商少报一列时同商品号的
多条原行会被压成一条。本模块改为以"原记录行"为最小单位工作：

* 所有单元格按文本读取，``001`` 与 ``1`` 是不同的值；
* 显式空串 ``""`` 是已报值，未报码与整列缺席才是"未报"（:data:`MISSING`）；
* 同商品号下，只有双方都已报的键值必须相符，任一方未报即不构成矛盾；
* 复核确认单按文件摘要与原记录位置指定双方，确认行成为必配边；
* 在包含全部有效确认的前提下求能对应最多原行的情形，只有在所有这种情形中
  都出现的行对才算确定对应，其余原行留待核；
* 任何最大情形中都配不上的原行才列为新增/删除。

大文件按列式数组存储，签名与单价全部驻留为小整数 ID，单进程 512 MiB
内可处理单边二十万行。
"""

import csv
import hashlib
import io
import json
from array import array


# 未报占位符。选用含控制字符的串，正常报价里不可能出现。
MISSING = "\x00csv_diff_missing\x1f"
_MISSING_ID = -1


class QuoteDiffError(ValueError):
    """配置或确认单不合法。``problems`` 给出涉及的原行位置等细节。"""

    def __init__(self, message, problems=None):
        super().__init__(message)
        self.message = message
        self.problems = problems or []


class _QuoteDocument:
    """一份报价文件的列式表示。"""

    def __init__(self, name, digest, headers, key_fields, price_field,
                 price_present, signatures, prices):
        self.name = name
        self.digest = digest
        self.headers = headers
        self.key_fields = tuple(key_fields)
        self.price_field = price_field
        self.price_present = price_present
        # 签名 ID -> 签名元组（元素为文本或 MISSING）
        self.signatures = signatures
        # 单价 ID -> 文本/""；MISSING 用 _MISSING_ID 表示
        self.prices = prices
        # 以下四个数组等长，下标即 position - 1
        self.positions = array("i")
        self.start_lines = array("i")
        self.end_lines = array("i")
        self.sig_ids = array("i")
        self.price_ids = array("i")

    def __len__(self):
        return len(self.positions)

    def signature_of(self, position):
        return self.signatures[self.sig_ids[position - 1]]

    def price_of(self, position):
        price_id = self.price_ids[position - 1]
        if price_id == _MISSING_ID:
            return MISSING
        return self.prices[price_id]

    def row_ref(self, position):
        index = position - 1
        return {
            "position": position,
            "start_line": self.start_lines[index],
            "end_line": self.end_lines[index],
        }

    def row_values(self, position):
        values = {}
        signature = self.signature_of(position)
        for field, value in zip(self.key_fields, signature):
            values[field] = None if value is MISSING else value
        if self.price_field is not None:
            price = self.price_of(position)
            values[self.price_field] = None if price is MISSING else price
        return values

    def first_key_value(self, position):
        signature = self.signature_of(position)
        if not signature:
            return None
        value = signature[0]
        return None if value is MISSING else value


class _Dinic:
    """压缩图很小（每边至多 64 个签名类），用最朴素的 Dinic 即可。"""

    def __init__(self, n):
        self.n = n
        self.graph = [[] for _ in range(n)]

    def add_edge(self, u, v, cap):
        forward = [v, len(self.graph[v]), cap]
        backward = [u, len(self.graph[u]), 0]
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def _bfs(self, source, sink):
        level = [-1] * self.n
        level[source] = 0
        queue = [source]
        head = 0
        while head < len(queue):
            u = queue[head]
            head += 1
            for v, rev, cap in self.graph[u]:
                if cap > 0 and level[v] < 0:
                    level[v] = level[u] + 1
                    queue.append(v)
        self.level = level
        return level[sink] >= 0

    def _dfs(self, u, sink, pushed):
        if u == sink:
            return pushed
        while self.ptr[u] < len(self.graph[u]):
            edge = self.graph[u][self.ptr[u]]
            v, rev, cap = edge
            if cap > 0 and self.level[v] == self.level[u] + 1:
                flow = self._dfs(v, sink, min(pushed, cap))
                if flow:
                    edge[2] -= flow
                    self.graph[v][rev][2] += flow
                    return flow
            self.ptr[u] += 1
        return 0

    def max_flow(self, source, sink):
        total = 0
        inf = 10 ** 18
        while self._bfs(source, sink):
            self.ptr = [0] * self.n
            while True:
                pushed = self._dfs(source, sink, inf)
                if not pushed:
                    break
                total += pushed
        return total


def _read_text(fp):
    if hasattr(fp, "read"):
        data = fp.read()
    else:
        data = fp
    if isinstance(data, bytes):
        data = data.decode("utf-8-sig")
    elif data.startswith("﻿"):
        data = data[1:]
    return data



def _resolve_index(headers, standard, aliases):
    header = aliases.get(standard, standard) if aliases else standard
    if header in headers:
        return headers.index(header)
    return None


def _cell(record, index, unreported):
    if index is None or index >= len(record):
        # 整列缺席，或短行缺格，都算未报
        return MISSING
    value = record[index]
    if unreported is not None and value == unreported:
        return MISSING
    return value


def _intern(mapping, table, value):
    value_id = mapping.get(value)
    if value_id is None:
        value_id = len(table)
        mapping[value] = value_id
        table.append(value)
    return value_id


def quote_file_digest(fp):
    """与 :func:`load_quote_file` 完全一致的文件摘要，供确认单引用。"""
    return hashlib.sha256(_read_text(fp).encode("utf-8")).hexdigest()


def load_quote_file(fp, *, key_fields, price_field=None, aliases=None,
                    unreported=None, name=None, dialect=None):
    """读取一份报价 CSV，保留每行原记录位置与键签名。

    参数
    ----
    key_fields: 组合键标准字段名（商品号字段也在其中），全部按文本处理。
    price_field: 新版单价列的标准字段名，可为 None。
    aliases: ``{标准字段名: 本文件实际表头}``，缺省视为表头即标准名。
    unreported: 未报码；为空串时会报错，因为显式空串本身是已报值。
    name: 文件名，仅用于输出与报错。
    dialect: csv 方言名（如 ``excel-tab``）；缺省时自动嗅探逗号/制表/分号。
    """
    if unreported is not None and not isinstance(unreported, str):
        raise QuoteDiffError("未报码必须是字符串")
    if unreported == "":
        raise QuoteDiffError("未报码不能是空串：显式空串属于已报值")
    key_fields = tuple(key_fields)
    if not key_fields:
        raise QuoteDiffError("必须声明至少一个组合键字段")
    aliases = aliases or None

    text = _read_text(fp)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if dialect is None:
        try:
            dialect = csv.Sniffer().sniff(text[:1024 ** 2], delimiters=",\t;")
        except csv.Error:
            dialect = "excel"
    reader = csv.reader(io.StringIO(text), dialect=dialect)
    try:
        raw_headers = next(reader)
    except StopIteration:
        raise QuoteDiffError("文件 %s 没有表头" % (name or "<stream>"))
    headers = [h.strip() for h in raw_headers]

    key_indexes = [_resolve_index(headers, f, aliases) for f in key_fields]
    price_index = (
        _resolve_index(headers, price_field, aliases)
        if price_field is not None
        else None
    )
    price_present = price_index is not None

    signature_table = []
    signature_ids = {}
    price_table = []
    price_ids_map = {}

    doc = _QuoteDocument(
        name, digest, headers, key_fields, price_field, price_present,
        signature_table, price_table,
    )

    for record in reader:
        if not record or all(cell == "" for cell in record):
            # 跳过纯空白尾行，不占原记录位置
            continue
        span = 1 + sum(value.count("\n") for value in record)
        end_line = reader.line_num
        start_line = end_line - span + 1
        signature = tuple(
            _cell(record, index, unreported) for index in key_indexes
        )
        sig_id = _intern(signature_ids, signature_table, signature)

        if price_field is None:
            price_id = _MISSING_ID
        else:
            price = _cell(record, price_index, unreported)
            if price is MISSING:
                price_id = _MISSING_ID
            else:
                price_id = _intern(price_ids_map, price_table, price)

        position = len(doc.positions) + 1
        doc.positions.append(position)
        doc.start_lines.append(start_line)
        doc.end_lines.append(end_line)
        doc.sig_ids.append(sig_id)
        doc.price_ids.append(price_id)

    return doc


def load_confirmations(fp):
    """读取确认单 JSON。

    格式::

        {"confirmations": [
            {"previous_digest": "...", "previous_position": 12,
             "current_digest": "...", "current_position": 7}]}

    也接受直接给出的列表。撤回确认即重新提交不含该条的确认单。
    """
    if hasattr(fp, "read"):
        data = json.load(fp)
    else:
        data = json.loads(fp)
    if isinstance(data, dict):
        data = data.get("confirmations", [])
    if not isinstance(data, list):
        raise QuoteDiffError("确认单必须是确认记录列表")
    normalised = []
    for index, item in enumerate(data):
        try:
            normalised.append(
                {
                    "previous_digest": item["previous_digest"],
                    "previous_position": int(item["previous_position"]),
                    "current_digest": item["current_digest"],
                    "current_position": int(item["current_position"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            raise QuoteDiffError(
                "第 %d 条确认缺少必要字段或位置不是整数" % (index + 1)
            )
    return normalised


def _compatible(sig_a, sig_b):
    for a, b in zip(sig_a, sig_b):
        if a is MISSING or b is MISSING:
            continue
        if a != b:
            return False
    return True


def _validate_confirmations(confirmations, previous, current):
    """返回有效确认行对 (旧位置, 新位置) 列表；无效确认报错并指出原行。"""
    problems = []
    seen_previous = {}
    seen_current = {}
    pairs = []

    for index, conf in enumerate(confirmations):
        if conf["previous_digest"] != previous.digest:
            problems.append(
                {
                    "type": "digest_mismatch",
                    "confirmation": index,
                    "side": "previous",
                    "position": conf["previous_position"],
                }
            )
        if conf["current_digest"] != current.digest:
            problems.append(
                {
                    "type": "digest_mismatch",
                    "confirmation": index,
                    "side": "current",
                    "position": conf["current_position"],
                }
            )
        pp = conf["previous_position"]
        cp = conf["current_position"]
        if not 1 <= pp <= len(previous):
            problems.append(
                {
                    "type": "position_out_of_range",
                    "confirmation": index,
                    "side": "previous",
                    "position": pp,
                }
            )
            continue
        if not 1 <= cp <= len(current):
            problems.append(
                {
                    "type": "position_out_of_range",
                    "confirmation": index,
                    "side": "current",
                    "position": cp,
                }
            )
            continue
        involved = [
            {"side": "previous", "position": pp},
            {"side": "current", "position": cp},
        ]
        if not _compatible(previous.signature_of(pp),
                           current.signature_of(cp)):
            problems.append(
                {
                    "type": "reported_fields_conflict",
                    "confirmation": index,
                    "rows": involved,
                    "previous_signature": [
                        None if value is MISSING else value
                        for value in previous.signature_of(pp)
                    ],
                    "current_signature": [
                        None if value is MISSING else value
                        for value in current.signature_of(cp)
                    ],
                }
            )
            continue
        if pp in seen_previous:
            other = seen_previous[pp]
            problems.append(
                {
                    "type": "row_claimed_twice",
                    "confirmation": index,
                    "rows": involved
                    + [
                        {
                            "side": "current",
                            "position": confirmations[other]["current_position"],
                        }
                    ],
                }
            )
            continue
        if cp in seen_current:
            other = seen_current[cp]
            problems.append(
                {
                    "type": "row_claimed_twice",
                    "confirmation": index,
                    "rows": involved
                    + [
                        {
                            "side": "previous",
                            "position": confirmations[other]["previous_position"],
                        }
                    ],
                }
            )
            continue
        seen_previous[pp] = index
        seen_current[cp] = index
        pairs.append((pp, cp))

    if problems:
        raise QuoteDiffError(
            "确认单存在 %d 处无效或冲突确认" % len(problems), problems
        )
    return pairs


def _build_classes(doc, locked_positions):
    """把未锁定的原行按签名压成类，同类原行在匹配问题上完全可互换。"""
    grouped = {}
    order = []
    for position in doc.positions:
        if position in locked_positions:
            continue
        sig_id = doc.sig_ids[position - 1]
        if sig_id not in grouped:
            grouped[sig_id] = []
            order.append(sig_id)
        grouped[sig_id].append(position)
    return [(sig_id, grouped[sig_id]) for sig_id in order]


def _flow_value(previous, current, left_classes, right_classes,
                disabled=()):
    """在压缩类图上求最大匹配流量。

    返回 ``(流量, 有流量的类边集合, 有兼容边的左类集合, 有兼容边的右类
    集合)``。一个类只要存在兼容边，就总能在某个最大情形中占到流量（把相邻
    类的流量沿交替路径换过来即可）；只有完全没有兼容边的类，其原行才在
    任何最大情形中都配不上。
    """
    source = 0
    sink = 1
    node = 2
    left_ids = list(range(node, node + len(left_classes)))
    node += len(left_classes)
    right_ids = list(range(node, node + len(right_classes)))
    node += len(right_classes)

    dinic = _Dinic(node)
    disabled = set(disabled)

    for index, (_, positions) in enumerate(left_classes):
        dinic.add_edge(source, left_ids[index], len(positions))
    for index, (_, positions) in enumerate(right_classes):
        dinic.add_edge(right_ids[index], sink, len(positions))

    edge_refs = {}
    active_left = set()
    active_right = set()
    for li, (lsig_id, lpositions) in enumerate(left_classes):
        lsig = previous.signatures[lsig_id]
        for ri, (rsig_id, rpositions) in enumerate(right_classes):
            if (li, ri) in disabled:
                continue
            rsig = current.signatures[rsig_id]
            if not _compatible(lsig, rsig):
                continue
            active_left.add(li)
            active_right.add(ri)
            capacity = min(len(lpositions), len(rpositions))
            ref = dinic.add_edge(left_ids[li], right_ids[ri], capacity)
            edge_refs[(li, ri)] = (ref, capacity)

    total = dinic.max_flow(source, sink)
    used = {
        pair
        for pair, (ref, capacity) in edge_refs.items()
        if ref[2] < capacity
    }
    return total, used, active_left, active_right


def _price_change(previous, current, pp, cp):
    if not current.price_present:
        # 整列缺席：原价照用，不出改价
        return None
    new_price = current.price_of(cp)
    if new_price is MISSING:
        # 该格未报（未报码/短行缺格），不动原价
        return None
    old_price = previous.price_of(pp)
    old_value = None if old_price is MISSING else old_price
    if old_value == new_price:
        return None
    return [old_value, new_price]


def compare_quotes(previous, current, *, confirmations=()):
    """比对两份报价文档（:func:`load_quote_file` 的返回值）。

    返回 ``changed``（仅确定对应且确有改价的行对）、``matched``（全部确定
    对应）、``added`` / ``removed``（任何最大情形都配不上的原行）与
    ``pending``（按原行给出的待核清单，不含候选行对）。
    """
    if previous.key_fields != current.key_fields:
        raise QuoteDiffError("两份文件声明的组合键字段不一致")

    mandatory_pairs = _validate_confirmations(
        confirmations, previous, current
    )
    locked_previous = {pp for pp, _ in mandatory_pairs}
    locked_current = {cp for _, cp in mandatory_pairs}

    left_classes = _build_classes(previous, locked_previous)
    right_classes = _build_classes(current, locked_current)

    certain_pairs = list(mandatory_pairs)
    doomed_previous = set()
    doomed_current = set()

    if left_classes and right_classes:
        max_total, used_edges, active_left, active_right = _flow_value(
            previous, current, left_classes, right_classes
        )

        # 只有两侧都是单原行类的边才可能确定到具体原行；
        # 删掉该边会降低最大流量，说明它出现在每一个最大情形里。
        for li, ri in used_edges:
            lpositions = left_classes[li][1]
            rpositions = right_classes[ri][1]
            if len(lpositions) != 1 or len(rpositions) != 1:
                continue
            reduced, _, _, _ = _flow_value(
                previous, current, left_classes, right_classes,
                disabled=((li, ri),),
            )
            if reduced < max_total:
                certain_pairs.append((lpositions[0], rpositions[0]))

        # 没有任何兼容边的类才在所有最大情形中都配不上；
        # 有兼容边的类总能靠流量互换在某个最大情形里占到流量，
        # 同类原行签名相同、地位对称，故整列留待核而非删除/新增。
        for li, (_, positions) in enumerate(left_classes):
            if li not in active_left:
                doomed_previous.update(positions)
        for ri, (_, positions) in enumerate(right_classes):
            if ri not in active_right:
                doomed_current.update(positions)

    else:
        # 一边的未锁定原行没有任何候选，全部注定配不上
        for _, positions in left_classes:
            doomed_previous.update(positions)
        for _, positions in right_classes:
            doomed_current.update(positions)

    matched_previous = {pp for pp, _ in certain_pairs}
    matched_current = {cp for _, cp in certain_pairs}

    changed = []
    matched = []
    for pp, cp in certain_pairs:
        entry = {
            "previous": previous.row_ref(pp),
            "current": current.row_ref(cp),
        }
        matched.append(entry)
        price_change = _price_change(previous, current, pp, cp)
        if price_change is not None:
            entry = dict(entry)
            entry["changes"] = {current.price_field: price_change}
            changed.append(entry)

    def leftovers(doc, matched_positions, doomed):
        pending, gone = [], []
        first_key = doc.key_fields[0] if doc.key_fields else None
        for position in doc.positions:
            if position in matched_positions:
                continue
            if position in doomed:
                ref = doc.row_ref(position)
                ref["row"] = doc.row_values(position)
                gone.append(ref)
            else:
                ref = doc.row_ref(position)
                if first_key is not None:
                    ref[first_key] = doc.first_key_value(position)
                pending.append(ref)
        return pending, gone

    pending_previous, removed = leftovers(
        previous, matched_previous, doomed_previous
    )
    pending_current, added = leftovers(
        current, matched_current, doomed_current
    )

    return {
        "documents": {
            "previous": {
                "name": previous.name,
                "digest": previous.digest,
                "rows": len(previous),
                "price_present": previous.price_present,
            },
            "current": {
                "name": current.name,
                "digest": current.digest,
                "rows": len(current),
                "price_present": current.price_present,
            },
        },
        "changed": changed,
        "matched": matched,
        "added": added,
        "removed": removed,
        "pending": {
            "previous": pending_previous,
            "current": pending_current,
        },
    }
