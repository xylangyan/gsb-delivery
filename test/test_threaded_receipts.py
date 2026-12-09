#!/usr/bin/env python
#
# This file is part of pySerial - Cross platform serial port support for Python
# (C) 2026
#
# SPDX-License-Identifier:    BSD-3-Clause
"""\
Test the generation aware receipt desk in serial.threaded.receipts.
"""

import time
import unittest

import serial
import serial.threaded
from serial.threaded.receipts import (
    FieldTicket,
    FrameReceipt,
    LateDeliveryError,
    PayloadRange,
    ReceiptDesk,
    ReceiptError,
    ReceiptingLineReader,
    ReceiptingPacketizer,
    Terminal,
    bind,
)

PORT = 'loop://'


class FakeTransport:
    """Transport stand-in carrying a physical source identity."""

    def __init__(self, source):
        self.source = source
        self.cancelled = False


class Collector(ReceiptingPacketizer):
    def __init__(self, source=None):
        super(Collector, self).__init__(source)
        self.events = []

    def handle_receipt(self, receipt):
        self.events.append(('receipt', receipt))

    def handle_ticket(self, ticket):
        self.events.append(('ticket', ticket))

    def handle_generation_opened(self, generation, source):
        self.events.append(('opened', (generation, source)))


class LabeledCollector(Collector):
    """Payloads look like ``'<label>:<body>'``."""

    def extract_label(self, payload):
        if b':' in payload:
            return payload.split(b':', 1)[0].decode('utf-8')
        return None


class TestPayloadRanges(unittest.TestCase):
    """Payload accounting within one physical connection generation."""

    def test_ranges_start_at_zero_and_exclude_terminator(self):
        protocol = Collector(source='line-A')
        protocol.connection_made(FakeTransport('line-A'))

        protocol.data_received(b'ab')
        protocol.data_received(b'c\0de')
        protocol.data_received(b'\0')

        receipts = [item for kind, item in protocol.events if kind == 'receipt']
        self.assertEqual([r.payload for r in receipts], [b'abc', b'de'])
        self.assertEqual([r.payload_range for r in receipts],
                         [PayloadRange(0, 3), PayloadRange(3, 5)])
        # terminator bytes are outside the cumulative payload range
        self.assertEqual(protocol.generation_payload_bytes, 5)
        self.assertEqual([r.generation for r in receipts], [0, 0])
        self.assertEqual([r.sequence for r in receipts], [0, 1])

    def test_terminator_split_across_reads(self):
        protocol = Collector()
        protocol.connection_made(FakeTransport('line-A'))
        protocol.data_received(b'xy')
        protocol.data_received(b'\0')
        receipt = protocol.events[-1][1]
        self.assertEqual(receipt.payload, b'xy')
        self.assertEqual(receipt.payload_range, PayloadRange(0, 2))

    def test_ranges_restart_with_each_generation(self):
        protocol = Collector()
        protocol.connection_made(FakeTransport('device-A'))
        protocol.data_received(b'one\0')
        protocol.connection_lost(None)

        protocol.connection_made(FakeTransport('device-B'))
        protocol.data_received(b'two\0')
        second = [r for kind, r in protocol.events if kind == 'receipt'][-1]
        self.assertEqual(second.generation, 1)
        self.assertEqual(second.source, 'device-B')
        self.assertEqual(second.payload_range, PayloadRange(0, 3))
        self.assertEqual(protocol.generation_payload_bytes, 3)

    def test_receipt_verifies_against_generation_stream(self):
        protocol = Collector()
        protocol.connection_made(FakeTransport('line-A'))
        stream = bytearray()
        for chunk in (b'ab', b'c\0', b'de', b'\0'):
            protocol.data_received(chunk)
            stream.extend(part for part in chunk if part != 0)
        for kind, receipt in protocol.events:
            if kind == 'receipt':
                self.assertTrue(receipt.verify(stream))


class TestHalfFrameAcrossGenerations(unittest.TestCase):
    """Device A is closed mid frame, the protocol is reused for device B."""

    def test_unfinished_a_is_lost_while_b_frame_is_delivered_intact(self):
        desk = ReceiptDesk()
        protocol = Collector()
        bind(desk, protocol)

        protocol.connection_made(FakeTransport('device-A'))
        protocol.data_received(b'alpha-half')          # no NUL yet
        protocol.connection_lost(None)                 # operator stop

        ticket = protocol.tickets[-1]
        self.assertEqual(ticket.kind, Terminal.CANCELLED)
        self.assertEqual(ticket.generation, 0)
        self.assertEqual(len(ticket.unfinished), 1)
        lost = ticket.unfinished[0]
        self.assertEqual(lost.payload, b'alpha-half')
        self.assertFalse(lost.terminated)
        self.assertEqual(lost.payload_range, PayloadRange(0, 10))
        self.assertEqual(ticket.incomplete_bytes, 10)

        # reuse the same protocol instance with the next physical device
        protocol.connection_made(FakeTransport('device-B'))
        # B's first read chunk physically still carries A's stale tail
        protocol.data_received(b'stale-tail\0beta\0')

        delivered = [r for r in desk.ledger if r.terminated]
        self.assertEqual([r.payload for r in delivered], [b'stale-tail', b'beta'])
        b_frame = delivered[-1]
        self.assertEqual(b_frame.payload, b'beta')    # B's own frame, as-is
        self.assertEqual(b_frame.generation, 1)
        self.assertEqual(b_frame.source, 'device-B')
        self.assertEqual(b_frame.payload_range, PayloadRange(10, 14))
        # the two generations must never be stitched into one packet
        self.assertNotIn(b'alpha-halfbeta', [r.payload for r in desk.ledger])
        # A's half frame exists exactly once, as the unfinished loss item
        halves = [r for r in desk.ledger if r.payload == b'alpha-half']
        self.assertEqual(len(halves), 1)
        self.assertFalse(halves[0].terminated)

    def test_connection_loss_gets_its_own_ticket(self):
        protocol = Collector()
        protocol.connection_made(FakeTransport('device-A'))
        protocol.data_received(b'broken')
        # the base Protocol re-raises the exception after the ticket is made
        with self.assertRaises(serial.SerialException):
            protocol.connection_lost(serial.SerialException('adapter gone'))
        ticket = protocol.events[-1][1]
        self.assertIsInstance(ticket, FieldTicket)
        self.assertEqual(ticket.kind, Terminal.CONNECTION_LOST)
        self.assertIn('adapter gone', ticket.reason)
        self.assertEqual(ticket.unfinished[0].incomplete_bytes, 6)


class TestTimeoutAndTerminalGenerations(unittest.TestCase):
    def test_timeout_without_data_does_not_close_generation(self):
        protocol = Collector()
        protocol.connection_made(FakeTransport('line-A'))

        protocol.read_timeout()
        ticket = protocol.events[-1][1]
        self.assertEqual(ticket.kind, Terminal.TIMEOUT)
        self.assertEqual(ticket.unfinished, [])
        self.assertTrue(protocol.active)

        # bytes arriving after the timeout still belong to this generation
        protocol.data_received(b'late\0')
        receipt = protocol.events[-1][1]
        self.assertEqual(receipt.generation, 0)
        self.assertEqual(receipt.payload, b'late')
        self.assertEqual(receipt.payload_range, PayloadRange(0, 4))

    def test_terminated_generation_delivers_no_new_items(self):
        desk = ReceiptDesk()
        protocol = Collector()
        bind(desk, protocol)
        protocol.connection_made(FakeTransport('device-A'))
        protocol.data_received(b'half')
        protocol.connection_lost(None)

        # bytes physically arriving after cancellation are quarantined
        protocol.data_received(b'after\0')
        self.assertEqual(bytes(protocol.late_data), b'after\0')
        self.assertNotIn(b'after', [r.payload for r in desk.ledger])

        forged = FrameReceipt(
            sequence=9, generation=0, source='device-A', payload=b'ghost',
            payload_range=PayloadRange(4, 9))
        with self.assertRaises(LateDeliveryError):
            desk.accept(forged)

    def test_timeout_ticket_differs_from_cancel_and_loss(self):
        kinds = set()
        protocol = Collector()
        protocol.connection_made(FakeTransport('line-A'))
        protocol.connection_lost(None)
        kinds.add(protocol.events[-1][1].kind)
        self.assertEqual(protocol.events[-1][1].kind, Terminal.CANCELLED)

        protocol = Collector()
        protocol.connection_made(FakeTransport('line-A'))
        with self.assertRaises(serial.SerialException):
            protocol.connection_lost(serial.SerialException('x'))
        kinds.add(protocol.events[-1][1].kind)
        self.assertEqual(protocol.events[-1][1].kind, Terminal.CONNECTION_LOST)

        protocol = Collector()
        protocol.connection_made(FakeTransport('line-A'))
        protocol.read_timeout()
        kinds.add(protocol.events[-1][1].kind)
        self.assertEqual(kinds, set(Terminal))


class TestLineReader(unittest.TestCase):
    """UTF-8 line station of the same protocol family."""

    def test_utf8_char_and_crlf_split_across_chunks(self):
        class Lines(ReceiptingLineReader):
            def __init__(self):
                super(Lines, self).__init__()
                self.lines = []

            def handle_line(self, line):
                self.lines.append(line)

        protocol = Lines()
        desk = ReceiptDesk()
        bind(desk, protocol)
        protocol.connection_made(FakeTransport('handheld'))

        # 'café' -> b'caf\xc3\xa9', split the multi byte char and the CRLF
        protocol.data_received(b'caf\xc3')
        protocol.data_received(b'\xa9\r')
        protocol.data_received(b'\n')
        protocol.data_received(b'second\r\n')

        receipts = [r for r in protocol.receipts]
        # handle_line still runs when a desk is bound around the hooks
        self.assertEqual(protocol.lines, ['café', 'second'])
        first, second = receipts
        self.assertEqual(first.text, 'café')
        # byte based ranges: 5 payload bytes for the UTF-8 line, CRLF excluded
        self.assertEqual(first.payload_range, PayloadRange(0, 5))
        self.assertEqual(second.payload_range, PayloadRange(5, 11))
        self.assertEqual(protocol.generation_payload_bytes, 11)
        self.assertTrue(first.verify(b'caf\xc3\xa9second'))

        # the desk received the byte addressed receipts through bind()
        self.assertEqual([r.payload for r in desk.ledger],
                         [b'caf\xc3\xa9', b'second'])


class TestLabelsAndActiveBuffer(unittest.TestCase):
    def test_label_needs_receipts_from_multiple_devices(self):
        desk = ReceiptDesk()
        desk.require('waybill-1', 2)
        protocol = LabeledCollector()
        bind(desk, protocol)

        protocol.connection_made(FakeTransport('scale'))
        protocol.data_received(b'waybill-1:weight\0')
        case = desk.case('waybill-1')
        self.assertFalse(case.sealed)

        # reconnect: same business number from another physical source
        protocol.connection_lost(None)
        protocol.connection_made(FakeTransport('scanner'))
        protocol.data_received(b'waybill-1:scan\0')
        self.assertTrue(case.sealed)
        self.assertEqual(case.sources, ['scale', 'scanner'])
        self.assertEqual(len(case.receipts), 2)

    def test_unfinished_receipt_cannot_fill_or_become_new_item(self):
        desk = ReceiptDesk()
        desk.require('L', 1)
        protocol = LabeledCollector()
        bind(desk, protocol)
        protocol.connection_made(FakeTransport('dev'))
        protocol.data_received(b'L:partial')
        protocol.connection_lost(None)

        case = desk.case('L')
        self.assertFalse(case.sealed)
        self.assertEqual(case.receipts, [])

        # the old incomplete item cannot be patched into a new frame
        unfinished = [r for r in desk.ledger if not r.terminated][0]
        with self.assertRaises(ReceiptError):
            case.add(unfinished)
        desk.reopen_receipt(unfinished)
        self.assertTrue(unfinished.reopened)
        self.assertFalse(unfinished.terminated)

    def test_reopen_sealed_label(self):
        desk = ReceiptDesk()
        desk.require('L', 1)
        case = desk.case('L')
        case.add(FrameReceipt(0, 0, 'dev', b'x', PayloadRange(0, 1), label='L'))
        self.assertTrue(case.sealed)
        desk.prune()
        self.assertTrue(case.archived)
        desk.reopen_label('L')
        self.assertFalse(case.sealed)
        self.assertFalse(case.archived)

    def test_active_buffer_bounded_by_unfinished_range(self):
        desk = ReceiptDesk()
        protocol = LabeledCollector()
        bind(desk, protocol)
        protocol.connection_made(FakeTransport('dev'))
        protocol.data_received(b'pending')          # 7 unfinished bytes
        self.assertEqual(desk.active_buffer_bytes(protocol), 7)

        # terminating the generation releases the unfinished range
        protocol.connection_lost(None)
        self.assertEqual(desk.active_buffer_bytes(protocol), 0)

        # reopening the loss item brings it back into the active buffer
        unfinished = [r for r in desk.ledger if not r.terminated][0]
        desk.reopen_receipt(unfinished)
        self.assertEqual(desk.active_buffer_bytes(protocol), 7)

    def test_active_buffer_bounded_by_active_labels(self):
        desk = ReceiptDesk()
        desk.require('L', 2)
        protocol = LabeledCollector()
        bind(desk, protocol)
        protocol.connection_made(FakeTransport('dev'))

        protocol.data_received(b'L:a\0')
        case = desk.case('L')
        self.assertFalse(case.sealed)
        self.assertEqual(desk.active_buffer_bytes(protocol), 3)

        # unrelated terminal generations and old history must not grow it
        before = desk.active_buffer_bytes(protocol)
        for generation in range(1, 20):
            desk.mark_terminal(FieldTicket(Terminal.CANCELLED, generation, 'old'))
        self.assertEqual(desk.active_buffer_bytes(protocol), before)

        # completing the label and pruning releases its space
        protocol.data_received(b'L:b\0')
        self.assertTrue(case.sealed)
        desk.prune()
        self.assertEqual(desk.active_buffer_bytes(protocol), 0)

        # reopening the sealed case brings its receipts back
        desk.reopen_label('L')
        self.assertEqual(desk.active_buffer_bytes(protocol), 6)


class TestReaderThreadIntegration(unittest.TestCase):
    def test_timeout_ticket_and_cancel_via_reader_thread(self):
        tickets = []

        class ThreadedCollector(Collector):
            def handle_ticket(self, ticket):
                tickets.append(ticket)

        ser = serial.serial_for_url(PORT, baudrate=115200, timeout=0.1)
        thread = serial.threaded.ReaderThread(ser, ThreadedCollector)
        thread.start()
        transport, protocol = thread.connect()
        try:
            deadline = time.monotonic() + 2
            while not tickets and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(tickets)
            self.assertEqual(tickets[0].kind, Terminal.TIMEOUT)
            self.assertTrue(protocol.active)
        finally:
            thread.stop()

        self.assertEqual(tickets[-1].kind, Terminal.CANCELLED)
        self.assertFalse(protocol.active)


if __name__ == '__main__':
    import sys
    sys.stdout.write(__doc__)
    if len(sys.argv) > 1:
        PORT = sys.argv[1]
    sys.argv[1:] = ['-v']
    unittest.main()
