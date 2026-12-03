#!/usr/bin/env python

"""End-to-end demonstration of FIT session sport-code redaction.

Builds the scenario from the redaction brief:

* global message 18 (session), original sport raw code 1 (running)
* field 10 holds 120, field 18 holds 80, no unit conversion
* licensed external codes 1, 2, 11; only the one sport enum byte may change
* receiver A reads batch column ``total_strides``; receiver B reads batch
  column ``avg_cadence`` and its ``get`` unit (rpm)
* a second summary hard-requires the real column ``avg_running_cadence`` and
  only accepts codes 1 or 11

Run with ``python scripts/redact_sessions.py``.
"""

import io
from struct import pack

from fitparse import (
    FitFile, License, Receipt, RedactionEngine, RedactionPlanner,
    SummaryRequest,
)
from fitparse.records import Crc


ENUM, UINT8, UINT16, UINT32 = 0x00, 0x02, 0x84, 0x86
SESSION = 18
SPORT = 5


def definition(local_mesg_num, global_mesg_num, field_defs, endian='<'):
    message = pack('B', 0x40 | local_mesg_num)
    message += pack('xB', 1 if endian == '>' else 0)
    message += pack(endian + 'HB', global_mesg_num, len(field_defs))
    for def_num, size, base_type in field_defs:
        message += pack('3B', def_num, size, base_type)
    return message


def data(local_mesg_num, values, fmts, endian='<'):
    message = pack('B', local_mesg_num)
    for value, fmt in zip(values, fmts):
        message += pack(endian + fmt, value)
    return message


def build_fit():
    # Local 0 starts as file_id, then is redefined for each session.
    payload = definition(0, 0, [(1, 2, UINT16), (0, 1, ENUM)])
    payload += data(0, [1, 4], ['H', 'B'])

    session_fields = [
        (2, 4, UINT32),   # timestamp
        (SPORT, 1, ENUM),  # sport
        (10, 4, UINT32),   # total_cycles / total_strides = 120
        (18, 1, UINT8),    # avg_cadence / avg_running_cadence = 80
    ]
    payload += definition(0, SESSION, session_fields)
    payload += data(0, [1000000000, 1, 120, 80], ['I', 'B', 'I', 'B'])
    payload += definition(0, SESSION, session_fields, endian='>')
    payload += data(0, [1000000100, 1, 120, 80], ['I', 'B', 'I', 'B'],
                    endian='>')

    header = pack('<2BHI4s', 12, 16, 152, len(payload), b'.FIT')
    return header + payload + pack('<H', Crc.calculate(header + payload))


def print_ports(engine, index, code):
    variant = engine.variant(index, code)
    message = variant.messages[index]
    values = message.get_values()
    cadence = message.get('avg_cadence')
    print("  code %2d -> sport=%-7s total_strides=%-6s avg_cadence=%-6s "
          "get('avg_cadence').name=%-20s units=%s" % (
              code, message.get_value('sport'),
              values.get('total_strides'), values.get('avg_cadence'),
              cadence.name if cadence else None,
              cadence.units if cadence else None))


def main():
    engine = RedactionEngine(io.BytesIO(build_fit()))
    planner = RedactionPlanner(engine)

    summary_a, summary_b = 1, 2
    print("Source evidence (bytes never unit-converted):")
    for index in (summary_a, summary_b):
        record = engine.record(index)
        sport_offset, _ = record.field_offset(SPORT)
        offset_10, _ = record.field_offset(10)
        offset_18, _ = record.field_offset(18)
        print("  session data message #%d endian=%s sport byte offset=%d "
              "field10 offset=%d field18 offset=%d" % (
                  index, record.endian,
                  record.payload_offset + sport_offset,
                  record.payload_offset + offset_10,
                  record.payload_offset + offset_18))

    print("\nWhat each receiver port actually reads on summary A:")
    for code in (1, 2, 11):
        print_ports(engine, summary_a, code)

    license = License('group', SESSION, SPORT, (1, 2, 11))
    request_a = SummaryRequest('summary-a', summary_a, license, (
        Receipt('A: batch total_strides == 120', Receipt.VALUES_KEY,
                'total_strides', value=120),
        Receipt('B: batch avg_cadence == 80', Receipt.VALUES_KEY,
                'avg_cadence', value=80),
        Receipt("B: get('avg_cadence') units rpm", Receipt.NAME,
                'avg_cadence', units='rpm'),
    ))
    request_b = SummaryRequest('summary-b', summary_b, license, (
        Receipt('hard: real column avg_running_cadence == 80 (codes 1/11)',
                Receipt.VALUES_KEY, 'avg_running_cadence', value=80),
    ))

    print("\nSeparate issuance, minimum real sport-byte changes:")
    for plan in planner.plan_separate([request_a, request_b]):
        result = plan.summary_results[0]
        print("  %s: original=%d approved=%d changed=%s receipts_passed=%s"
              % (result.request.label, result.original_code,
                 result.approved_code, result.changed,
                 all(item.passed for item in result.receipt_results)))

    assignments = {}
    for plan in planner.plan_separate([request_a, request_b]):
        assignments.update(plan.assignments)
    rendered = engine.render(assignments)
    FitFile(io.BytesIO(rendered)).parse()  # CRC + structure via original entry
    print("  rendered %d bytes; reopens through FitFile with CRC valid"
          % len(rendered))

    print("\nShared external code across the license group:")
    group_plan = planner.plan_group([request_a, request_b])
    print("  feasible:", group_plan.feasible)
    for detail in group_plan.conflict:
        print("  %s (original %d):" % (detail['label'],
                                       detail['original_code']))
        for receipt in detail['receipts']:
            print("    %-44s satisfied by codes %s" % (
                receipt['receipt']['label'],
                receipt['satisfying_codes']))


if __name__ == '__main__':
    main()
