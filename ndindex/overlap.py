"""
Preview overlapping writes to a chunked array.

This module implements :func:`preview_writes`, which takes a batch of
indices ("sheets") that would each be used as the left-hand side of an
assignment on the same chunked array and reports, at cell granularity, which
writes really land on the same element and which write ultimately wins.

The existing :meth:`~.ChunkSize.as_subchunks` machinery works at chunk
granularity. Two indices may both touch a chunk without touching the same
element, so treating a shared chunk as a conflict produces false positives.
Conversely, the *last* write to an element is the one that survives, and a
chunk-only preview cannot report that. This module resolves both issues by
tracking the actual occurrence order of the selected elements.
"""
from collections.abc import Mapping

from .chunking import ChunkSize
from .ndindex import ndindex
from .shapetools import asshape

__all__ = ['preview_writes', 'WritePreview', 'SheetResult', 'CellConflict',
           'Occurrence', 'MemoryLimitExceeded']

#: The default cap on the memory used to track occurrences (64 MiB).
DEFAULT_MEMORY_LIMIT = 64 * 1024 * 1024

# Conservative estimates (in bytes) used to enforce the memory limit without
# having to materialize the tracked objects to measure them. These are
# deliberately generous: the measured peak stays below these rates for small
# tuples of Python ints.
_OCCURRENCE_BYTES = 480
_CELL_BYTES = 260
_CHUNK_BYTES = 260


class _EmptySelection(Exception):
    """Internal sentinel for an index whose selection is empty."""


class MemoryLimitExceeded(MemoryError):
    """
    Raised when tracking the occurrences would exceed the memory limit.

    This is a subclass of `MemoryError` so it can be handled like any other
    out-of-memory condition. The preview is deliberately sparse: it never
    allocates the full array. If an index selects more elements than the
    memory limit allows, this exception is raised instead of silently using
    an unbounded amount of memory.
    """


def _cell(selected):
    """Convert an integer or tuple index for a single element to a coordinate."""
    # A top-level Integer yields raw ints in .args, while a Tuple yields
    # ndindex Integer objects, so accept either.
    return tuple(int(getattr(i, 'raw', i)) for i in selected.args)


def _chunk_of(cell, chunk_size):
    return tuple(i // n for i, n in zip(cell, chunk_size))


class Occurrence:
    """
    A single write of a single element.

    Each position selected by an index corresponds to one occurrence. The
    occurrences of all sheets are numbered in the order NumPy would visit
    them: sheets in input order, and the positions within a sheet in the
    order of that sheet's result (the order NumPy uses when an index repeats
    an element). For ordinary slices and integer arrays this is C order; a
    reversed slice is visited from the end of the axis. `serial` is this
    global, zero-based "original occurrence sequence number".

    `final` is the occurrence that ultimately survives at the same cell (it
    may be `self`). `survives` is true when this occurrence is the final
    writer of its cell.

    Attributes
    ==========

    serial : int
        Global occurrence number, in write order.
    sheet : object
        Name of the sheet this occurrence belongs to.
    position : int
        Position of this occurrence within its sheet, in C order.
    cell : tuple of int
        Coordinate of the element that is written.
    chunk : tuple of int
        Chunk that contains `cell`.
    final : Occurrence
        The occurrence that finally writes `cell`.

    See Also
    ========

    preview_writes
    CellConflict
    """
    __slots__ = ('serial', 'sheet', 'position', 'cell', 'chunk', 'final')

    def __init__(self, serial, sheet, position, cell, chunk):
        self.serial = serial
        self.sheet = sheet
        self.position = position
        self.cell = cell
        self.chunk = chunk
        self.final = self

    @property
    def survives(self):
        """Whether this occurrence is the last write to `cell`."""
        return self.final is self

    @property
    def overwritten_by(self):
        """
        The occurrence that ultimately overwrites this one, or `None`.

        If several later writes land on the same cell, this is the last one,
        since that is the write whose value survives.
        """
        return None if self.survives else self.final

    def __repr__(self):
        return (f"Occurrence(serial={self.serial}, sheet={self.sheet!r}, "
                f"cell={self.cell!r})")


class CellConflict:
    """
    Two or more occurrences that write the same element.

    `occurrences` are in occurrence (write) order, so the last one is the
    final writer. `kind` is ``'cross-sheet'`` if the occurrences come from
    more than one sheet, and ``'within-sheet'`` if a single sheet writes the
    same element more than once (for example, because of repeated entries in
    an integer array index).

    Attributes
    ==========

    cell : tuple of int
        Coordinate of the overlapping element.
    chunk : tuple of int
        Chunk containing `cell`.
    occurrences : tuple of Occurrence
        All writes to `cell`, in occurrence order.
    final : Occurrence
        The last of `occurrences`, i.e., the write that survives.

    See Also
    ========

    preview_writes
    Occurrence
    """
    __slots__ = ('cell', 'chunk', 'occurrences')

    def __init__(self, cell, chunk, occurrences):
        self.cell = cell
        self.chunk = chunk
        self.occurrences = tuple(occurrences)

    @property
    def final(self):
        """The occurrence that finally writes `cell`."""
        return self.occurrences[-1]

    @property
    def serials(self):
        """The occurrence numbers of all writes to `cell`, in order."""
        return tuple(i.serial for i in self.occurrences)

    @property
    def kind(self):
        """``'cross-sheet'`` or ``'within-sheet'``."""
        if len({i.sheet for i in self.occurrences}) > 1:
            return 'cross-sheet'
        return 'within-sheet'

    @property
    def overridden(self):
        """All occurrences except the final one, in occurrence order."""
        return self.occurrences[:-1]

    def __repr__(self):
        return (f"CellConflict(cell={self.cell!r}, chunk={self.chunk!r}, "
                f"serials={self.serials!r}, kind={self.kind!r})")


class SheetResult:
    """
    The outcome of evaluating one sheet (one index in the input batch).

    `status` is one of:

    - ``'ok'``: the index selects at least one element.
    - ``'empty'``: the index is valid but selects no elements. `occurrences`
      is empty.
    - ``'error'``: the index could not be evaluated (for example, because
      array indices could not be broadcast together). `error` holds the
      exception, and `occurrences` is empty.

    Failures are recorded rather than raised so that a batch containing one
    bad sheet still produces a verifiable result for every sheet.

    Attributes
    ==========

    name : object
        The sheet name (the mapping key, or the position in a sequence).
    index : object
        The original index passed for this sheet.
    status : str
        ``'ok'``, ``'empty'``, or ``'error'``.
    error : exception or None
        The exception for an ``'error'`` sheet.
    occurrences : tuple of Occurrence
        The writes contributed by this sheet.
    """
    __slots__ = ('name', 'index', 'status', 'error', 'occurrences')

    def __init__(self, name, index, status, error, occurrences):
        self.name = name
        self.index = index
        self.status = status
        self.error = error
        self.occurrences = tuple(occurrences)

    @property
    def count(self):
        """The number of elements written by this sheet."""
        return len(self.occurrences)

    @property
    def chunks(self):
        """The chunks touched by this sheet."""
        return frozenset(i.chunk for i in self.occurrences)

    @property
    def final_occurrences(self):
        """The occurrences of this sheet that are not overwritten."""
        return tuple(i for i in self.occurrences if i.survives)

    def __repr__(self):
        extra = '' if self.error is None else f", error={self.error!r}"
        return (f"SheetResult(name={self.name!r}, status={self.status!r}, "
                f"count={self.count}{extra})")


class WritePreview:
    """
    The result of :func:`preview_writes`.

    This object is a snapshot of a batch of writes. Occurrence numbers and
    final writers are assigned in a single pass over the input, so all
    attributes are consistent with each other.

    Attributes
    ==========

    shape : tuple of int
        The shape of the chunked array.
    chunk_size : ChunkSize
        The chunk size.
    sheets : tuple of SheetResult
        One result per input sheet, in input order.
    occurrences : tuple of Occurrence
        Every element write in occurrence order. All occurrences for a given
        cell are consecutive only if they happen to be consecutive in the
        input; use :meth:`occurrences_at` to look them up.
    conflicts : tuple of CellConflict
        Every cell written more than once, ordered by the occurrence number
        of its final writer.
    final_writers : dict
        Maps a cell coordinate to the `Occurrence` that finally writes it.
        This includes cells written only once. For sparse use, prefer
        :meth:`final_writer`.
    candidate_chunks : frozenset
        Chunks touched by more than one sheet. These are candidates only: a
        chunk may be shared while no element is.
    conflict_chunks : frozenset
        Chunks that contain at least one actual :class:`CellConflict`.
    """
    __slots__ = ('shape', 'chunk_size', 'sheets', 'occurrences', 'conflicts',
                 'final_writers', 'candidate_chunks', 'conflict_chunks',
                 '_by_cell', '_by_sheet')

    def __init__(self, shape, chunk_size, sheets, occurrences, conflicts,
                 final_writers, candidate_chunks, conflict_chunks, by_cell,
                 by_sheet):
        self.shape = shape
        self.chunk_size = chunk_size
        self.sheets = tuple(sheets)
        self.occurrences = tuple(occurrences)
        self.conflicts = tuple(conflicts)
        self.final_writers = final_writers
        self.candidate_chunks = frozenset(candidate_chunks)
        self.conflict_chunks = frozenset(conflict_chunks)
        self._by_cell = by_cell
        self._by_sheet = by_sheet

    def chunk_of(self, cell):
        """
        Return the chunk coordinate that contains `cell`.

        This is a pure arithmetic query: it does not allocate anything
        proportional to the array size.
        """
        cell = tuple(cell)
        if len(cell) != len(self.shape):
            raise ValueError("cell must have one coordinate per array dimension")
        return _chunk_of(cell, self.chunk_size)

    def occurrences_at(self, cell):
        """
        Return all occurrences that write `cell`, in occurrence order.

        Returns an empty tuple if `cell` is never written. This is a
        dictionary lookup, so it is cheap even for very large sparse arrays.
        """
        return self._by_cell.get(tuple(cell), ())

    def final_writer(self, cell):
        """Return the occurrence that finally writes `cell`, or `None`."""
        return self.final_writers.get(tuple(cell))

    def conflict_at(self, cell):
        """Return the :class:`CellConflict` at `cell`, or `None`."""
        occurrences = self.occurrences_at(cell)
        if len(occurrences) < 2:
            return None
        return CellConflict(occurrences[0].cell, occurrences[0].chunk,
                            occurrences)

    def sheet(self, name):
        """Return the :class:`SheetResult` for the sheet named `name`."""
        try:
            return self._by_sheet[name]
        except KeyError:
            raise KeyError(f"no sheet named {name!r}") from None

    def occurrences_for_sheet(self, name):
        """Return all occurrences contributed by the sheet named `name`."""
        return self.sheet(name).occurrences

    @property
    def num_conflicts(self):
        """The number of cells written more than once."""
        return len(self.conflicts)

    def __repr__(self):
        return (f"WritePreview(shape={self.shape!r}, "
                f"chunk_size={tuple(self.chunk_size)!r}, "
                f"sheets={len(self.sheets)}, "
                f"occurrences={len(self.occurrences)}, "
                f"conflicts={len(self.conflicts)})")


class _Budget:
    __slots__ = ('limit', 'occurrences', 'cells', 'chunks')

    def __init__(self, limit):
        self.limit = limit
        self.occurrences = 0
        self.cells = 0
        self.chunks = 0

    @property
    def used(self):
        return (self.occurrences * _OCCURRENCE_BYTES
                + self.cells * _CELL_BYTES
                + self.chunks * _CHUNK_BYTES)

    def check(self):
        if self.limit is not None and self.used > self.limit:
            raise MemoryLimitExceeded(
                f"preview_writes would need more than the memory limit of "
                f"{self.limit} bytes to track {self.occurrences} occurrences "
                f"in {self.cells} cells (estimated {self.used} bytes). Pass "
                f"a larger memory_limit or process the batch in smaller "
                f"pieces.")


def _normalize(writes, names):
    if isinstance(writes, Mapping):
        if names is not None:
            raise TypeError("names cannot be used with a mapping of writes")
        items = list(writes.items())
    else:
        items = list(writes)
        if names is None:
            names = list(range(len(items)))
        else:
            names = list(names)
            if len(names) != len(items):
                raise ValueError("names must have the same length as writes")
        items = list(zip(names, items))
    if len({name for name, _ in items}) != len(items):
        raise ValueError("sheet names must be unique")
    return items


def _is_scalar_boolean(part):
    from .booleanarray import _is_boolean_scalar
    if isinstance(part, bool):
        return True
    try:
        from numpy import bool_ as np_bool
        if isinstance(part, np_bool):
            return True
    except ImportError:  # pragma: no cover
        pass
    return _is_boolean_scalar(part)


def _empty_intp_tuple():
    from numpy import empty, intp
    return (empty((0,), dtype=intp),)


def _normalize_boolean_scalars(raw):
    """
    Rewrite a raw tuple index that mixes scalar booleans with arrays.

    ndindex's Tuple constructor does not accept a scalar boolean (``True`` or
    ``False``) in a tuple that also contains array indices, but NumPy does.
    NumPy's semantics for the coordinates are simple: a scalar ``True`` adds
    a length-1 axis but does not change which elements are selected, and a
    scalar ``False`` makes the selection empty. So ``True`` can be dropped,
    and the presence of ``False`` yields an empty selection.
    """
    if not isinstance(raw, tuple):
        return raw

    scalars = [part for part in raw if _is_scalar_boolean(part)]
    if not scalars:
        return raw

    try:
        ndindex(raw)
    except NotImplementedError:
        pass
    except Exception:
        return raw
    else:
        # The constructor accepts it, so leave it alone.
        return raw

    if any(not bool(ndindex(part).array) for part in scalars):
        # A false scalar creates a length-0 axis. That broadcast errors against
        # a nonempty integer array, but merely selects nothing next to basic
        # or boolean indices.
        from .integerarray import IntegerArray
        integer_arrays = []
        for part in raw:
            if _is_scalar_boolean(part) or part is None or part is Ellipsis:
                continue
            idx_part = ndindex(part)
            if isinstance(idx_part, IntegerArray):
                integer_arrays.append(idx_part)
        if any(i.array.size for i in integer_arrays):
            shapes = [(0,)] + [i.shape for i in integer_arrays]
            raise IndexError(
                "shape mismatch: indexing arrays could not be broadcast "
                "together with shapes " + " ".join(map(str, shapes)))
        return _empty_intp_tuple()

    return tuple(part for part in raw if not _is_scalar_boolean(part))


def preview_writes(shape, chunk_size, writes, *, names=None,
                   memory_limit=DEFAULT_MEMORY_LIMIT):
    """
    Preview writes from several indices onto one chunked array.

    Each element of `writes` is an index that would be used as the left-hand
    side of an assignment (``a[idx] = ...``). The indices are applied in
    input order; within one index, the elements are visited in NumPy's C
    order. The write that happens last to a given element is the one that
    survives, mirroring NumPy's behavior when an index repeats an element.

    The result reports the actual element overlaps, not merely chunks that
    are touched by several sheets. Two sheets can touch the same chunk
    without ever touching the same element; such a chunk is a
    :attr:`WritePreview.candidate_chunks` entry but not a
    :attr:`WritePreview.conflict_chunks` entry.

    Unlike comparing indices with full arrays, this never allocates an array
    of shape `shape`. Tracking is proportional to the number of selected
    occurrences, so it can be used with shapes whose total size is far larger
    than memory. If the selected occurrences exceed `memory_limit` (in
    bytes), :class:`MemoryLimitExceeded` is raised instead of growing without
    bound.

    Invalid indices (for example, array indices that do not broadcast
    together, or advanced indices separated by basic indices, which ndindex
    does not support) do not abort the whole preview. The corresponding
    :class:`SheetResult` has status ``'error'`` and the original exception in
    `.error`, while all other sheets are still evaluated. An index that
    selects nothing has status ``'empty'`` and contributes no occurrences.

    Parameters
    ==========

    shape : tuple of int
        The shape of the array. It may contain very large dimensions.
    chunk_size : ChunkSize or tuple of int
        The chunk size, with one dimension per entry of `shape`.
    writes : sequence or mapping
        Either a sequence of indices (named by position) or a mapping of
        names to indices (named by key), in write order.
    names : sequence, optional
        Names for the sheets when `writes` is a sequence. Defaults to the
        positions in the sequence.
    memory_limit : int or None, optional
        The maximum number of bytes of bookkeeping to use, enforced against
        a deliberately conservative per-occurrence estimate. Defaults to 64
        MiB. Use `None` to disable the limit. The output and running time
        depend on the number of selected elements, never on the total size
        of `shape`.

    Returns
    =======

    WritePreview

    See Also
    ========

    ChunkSize.as_subchunks
    ChunkSize.containing_block

    Examples
    ========

    >>> from ndindex import ChunkSize, preview_writes
    >>> preview = preview_writes((4, 4), ChunkSize((2, 2)), [
    ...     ([0], [1]),
    ...     ([1], [1]),
    ...     ([[0], [0]], [[1], [1]]),
    ... ])
    >>> preview
    WritePreview(shape=(4, 4), chunk_size=(2, 2), sheets=3, occurrences=4, conflicts=1)

    The first sheet writes element ``(0, 1)``, the second writes ``(1, 1)``,
    and the third broadcasts two rows onto the same element ``(0, 1)`` again,
    so the last occurrence wins:

    >>> conflict = preview.conflicts[0]
    >>> conflict
    CellConflict(cell=(0, 1), chunk=(0, 0), serials=(0, 2, 3), kind='cross-sheet')
    >>> conflict.final.serial
    3
    >>> preview.final_writer((0, 1)).serial
    3

    The first sheet is overwritten:

    >>> preview.occurrences[0].survives
    False
    >>> preview.occurrences[0].overwritten_by.serial
    3

    Note that this reports element conflicts, not chunk conflicts. The
    following two sheets both touch chunk ``(0, 1)`` but write different
    elements, so there is no conflict:

    >>> preview = preview_writes((4, 4), ChunkSize((2, 2)), [
    ...     ([0], [2]),
    ...     ([0], [3]),
    ... ])
    >>> preview.candidate_chunks
    frozenset({(0, 1)})
    >>> preview.conflict_chunks
    frozenset()
    >>> preview.conflicts
    ()

    Very large sparse shapes are supported because only selected elements are
    tracked:

    >>> big = preview_writes((10**12, 10**12), (10**6, 10**6), [
    ...     ([10**12 - 1], [10**12 - 5]),
    ...     ([10**12 - 1], [10**12 - 5]),
    ... ])
    >>> big.conflicts[0].cell
    (999999999999, 999999999995)
    >>> big.conflicts[0].chunk
    (999999, 999999)

    """
    shape = asshape(shape)
    if not isinstance(chunk_size, ChunkSize):
        chunk_size = ChunkSize(chunk_size)
    if len(chunk_size) != len(shape):
        raise ValueError("chunks dimensions must equal the array dimensions")

    items = _normalize(writes, names)
    budget = _Budget(memory_limit)

    sheets = []
    occurrences = []
    cell_occurrences = {}
    by_sheet = {}
    chunk_sheets = {}
    serial = 0

    for name, index in items:
        try:
            idx = ndindex(_normalize_boolean_scalars(index))
        except Exception as e:
            sheets.append(SheetResult(name, index, 'error', e, ()))
            continue

        # Buffer a sheet's cells so that an error partway through does not
        # leave partly-committed writes behind.
        cells = []
        try:
            # An empty broadcast (e.g., an empty integer array next to a
            # slice) selects nothing, but iterating selected_indices would
            # still walk the slice's full axis. Detect it first so that
            # sparse queries stay cheap on very large shapes.
            if idx.expand(shape).isempty(shape):
                raise _EmptySelection
            for selected in idx.selected_indices(shape):
                cell = _cell(selected)
                cells.append(cell)
                budget.occurrences += 1
                budget.check()
        except _EmptySelection:
            budget.occurrences -= len(cells)
            sheets.append(SheetResult(name, index, 'empty', None, ()))
            continue
        except MemoryLimitExceeded:
            raise
        except Exception as e:
            # Undo the budget for the buffered occurrences, since they will
            # not be committed.
            budget.occurrences -= len(cells)
            sheets.append(SheetResult(name, index, 'error', e, ()))
            continue

        if not cells:
            sheets.append(SheetResult(name, index, 'empty', None, ()))
            continue

        sheet_occurrences = []
        for position, cell in enumerate(cells):
            chunk = _chunk_of(cell, chunk_size)
            occurrence = Occurrence(serial, name, position, cell, chunk)
            serial += 1
            occurrences.append(occurrence)
            sheet_occurrences.append(occurrence)
            if cell not in cell_occurrences:
                cell_occurrences[cell] = []
                budget.cells += 1
            cell_occurrences[cell].append(occurrence)
            if chunk not in chunk_sheets:
                chunk_sheets[chunk] = set()
                budget.chunks += 1
            chunk_sheets[chunk].add(name)

        sheet = SheetResult(name, index, 'ok', None, sheet_occurrences)
        sheets.append(sheet)
        by_sheet[name] = sheet
        budget.check()

    # Resolve the final writer for every cell. All occurrences of a cell
    # point at the last one, which is the write whose value survives.
    conflicts = []
    final_writers = {}
    conflict_chunks = set()
    for cell, cell_occs in cell_occurrences.items():
        final = cell_occs[-1]
        final_writers[cell] = final
        for occurrence in cell_occs:
            occurrence.final = final
        if len(cell_occs) > 1:
            conflict = CellConflict(cell, final.chunk, cell_occs)
            conflicts.append(conflict)
            conflict_chunks.add(final.chunk)

    # Order conflicts by when they are finally written. This is deterministic
    # regardless of dict iteration order.
    conflicts.sort(key=lambda c: (c.final.serial, c.cell))

    candidate_chunks = {chunk for chunk, names_ in chunk_sheets.items()
                        if len(names_) > 1}

    return WritePreview(shape, chunk_size, sheets, occurrences, conflicts,
                        final_writers, candidate_chunks, conflict_chunks,
                        cell_occurrences, by_sheet)
