#
# Copyright (c) 2016 - 2024 -- Lars Heuer
# All rights reserved.
#
# License: BSD License
#
"""\
Tests against the offline scanner label planner.
"""
import pytest
import segno
from segno import consts, encoder
from segno.labels import (Field, Seam, Reader, LabelError, make_label,
                          read_data_bits, LEGACY_READER, CURRENT_READER,
                          REOPEN_READER)


def _both():
    return (Reader(LEGACY_READER), Reader(CURRENT_READER))


def test_read_data_bits_matches_encoding():
    qr = segno.make_qr('A1漢7', error='L', version=6, encoding='utf-8',
                       boost_error=False, mask=3)
    bits = read_data_bits(qr)
    segments = encoder.prepare_data('A1漢7', None, 'utf-8')
    buff = encoder.Buffer()
    for segment in segments:
        encoder.write_segment(buff, segment, None, consts.VERSION_RANGE_01_09)
    assert bits[:len(buff)] == tuple(buff)


def test_read_data_bits_accepts_plan():
    plan = make_label([Field('a', 'A1'), Field('k', '漢')])
    assert len(read_data_bits(plan)) == consts.SYMBOL_CAPACITY[1][consts.ERROR_LEVEL_L]


def test_plan_bits_are_the_printed_bits():
    plan = make_label([Field('a', '1234'),
                       Field('b', 'é', modes=('byte',),
                             encodings=(('iso-8859-15', True),))],
                      readers=(*_both(), Reader(REOPEN_READER, offset=35)))
    assert tuple(read_data_bits(plan))[:plan.segments[-1].start
                                       + plan.segments[-1].length] \
        == tuple(_encode_expected(plan))


def _encode_expected(plan):
    buff = encoder.Buffer()
    for segment in plan.segments:
        if segment.eci:
            buff.append_bits(consts.MODE_ECI, 4)
            buff.append_bits(segment.eci, 8)
        mode = encoder.consts.MODE_MAPPING[segment.mode]
        buff.append_bits(mode, 4)
        buff.append_bits(segment.char_count,
                         encoder.consts.CHAR_COUNT_INDICATOR_LENGTH[mode][
                             encoder.version_range(int(plan.version))])
        if segment.mode == 'byte':
            data = segment.text.encode(segment.encoding)
            for value in data:
                buff.append_bits(value, 8)
        elif segment.mode == 'numeric':
            for i in range(0, len(segment.text), 3):
                chunk = segment.text[i:i + 3]
                buff.append_bits(int(chunk), len(chunk) * 3 + 1)
        elif segment.mode == 'alphanumeric':
            chars = consts.ALPHANUMERIC_CHARS
            for i in range(0, len(segment.text), 2):
                chunk = segment.text[i:i + 2]
                if len(chunk) > 1:
                    buff.append_bits(chars.find(chunk[0].encode()) * 45 + chars.find(chunk[1].encode()), 11)
                else:
                    buff.append_bits(chars.find(chunk.encode()), 6)
        elif segment.mode == 'kanji':
            data = segment.text.encode(consts.KANJI_ENCODING)
            for i in range(0, len(data), 2):
                code = (data[i] << 8) | data[i + 1]
                diff = code - 0x8140 if 0x8140 <= code <= 0x9ffc else code - 0xc140
                buff.append_bits(((diff >> 8) * 0xc0) + (diff & 0xff), 13)
    return tuple(buff)


def test_plain_qr_only():
    with pytest.raises(LabelError) as ex:
        make_label([Field('a', '1')], version='M3')
    assert 'Micro' in str(ex.value)


def test_standard_entry_points_unchanged():
    qr = segno.make_qr('A1漢7')
    assert 1 == qr.version
    assert qr.designator.startswith('1-')
    assert 'byte' == segno.make_qr('A1漢7', encoding='utf-8').mode


def test_g1_two_full_stations():
    # A1 / 漢 / 7: both stations read numeric, alphanumeric and Kanji.
    plan = make_label([Field('a', 'A1'), Field('k', '漢'), Field('d', '7')],
                      readers=_both())
    assert 1 == plan.version
    assert 'L' == plan.error
    legacy, current = plan.verify(_both())
    assert 'A1漢7' == legacy.text == current.text


def test_g1_kanji_only_seam():
    # A single 漢 in a dedicated Kanji segment with the readers' modes around
    # it is shared by both stations.
    plan = make_label([Field('k', '漢', modes=('kanji',))],
                      readers=_both())
    assert 'kanji' == plan.segments[0].mode
    assert plan.verify(_both())[0].text == '漢'


def test_g1_utf8_byte_eci_current_only():
    # 漢 as UTF-8 byte with an ECI indicator: the current station reads it,
    # the legacy station reads ISO-8859-1 and therefore gets different text.
    field = Field('k', '漢', modes=('byte',), encodings=(('utf-8', True),))
    plan = make_label([field], readers=(Reader(CURRENT_READER),))
    assert 'byte' == plan.segments[0].mode
    assert 26 == plan.segments[0].eci
    assert '漢' == plan.read(Reader(CURRENT_READER)).text
    legacy = plan.read(Reader(LEGACY_READER))
    assert legacy.ok
    assert '漢' != legacy.text  # ISO-8859-1 bytes of the UTF-8 sequences


def test_g1_utf8_byte_eci_no_shared_label():
    field = Field('k', '漢', modes=('byte',), encodings=(('utf-8', True),))
    with pytest.raises(LabelError) as ex:
        make_label([field], readers=_both())
    assert 'legacy' in str(ex.value)


def test_g2_merged_adjacent_fields():
    # A1 and 7 (no Kanji in between) merged into one approved segment; the
    # original field boundaries are retained in the ledger.
    plan = make_label([Field('a', 'A1'), Field('d', '7')],
                      seams=[Seam('a', 'd', ('alphanumeric',))],
                      readers=_both())
    assert 1 == len(plan.segments)
    assert 'alphanumeric' == plan.segments[0].mode
    assert 'A17' == plan.segments[0].text
    ledger = plan.ledger()
    assert 1 == len(ledger)
    fields = ledger[0]['fields']
    assert [('a', 0, 1), ('d', 2, 2)] == [(f['name'], f['char_start'], f['char_end'])
                                          for f in fields]
    # Capacity is accounted for with the actually written segment header and
    # data bits (v1-9: 9 bit character count for alphanumeric).
    assert ledger[0]['length'] == 4 + 9 + 17  # mode + count + "A17" data


def test_unapproved_seam_is_rejected():
    with pytest.raises(LabelError) as ex:
        make_label([Field('a', 'A1'), Field('b', '7'), Field('c', 'X')],
                   seams=[Seam('a', 'c', ('alphanumeric',))])
    assert 'adjacent' in str(ex.value)


def test_seam_mode_order():
    plan = make_label([Field('a', 'A1'), Field('d', '7')],
                      seams=[Seam('a', 'd', ('numeric', 'alphanumeric'))],
                      readers=_both())
    # 'numeric' does not fit "A1", so the next approved mode is used.
    assert 'alphanumeric' == plan.segments[0].mode


def test_tail_reopen_initial_utf8():
    # A tail column with an ISO-8859-15 ECI: the reopening reader starts at
    # the segment header and works from the actual ECI onwards.
    front = Field('front', 'é', modes=('byte',), encodings=(('iso-8859-1', False),))
    back = Field('back', 'é', modes=('byte',), encodings=(('iso-8859-15', True),))
    readers = (*_both(), Reader(REOPEN_READER, start_field='back'))
    plan = make_label([front, back], readers=readers)
    assert 'iso8859-15' == plan.segments[1].encoding
    assert 17 == plan.segments[1].eci
    assert 'é' == plan.read(Reader(REOPEN_READER, start_field='back')).text
    plan.verify(readers)


def test_tail_reopen_without_eci_fails():
    # Both permitted tail spellings are E9 bytes; without an ECI the EOF
    # column cannot decode.
    front = Field('front', 'é', modes=('byte',), encodings=(('iso-8859-1', False),))
    back = Field('back', 'é', modes=('byte',), encodings=(('iso-8859-1', False),))
    readers = (*_both(), Reader(REOPEN_READER, start_field='back'))
    with pytest.raises(LabelError) as ex:
        make_label([front, back], readers=readers)
    assert 'reopen' in str(ex.value)
    # Without the reopening reader the full code is readable by both stations.
    plan = make_label([front, back], readers=_both())
    assert 'éé' == plan.read(Reader(LEGACY_READER)).text


def test_two_permits_prefers_eci_for_reopen():
    front = Field('front', 'é', modes=('byte',), encodings=(('iso-8859-1', False),))
    back = Field('back', 'é', modes=('byte',),
                 encodings=(('iso-8859-1', False), ('iso-8859-15', True)))
    readers = (*_both(), Reader(REOPEN_READER, start_field='back'))
    plan = make_label([front, back], readers=readers)
    # The plan which really starts at the tail ECI is delivered.
    assert 17 == plan.segments[1].eci
    plan.verify(readers)


def test_withdrawn_iso8859_15_blocks_batch():
    front = Field('front', 'é', modes=('byte',), encodings=(('iso-8859-1', False),))
    back = Field('back', 'é', modes=('byte',), encodings=(('iso-8859-1', False),))
    readers = (*_both(), Reader(REOPEN_READER, start_field='back'))
    with pytest.raises(LabelError):
        make_label([front, back], readers=readers)


def test_registered_offset_35():
    front = Field('front', '1234', modes=('numeric', 'alphanumeric'))
    back = Field('back', 'é', modes=('byte',), encodings=(('iso-8859-15', True),))
    readers = (*_both(), Reader(REOPEN_READER, offset=35))
    plan = make_label([front, back], readers=readers)
    assert 1 == plan.version
    assert 'alphanumeric' == plan.segments[0].mode  # numeric would start at 28
    assert 35 == plan.segments[1].start
    assert 35 == plan.registered_offsets()[0]
    assert 'é' == plan.read(Reader(REOPEN_READER, offset=35)).text
    # The ledger records the actual bit length of the front segment.
    assert 35 == plan.ledger()[0]['length']
    # Bit 35 is the ECI header (0111 + 00010001 = ECI 17) followed by byte.
    raw = read_data_bits(plan)
    assert (0, 1, 1, 1) == raw[35:39]
    assert (0, 0, 0, 1, 0, 0, 0, 1) == raw[39:47]
    assert consts.MODE_BYTE == int(''.join(map(str, raw[47:51])), 2)


def test_registered_offset_34_fails():
    front = Field('front', '1234', modes=('numeric', 'alphanumeric'))
    back = Field('back', 'é', modes=('byte',), encodings=(('iso-8859-15', True),))
    readers = (*_both(), Reader(REOPEN_READER, offset=34))
    with pytest.raises(LabelError) as ex:
        make_label([front, back], readers=readers)
    message = str(ex.value)
    assert '34' in message
    assert '28' in message and '35' in message  # both actual alternatives


def test_registered_non_adjacent_offsets_do_not_move():
    fields = [Field('a', 'A1'), Field('b', 'B2'), Field('c', 'C3')]
    base = make_label(fields, readers=_both())
    b_offset = base.segments[1].start
    c_offset = base.segments[2].start
    assert (0, 24, 48) == (base.segments[0].start, b_offset, c_offset)
    readers = _two_full_and(b_offset, c_offset)
    plan = make_label(fields, readers=readers)
    assert b_offset == plan.segments[1].start
    assert c_offset == plan.segments[2].start
    plan.verify(readers)
    # A merge / ECI change in the earlier part may not silently move the later
    # signed offset; the planner rejects the batch instead.
    with pytest.raises(LabelError):
        make_label(fields, seams=[Seam('a', 'b', ('alphanumeric',))],
                   readers=readers)
    with pytest.raises(LabelError):
        make_label([Field('a', 'A1'),
                    Field('b', 'B2', modes=('byte',), encodings=(('iso-8859-1', True),)),
                    Field('c', 'C3')], readers=readers)


def _two_full_and(*offsets):
    return _both() + tuple(Reader(REOPEN_READER, offset=offset) for offset in offsets)


def test_no_url():
    plan = make_label([Field('a', 'https://example.org/x')], readers=_both())
    assert 'byte' == plan.segments[0].mode


def test_ledger_byte_spans():
    plan = make_label([Field('a', 'A1'), Field('b', 'é', modes=('byte',),
                                               encodings=(('iso-8859-1', False),))])
    ledger = plan.ledger()
    entry = ledger[1]['fields'][0]
    segment = plan.segments[1]
    data_start = segment.start + segment.length - segment.char_count * 8
    assert data_start == entry['data_start']
    assert data_start + 7 == entry['data_end']


def test_ledger_field_boundaries_in_merged_segment():
    plan = make_label([Field('a', 'AB'), Field('b', 'CD')],
                      seams=[Seam('a', 'b', ('alphanumeric',))])
    ledger = plan.ledger()[0]
    assert [(0, 1), (2, 3)] == [(f['char_start'], f['char_end'])
                               for f in ledger['fields']]


def test_minimal_version():
    plan = make_label([Field('a', '1')], readers=_both())
    assert 1 == plan.version
    assert not plan.qrcode.is_micro


def test_minimal_version_uses_actual_bit_usage():
    plan = make_label([Field('a', 'A' * 30)], readers=_both())
    error = encoder.normalize_errorlevel(plan.error)
    total = sum(segment.length for segment in plan.segments)
    version = int(plan.version)
    assert consts.SYMBOL_CAPACITY[version][error] >= total
    for smaller in range(1, version):
        assert consts.SYMBOL_CAPACITY[smaller][error] < total


def test_reader_kinds_are_case_sensitive():
    with pytest.raises(LabelError):
        Reader('LEGACY')


def test_unknown_encoding_has_no_eci():
    with pytest.raises(LabelError) as ex:
        make_label([Field('a', 'é', modes=('byte',),
                          encodings=(('utf-16-le', True),))])
    assert 'ECI' in str(ex.value)


if __name__ == '__main__':
    pytest.main([__file__])
