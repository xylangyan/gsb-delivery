# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.

__all__ = (
    "loads",
    "load",
    "TOMLDecodeError",
    "loads_precise",
    "load_precise",
    "PreciseDocument",
    "PreciseDateTime",
    "PreciseLocalDate",
    "PreciseLocalTime",
    "SourceSpan",
    "calibration",
)
__version__ = "2.5.0"  # DO NOT EDIT THIS LINE MANUALLY. LET bump2version UTILITY DO IT

from ._parser import TOMLDecodeError, load, loads
from ._precise import (
    PreciseDateTime,
    PreciseLocalDate,
    PreciseLocalTime,
    SourceSpan,
)
from ._precise_parser import PreciseDocument, load_precise, loads_precise


def __getattr__(name: str):
    # Keep the slot engine optional at import time: ordinary parsing pays
    # nothing for it, but ``tomli.calibration`` remains importable.
    if name == "calibration":
        import importlib

        module = importlib.import_module(".calibration", __name__)
        globals()[name] = module
        return module
    raise AttributeError(name)
