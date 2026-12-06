"""Re-runnable replay checks for the generation-aware reliable session.

Everything runs against the in-memory :class:`stomp.receipt.LocalTransport`
double: raw byte chunks are pushed through the real STOMP frame parser and
listener callbacks, so no external broker is required.
"""

import time

import pytest

import stomp.exception
from stomp.listener import ConnectionListener
from stomp.receipt import LocalTransport, ReliableSession
from stomp.utils import parse_frame

SUB = "SUB-1"
MSG_ONE = "MSG-1"
MSG_NINE = "MSG-9"
MSG_SEVEN = "MSG-7"


def wait_until(predicate, timeout=2.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def connected_frame():
    return b"CONNECTED\nversion:1.1\nsession:replay\n\n\x00"


def message_frame(message_id, body, subscription=SUB, extra_headers=None, trailing_lf=False):
    headers = [
        "subscription:%s" % subscription,
        "message-id:%s" % message_id,
        "content-length:%d" % len(body),
    ]
    if extra_headers:
        headers.extend("%s:%s" % (key, value) for key, value in extra_headers.items())
    raw = ("MESSAGE\n" + "\n".join(headers) + "\n\n").encode("utf-8") + body + b"\x00"
    if trailing_lf:
        raw += b"\n"
    return raw


def receipt_frame(receipt_id):
    return ("RECEIPT\nreceipt-id:%s\n\n\x00" % receipt_id).encode("utf-8")


@pytest.fixture
def transport():
    transport = LocalTransport(auto_decode=False)
    transport.start_io()
    yield transport
    transport.stop_io()


@pytest.fixture
def session(transport):
    consumed = []
    session = ReliableSession(transport, SUB, consumed.append)
    return transport, session, consumed


def connect_generation(transport, session, generation):
    transport.feed(connected_frame())
    assert wait_until(lambda: session.generation == generation)
    assert transport.is_connected()


class TestFragmentedMessageAndHeartbeats(object):
    def test_nul_body_framed_over_two_chunks_and_heartbeat_rules(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)

        body = b"x\x00y"
        full = message_frame(MSG_ONE, body)
        nul_in_body = full.index(b"\x00")
        first_chunk = full[:nul_in_body + 1]   # preamble, 'x' and the body NUL
        second_chunk = full[nul_in_body + 1:]  # 'y' and the explicit terminator
        assert second_chunk == b"y\x00"

        transport.feed(first_chunk)
        # The connection looks alive, but the half-received frame must stay buffered.
        assert wait_until(lambda: transport.is_connected())
        time.sleep(0.1)
        assert consumed == []
        assert session.all_messages() == []
        assert session.pending_delivery() == []
        assert "message-received" not in session.event_names()

        transport.feed(second_chunk)
        assert wait_until(lambda: len(consumed) == 1)
        message = consumed[0]
        assert message.body == b"x\x00y"
        assert message.generation == 1
        assert message.headers["content-length"] == "3"
        assert message.raw_chunks == [first_chunk, second_chunk]

        # A standalone LF after the terminator is a real heartbeat.
        transport.feed(b"\n")
        assert wait_until(lambda: session.heartbeats == 1)
        assert len(consumed) == 1

        # An LF carried in the same block as the terminator is ordinary framing.
        transport.feed(message_frame("MSG-2", b"z", trailing_lf=True))
        assert wait_until(lambda: len(consumed) == 2)
        time.sleep(0.1)
        assert session.heartbeats == 1

    def test_ack_only_settles_after_same_generation_receipt(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)
        transport.feed(message_frame(MSG_ONE, b"hello"))
        assert wait_until(lambda: len(consumed) == 1)
        message = consumed[0]

        receipt_id = session.ack(message, receipt_id="R-1")
        assert receipt_id == "R-1"
        assert message.ack_sent and not message.ack_received
        assert session.in_flight_messages() == [message]

        ack_frames = [frame for frame in transport.sent_frames() if frame.cmd == "ACK"]
        assert len(ack_frames) == 1
        assert ack_frames[0].headers["message-id"] == MSG_ONE
        assert ack_frames[0].headers["subscription"] == SUB
        assert ack_frames[0].headers["receipt"] == "R-1"

        transport.feed(receipt_frame("R-1"))
        assert wait_until(lambda: message.ack_received)
        assert session.in_flight_messages() == []
        assert session.is_settled(MSG_ONE, generation=1)
        assert session.settled_messages() == [message]


class TestConnectionGenerations(object):
    def test_late_old_receipt_cannot_confirm_new_generation_message(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)

        transport.feed(message_frame(MSG_NINE, b"old-body"))
        assert wait_until(lambda: len(consumed) == 1)
        generation_one_message = session.get_message(MSG_NINE, generation=1)

        transport.feed(message_frame(MSG_SEVEN, b"seven"))
        assert wait_until(lambda: len(consumed) == 2)

        # Application ACK is still in flight when the first generation dies.
        session.ack(generation_one_message, receipt_id="R-OLD")
        assert session.in_flight_receipts.keys() == {"R-OLD"}

        transport.simulate_heartbeat_timeout()
        assert session.failure_reasons == ["heartbeat-timeout"]
        assert not session.active
        assert generation_one_message.ack_interrupted
        assert session.in_flight_messages() == []
        # A dead generation cannot send new acknowledgements.
        with pytest.raises(stomp.exception.NotConnectedException):
            session.ack(generation_one_message)

        # Same subscription id, second actual connection generation.
        connect_generation(transport, session, 2)
        assert session.generation == 2

        # Same business message id, different body, no redelivery evidence.
        transport.feed(message_frame(MSG_NINE, b"new-body"))
        assert wait_until(lambda: len(consumed) == 3)
        generation_two_message = session.get_message(MSG_NINE, generation=2)
        assert generation_two_message is not generation_one_message
        assert generation_two_message.body == b"new-body"
        assert generation_two_message.redelivered is True
        assert generation_two_message.redelivery_evidence is None
        assert not generation_two_message.consumer_suppressed

        # The late receipt from the dead generation must not settle the new frame.
        transport.feed(receipt_frame("R-OLD"))
        assert wait_until(lambda: ("R-OLD", 1) in session.late_receipts)
        time.sleep(0.1)
        assert not generation_two_message.ack_received
        assert not generation_one_message.ack_received
        assert not session.is_settled(MSG_NINE, generation=2)
        assert session.in_flight_messages() == []

        # Only a receipt claimed by the current generation settles the new message.
        session.ack(generation_two_message, receipt_id="R-NEW")
        transport.feed(receipt_frame("R-NEW"))
        assert wait_until(lambda: generation_two_message.ack_received)
        assert session.is_settled(MSG_NINE, generation=2)
        assert not session.is_settled(MSG_NINE, generation=1)

    def test_proven_broker_redelivery_is_deduped_but_acked_on_current_generation(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)
        transport.feed(message_frame(MSG_SEVEN, b"seven"))
        assert wait_until(lambda: len(consumed) == 1)
        generation_one_seven = session.get_message(MSG_SEVEN, generation=1)

        transport.simulate_heartbeat_timeout()
        connect_generation(transport, session, 2)

        redelivered = message_frame(MSG_SEVEN, b"seven", extra_headers={"redelivered": "true"})
        transport.feed(redelivered)
        assert wait_until(lambda: len(session.redeliveries) == 1)
        time.sleep(0.1)

        # Deduped: the consumer must not see the same business message again.
        assert len(consumed) == 1
        generation_two_seven = session.get_message(MSG_SEVEN, generation=2)
        assert generation_two_seven is not generation_one_seven
        assert generation_two_seven.consumer_suppressed
        assert generation_two_seven.redelivery_evidence == {"redelivered": "true"}
        assert generation_two_seven.ack_sent
        assert not generation_two_seven.ack_received

        ack_frames = [frame for frame in transport.sent_frames()
                      if frame.cmd == "ACK" and frame.headers["message-id"] == MSG_SEVEN]
        assert len(ack_frames) == 1
        assert ack_frames[0].headers["subscription"] == SUB
        receipt_id = generation_two_seven.ack_receipt_id

        transport.feed(receipt_frame(receipt_id))
        assert wait_until(lambda: generation_two_seven.ack_received)
        assert session.is_settled(MSG_SEVEN, generation=2)
        assert not session.is_settled(MSG_SEVEN, generation=1)

    def test_duplicate_frame_within_a_generation_is_suppressed(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)
        raw = message_frame(MSG_ONE, b"once")
        transport.feed(raw)
        assert wait_until(lambda: len(consumed) == 1)

        transport.feed(raw)
        assert wait_until(lambda: len(session.suppressed_duplicates()) == 1)
        time.sleep(0.1)
        assert len(consumed) == 1
        assert session.get_message(MSG_ONE, generation=1).duplicate is True


class TestIncompleteAndHeartbeatOnlyReplays(object):
    def test_truncated_final_frame_is_never_handed_to_consumer(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)

        transport.feed(message_frame(MSG_ONE, b"complete"))
        assert wait_until(lambda: len(consumed) == 1)

        full = message_frame("MSG-TRUNCATED", b"missing-terminator")
        transport.feed(full[:-3])  # no NUL terminator, frame cannot complete
        assert wait_until(lambda: transport.is_connected())
        time.sleep(0.2)

        # Looks active, but this run never produced a second hand-off.
        assert len(consumed) == 1
        assert session.all_messages() == [consumed[0]]
        assert session.pending_delivery() == []
        assert session.get_message("MSG-TRUNCATED", generation=1) is None

    def test_frame_completing_on_a_dead_generation_is_never_consumed(self, transport, session):
        transport, session, consumed = session
        disconnects = []
        transport.set_listener("disconnect-counter", type(
            "DisconnectCounter", (ConnectionListener,),
            {"on_disconnected": lambda self: disconnects.append(1)})())
        connect_generation(transport, session, 1)

        full = message_frame("MSG-ORPHAN", b"orphan")
        transport.feed(full[:6])
        time.sleep(0.1)
        assert consumed == []

        # The generation dies while the frame is still half-received.
        transport.simulate_heartbeat_timeout()
        assert disconnects == [1]
        transport.feed(full[6:])
        assert wait_until(lambda: session.get_message("MSG-ORPHAN", generation=1) is not None)
        time.sleep(0.1)
        assert consumed == []
        orphan = session.get_message("MSG-ORPHAN", generation=1)
        assert orphan.delivered is False

        # Reconnecting under a new generation still cannot resurrect the old frame.
        connect_generation(transport, session, 2)
        assert disconnects == [1]
        time.sleep(0.1)
        assert consumed == []
        assert session.pending_delivery() == [orphan]

    def test_heartbeats_alone_never_deliver_a_message(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)

        transport.feed_many([b"\n", b"\n", b"\n"])
        assert wait_until(lambda: session.heartbeats == 3)
        time.sleep(0.1)

        assert consumed == []
        assert session.all_messages() == []
        assert session.pending_delivery() == []
        assert session.settled_messages() == []


class TestOrdinaryFrameReception(object):
    def test_plain_listener_still_receives_frames_without_reliable_session(self, transport):
        events = []

        class PlainListener(ConnectionListener):
            def on_message(self, frame):
                events.append(("message", frame.headers["message-id"], frame.body))

            def on_heartbeat(self):
                events.append(("heartbeat",))

            def on_connected(self, frame):
                events.append(("connected",))

        transport.set_listener("plain", PlainListener())
        transport.feed(connected_frame())
        transport.feed(message_frame(MSG_ONE, b"plain"))
        transport.feed(b"\n")

        assert wait_until(lambda: ("heartbeat",) in events)
        assert ("connected",) in events
        assert ("message", MSG_ONE, b"plain") in events

    def test_session_ignores_frames_for_other_subscriptions(self, transport, session):
        transport, session, consumed = session
        connect_generation(transport, session, 1)
        transport.feed(message_frame(MSG_ONE, b"other-sub", subscription="SUB-OTHER"))
        time.sleep(0.2)
        assert consumed == []
        assert session.all_messages() == []

    def test_parse_frame_directly_as_before(self):
        raw = message_frame(MSG_ONE, b"x\x00y")[:-1]  # callers may strip the NUL terminator
        frame = parse_frame(raw)
        assert frame.cmd == "MESSAGE"
        assert frame.headers["message-id"] == MSG_ONE
        assert frame.body == b"x\x00y"
