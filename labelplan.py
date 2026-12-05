"""Top-level convenience alias for the USB label collection planner.

The implementation is :mod:`usb.labelplan` (shipped with the pyusb tree).
This root-level shim lets scripts and external tests use
``import labelplan`` when the repository root is on ``sys.path``.
"""

from usb.labelplan import *  # noqa: F401,F403
from usb.labelplan import __all__

__all__ = __all__
