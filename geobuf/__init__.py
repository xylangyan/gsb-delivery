from .encode import Encoder
from .decode import Decoder
from .patch import (
    PatchConflictError,
    PatchError,
    PatchResult,
    PatchSession,
    apply_orders,
    build_plan,
    inspect_package,
    load_batches,
    verify_receipt,
)

__version__ = '2.0.1'

__all__ = [
    'Encoder', 'Decoder', 'encode', 'decode',
    'PatchError', 'PatchConflictError', 'PatchResult', 'PatchSession',
    'apply_orders', 'build_plan', 'inspect_package', 'load_batches',
    'verify_receipt',
]


def encode(*args):
    return Encoder().encode(*args)


def decode(*args):
    return Decoder().decode(*args)
