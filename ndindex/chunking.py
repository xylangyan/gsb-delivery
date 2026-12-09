from collections.abc import Sequence
from itertools import chain, product

from .ndindex import ImmutableObject, operator_index, ndindex
from .tuple import Tuple
from .slice import Slice
from .integer import Integer
from .integerarray import IntegerArray
from .newaxis import Newaxis
from .shapetools import asshape
from .subindex_helpers import ceiling
from ._crt import prod

def _neg_slice_iter(s, n, axis_len):
    """
    Yield chunk numbers touched by a reversed (`step < 0`) slice on an axis of
    length `axis_len`, chunked by `n`.

    The chunks are yielded in the order the slice visits them, i.e., from the
    highest position downwards. If the slice's step is larger than the chunk
    size, a chunk may be visited more than once non-consecutively; those
    repeats are yielded only once, in the order of their first visit. Every
    touched chunk is yielded exactly once.
    """
    reduced = s.reduce(axis_len)
    start, stop, step = reduced.args
    length = len(reduced)
    if length == 0:
        return
    if step <= -n:
        # The step skips at least a whole chunk, so no chunk is repeated.
        for k in range(length):
            yield (start + k*step)//n
        return
    # Keep at most one entry per touched chunk. This is bounded by the number
    # of chunks on this axis, not by the number of elements.
    chunks = []
    seen = set()
    for k in range(length):
        chunk = (start + k*step)//n
        if chunk not in seen:
            seen.add(chunk)
            chunks.append(chunk)
    yield from chunks

class ChunkSize(ImmutableObject, Sequence):
    """
    Represents a chunk size tuple.

    A chunk size is a tuple of length n where each element is either a
    positive integer or `None`. It represents a chunking of an array with n
    dimensions, where each corresponding dimension is chunked by the
    corresponding chunk size, or not chunked for `None` (note, `None` chunks
    are currently not yet implemented).

    For example, given a 3 dimensional chunk size of `(20, 20, None)` and an
    array of shape `(40, 30, 10)`, the array would be split into four chunks,
    corresponding to the indices `0:20,0:20,:`, `0:20,20:30,:`,
    `20:40,0:20,:`, and `20:40,20:30,:`. Note that the size of a chunk may be
    less than the total chunk size if the array shape is not a multiple of the
    chunk size in a given dimension.

    `ChunkSize` behaves like a `tuple`. For example, `chunk_size[0]` gives the
    first chunk dimension, and `len(chunk_size)` gives the number of
    dimensions of a chunk. Also, the input to ChunkSize should be a tuple,
    just as with the `tuple` constructor, even for single dimensional chunk
    sizes.

    >>> from ndindex import ChunkSize
    >>> ChunkSize((20, 30, 40))
    ChunkSize((20, 30, 40))
    >>> ChunkSize((2**12,))
    ChunkSize((4096,))

    """
    def _typecheck(self, chunk_size):
        # TODO: Also accept ChunkSize(1, 2, 3)?
        if isinstance(chunk_size, Tuple):
            raise TypeError("Tuple is not a valid input to ChunkSize. Use tuple instead.")
        args = []
        for i in chunk_size:
            if i is None:
                raise NotImplementedError("None in chunks is not supported yet")
                # args.append(i)
            else:
                try:
                    i = operator_index(i)
                except TypeError:
                    raise TypeError("Chunks must be positive integers or None")
                if i <= 0:
                    raise ValueError("Chunks must be positive integers")
                args.append(i)
        return (tuple(args),)

    def __hash__(self):
        return hash(self.args[0])

    # Methods for collections.abc.Sequence to make ChunkSize act like a tuple
    def __getitem__(self, *args):
        return self.args[0].__getitem__(*args)

    def __len__(self):
        return len(self.args[0])

    def num_chunks(self, shape):
        """
        Give the number of chunks for the given `shape`.

        This is the same as `len(list(self.indices(shape)))`, but much faster.
        `shape` must have the same number of dimensions as `self`.

        >>> from ndindex import ChunkSize
        >>> chunk_size = ChunkSize((10, 10, 10))
        >>> shape = (10000, 10000, 10000)
        >>> # len(list(chunk_size.indices(shape))) would be very slow, as
        >>> # would have to iterate all 1 billion chunks
        >>> chunk_size.num_chunks(shape)
        1000000000

        See Also
        ========

        ChunkSize.indices

        """
        shape = asshape(shape)
        d = [ceiling(i, c) for i, c in zip(shape, self)]
        if 0 in d:
            return 1
        return prod(d)

    def indices(self, shape):
        """
        Yield a set of ndindex indices for the chunks on an array of shape `shape`.

        `shape` should have the same number of dimensions as `self`. If the
        shape is not a multiple of the chunk size, some chunks will be
        truncated, so that :any:`len(idx.args[i]) <ndindex.Slice.__len__>` can
        be used to get the size of an indexed axis.

        For example, if `a` has shape `(10, 19)` and is chunked into chunks
        of shape `(5, 5)`:

        >>> from ndindex import ChunkSize
        >>> chunk_size = ChunkSize((5, 5))
        >>> for idx in chunk_size.indices((10, 19)):
        ...     print(idx)
        Tuple(slice(0, 5, 1), slice(0, 5, 1))
        Tuple(slice(0, 5, 1), slice(5, 10, 1))
        Tuple(slice(0, 5, 1), slice(10, 15, 1))
        Tuple(slice(0, 5, 1), slice(15, 19, 1))
        Tuple(slice(5, 10, 1), slice(0, 5, 1))
        Tuple(slice(5, 10, 1), slice(5, 10, 1))
        Tuple(slice(5, 10, 1), slice(10, 15, 1))
        Tuple(slice(5, 10, 1), slice(15, 19, 1))

        See Also
        ========

        ChunkSize.num_chunks

        """
        shape = asshape(shape)

        if len(shape) != len(self):
            raise ValueError("chunks dimensions must equal the array dimensions")
        d = [ceiling(i, c) for i, c in zip(shape, self)]
        if 0 in d:
            yield Tuple(*[Slice(0, bool(i)*chunk_size, 1) for i, chunk_size in zip(d, self)]).expand(shape)
        for p in product(*[range(i) for i in d]):
            # p = (0, 0, 0), (0, 0, 1), ...
            yield Tuple(*[Slice(chunk_size*i, min(chunk_size*(i + 1), n), 1)
                          for n, chunk_size, i in zip(shape, self, p)])

    def as_subchunks(self, idx, shape, *, _force_slow=None):
        """
        Split an index `idx` on an array of shape `shape` into subchunk indices.

        Yields indices `c`, where `c` is an index for the chunk that
        should be sliced. Only those `c` for which `idx` includes at least one
        element are yielded.

        That is to say, for each `c` index yielded, `a[c][idx.as_subindex(c)]`
        will give those elements of `a[idx]` that are part of the `c` chunk,
        and together they give all the elements of `a[idx]`. See also the
        docstring of :meth:`~ndindex.NDIndex.as_subindex`.

        This method is roughly equivalent to

        .. code:: python

           def as_subchunks(self, idx, shape):
               for c in self.indices(shape):
                   try:
                       index = idx.as_subindex(c)
                   except ValueError:
                       # as_subindex raises ValueError in some cases when the
                       # indices do not intersect (see the docstring of
                       # as_subindex())
                       continue

                   if not index.isempty(self):
                       # Yield those c for which idx.as_subindex(c) is nonempty
                       yield c

        except it is more efficient.

        >>> from ndindex import ChunkSize, Tuple
        >>> idx = Tuple(slice(5, 15), 0)
        >>> shape = (20, 20)
        >>> chunk_size = ChunkSize((10, 10))
        >>> for c in chunk_size.as_subchunks(idx, shape):
        ...     print(c)
        ...     print('    ', idx.as_subindex(c))
        Tuple(slice(0, 10, 1), slice(0, 10, 1))
            Tuple(slice(5, 10, 1), 0)
        Tuple(slice(10, 20, 1), slice(0, 10, 1))
            Tuple(slice(0, 5, 1), 0)

        See Also
        ========

        ndindex.NDIndex.as_subindex
        num_subchunks

        """
        shape = asshape(shape)
        if len(shape) != len(self):
            raise ValueError("chunks dimensions must equal the array dimensions")

        if 0 in shape:
            return
        idx = ndindex(idx).expand(shape)

        # The slow naive fallback is kept here for testing purposes and to support
        # indices that aren't supported in the fast way yet below.
        def _fallback():
            if _force_slow is False: # pragma: no cover
                raise RuntimeError("as_subchunks() attempted fallback with _force_slow=False")
            for c in self.indices(shape):
                try:
                    index = idx.as_subindex(c)
                except ValueError:
                    continue

                if not index.isempty(self):
                    yield c
            return

        if _force_slow:
            yield from _fallback()
            return

        if idx.isempty(shape):
            return

        if self == ():
            yield Tuple()
            return

        iters = []
        idx_args = iter(idx.args)
        self_ = iter(self)
        axis = 0
        while True:
            try:
                i = next(idx_args)
                if isinstance(i, Newaxis) or i == True:
                    continue
                n = next(self_)
            except StopIteration:
                break
            if isinstance(i, Integer):
                iters.append([i.raw//n])
                axis += 1
            elif isinstance(i, IntegerArray):
                # All arrays will be together after calling expand() (Tuple does not support arrays
                # separated by non-integer indices). Collect them all together
                # at once.
                arrs = []
                while True:
                    try:
                        if isinstance(i, IntegerArray):
                            arrs.append(i.raw.flatten()//n)
                        else:
                            idx_args = chain([i], idx_args)
                            self_ = chain([n], self_)
                            break
                        i = next(idx_args)
                        n = next(self_)
                    except StopIteration:
                        break

                import numpy as np
                a = np.unique(np.stack(arrs), axis=-1)
                def _array_iter(a):
                    for i in range(a.shape[-1]):
                        yield tuple(a[..., i].flat)
                iters.append(_array_iter(a))
                axis += len(arrs)
            elif isinstance(i, Slice) and i.step > 0:
                def _slice_iter(s, n):
                    a, N, m = s.args
                    if m > n:
                        yield from ((a + k*m)//n for k in range(ceiling(N-a, m)))
                    else:
                        yield from range(a//n, ceiling(N, n))
                iters.append(_slice_iter(i, n))
                axis += 1
            elif isinstance(i, Slice) and i.step < 0:
                # A reversed slice visits chunks in decreasing order. Expand
                # the slice against this axis so that every absolute position
                # is known, then walk it backwards (which is the order NumPy
                # visits it). For slices with large steps whose chunks mostly
                # repeat, the set of chunks is walked once, smallest first.
                iters.append(_neg_slice_iter(i, n, shape[axis]))
                axis += 1
            else:
                # Fallback to the naive algorithm. This should currently only
                # happen in cases where the naive as_subindex algorithm will
                # raise NotImplementedError.
                yield from _fallback()
                return # pragma: no cover

        def _flatten(l):
            for element in l:
                if isinstance(element, tuple):
                    yield from element
                else:
                    yield element

        def _indices(iters):
            for _p in product(*iters):
                p = _flatten(_p)
                # p = (0, 0, 0), (0, 0, 1), ...
                yield Tuple(*[Slice(chunk_size*i, min(chunk_size*(i + 1), n), 1)
                          for n, chunk_size, i in zip(shape, self, p)])

        for c in _indices(iters):
            # Empty indices should be impossible by the construction of the
            # iterators above.
            yield c

    def num_subchunks(self, idx, shape):
        """
        Give the number of chunks indexed by `idx` on an array of shape
        `shape`.

        This is equivalent to `len(list(self.as_subindex(idx, shape)))`, but
        more efficient.

        >>> from ndindex import ChunkSize, Tuple
        >>> idx = Tuple(slice(5, 15), 0)
        >>> shape = (20, 20)
        >>> chunk_size = ChunkSize((10, 10))
        >>> chunk_size.num_subchunks(idx, shape)
        2

        See Also
        ========

        ndindex.NDIndex.as_subindex
        num_subchunks

        """
        shape = asshape(shape)
        if len(shape) != len(self):
            raise ValueError("chunks dimensions must equal the array dimensions")

        idx = ndindex(idx).expand(shape)

        if 0 in shape:
            return 0

        if idx.isempty(shape):
            return 0

        if self == ():
            return 1

        idx_args = iter(idx.args)
        self_ = iter(self)
        res = 1
        axis = 0
        while True:
            try:
                i = next(idx_args)
                if isinstance(i, Newaxis) or i == True:
                    continue
                n = next(self_)
            except StopIteration:
                break
            if isinstance(i, Integer):
                axis += 1
                continue
            elif isinstance(i, IntegerArray):
                arrs = []
                # see as_subchunks
                while True:
                    try:
                        if isinstance(i, IntegerArray):
                            arrs.append(i.raw.flatten()//n)
                        else:
                            idx_args = chain([i], idx_args)
                            self_ = chain([n], self_)
                            break
                        i = next(idx_args)
                        n = next(self_)
                    except StopIteration:
                        break

                import numpy as np
                res *= np.unique(np.stack(arrs), axis=-1).shape[-1]
                axis += len(arrs)
            elif isinstance(i, Slice):
                if i.step < 0:
                    reduced = i.reduce(shape[axis])
                    axis += 1
                    if len(reduced) == 0:
                        res *= 0
                    elif reduced.step <= -n:
                        res *= len(reduced)
                    else:
                        start = reduced.start
                        stop = start + (len(reduced) - 1)*reduced.step
                        res *= (start//n - (stop//n) + 1)
                else:
                    a, N, m = i.args
                    if m > n:
                        res *= ceiling(N-a, m)
                    else:
                        res *= ceiling(N, n) - a//n
                    axis += 1
            else:
                raise NotImplementedError(f"num_subchunks() is not implemented for {type(i).__name__}")

        return res

    def containing_block(self, idx, shape):
        """
        Compute the index for the smallest contiguous block of chunks that
        contains `idx` on an array of shape `shape`.

        A block is a subset of an array that is contiguous in all dimensions
        and is aligned along the chunk size. A block index is always of the
        form `(Slice(k1, m1), Slice(k2, m2), …, Slice(kn, mn))` where `n` is
        the number of dimensions in the chunk size, and the `ki` and `mi` are
        multiples of the corresponding chunk dimension (the `mi` may be
        truncated to the shape).

        For example, given a chunk size of `(10, 15)`, an example block might
        be `(Slice(0, 20), Slice(30, 45))`. Such a block would be the smallest
        block that contains the index `(Slice(0, 12), 40)`, for example.

        >>> from ndindex import ChunkSize
        >>> chunk_size = ChunkSize((10, 15))
        >>> idx = (slice(0, 12), 40)
        >>> shape = (100, 100)
        >>> block = chunk_size.containing_block(idx, shape)
        >>> block
        Tuple(slice(0, 20, 1), slice(30, 45, 1))

        The method :meth:`as_subchunks` can be used on the block to determine
        which chunks are contained in it, and :meth:`num_subchunks` to
        determine how many:

        >>> chunk_size.num_subchunks(block, shape)
        2
        >>> for c in chunk_size.as_subchunks(block, shape):
        ...     print(c)
        Tuple(slice(0, 10, 1), slice(30, 45, 1))
        Tuple(slice(10, 20, 1), slice(30, 45, 1))

        In this example, `chunk_size.as_subchunk(block, shape)` and
        `chunk_size.as_subchunks(idx, shape)` are the same, but in general, a
        block may overlap with more chunks than the original index because the
        block is contiguous.

        """
        shape = asshape(shape)
        if len(shape) != len(self):
            raise ValueError("chunks dimensions must equal the array dimensions")
        idx = ndindex(idx).expand(shape)

        idx_args = iter(idx.args)
        self_ = iter(self)
        res = []
        axis = 0

        if False in idx.args:
            return Tuple(*[slice(0, 0, 1) for i in range(len(shape))])

        while True:
            try:
                i = next(idx_args)
                if isinstance(i, Newaxis) or i == True:
                    continue
                n = next(self_)
            except StopIteration:
                break
            if isinstance(i, Integer):
                chunk_n = i.raw//n
                res.append(Slice(chunk_n*n, (chunk_n + 1)*n))
                axis += 1
            elif isinstance(i, IntegerArray):
                import numpy as np

                if i.size == 0:
                    res.append(Slice(0, 0))
                    axis += 1
                    continue
                m = np.min(i.array)
                M = np.max(i.array)
                res.append(Slice(m//n*n, (M//n + 1)*n))
                axis += 1
            elif isinstance(i, Slice):
                if i.step < 0:
                    # The smallest contiguous block is between the first and
                    # last positions the reversed slice visits.
                    reduced = i.reduce(shape[axis])
                    if len(reduced) == 0:
                        res.append(Slice(0, 0))
                    else:
                        first = reduced.start
                        last = first + (len(reduced) - 1)*reduced.step
                        res.append(Slice(last//n*n,
                                         (first//n + 1)*n))
                else:
                    res.append(Slice(i.start - (i.start % n), ceiling(i.stop, n)*n))
                axis += 1
            else:
                raise NotImplementedError(f"containing_block() is not implemented for {type(i).__name__}")

        return Tuple(*res).expand(shape)
