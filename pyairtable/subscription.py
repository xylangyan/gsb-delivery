"""
Alternative import path for the archived pagination subscription API.

The canonical implementation lives in :mod:`pyairtable.subscriptions`; this
module re-exports its public surface so ``from pyairtable.subscription import
Subscription`` works alongside the plural module name.
"""

from pyairtable.subscriptions import __all__ as _subscriptions_all
from pyairtable.subscriptions import *  # noqa: F401,F403

__all__ = list(_subscriptions_all)
