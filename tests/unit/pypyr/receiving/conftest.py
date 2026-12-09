"""Shared fixtures for receiving tests."""
import pytest

from pypyr.receiving import ReceivingEngine


@pytest.fixture
def engine(tmp_path):
    """A fresh receiving engine with a two-branch work order."""
    engine = ReceivingEngine(tmp_path)
    engine.define_work_order(
        'WO-42',
        {
            'branches': {
                'A': {
                    'required_receipts': ['receive', 'check'],
                    'fields': ['lot', 'qty'],
                },
                'B': {
                    'required_receipts': ['check'],
                    'fields': ['lot', 'qty'],
                },
            },
            'required_fields': ['lot', 'qty'],
            'withdrawal_groups': {'GB': ['B']},
        })
    return engine
