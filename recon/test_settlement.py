"""盘后交割双柜对账的 pytest 验收。

叙事顺序（与业务签批一致）：
1. 阶段一：E1 备注 é 只准放 58（UTF-8 两柜可读）；E2 在 355 放 é、栏位单字节。
   整批无解，必须指出具体订单/回报/接收台的失真。
2. 审批 E1 备注移到 355：全批 347=latin-1，两柜都按单字节读 é。
3. 加入与 E1 共用模板、带独立清算备注的撤单 E3：模板改动不得挤位置、不得错配。
4. 验收 354/9/10 实际字节、347 唯一、355 每批配额、普通 Codec 对照。
"""
import pytest

from recon.settlement import (
    ApprovalLedger, CLEARING_355_BATCH_QUOTA_BYTES, CLEARING_CODEC,
    CLEARING_DESK, LATIN1, PLAIN_CODEC, Report, SettlementError, Template,
    TRADING_CODEC, TRADING_DESK, UTF8, attach_receipts, audit_wire_bytes,
    deliver_batch, serialise_soh, solve_batch, split_fields,
    template_slot_diff, verify_report, TAG_ENCODED_TEXT, TAG_TEXT,
)

TPL_A = 'TPL-A'
TPL_B = 'TPL-B'


def make_e1():
    return Report(
        template_id=TPL_A, order_id='A', exec_id='E1', exec_type='F',
        ord_status='2', symbol='600000', side='1', last_px='10.50',
        last_qty='1000', seq_num=1, send_time='20261205-16:00:00',
        human_note='\xe9')


def make_e2():
    return Report(
        template_id=TPL_B, order_id='B', exec_id='E2', exec_type='F',
        ord_status='2', symbol='000001', side='2', last_px='21.00',
        last_qty='200', seq_num=2, send_time='20261205-16:00:01',
        human_note='\xe9')


def make_e3_cancel():
    # 与 E1 共用 TPL-A 的撤单，同备注 é；另有单独审批的独立清算备注。
    return Report(
        template_id=TPL_A, order_id='C', exec_id='E3', exec_type='4',
        ord_status='4', symbol='600000', side='1', last_px='10.50',
        last_qty='1000', seq_num=3, send_time='20261205-16:00:02',
        human_note='\xe9', clearing_note_58='SETTLE-OK')


def phase_one_templates():
    return {TPL_A: Template(TPL_A, TAG_TEXT),       # E1 的 é 只准放 58
            TPL_B: Template(TPL_B, TAG_ENCODED_TEXT)}  # E2 的 é 在 355


# --------------------------------------------------------------------------- #
# 阶段一：无解诊断
# --------------------------------------------------------------------------- #

def test_phase1_utf8_e1_readable_by_both_desks():
    templates = phase_one_templates()
    wire = serialise_soh(make_e1(), templates[TPL_A], UTF8)
    result = verify_report(wire, make_e1(), templates[TPL_A])
    for desk in (TRADING_DESK, CLEARING_DESK):
        assert result['desks'][desk][58] == '\xe9'
        assert result['desks'][desk][37] == 'A'
    # UTF-8 形态下普通 Codec 对照同样可读。
    assert result['plain']['parsed'][58] == '\xe9'
    assert result['plain']['error'] is None
    audit = audit_wire_bytes(wire)
    assert audit[347] == UTF8 and audit['347_occurrences'] == 1
    assert b'58=\xc3\xa9\x01' in wire  # é 的 UTF-8 双字节落在 58


def test_phase1_e2_latin1_single_byte_only_stands_alone():
    templates = phase_one_templates()
    # E2 单独在 latin-1 下：355 单字节 E9，两台各自按 347 都能读回 é。
    wire = serialise_soh(make_e2(), templates[TPL_B], LATIN1)
    assert b'354=1\x01355=\xe9\x01' in wire
    result = verify_report(wire, make_e2(), templates[TPL_B])
    for desk in (TRADING_DESK, CLEARING_DESK):
        assert result['desks'][desk][355] == '\xe9'
    audit = audit_wire_bytes(wire)
    assert audit[354] == audit['actual_354'] == 1
    # 普通 Codec() 对 Encoded* 标签同样按 347 解码，因此 355 单字节可对照读回 é。
    assert result['plain']['error'] is None
    assert result['plain']['parsed'][355] == '\xe9'


def test_phase1_plain_codec_limits_shown_on_ordinary_field():
    # 普通 Codec() 的 UTF-8 限制只在 latin-1 单字节进入普通字段（58）时暴露。
    templates = phase_one_templates()
    e1 = make_e1()
    wire = serialise_soh(e1, templates[TPL_A], LATIN1)
    # 手工把 58 的 UTF-8 双字节换成 latin-1 单字节并重盖章 9/10。
    fields = [(t, '\xe9'.encode(LATIN1) if t == TAG_TEXT else v)
              for t, v in split_fields(wire) if t not in (9, 10)]
    body = b''.join(b'%d=%s\x01' % (t, v) for t, v in fields if t != 8)
    prefix = b'8=FIX.4.4\x019=%d\x01' % len(body) + body
    latin1_58_wire = prefix + b'10=%03d\x01' % (sum(prefix) % 256)
    with pytest.raises(UnicodeDecodeError):
        TRADING_CODEC.parse(latin1_58_wire)
    with pytest.raises(UnicodeDecodeError):
        PLAIN_CODEC.parse(latin1_58_wire)
    # 清算台按 347=latin-1 反而能读。
    assert CLEARING_CODEC.parse(latin1_58_wire)[58] == '\xe9'


def test_phase1_batch_has_no_solution_and_names_desk():
    reports = [make_e1(), make_e2()]
    templates = phase_one_templates()
    solution = solve_batch(reports, templates)
    assert solution.feasible is False
    assert solution.chosen_encoding is None

    impacted = {(f.order_id, f.exec_id, f.desk) for v in solution.verdicts for f in v.failures}
    # UTF-8 候选：E2 的 355 单字节栏位在两台都失真。
    assert ('B', 'E2', TRADING_DESK) in impacted
    assert ('B', 'E2', CLEARING_DESK) in impacted
    # latin-1 候选：E1 的 58 在清算台 mojibake，交易台改用单字节也会炸。
    assert ('A', 'E1', CLEARING_DESK) in impacted
    assert ('A', 'E1', TRADING_DESK) in impacted

    with pytest.raises(SettlementError) as exc:
        deliver_batch(reports, templates, ApprovalLedger())
    assert 'E1' in str(exc.value) and 'E2' in str(exc.value)


def test_phase1_delivery_blocked_without_approval_even_if_feasible():
    # 即便单独 E1 在 UTF-8 可行，没有审批链也不许交割。
    templates = phase_one_templates()
    with pytest.raises(SettlementError):
        deliver_batch([make_e1()], templates, ApprovalLedger())


# --------------------------------------------------------------------------- #
# 阶段二：审批后模板最小改动，latin-1 全批交割
# --------------------------------------------------------------------------- #

def test_phase2_approval_moves_e1_note_to_355_with_minimal_template_change():
    before = phase_one_templates()
    ledger = ApprovalLedger()
    approval = ledger.grant(
        'APPR-001', '批准订单 A 模板 TPL-A 人类备注位置 58 -> 355（latin-1 单字节）')
    assert approval.order_index == 0  # 审批顺序确定：这是第一号

    after = dict(before)
    after[TPL_A] = Template(TPL_A, TAG_ENCODED_TEXT)
    diffs = template_slot_diff(before, after)
    assert diffs == [(TPL_A, TAG_TEXT, TAG_ENCODED_TEXT)]  # 只动 TPL-A，TPL-B 不碰

    reports = [make_e1(), make_e2()]
    solution = solve_batch(reports, after)
    assert solution.feasible is True
    assert solution.chosen_encoding == LATIN1

    wire, receipts = deliver_batch(reports, after, ledger)
    # 两笔回报共用同一份 SOH 字节流、同一个 347。
    message_wires = [chunk for chunk in wire.split(b'8=FIX.4.4') if chunk]
    assert len(message_wires) == 2
    assert wire.count(b'347=latin-1\x01') == 2
    assert b'354=1\x01355=\xe9\x01' in wire
    assert b'58=' not in wire  # é 已全部离开 58


def test_phase2_both_desks_read_identities_and_states_from_real_copy():
    before = phase_one_templates()
    ledger = ApprovalLedger()
    ledger.grant('APPR-001', 'TPL-A 备注 58 -> 355')
    after = dict(before)
    after[TPL_A] = Template(TPL_A, TAG_ENCODED_TEXT)
    reports = [make_e1(), make_e2()]

    wire, receipts = deliver_batch(reports, after, ledger)
    for report in reports:
        parsed_by_desk = receipts[(report.order_id, report.exec_id)]['desks']
        for desk in (TRADING_DESK, CLEARING_DESK):
            parsed = parsed_by_desk[desk]
            assert parsed[37] == report.order_id
            assert parsed[17] == report.exec_id
            assert parsed[150] == report.exec_type == 'F'
            assert parsed[39] == report.ord_status == '2'
            assert parsed[355] == '\xe9'
            assert parsed[30] == ''  # 已签空字段保留

    # 回执按 (OrderID, ExecID) 挂回原订单，不按备注内容错配。
    for desk in (TRADING_DESK, CLEARING_DESK):
        book = attach_receipts(reports, receipts, desk)
        assert set(book) == {'A', 'B'}
        assert book['A']['E1'][17] == 'E1' and book['A']['E1'][37] == 'A'
        assert book['B']['E2'][17] == 'E2' and book['B']['E2'][37] == 'B'


def test_phase2_fields_354_9_10_match_actual_bytes_and_pyfixmsg():
    before = phase_one_templates()
    ledger = ApprovalLedger()
    ledger.grant('APPR-001', 'TPL-A 备注 58 -> 355')
    after = dict(before)
    after[TPL_A] = Template(TPL_A, TAG_ENCODED_TEXT)
    reports = [make_e1(), make_e2()]
    wire, _ = deliver_batch(reports, after, ledger)

    offset = 0
    for report in reports:
        end = wire.index(b'10=', offset)
        end = wire.index(b'\x01', end) + 1
        single = wire[offset:end]
        offset = end
        audit = audit_wire_bytes(single)
        assert audit[9] == audit['actual_9']
        assert audit[10] == audit['actual_10']
        assert audit[354] == audit['actual_354'] == 1
        # 手工再算一遍体长度与校验和，彻底独立于生产代码。
        fields = split_fields(single)
        body = b''.join(b'%d=%s\x01' % (t, v) for t, v in fields
                        if t not in (8, 9, 10))
        assert int(dict(fields)[9]) == len(body)
        checksum_span = single[:single.index(b'10=')]
        assert dict(fields)[10].decode() == '%03d' % (sum(checksum_span) % 256)


# --------------------------------------------------------------------------- #
# 阶段三：共用模板的撤单 E3 带独立清算备注，不得挤位置、不得错配
# --------------------------------------------------------------------------- #

def test_phase3_shared_template_keeps_independent_clearing_note_in_58():
    before = phase_one_templates()
    ledger = ApprovalLedger()
    ledger.grant('APPR-001', 'TPL-A 人类备注 58 -> 355')
    ledger.grant('APPR-002', '批准 E3 独立清算备注保留在 58')
    after = dict(before)
    after[TPL_A] = Template(TPL_A, TAG_ENCODED_TEXT)

    reports = [make_e1(), make_e2(), make_e3_cancel()]
    wire, receipts = deliver_batch(reports, after, ledger)

    message_wires = [b'8=FIX.4.4' + chunk
                     for chunk in wire.split(b'8=FIX.4.4') if chunk]
    e3_wire = next(chunk for chunk in message_wires if b'37=C\x01' in chunk)
    assert b'58=SETTLE-OK\x01' in e3_wire          # 独立清算备注仍在 58
    assert b'354=1\x01355=\xe9\x01' in e3_wire     # 人类备注在 355，各占各位
    e3 = receipts[('C', 'E3')]['desks']
    for desk in (TRADING_DESK, CLEARING_DESK):
        assert e3[desk][58] == 'SETTLE-OK'
        assert e3[desk][355] == '\xe9'
        assert e3[desk][150] == '4' and e3[desk][39] == '4'  # 撤单状态原样回读

    # 同备注 é 的成交 E1 与撤单 E3 不得互相错配。
    for desk in (TRADING_DESK, CLEARING_DESK):
        book = attach_receipts(reports, receipts, desk)
        assert book['A']['E1'][150] == 'F'
        assert book['C']['E3'][150] == '4'
        assert book['A']['E1'][17] != book['C']['E3'][17]


def test_phase3_collision_guard_blocks_two_notes_in_same_slot():
    # 若模板仍停在 58，独立清算备注与人类备注挤进同一位置必须被拒。
    templates = phase_one_templates()
    report = make_e3_cancel()
    with pytest.raises(SettlementError):
        serialise_soh(report, templates[TPL_A], UTF8)


def test_phase3_clearing_355_byte_quota_enforced():
    before = phase_one_templates()
    ledger = ApprovalLedger()
    ledger.grant('APPR-001', 'TPL-A 人类备注 58 -> 355')
    after = dict(before)
    after[TPL_A] = Template(TPL_A, TAG_ENCODED_TEXT)
    reports = [make_e1(), make_e2(), make_e3_cancel()]

    # 三笔各 1 字节，共 3 字节，在标准配额内。
    wire, _ = deliver_batch(reports, after, ledger)
    assert wire.count(b'354=1\x01') == 3
    assert CLEARING_355_BATCH_QUOTA_BYTES >= 3

    with pytest.raises(SettlementError) as exc:
        deliver_batch(reports, after, ledger, quota_bytes=2)
    assert '355 字节限额' in str(exc.value)
