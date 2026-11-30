"""Hand-written parsers in the style emitted by the Kaitai Struct compiler.

There is no ksc available in this offline environment, so the classes here
follow the exact structure of ksc-generated Python: each type keeps
``_io``/``_parent``/``_root`` and implements ``_read()`` against the committed
``kaitaistruct`` runtime. Two views read the same bytes:

* :class:`GaugeRoll` / :class:`Cell` read whole ``u1`` cells (header view).
* :class:`NibblePair` splits a cell into two 4-bit big-endian fields
  (calibration view).
* :class:`FixedSubstreamView` opens a fixed window on a parent stream through
  the runtime ``SubIO`` and registers itself as a child stream with a
  ``WriteBackHandler``, i.e. the existing write-back topology.
"""

from io import BytesIO

from kaitaistruct import KaitaiStream, KaitaiStruct, SubIO


class Cell(KaitaiStruct):
    """One roll byte read as ``u1`` (header view)."""

    def __init__(self, _io, _parent=None, _root=None, index=None):
        super().__init__(_io)
        self._parent = _parent
        self._root = _root
        self.index = index
        self._read()

    def _read(self):
        self.value = self._io.read_u1()
        return self


class NibblePair(KaitaiStruct):
    """One roll byte read as two 4-bit big-endian fields (calibration view)."""

    def __init__(self, _io, _parent=None, _root=None, index=None):
        super().__init__(_io)
        self._parent = _parent
        self._root = _root
        self.index = index
        self._read()

    def _read(self):
        self.high = self._io.read_bits_int_be(4)
        self.low = self._io.read_bits_int_be(4)
        return self


class GaugeRoll(KaitaiStruct):
    """Flat in-memory roll parsed as a sequence of ``u1`` cells."""

    def __init__(self, _io, _parent=None, _root=None):
        super().__init__(_io)
        self._parent = _parent
        self._root = _root if _root is not None else self
        self._read()

    @classmethod
    def from_bytes(cls, buf):
        return cls(KaitaiStream(BytesIO(buf)))

    def _read(self):
        self.cells = []
        index = 0
        while not self._io.is_eof():
            self.cells.append(Cell(self._io, self, self._root, index))
            index += 1
        return self

    def byte_at(self, index):
        return self.cells[index].value

    def to_bytes(self):
        return self._io.to_byte_array()

    def nibbles_at(self, index):
        """Re-read one cell through the calibration view."""
        self._io.seek(index)
        pair = NibblePair(self._io, self, self._root, index)
        self._io.seek(0)
        return pair


class FixedSubstreamView(KaitaiStruct):
    """Fixed-length window over a parent Kaitai struct's stream.

    The window is a runtime ``SubIO``; the new stream is registered as a child
    of the enclosing stream exactly like ksc-generated code does, so nested
    views form the same parent/child write-back chain.
    """

    def __init__(self, parent_struct, parent_start, length, _root=None):
        self.parent_struct = parent_struct
        self.parent_start = parent_start
        self.length = length
        sub_io = SubIO(parent_struct._io._io, parent_start, length)
        io = KaitaiStream(sub_io)
        super().__init__(io)
        self._parent = parent_struct
        self._root = _root if _root is not None else parent_struct._root
        parent_struct._io.add_child_stream(io)
        self._read()

    def _read(self):
        self.cells = []
        for index in range(self.length):
            self.cells.append(Cell(self._io, self, self._root, index))
        return self

    def byte_at(self, local_pos):
        return self.cells[local_pos].value

    def nibbles_at(self, local_pos):
        self._io.seek(local_pos)
        pair = NibblePair(self._io, self, self._root, local_pos)
        self._io.seek(0)
        return pair

    def to_bytes(self):
        return self._io.to_byte_array()
