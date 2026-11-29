import io
import unittest
from unittest import mock

import singer
from singer import (
    ActivateVersionMessage,
    RecordMessage,
    SchemaMessage,
    StateMessage,
)
from singer.dualforward import (
    INBOX_EFFECTIVE,
    INBOX_STAGED,
    BillingSink,
    DualForwarder,
    RegistrySink,
    StreamRouter,
)

EXPORT = 'exp-20261130-01'

STATE_40 = {'bookmarks': {'customers_old': {'offset': 40}}}
STATE_42 = {'bookmarks': {'customers_old': {'offset': 42}}}
STATE_51 = {'bookmarks': {'customers_old': {'offset': 51},
                        'customers_v2': {'version': 2},
                        'orders_v2': {'version': 2}}}

CORRECTION_41 = {'id': 7, 'name': 'Acme', 'note': 'correction-line-41'}
CORRECTION_50 = {'id': 7, 'name': 'Acme', 'note': 'correction-line-50'}

CUSTOMERS_V2_SCHEMA = {
    'type': 'object',
    'properties': {'region': {'type': 'string'},
                   'id': {'type': 'integer'},
                   'name': {'type': 'string'}},
}
ORDERS_V2_SCHEMA = {
    'type': 'object',
    'properties': {'order_id': {'type': 'string'},
                   'customer_region': {'type': 'string'},
                   'customer_id': {'type': 'integer'},
                   'total': {'type': 'integer'}},
}

ORDER_O9 = {'order_id': 'O9', 'customer_region': 'east', 'customer_id': 7,
            'total': 900}
CUSTOMER_WEST_7 = {'region': 'west', 'id': 7, 'name': 'Acme West'}
CUSTOMER_EAST_7 = {'region': 'east', 'id': 7, 'name': 'Acme East'}


def export_lines():
    """The message log, line numbers counted from the start of the file."""
    return [
        (40, StateMessage(STATE_40)),
        (41, RecordMessage('customers_old', CORRECTION_41)),
        (42, StateMessage(STATE_42)),
        (43, SchemaMessage('customers_v2', CUSTOMERS_V2_SCHEMA,
                           ['region', 'id'])),
        (44, SchemaMessage('orders_v2', ORDERS_V2_SCHEMA, ['order_id'])),
        (45, RecordMessage('orders_v2', ORDER_O9, version=2)),
        (46, RecordMessage('customers_v2', CUSTOMER_WEST_7, version=2)),
        (47, RecordMessage('customers_v2', CUSTOMER_EAST_7, version=2)),
        (48, ActivateVersionMessage('customers_v2', 2)),
        (49, ActivateVersionMessage('orders_v2', 2)),
        (50, RecordMessage('customers_old', CORRECTION_50)),
        (51, StateMessage(STATE_51)),
    ]


class FlakyBillingSink(BillingSink):
    """Billing sink whose commit acknowledgement can get lost.

    The commit itself is persisted; only the ack back to the caller is
    dropped, and the connection breaks right after.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._drop_ack_lines = set()

    def drop_ack_for(self, line_no):
        self._drop_ack_lines.add(line_no)

    def receive(self, export_id, line_no, message):
        ack = super().receive(export_id, line_no, message)
        if line_no in self._drop_ack_lines:
            self._drop_ack_lines.discard(line_no)
            self.disconnect()
            raise ConnectionError(f'ack lost for line {line_no}')
        return ack


def build_forwarder():
    router = StreamRouter({
        'customers_old': {'registry'},
        'customers_v2': {'billing'},
        'orders_v2': {'billing'},
    })
    registry = RegistrySink('registry', stream_keys={'customers_old': ['id']})
    billing = FlakyBillingSink(
        'billing',
        references={'orders_v2': [
            ('customers_v2',
             lambda record: (record['customer_region'],
                             record['customer_id']))]})
    # Lines 1..39 of this export predate the forwarding session.
    registry.seed_confirmed(EXPORT, 39)
    billing.seed_confirmed(EXPORT, 39)
    forwarder = DualForwarder(router, {'registry': registry,
                                       'billing': billing})
    return forwarder, registry, billing


class TestDualForwardScenario(unittest.TestCase):

    def test_resumable_dual_forward(self):
        forwarder, registry, billing = build_forwarder()
        lines = export_lines()

        # Phase 1: both sinks confirm the STATE at line 40, then the
        # correction at 41 and the STATE at 42.
        for line_no, message in lines[:3]:
            results = forwarder.forward(EXPORT, line_no, message)
            for result in results.values():
                self.assertNotIsInstance(result, Exception)
        self.assertEqual(registry.confirmed_line(EXPORT), 42)
        self.assertEqual(billing.confirmed_line(EXPORT), 42)

        # Lines 43..46: schemas, order O9 and the west customer reach
        # the billing sink and stay staged.
        for line_no, message in lines[3:7]:
            forwarder.forward(EXPORT, line_no, message)
        self.assertEqual(billing.staged_records('orders_v2'),
                         {('O9',): ORDER_O9})
        self.assertEqual(billing.staged_records('customers_v2'),
                         {('west', 7): CUSTOMER_WEST_7})
        self.assertEqual(billing.effective_records('orders_v2'), {})
        self.assertEqual(billing.effective_records('customers_v2'), {})
        self.assertEqual(billing.get_received(EXPORT, 45).status,
                         INBOX_STAGED)

        # The billing connection breaks before the east customer
        # arrives; the registry keeps receiving through line 51.
        billing.disconnect()
        for line_no, message in lines[7:]:
            results = forwarder.forward(EXPORT, line_no, message)
            self.assertIsInstance(results['billing'], ConnectionError)
            self.assertNotIsInstance(results['registry'], Exception)

        # Confirmed positions: registry 51, billing 42; the tap may only
        # resume from the STATE both sinks confirmed, i.e. line 42.
        self.assertEqual(registry.confirmed_state(EXPORT), (51, STATE_51))
        self.assertEqual(billing.confirmed_state(EXPORT), (42, STATE_42))
        self.assertEqual(forwarder.resume_state(EXPORT), (42, STATE_42))

        # O9 is persisted but not visible yet.
        self.assertEqual(billing.effective_records('orders_v2'), {})

        # Phase 2: re-read from line 43 with the same export id and the
        # original line numbers.  The billing commit of line 51 loses
        # its acknowledgement.
        billing.connect()
        billing.drop_ack_for(51)
        acks = {}
        for line_no, message in lines[3:]:
            results = forwarder.forward(EXPORT, line_no, message)
            acks[line_no] = results

        # Re-sent positions are recognized as duplicates by both sinks.
        self.assertTrue(acks[45]['billing'].duplicate)
        self.assertTrue(acks[46]['billing'].duplicate)
        self.assertTrue(acks[50]['registry'].duplicate)
        self.assertTrue(acks[51]['registry'].duplicate)

        # The commit of line 51 went through but its ack was lost.
        self.assertIsInstance(acks[51]['billing'], ConnectionError)
        self.assertFalse(billing.is_connected)

        # Reconnect: the in-database confirmed position is 51.
        billing.connect()
        self.assertEqual(billing.confirmed_state(EXPORT), (51, STATE_51))
        self.assertEqual(forwarder.resume_state(EXPORT), (51, STATE_51))

        # O9 was warehoused exactly once and is effective, attributed to
        # customer (east, 7) of version 2.
        order_entries = [entry for entry in billing.entries(EXPORT)
                         if isinstance(entry.message, RecordMessage)
                         and entry.message.stream == 'orders_v2']
        self.assertEqual(len(order_entries), 1)
        self.assertEqual(order_entries[0].line_no, 45)
        self.assertEqual(order_entries[0].status, INBOX_EFFECTIVE)
        self.assertEqual(billing.effective_records('orders_v2'),
                         {('O9',): ORDER_O9})
        customers = billing.effective_records('customers_v2')
        self.assertEqual(customers, {('west', 7): CUSTOMER_WEST_7,
                                     ('east', 7): CUSTOMER_EAST_7})
        self.assertIn((ORDER_O9['customer_region'],
                       ORDER_O9['customer_id']), customers)
        self.assertEqual(billing.staged_records('orders_v2'), {})
        self.assertEqual(billing.staged_records('customers_v2'), {})

        # The registry only ever saw the old stream; customer 7's
        # current value is the correction from line 50.
        self.assertEqual(registry.current_value('customers_old', (7,)),
                         CORRECTION_50)
        self.assertEqual(registry.current_position('customers_old', (7,)),
                         (EXPORT, 50))
        self.assertEqual(registry.get_received(EXPORT, 41).status,
                         INBOX_EFFECTIVE)
        self.assertEqual(registry.get_received(EXPORT, 50).status,
                         INBOX_EFFECTIVE)
        self.assertFalse(any(
            isinstance(entry.message, RecordMessage)
            and entry.message.stream != 'customers_old'
            for entry in registry.entries(EXPORT)))

    def test_state_not_confirmed_while_records_staged(self):
        forwarder, registry, billing = build_forwarder()
        lines = export_lines()
        for line_no, message in lines[:7]:
            forwarder.forward(EXPORT, line_no, message)

        # A STATE arriving while O9 is still staged cannot be confirmed.
        results = forwarder.forward(EXPORT, 47, StateMessage(STATE_42))
        self.assertFalse(results['billing'].state_confirmed)
        self.assertEqual(billing.confirmed_line(EXPORT), 42)


class TestSinglePathUnchanged(unittest.TestCase):
    """Plain single-path collection keeps the original read/write API."""

    def test_write_and_parse_round_trip(self):
        messages = [
            SchemaMessage('users', {'type': 'object', 'properties': {
                'id': {'type': 'integer'}}}, ['id']),
            RecordMessage('users', {'id': 1, 'name': 'Mary'}),
            StateMessage({'users': '2017-06-19T00:00:00'}),
            ActivateVersionMessage('users', 2),
        ]
        buffer = io.StringIO()
        with mock.patch('sys.stdout', buffer):
            for message in messages:
                singer.write_message(message)
        lines = buffer.getvalue().splitlines()
        self.assertEqual(len(lines), len(messages))
        for line, message in zip(lines, messages):
            self.assertEqual(singer.parse_message(line), message)

    def test_format_message_round_trip(self):
        message = RecordMessage('users', {'id': 2}, version=2)
        self.assertEqual(
            singer.parse_message(singer.format_message(message)), message)


if __name__ == '__main__':
    unittest.main()
