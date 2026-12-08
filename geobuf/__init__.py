from .encode import Encoder, CoordinateOverflowError
from .decode import Decoder
from .atlas import (AtlasVerifier, Issue, PrecisionConflictError, Report,
                    VerifyReport, analyze, check_markers, select_precision)

__version__ = '2.0.1'


def encode(*args):
    return Encoder().encode(*args)


def decode(*args):
    return Decoder().decode(*args)
