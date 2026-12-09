"""
Pagination subscription API with identity-pinned shared page archives.

The canonical implementation lives in :mod:`pyairtable.subscriptions`; this
module re-exports its public surface under the pagination vocabulary.
"""

from pyairtable.subscriptions import __all__ as _subscriptions_all
from pyairtable.subscriptions import *  # noqa: F401,F403

__all__ = list(_subscriptions_all)
