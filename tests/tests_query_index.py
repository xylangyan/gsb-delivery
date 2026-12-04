"""Compatibility entry point for the repository's ``make test`` glob.

The full suite lives in :mod:`tests.test_query_index` (the standard pytest
``test_*.py`` discovery name).  This module re-exports it so the Makefile
pattern ``pytest tests/tests_*.py`` collects the same acceptance tests.
"""

from tests.test_query_index import *  # noqa: F401,F403
from tests.test_query_index import (  # noqa: F401
    FIVE_LEDGERS,
    DEEP_DOCS,
    VALUE_POOL,
    ids_of,
    write_ledger,
    index_path_for,
)
