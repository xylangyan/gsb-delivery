"""
Local FIX order journal with multi-generation session support.

This module implements a small, embeddable order journal ("订单账") on top of
:py:class:`~pyfixmsg.FixMessage`. It is designed for the situation where a
formal FIX session is closed at the end of the day and reopened with sequence
numbers restarting from a smaller number: each such incarnation is a separate
*generation* (a "卷") identified by its sender, target and confirmed opening
sequence number.

Key properties:

* Every physical arrival is kept as an immutable :py:class:`Receipt` that
  records the session generation it belongs to. Reopening the session (a
  late sign-on) or appending a duplicate never rewrites existing receipts.
* Approved retransmissions (``PossDupFlag(43)=Y`` referencing the original
  message via ``OrigSendingTime(122)`` and the original order event) are
  stored as additional physical arrivals but the business event is applied
  only once. Genuinely different events are never eliminated just because
  they carry the same sequence number: after a generation change the same
  sequence number is usable again for its own orders.
* Order events (new order, partial fill, full fill, cancel ack) are chained
  by the order's original reference (``ClOrdID(11)`` / ``OrigClOrdID(41)``)
  within their own session generation, so a late fill from an old generation
  is still recorded against that generation's real order chain.
* ``SequenceReset-GapFill`` only attests the half-open range
  ``[MsgSeqNum(34), NewSeqNo(36))``. Verified gaps and merely missing
  sequence numbers are reported separately. A late message landing inside a
  confirmed gap-fill range is flagged as an evidence conflict for that
  version; conflicting terminal states keep their own evidence and the
  business status is reported as ``PENDING``.
* All lookups are indexed per session generation, so querying one
  generation never scans unrelated generations for a late fill.
"""

from collections import OrderedDict, namedtuple

__all__ = [
    'SessionKey', 'Receipt', 'OrderEvent', 'OrderState', 'GapReport',
    'ConflictRecord', 'OrderJournal',
    'STATUS_NEW', 'STATUS_PARTIALLY_FILLED', 'STATUS_FILLED',
    'STATUS_CANCELED', 'STATUS_PENDING', 'TERMINAL_STATUSES',
    'CONFLICT_GAP_FILL_OVERLAP', 'CONFLICT_TERMINAL_STATE',
]

# FIX tags used by the journal
TAG_CL_ORD_ID = 11
TAG_CUM_QTY = 14
TAG_EXEC_ID = 17
TAG_LAST_QTY = 32
TAG_LAST_PX = 31
TAG_MSG_SEQ_NUM = 34
TAG_MSG_TYPE = 35
TAG_NEW_SEQ_NO = 36
TAG_ORIG_CL_ORD_ID = 41
TAG_POSS_DUP_FLAG = 43
TAG_SENDING_TIME = 52
TAG_ORIG_SENDING_TIME = 122
TAG_GAP_FILL_FLAG = 123
TAG_EXEC_TYPE = 150

MSG_TYPE_EXECUTION_REPORT = '8'
MSG_TYPE_NEW_ORDER_SINGLE = 'D'
MSG_TYPE_SEQUENCE_RESET = '4'

STATUS_NEW = 'NEW'
STATUS_PARTIALLY_FILLED = 'PARTIALLY_FILLED'
STATUS_FILLED = 'FILLED'
STATUS_CANCELED = 'CANCELED'
STATUS_PENDING = 'PENDING'

TERMINAL_STATUSES = frozenset((STATUS_FILLED, STATUS_CANCELED))

_EXEC_TYPE_TO_STATUS = {
    '0': STATUS_NEW,
    '1': STATUS_PARTIALLY_FILLED,
    '2': STATUS_FILLED,
    '4': STATUS_CANCELED,
}

CONFLICT_GAP_FILL_OVERLAP = 'gap-fill-overlap'
CONFLICT_TERMINAL_STATE = 'terminal-state'


class SessionKey(namedtuple('SessionKey', ('sender', 'target', 'begin_string',
                                           'start_seqnum', 'generation'))):
    """
    Identity of one session generation ("卷").

    :param sender: ``SenderCompID(49)`` of the session.
    :param target: ``TargetCompID(56)`` of the session.
    :param begin_string: ``BeginString(8)`` of the session.
    :param start_seqnum: the confirmed opening sequence number of this
        generation.
    :param generation: 1-based ordinal of the generation for the same
        (sender, target, begin_string) triple.
    """

    __slots__ = ()


class Receipt(object):
    """
    One physical arrival of a message in the journal.

    Receipts are immutable once issued: a late sign-on of a new generation
    or a duplicate append never changes the origin session of an existing
    receipt.
    """

    __slots__ = ('receipt_id', 'session', 'seqnum', 'msg', 'msg_type',
                 'poss_dup', 'sending_time', 'orig_sending_time',
                 'business_key', 'applied', 'duplicate_of',
                 'evidence_conflict')

    def __init__(self, receipt_id, session, msg, business_key):
        self.receipt_id = receipt_id
        self.session = session
        self.msg = msg
        self.seqnum = int(msg[TAG_MSG_SEQ_NUM])
        self.msg_type = str(msg[TAG_MSG_TYPE])
        self.poss_dup = str(msg.get(TAG_POSS_DUP_FLAG, 'N')) == 'Y'
        self.sending_time = msg.get(TAG_SENDING_TIME)
        self.orig_sending_time = msg.get(TAG_ORIG_SENDING_TIME)
        self.business_key = business_key
        # whether this arrival drove business state (False for approved
        # retransmissions of an already applied event)
        self.applied = True
        # receipt_id of the original arrival when this is a retransmission
        self.duplicate_of = None
        # True when this version's evidence conflicts with a confirmed
        # gap-fill range
        self.evidence_conflict = False

    def __repr__(self):
        return ('Receipt(receipt_id={0!r}, session={1!r}, seqnum={2!r}, '
                'msg_type={3!r}, applied={4!r})'.format(
                    self.receipt_id, self.session, self.seqnum,
                    self.msg_type, self.applied))


class OrderEvent(namedtuple('OrderEvent', ('receipt_id', 'msg_type',
                                           'exec_type', 'status',
                                           'cl_ord_id', 'orig_cl_ord_id',
                                           'exec_id', 'cum_qty', 'last_qty',
                                           'last_px', 'sending_time',
                                           'poss_dup'))):
    """
    One actual business event applied to an order chain.

    ``receipt_id`` is the evidence: the physical arrival this event was
    applied from.
    """

    __slots__ = ()


class OrderState(object):
    """
    State of one order chain within one session generation.

    Events are chained by the order's original reference: any event whose
    ``OrigClOrdID(41)`` points into the chain is attached to the same
    state. When two conflicting terminal states are both evidenced, the
    business status is reported as ``PENDING`` while each terminal event
    keeps its own evidence.
    """

    def __init__(self, session, root_cl_ord_id):
        self.session = session
        self.root_cl_ord_id = root_cl_ord_id
        self.cl_ord_ids = []
        self.events = []
        self.terminal_events = []
        self.pending = False

    @property
    def status(self):
        """Business status of the order, ``PENDING`` while conflicting
        terminal evidence exists."""
        if self.pending:
            return STATUS_PENDING
        if not self.events:
            return None
        return self.events[-1].status

    @property
    def evidence(self):
        """Receipt ids backing each applied event, in order."""
        return [event.receipt_id for event in self.events]

    def _append(self, event):
        if event.cl_ord_id not in self.cl_ord_ids:
            self.cl_ord_ids.append(event.cl_ord_id)
        self.events.append(event)
        if event.status in TERMINAL_STATUSES:
            self.terminal_events.append(event)
            distinct = set(item.status for item in self.terminal_events)
            if len(distinct) > 1:
                self.pending = True

    def __repr__(self):
        return ('OrderState(session={0!r}, root_cl_ord_id={1!r}, '
                'status={2!r})'.format(self.session, self.root_cl_ord_id,
                                       self.status))


class GapReport(namedtuple('GapReport', ('confirmed', 'unconfirmed'))):
    """
    Gaps of one session generation, delivered separately:

    * ``confirmed``: half-open ``(begin, end)`` ranges attested by actual
      ``SequenceReset-GapFill`` messages.
    * ``unconfirmed``: half-open ``(begin, end)`` ranges of sequence
      numbers that simply have no message and no gap-fill attestation.
    """

    __slots__ = ()


class ConflictRecord(namedtuple('ConflictRecord', ('kind', 'session',
                                                   'receipt_ids', 'detail'))):
    """
    A recorded conflict.

    ``kind`` is ``gap-fill-overlap`` when a late message lands inside a
    confirmed gap-fill range (that version's evidence conflicts), or
    ``terminal-state`` when an order chain carries conflicting terminal
    states (business status left pending).
    """

    __slots__ = ()


class _SessionLedger(object):
    """Per-generation storage. All access goes through the owning
    :py:class:`OrderJournal` keyed by :py:class:`SessionKey`, so one
    generation is never scanned to serve another."""

    def __init__(self, key):
        self.key = key
        self.receipts = []
        self.seqnums = {}
        self.business = {}
        self.orders = OrderedDict()
        self.chain_index = {}
        self.gap_ranges = []
        self.conflicts = []


class OrderJournal(object):
    """
    The local order journal.

    Usage::

        journal = OrderJournal()
        day_one = journal.open_session(sender='FIRM', target='EXCH',
                                       start_seqnum=1)
        journal.append(day_one, msg)
        # ... end of day, formal session reopens from a smaller number ...
        day_two = journal.open_session(sender='FIRM', target='EXCH',
                                       start_seqnum=1)
        journal.append(day_two, other_msg)
        journal.orders(day_one)   # old generation stays readable
    """

    def __init__(self):
        self._ledgers = OrderedDict()
        self._by_comp = {}
        self._receipt_counter = 0

    # ---------------------------------------------------------- sessions

    def open_session(self, sender, target, begin_string='FIX.4.2',
                     start_seqnum=1):
        """
        Open a new session generation. Reopening the same comp ids (a late
        sign-on after the day ended) creates a new generation; existing
        generations and their issued receipts are left untouched.

        :return: the :py:class:`SessionKey` of the new generation.
        """
        comp = (sender, target, begin_string)
        generations = self._by_comp.setdefault(comp, [])
        key = SessionKey(sender=sender, target=target,
                         begin_string=begin_string,
                         start_seqnum=int(start_seqnum),
                         generation=len(generations) + 1)
        generations.append(key)
        self._ledgers[key] = _SessionLedger(key)
        return key

    def session(self, sender, target, begin_string='FIX.4.2',
                generation=None):
        """
        Look up a session generation by comp ids. Without ``generation``
        the latest one is returned. Returns ``None`` if unknown.
        """
        generations = self._by_comp.get((sender, target, begin_string), [])
        if not generations:
            return None
        if generation is None:
            return generations[-1]
        for key in generations:
            if key.generation == generation:
                return key
        return None

    @property
    def sessions(self):
        """All known session generations, in the order they were opened."""
        return list(self._ledgers)

    # ------------------------------------------------------------ append

    def append(self, session_key, msg):
        """
        Archive one physical arrival into the given session generation.

        Approved retransmissions are kept as additional receipts but the
        business event is applied only once; a genuinely different event is
        never eliminated for carrying the same sequence number.

        :return: the issued :py:class:`Receipt`.
        """
        ledger = self._ledgers[session_key]
        self._receipt_counter += 1
        business_key = self._business_key(msg)
        receipt = Receipt(self._receipt_counter, session_key, msg,
                          business_key)

        if business_key is not None and business_key in ledger.business:
            original = ledger.business[business_key]
            receipt.applied = False
            receipt.duplicate_of = original.receipt_id
        elif business_key is not None:
            ledger.business[business_key] = receipt

        if self._in_confirmed_gap(ledger, receipt.seqnum):
            receipt.evidence_conflict = True
            ledger.conflicts.append(ConflictRecord(
                kind=CONFLICT_GAP_FILL_OVERLAP, session=session_key,
                receipt_ids=(receipt.receipt_id,),
                detail='seqnum {0} lands in a confirmed gap-fill '
                       'range'.format(receipt.seqnum)))

        ledger.receipts.append(receipt)
        ledger.seqnums.setdefault(receipt.seqnum, []).append(receipt)

        if receipt.msg_type == MSG_TYPE_SEQUENCE_RESET:
            self._apply_sequence_reset(ledger, receipt)
        elif receipt.applied and receipt.msg_type == MSG_TYPE_NEW_ORDER_SINGLE:
            self._apply_new_order(ledger, receipt)
        elif receipt.applied and receipt.msg_type == MSG_TYPE_EXECUTION_REPORT:
            self._apply_execution(ledger, receipt)
        return receipt

    # ------------------------------------------------------------ lookup

    def receipts(self, session_key):
        """All physical arrivals of one generation, in arrival order."""
        return list(self._ledgers[session_key].receipts)

    def orders(self, session_key):
        """Mapping of root ``ClOrdID`` to :py:class:`OrderState` for one
        generation."""
        return OrderedDict(self._ledgers[session_key].orders)

    def order(self, session_key, cl_ord_id):
        """The :py:class:`OrderState` for one order reference within one
        generation, or ``None``. Indexed per generation: unrelated
        generations are never scanned."""
        ledger = self._ledgers[session_key]
        root = ledger.chain_index.get(str(cl_ord_id))
        if root is None:
            return None
        return ledger.orders[root]

    def gaps(self, session_key):
        """
        The :py:class:`GapReport` of one generation: truly verified gaps
        (attested by gap fills) delivered separately from sequence numbers
        that merely have no message.
        """
        ledger = self._ledgers[session_key]
        confirmed = sorted(set((begin, end)
                               for begin, end, _ in ledger.gap_ranges))
        received = set(ledger.seqnums)
        if not received:
            return GapReport(confirmed=confirmed, unconfirmed=[])
        unconfirmed = []
        run_start = None
        for seqnum in range(ledger.key.start_seqnum, max(received) + 1):
            missing = (seqnum not in received
                       and not self._covered(confirmed, seqnum))
            if missing and run_start is None:
                run_start = seqnum
            elif not missing and run_start is not None:
                unconfirmed.append((run_start, seqnum))
                run_start = None
        if run_start is not None:
            unconfirmed.append((run_start, max(received) + 1))
        return GapReport(confirmed=confirmed, unconfirmed=unconfirmed)

    def conflicts(self, session_key):
        """All :py:class:`ConflictRecord` entries of one generation."""
        return list(self._ledgers[session_key].conflicts)

    # ---------------------------------------------------------- internal

    @staticmethod
    def _business_key(msg):
        """
        Business identity of a message, used to approve retransmissions.
        A retransmission references the original message and the original
        order event, so it carries the same identity; a genuinely
        different event never shares it, even at the same sequence number.
        """
        msg_type = str(msg[TAG_MSG_TYPE])
        if msg_type == MSG_TYPE_EXECUTION_REPORT:
            return (msg_type, str(msg[TAG_EXEC_ID]))
        if msg_type == MSG_TYPE_NEW_ORDER_SINGLE:
            return (msg_type, str(msg[TAG_CL_ORD_ID]))
        if msg_type == MSG_TYPE_SEQUENCE_RESET:
            return (msg_type, int(msg[TAG_MSG_SEQ_NUM]),
                    int(msg[TAG_NEW_SEQ_NO]))
        return None

    @staticmethod
    def _covered(confirmed, seqnum):
        return any(begin <= seqnum < end for begin, end in confirmed)

    def _in_confirmed_gap(self, ledger, seqnum):
        return any(begin <= seqnum < end
                   for begin, end, _ in ledger.gap_ranges)

    def _apply_sequence_reset(self, ledger, receipt):
        if str(receipt.msg.get(TAG_GAP_FILL_FLAG, 'N')) != 'Y':
            return
        begin = receipt.seqnum
        end = int(receipt.msg[TAG_NEW_SEQ_NO])
        ledger.gap_ranges.append((begin, end, receipt.receipt_id))
        # a gap fill only attests [begin, end); any message already
        # archived inside that range now carries conflicting evidence
        for seqnum in range(begin, end):
            for other in ledger.seqnums.get(seqnum, []):
                if other is receipt or other.evidence_conflict:
                    continue
                other.evidence_conflict = True
                ledger.conflicts.append(ConflictRecord(
                    kind=CONFLICT_GAP_FILL_OVERLAP, session=ledger.key,
                    receipt_ids=(other.receipt_id, receipt.receipt_id),
                    detail='seqnum {0} contradicted by gap fill '
                           '[{1}, {2})'.format(seqnum, begin, end)))

    def _order_state(self, ledger, cl_ord_id, orig_cl_ord_id):
        if orig_cl_ord_id is not None:
            root = ledger.chain_index.get(str(orig_cl_ord_id),
                                          str(orig_cl_ord_id))
        else:
            root = ledger.chain_index.get(str(cl_ord_id), str(cl_ord_id))
        state = ledger.orders.get(root)
        if state is None:
            state = OrderState(ledger.key, root)
            ledger.orders[root] = state
        ledger.chain_index[str(cl_ord_id)] = root
        return state

    def _apply_new_order(self, ledger, receipt):
        msg = receipt.msg
        cl_ord_id = str(msg[TAG_CL_ORD_ID])
        orig = msg.get(TAG_ORIG_CL_ORD_ID)
        state = self._order_state(ledger, cl_ord_id,
                                  str(orig) if orig is not None else None)
        state._append(OrderEvent(
            receipt_id=receipt.receipt_id,
            msg_type=receipt.msg_type, exec_type=None, status=STATUS_NEW,
            cl_ord_id=cl_ord_id,
            orig_cl_ord_id=str(orig) if orig is not None else None,
            exec_id=None, cum_qty=None, last_qty=None, last_px=None,
            sending_time=receipt.sending_time, poss_dup=receipt.poss_dup))

    def _apply_execution(self, ledger, receipt):
        msg = receipt.msg
        cl_ord_id = str(msg.get(TAG_CL_ORD_ID, ''))
        orig = msg.get(TAG_ORIG_CL_ORD_ID)
        state = self._order_state(ledger, cl_ord_id,
                                  str(orig) if orig is not None else None)
        exec_type = str(msg.get(TAG_EXEC_TYPE, ''))
        status = _EXEC_TYPE_TO_STATUS.get(exec_type)
        event = OrderEvent(
            receipt_id=receipt.receipt_id,
            msg_type=receipt.msg_type, exec_type=exec_type, status=status,
            cl_ord_id=cl_ord_id,
            orig_cl_ord_id=str(orig) if orig is not None else None,
            exec_id=str(msg.get(TAG_EXEC_ID, '')),
            cum_qty=msg.get(TAG_CUM_QTY), last_qty=msg.get(TAG_LAST_QTY),
            last_px=msg.get(TAG_LAST_PX),
            sending_time=receipt.sending_time, poss_dup=receipt.poss_dup)
        was_pending = state.pending
        state._append(event)
        if state.pending and not was_pending:
            ledger.conflicts.append(ConflictRecord(
                kind=CONFLICT_TERMINAL_STATE, session=ledger.key,
                receipt_ids=tuple(item.receipt_id
                                  for item in state.terminal_events),
                detail='conflicting terminal states for order '
                       '{0}'.format(state.root_cl_ord_id)))
