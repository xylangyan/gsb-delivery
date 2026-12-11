"""货架归档协议成品的签单、规划、流式写出与双读法核验。

旧阅卷机按字符串货架号读 thriftpy2 TJSONProtocol 来件,新入仓按整数号读。
同一卷消息须同时满足两端共同约定:

* 旧读法(字符串键):甲原件 ``01`` -> 数量 7 / 重量 20,乙原件 ``1`` -> 数量 9 / 重量 21。
* 新读法(整数键):整数号 1 -> 数量 7 / 重量 21(``01`` 与 ``1`` 归并,后出现生效)。

数量、重量是两份独立键值映射,共用正常原票顺序;只有签准的单路补抄可以
增加一份原键和原值。缺相应许可时抛 :class:`PermitError` 并给出冲突键与来源,
不向任一端发布不符合共同约定的底档。
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
from dataclasses import dataclass, field

import thriftpy2
from thriftpy2.protocol import TJSONProtocolFactory
from thriftpy2.thrift import TMessageType
from thriftpy2.transport import TMemoryBuffer

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
THRIFT_DIR = os.path.join(PACKAGE_DIR, "thrift")
OLD_SPEC_PATH = os.path.join(THRIFT_DIR, "archive_string.thrift")
NEW_SPEC_PATH = os.path.join(THRIFT_DIR, "archive_int.thrift")
DEFAULT_OUT_DIR = os.path.join(PACKAGE_DIR, "out")
ARTIFACT_NAME = "shelf_archive.tjson"
REPORT_NAME = "build_report.json"
MESSAGE_NAME = "shelf_archive"

MAPS = ("quantity", "weight")
MAP_CN = {"quantity": "数量", "weight": "重量"}

# 两份正常原票:甲原件键 "01",乙原件键 "1"。
ORIGINALS = {
    "甲": {"key": "01", "quantity": 7, "weight": 20},
    "乙": {"key": "1", "quantity": 9, "weight": 21},
}
TICKET_SEQUENCE = ("甲", "乙")  # 签单原票序,平手时按此序

# 共同约定:旧读法两份原件都可读;新读法整数号 1 数量 7、重量 21。
CONTRACT_OLD = {"quantity": {"01": 7, "1": 9}, "weight": {"01": 20, "1": 21}}
CONTRACT_NEW = {"quantity": {1: 7}, "weight": {1: 21}}


class PermitError(Exception):
    """缺相应许可或补抄与原票冲突;携带冲突键与来源,不发布底档。"""

    def __init__(self, message, conflicts=()):
        super().__init__(message)
        self.conflicts = list(conflicts)


class ContractError(Exception):
    """没有符合共同约定的方案;携带各签单候选的核验细节。"""

    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail


@dataclass(frozen=True)
class Permit:
    """单路补抄许可:准许在指定映射增加一份原键原值。"""

    map_name: str
    key: str
    value: int


@dataclass(frozen=True)
class SignedOrder:
    """签单:费用、正常原票顺序、旧遍历顺序锁定(None 为不锁)、签准补抄。"""

    ticket: str
    fee: int
    ticket_sequence: tuple
    locked_old_order: tuple | None
    permits: tuple = ()


# 两张可用签单。S1 不锁旧遍历顺序,乙、甲顺序加一份乙重量补抄,费用 1;
# S2 要求旧遍历顺序确为 "01"、"1",甲、乙并补抄甲数量,费用 2。
SIGNED_ORDERS = (
    SignedOrder("S1", 1, ("乙", "甲"), None, (Permit("weight", "1", 21),)),
    SignedOrder("S2", 2, ("甲", "乙"), ("01", "1"), (Permit("quantity", "01", 7),)),
)


@dataclass(frozen=True)
class Entry:
    map_name: str
    key: str
    value: int
    source: str


@dataclass
class Plan:
    order: SignedOrder
    entries: dict = field(default_factory=dict)


@dataclass
class WriteLog:
    segments: list = field(default_factory=list)
    total_bytes: int = 0
    passes: int = 1
    intermediate_rewrites: int = 0
    backpatch_bytes: int = 0

    def as_dict(self):
        return {
            "segments": [dict(s) for s in self.segments],
            "total_bytes": self.total_bytes,
            "passes": self.passes,
            "intermediate_rewrites": self.intermediate_rewrites,
            "backpatch_bytes": self.backpatch_bytes,
        }


def _original_for(key, map_name):
    for party, orig in ORIGINALS.items():
        if orig["key"] == key:
            return party, orig[map_name]
    return None, None


def _traversal(entry_list):
    seen = []
    for entry in entry_list:
        if entry.key not in seen:
            seen.append(entry.key)
    return seen


def plan_archive(order, requested_copies=(), extra_shelves=()):
    """按签单规划条目顺序;缺许可或违反锁定时抛 PermitError。

    规划只在内存中进行,不写出任何中间文件。
    """
    entries = {m: [] for m in MAPS}
    for party in order.ticket_sequence:
        if party not in ORIGINALS:
            raise PermitError(
                f"签单 {order.ticket} 含未知原票 {party!r}",
                conflicts=[{"map": m, "key": party, "value": None,
                            "sources": [f"签单{order.ticket}", "原票底档"]} for m in MAPS],
            )
        orig = ORIGINALS[party]
        for m in MAPS:
            entries[m].append(Entry(m, orig["key"], orig[m], f"{party}原票"))
    for key, qty, wt in extra_shelves:
        entries["quantity"].append(Entry("quantity", key, qty, "独立货架原票"))
        entries["weight"].append(Entry("weight", key, wt, "独立货架原票"))

    grants = list(order.permits)
    copies = []
    for permit in order.permits:  # 签单自带补抄,费用已计,占用对应许可
        grants.remove(permit)
        copies.append(permit)
    for req in requested_copies:  # 额外补抄请求须另有签准
        if req in grants:
            grants.remove(req)
            copies.append(req)
            continue
        party, _ = _original_for(req.key, req.map_name)
        raise PermitError(
            f"缺相应许可:{MAP_CN[req.map_name]}补抄 {req.key!r}:{req.value} "
            f"不在签单 {order.ticket} 准许范围,不发布底档",
            conflicts=[{
                "map": req.map_name, "key": req.key, "value": req.value,
                "sources": [f"{party}原票" if party else "无此原键", "未签准补抄请求"],
            }],
        )
    for permit in copies:
        party, orig_val = _original_for(permit.key, permit.map_name)
        if party is None or orig_val != permit.value:
            raise PermitError(
                f"补抄须为原键原值:{permit.key!r}:{permit.value} 与原票冲突,不发布底档",
                conflicts=[{
                    "map": permit.map_name, "key": permit.key, "value": permit.value,
                    "sources": [f"{party}原票" if party else "无此原键",
                                f"签单{order.ticket}补抄"],
                }],
            )
        entries[permit.map_name].append(Entry(
            permit.map_name, permit.key, permit.value,
            f"{party}{MAP_CN[permit.map_name]}补抄@{order.ticket}"))

    if order.locked_old_order is not None:
        for m in MAPS:
            trav = tuple(_traversal(entries[m]))
            if trav != tuple(order.locked_old_order):
                raise PermitError(
                    f"签单 {order.ticket} 要求旧遍历顺序 {list(order.locked_old_order)},"
                    f"{MAP_CN[m]}实际为 {list(trav)},不发布底档",
                    conflicts=[{
                        "map": m, "key": key, "value": None,
                        "sources": ["签单锁定顺序", "实际遍历顺序"],
                    } for key in dict.fromkeys(list(order.locked_old_order) + list(trav))],
                )
    return Plan(order=order, entries=entries)


def iter_segments(plan, message_name=MESSAGE_NAME):
    """按序产出 (标签, 字节段);大批归档时逐段消费,无需整卷中间文件。"""
    meta = {"version": 1, "name": message_name,
            "ttype": TMessageType.REPLY, "seqid": 1}
    head = '{"metadata":' + json.dumps(meta, separators=(",", ":")) + ',"payload":{'
    yield "message-head", head.encode("utf-8")
    for index, map_name in enumerate(MAPS):
        yield f"map-open:{map_name}", f'"{map_name}":['.encode("utf-8")
        for pos, entry in enumerate(plan.entries[map_name], 1):
            data = json.dumps({"key": entry.key, "value": entry.value},
                              separators=(",", ":"))
            segment = ("," if pos > 1 else "") + data
            yield f"{map_name}[{pos}]:{entry.source}", segment.encode("utf-8")
        yield f"map-close:{map_name}", b"]," if index == 0 else b"]"
    yield "message-tail", b"}}"


def serialize_plan(plan, message_name=MESSAGE_NAME):
    body = b"".join(data for _, data in iter_segments(plan, message_name))
    return struct.pack("!I", len(body)) + body


def write_archive(path, plan, message_name=MESSAGE_NAME):
    """单趟流式写出:先占位长度,逐段写入,最后回补 4 字节长度前缀。

    整卷只过一遍,不反复写出中间文件;返回实际写出量。
    """
    log = WriteLog()
    offset = 0
    with open(path, "wb") as fh:
        fh.write(b"\x00" * 4)
        log.segments.append({"label": "length-placeholder", "offset": 0, "nbytes": 4})
        offset += 4
        for label, data in iter_segments(plan, message_name):
            fh.write(data)
            log.segments.append({"label": label, "offset": offset, "nbytes": len(data)})
            offset += len(data)
        log.total_bytes = offset
        fh.seek(0)
        fh.write(struct.pack("!I", offset - 4))
        log.backpatch_bytes = 4
    return log


_SPEC_CACHE = {}


def _load_spec(kind):
    if kind not in _SPEC_CACHE:
        path = OLD_SPEC_PATH if kind == "old" else NEW_SPEC_PATH
        _SPEC_CACHE[kind] = thriftpy2.load(path, module_name=f"shelf_archive_{kind}_thrift")
    return _SPEC_CACHE[kind]


def read_message_bytes(blob, kind):
    """照原入口读:thriftpy2.load 的模块 + TJSONProtocolFactory。

    kind="old" 按字符串货架号读;kind="new" 按整数号读。
    """
    spec = _load_spec(kind)
    proto = TJSONProtocolFactory().get_protocol(TMemoryBuffer(blob))
    name, mtype, seqid = proto.read_message_begin()
    obj = spec.ShelfArchive()
    proto.read_struct(obj)
    return {
        "message": {"name": name, "ttype": mtype, "seqid": seqid},
        "quantity": dict(obj.quantity),
        "weight": dict(obj.weight),
    }


def occurrences_from_bytes(blob):
    """从成品字节查回每份映射的全部出现(原字面键、值、位置)。"""
    (size,) = struct.unpack("!I", blob[:4])
    if size != len(blob) - 4:
        raise ValueError(f"长度前缀 {size} 与成品实际 {len(blob) - 4} 不符")
    doc = json.loads(blob[4:].decode("utf-8"))
    result = {}
    for map_name in MAPS:
        result[map_name] = [
            {"pos": pos, "key": pair["key"], "value": pair["value"]}
            for pos, pair in enumerate(doc["payload"][map_name], 1)
        ]
    return result


def effective_view(occurrences, normalize):
    """按读法归并键(旧:原样字符串;新:int),后出现为真正生效。"""
    view = {}
    for map_name in MAPS:
        winner = {}
        for occ in occurrences[map_name]:
            winner[normalize(occ["key"])] = occ
        view[map_name] = {
            key: {"value": occ["value"], "pos": occ["pos"]}
            for key, occ in winner.items()
        }
    return view


def annotate_sources(occurrences):
    """只凭成品字节为每次出现标注来源:原票 / 补抄 / 独立货架 / 外来。"""
    annotated = {}
    for map_name in MAPS:
        seen = {}
        items = []
        for occ in occurrences[map_name]:
            party, orig_val = _original_for(occ["key"], map_name)
            if party is not None and orig_val == occ["value"]:
                count = seen.get(occ["key"], 0)
                source = f"{party}原票" if count == 0 else f"{party}{MAP_CN[map_name]}补抄"
                seen[occ["key"]] = count + 1
            elif party is None:
                source = "独立货架原票"
            else:
                source = f"外来(与{party}原票冲突)"
            items.append(dict(occ, source=source))
        annotated[map_name] = items
    return annotated


def verify_contract(old_read, new_read, occurrences):
    """共同约定核验:两种真实读法一致,且新旧两端各自满足约定。"""
    old_view = effective_view(occurrences, lambda k: k)
    new_view = effective_view(occurrences, int)
    problems = []
    for map_name in MAPS:
        old_values = {k: v["value"] for k, v in old_view[map_name].items()}
        new_values = {k: v["value"] for k, v in new_view[map_name].items()}
        if old_read[map_name] != old_values:
            problems.append(f"{MAP_CN[map_name]}旧入口读回 {old_read[map_name]} "
                            f"与出现位置归并 {old_values} 不一致")
        if new_read[map_name] != new_values:
            problems.append(f"{MAP_CN[map_name]}新入口读回 {new_read[map_name]} "
                            f"与出现位置归并 {new_values} 不一致")
        for key, value in CONTRACT_OLD[map_name].items():
            if old_values.get(key) != value:
                problems.append(f"旧端{MAP_CN[map_name]}缺原件 {key!r}:{value},"
                                f"实为 {old_values.get(key)!r}")
        for key, value in CONTRACT_NEW[map_name].items():
            if new_values.get(key) != value:
                problems.append(f"新端{MAP_CN[map_name]}整数号 {key} 应为 {value},"
                                f"实为 {new_values.get(key)!r}")
    conflicts = []
    for map_name in MAPS:
        by_int = {}
        for occ in occurrences[map_name]:
            by_int.setdefault(int(occ["key"]), []).append(occ)
        for int_key, occs in sorted(by_int.items()):
            literals = sorted({o["key"] for o in occs})
            if len(literals) > 1:
                conflicts.append({
                    "map": map_name, "int_key": int_key, "literal_keys": literals,
                    "positions": [o["pos"] for o in occs],
                    "effective_pos": occs[-1]["pos"],
                })
    return {"ok": not problems, "problems": problems, "conflicts": conflicts,
            "old_effective": old_view, "new_effective": new_view}


def evaluate_order(order, requested_copies=(), extra_shelves=()):
    """规划并序列化候选,凭两种真实读法核验(全部在内存,不写文件)。"""
    plan = plan_archive(order, requested_copies, extra_shelves)
    blob = serialize_plan(plan)
    occurrences = occurrences_from_bytes(blob)
    old_read = read_message_bytes(blob, "old")
    new_read = read_message_bytes(blob, "new")
    contract = verify_contract(old_read, new_read, occurrences)
    return plan, blob, contract


def reopen_verify(path):
    """成品重开记录:重开文件,凭两种真实读法查回并核验共同约定。"""
    with open(path, "rb") as fh:
        blob = fh.read()
    occurrences = occurrences_from_bytes(blob)
    old_read = read_message_bytes(blob, "old")
    new_read = read_message_bytes(blob, "new")
    contract = verify_contract(old_read, new_read, occurrences)
    return {
        "path": path,
        "size": len(blob),
        "sha256": hashlib.sha256(blob).hexdigest(),
        "old_read": old_read,
        "new_read": new_read,
        "occurrences": annotate_sources(occurrences),
        "old_effective": contract["old_effective"],
        "new_effective": contract["new_effective"],
        "contract": {k: contract[k] for k in ("ok", "problems", "conflicts")},
    }


def build(out_dir=DEFAULT_OUT_DIR, order_ticket="auto", requested_copies=(), extra_shelves=()):
    """选定最低费用签单(平手按签单原票序),流式写出并核验后发布。"""
    if order_ticket == "auto":
        orders = list(SIGNED_ORDERS)
    else:
        orders = [o for o in SIGNED_ORDERS if o.ticket == order_ticket]
        if not orders:
            raise PermitError(f"无此签单 {order_ticket!r}",
                              conflicts=[{"map": None, "key": order_ticket, "value": None,
                                          "sources": ["请求", "签单底档"]}])
    candidates = []
    permit_errors = []
    for order in orders:  # 按签单原票序评估
        try:
            plan, blob, contract = evaluate_order(order, requested_copies,
                                                  extra_shelves)
        except PermitError as exc:
            permit_errors.append(exc)
            continue
        candidates.append({"order": order, "plan": plan, "blob": blob,
                           "contract": contract})
    if not candidates and permit_errors:
        raise permit_errors[0]
    conforming = [c for c in candidates if c["contract"]["ok"]]
    if not conforming:
        raise ContractError(
            "没有符合共同约定的签单,不向任一端发布底档",
            detail=[{"ticket": c["order"].ticket, "fee": c["order"].fee,
                     "problems": c["contract"]["problems"]} for c in candidates],
        )
    chosen = min(conforming, key=lambda c: c["order"].fee)  # 平手保持原票序
    order = chosen["order"]

    os.makedirs(out_dir, exist_ok=True)
    tmp_path = os.path.join(out_dir, ARTIFACT_NAME + ".tmp")
    final_path = os.path.join(out_dir, ARTIFACT_NAME)
    write_log = write_archive(tmp_path, chosen["plan"])
    reopen = reopen_verify(tmp_path)  # 成品重开核验通过才发布
    if not reopen["contract"]["ok"]:
        os.unlink(tmp_path)
        raise ContractError("成品重开核验未过,不发布底档",
                            detail=reopen["contract"]["problems"])
    os.replace(tmp_path, final_path)
    reopen["path"] = final_path

    report = {
        "artifact": {"path": final_path, "size": reopen["size"],
                     "sha256": reopen["sha256"]},
        "signed_order": {"ticket": order.ticket, "fee": order.fee,
                         "ticket_sequence": list(order.ticket_sequence),
                         "locked_old_order": (list(order.locked_old_order)
                                              if order.locked_old_order else None),
                         "permits": [dict(p._asdict()) if hasattr(p, "_asdict") else
                                     {"map_name": p.map_name, "key": p.key, "value": p.value}
                                     for p in order.permits]},
        "candidates": [{"ticket": c["order"].ticket, "fee": c["order"].fee,
                        "conforms": c["contract"]["ok"]} for c in candidates],
        "write_log": write_log.as_dict(),
        "reopen_record": reopen,
    }
    report_path = os.path.join(out_dir, REPORT_NAME)
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return report
