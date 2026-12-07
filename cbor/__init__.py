#!python

try:
    # try C library _cbor.so
    from ._cbor import loads, dumps, load, dump
except:
    # fall back to 100% python implementation
    from .cbor import loads, dumps, load, dump

from .cbor import Tag
from .tagmap import TagMapper, ClassTag, UnknownTagException
from .VERSION import __doc__ as __version__
from .backfill import (
    Append, BackfillError, BackfillResult, Catalog, RawCBOR,
    Reservation, ReservationOccurrence, SignedRange,
    TrimDecision, backfill,
)

__all__ = [
    'loads', 'dumps', 'load', 'dump',
    'Tag',
    'TagMapper', 'ClassTag', 'UnknownTagException',
    '__version__',
    'backfill', 'BackfillError', 'BackfillResult', 'Catalog', 'Append',
    'RawCBOR', 'SignedRange', 'Reservation', 'ReservationOccurrence',
    'TrimDecision',
]
