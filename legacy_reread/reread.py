"""用真实 :class:`pymarc.MARCReader` 回读。

每条记录按供应批说明里获准的口径读：信 leader（MARC-8 分支）或
``force_utf8=True`` 强制 UTF-8，``utf8_handling`` 固定 ``"strict"``。
回读结果把四类信息分开：

1. 字节来源（整条 hex 与字段级原始字节）；
2. 字段目录长度（目录项数与字节数，直接从 leader 基地址推导）；
3. 空读结果（输入为空，``MARCReader`` 抛 ``StopIteration``）；
4. 错误读结果（strict 下解码失败，permissive 下返回 ``None`` 并
   在 ``current_exception`` 留异常）。
"""

from dataclasses import dataclass
from io import BytesIO

from pymarc import MARCReader
from pymarc.constants import LEADER_LEN, SUBFIELD_INDICATOR

from legacy_reread.model import FieldRef, ReadResult


@dataclass(frozen=True)
class Policy:
    """一条获准的解码口径。"""

    name: str
    force_utf8: bool = False
    utf8_handling: str = "strict"
    file_encoding: str = "iso8859-1"
    hide_utf8_warnings: bool = False
    description: str = ""


APPROVED_POLICIES = {
    "marc8_leader": Policy(
        name="marc8_leader",
        force_utf8=False,
        hide_utf8_warnings=True,
        description="信 leader 第 9 位：空格走 MARC-8（pymarc 末尾做 NFC）",
    ),
    "utf8_forced": Policy(
        name="utf8_forced",
        force_utf8=True,
        description="leader 未标 a 但供应批说明担责：强制 UTF-8 strict",
    ),
    "explicit_cp1251": Policy(
        name="explicit_cp1251",
        force_utf8=False,
        file_encoding="cp1251",
        description="普通显式已知编码：file_encoding 直解，读法照旧",
    ),
}


def _directory_entries(raw):
    """按目录顺序返回 ``[(tag, length, offset), ...]``（含重复 tag）。"""
    base_address = int(raw[12:17])
    directory = raw[LEADER_LEN : base_address - 1].decode("ascii")
    entries = []
    for start in range(0, len(directory), 12):
        entry = directory[start : start + 12]
        entries.append((entry[0:3], int(entry[3:7]), int(entry[7:12])))
    return entries, base_address, len(directory)


def _subfield_raw_bytes(field_raw):
    """从数据字段原始字节切出 ``{code: raw_bytes}``（保留原字节）。"""
    parts = field_raw.split(SUBFIELD_INDICATOR.encode("ascii"))
    result = {}
    for chunk in parts[1:]:  # 第 0 段是两位指示符
        if chunk:
            result[chunk[0:1].decode("ascii")] = chunk[1:]
    return result


def _build_refs(volume_id, record, raw, policy_name):
    """把解码字段与目录偏移对齐，生成带原字节的 :class:`FieldRef`。"""
    entries, base_address, _ = _directory_entries(raw)
    refs = {}
    occurrence = {}
    for field, (tag, length, offset) in zip(record.fields, entries):
        occ = occurrence.get(tag, 0)
        occurrence[tag] = occ + 1
        field_raw = raw[base_address + offset : base_address + offset + length - 1]
        event = "%s#%s[%d]" % (volume_id, tag, occ)
        if field.is_control_field():
            identity = (volume_id, tag, occ, "data")
            refs[identity] = FieldRef(
                volume_id=volume_id,
                tag=tag,
                occurrence=occ,
                subfield="data",
                raw_bytes=field_raw,
                display=field.data,
                cataloging_event=event,
                source_policy=policy_name,
            )
            continue
        sub_raw = _subfield_raw_bytes(field_raw)
        for code, value in field:
            identity = (volume_id, tag, occ, code)
            refs[identity] = FieldRef(
                volume_id=volume_id,
                tag=tag,
                occurrence=occ,
                subfield=code,
                raw_bytes=sub_raw.get(code, b""),
                display=value,
                cataloging_event=event,
                source_policy=policy_name,
            )
    return refs


def reread(volume_or_raw, policy, volume_id=None):
    """按 ``policy`` 用真实 MARCReader 回读一条记录。

    固定 ``to_unicode=True``、``utf8_handling="strict"``；
    ``permissive=True`` 使错误记录变成 ``status="error"`` 的结果而不是
    中断迭代，异常类型与出错 chunk 单独留存。空输入得到
    ``status="empty"``。
    """
    if isinstance(volume_or_raw, dict):
        raw = volume_or_raw["raw"]
        volume_id = volume_or_raw["volume_id"]
    else:
        raw = volume_or_raw

    result = ReadResult(
        volume_id=volume_id or "AD-HOC",
        policy=policy.name,
        force_utf8=policy.force_utf8,
        utf8_handling=policy.utf8_handling,
        file_encoding=policy.file_encoding,
        source_bytes=raw,
        status="ok",
    )
    if not raw:
        result.status = "empty"
        return result

    try:
        entries, _, directory_len = _directory_entries(raw)
        result.directory_entry_count = len(entries)
        result.directory_byte_len = directory_len
    except (ValueError, UnicodeDecodeError):
        result.directory_entry_count = 0
        result.directory_byte_len = 0

    reader = MARCReader(
        BytesIO(raw),
        to_unicode=True,
        force_utf8=policy.force_utf8,
        hide_utf8_warnings=policy.hide_utf8_warnings,
        utf8_handling=policy.utf8_handling,
        file_encoding=policy.file_encoding,
        permissive=True,
    )
    try:
        record = next(reader)
    except StopIteration:
        result.status = "empty"
        return result
    except Exception as ex:  # 长度/leader 层面的硬错误
        result.status = "error"
        result.exception_type = type(ex).__name__
        result.exception_message = str(ex)
        result.error_chunk_hex = raw.hex(" ")
        return result

    if record is None:
        result.status = "error"
        ex = reader.current_exception
        result.exception_type = type(ex).__name__
        result.exception_message = str(ex)
        result.error_chunk_hex = reader.current_chunk.hex(" ")
        return result

    result.leader = str(record.leader)
    result.coding_flag = record.leader[9]
    result.field_refs = _build_refs(volume_id, record, raw, policy.name)
    return result


def strict_reader_raises(raw, policy):
    """非 permissive 的真实 strict 读法：返回实际抛出的异常类型。"""
    reader = MARCReader(
        BytesIO(raw),
        to_unicode=True,
        force_utf8=policy.force_utf8,
        hide_utf8_warnings=policy.hide_utf8_warnings,
        utf8_handling=policy.utf8_handling,
        file_encoding=policy.file_encoding,
        permissive=False,
    )
    try:
        next(reader)
    except Exception as ex:
        return type(ex), str(ex)
    return None, ""


def index_results(results):
    """把多卷回读结果合并成 ``{identity: FieldRef}`` 索引。"""
    index = {}
    for result in results.values():
        index.update(result.field_refs)
    return index