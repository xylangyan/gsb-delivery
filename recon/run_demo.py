#!/usr/bin/env python3
"""端到端演示：阶段一无解诊断 -> 审批 -> 阶段二/三 latin-1 交割与双柜核对。

运行：.venv/bin/python -m recon.run_demo
"""
from __future__ import annotations

import os

from recon.settlement import (
    ApprovalLedger, CLEARING_355_BATCH_QUOTA_BYTES, LATIN1,
    Report, Template, TRADING_DESK, CLEARING_DESK,
    attach_receipts, audit_wire_bytes, deliver_batch, serialise_soh,
    solve_batch, template_slot_diff, verify_report,
    TAG_ENCODED_TEXT, TAG_TEXT, SOH,
)

TPL_A = 'TPL-A'
TPL_B = 'TPL-B'


def e1():
    return Report(TPL_A, 'A', 'E1', 'F', '2', '600000', '1', '10.50', '1000',
                  1, '20261205-16:00:00', human_note='\xe9')


def e2():
    return Report(TPL_B, 'B', 'E2', 'F', '2', '000001', '2', '21.00', '200',
                  2, '20261205-16:00:01', human_note='\xe9')


def e3_cancel():
    return Report(TPL_A, 'C', 'E3', '4', '4', '600000', '1', '10.50', '1000',
                  3, '20261205-16:00:02', human_note='\xe9',
                  clearing_note_58='SETTLE-OK')


def show_wire(label, wire):
    printable = wire.replace(SOH, b'|')
    print('  %-28s %s' % (label, printable.decode('latin-1')))


def main():
    print('=' * 78)
    print('阶段一：已签位置 —— E1 的 é 只准放 58；E2 的 é 在 355（单字节栏位）')
    print('=' * 78)
    templates = {TPL_A: Template(TPL_A, TAG_TEXT),
                 TPL_B: Template(TPL_B, TAG_ENCODED_TEXT)}

    w1 = serialise_soh(e1(), templates[TPL_A], 'UTF-8')
    r1 = verify_report(w1, e1(), templates[TPL_A])
    show_wire('E1 (347=UTF-8, é 在 58)', w1)
    print('  交易台 58=%r 清算台 58=%r 普通Codec对照=%r'
          % (r1['desks'][TRADING_DESK][58], r1['desks'][CLEARING_DESK][58],
             r1['plain']['parsed'][58]))

    w2 = serialise_soh(e2(), templates[TPL_B], LATIN1)
    r2 = verify_report(w2, e2(), templates[TPL_B])
    show_wire('E2 (347=latin-1, é 在 355)', w2)
    print('  交易台 355=%r 清算台 355=%r 普通Codec对照=%s'
          % (r2['desks'][TRADING_DESK][355], r2['desks'][CLEARING_DESK][355],
             r2['plain']['error'] or ('可读 %r' % r2['plain']['parsed'][355])))

    print()
    print('-' * 78)
    print('整批求解（同批只允许一个 347，候选 UTF-8 / latin-1）：')
    print('-' * 78)
    solution = solve_batch([e1(), e2()], templates)
    print(solution.rejection)

    print()
    print('=' * 78)
    print('审批：APPR-001 批准 TPL-A 人类备注 58 -> 355（模板最小改动）')
    print('=' * 78)
    ledger = ApprovalLedger()
    ledger.grant('APPR-001', 'TPL-A 人类备注位置 58 -> 355，latin-1 单字节')
    new_templates = dict(templates)
    new_templates[TPL_A] = Template(TPL_A, TAG_ENCODED_TEXT)
    print('  模板改动：%s（TPL-B 不动）' % template_slot_diff(templates, new_templates))

    print()
    print('=' * 78)
    print('阶段二：E1+E2 全批 347=latin-1 交割')
    print('=' * 78)
    reports = [e1(), e2()]
    wire, receipts = deliver_batch(reports, new_templates, ledger)
    message_wires = [b'8=FIX.4.4' + chunk
                     for chunk in wire.split(b'8=FIX.4.4') if chunk]
    for single in message_wires:
        show_wire('交割报文', single)
    for report, single in zip(reports, message_wires):
        audit = audit_wire_bytes(single)
        print('  %s: 354=%s(实%s) 9=%s(实%s) 10=%s(实%s) 347=%s 唯一=%s'
              % (report.exec_id, audit[354], audit['actual_354'],
                 audit[9], audit['actual_9'], audit[10], audit['actual_10'],
                 audit[347], audit['347_occurrences'] == 1))
    for desk in (TRADING_DESK, CLEARING_DESK):
        book = attach_receipts(reports, receipts, desk)
        print('  %s 挂回原订单：A->%s B->%s（按 OrderID/ExecID，不按备注）'
              % (desk, sorted(book['A']), sorted(book['B'])))

    print()
    print('=' * 78)
    print('阶段三：加入与 E1 共用 TPL-A 的撤单 E3（带独立清算备注 SETTLE-OK）')
    print('=' * 78)
    ledger.grant('APPR-002', 'E3 独立清算备注保留在 58')
    reports3 = [e1(), e2(), e3_cancel()]
    wire3, receipts3 = deliver_batch(reports3, new_templates, ledger)
    total_355 = sum(audit_wire_bytes(b'8=FIX.4.4' + c).get('actual_354', 0)
                    for c in wire3.split(b'8=FIX.4.4') if c)
    print('  本批 355 字节合计=%s，清算柜配额=%s，结论=%s'
          % (total_355, CLEARING_355_BATCH_QUOTA_BYTES,
             '通过' if total_355 <= CLEARING_355_BATCH_QUOTA_BYTES else '超额'))
    e3 = receipts3[('C', 'E3')]['desks']
    print('  E3 交易台/清算台：58=%r（独立清算备注未被挤动）355=%r 150=%s 39=%s'
          % (e3[TRADING_DESK][58], e3[TRADING_DESK][355],
             e3[TRADING_DESK][150], e3[TRADING_DESK][39]))
    for desk in (TRADING_DESK, CLEARING_DESK):
        book = attach_receipts(reports3, receipts3, desk)
        print('  %s：成交 E1 150=%s 与撤单 E3 150=%s 未错配'
              % (desk, book['A']['E1'][150], book['C']['E3'][150]))

    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'settlement_batch.soh')
    with open(out_path, 'wb') as handle:
        handle.write(wire3)
    print()
    print('两柜共用的一份 SOH 真实副本已写出：%s（%d 字节）' % (out_path, len(wire3)))


if __name__ == '__main__':
    main()
