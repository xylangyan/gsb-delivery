#!/usr/bin/env python
# *****************************************************************************
#
# Copyright (c) 2013-2025 Andrea Bonomi <andrea.bonomi@gmail.com>
#
# Published under the terms of the MIT license.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to
# deal in the Software without restriction, including without limitation the
# rights to use, copy, modify, merge, publish, distribute, sublicense, and/or
# sell copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.  IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
# FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
# IN THE SOFTWARE.
#
# *****************************************************************************

import cstruct

TICKET_DATA = bytes.fromhex("02 34 12 78 56 96")


class Reading(cstruct.CStruct):
    __byte_order__ = cstruct.LITTLE_ENDIAN
    __def__ = """
        union {
            uint16_t word;
            uint8_t bytes[2];
            uint8_t low;
        }
    """


class Ticket(cstruct.CStruct):
    __byte_order__ = cstruct.LITTLE_ENDIAN
    __def__ = """
        struct {
            uint8_t count;
            union Reading {
                uint16_t word;
                uint8_t bytes[2];
                uint8_t low;
            } readings[self.count];
            uint8_t stamp;
        }
    """


class FixedTicket(cstruct.CStruct):
    __byte_order__ = cstruct.LITTLE_ENDIAN
    __def__ = """
        struct {
            uint8_t count;
            union FixedReading {
                uint16_t word;
                uint8_t bytes[2];
                uint8_t low;
            } readings[2];
            uint8_t stamp;
        }
    """


def test_union_members_alias_same_bytes():
    reading = Reading(bytes.fromhex("34 12"))
    assert reading.word == 0x1234
    assert reading.low == 0x34

    reading.low = 0x9A
    assert reading.word == 0x129A

    reading.bytes[1] = 0xBE
    assert reading.word == 0xBE9A
    assert reading.pack() == bytes.fromhex("9A BE")


def test_ticket_read_mutate_and_repack():
    ticket = Ticket(TICKET_DATA)
    assert ticket.count == 2
    assert ticket.stamp == 0x96
    assert ticket.readings[0].word == 0x1234
    assert ticket.readings[1].word == 0x5678

    first = ticket.readings[0]
    second = ticket.readings[1]
    second_bytes = second.bytes

    first.low = 0x9A
    second_bytes[1] = 0xBE

    assert first.word == 0x129A
    assert second.word == 0xBE78
    assert ticket.pack() == bytes.fromhex("02 9A 12 78 BE 96")


def test_remove_slot_moves_count_and_stamp_and_detaches_old_reference():
    ticket = Ticket(TICKET_DATA)
    first = ticket.readings[0]
    second = ticket.readings[1]
    first.low = 0x9A
    second.bytes[1] = 0xBE

    del ticket.readings[0]

    assert ticket.count == 1
    assert ticket.stamp == 0x96
    assert len(ticket.readings) == 1
    assert ticket.readings[0].word == 0xBE78
    assert ticket.pack() == bytes.fromhex("01 78 BE 96")

    # Writing through the reference to the removed slot must not change the
    # slot that now occupies its old index.
    first.word = 0xFFFF
    assert ticket.pack() == bytes.fromhex("01 78 BE 96")
    assert ticket.readings[0].word == 0xBE78


def test_append_slot_and_existing_reference_stays_live():
    ticket = Ticket(TICKET_DATA)
    ticket.readings[0].low = 0x9A
    second = ticket.readings[1]
    second.bytes[1] = 0xBE

    del ticket.readings[0]
    ticket.readings.append(Reading(word=0x2310))

    assert ticket.count == 2
    assert ticket.stamp == 0x96
    assert ticket.readings[0] is second
    assert ticket.readings[0].word == 0xBE78
    assert ticket.readings[1].word == 0x2310
    assert ticket.pack() == bytes.fromhex("02 78 BE 10 23 96")

    # The reference obtained before the layout changes still points to the
    # same logical slot.
    second.low = 0x44
    assert second.word == 0xBE44
    assert ticket.pack() == bytes.fromhex("02 44 BE 10 23 96")


def test_construction_copies_are_independent():
    ticket = Ticket(TICKET_DATA)
    copy = Ticket(TICKET_DATA)

    ticket.readings[0].low = 0x9A
    copy.readings[0].low = 0xFF
    copy.readings[1].bytes[1] = 0xEE

    assert ticket.pack() == bytes.fromhex("02 9A 12 78 56 96")
    assert copy.pack() == bytes.fromhex("02 FF 12 78 EE 96")


def test_fixed_size_struct_read_repack_regression():
    ticket = FixedTicket(TICKET_DATA)
    assert ticket.count == 2
    assert ticket.readings[0].word == 0x1234
    assert ticket.readings[1].word == 0x5678
    assert ticket.stamp == 0x96
    assert ticket.pack() == TICKET_DATA

    ticket.readings[0].low = 0x9A
    ticket.readings[1].bytes[1] = 0xBE
    assert ticket.pack() == bytes.fromhex("02 9A 12 78 BE 96")


def test_inserting_slot_keeps_existing_references_on_their_values():
    ticket = Ticket(TICKET_DATA)
    first = ticket.readings[0]
    second = ticket.readings[1]

    ticket.readings.insert(0, Reading(word=0x2310))

    assert ticket.count == 3
    assert ticket.readings[1] is first
    assert ticket.readings[2] is second
    assert ticket.readings[2].word == 0x5678
    assert ticket.readings[0].word == 0x2310
    assert ticket.pack() == bytes.fromhex("03 10 23 34 12 78 56 96")
