"""Generation-aware hand-off and acknowledgement of MESSAGE frames.

A subscription is commonly re-established with the same identifier after a
dropped connection, so a broker redelivery can arrive carrying the same
message-id on a brand new connection. Tracking acknowledgements by message-id
alone is unsafe: a RECEIPT requested on the old connection can arrive late and
a naive client would settle the new message with it.

:class:`ReliableSession` coordinates the existing transport callbacks
(``on_message``, ``on_receipt``, ``on_heartbeat``, ``on_disconnected`` and
``on_heartbeat_timeout``) and keeps every record qualified by the actual
connection generation, even when two attempts reuse the same subscription id.
A message is handed to the consumer only once its frame has been completely
received, and an ACK is only treated as settled when the RECEIPT for that ACK
is claimed by the same generation that sent it.

:class:`LocalTransport` is an in-memory transport double which replays raw
receive chunks through the real frame parser and listener machinery, so the
whole flow can be re-run without an external broker.
"""

import queue
import threading
from time import monotonic

import stomp.exception as exception
import stomp.listener
import stomp.transport
from stomp.constants import CMD_ACK, HDR_MESSAGE_ID, HDR_RECEIPT, HDR_SUBSCRIPTION
from stomp.utils import Frame, get_uuid

# Header names brokers conventionally set when a frame is a redelivery.
DEFAULT_REDELIVERY_HEADERS = ("redelivered",)
TRUE_VALUES = ("true", "1", "yes")


class ReceivedMessage(object):
    """A MESSAGE frame completely received on a specific connection generation.

    :param str message_id: the broker message-id (or the 1.2 ack header)
    :param str subscription_id: the subscription the frame arrived on
    :param int generation: the connection generation which received the frame
    :param Frame frame: the parsed STOMP frame
    :param list(bytes) raw_chunks: the raw receive chunks that made up the frame
    """

    def __init__(self, message_id, subscription_id, generation, frame, raw_chunks):
        self.message_id = message_id
        self.subscription_id = subscription_id
        self.generation = generation
        self.frame = frame
        self.headers = dict(frame.headers)
        self.body = frame.body
        self.raw_chunks = list(raw_chunks)
        self.delivered = False
        self.duplicate = False
        self.redelivered = False
        self.redelivery_evidence = None
        self.consumer_suppressed = False
        self.ack_sent = False
        self.ack_receipt_id = None
        self.ack_received = False
        self.ack_interrupted = False

    @property
    def settled(self):
        return self.ack_received

    def __repr__(self):
        return "ReceivedMessage(generation=%r, message_id=%r, subscription_id=%r)" % (
            self.generation, self.message_id, self.subscription_id)


class ReliableSession(stomp.listener.ConnectionListener):
    """Connection listener which hands messages off safely across reconnects.

    :param BaseTransport transport: the transport (or transport double) to observe
    :param str subscription_id: the subscription id this session is responsible for
    :param callable consumer: called with a :class:`ReceivedMessage` when a complete
        frame is ready to be processed
    :param callable send_ack: optional ``f(message_id, subscription_id, receipt_id)``
        used to transmit the ACK. Defaults to a STOMP 1.1 style ACK frame.
    :param bool auto_deliver: hand complete messages to the consumer as soon as the
        generation which received them is active
    :param tuple redelivery_headers: incoming headers which evidence a broker
        redelivery when set to a truthy value
    :param bool auto_ack_redeliveries: deduplicate proven redeliveries (do not invoke
        the consumer again) but still ACK them on the current generation
    """

    def __init__(self, transport, subscription_id, consumer, send_ack=None,
                 auto_deliver=True, redelivery_headers=DEFAULT_REDELIVERY_HEADERS,
                 auto_ack_redeliveries=True):
        self.transport = transport
        self.subscription_id = subscription_id
        self.consumer = consumer
        self.auto_deliver = auto_deliver
        self.auto_ack_redeliveries = auto_ack_redeliveries
        self.redelivery_headers = tuple(redelivery_headers)
        self._send_ack = send_ack or self._default_send_ack

        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)

        self.generation = 0
        self.active = False
        self.heartbeats = 0
        self.last_heartbeat_at = None
        self.events = []
        self.failure_reasons = []
        self.consumer_errors = []

        self._messages = {}
        self._history_by_id = {}
        self._latest_generation_by_id = {}
        self._suppressed_duplicates = []
        self.redeliveries = []
        self._awaiting_delivery = []
        self._settled = []
        self._settled_keys = set()
        self._in_flight = {}
        self._stale_receipts = {}
        self.late_receipts = []

        transport.set_listener("reliable-session", self)

    def _default_send_ack(self, message_id, subscription_id, receipt_id):
        frame = Frame(CMD_ACK, {
            HDR_MESSAGE_ID: message_id,
            HDR_SUBSCRIPTION: subscription_id,
            HDR_RECEIPT: receipt_id,
        })
        self.transport.transmit(frame)

    def _record(self, event, *details):
        self.events.append((event, self.generation, monotonic()) + details)

    def event_names(self):
        return [event[0] for event in self.events]

    #
    # Connection generation management
    #

    def begin_generation(self, frame=None):
        """Mark a new connection generation as established (e.g. on CONNECTED)."""
        with self._lock:
            self.generation += 1
            self.active = True
            self._record("generation-began", None if frame is None else dict(frame.headers))
            return self.generation

    def fail_generation(self, reason):
        """Mark the current generation dead. In-flight acks become unclaimable."""
        with self._lock:
            if not self.active:
                return
            self.active = False
            self.failure_reasons.append(reason)
            self._record("generation-failed", reason)
            for receipt_id, message in list(self._in_flight.items()):
                message.ack_interrupted = True
                self._stale_receipts[receipt_id] = message
            self._in_flight.clear()

    @property
    def in_flight_receipts(self):
        with self._lock:
            return dict(self._in_flight)

    #
    # Transport callbacks
    #

    def on_connecting(self, host_and_port):
        with self._lock:
            self._record("connecting", host_and_port)

    def on_connected(self, frame):
        self.begin_generation(frame)

    def on_disconnected(self):
        self.fail_generation("disconnected")

    def on_heartbeat_timeout(self):
        self.fail_generation("heartbeat-timeout")

    def on_heartbeat(self):
        with self._lock:
            self.heartbeats += 1
            self.last_heartbeat_at = monotonic()
            self._record("heartbeat")

    def _redelivery_evidence(self, frame):
        evidence = {}
        for header in self.redelivery_headers:
            value = frame.headers.get(header)
            if value is not None and value.strip().lower() in TRUE_VALUES:
                evidence[header] = value
        return evidence or None

    def on_message(self, frame):
        message_id = frame.headers.get("message-id") or frame.headers.get("ack")
        subscription_id = frame.headers.get("subscription")
        if subscription_id is not None and subscription_id != self.subscription_id:
            return
        with self._lock:
            generation = self.generation
            key = (generation, message_id)
            raw_chunks = getattr(frame, "receive_chunks", None) or self.transport.last_receive_chunks()
            if key in self._messages:
                duplicate = self._messages[key]
                duplicate.duplicate = True
                self._suppressed_duplicates.append((key, list(raw_chunks)))
                self._record("message-suppressed-duplicate", message_id)
                return

            prior_generation = self._latest_generation_by_id.get(message_id)
            cross_generation = prior_generation is not None and prior_generation != generation
            evidence = self._redelivery_evidence(frame) if cross_generation else None

            message = ReceivedMessage(message_id, subscription_id, generation, frame, raw_chunks)
            message.redelivered = cross_generation
            message.redelivery_evidence = evidence
            self._messages[key] = message
            self._history_by_id.setdefault(message_id, []).append(message)
            self._latest_generation_by_id[message_id] = generation

            auto_ack = False
            if cross_generation:
                self.redeliveries.append(message)
                if evidence is not None:
                    message.consumer_suppressed = True
                    self._record("message-redelivery-proven", message_id, prior_generation)
                    auto_ack = self.auto_ack_redeliveries
                else:
                    self._record("message-redelivery-unproven", message_id, prior_generation)
            else:
                self._record("message-received", message_id)

            if not auto_ack:
                self._awaiting_delivery.append(message)

        if auto_ack:
            # Proven broker redelivery: business content was already consumed, but
            # the broker still needs an ACK on *this* generation.
            self.ack(message)
        elif self.auto_deliver:
            self.deliver_pending()

    def on_receipt(self, frame):
        receipt_id = frame.headers["receipt-id"]
        with self._lock:
            message = self._in_flight.pop(receipt_id, None)
            if message is None:
                stale = self._stale_receipts.pop(receipt_id, None)
                origin_generation = stale.generation if stale is not None else None
                self.late_receipts.append((receipt_id, origin_generation))
                self._record("receipt-rejected-late", receipt_id, origin_generation)
                return

            message.ack_received = True
            message.ack_interrupted = False
            self._settled.append(message)
            self._settled_keys.add((message.generation, message.message_id))
            self._record("receipt-claimed", receipt_id, message.message_id)
            self._condition.notify_all()

    #
    # Consumer hand-off and acknowledgement
    #

    def deliver_pending(self):
        """Hand every complete, not-yet-delivered message of the active generation
        to the consumer. Frames belonging to dead generations are never delivered.

        :rtype: list(ReceivedMessage)
        """
        with self._lock:
            ready = [message for message in self._awaiting_delivery
                     if message.generation == self.generation and self.active]
            self._awaiting_delivery = [message for message in self._awaiting_delivery
                                       if message not in ready]
        for message in ready:
            message.delivered = True
            try:
                self.consumer(message)
            except Exception as exc:
                self.consumer_errors.append(exc)
        return ready

    def ack(self, message, receipt_id=None):
        """Acknowledge a message on its own generation and track the RECEIPT.

        :raises stomp.exception.NotConnectedException: the message's generation is
            no longer active, so acknowledging it now could corrupt a newer generation
        """
        with self._lock:
            if message.generation != self.generation or not self.active:
                raise exception.NotConnectedException(
                    "generation %s is not active (current generation %s)"
                    % (message.generation, self.generation))
            if message.ack_received:
                return message.ack_receipt_id
            receipt_id = receipt_id or "receipt-g%s-%s" % (self.generation, get_uuid())
            message.ack_sent = True
            message.ack_receipt_id = receipt_id
            self._in_flight[receipt_id] = message
            self._record("ack-sent", message.message_id, receipt_id)

        self._send_ack(message.message_id, self.subscription_id, receipt_id)
        return receipt_id

    def wait_until_settled(self, message, timeout=5.0):
        """Block until the message's ACK receipt has been claimed by its generation."""
        deadline = monotonic() + timeout
        with self._condition:
            while not message.ack_received:
                remaining = deadline - monotonic()
                if remaining <= 0 or not self._condition.wait(remaining):
                    if not message.ack_received:
                        raise exception.ConnectionClosedException(
                            "receipt %r was not claimed in time" % message.ack_receipt_id)
        return message

    #
    # Introspection used by the replay checks
    #

    def get_message(self, message_id, generation=None):
        with self._lock:
            generation = self.generation if generation is None else generation
            return self._messages.get((generation, message_id))

    def history(self, message_id):
        with self._lock:
            return list(self._history_by_id.get(message_id, ()))

    def all_messages(self):
        with self._lock:
            return list(self._messages.values())

    def settled_messages(self):
        with self._lock:
            return list(self._settled)

    def is_settled(self, message_id, generation=None):
        with self._lock:
            generation = self.generation if generation is None else generation
            return (generation, message_id) in self._settled_keys

    def pending_delivery(self):
        with self._lock:
            return list(self._awaiting_delivery)

    def suppressed_duplicates(self):
        with self._lock:
            return list(self._suppressed_duplicates)

    def in_flight_messages(self):
        with self._lock:
            return list(self._in_flight.values())


class LocalTransport(stomp.transport.BaseTransport):
    """In-memory transport double for re-runnable session replays.

    Raw byte chunks are fed with :meth:`feed` exactly as a socket ``recv`` would
    return them, then processed by the real ``BaseTransport`` frame parser and
    listener notification machinery on a background reader thread. Frames passed
    to :meth:`send` are captured verbatim. No network connection is opened.
    """

    def __init__(self, *args, **kwargs):
        stomp.transport.BaseTransport.__init__(self, *args, **kwargs)
        self._chunks = queue.Queue()
        self._receive_log = []
        self._frame_start_index = 0
        self.sent = []
        self.blocking = True
        self.current_host_and_port = ("local-replay", 0)

    def start_io(self):
        """Start the real io loop against the in-memory chunk queue."""
        self.start()

    def feed(self, chunk):
        """Enqueue a raw receive chunk."""
        self._chunks.put(bytes(chunk))

    def feed_many(self, chunks):
        for chunk in chunks:
            self.feed(chunk)

    def last_receive_chunks(self):
        return list(self._receive_log)

    #
    # BaseTransport overrides
    #

    def attempt_connection(self):
        self.current_host_and_port = ("local-replay", 0)

    def set_connected(self, connected):
        stomp.transport.BaseTransport.set_connected(self, connected)
        if connected:
            # The reader thread survives simulated reconnects, so re-arm the
            # disconnect notification for the next connection generation.
            self.notified_on_disconnect = False

    def receive(self):
        chunk = self._chunks.get()
        self._receive_log.append(chunk)
        return chunk

    def process_frame(self, frame, frame_str):
        if frame is not None and frame.cmd != "heartbeat":
            frame.receive_chunks = list(self._receive_log[self._frame_start_index:])
        self._frame_start_index = len(self._receive_log)
        stomp.transport.BaseTransport.process_frame(self, frame, frame_str)

    def send(self, encoded_frame):
        self.sent.append(bytes(encoded_frame))

    def cleanup(self):
        pass

    def disconnect_socket(self):
        # The replay double keeps its single reader thread alive across simulated
        # reconnects; only the protocol-level connected state is dropped.
        self.set_connected(False)
        if not self.notified_on_disconnect:
            self.notify("disconnected")

    def simulate_heartbeat_timeout(self):
        """Drive the same listener callbacks a real heartbeat timeout would."""
        self.set_connected(False)
        for listener in list(self.listeners.values()):
            listener.on_heartbeat_timeout()
        if not self.notified_on_disconnect:
            self.notify("disconnected")

    def sent_frames(self):
        """Parse the captured outbound bytes back into Frame objects."""
        return [stomp.utils.parse_frame(frame) for frame in self.sent if frame != b"\n"]

    def stop_io(self):
        """Stop the reader loop and release its blocking receive."""
        if self.io_thread is None:
            return
        self.running = False
        # An intentional shutdown must not look like another lost generation.
        self.notified_on_disconnect = True
        self.feed(b"")
        condition = self._BaseTransport__io_thread_exit_condition
        with condition:
            while not self._BaseTransport__io_thread_exited:
                condition.wait(5.0)
