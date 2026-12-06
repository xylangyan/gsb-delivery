import gc
import threading
from contextlib import contextmanager

import msgpack

from .util import force_path, FilePath, JSONInputBin, JSONOutputBin
from ._msgpack_numpy import encode_numpy, decode_numpy


class _MsgpackExtensions:
    """API for extending msgpack (de)serialization:

        srsly.msgpack_encoders.register(name, func)
        srsly.msgpack_decoders.register(name, func)

    where `name` is a unique ID and `func` is a callable that accepts a single
    argument:

    - For encoders, the argument is the object to serialize. The callable should
      return a new object (typically a dict) or the original object if the callback
      does not recognize it.
    - For decoders, the argument is the dict to deserialize, as returned by the encoders.
      The callable should return a new object or the original dict if the callback
      does not recognize it.
    """

    __slots__ = ("_ext", "_lock")

    def __init__(self):
        self._ext = {}
        self._lock = threading.Lock()

    def register(self, name, func):
        """Register a custom encoder/decoder function"""
        with self._lock:
            self._ext[name] = func

    def deregister(self, name):
        with self._lock:
            del self._ext[name]

    def _snapshot(self):
        """Copy the registered callbacks in registration order. The lock is
        only held for the copy, never while running any callback."""
        with self._lock:
            return tuple(self._ext.values())

    def _run(self, obj):
        for func in self._snapshot():
            out = func(obj)
            if out is not obj:
                return out
        return obj


class _MsgpackEncoderExtensions(_MsgpackExtensions):
    def _run(self, obj):
        out = super()._run(obj)
        if out is not obj:
            return out

        # Convert subtypes of base types and tuples to lists.
        # Effectively this undoes the strict_types=True option of msgpack.
        # This is needed to support np.float64, which is a subclass of builtin float.
        # Run this last to allow the user to register their own handlers first.

        if isinstance(obj, tuple):
            return list(obj)
        # Note: bool and memoryview can't be subclassed
        # set and frozenset are not supported by msgpack
        for cls in (int, float, list, dict, str, bytes):
            if isinstance(obj, cls):
                return cls(obj)

        return obj


msgpack_encoders = _MsgpackEncoderExtensions()
msgpack_decoders = _MsgpackExtensions()


def encode_complex(obj):
    if isinstance(obj, complex):
        return {b"complex": True, b"data": repr(obj)}
    return obj


def decode_complex(obj):
    if b"complex" in obj:
        return complex(obj[b"data"])
    return obj


msgpack_encoders.register("numpy", func=encode_numpy)
msgpack_decoders.register("numpy", func=decode_numpy)
# Note: np.complex128 is a subclass of built-in complex, so
# encode_complex must be registered after encode_numpy.
msgpack_encoders.register("complex", func=encode_complex)
msgpack_decoders.register("complex", func=decode_complex)


class _DecodeGcGuard:
    """Process-wide reference-counted guard for the gc state during decoding.

    msgpack-python docs suggest disabling gc before unpacking large messages.
    The gc state from before the first decode scope is entered is restored
    only after the last concurrently active scope has exited, whether it
    exits normally or with an error.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._count = 0
        self._was_enabled = True

    def acquire(self):
        with self._lock:
            if self._count == 0:
                self._was_enabled = gc.isenabled()
                gc.disable()
            self._count += 1

    def release(self):
        with self._lock:
            self._count -= 1
            if self._count == 0 and self._was_enabled:
                gc.enable()


_decode_gc = _DecodeGcGuard()
_decode_state = threading.local()


def _make_object_hook(decoders):
    """Build an object hook bound to one fixed, ordered decoder version."""

    def object_hook(obj):
        for func in decoders:
            out = func(obj)
            if out is not obj:
                return out
        return obj

    return object_hook


@contextmanager
def _decode_scope():
    """Scope for decoding one msgpack input (from bytes or file).

    The decoder version is fixed when the scope is entered and shared by all
    objects decoded within it, so a registry change mid-decode never mixes
    two versions in one document. A scope entered while another decode is in
    progress on the same thread (e.g. a decoder callback that decodes another
    document) reuses the enclosing scope's version, while a scope entered on
    a different thread sees the current registry. Registration and decoding
    never block on each other's locks while callbacks are running.
    """
    _decode_gc.acquire()
    try:
        decoders = getattr(_decode_state, "decoders", None)
        if decoders is None:
            decoders = msgpack_decoders._snapshot()
            _decode_state.decoders = decoders
            owns_decoders = True
        else:
            owns_decoders = False
        try:
            yield _make_object_hook(decoders)
        finally:
            if owns_decoders:
                _decode_state.decoders = None
    finally:
        _decode_gc.release()


def msgpack_dumps(data: JSONInputBin) -> bytes:
    """Serialize an object to a msgpack byte string.

    data: The data to serialize.
    RETURNS (bytes): The serialized bytes.
    """
    return msgpack.dumps(
        data,
        # strict_types is False for everything except np.float64
        # and np.complex128 (see above)
        strict_types=True,
        default=msgpack_encoders._run,
    )


def msgpack_loads(data: bytes, use_list: bool = True) -> JSONOutputBin:
    """Deserialize msgpack bytes to a Python object.

    data (bytes): The data to deserialize.
    use_list (bool): Don't use tuples instead of lists. Can make
        deserialization slower.
    RETURNS: The deserialized Python object.
    """
    with _decode_scope() as object_hook:
        return msgpack.loads(
            data, raw=False, use_list=use_list, object_hook=object_hook
        )


def write_msgpack(path: FilePath, data: JSONInputBin) -> None:
    """Create a msgpack file and dump contents.

    location (FilePath): The file path.
    data (FilePath): The data to serialize.
    """
    file_path = force_path(path, require_exists=False)
    with file_path.open("wb") as f:
        msgpack.dump(data, f, strict_types=True, default=msgpack_encoders._run)


def read_msgpack(path: FilePath, use_list: bool = True) -> JSONOutputBin:
    """Load a msgpack file.

    location (FilePath): The file path.
    use_list (bool): Don't use tuples instead of lists. Can make
        deserialization slower.
    RETURNS (JSONOutputBin): The loaded and deserialized content.
    """
    file_path = force_path(path)
    with file_path.open("rb") as f, _decode_scope() as object_hook:
        return msgpack.load(
            f, raw=False, use_list=use_list, object_hook=object_hook
        )
