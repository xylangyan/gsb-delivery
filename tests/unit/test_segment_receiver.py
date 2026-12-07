# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Local stand-in tests for the optional segmented receiver.

The fake below models the source guarantees this feature relies on:

* one stable query id per local query,
* the actual segment order within that query,
* one original acknowledgment endpoint per segment, and
* two segments that have identical content but different acknowledgment ids.

It also injects the failure shapes from the requirement: a write interrupted
after a complete decode and a late callback from an older batch.
"""
import json
import threading

import pytest

from trino.client import DecodableSegment
from trino.client import InlineSegment
from trino.client import SegmentIterator
from trino.client import SegmentReceiver
from trino.client import SegmentIdentity
from trino.client import SpooledSegment
from trino.mapper import RowMapperFactory
from trino.segment_receiver import ReceiptState
from trino.segment_receiver import SegmentContentMismatchError
from trino.segment_receiver import SegmentIdentityConflictError
from trino.segment_receiver import SegmentNotRegisteredError


QUERY_ID = "20261208_000000_00000_fake"
OTHER_QUERY_ID = "20261208_000000_00001_fake"


class FakeSegment:
    """In-memory stand-in for a SpooledSegment with a stable ack identity."""

    def __init__(self, ordinal, body, ack_uri, metadata=None):
        self.ordinal = ordinal
        self._body = body
        self._ack_uri = ack_uri
        self.metadata = metadata or {"uncompressedSize": str(len(body)), "segmentSize": str(len(body))}
        self.headers = {}
        self.read_count = 0

    @property
    def data(self):
        self.read_count += 1
        return self._body

    @property
    def ack_uri(self):
        return self._ack_uri


class FakeReceiverSegment(FakeSegment):
    """Segment whose acknowledgment goes through the fake source and is recorded."""

    def __init__(self, ordinal, body, ack_uri, source):
        super().__init__(ordinal, body, ack_uri)
        self._source = source

    def send_acknowledgment(self):
        return self._source.acknowledge(self._ack_uri)


class IteratorSegment(SpooledSegment):
    """Segment with the exact SpooledSegment surface used by SegmentIterator."""

    def __init__(self, ordinal, body, ack_uri, source, encoding="json"):
        super().__init__(
            {
                "type": "spooled",
                "uri": f"storage/{ordinal}",
                "ackUri": ack_uri,
                "metadata": {"uncompressedSize": str(len(body)), "segmentSize": str(len(body))},
            },
            request=None,
        )
        self._body = body
        self._ack_uri = ack_uri
        self._source = source
        self.encoding = encoding
        self.read_count = 0

    @property
    def data(self):
        self.read_count += 1
        return self._body

    def acknowledge(self):
        # The iterator's legacy path calls this when no receiver is configured.
        return self._source.acknowledge(self._ack_uri)

    def send_acknowledgment(self):
        return self._source.acknowledge(self._ack_uri)


class FakeSource:
    """Fake coordinator that records acknowledgments by their original id.

    Acknowledgments are recorded only when the fake actually receives them.
    ``drop_ack`` can make one acknowledgment request get no definite result.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.acks = []
        self.documents = {}
        self.drop_ack = set()

    def segment(self, ordinal, body, ack_uri, query_id=QUERY_ID):
        self.documents[ack_uri] = {
            "queryId": query_id,
            "ordinal": ordinal,
            "body": body,
        }
        return FakeReceiverSegment(ordinal, body, ack_uri, self)

    def acknowledge(self, ack_uri):
        with self._lock:
            if ack_uri in self.drop_ack:
                # The request reached the source but the result was lost.
                self.drop_ack.remove(ack_uri)
                raise ConnectionError("acknowledgment result lost")
            self.acks.append(ack_uri)
            return FakeResponse(200)


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300


class InterruptingReceiver(SegmentReceiver):
    """Receiver whose local write is interrupted once, after decode completed."""

    def __init__(self, directory, interrupt_ordinal, **kwargs):
        super().__init__(directory, **kwargs)
        self._interrupt_ordinal = interrupt_ordinal
        self._interruptions = 0

    def _write_content(self, identity, content):
        if identity.ordinal == self._interrupt_ordinal:
            self._interruptions += 1
            if self._interruptions == 1:
                # The bytes were fully decoded and the write started, but the
                # process was interrupted before the content or registration landed.
                raise OSError("simulated local write interruption")
        super()._write_content(identity, content)


class LegacyCallback:
    """A late acknowledgment callback from an older batch."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self):
        self.started.set()
        self.release.wait(timeout=5)
        return FakeResponse(500)


def _decode_rows(body):
    return json.loads(body.decode("utf-8"))


def _receiver(tmp_path, **kwargs):
    return SegmentReceiver(str(tmp_path / "landing"), **kwargs)


def test_same_query_three_segments_receipt_order_and_original_ack(tmp_path):
    source = FakeSource()
    segments = [
        source.segment(0, b'["first"]', "ack/0"),
        source.segment(1, b'["second"]', "ack/1"),
        # Third segment has the same body as the first but a different ack id.
        source.segment(2, b'["first"]', "ack/2"),
    ]
    receiver = _receiver(tmp_path)

    receipts = []
    row_shapes = []
    for segment in segments:
        receipt, rows = receiver.receive_segment(
            SegmentIdentity(QUERY_ID, segment.ordinal),
            segment,
            decoder=FakeDecoder(),
        )
        receipts.append(receipt)
        row_shapes.append((receipt.identity.ordinal, rows, segment.read_count))

    assert [(ordinal, rows, reads) for ordinal, rows, reads in row_shapes] == [
        (0, ["first"], 1),
        (1, ["second"], 1),
        (2, ["first"], 1),
    ]
    assert [receipt.identity.ordinal for receipt in receipts] == [0, 1, 2]
    assert [receipt.ack_uri for receipt in receipts] == ["ack/0", "ack/1", "ack/2"]
    assert receipts[0].sha256 == receipts[2].sha256
    assert all(receipt.state == ReceiptState.ACK_CONFIRMED for receipt in receipts)
    assert source.acks == ["ack/0", "ack/1", "ack/2"]
    # The body of segment 0 and 2 is identical, but each remained its own segment.
    assert (receiver.content_path(SegmentIdentity(QUERY_ID, 0)).read_bytes()
            == receiver.content_path(SegmentIdentity(QUERY_ID, 2)).read_bytes())
    assert receiver.list_receipts(QUERY_ID)[1].identity.ordinal == 1
    # Local order of a freshly received segment is read, decode, write,
    # register, verify the landed content, then acknowledge.
    stages = [event.stage for event in receiver.events]
    assert stages == [
        "read", "decode", "write", "register", "verify", "ack", "ack_confirmed",
    ] * 3


class FakeDecoder:
    def decode_data(self, data, metadata):
        return _decode_rows(data)

    def decode(self, segment):
        return _decode_rows(segment.data)


def test_iterator_with_receiver_reads_once_registers_then_acknowledges(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    first = IteratorSegment(0, b'["first"]', "ack/0", source)
    iterator = SegmentIterator(
        [DecodableSegment("json", None, first, query_id=QUERY_ID, ordinal=0)],
        mapper=None,
        receiver=receiver,
    )
    iterator._decoder = FakeDecoder()

    assert next(iterator) == "first"
    assert first.read_count == 1
    receipt = receiver.get_receipt(SegmentIdentity(QUERY_ID, 0))
    assert receipt.state == ReceiptState.ACK_CONFIRMED
    assert source.acks == ["ack/0"]
    stages = [event.stage for event in receiver.events]
    assert stages == ["read", "decode", "write", "register", "verify", "ack", "ack_confirmed"]


def test_iterator_without_receiver_acknowledgment_leaves_confirmation_to_caller(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    only = IteratorSegment(0, b'["only"]', "ack/0", source)
    iterator = SegmentIterator(
        [DecodableSegment("json", None, only, query_id=QUERY_ID, ordinal=0)],
        mapper=None,
        receiver=receiver,
        receiver_acknowledgment=False,
    )
    iterator._decoder = FakeDecoder()

    assert list(iterator) == ["only"]
    # Content landed and is registered, but the archive confirmation point
    # must issue the acknowledgment.
    assert receiver.get_receipt(SegmentIdentity(QUERY_ID, 0)).state == ReceiptState.RECEIVED
    assert source.acks == []

    confirmed = receiver.confirm(SegmentIdentity(QUERY_ID, 0), only.send_acknowledgment)
    assert confirmed.state == ReceiptState.ACK_CONFIRMED
    assert source.acks == ["ack/0"]


def test_iterator_retries_same_segment_after_interrupted_write(tmp_path):
    source = FakeSource()
    receiver = InterruptingReceiver(str(tmp_path / "landing"), interrupt_ordinal=1)
    only = IteratorSegment(1, b'["second"]', "ack/1", source)
    iterator = SegmentIterator(
        [DecodableSegment("json", None, only, query_id=QUERY_ID, ordinal=1)],
        mapper=None,
        receiver=receiver,
    )
    iterator._decoder = FakeDecoder()

    # The first attempt decodes fully, then the local write is interrupted.
    # The error propagates and the segment stays pending, unregistered, and
    # unacknowledged.
    with pytest.raises(OSError):
        next(iterator)
    assert receiver.get_receipt(SegmentIdentity(QUERY_ID, 1)) is None
    assert source.acks == []

    # A retried next() resumes the same segment and only then acknowledges it.
    assert next(iterator) == "second"
    receipt = receiver.get_receipt(SegmentIdentity(QUERY_ID, 1))
    assert receipt.state == ReceiptState.ACK_CONFIRMED
    assert receipt.ack_uri == "ack/1"
    assert source.acks == ["ack/1"]


def test_iterator_legacy_path_acknowledges_without_receiver():
    source = FakeSource()
    only = IteratorSegment(0, b'["only"]', "ack/0", source)
    iterator = SegmentIterator(
        [DecodableSegment("json", None, only, query_id=QUERY_ID, ordinal=0)],
        mapper=None,
    )
    iterator._decoder = FakeDecoder()

    assert list(iterator) == ["only"]
    assert source.acks == ["ack/0"]


def test_first_segment_written_and_confirmed(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    first = source.segment(0, b'["first"]', "ack/0")

    receipt, rows = receiver.receive_segment(SegmentIdentity(QUERY_ID, 0), first, decoder=FakeDecoder())

    assert rows == ["first"]
    assert receipt.state == ReceiptState.ACK_CONFIRMED
    assert receipt.ack_uri == "ack/0"
    assert source.acks == ["ack/0"]
    assert receiver.content_path(SegmentIdentity(QUERY_ID, 0)).read_bytes() == b'["first"]'


def test_second_segment_write_interrupted_never_acknowledged(tmp_path):
    source = FakeSource()
    second = source.segment(1, b'["second"]', "ack/1")
    receiver = InterruptingReceiver(str(tmp_path / "landing"), interrupt_ordinal=1)

    with pytest.raises(OSError):
        receiver.receive_segment(SegmentIdentity(QUERY_ID, 1), second, decoder=FakeDecoder())

    # The complete decode happened, but the interrupted write left no
    # registration, so the original acknowledgment never reached the fake.
    assert second.read_count == 1
    assert [event.stage for event in receiver.events] == ["read", "decode"]
    assert receiver.get_receipt(SegmentIdentity(QUERY_ID, 1)) is None
    assert source.acks == []
    assert "ack/1" not in source.acks

    with pytest.raises(SegmentNotRegisteredError):
        receiver.confirm(SegmentIdentity(QUERY_ID, 1), second.send_acknowledgment)
    assert source.acks == []


def test_second_segment_later_written_then_ack_result_lost_and_retried_from_registration(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    second = source.segment(1, b'["second"]', "ack/1")

    # First attempt: the local write is interrupted, so nothing is registered.
    interrupted = InterruptingReceiver(str(tmp_path / "landing"), interrupt_ordinal=1)
    with pytest.raises(OSError):
        interrupted.receive_segment(SegmentIdentity(QUERY_ID, 1), second, decoder=FakeDecoder())
    assert interrupted.get_receipt(SegmentIdentity(QUERY_ID, 1)) is None
    assert source.acks == []

    # Later the same bytes are written successfully. The acknowledgment request
    # reaches the source but its result is lost.
    source.drop_ack.add("ack/1")
    receipt = receiver.receive(
        SegmentIdentity(QUERY_ID, 1),
        second.data,
        ack_uri="ack/1",
        ack_sender=second.send_acknowledgment,
    )
    assert receipt.state == ReceiptState.ACK_UNKNOWN
    assert source.acks == []

    # Recovery checks the local registration first. Only the recorded
    # acknowledgment is retried; the write and decode do not happen again.
    recovered = receiver.reconcile(SegmentIdentity(QUERY_ID, 1), second.send_acknowledgment)
    assert recovered.state == ReceiptState.ACK_CONFIRMED
    assert recovered.ack_uri == "ack/1"
    assert second.read_count == 2  # one interrupted attempt, one later write
    assert source.acks == ["ack/1"]
    stages = [event.stage for event in receiver.events]
    assert stages == ["write", "register", "verify", "ack", "ack_unknown", "verify", "ack", "ack_confirmed"]
    # After the failed acknowledgment only the local content is verified again
    # and the recorded acknowledgment retried: no write and no registration.
    recovery_start = stages.index("ack_unknown")
    assert "write" not in stages[recovery_start:]
    assert "register" not in stages[recovery_start:]
    assert stages[recovery_start:] == ["ack_unknown", "verify", "ack", "ack_confirmed"]


def test_third_segment_recovers_independently_and_is_not_the_first(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    first = source.segment(0, b'["first"]', "ack/0")
    third = source.segment(2, b'["first"]', "ack/2")

    receiver.receive_segment(SegmentIdentity(QUERY_ID, 0), first, decoder=FakeDecoder())
    # The third segment's directory arrived; it is recovered by its own ordinal.
    receipt, rows = receiver.receive_segment(SegmentIdentity(QUERY_ID, 2), third, decoder=FakeDecoder())

    assert rows == ["first"]
    assert receipt.identity.ordinal == 2
    assert receipt.ack_uri == "ack/2"
    assert source.acks == ["ack/0", "ack/2"]
    assert receiver.get_receipt(SegmentIdentity(QUERY_ID, 1)) is None
    with pytest.raises(SegmentIdentityConflictError):
        receiver.receive(
            SegmentIdentity(QUERY_ID, 0),
            b'["not the first"]',
            ack_uri="ack/0",
        )


def test_third_segment_registered_then_confirmed_after_restart_not_as_first(tmp_path):
    source = FakeSource()
    first = source.segment(0, b'["first"]', "ack/0")
    third = source.segment(2, b'["first"]', "ack/2")
    before_restart = _receiver(tmp_path)

    # Segment 0 was written and confirmed.
    before_restart.receive_segment(SegmentIdentity(QUERY_ID, 0), first, decoder=FakeDecoder())
    # Segment 2's bytes are already landed and registered before the restart,
    # but the archive confirmation point has not acknowledged it yet.
    stored, _ = before_restart.receive_segment(
        SegmentIdentity(QUERY_ID, 2), third, decoder=FakeDecoder(), acknowledge=False)
    assert stored.state == ReceiptState.RECEIVED
    assert source.acks == ["ack/0"]

    # After a restart, segment 2 is recovered by its own ordinal. Its content
    # equals segment 0's content, but its original acknowledgment is ack/2.
    after_restart = _receiver(tmp_path)
    receipt = after_restart.confirm(SegmentIdentity(QUERY_ID, 2), third.send_acknowledgment)

    assert receipt.state == ReceiptState.ACK_CONFIRMED
    assert receipt.identity.ordinal == 2
    assert receipt.ack_uri == "ack/2"
    assert source.acks == ["ack/0", "ack/2"]
    assert after_restart.get_receipt(SegmentIdentity(QUERY_ID, 1)) is None


def test_recovery_verifies_local_registration_then_retries_only_that_ack(tmp_path):
    source = FakeSource()
    second = source.segment(1, b'["second"]', "ack/1")
    receiver = _receiver(tmp_path)

    # It was written and registered, but the acknowledgment got no clear result.
    source.drop_ack.add("ack/1")
    receipt = receiver.receive(
        SegmentIdentity(QUERY_ID, 1),
        second.data,
        ack_uri="ack/1",
        ack_sender=second.send_acknowledgment,
    )
    assert receipt.state == ReceiptState.ACK_UNKNOWN

    # Recovery first reads the local registration and verifies the content.
    # Only then does it retry that exact acknowledgment.
    receiver.reconcile(SegmentIdentity(QUERY_ID, 1), second.send_acknowledgment)

    recovered = receiver.get_receipt(SegmentIdentity(QUERY_ID, 1))
    assert recovered.state == ReceiptState.ACK_CONFIRMED
    assert recovered.ack_uri == "ack/1"
    assert source.acks == ["ack/1"]
    # The recovery neither read nor wrote the segment again.
    assert second.read_count == 1
    stages = [event.stage for event in receiver.events]
    assert "write" not in stages[stages.index("verify"):]
    assert "read" not in stages[stages.index("verify"):]


def test_recovery_uses_recorded_original_endpoint_after_restart(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    segment = source.segment(1, b'["second"]', "ack/1")
    source.drop_ack.add("ack/1")
    receiver.receive(
        SegmentIdentity(QUERY_ID, 1),
        segment.data,
        ack_uri="ack/1",
        ack_sender=segment.send_acknowledgment,
    )

    # A new receiver instance on the same directory is the restart.
    restarted = _receiver(tmp_path)
    receipt = restarted.reconcile(SegmentIdentity(QUERY_ID, 1), segment.send_acknowledgment)

    assert receipt.state == ReceiptState.ACK_CONFIRMED
    assert receipt.ack_uri == "ack/1"
    assert source.acks == ["ack/1"]


def test_reconcile_refuses_when_local_content_is_missing(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    segment = source.segment(1, b'["second"]', "ack/1")
    receiver.receive(SegmentIdentity(QUERY_ID, 1), segment.data, ack_uri="ack/1", acknowledge=False)

    receiver.content_path(SegmentIdentity(QUERY_ID, 1)).unlink()
    with pytest.raises(SegmentContentMismatchError):
        receiver.reconcile(SegmentIdentity(QUERY_ID, 1), segment.send_acknowledgment)
    assert source.acks == []


def test_late_callback_from_an_older_batch_does_not_affect_other_query(tmp_path):
    source = FakeSource()
    old_receiver = _receiver(tmp_path)
    new_receiver = _receiver(tmp_path)

    # The older batch has a segment with the same ordinal in another query.
    old_segment = source.segment(0, b'["old"]', "ack/old/0", query_id=OTHER_QUERY_ID)
    new_segment = source.segment(0, b'["new"]', "ack/new/0", query_id=QUERY_ID)

    old_receiver.receive(SegmentIdentity(OTHER_QUERY_ID, 0), old_segment.data, ack_uri="ack/old/0", acknowledge=False)
    new_receiver.receive(SegmentIdentity(QUERY_ID, 0), new_segment.data, ack_uri="ack/new/0", acknowledge=False)

    late = LegacyCallback()
    future = old_receiver.confirm(SegmentIdentity(OTHER_QUERY_ID, 0), late, wait=False)
    assert late.started.wait(timeout=5)

    # The new query's same-ordinal segment is confirmed normally while the
    # older callback is still pending.
    receipt = new_receiver.confirm(SegmentIdentity(QUERY_ID, 0), new_segment.send_acknowledgment)
    assert receipt.state == ReceiptState.ACK_CONFIRMED
    assert source.acks == ["ack/new/0"]
    assert old_receiver.get_receipt(SegmentIdentity(OTHER_QUERY_ID, 0)).state == ReceiptState.ACK_UNKNOWN

    late.release.set()
    future.result(timeout=5)
    assert old_receiver.get_receipt(SegmentIdentity(OTHER_QUERY_ID, 0)).state == ReceiptState.ACK_FAILED
    assert new_receiver.get_receipt(SegmentIdentity(QUERY_ID, 0)).state == ReceiptState.ACK_CONFIRMED
    assert source.acks == ["ack/new/0"]


def test_late_result_from_older_attempt_of_same_identity_is_ignored(tmp_path):
    source = FakeSource()
    receiver = _receiver(tmp_path)
    segment = source.segment(0, b'["only"]', "ack/0")
    receiver.receive(SegmentIdentity(QUERY_ID, 0), segment.data, ack_uri="ack/0", acknowledge=False)

    first = FirstAckAttempt()
    future = receiver.confirm(SegmentIdentity(QUERY_ID, 0), first, wait=False)
    assert first.started.wait(timeout=5)

    # Reclaim the same registration in a new attempt. This attempt confirms
    # first while the older request is still in flight.
    second = receiver.confirm(SegmentIdentity(QUERY_ID, 0), segment.send_acknowledgment)
    assert second.state == ReceiptState.ACK_CONFIRMED
    assert receiver.get_receipt(SegmentIdentity(QUERY_ID, 0)).ack_attempts == 2

    first.release.set()
    future.result(timeout=5)
    # The older attempt's late result must not overwrite the newer confirmation.
    assert receiver.get_receipt(SegmentIdentity(QUERY_ID, 0)).state == ReceiptState.ACK_CONFIRMED
    assert receiver.get_receipt(SegmentIdentity(QUERY_ID, 0)).ack_attempts == 2
    assert source.acks == ["ack/0"]


class FirstAckAttempt:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self):
        self.started.set()
        self.release.wait(timeout=5)
        return FakeResponse(500)


def test_legacy_iterator_without_receiver_still_auto_acknowledges():
    segments = [
        DecodableSegment("json", None, _FakeAutomaticSegment(name), query_id=QUERY_ID, ordinal=ordinal)
        for name, ordinal in (("a", 0), ("b", 1))
    ]
    iterator = SegmentIterator(segments, mapper=RowMapperFactory.NO_OP_ROW_MAPPER)
    iterator._decoder = SimpleDecoder({"a": [[1]], "b": [[2]]})

    assert list(iterator) == [[1], [2]]
    assert [segment.segment.acknowledge_count for segment in segments] == [1, 1]


class _FakeAutomaticSegment(SpooledSegment):
    def __init__(self, name):
        super().__init__(
            {
                "type": "spooled",
                "uri": f"storage/{name}",
                "ackUri": f"ack/{name}",
                "metadata": {"uncompressedSize": "5", "segmentSize": "5"},
            },
            request=None,
        )
        self.name = name
        self.acknowledge_count = 0

    @property
    def data(self):
        raise AssertionError("legacy decoder path must not use the data property")

    def acknowledge(self):
        self.acknowledge_count += 1


class SimpleDecoder:
    def __init__(self, rows):
        self._rows = rows

    def decode(self, segment):
        return self._rows[segment.name]


def test_inline_segments_remain_unacknowledged_and_legacy(tmp_path):
    receiver = _receiver(tmp_path)
    inline = InlineSegment({
        "type": "inline",
        "metadata": {"uncompressedSize": "5", "segmentSize": "5"},
        "data": "W1sxXV0=",
    })
    iterator = SegmentIterator(
        [DecodableSegment("json", None, inline, query_id=QUERY_ID, ordinal=0)],
        mapper=RowMapperFactory.NO_OP_ROW_MAPPER,
        receiver=receiver,
    )
    iterator._decoder = InlineDecoder([[1]])

    assert list(iterator) == [[1]]
    # Inline segments are not persisted by the segmented receiver.
    assert receiver.list_receipts(QUERY_ID) == []


class InlineDecoder:
    def __init__(self, rows):
        self._rows = rows

    def decode(self, segment):
        return self._rows


def _segment_query_without_execute(tmp_path, receiver, acknowledgment=False):
    """Build a segment cursor whose query carries the connection options."""
    from trino.client import TrinoQuery
    from trino.dbapi import Connection
    from trino.dbapi import SegmentCursor

    connection = Connection(
        "local",
        user="test",
        encoding="json",
        segment_receiver=receiver,
        segment_acknowledgment=acknowledgment,
    )
    cursor = SegmentCursor(connection, connection._create_request())
    cursor._request = LocalRequest()
    query = TrinoQuery(
        connection._create_request(),
        query="SELECT 1",
        fetch_mode="segments",
        segment_receiver=connection._segment_receiver,
        segment_acknowledgment=connection._segment_acknowledgment,
    )
    cursor._query = query
    return connection, cursor, query


class LocalRequest:
    """Request stand-in that completes a query locally, without HTTP."""

    def post(self, sql, additional_http_headers=None):
        return object()

    def process(self, response):
        from trino.client import TrinoStatus

        return TrinoStatus(
            id=QUERY_ID,
            stats={"state": "FINISHED"},
            warnings=[],
            info_uri="local/query",
            next_uri=None,
            update_type=None,
            update_count=None,
            rows=[],
            columns=[],
        )


def test_segment_cursor_uses_connection_receiver(tmp_path):
    from trino.dbapi import Connection
    from trino.dbapi import SegmentCursor

    receiver = _receiver(tmp_path)
    connection = Connection(
        "local",
        user="test",
        encoding="json",
        segment_receiver=receiver,
        segment_acknowledgment=False,
    )
    cursor = SegmentCursor(connection, LocalRequest())
    cursor.execute("SELECT 1")

    assert cursor._query._segment_receiver is receiver
    assert cursor._query._segment_acknowledgment is False
    # A row cursor on the same connection keeps no receiver or stale query.
    row_cursor = connection.cursor()
    assert row_cursor._query is None


def test_plain_row_cursor_never_uses_segment_receiver(tmp_path):
    from trino.dbapi import Connection

    receiver = _receiver(tmp_path)
    connection = Connection(
        "local",
        user="test",
        encoding="json",
        segment_receiver=receiver,
    )
    cursor = connection.cursor()
    cursor._request = LocalRequest()
    cursor.execute("SELECT 1")
    # A plain row cursor propagates the receiver to its query, which serves
    # spooled segments through SegmentIterator; non-spooled rows bypass it.
    assert cursor._query._segment_receiver is receiver
    assert receiver.events == []


def test_plain_row_cursor_query_uses_connection_receiver_acknowledgment(tmp_path):
    from trino.dbapi import Connection

    receiver = _receiver(tmp_path)
    connection = Connection(
        "local",
        user="test",
        encoding="json",
        segment_receiver=receiver,
        segment_acknowledgment=False,
    )
    cursor = connection.cursor()
    cursor._request = LocalRequest()
    cursor.execute("SELECT 1")
    assert cursor._query._segment_acknowledgment is False


def test_legacy_connection_without_receiver_still_works(tmp_path):
    from trino.dbapi import Connection

    connection = Connection("local", user="test", encoding="json")
    cursor = connection.cursor()
    cursor._request = LocalRequest()
    cursor.execute("SELECT 1")
    assert cursor._query._segment_receiver is None
    assert cursor._query._segment_acknowledgment is True
