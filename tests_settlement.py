from pytest import fixture

from tinydb import TinyDB
from tinydb.storages import MemoryStorage

from tinyrecord import transaction
from tinyrecord.operations import InsertMultiple, Remove, Update
from tinyrecord.settlement import (PaperEvidence, Receipt, Settlement,
                                   Ticket, settle)


@fixture
def table():
    table = TinyDB(storage=MemoryStorage).table('table')
    table.insert({'name': 'seed', 'qty': 1})
    return table


def stream():
    """The eight tickets from the statement, with seed at document 1."""
    return [
        Ticket('①', InsertMultiple([{'name': 'A', 'qty': 1}]), cost=1),
        Ticket('②', InsertMultiple([{'name': 'B', 'qty': 1}]), cost=1),
        Ticket('③', Remove(doc_ids=[2]), cost=1),
        Ticket('④', InsertMultiple([{'name': 'C', 'qty': 1}]), cost=1),
        Ticket('⑤', Remove(doc_ids=[3]), cost=1),
        Ticket('⑥', Remove(doc_ids=[4]), cost=1),
        Ticket('⑦', InsertMultiple([{'name': 'D', 'qty': 1}]), cost=1),
        Ticket('⑧', Update({'qty': 7}, doc_ids=[2]), cost=1),
    ]


def test_final_table_only_prefers_compacting_tail(table):
    result = settle(table, stream())
    assert isinstance(result, Settlement)
    assert result.numbers == [7, 8]
    assert result.table_state[2]['name'] == 'D'
    assert result.table_state[2]['qty'] == 7


def test_final_table_only_accepts_seven_and_eight(table):
    tickets = stream()
    result = settle(table, tickets, required=['⑦', '⑧'], check_final=True)
    assert isinstance(result, Settlement)
    assert result.numbers == [7, 8]


def test_paper_for_step_four_alone_prefers_head(table):
    tickets = stream()
    tickets[3].paper = PaperEvidence(4, {'name': 'C'})
    result = settle(table, tickets, check_final=False)
    assert isinstance(result, Settlement)
    assert result.numbers == [1, 2, 4]
    assert result.table_state[4]['name'] == 'C'
    assert result.paper_pages() == {4: {"doc_id": 4,
                                       "fields": {"name": "C"}}}


def test_both_evidences_keep_all_eight(table):
    tickets = stream()
    tickets[3].paper = PaperEvidence(4, {'name': 'C'})
    for ticket in tickets:
        ticket.required = True
    result = settle(table, tickets)
    assert isinstance(result, Settlement)
    assert result.numbers == [1, 2, 3, 4, 5, 6, 7, 8]
    assert result.cost == 8


def test_step_eight_required_is_retained(table):
    result = settle(table, stream(), required=['⑧'])
    assert isinstance(result, Settlement)
    assert 8 in result.numbers
    assert result.table_state[2]['qty'] == 7


def test_step_eight_keeps_step_seven_to_avoid_wrong_target(table):
    table.insert({'name': 'X', 'qty': 1})
    tickets = [
        Ticket('⑦', InsertMultiple([{'name': 'D', 'qty': 1}]), cost=1),
        Ticket('⑧', Update({'qty': 7}, doc_ids=[3]), cost=1, required=True),
    ]
    result = settle(table, tickets)
    assert isinstance(result, Settlement)
    assert result.numbers == [7, 8]
    assert result.table_state[3]['name'] == 'D'
    assert result.table_state[2]['name'] == 'X'
    assert table.get(doc_id=2)['qty'] == 1


def test_revoked_step_cannot_be_published(table):
    tickets = stream()
    tickets[3].approved = False
    tickets[3].paper = PaperEvidence(4, {'name': 'C'})
    result = settle(table, tickets, check_final=False)
    assert isinstance(result, Receipt)
    assert result.ok is False


def test_failure_receipt_names_both_inputs(table):
    old = Ticket(99, InsertMultiple([{'name': 'C', 'qty': 1}]),
                 required=True)
    old.paper = PaperEvidence(4, {'name': 'C'})
    insert = Ticket(4, InsertMultiple([{'name': 'C', 'qty': 1}]),
                    approved=False)
    result = settle(table, [old, insert])
    assert isinstance(result, Receipt)
    assert result.ok is False
    assert len(result.inputs) >= 2
    assert len(table) == 1


def test_required_step_with_missing_target_fails_without_writing(table):
    for i in range(50):
        table.insert({'name': 'noise{}'.format(i), 'qty': 1})
    before = table._storage.read()
    ticket = Ticket(1, Update({'qty': 9}, doc_ids=[9999]), required=True)
    result = settle(table, [ticket])
    assert isinstance(result, Receipt)
    assert table._storage.read() == before


def test_transaction_api_unchanged(table):
    with transaction(table) as tr:
        tr.insert({'name': 'A', 'qty': 1})
        tr.update({'qty': 2}, doc_ids=[1])
    assert table.get(doc_id=1)['qty'] == 2


def test_paper_for_revoked_insert_lists_both_inputs(table):
    paper_ticket = Ticket(1, Remove(doc_ids=[9999]), cost=1)
    paper_ticket.paper = PaperEvidence(4, {'name': 'C'})
    only_insert = Ticket(2, InsertMultiple([{'name': 'C', 'qty': 1}]),
                         cost=1, approved=False)
    record = PaperEvidence(4, {'name': 'C'})
    result = settle(table, [paper_ticket, only_insert],
                    papers={1: record})
    assert isinstance(result, Receipt)
    assert result.ok is False
    assert result.as_dict()['ok'] is False
    assert len(result.as_dict()['inputs']) >= 2
    assert table.get(doc_id=1)['name'] == 'seed'
    assert len(table) == 1


def test_invalid_stream_returns_receipt_and_does_not_write(table):
    tickets = stream()
    tickets[3].approved = False
    tickets[3].paper = PaperEvidence(4, {'name': 'C'})
    before = table._storage.read()
    result = settle(table, tickets)
    assert isinstance(result, Receipt)
    assert table._storage.read() == before


def test_dp_matches_exhaustive_on_random_streams():
    import random

    from tinyrecord.settlement import _identities, _search, _snapshot

    def reference(base, tickets, expected, guards):
        best = None
        data = None
        for mask in range(1 << len(tickets)):
            order = tuple(i for i in range(len(tickets)) if mask >> i & 1)
            if any(tickets[i].required and i not in order
                   for i in range(len(tickets))):
                continue
            ledger = {key: dict(value) for key, value in base.items()}
            ok = True
            for index in order:
                try:
                    _apply_public(tickets[index], ledger, guards)
                except Exception:
                    ok = False
                    break
            if not ok or ledger != expected:
                continue
            key = (sum(tickets[i].cost for i in order),
                   tuple(tickets[i].number for i in order))
            if best is None or key < best[0]:
                best = (key, order)
        return best

    def _apply_public(ticket, ledger, guards):
        from tinyrecord.settlement import DocumentMismatch
        operation = ticket.operation
        if isinstance(operation, InsertMultiple):
            doc_id = max(ledger) if ledger else 0
            for element in operation.iterable:
                doc_id += 1
                ledger[doc_id] = dict(element)
            return
        identity = guards.get(ticket.number, {})
        for doc_id in operation.doc_ids or ():
            if identity and doc_id in identity:
                for name, value in identity[doc_id].items():
                    if ledger[doc_id].get(name) != value:
                        raise DocumentMismatch("mismatch")
        if isinstance(operation, Remove):
            for doc_id in operation.doc_ids or ():
                ledger.pop(doc_id, None)
        else:
            for doc_id in operation.doc_ids or ():
                ledger[doc_id].update(operation.fields or {})

    random.seed(7)
    for _ in range(40):
        from tinydb import TinyDB
        from tinydb.storages import MemoryStorage
        table = TinyDB(storage=MemoryStorage).table('t')
        table.insert({'name': 'seed', 'qty': 1})
        tickets = stream()
        for ticket in tickets:
            ticket.cost = random.choice((1, 2, 3))
        base = _snapshot(table)
        expected = {key: dict(value) for key, value in base.items()}
        guards = _identities(base, tickets)
        for ticket in tickets:
            _apply_public(ticket, expected, guards)
        plan, _ = _search(base, tickets, expected, guards, {})
        best = reference(base, tickets, expected, guards)
        assert (plan is None) == (best is None)
        if plan is not None:
            assert (plan.cost, tuple(tickets[i].number
                                     for i in plan.order)) == best[0]


def test_failure_receipt_lists_old_paper_and_revoked_insert(table):
    old = Ticket(9, InsertMultiple([{'name': 'C', 'qty': 1}]),
                 approved=False, required=True)
    old.paper = PaperEvidence(4, {'name': 'C'})
    insert = Ticket(4, InsertMultiple([{'name': 'C', 'qty': 1}]),
                    approved=False)
    result = settle(table, [old, insert])
    assert isinstance(result, Receipt)
    payload = result.as_dict()
    assert payload["ok"] is False
    described = payload["inputs"]
    assert any(item.get("paper") == {"doc_id": 4,
                                     "fields": {"name": "C"}}
               for item in described)
    assert any(item.get("ticket") == 4 for item in described)
    assert len(table) == 1


def test_query_removal_of_optional_row_is_still_feasible(table):
    tickets = [
        Ticket(1, InsertMultiple([{'name': 'X', 'qty': 1}]), cost=1),
        Ticket(2, InsertMultiple([{'name': 'Y', 'qty': 1}]), cost=1),
        Ticket(3, Remove(query=lambda doc: doc.get('name') == 'X'), cost=1),
    ]
    result = settle(table, tickets)
    assert isinstance(result, Settlement)
    assert result.table_state[3]['name'] == 'Y'
    assert all(doc['name'] != 'X' for doc in table.all())


def test_planning_reads_once_and_does_not_write_during_comparison():
    from tinydb import TinyDB
    from tinydb.storages import MemoryStorage

    class CountingStorage(MemoryStorage):
        reads = 0
        writes = 0

        def read(self):
            type(self).reads += 1
            return super().read()

        def write(self, data):
            type(self).writes += 1
            return super().write(data)

    CountingStorage.reads = 0
    CountingStorage.writes = 0
    table = TinyDB(storage=CountingStorage).table('t')
    table.insert({'name': 'seed', 'qty': 1})
    baseline = CountingStorage.writes
    CountingStorage.reads = 0
    result = settle(table, stream())
    assert isinstance(result, Settlement)
    assert CountingStorage.writes == baseline + 1
    assert CountingStorage.reads <= 3


def test_invalid_complete_stream_is_rejected(table):
    ticket = Ticket(1, Update({'qty': 9}, doc_ids=[9999]))
    result = settle(table, [ticket])
    assert isinstance(result, Receipt)
    assert result.reason == "invalid_stream"
    assert len(table) == 1
