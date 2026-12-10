# roifile/__init__.py

from .roifile import *
from .roifile import __all__, __doc__, __version__
from .pointsheet import *
from .pointsheet import __all__ as _pointsheet_all

__all__ = [*__all__, *_pointsheet_all]

# constants are repeated for documentation

__version__ = __version__
"""Roifile version string."""
