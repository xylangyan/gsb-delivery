import threading
import weakref
import time
import socket
import os
import collections
import heapq
from .syncobj import SyncObjConsumer, replicated


class ReplCounter(SyncObjConsumer):
    def __init__(self):
        """
        Simple distributed counter. You can set, add, sub and inc counter value.
        """
        super(ReplCounter, self).__init__()
        self.__counter = int()

    @replicated
    def set(self, newValue):
        """
        Set new value to a counter.

        :param newValue: new value
        :return: new counter value
        """
        self.__counter = newValue
        return self.__counter

    @replicated
    def add(self, value):
        """
        Adds value to a counter.

        :param value: value to add
        :return: new counter value
        """
        self.__counter += value
        return self.__counter

    @replicated
    def sub(self, value):
        """
        Subtracts a value from counter.

        :param value: value to subtract
        :return: new counter value
        """
        self.__counter -= value
        return self.__counter

    @replicated
    def inc(self):
        """
        Increments counter value by one.

        :return: new counter value
        """
        self.__counter += 1
        return self.__counter

    def get(self):
        """
        :return: current counter value
        """
        return self.__counter


class ReplList(SyncObjConsumer):
    def __init__(self):
        """
        Distributed list - it has an interface similar to a regular list.
        """
        super(ReplList, self).__init__()
        self.__data = []

    @replicated
    def reset(self, newData):
        """Replace list with a new one"""
        assert isinstance(newData, list)
        self.__data = newData

    @replicated
    def set(self, position, newValue):
        """Update value at given position."""
        self.__data[position] = newValue

    @replicated
    def append(self, item):
        """Append item to end"""
        self.__data.append(item)

    @replicated
    def extend(self, other):
        """Extend list by appending elements from the iterable"""
        self.__data.extend(other)

    @replicated
    def insert(self, position, element):
        """Insert object before position"""
        self.__data.insert(position, element)

    @replicated
    def remove(self, element):
        """
        Remove first occurrence of element.
        Raises ValueError if the value is not present.
        """
        self.__data.remove(element)

    @replicated
    def pop(self, position=None):
        """
        Remove and return item at position (default last).
        Raises IndexError if list is empty or index is out of range.
        """
        return self.__data.pop(position)

    @replicated
    def sort(self, reverse=False):
        """Stable sort *IN PLACE*"""
        self.__data.sort(reverse=reverse)

    def index(self, element):
        """
        Return first position of element.
        Raises ValueError if the value is not present.
        """
        return self.__data.index(element)

    def count(self, element):
        """ Return number of occurrences of element """
        return self.__data.count(element)

    def get(self, position):
        """ Return value at given position"""
        return self.__data[position]

    def __getitem__(self, position):
        """ Return value at given position"""
        return self.__data[position]

    @replicated(ver=1)
    def __setitem__(self, position, element):
        """Update value at given position."""
        self.__data[position] = element

    def __len__(self):
        """Return the number of items of a sequence or collection."""
        return len(self.__data)

    def rawData(self):
        """Return internal list - use it carefully"""
        return self.__data


class ReplDict(SyncObjConsumer):
    def __init__(self):
        """
        Distributed dict - it has an interface similar to a regular dict.
        """
        super(ReplDict, self).__init__()
        self.__data = {}

    @replicated
    def reset(self, newData):
        """Replace dict with a new one"""
        assert isinstance(newData, dict)
        self.__data = newData

    @replicated
    def __setitem__(self, key, value):
        """Set value for specified key"""
        self.__data[key] = value

    @replicated
    def set(self, key, value):
        """Set value for specified key"""
        self.__data[key] = value

    @replicated
    def setdefault(self, key, default):
        """Return value for specified key, set default value if key not exist"""
        return self.__data.setdefault(key, default)

    @replicated
    def update(self, other):
        """Adds all values from the other dict"""
        self.__data.update(other)

    @replicated
    def pop(self, key, default=None):
        """Remove and return value for given key, return default if key not exist"""
        return self.__data.pop(key, default)

    @replicated
    def clear(self):
        """Remove all items from dict"""
        self.__data.clear()

    def __getitem__(self, key):
        """Return value for given key"""
        return self.__data[key]

    def get(self, key, default=None):
        """Return value for given key, return default if key not exist"""
        return self.__data.get(key, default)

    def __len__(self):
        """Return size of dict"""
        return len(self.__data)

    def __contains__(self, key):
        """True if key exists"""
        return key in self.__data

    def keys(self):
        """Return all keys"""
        return self.__data.keys()

    def values(self):
        """Return all values"""
        return self.__data.values()

    def items(self):
        """Return all items"""
        return self.__data.items()

    def rawData(self):
        """Return internal dict - use it carefully"""
        return self.__data


class ReplSet(SyncObjConsumer):
    def __init__(self):
        """
        Distributed set - it has an interface similar to a regular set.
        """
        super(ReplSet, self).__init__()
        self.__data = set()

    @replicated
    def reset(self, newData):
        """Replace set with a new one"""
        assert isinstance(newData, set)
        self.__data = newData

    @replicated
    def add(self, item):
        """Add an element to a set"""
        self.__data.add(item)

    @replicated
    def remove(self, item):
        """
        Remove an element from a set; it must be a member.
        If the element is not a member, raise a KeyError.
        """
        self.__data.remove(item)

    @replicated
    def discard(self, item):
        """
        Remove an element from a set if it is a member.
        If the element is not a member, do nothing.
        """
        self.__data.discard(item)

    @replicated
    def pop(self):
        """
        Remove and return an arbitrary set element.
        Raises KeyError if the set is empty.
        """
        return self.__data.pop()

    @replicated
    def clear(self):
        """ Remove all elements from this set. """
        self.__data.clear()

    @replicated
    def update(self, other):
        """ Update a set with the union of itself and others. """
        self.__data.update(other)

    def rawData(self):
        """Return internal dict - use it carefully"""
        return self.__data

    def __len__(self):
        """Return size of set"""
        return len(self.__data)

    def __contains__(self, item):
        """True if item exists"""
        return item in self.__data


class ReplQueue(SyncObjConsumer):
    def __init__(self, maxsize=0):
        """
        Replicated FIFO queue. Based on collections.deque.
        Has an interface similar to Queue.
        
        :param maxsize: Max queue size.
        :type maxsize: int
        """
        super(ReplQueue, self).__init__()
        self.__maxsize = maxsize
        self.__data = collections.deque()

    def qsize(self):
        """Return size of queue"""
        return len(self.__data)

    def empty(self):
        """True if queue is empty"""
        return len(self.__data) == 0

    def __len__(self):
        """Return size of queue"""
        return len(self.__data)

    def full(self):
        """True if queue is full"""
        return self.__maxsize > 0 and len(self.__data) >= self.__maxsize

    @replicated
    def put(self, item):
        """Put an item into the queue.
        True - if item placed in queue.
        False - if queue is full and item can not be placed."""
        if self.__maxsize and len(self.__data) >= self.__maxsize:
            return False
        self.__data.append(item)
        return True

    @replicated
    def get(self, default=None):
        """Extract item from queue.
        Return default if queue is empty."""
        try:
            return self.__data.popleft()
        except:
            return default


class ReplPriorityQueue(SyncObjConsumer):
    def __init__(self, maxsize=0):
        """
        Replicated priority queue. Based on heapq.
        Has an interface similar to Queue.

        :param maxsize: Max queue size.
        :type maxsize: int
        """
        super(ReplPriorityQueue, self).__init__()
        self.__maxsize = maxsize
        self.__data = []

    def qsize(self):
        """Return size of queue"""
        return len(self.__data)

    def empty(self):
        """True if queue is empty"""
        return len(self.__data) == 0

    def __len__(self):
        """Return size of queue"""
        return len(self.__data)

    def full(self):
        """True if queue is full"""
        return self.__maxsize > 0 and len(self.__data) >= self.__maxsize

    @replicated
    def put(self, item):
        """Put an item into the queue. Items should be comparable, eg. tuples.
        True - if item placed in queue.
        False - if queue is full and item can not be placed."""
        if self.__maxsize and len(self.__data) >= self.__maxsize:
            return False
        heapq.heappush(self.__data, item)
        return True

    @replicated
    def get(self, default=None):
        """Extract the smallest item from queue.
        Return default if queue is empty."""
        if not self.__data:
            return default
        return heapq.heappop(self.__data)


class ReplTwoStagePriorityQueue(SyncObjConsumer):
    """
    Replicated priority queue for urgent dispatches with an optional
    two-stage claim and durable, customer-scoped order receipts.

    Ordering rules
    --------------
    * Smaller ``priority`` is served first (heap order).
    * Items with equal priority are served in the order in which their
      enqueue command was accepted by the replication log (applied order),
      not by wall-clock time.
    * The acceptance sequence belongs to the original item. When an
      outstanding claim voucher is invalidated and the item is returned to
      the queue, the original acceptance sequence is kept, so the item keeps
      its position relative to items accepted later.

    Two-stage claim
    ---------------
    * :meth:`claim` succeeds and returns a valid voucher (``ticket``, e.g.
      ``t1``). The claimed original item still occupies one capacity slot.
    * :meth:`sign` completes the item only when the same still-valid voucher
      is presented; that is the only moment the capacity slot is released,
      and it happens at most once per item.
    * :meth:`invalidate` submits an already-approved duty-officer command:
      an unsigned (still claimed) item is returned to the queue. The old
      voucher is retired; the next :meth:`claim` of the same original item
      issues a new, distinguishable voucher (e.g. ``t2``). A late
      :meth:`sign` carrying a retired voucher is rejected and can never
      affect the newer voucher.

    Customer orders and receipts
    ----------------------------
    Every ``enqueue``/``claim``/``sign``/``invalidate`` call carries a
    ``customerId`` and the customer-local ``orderNo``. The first applied
    request is recorded in recoverable state and produces a receipt with a
    per-customer sequential receipt number (收条号) and a body (回条正文).
    Re-sending the same ``(customerId, orderNo)`` with the same action
    replays the original outcome (including the original voucher). Re-using
    the order number with a different action returns an
    ``ORDER_ACTION_CONFLICT`` result and changes nothing.

    A customer may report the receipt numbers it has durably persisted via
    :meth:`confirmReceipts`. The receipt bodies are reclaimed only for the
    gap-free prefix starting at receipt number 1 (every number up to the
    first missing one). Order deduplication records are kept forever, so a
    reclaimed order can never be executed again: its replay only reports
    ``ALREADY_SETTLED``. Reclaiming a claim receipt body does not sign or
    invalidate the underlying claim voucher.

    All ordering and quota decisions are made inside replicated apply, so
    every replica and every snapshot restore observes the same state.
    """

    ACTION_ENQUEUE = 'enqueue'
    ACTION_CLAIM = 'claim'
    ACTION_SIGN = 'sign'
    ACTION_INVALIDATE = 'invalidate'

    CODE_ACCEPTED = 'ACCEPTED'
    CODE_CLAIMED = 'CLAIMED'
    CODE_SIGNED = 'SIGNED'
    CODE_INVALIDATED = 'INVALIDATED'
    CODE_ALREADY_SETTLED = 'ALREADY_SETTLED'
    CODE_ORDER_CONFLICT = 'ORDER_ACTION_CONFLICT'
    CODE_QUEUE_FULL = 'QUEUE_FULL'
    CODE_QUEUE_EMPTY = 'QUEUE_EMPTY'
    CODE_UNKNOWN_TICKET = 'UNKNOWN_TICKET'
    CODE_STALE_TICKET = 'STALE_TICKET'
    CODE_TICKET_INVALIDATED = 'TICKET_INVALIDATED'
    CODE_TICKET_SIGNED = 'TICKET_SIGNED'
    CODE_TICKET_ALREADY_INVALIDATED = 'TICKET_ALREADY_INVALIDATED'
    CODE_RECEIPTS_CONFIRMED = 'RECEIPTS_CONFIRMED'

    def __init__(self, maxsize=0):
        """
        :param maxsize: Maximum number of active original items (queued plus
            claimed but not signed). ``0`` means unlimited. A rejected
            enqueue never occupies capacity.
        :type maxsize: int
        """
        super(ReplTwoStagePriorityQueue, self).__init__()
        self.__maxsize = int(maxsize)
        self.__acceptSeq = 0
        self.__itemSeq = 0
        self.__ticketSeq = 0
        self.__receiptSeq = {}
        self.__items = {}
        self.__heap = []
        self.__tickets = {}
        self.__requests = {}
        self.__receipts = {}

    # ------------------------------------------------------------------
    # Read-only inspection
    # ------------------------------------------------------------------
    def getMaxsize(self):
        return self.__maxsize

    def qsize(self):
        """Number of items currently waiting in the queue (claimed items
        are not in the heap but still occupy capacity)."""
        return len(self.__heap)

    def queuedCount(self):
        return len(self.__heap)

    def claimedCount(self):
        """Number of items held by outstanding, unsigned claim vouchers."""
        return len(self.__items) - len(self.__heap)

    def occupied(self):
        """Capacity slots currently occupied by active original items
        (queued + claimed)."""
        return len(self.__items)

    def capacityUsed(self):
        return len(self.__items)

    def __len__(self):
        return len(self.__items)

    def empty(self):
        return not self.__heap

    def full(self):
        """True when the active-item capacity is exhausted."""
        return self.__maxsize > 0 and len(self.__items) >= self.__maxsize

    def capacityInfo(self):
        return {
            'maxsize': self.__maxsize,
            'used': len(self.__items),
            'queued': len(self.__heap),
            'claimed': len(self.__items) - len(self.__heap),
            'free': (self.__maxsize - len(self.__items)) if self.__maxsize > 0 else None,
        }

    def peek(self):
        """Return the next item that a claim would serve, without removing
        it. ``None`` when the queue has no waiting item."""
        if not self.__heap:
            return None
        priority, acceptSeq, itemId = self.__heap[0]
        itemRecord = self.__items[itemId]
        return {
            'itemId': itemId,
            'priority': priority,
            'acceptSeq': acceptSeq,
            'item': itemRecord['payload'],
        }

    def queuedOrder(self):
        """Return the deterministic serve order of waiting items as a list
        of ``{'itemId', 'priority', 'acceptSeq', 'item'}`` dicts."""
        result = []
        for priority, acceptSeq, itemId in sorted(self.__heap):
            itemRecord = self.__items[itemId]
            result.append({
                'itemId': itemId,
                'priority': priority,
                'acceptSeq': acceptSeq,
                'item': itemRecord['payload'],
            })
        return result

    def ticketInfo(self, ticketId):
        ticket = self.__tickets.get(ticketId)
        return dict(ticket) if ticket is not None else None

    def itemInfo(self, itemId):
        itemRecord = self.__items.get(itemId)
        return dict(itemRecord) if itemRecord is not None else None

    def getReceipt(self, customerId, receiptNo):
        """Return the stored receipt record for a customer receipt number.
        The ``body`` is ``None`` when the receipt body has been reclaimed.
        Returns ``None`` if the receipt number was never issued."""
        receipt = self.__receipts.get((customerId, int(receiptNo)))
        return dict(receipt) if receipt is not None else None

    def readReceiptBody(self, customerId, receiptNo):
        """Return the original receipt body (the original operation
        result), or ``None`` when it is missing or has been reclaimed."""
        receipt = self.__receipts.get((customerId, int(receiptNo)))
        return None if receipt is None else receipt['body']

    def getOrderResult(self, customerId, orderNo):
        """Return the original result of a customer order when its receipt
        body is still available; otherwise return an ``ALREADY_SETTLED``
        marker. Returns ``None`` for an unknown order."""
        record = self.__requests.get((customerId, orderNo))
        if record is None:
            return None
        receipt = self.__receipts.get((customerId, record['receiptNo']))
        if receipt is not None and receipt['body'] is not None:
            return dict(receipt['body'])
        return self._settledMarker(customerId, orderNo, record)

    # ------------------------------------------------------------------
    # Internal helpers (only executed inside replicated apply)
    # ------------------------------------------------------------------
    @staticmethod
    def _result(ok, code, **fields):
        result = {'ok': bool(ok), 'code': code}
        result.update(fields)
        return result

    def _settledMarker(self, customerId, orderNo, record):
        return self._result(
            record.get('ok', True),
            self.CODE_ALREADY_SETTLED,
            settled=True,
            customerId=customerId,
            orderNo=orderNo,
            action=record['action'],
            receiptNo=record['receiptNo'],
            bodyReclaimed=True,
            originalCode=record.get('code'),
        )

    def _replayOrConflict(self, customerId, orderNo, action):
        """Idempotency gate. Returns ``None`` for a brand-new order,
        otherwise the result that must be returned to the caller."""
        record = self.__requests.get((customerId, orderNo))
        if record is None:
            return None
        if record['action'] != action:
            return self._result(
                False,
                self.CODE_ORDER_CONFLICT,
                customerId=customerId,
                orderNo=orderNo,
                requestedAction=action,
                originalAction=record['action'],
            )
        receipt = self.__receipts.get((customerId, record['receiptNo']))
        if receipt is not None and receipt['body'] is not None:
            return dict(receipt['body'])
        return self._settledMarker(customerId, orderNo, record)

    def _issueReceipt(self, customerId, orderNo, action, body):
        receiptNo = self.__receiptSeq.get(customerId, 0) + 1
        self.__receiptSeq[customerId] = receiptNo
        body['receiptNo'] = receiptNo
        self.__receipts[(customerId, receiptNo)] = {
            'customerId': customerId,
            'receiptNo': receiptNo,
            'orderNo': orderNo,
            'action': action,
            'body': body,
            'reclaimed': False,
        }
        self.__requests[(customerId, orderNo)] = {
            'action': action,
            'receiptNo': receiptNo,
            'ok': body.get('ok', False),
            'code': body.get('code'),
        }
        return receiptNo

    # ------------------------------------------------------------------
    # Replicated commands
    # ------------------------------------------------------------------
    @replicated
    def enqueue(self, customerId, orderNo, priority, item):
        """Accept an urgent item into the priority queue.

        :param customerId: customer identifier (customer number).
        :param orderNo: customer-local order number for this intake.
        :param priority: numeric priority; smaller values are served first.
        :param item: arbitrary picklable item body (e.g. ``'P'``).
        :return: result dict. ``ok=True, code='ACCEPTED'`` on success;
            ``ok=False, code='QUEUE_FULL'`` when capacity is exhausted.
            A rejected order is remembered and always replays the rejection,
            even after capacity is freed.
        """
        replay = self._replayOrConflict(customerId, orderNo, self.ACTION_ENQUEUE)
        if replay is not None:
            return replay

        if self.__maxsize > 0 and len(self.__items) >= self.__maxsize:
            body = self._result(
                False, self.CODE_QUEUE_FULL,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_ENQUEUE,
                maxsize=self.__maxsize,
                capacityUsed=len(self.__items),
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_ENQUEUE, body)
            return body

        self.__acceptSeq += 1
        self.__itemSeq += 1
        itemId = self.__itemSeq
        acceptSeq = self.__acceptSeq
        itemRecord = {
            'id': itemId,
            'priority': priority,
            'acceptSeq': acceptSeq,
            'payload': item,
            'status': 'queued',
            'ticket': None,
            'customerId': customerId,
            'orderNo': orderNo,
        }
        self.__items[itemId] = itemRecord
        heapq.heappush(self.__heap, (priority, acceptSeq, itemId))

        body = self._result(
            True, self.CODE_ACCEPTED,
            customerId=customerId, orderNo=orderNo,
            action=self.ACTION_ENQUEUE,
            itemId=itemId,
            priority=priority,
            acceptSeq=acceptSeq,
            item=item,
            capacityUsed=len(self.__items),
            maxsize=self.__maxsize,
        )
        self._issueReceipt(customerId, orderNo, self.ACTION_ENQUEUE, body)
        return body

    @replicated
    def claim(self, customerId, orderNo):
        """Claim the next item (smallest priority, then earliest accepted
        sequence) and issue a valid voucher ticket.

        The claimed item is removed from the waiting heap but keeps occupying
        one capacity slot until :meth:`sign`. Re-sending the same
        ``(customerId, orderNo)`` replays the original ticket.
        """
        replay = self._replayOrConflict(customerId, orderNo, self.ACTION_CLAIM)
        if replay is not None:
            return replay

        if not self.__heap:
            body = self._result(
                False, self.CODE_QUEUE_EMPTY,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_CLAIM,
                capacityUsed=len(self.__items),
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_CLAIM, body)
            return body

        priority, acceptSeq, itemId = heapq.heappop(self.__heap)
        itemRecord = self.__items[itemId]

        self.__ticketSeq += 1
        ticketId = 't%d' % self.__ticketSeq
        self.__tickets[ticketId] = {
            'id': ticketId,
            'itemId': itemId,
            'status': 'active',
            'customerId': customerId,
            'orderNo': orderNo,
            'generation': self.__ticketSeq,
        }
        itemRecord['status'] = 'claimed'
        itemRecord['ticket'] = ticketId

        body = self._result(
            True, self.CODE_CLAIMED,
            customerId=customerId, orderNo=orderNo,
            action=self.ACTION_CLAIM,
            ticket=ticketId,
            ticketId=ticketId,
            itemId=itemId,
            item=itemRecord['payload'],
            priority=priority,
            acceptSeq=acceptSeq,
            capacityUsed=len(self.__items),
            queuedCount=len(self.__heap),
        )
        self._issueReceipt(customerId, orderNo, self.ACTION_CLAIM, body)
        return body

    @replicated
    def sign(self, customerId, orderNo, ticketId):
        """Sign off a claimed item using the same still-valid voucher.

        This releases the item's capacity slot exactly once. A voucher that
        was invalidated (and superseded by a newer voucher for the same
        original item), already signed, or unknown is rejected without any
        state change. The sign request itself is idempotent by
        ``(customerId, orderNo)``.
        """
        replay = self._replayOrConflict(customerId, orderNo, self.ACTION_SIGN)
        if replay is not None:
            return replay

        ticket = self.__tickets.get(ticketId)
        if ticket is None:
            body = self._result(
                False, self.CODE_UNKNOWN_TICKET,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_SIGN, ticket=ticketId,
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_SIGN, body)
            return body

        itemRecord = self.__items.get(ticket['itemId'])
        if ticket['status'] == 'signed' or itemRecord is None or \
                itemRecord.get('status') == 'signed':
            body = self._result(
                False, self.CODE_TICKET_SIGNED,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_SIGN, ticket=ticketId,
                itemId=ticket['itemId'],
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_SIGN, body)
            return body

        if ticket['status'] == 'invalidated' or \
                itemRecord.get('ticket') != ticketId or \
                itemRecord.get('status') != 'claimed':
            body = self._result(
                False, self.CODE_STALE_TICKET,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_SIGN, ticket=ticketId,
                itemId=ticket['itemId'],
                ticketStatus=ticket['status'],
                currentTicket=itemRecord.get('ticket') if itemRecord else None,
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_SIGN, body)
            return body

        ticket['status'] = 'signed'
        itemId = ticket['itemId']
        payload = itemRecord['payload']
        del self.__items[itemId]

        body = self._result(
            True, self.CODE_SIGNED,
            customerId=customerId, orderNo=orderNo,
            action=self.ACTION_SIGN,
            ticket=ticketId,
            ticketId=ticketId,
            itemId=itemId,
            item=payload,
            capacityUsed=len(self.__items),
            queuedCount=len(self.__heap),
        )
        self._issueReceipt(customerId, orderNo, self.ACTION_SIGN, body)
        return body

    @replicated
    def invalidate(self, customerId, orderNo, ticketId):
        """Apply an approved duty-officer invalidation command for a claim
        voucher.

        The unsigned item is returned to the waiting queue with its original
        acceptance sequence, so tie ordering is preserved. The presented
        voucher is retired; a later claim of the same item issues a new
        distinguishable voucher. The invalidation command is idempotent by
        ``(customerId, orderNo)`` (the duty officer's command number).
        """
        replay = self._replayOrConflict(customerId, orderNo, self.ACTION_INVALIDATE)
        if replay is not None:
            return replay

        ticket = self.__tickets.get(ticketId)
        if ticket is None:
            body = self._result(
                False, self.CODE_UNKNOWN_TICKET,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_INVALIDATE, ticket=ticketId,
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_INVALIDATE, body)
            return body

        itemRecord = self.__items.get(ticket['itemId'])
        if ticket['status'] == 'signed' or itemRecord is None:
            body = self._result(
                False, self.CODE_TICKET_SIGNED,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_INVALIDATE, ticket=ticketId,
                itemId=ticket['itemId'],
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_INVALIDATE, body)
            return body

        if ticket['status'] == 'invalidated':
            body = self._result(
                False, self.CODE_TICKET_ALREADY_INVALIDATED,
                customerId=customerId, orderNo=orderNo,
                action=self.ACTION_INVALIDATE, ticket=ticketId,
                itemId=ticket['itemId'],
            )
            self._issueReceipt(customerId, orderNo, self.ACTION_INVALIDATE, body)
            return body

        ticket['status'] = 'invalidated'
        itemId = ticket['itemId']
        itemRecord['status'] = 'queued'
        itemRecord['ticket'] = None
        heapq.heappush(
            self.__heap,
            (itemRecord['priority'], itemRecord['acceptSeq'], itemId),
        )

        body = self._result(
            True, self.CODE_INVALIDATED,
            customerId=customerId, orderNo=orderNo,
            action=self.ACTION_INVALIDATE,
            ticket=ticketId,
            itemId=itemId,
            item=itemRecord['payload'],
            priority=itemRecord['priority'],
            acceptSeq=itemRecord['acceptSeq'],
            requeued=True,
            capacityUsed=len(self.__items),
            queuedCount=len(self.__heap),
        )
        self._issueReceipt(customerId, orderNo, self.ACTION_INVALIDATE, body)
        return body

    @replicated
    def confirmReceipts(self, customerId, receiptNumbers):
        """Report the per-customer receipt numbers that the customer has
        durably persisted (a shift-continuation confirmation).

        Receipt bodies are reclaimed only for the gap-free prefix starting
        at receipt number 1: scanning ``1, 2, ...`` while every number is
        reported. Numbers after the first missing one are never reclaimed.
        This does not affect any claim voucher state.
        """
        reported = set()
        for receiptNumber in receiptNumbers:
            reported.add(int(receiptNumber))

        prefix = 0
        while (prefix + 1) in reported and \
                (customerId, prefix + 1) in self.__receipts:
            prefix += 1

        reclaimed = []
        for receiptNumber in range(1, prefix + 1):
            receipt = self.__receipts[(customerId, receiptNumber)]
            if receipt['body'] is not None:
                receipt['body'] = None
                receipt['reclaimed'] = True
                reclaimed.append(receiptNumber)

        return self._result(
            True, self.CODE_RECEIPTS_CONFIRMED,
            customerId=customerId,
            reported=sorted(reported),
            prefix=prefix,
            reclaimed=reclaimed,
        )

    # ------------------------------------------------------------------
    # Convenience aliases (plain wrappers; forwarded kwargs such as
    # sync/timeout/_doApply keep working through the replicated entry).
    # ------------------------------------------------------------------
    def put(self, customerId, orderNo, priority, item, *args, **kwargs):
        """Alias of :meth:`enqueue` with the customer/order key."""
        return self.enqueue(customerId, orderNo, priority, item, *args, **kwargs)

    def submit(self, customerId, orderNo, priority, item, *args, **kwargs):
        return self.enqueue(customerId, orderNo, priority, item, *args, **kwargs)

    def pickup(self, customerId, orderNo, *args, **kwargs):
        """Alias of :meth:`claim`."""
        return self.claim(customerId, orderNo, *args, **kwargs)

    def take(self, customerId, orderNo, *args, **kwargs):
        return self.claim(customerId, orderNo, *args, **kwargs)

    def signOff(self, customerId, orderNo, ticketId, *args, **kwargs):
        """Alias of :meth:`sign`."""
        return self.sign(customerId, orderNo, ticketId, *args, **kwargs)

    def complete(self, customerId, orderNo, ticketId, *args, **kwargs):
        return self.sign(customerId, orderNo, ticketId, *args, **kwargs)

    def invalidateTicket(self, customerId, orderNo, ticketId, *args, **kwargs):
        """Alias of :meth:`invalidate`."""
        return self.invalidate(customerId, orderNo, ticketId, *args, **kwargs)

    def cancelTicket(self, customerId, orderNo, ticketId, *args, **kwargs):
        return self.invalidate(customerId, orderNo, ticketId, *args, **kwargs)

    def reportReceipts(self, customerId, receiptNumbers, *args, **kwargs):
        """Alias of :meth:`confirmReceipts`."""
        return self.confirmReceipts(customerId, receiptNumbers, *args, **kwargs)

    def ackReceipts(self, customerId, receiptNumbers, *args, **kwargs):
        return self.confirmReceipts(customerId, receiptNumbers, *args, **kwargs)


# Descriptive aliases for the optional two-stage receipt priority queue.
ReplReceiptPriorityQueue = ReplTwoStagePriorityQueue
ReplDispatchPriorityQueue = ReplTwoStagePriorityQueue
ReplUrgentPriorityQueue = ReplTwoStagePriorityQueue


class _ReplLockManagerImpl(SyncObjConsumer):
    def __init__(self, autoUnlockTime):
        super(_ReplLockManagerImpl, self).__init__()
        self.__locks = {}
        self.__autoUnlockTime = autoUnlockTime

    @replicated
    def acquire(self, lockID, clientID, currentTime):
        existingLock = self.__locks.get(lockID, None)
        # Auto-unlock old lock
        if existingLock is not None:
            if currentTime - existingLock[1] > self.__autoUnlockTime:
                existingLock = None
        # Acquire lock if possible
        if existingLock is None or existingLock[0] == clientID:
            self.__locks[lockID] = (clientID, currentTime)
            return True
        # Lock already acquired by someone else
        return False

    @replicated
    def prolongate(self, clientID, currentTime):
        for lockID in list(self.__locks):
            lockClientID, lockTime = self.__locks[lockID]

            if currentTime - lockTime > self.__autoUnlockTime:
                del self.__locks[lockID]
                continue

            if lockClientID == clientID:
                self.__locks[lockID] = (clientID, currentTime)

    @replicated
    def release(self, lockID, clientID):
        existingLock = self.__locks.get(lockID, None)
        if existingLock is not None and existingLock[0] == clientID:
            del self.__locks[lockID]

    def isAcquired(self, lockID, clientID, currentTime):
        existingLock = self.__locks.get(lockID, None)
        if existingLock is not None:
            if existingLock[0] == clientID:
                if currentTime - existingLock[1] < self.__autoUnlockTime:
                    return True
        return False


class ReplLockManager(object):

    def __init__(self, autoUnlockTime, selfID = None):
        """Replicated Lock Manager. Allow to acquire / release distributed locks.

        :param autoUnlockTime: lock will be released automatically
            if no response from holder for more than autoUnlockTime seconds
        :type autoUnlockTime: float
        :param selfID: (optional) - unique id of current lock holder.
        :type selfID: str
        """
        self.__lockImpl = _ReplLockManagerImpl(autoUnlockTime)
        if selfID is None:
            selfID = '%s:%d:%d' % (socket.gethostname(), os.getpid(), id(self))
        self.__selfID = selfID
        self.__autoUnlockTime = autoUnlockTime
        self.__mainThread = threading.current_thread()
        self.__initialised = threading.Event()
        self.__destroying = False
        self.__lastProlongateTime = 0
        self.__thread = threading.Thread(target=ReplLockManager._autoAcquireThread, args=(weakref.proxy(self),))
        self.__thread.start()
        while not self.__initialised.is_set():
            pass

    def _consumer(self):
        return self.__lockImpl

    def destroy(self):
        """Destroy should be called before destroying ReplLockManager"""
        self.__destroying = True

    def _autoAcquireThread(self):
        self.__initialised.set()
        try:
            while True:
                if not self.__mainThread.is_alive():
                    break
                if self.__destroying:
                    break
                time.sleep(0.1)
                if time.time() - self.__lastProlongateTime < float(self.__autoUnlockTime) / 4.0:
                    continue
                syncObj = self.__lockImpl._syncObj
                if syncObj is None:
                    continue
                if syncObj._getLeader() is not None:
                    self.__lastProlongateTime = time.time()
                    self.__lockImpl.prolongate(self.__selfID, time.time())
        except ReferenceError:
            pass

    def tryAcquire(self, lockID, callback=None, sync=False, timeout=None):
        """Attempt to acquire lock.

        :param lockID: unique lock identifier.
        :type lockID: str
        :param sync: True - to wait until lock is acquired or failed to acquire.
        :type sync: bool
        :param callback: if sync is False - callback will be called with operation result.
        :type callback: func(opResult, error)
        :param timeout: max operation time (default - unlimited)
        :type timeout: float
        :return True if acquired, False - somebody else already acquired lock
        """
        attemptTime = time.time()
        if sync:
            acquireRes = self.__lockImpl.acquire(lockID, self.__selfID, attemptTime, callback=callback, sync=sync, timeout=timeout)
            acquireTime = time.time()
            if acquireRes:
                if acquireTime - attemptTime > self.__autoUnlockTime / 2.0:
                    acquireRes = False
                    self.__lockImpl.release(lockID, self.__selfID, sync=sync)
            return acquireRes

        def asyncCallback(acquireRes, errCode):
            if acquireRes:
                acquireTime = time.time()
                if acquireTime - attemptTime > self.__autoUnlockTime / 2.0:
                    acquireRes = False
                    self.__lockImpl.release(lockID, self.__selfID, sync=False)
            callback(acquireRes, errCode)

        self.__lockImpl.acquire(lockID, self.__selfID, attemptTime, callback=asyncCallback, sync=sync, timeout=timeout)

    def isAcquired(self, lockID):
        """Check if lock is acquired by ourselves.

        :param lockID: unique lock identifier.
        :type lockID: str
        :return True if lock is acquired by ourselves.
         """
        return self.__lockImpl.isAcquired(lockID, self.__selfID, time.time())

    def release(self, lockID, callback=None, sync=False, timeout=None):
        """
        Release previously-acquired lock.

        :param lockID:  unique lock identifier.
        :type lockID: str
        :param sync: True - to wait until lock is released or failed to release.
        :type sync: bool
        :param callback: if sync is False - callback will be called with operation result.
        :type callback: func(opResult, error)
        :param timeout: max operation time (default - unlimited)
        :type timeout: float
        """
        self.__lockImpl.release(lockID, self.__selfID, callback=callback, sync=sync, timeout=timeout)
