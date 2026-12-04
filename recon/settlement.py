"""盘后交割报文生成与双柜（交易台 / 清算台）对账校验。

约束（来自业务签批）：

* 同一批 ExecutionReport 只允许一个 347（MessageEncoding），候选 ``UTF-8`` / ``latin-1``。
* 交易台：普通字段按 UTF-8 读，Encoded* 字段（含 355）按 347 读
  —— 对应 ``Codec(decode_as='UTF-8')``。
* 清算台：整个报文按 347 读
  —— 对应 ``Codec(decode_all_as_347=True)``。
* 人类备注只允许按已签位置放在 58（Text，UTF-8）或 354/355（EncodedText，
  本小样 355 只接受一个字节）；共用同一订单回报模板的多笔回报共用同一位置选择。
* 37 OrderID / 17 ExecID / 150 ExecType / 39 OrdStatus 必须原样回读。
* 354、9、10 一律按实际写出的字节计算；签过的空字段（如 30=）保留。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import pyfixmsg
from pyfixmsg.codecs.stringfix import Codec

SOH = b'\x01'

TAG_BEGINSTRING = 8
TAG_BODYLENGTH = 9
TAG_MSGTYPE = 35
TAG_MSGENCODING = 347
TAG_TEXT = 58
TAG_ENCODED_TEXT_LEN = 354
TAG_ENCODED_TEXT = 355
TAG_CHECKSUM = 10

TRADING_DESK = 'trading_desk'
CLEARING_DESK = 'clearing_desk'

UTF8 = 'UTF-8'
LATIN1 = 'latin-1'
ENCODING_CANDIDATES = (UTF8, LATIN1)

# 本小样清算柜每批 355 字节总限额（可在 deliver_batch 时覆盖）。
CLEARING_355_BATCH_QUOTA_BYTES = 8

# 交易台现成 Codec：普通字段 UTF-8，Encoded* 按 347。
TRADING_CODEC = Codec(decode_as=UTF8)
# 清算台现成 Codec：整个报文按 347。
CLEARING_CODEC = Codec(decode_all_as_347=True)
# 普通 pyfixmsg 解析（默认 UTF-8），做原对照。
PLAIN_CODEC = Codec()


class SettlementError(Exception):
    """交割报文无法满足双柜或配额约束。"""


@dataclass(frozen=True)
class Template:
    """订单回报模板：共用模板的回报共用人类备注位置（58 或 355）。"""

    template_id: str
    human_note_slot: int  # 只能是 TAG_TEXT(58) 或 TAG_ENCODED_TEXT(355)

    def __post_init__(self) -> None:
        if self.human_note_slot not in (TAG_TEXT, TAG_ENCODED_TEXT):
            raise SettlementError(
                '模板 %s 的人类备注位置只允许 58 或 355，收到 %s'
                % (self.template_id, self.human_note_slot))


@dataclass(frozen=True)
class Report:
    """一笔 ExecutionReport 成交/撤单回报的已签内容。"""

    template_id: str
    order_id: str          # 37
    exec_id: str           # 17
    exec_type: str         # 150，F=成交 / 4=撤单
    ord_status: str        # 39
    symbol: str            # 55
    side: str              # 54
    last_px: str           # 31
    last_qty: str          # 32
    seq_num: int           # 34
    send_time: str         # 52
    human_note: Optional[str] = None
    # 独立清算备注（单独审批、位置固定在 58），不受模板人类备注位置改动影响。
    clearing_note_58: Optional[str] = None
    signed_empty_tags: Tuple[int, ...] = (30,)

    @property
    def is_cancel(self) -> bool:
        return self.exec_type == '4'


@dataclass
class DeskFailure:
    """单条回报在某个接收台的失真证据。"""

    order_id: str
    exec_id: str
    desk: str
    reason: str


@dataclass
class EncodingVerdict:
    encoding: str
    feasible: bool
    failures: List[DeskFailure] = field(default_factory=list)
    batch_355_bytes: int = 0


@dataclass
class BatchSolution:
    feasible: bool
    chosen_encoding: Optional[str]
    verdicts: List[EncodingVerdict]
    rejection: Optional[str] = None


@dataclass(frozen=True)
class Approval:
    approval_id: str
    order_index: int
    description: str


# --------------------------------------------------------------------------- #
# 序列化：354 / 9 / 10 全部按实际写出字节计算
# --------------------------------------------------------------------------- #

def _raw_fields(report: Report, template: Template, encoding: str
                ) -> List[Tuple[int, bytes]]:
    """把回报展开成有序 (tag, 原始字节值)，不含 8/9/10；355 保持原始字节。"""
    fields: List[Tuple[int, bytes]] = [
        (TAG_MSGTYPE, b'8'),
        (49, b'BRK'),
        (56, b'DESK'),
        (34, str(report.seq_num).encode('ascii')),
        (52, report.send_time.encode('ascii')),
        (TAG_MSGENCODING, encoding.encode('ascii')),
        (37, report.order_id.encode('ascii')),
        (17, report.exec_id.encode('ascii')),
        (150, report.exec_type.encode('ascii')),
        (39, report.ord_status.encode('ascii')),
        (55, report.symbol.encode('ascii')),
        (54, report.side.encode('ascii')),
        (31, report.last_px.encode('ascii')),
        (32, report.last_qty.encode('ascii')),
    ]
    for empty_tag in report.signed_empty_tags:
        fields.append((empty_tag, b''))

    if report.clearing_note_58 is not None:
        # 独立清算备注签在 58；58 是普通 Text 字段，规范字节为 UTF-8。
        fields.append((TAG_TEXT, report.clearing_note_58.encode('UTF-8')))

    if report.human_note is not None:
        if template.human_note_slot == TAG_TEXT:
            if report.clearing_note_58 is not None:
                raise SettlementError(
                    '订单 %s 回报 %s 的人类备注与独立清算备注不能挤进同一位置 58'
                    % (report.order_id, report.exec_id))
            fields.append((TAG_TEXT, report.human_note.encode('UTF-8')))
        else:
            raw_note = report.human_note.encode(encoding)
            # 354 先占位，serialise_soh 在写出 355 前按实际字节复核盖章。
            fields.append((TAG_ENCODED_TEXT_LEN, str(len(raw_note)).encode('ascii')))
            fields.append((TAG_ENCODED_TEXT, raw_note))
    return fields


def _join_field(tag: int, value: bytes) -> bytes:
    return str(tag).encode('ascii') + b'=' + value + SOH


def _restamp_354(body_so_far: bytearray, encoded_value: bytes) -> bytearray:
    marker = b'354='
    idx = body_so_far.rfind(marker)
    if idx < 0:
        raise SettlementError('355 缺少配对的 354 EncodedTextLen')
    end = body_so_far.index(SOH, idx)
    actual = str(len(encoded_value)).encode('ascii')
    rebuilt = bytearray(body_so_far[:idx])
    rebuilt += marker + actual + SOH
    rebuilt += body_so_far[end + 1:]
    return rebuilt


def _assemble(body_fields: Sequence[Tuple[int, bytes]]) -> bytes:
    body = bytearray()
    for tag, value in body_fields:
        if tag == TAG_ENCODED_TEXT:
            body = _restamp_354(body, value)
        body += _join_field(tag, value)
    body_bytes = bytes(body)
    prefix = (_join_field(TAG_BEGINSTRING, b'FIX.4.4')
              + _join_field(TAG_BODYLENGTH, str(len(body_bytes)).encode('ascii'))
              + body_bytes)
    return prefix + _join_field(TAG_CHECKSUM,
                                ('%03d' % (sum(prefix) % 256)).encode('ascii'))


def serialise_soh(report: Report, template: Template, encoding: str) -> bytes:
    """生成 SOH 分隔的真实交割报文，354/9/10 按实际写出字节盖章。"""
    return _assemble(_raw_fields(report, template, encoding))


# --------------------------------------------------------------------------- #
# 独立复核：从最终字节反算 354 / 9 / 10，不信任序列化器自己的计数
# --------------------------------------------------------------------------- #

def split_fields(wire: bytes) -> List[Tuple[int, bytes]]:
    fields = []
    for chunk in wire.split(SOH):
        if not chunk:
            continue
        tag_bytes, sep, value = chunk.partition(b'=')
        if not sep:
            raise SettlementError('非法字段 %r' % chunk)
        fields.append((int(tag_bytes), value))
    return fields


def audit_wire_bytes(wire: bytes) -> Dict[int, object]:
    """对最终报文做独立字节审计：354 实际长度、9 体长度、10 校验和、347 唯一性。"""
    fields = split_fields(wire)
    values = dict(fields)

    body_length_span = wire.index(SOH, wire.index(b'9=') + 1) + 1
    checksum_start = wire.index(b'10=')
    actual_body_length = checksum_start - body_length_span
    actual_checksum = sum(wire[:checksum_start]) % 256

    result = {
        9: int(values[TAG_BODYLENGTH]),
        'actual_9': actual_body_length,
        10: values[TAG_CHECKSUM].decode('ascii'),
        'actual_10': '%03d' % actual_checksum,
        347: values[TAG_MSGENCODING].decode('ascii'),
        '347_occurrences': sum(1 for tag, _ in fields if tag == TAG_MSGENCODING),
    }
    if TAG_ENCODED_TEXT in values:
        result[354] = int(values[TAG_ENCODED_TEXT_LEN])
        result['actual_354'] = len(values[TAG_ENCODED_TEXT])
        result['355_raw'] = values[TAG_ENCODED_TEXT]
    return result


# --------------------------------------------------------------------------- #
# 双柜解析与回执核对
# --------------------------------------------------------------------------- #

def _check_note(desk: str, parsed: Dict[int, str], report: Report,
                template: Template) -> Optional[DeskFailure]:
    if report.human_note is None:
        if template.human_note_slot == TAG_ENCODED_TEXT and TAG_ENCODED_TEXT in parsed:
            return DeskFailure(report.order_id, report.exec_id, desk,
                               '无人类备注却出现 355，位置被挤占')
        return None
    if template.human_note_slot == TAG_TEXT:
        got = parsed.get(TAG_TEXT)
        if got != report.human_note:
            return DeskFailure(report.order_id, report.exec_id, desk,
                               '58 备注失真：%r != %r' % (got, report.human_note))
    else:
        got = parsed.get(TAG_ENCODED_TEXT)
        if got != report.human_note:
            return DeskFailure(report.order_id, report.exec_id, desk,
                               '355 备注失真：%r != %r' % (got, report.human_note))
    return None


def _parse_with(codec: Codec, desk: str, wire: bytes, report: Report
                ) -> Tuple[Optional[Dict[int, str]], Optional[DeskFailure]]:
    try:
        return codec.parse(bytes(wire)), None
    except UnicodeDecodeError as exc:
        return None, DeskFailure(report.order_id, report.exec_id, desk,
                                 '解码失败 %s' % exc.reason)


def verify_report(wire: bytes, report: Report, template: Template) -> Dict[str, object]:
    """两个现成 Codec 读同一份 SOH 真实副本，核对身份/状态/备注/空字段。

    返回 ``{'desks': {台名: 解析字典}, 'plain': 普通 Codec 对照结果}``。
    普通 Codec() 默认按 UTF-8 解码，遇 latin-1 单字节会抛 UnicodeDecodeError，
    该限制如实记录、不算双柜验收失败。
    """
    shared_copy = bytes(wire)
    desks: Dict[str, Dict[int, str]] = {}
    for desk, codec in ((TRADING_DESK, TRADING_CODEC),
                        (CLEARING_DESK, CLEARING_CODEC)):
        parsed, failure = _parse_with(codec, desk, shared_copy, report)
        if failure is not None:
            raise SettlementError(_format_failure(failure))
        desks[desk] = parsed
        for tag, expected in ((37, report.order_id), (17, report.exec_id),
                              (150, report.exec_type), (39, report.ord_status)):
            if parsed.get(tag) != expected:
                raise SettlementError(
                    '订单 %s 回报 %s 在 %s 字段 %s 回读不一致：%r != %r'
                    % (report.order_id, report.exec_id, desk, tag,
                       parsed.get(tag), expected))
        for empty_tag in report.signed_empty_tags:
            if parsed.get(empty_tag) != '':
                raise SettlementError(
                    '订单 %s 回报 %s 在 %s 丢失已签空字段 %s'
                    % (report.order_id, report.exec_id, desk, empty_tag))
        note_failure = _check_note(desk, parsed, report, template)
        if note_failure is not None:
            raise SettlementError(_format_failure(note_failure))
        if report.clearing_note_58 is not None and \
                parsed.get(TAG_TEXT) != report.clearing_note_58:
            raise SettlementError(
                '订单 %s 回报 %s 在 %s 的独立清算备注 58 被挪动或失真'
                % (report.order_id, report.exec_id, desk))

    plain_result: Dict[str, object] = {'parsed': None, 'error': None}
    try:
        plain_result['parsed'] = PLAIN_CODEC.parse(shared_copy)
    except UnicodeDecodeError as exc:
        plain_result['error'] = '普通 Codec() 默认 UTF-8 无法解码该字节：%s' % exc.reason
    return {'desks': desks, 'plain': plain_result}


def _format_failure(failure: DeskFailure) -> str:
    return ('订单 %s 的回报 %s 在%s失真：%s'
            % (failure.order_id, failure.exec_id, failure.desk, failure.reason))


# --------------------------------------------------------------------------- #
# 整批可行性求解（所有无解证据均来自两个现成 Codec 的真实试读）
# --------------------------------------------------------------------------- #

def _try_parse(codec: Codec, wire: bytes) -> Optional[str]:
    try:
        codec.parse(bytes(wire))
    except UnicodeDecodeError as exc:
        return exc.reason
    return None


def _encoding_verdict(reports: Sequence[Report], templates: Dict[str, Template],
                      encoding: str) -> EncodingVerdict:
    failures: List[DeskFailure] = []
    batch_355_bytes = 0
    for report in reports:
        template = templates[report.template_id]

        if template.human_note_slot == TAG_ENCODED_TEXT and report.human_note is not None:
            raw_note = report.human_note.encode(encoding)
            batch_355_bytes += len(raw_note)
            if len(raw_note) != 1:
                # 形态一：按 347 正规编码 → 字节数超出 355 单字节栏位。
                failures.append(DeskFailure(
                    report.order_id, report.exec_id, TRADING_DESK,
                    '355 只接受一个字节；%s 下备注 %r 为 %d 字节 %s'
                    % (encoding, report.human_note, len(raw_note), raw_note.hex())))
                failures.append(DeskFailure(
                    report.order_id, report.exec_id, CLEARING_DESK,
                    '355 只接受一个字节；%s 下备注 %r 为 %d 字节 %s'
                    % (encoding, report.human_note, len(raw_note), raw_note.hex())))
                # 形态二：改用 latin-1 单字节塞进栏位 → 两台按 347 真实试读。
                latin1_raw = report.human_note.encode(LATIN1)
                probe_fields = [
                    (TAG_ENCODED_TEXT_LEN, b'1') if tag == TAG_ENCODED_TEXT_LEN
                    else (tag, latin1_raw if tag == TAG_ENCODED_TEXT else value)
                    for tag, value in _raw_fields(report, template, encoding)]
                probe_wire = _assemble(probe_fields)
                for desk, codec in ((TRADING_DESK, TRADING_CODEC),
                                    (CLEARING_DESK, CLEARING_CODEC)):
                    reason = _try_parse(codec, probe_wire)
                    if reason is not None:
                        failures.append(DeskFailure(
                            report.order_id, report.exec_id, desk,
                            'latin-1 单字节 0x%s 塞进 355 后按 %s 解码失败（%s）'
                            % (latin1_raw.hex(), encoding, reason)))
                continue

        # 正规形态实际生成并让两台现成 Codec 试读。
        wire = serialise_soh(report, template, encoding)
        for desk, codec in ((TRADING_DESK, TRADING_CODEC),
                            (CLEARING_DESK, CLEARING_CODEC)):
            parsed, failure = _parse_with(codec, desk, wire, report)
            if failure is not None:
                failures.append(failure)
                continue
            note_failure = _check_note(desk, parsed, report, template)
            if note_failure is not None:
                failures.append(note_failure)

        # 58 位置在 latin-1 候选下的反向实证：UTF-8 字节已令清算台 mojibake
        # （上面的 _check_note 已记录）；改放 latin-1 单字节则交易台立即炸。
        if encoding == LATIN1 and template.human_note_slot == TAG_TEXT \
                and report.human_note is not None:
            latin1_fields = [
                (tag, report.human_note.encode(LATIN1) if tag == TAG_TEXT else value)
                for tag, value in _raw_fields(report, template, LATIN1)]
            reason = _try_parse(TRADING_CODEC, _assemble(latin1_fields))
            if reason is not None:
                failures.append(DeskFailure(
                    report.order_id, report.exec_id, TRADING_DESK,
                    '58 改放 latin-1 单字节 0x%s 则 UTF-8 解码失败（%s）；'
                    '保持 UTF-8 双字节则清算台读成 mojibake'
                    % (report.human_note.encode(LATIN1).hex(), reason)))
    return EncodingVerdict(encoding, not failures, failures, batch_355_bytes)


def solve_batch(reports: Sequence[Report], templates: Dict[str, Template]) -> BatchSolution:
    """按固定候选顺序 UTF-8 -> latin-1 求双柜可行的唯一 347。"""
    verdicts = [_encoding_verdict(reports, templates, enc)
                for enc in ENCODING_CANDIDATES]
    for verdict in verdicts:
        if verdict.feasible:
            return BatchSolution(True, verdict.encoding, verdicts)
    rejection_lines = ['整批无可行 347：']
    for verdict in verdicts:
        rejection_lines.append('  候选 %s：' % verdict.encoding)
        for failure in verdict.failures:
            rejection_lines.append('    - ' + _format_failure(failure))
    return BatchSolution(False, None, verdicts, '\n'.join(rejection_lines))


# --------------------------------------------------------------------------- #
# 审批与交割
# --------------------------------------------------------------------------- #

class ApprovalLedger:
    """确定顺序的审批链：未按序获批不得改模板、不得交割。"""

    def __init__(self) -> None:
        self._records: List[Approval] = []

    def grant(self, approval_id: str, description: str) -> Approval:
        record = Approval(approval_id, len(self._records), description)
        self._records.append(record)
        return record

    @property
    def records(self) -> Tuple[Approval, ...]:
        return tuple(self._records)


def template_slot_diff(before: Dict[str, Template],
                       after: Dict[str, Template]) -> List[Tuple[str, int, int]]:
    return [(template_id, old.human_note_slot, after[template_id].human_note_slot)
            for template_id, old in sorted(before.items())
            if old.human_note_slot != after[template_id].human_note_slot]


def _crosscheck_with_pyfixmsg(wire: bytes, exec_id: str) -> None:
    """用 pyfixmsg 自带 len_and_chsum 对原始字节复核 9/10（不经过 unicode 重编码）。"""
    raw_msg = {tag: value for tag, value in split_fields(wire) if tag not in (9, 10)}
    length, raw_checksum = pyfixmsg.len_and_chsum(raw_msg)
    audit = audit_wire_bytes(wire)
    if length != audit[9]:
        raise SettlementError(
            '回报 %s 的 9 与 pyfixmsg.len_and_chsum 不一致：%s != %s'
            % (exec_id, length, audit[9]))
    if '%03d' % (raw_checksum % 256) != audit[10]:
        raise SettlementError(
            '回报 %s 的 10 与 pyfixmsg.len_and_chsum 不一致：%03d != %s'
            % (exec_id, raw_checksum % 256, audit[10]))


def deliver_batch(reports: Sequence[Report], templates: Dict[str, Template],
                  ledger: ApprovalLedger,
                  quota_bytes: int = CLEARING_355_BATCH_QUOTA_BYTES
                  ) -> Tuple[bytes, Dict[Tuple[str, str], Dict[str, object]]]:
    """生成两柜共用的一份 SOH 交割报文并完成全部验收，返回报文与双柜回执。"""
    solution = solve_batch(reports, templates)
    if not solution.feasible:
        raise SettlementError(solution.rejection)
    if not ledger.records:
        raise SettlementError('批次尚未取得任何审批，不能交割')

    wires: List[bytes] = []
    receipts: Dict[Tuple[str, str], Dict[str, object]] = {}
    total_355 = 0
    encodings = set()
    for report in reports:
        template = templates[report.template_id]
        wire = serialise_soh(report, template, solution.chosen_encoding)
        audit = audit_wire_bytes(wire)
        if audit[9] != audit['actual_9']:
            raise SettlementError('回报 %s 的 9 与实际字节不符' % report.exec_id)
        if audit[10] != audit['actual_10']:
            raise SettlementError('回报 %s 的 10 与实际字节不符' % report.exec_id)
        if audit['347_occurrences'] != 1:
            raise SettlementError('回报 %s 的 347 不唯一' % report.exec_id)
        if 'actual_354' in audit and audit[354] != audit['actual_354']:
            raise SettlementError('回报 %s 的 354 与 355 实际字节不符' % report.exec_id)
        _crosscheck_with_pyfixmsg(wire, report.exec_id)
        encodings.add(audit[347])
        total_355 += audit.get('actual_354', 0)
        receipts[(report.order_id, report.exec_id)] = verify_report(wire, report, template)
        wires.append(wire)

    if encodings != {solution.chosen_encoding}:
        raise SettlementError('同批出现多个 347：%r' % encodings)
    if total_355 > quota_bytes:
        raise SettlementError(
            '清算柜每批 355 字节限额 %s 被突破：实际 %s 字节'
            % (quota_bytes, total_355))

    return b''.join(wires), receipts


def attach_receipts(reports: Sequence[Report],
                    receipts: Dict[Tuple[str, str], Dict[str, object]],
                    desk: str) -> Dict[str, Dict[str, Dict[int, str]]]:
    """按 (OrderID, ExecID) 把真实回执挂回原订单，拒绝按备注内容错配。"""
    book: Dict[str, Dict[str, Dict[int, str]]] = {}
    for report in reports:
        key = (report.order_id, report.exec_id)
        if key not in receipts:
            raise SettlementError('回报 %s 找不到回执' % report.exec_id)
        parsed = receipts[key]['desks'][desk]
        if parsed[37] != report.order_id or parsed[17] != report.exec_id:
            raise SettlementError('回报 %s 回执身份错配' % report.exec_id)
        if parsed[150] != report.exec_type or parsed[39] != report.ord_status:
            raise SettlementError('回报 %s 成交/撤单状态错配' % report.exec_id)
        book.setdefault(report.order_id, {})[report.exec_id] = parsed
    return book
