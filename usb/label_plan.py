"""Compatibility alias for :mod:`usb.labelplan`.

The collection planning API lives in :mod:`usb.labelplan`; this module is
provided so ``from usb.label_plan import ...`` works as an alternative
import path.
"""

from .labelplan import *  # noqa: F401,F403
from .labelplan import __all__

__all__ = __all__
