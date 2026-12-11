"""
Settlement selection and replay for tinyrecord.

A settlement stream is an ordered list of original tickets. Each
ticket records one verbatim operation, its actual cost, and whether
its release permission is still valid. A deliverable is an
order-preserving subsequence of the stream that reproduces the table
produced by the complete stream, keeps every required ticket, omits
revoked tickets, and still satisfies every paper ticket at the
position where that paper was originally issued.

Planning is read-only: the base ledger is read once, candidates are
compared in memory, and only the winning operations are committed in
one tinyrecord transaction.
"""

import copy
from typing import (Any, Dict, Iterable, List, Mapping, Optional,
                    Sequence, Tuple)

from tinydb.table import Table

from tinyrecord.operations import InsertMultiple, Operation, Remove, Update
from tinyrecord.transaction import transaction


_CIRCLED = {
    "①": 1, "②": 2, "③": 3, "④": 4,
    "⑤": 5, "⑥": 6, "⑦": 7, "⑧": 8,
    "⑨": 9, "⑩": 10, "⑪": 11, "⑫": 12,
    "⑬": 13, "⑭": 14, "⑮": 15, "⑯": 16,
    "⑰": 17, "⑱": 18, "⑲": 19, "⑳": 20,
}

_MISSING = object()


def _number(value: Any) -> int:
    """Coerce ``1``, ``"1"`` or a circled digit into an ``int``."""
    if isinstance(value, bool):
        raise TypeError("a ticket number cannot be a bool")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text in _CIRCLED:
        return _CIRCLED[text]
    return int(text)


def _snapshot(table: Table) -> Dict[int, Dict[str, Any]]:
    """Read the ledger once and return an independent copy."""
    raw = table._read_table()
    return {int(doc_id): dict(row) for doc_id, row in raw.items()}


def _visible(table: Table) -> Dict[int, Dict[str, Any]]:
    """Return the live table as ``{doc_id: row}``."""
    return {document.doc_id: dict(document) for document in table.all()}


def _matches(document: Any, fields: Optional[Mapping[str, Any]]) -> bool:
    if fields is None:
        return True
    if not isinstance(document, Mapping):
        return False
    return all(document.get(name, _MISSING) == value
               for name, value in fields.items())


class DocumentMismatch(Exception):
    """An operation addressed a document with the wrong identity."""


class Ticket:
    """
    One original ticket in the settlement stream.

    :param number:    Original ticket number (int or circled digit).
    :param operation: The verbatim operation recorded by the ticket.
    :param approved:  Whether this ticket may appear in the external
                      volume. A revoked ticket is never selectable.
    :param cost:      Actual cost charged when the ticket is used.
    :param required:  Whether the ticket must be retained.
    :param paper:     Optional paper evidence issued at this position.
    """

    __slots__ = ("number", "operation", "approved", "cost",
                 "required", "paper")

    def __init__(self, number: Any, operation: Operation,
                 approved: bool = True, cost: int = 0,
                 required: bool = False,
                 paper: Optional["PaperEvidence"] = None) -> None:
        self.number = _number(number)
        self.operation = operation
        self.approved = bool(approved)
        self.cost = cost
        self.required = bool(required)
        self.paper = paper

    def __repr__(self) -> str:
        return "Ticket({!r}, {!r})".format(self.number, self.operation)


class PaperEvidence:
    """
    A paper ticket issued at one position of the stream.

    At the issuing position the named document must exist with that
    document number and every named field must match. If the document
    is removed later, the paper evidence remains valid.

    :param doc_id: Document number printed on the paper.
    :param fields: Named field values the paper attests to.
    """

    __slots__ = ("doc_id", "fields")

    def __init__(self, doc_id: int, fields: Mapping[str, Any]) -> None:
        self.doc_id = int(doc_id)
        self.fields = dict(fields)

    def matches(self, documents: Mapping[int, Mapping[str, Any]]) -> bool:
        return _matches(documents.get(self.doc_id), self.fields)

    def __repr__(self) -> str:
        return "PaperEvidence({!r}, {!r})".format(self.doc_id, self.fields)


class Identity:
    """The document identity expected by one replayed operation."""

    __slots__ = ("doc_id", "fields")

    def __init__(self, doc_id: int, fields: Mapping[str, Any]) -> None:
        self.doc_id = int(doc_id)
        self.fields = dict(fields)

    def matches(self, documents: Mapping[int, Mapping[str, Any]]) -> bool:
        return _matches(documents.get(self.doc_id), self.fields)


def _check(document: Any, identity: Optional[Identity],
           doc_id: int) -> None:
    if identity is None:
        return
    if identity.doc_id != doc_id:
        return
    if not _matches(document, identity.fields):
        raise DocumentMismatch(
            "document {} does not carry the expected fields".format(doc_id)
        )


def _apply(operation: Operation, data: Dict[int, Any],
           identity: Optional[Identity] = None,
           strict: bool = False) -> None:
    """
    Apply one operation in memory.

    This mirrors ``Operation.perform`` but refuses to update or remove
    a document whose identity has changed, so a replay can never
    silently rewrite a different document number.
    """
    if isinstance(operation, InsertMultiple):
        _insert(operation, data)
    elif isinstance(operation, Update):
        if operation.query is not None:
            for key in data:
                value = data[key]
                if operation.query(value):
                    _check(value, identity, key)
                    operation.function(value)
        else:
            targets = set(operation.doc_ids or ())
            if strict:
                missing = targets - set(data)
                if missing:
                    raise DocumentMismatch(
                        "document {} does not exist".format(
                            sorted(missing)[0]))
            for key, value in data.items():
                if key in targets:
                    _check(value, identity, key)
                    operation.function(value)
    elif isinstance(operation, Remove):
        if operation.query is not None:
            for key in list(data):
                if operation.query(data[key]):
                    _check(data[key], identity, key)
                    del data[key]
        else:
            targets = set(operation.doc_ids or ())
            if strict:
                missing = targets - set(data)
                if missing:
                    raise DocumentMismatch(
                        "document {} does not exist".format(
                            sorted(missing)[0]))
            for key in targets:
                if key in data:
                    _check(data[key], identity, key)
                    data.pop(key)
    else:
        operation.perform(data)


def _same_table(left: Mapping[int, Any],
                right: Mapping[int, Any]) -> bool:
    return (set(left) == set(right)
            and all(dict(left[key]) == dict(right[key]) for key in left))


def _insert(operation: InsertMultiple, data: Dict[int, Any]) -> None:
    doc_id = max(data) if data else 0
    for element in operation.iterable:
        doc_id += 1
        data[doc_id] = copy.deepcopy(element)


def _insert_copy(operation: InsertMultiple) -> InsertMultiple:
    """Return an insert whose rows cannot alias the original ticket."""
    return InsertMultiple([copy.deepcopy(element)
                           for element in operation.iterable])


def _targets(operation: Operation, data: Mapping[int, Any]
             ) -> Iterable[Tuple[int, Mapping[str, Any]]]:
    """Yield the documents an operation addresses by document number."""
    if isinstance(operation, Update):
        if operation.query is not None:
            return ()
        for doc_id in operation.doc_ids or ():
            if doc_id in data:
                yield doc_id, data[doc_id]
    elif isinstance(operation, Remove):
        if operation.query is not None:
            return ()
        for doc_id in operation.doc_ids or ():
            if doc_id in data:
                yield doc_id, data[doc_id]


def _stable_fields(operation: Operation,
                   document: Mapping[str, Any]) -> Dict[str, Any]:
    fields = dict(document)
    if isinstance(operation, Update) and operation.fields is not None:
        for name in operation.fields:
            fields.pop(name, None)
    return fields


def _identities(base: Mapping[int, Any], tickets: Sequence[Ticket]
                ) -> Dict[int, Dict[int, Dict[str, Any]]]:
    """
    Derive the expected identity of every by-number target.

    The complete stream is replayed once. For each ticket, the fields
    that the operation does not itself rewrite are recorded for every
    addressed document. A later candidate replay can then refuse to
    touch a document number that has become a different record.
    """
    data = {key: copy.deepcopy(value) for key, value in base.items()}
    result: Dict[int, Dict[int, Dict[str, Any]]] = {}
    for ticket in tickets:
        operation = ticket.operation
        guards = {doc_id: _stable_fields(operation, document)
                  for doc_id, document in _targets(operation, data)}
        if guards:
            result[ticket.number] = guards
        _apply(operation, data)
    return result


def _derived_identity(number: int,
                      guards: Mapping[int, Mapping[int,
                                                  Mapping[str, Any]]],
                      data: Mapping[int, Any]) -> Optional[Identity]:
    """
    Return the identity the operation is expected to act on.

    Guards are recorded at the stream position where the document was
    addressed, so they describe the document as it looked then. A
    replay uses them as the identity that must still hold before the
    operation runs.
    """
    expected = guards.get(number)
    if expected:
        doc_id = min(expected)
        return Identity(doc_id, expected[doc_id])
    return None


def _apply_ticket(ticket: Ticket, data: Dict[int, Any],
                  guards: Mapping[int, Mapping[int, Mapping[str, Any]]],
                  identities: Optional[Mapping[int, Identity]] = None,
                  strict: bool = False) -> None:
    operation = ticket.operation
    identity = (identities or {}).get(ticket.number)
    if identity is None:
        identity = _derived_identity(ticket.number, guards, data)
    if isinstance(operation, InsertMultiple):
        _insert(operation, data)
    else:
        _apply(operation, data, identity, strict)


def replay(table: Table, tickets: Sequence[Ticket],
           guards: Optional[Mapping[int, Mapping[int,
                                                  Mapping[str, Any]]]] = None,
           base: Optional[Mapping[int, Any]] = None,
           ) -> Dict[int, Dict[str, Any]]:
    """
    Replay *tickets* over *table* in one transaction.

    Only the chosen tickets are replayed; original ticket numbers are
    preserved. The ledger is simulated once in memory under the same
    identity guards used by planning and is then written back through
    TinyDB's table update mechanism.

    :param table:   The live TinyDB table.
    :param tickets: Tickets to apply, in stream order.
    :param guards:  Optional identity guards keyed by stream position.
    :param base:    An already-read ledger snapshot to reuse.
    :returns: The table as read back after commit.
    """
    if base is None:
        base = _snapshot(table)
    data = {key: copy.deepcopy(value) for key, value in base.items()}
    for index, ticket in enumerate(tickets):
        _apply_ticket(ticket, data, guards or {}, strict=True)
    with transaction(table) as tr:
        for ticket in tickets:
            operation = ticket.operation
            if isinstance(operation, InsertMultiple):
                tr.insert_multiple(_insert_copy(operation).iterable)
            elif isinstance(operation, Update):
                if operation.query is not None:
                    tr.update(operation.function, operation.query)
                else:
                    tr.update(operation.function,
                              doc_ids=list(operation.doc_ids or ()))
            elif isinstance(operation, Remove):
                if operation.query is not None:
                    tr.remove(operation.query)
                else:
                    tr.remove(doc_ids=list(operation.doc_ids or ()))
            else:
                raise TypeError(
                    "unsupported operation: {!r}".format(operation))
    return _visible(table)


class Plan:
    """A feasible subset found during planning."""

    __slots__ = ("order", "cost", "final")

    def __init__(self, order: Sequence[int], cost: int,
                 final: Mapping[int, Any]) -> None:
        self.order = tuple(order)
        self.cost = cost
        self.final = final


class Settlement:
    """
    A committed deliverable.

    :param tickets:     Chosen tickets, in original stream order.
    :param cost:        Total actual cost.
    :param table_state: Final table as read back after commit.
    """

    __slots__ = ("tickets", "cost", "table_state", "papers")

    def __init__(self, tickets: Sequence[Ticket], cost: int,
                 table_state: Mapping[int, Any],
                 papers: Optional[Mapping[int, Any]] = None) -> None:
        self.tickets = list(tickets)
        self.cost = cost
        self.table_state = dict(table_state)
        self.papers = dict(papers or {})

    @property
    def numbers(self) -> List[int]:
        return [ticket.number for ticket in self.tickets]

    def paper_pages(self) -> Dict[int, Dict[str, Any]]:
        """Return the document state each paper attests to."""
        return {number: {"doc_id": paper.doc_id,
                         "fields": dict(paper.fields)}
                for number, paper in self.papers.items()}

    @property
    def ok(self) -> bool:
        return True

    def __repr__(self) -> str:
        return "Settlement(cost={!r}, numbers={!r})".format(
            self.cost, self.numbers)


class Receipt:
    """
    Failure receipt for an unsatisfiable request.

    It names the conflicting inputs and never pretends to be a
    deliverable.
    """

    __slots__ = ("reason", "inputs", "detail")

    def __init__(self, reason: str, inputs: Sequence[Any],
                 detail: str = "") -> None:
        self.reason = reason
        self.inputs = list(inputs)
        self.detail = detail

    @property
    def ok(self) -> bool:
        return False

    def as_dict(self) -> Dict[str, Any]:
        return {"ok": False, "reason": self.reason,
                "inputs": [_describe(item) for item in self.inputs],
                "detail": self.detail}

    def __repr__(self) -> str:
        return "Receipt({!r}, {!r})".format(self.reason, self.inputs)


def _describe(item: Any) -> Any:
    if isinstance(item, Ticket):
        return {"ticket": item.number, "cost": item.cost,
                "approved": item.approved, "required": item.required}
    if isinstance(item, PaperEvidence):
        return {"paper": {"doc_id": item.doc_id, "fields": item.fields}}
    return item


def _search(base: Mapping[int, Any], tickets: Sequence[Ticket],
            expected: Optional[Mapping[int, Any]],
            guards: Optional[Mapping[int, Mapping[int, Mapping[str, Any]]]],
            papers: Mapping[int, PaperEvidence]
            ) -> Tuple[Optional[Plan], List[str]]:
    """
    Depth-first branch-and-bound over order-preserving subsets.

    At each position the walk either keeps the ticket or drops it.
    Required tickets and paper-issuing tickets cannot be dropped.
    The ledger is mutated in place and each keep is undone
    afterwards, so live memory is one ledger copy plus the depth of the
    current path rather than one copy per candidate. A state is pruned
    when its cost or ticket-number prefix already exceeds the best
    complete plan, or when it holds a row no later ticket can remove.
    """
    count = len(tickets)
    required = [index for index, ticket in enumerate(tickets)
                if ticket.required]
    if any(ticket.required and not ticket.approved for ticket in tickets):
        return None, ["required ticket is not approved"]
    protected = set(required) | set(papers)

    removable = [set() for _ in range(count + 1)]
    open_removal = [False] * (count + 1)
    for index in range(count - 1, -1, -1):
        operation = tickets[index].operation
        targets = set()
        if isinstance(operation, (Remove, Update)) and \
                operation.query is None:
            targets = set(operation.doc_ids or ())
        elif isinstance(operation, Remove):
            open_removal[index] = True
        removable[index] = removable[index + 1] | targets
        open_removal[index] = open_removal[index] or open_removal[index + 1]

    def feasible(index: int) -> bool:
        """Whether the current ledger can still become the target."""
        if expected is None or open_removal[index]:
            return True
        for doc_id in ledger:
            if doc_id not in expected and doc_id not in removable[index]:
                return False
        return True

    def numbers(order: Sequence[int]) -> Tuple[int, ...]:
        return tuple(tickets[i].number for i in order)

    def rank(order: Sequence[int]) -> Tuple[Any, ...]:
        return (sum(tickets[i].cost for i in order), numbers(order))

    best: Optional[Plan] = None

    def better(cost: int, order: Sequence[int]) -> bool:
        if best is None:
            return True
        return (cost, numbers(order)) < (best.cost, numbers(best.order))

    ledger = {key: copy.deepcopy(value) for key, value in base.items()}
    path: List[int] = []

    def take(ticket: Ticket, index: int) -> Tuple[Any, ...]:
        """Apply a ticket to the shared ledger, recording an undo record."""
        operation = ticket.operation
        if isinstance(operation, InsertMultiple):
            identity = _derived_identity(ticket.number, guards or {}, ledger)
            doc_id = max(ledger) if ledger else 0
            if identity is not None and identity.doc_id != doc_id + 1:
                raise DocumentMismatch(
                    "insert would land at document {}, expected {}".format(
                        doc_id + 1, identity.doc_id))
            inserted = []
            for element in operation.iterable:
                doc_id += 1
                ledger[doc_id] = copy.deepcopy(element)
                inserted.append(doc_id)
            return ("remove", tuple(inserted))
        if isinstance(operation, Update) and operation.query is None:
            touched = []
            targets = set(operation.doc_ids or ())
            missing = targets - set(ledger)
            if missing:
                raise DocumentMismatch(
                    "document {} does not exist".format(sorted(missing)[0]))
            identity = _derived_identity(ticket.number, guards or {}, ledger)
            for doc_id in targets:
                if doc_id in ledger:
                    _check(ledger[doc_id], identity, doc_id)
                    touched.append((doc_id, copy.deepcopy(ledger[doc_id])))
            for doc_id in targets:
                ledger[doc_id].update(operation.fields or {})
            return ("restore", tuple(touched))
        if isinstance(operation, Remove) and operation.query is None:
            removed = []
            targets = set(operation.doc_ids or ())
            missing = targets - set(ledger)
            if missing:
                raise DocumentMismatch(
                    "document {} does not exist".format(sorted(missing)[0]))
            identity = _derived_identity(ticket.number, guards or {}, ledger)
            for doc_id in targets:
                _check(ledger[doc_id], identity, doc_id)
                removed.append((doc_id, ledger.pop(doc_id)))
            return ("restore", tuple(removed))
        snapshot = copy.deepcopy(ledger)
        _apply(operation, ledger,
               _derived_identity(ticket.number, guards or {}, ledger))
        return ("snapshot", snapshot)

    def undo(record: Tuple[Any, ...]) -> None:
        kind, payload = record
        if kind == "remove":
            for doc_id in payload:
                ledger.pop(doc_id, None)
        elif kind == "restore":
            for doc_id, document in payload:
                ledger[doc_id] = document
        else:
            ledger.clear()
            ledger.update(payload)

    def least_remaining(index: int, chosen: Sequence[int]) -> int:
        """Cost of future tickets that cannot be dropped."""
        passed = set(chosen)
        return sum(tickets[i].cost for i in range(index, count)
                   if i in protected and i not in passed)

    def walk(index: int, cost: int) -> None:
        nonlocal best
        if not feasible(index):
            return
        if best is not None and cost + least_remaining(index, path) > \
                best.cost:
            return
        if best is not None:
            current = rank(best.order)
            if cost > current[0]:
                return
            if cost == current[0] and (cost, numbers(path)) > current:
                return
        if index == count:
            if expected is not None and not _same_table(ledger, expected):
                return
            if better(cost, path):
                best = Plan(tuple(path), cost,
                            {key: copy.deepcopy(value)
                             for key, value in ledger.items()})
            return
        ticket = tickets[index]
        if ticket.approved:
            try:
                record = take(ticket, index)
            except DocumentMismatch:
                record = None
            if record is not None:
                paper = papers.get(index)
                if paper is not None and not paper.matches(ledger):
                    undo(record)
                else:
                    path.append(index)
                    walk(index + 1, cost + ticket.cost)
                    path.pop()
                    undo(record)
        if index not in protected:
            walk(index + 1, cost)

    walk(0, 0)
    return best, []


def settle(table: Table, tickets: Sequence[Ticket],
           required: Iterable[Any] = (),
           revoked: Iterable[Any] = (),
           papers: Optional[Mapping[Any, PaperEvidence]] = None,
           check_final: bool = True,
           ) -> Any:
    """
    Select and commit the cheapest valid deliverable.

    :param table:    The TinyDB table holding the initial ledger.
    :param tickets:  The complete settlement stream.
    :param required: Extra ticket numbers that must be kept.
    :param revoked:  Extra ticket numbers whose permission is revoked.
    :param papers:      Optional ``{ticket_number: PaperEvidence}``.
    :param check_final: Whether the final table must match the complete
                        stream. Disable to test paper evidence alone.
    :returns: A ``Settlement`` on success, otherwise a ``Receipt``.
    """
    tickets = [copy.copy(ticket) for ticket in tickets]
    numbers = {ticket.number for ticket in tickets}
    positions = {ticket.number: index for index, ticket in enumerate(tickets)}
    required_numbers = {_number(number) for number in required}
    revoked_numbers = {_number(number) for number in revoked}

    unknown = (required_numbers | revoked_numbers) - numbers
    if unknown:
        return Receipt("unknown_ticket", sorted(unknown),
                       "ticket numbers not present in the stream")

    for ticket in tickets:
        if ticket.number in revoked_numbers:
            ticket.approved = False
        if ticket.number in required_numbers:
            ticket.required = True

    base = _snapshot(table)
    expected = {key: copy.deepcopy(value) for key, value in base.items()}
    guards = _identities(base, tickets) if tickets else {}
    try:
        for ticket in tickets:
            _apply_ticket(ticket, expected, guards, strict=True)
    except DocumentMismatch as error:
        return Receipt("invalid_stream", list(tickets), str(error))

    evidence: Dict[int, PaperEvidence] = {}
    for number, paper in (papers or {}).items():
        number = _number(number)
        if number not in numbers:
            return Receipt("unknown_ticket", [number],
                           "paper refers to a ticket outside the stream")
        evidence[positions[number]] = paper
    for index, ticket in enumerate(tickets):
        if ticket.paper is not None:
            evidence.setdefault(index, ticket.paper)
            ticket.required = True
    for index in evidence:
        tickets[index].required = True

    revoked_required = [index for index, ticket in enumerate(tickets)
                        if ticket.required and not ticket.approved]
    if revoked_required:
        conflicts: List[Any] = []
        for index in revoked_required:
            conflicts.append(tickets[index])
            if index in evidence:
                conflicts.append(evidence[index])
        for ticket in tickets:
            if not ticket.approved and ticket not in conflicts:
                conflicts.append(ticket)
        return Receipt("required_ticket_revoked", conflicts,
                       "a required step no longer has release permission")

    plan, _ = _search(base, tickets, expected if check_final else None,
                      guards, evidence)
    if plan is None:
        conflicts: List[Any] = []
        for index, paper in evidence.items():
            conflicts.append(paper)
            conflicts.append(tickets[index])
        for ticket in tickets:
            if not ticket.approved and ticket not in conflicts:
                conflicts.append(ticket)
        if not conflicts:
            conflicts = list(tickets)
        return Receipt("no_valid_settlement", conflicts,
                       "no retained subset satisfies the requested checks")

    chosen = [tickets[index] for index in plan.order]
    state = replay(table, chosen, guards, base)
    if check_final and not _same_table(state, expected):
        return Receipt("replay_mismatch", chosen,
                       "committed table differs from the complete stream")
    chosen_index = set(plan.order)
    chosen_papers = {tickets[index].number: evidence[index]
                     for index in sorted(chosen_index) if index in evidence}
    return Settlement(chosen, plan.cost, state, chosen_papers)
