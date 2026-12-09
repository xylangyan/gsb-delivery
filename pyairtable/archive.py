"""
Archive gateway and shared page archive for pagination subscriptions.

The canonical implementation lives in :mod:`pyairtable.subscriptions`; this
module re-exports its public surface under the archive-gateway vocabulary.
"""

from pyairtable.subscriptions import __all__ as _subscriptions_all
from pyairtable.subscriptions import *  # noqa: F401,F403

__all__ = list(_subscriptions_all)
