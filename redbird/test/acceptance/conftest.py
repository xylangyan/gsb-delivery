"""Shared fixtures for acceptance batch tests.

The domain rows here are the acceptance cases from the specification:
each row carries an ``a_status`` (``pending``/``pass``) and a
``b_limit`` integer.
"""

import pytest

from redbird.acceptance import AcceptanceBatch, TicketSpec, VersionedLedger


def make_ledger(scope, rows=None):
    ledger = VersionedLedger(scope)
    for row_id, data in (rows or {}).items():
        ledger.insert(data, row_id=row_id, origin="initial")
    return ledger


@pytest.fixture
def two_warehouses():
    """Two warehouses with rows initially citing the same content."""
    shared = {"code": "INS-1", "a_status": "pending", "b_limit": 2}
    jia = make_ledger("jia", {"r1": dict(shared)})
    yi = make_ledger("yi", {"r1": dict(shared)})
    return {"jia": jia, "yi": yi}


@pytest.fixture
def case_warehouse():
    """One warehouse holding the A/B acceptance case as two rows."""
    return make_ledger(
        "wh",
        {
            "A": {"code": "case-1", "a_status": "pending", "b_limit": 2},
            "B": {"code": "case-1", "a_status": "pass", "b_limit": 2},
        },
    )


@pytest.fixture
def batch_factory():
    def _factory(ledgers, batch_id="batch-1"):
        return AcceptanceBatch(batch_id, ledgers)

    return _factory


@pytest.fixture
def spec_factory():
    def _factory(ticket_id, scope, **kwargs):
        return TicketSpec(ticket_id=ticket_id, scope=scope, **kwargs)

    return _factory
