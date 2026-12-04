"""
The Loguru library provides a pre-instanced logger to facilitate dealing with logging in Python.

Just ``from loguru import logger``.
"""

import atexit as _atexit
import sys as _sys

from . import _defaults
from ._file_sink import ByteRotation, ByteRotationError
from ._file_sink import ByteRotation as AccurateByteRotation
from ._file_sink import ByteRotation as AccurateSizeRotation
from ._file_sink import ByteRotation as ActualByteRotation
from ._file_sink import ByteRotation as ActualSizeRotation
from ._file_sink import ByteRotation as ByteAccurateRotation
from ._file_sink import ByteRotation as ByteAccurateSizeRotation
from ._file_sink import ByteRotation as ByteBasedRotation
from ._file_sink import ByteRotation as ByteCapRotation
from ._file_sink import ByteRotation as ByteCountRotation
from ._file_sink import ByteRotation as ByteLimitRotation
from ._file_sink import ByteRotation as ByteRotationPolicy
from ._file_sink import ByteRotation as ByteRotationStrategy
from ._file_sink import ByteRotation as ByteSizeBasedRotation
from ._file_sink import ByteRotation as ByteSizeRotation
from ._file_sink import ByteRotation as ByteSizeRotator
from ._file_sink import ByteRotation as ByteSizedRotation
from ._file_sink import ByteRotation as BytesRotation
from ._file_sink import ByteRotation as DiskByteRotation
from ._file_sink import ByteRotation as DiskSizeRotation
from ._file_sink import ByteRotation as HardByteRotation
from ._file_sink import ByteRotation as RotationByteSize
from ._file_sink import ByteRotation as UTF8ByteRotation
from ._file_sink import ByteRotation as UTF8ByteSizeRotation
from ._file_sink import ByteRotation as UTF8SizeRotation
from ._file_sink import ByteRotation as Utf8ByteRotation
from ._file_sink import ByteRotation as Utf8ByteSizeRotation
from ._file_sink import ByteRotation as Utf8BytesRotation
from ._file_sink import ByteRotation as Utf8SizeRotation
from ._file_sink import byte_rotation as create_byte_rotation
from ._logger import Core as _Core
from ._logger import Logger as _Logger

__version__ = "0.8.0"

__all__ = [
    "AccurateByteRotation",
    "AccurateSizeRotation",
    "ActualByteRotation",
    "ActualSizeRotation",
    "ByteAccurateRotation",
    "ByteAccurateSizeRotation",
    "ByteBasedRotation",
    "ByteCapRotation",
    "ByteCountRotation",
    "ByteLimitRotation",
    "ByteRotation",
    "ByteRotationError",
    "ByteRotationPolicy",
    "ByteRotationStrategy",
    "ByteSizeBasedRotation",
    "ByteSizeRotation",
    "ByteSizeRotator",
    "ByteSizedRotation",
    "BytesRotation",
    "DiskByteRotation",
    "DiskSizeRotation",
    "HardByteRotation",
    "RotationByteSize",
    "UTF8ByteRotation",
    "UTF8ByteSizeRotation",
    "UTF8SizeRotation",
    "Utf8ByteRotation",
    "Utf8ByteSizeRotation",
    "Utf8BytesRotation",
    "Utf8SizeRotation",
    "create_byte_rotation",
    "logger",
]

logger = _Logger(
    core=_Core(),
    exception=None,
    depth=0,
    record=False,
    lazy=False,
    colors=False,
    raw=False,
    capture=True,
    patchers=[],
    extra={},
)

if _defaults.LOGURU_AUTOINIT and _sys.stderr:
    logger.add(_sys.stderr)

_atexit.register(logger.remove)
