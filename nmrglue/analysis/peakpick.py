"""
Peak picking routines, lineshape parameter guessing, and related functions.
"""

import numpy as np
import scipy.ndimage as ndimage

from .analysisbase import ndwindow_index, valid_pt
from .lineshapes1d import gauss, ls_str2class
from .segmentation import find_all_downward, find_all_upward
from .segmentation import find_all_connected, find_all_nconnected
from .segmentation import peak_positions
from ..fileio import table


def pick(data=None, pthres=None, nthres=None, msep=None, algorithm='connected',
         est_params=True, lineshapes=None, edge=None, diag=False, c_struc=None,
         c_ndil=0, cluster=True, table=True, axis_names=['A', 'Z', 'Y', 'X'],
         chunks=None, shape=None, global_slices=None, origins=None,
         chunk_valid=None, chunk_ids=None):
    """
    Pick (find) peaks in a region of a NMR spectrum.

    Parameters
    ----------
    data : ndarray
        Region of NMR spectrum to pick peaks from.
    pthres : float
        Minimum peak height for positive peaks. None to not detect positive
        peaks.
    nthres : float
        Minimum peak height for negative peaks (typically a negative value).
        None to not detect negative peaks.
    msep : tuple of ints, optional
        N-tuple of minimum peak separations along each axis. Must be provided
        if algorithm is 'thresh' or 'thresh-fast'.
    algorithm : {'thres', thresh-fast', 'downward', 'connected'}, optional
        Peak picking algorithm to use.  Default is 'connected'.
    est_params : bool, optional
        True to perform an estimate of linewidths and amplitude for all peaks
        picked.  False, the default, will return only the peak locations.
    lineshapes : list, optional
        A list of lineshape classes or string shortcuts for each dimension.
        If not specified Gaussian type lineshapes with a FWHM  linewidth
        parameter is assumed in each dimension. This parameter if only used
        if est_params is True.
    edge : tuple of ints, optional
        Tuple to add to peak locations representing the edge of the region.
        None, the default, skips this addition.
    diag : bool, optional
        True to consider diagonal points to be  touching in peak finding
        algorithm and clustering.
    c_struc : ndarray, optional
        Structure element to use when applying dilation on segments before
        applying clustering algorithm. None will apply a default square
        structure with connectivity one will be applied.
    c_ndil : int, optional
        Number of dilations to perform on segments before applying clustering
        algorithm.
    cluster : bool, optional
        True to cluster touching peaks. False does not apply clustering.
    table : bool, optional
        True to return a table. False to return lists.
    axis_names : list. optional
        List of axis names, the last n will be used for column name prefixes
        in table where n is the number of dimensions.
    chunks : iterable, optional
        Iterable of non-overlapping data chunks.  When provided, peak picking
        is performed by :py:func:`pick_chunks` rather than on ``data``.  Each
        chunk may be a ``(data, global_slices)`` tuple, a ``(data, origin)``
        tuple, a mapping with ``data`` and either ``global_slices`` or
        ``origin`` keys, or an object with those attributes.  ``global_slices``
        are slices into the full spectrum.  See :py:func:`pick_chunks`.
    shape : tuple of ints, optional
        Shape of the full spectrum when picking ``chunks``.
    global_slices : iterable of tuples of slices, optional
        Global slices for chunks supplied as bare arrays.
    origins : iterable of tuples of ints, optional
        Global starting indices for chunks supplied as bare arrays.
    chunk_valid : iterable of ndarray, optional
        Boolean arrays marking readable points in each chunk.  Chunks are
        always processed as disconnected from one another except where
        readable, thresholded points touch across a chunk boundary.
    chunk_ids : iterable, optional
        Identifiers reported in the CHUNK column for chunks supplied as bare
        arrays.

    Returns
    -------
    locations : list, returned when table is False
        Peak locations.
    cluster_ids : list, returned when table is False and cluster is True
        Cluster numbers for peaks.
    scales : list, returned when table is False and est_params is True
        Estimated peak scales (linewidths).
    amps : list, returned when table is False and est_params is True
        Estimated peak amplitudes.
    table : recarray, returned when table is True
        Table of request peak parameters.

    Notes
    -----
    When ``chunks`` is used only the ``connected`` algorithm is available.
    Positive and negative regions are found separately using strict
    thresholds and four-neighbor connectivity.  Each returned region contains
    its area, the global coordinate of its extreme point, and the raw value at
    that point.  Regions are connected across chunk boundaries using only the
    points retained along each chunk edge.  Missing chunks and unread points
    are treated as disconnected.

    """
    if chunks is None and data is not None and not hasattr(data, 'shape') \
            and not np.isscalar(data):
        # Allow pick(chunks, ...) in addition to pick(chunks=...).
        chunks = data
        data = None
    if chunks is not None:
        return pick_chunks(
            chunks, pthres=pthres, nthres=nthres, shape=shape,
            global_slices=global_slices, origins=origins,
            chunk_valid=chunk_valid, chunk_ids=chunk_ids, edge=edge,
            axis_names=axis_names, table=table, diag=diag,
            algorithm=algorithm, cluster=cluster)
    if data is None:
        raise ValueError("data must be provided when chunks is None")
    ####################
    # Check parameters #
    ####################
    ndim = len(data.shape)

    # check msep
    if isinstance(msep, int):
        msep = (msep, )
    if algorithm in ['thres', 'thres-fast'] and len(msep) != ndim:
        raise ValueError("msep has incorrect length")

    # check algorithm
    if algorithm not in ['thres', 'thres-fast', 'downward', 'connected']:
        raise ValueError('Invalid algorithm %s' % (algorithm))

    # check  lineshapes
    if est_params:
        # expand None
        if lineshapes is None:
            lineshapes = [gauss() for i in range(ndim)]
        ls_classes = []

        # replace strings
        for l in lineshapes:
            if isinstance(l, str):
                ls_classes.append(ls_str2class(l))
            else:
                ls_classes.append(l)
        # check that all classes have 2 parameters
        for i, ls in enumerate(ls_classes):
            if ls.nparam(10) != 2:
                s = "Lineshape class %i does not have two parameters"
                raise ValueError(s % (i))

        if len(ls_classes) != ndim:
            raise ValueError("Incorrect number of lineshapes")

    if edge is not None and len(edge) != ndim:
        raise ValueError("edge has incorrect length")

    #######################
    # find positive peaks #
    #######################
    if pthres is None:    # no locations
        ploc = []
        pseg = []

    elif est_params is True:  # find locations and segments
        if algorithm == 'thres':
            ploc, pseg = find_all_thres_fast(data, pthres, msep, True)
        elif algorithm == 'thres-fast':
            ploc, pseg = find_all_thres_fast(data, pthres, msep, True)
        elif algorithm == 'downward':
            ploc, pseg = find_all_downward(data, pthres, True, diag)
        elif algorithm == 'connected':
            ploc, pseg = find_all_connected(data, pthres, True, diag)
        else:
            raise ValueError('Invalid algorithm %s' % (algorithm))

    else:   # find only locations
        if algorithm == 'thres':
            ploc = find_all_thres_fast(data, pthres, msep, False)
        elif algorithm == 'thres-fast':
            ploc = find_all_thres_fast(data, pthres, msep, False)
        elif algorithm == 'downward':
            ploc = find_all_downward(data, pthres, False, diag)
        elif algorithm == 'connected':
            ploc = find_all_connected(data, pthres, False, diag)
        else:
            raise ValueError('Invalid algorithm %s' % (algorithm))

    #######################
    # find negative peaks #
    #######################
    if nthres is None:    # no locations
        nloc = []
        nseg = []

    elif est_params is True:  # find locations and segments
        if algorithm == 'thres':
            nloc, nseg = find_all_nthres(data, nthres, msep, True)
        elif algorithm == 'thres-fast':
            nloc, nseg = find_all_nthres_fast(data, nthres, msep, True)
        elif algorithm == 'downward':
            nloc, nseg = find_all_upward(data, nthres, True, diag)
        elif algorithm == 'connected':
            nloc, nseg = find_all_nconnected(data, nthres, True, diag)
        else:
            raise ValueError('Invalid algorithm %s' % (algorithm))

    else:   # find only locations
        if algorithm == 'thres':
            nloc = find_all_nthres(data, nthres, msep, False)
        elif algorithm == 'thres-fast':
            nloc = find_all_nthres_fast(data, nthres, msep, False)
        elif algorithm == 'downward':
            nloc = find_all_upward(data, nthres, False, diag)
        elif algorithm == 'connected':
            nloc = find_all_nconnected(data, nthres, False, diag)
        else:
            raise ValueError('Invalid algorithm %s' % (algorithm))

    # combine the positive and negative peaks
    locations = ploc + nloc

    #########################################################
    # return locations if no parameter estimation requested #
    #########################################################
    if est_params is False:
        if cluster:     # find clusters
            cluster_ids = clusters(data, locations, pthres, nthres, c_struc,
                                   None, c_ndil)
            locations = add_edge(locations, edge)
            if table:
                return pack_table(locations, cluster_ids,
                                  axis_names=axis_names)
            else:
                return locations, cluster_ids
        else:   # Do not determine clusters
            locations = add_edge(locations, edge)
            if table:
                return pack_table(locations, axis_names=axis_names)
            else:
                return locations

    ##################################
    # estimate scales and amplitudes #
    ##################################
    seg_slices = pseg + nseg
    scales = [[]] * len(locations)
    amps = [[]] * len(locations)
    # scales = np.zeros(np.array(locations).shape,dtype=float)
    # amps = np.zeros(len(locations),dtype=float)

    for i, (l, seg_slice) in enumerate(zip(locations, seg_slices)):
        null, scales[i], amps[i] = guess_params_slice(data, l, seg_slice,
                                                      ls_classes)

    ########################################################
    # return locations, scales and amplitudes as requested #
    ########################################################
    if cluster:
        cluster_ids = clusters(data, locations, pthres, nthres, c_struc, None,
                               c_ndil)
        locations = add_edge(locations, edge)
        if table:
            return pack_table(locations, cluster_ids, scales, amps, axis_names)
        else:
            return locations, cluster_ids, scales, amps
    else:
        locations = add_edge(locations, edge)
        if table:
            return pack_table(locations, scales=scales, amps=amps,
                              axis_names=axis_names)
        else:
            return locations, scales, amps


def add_edge(locations, edge):
    """
    Add edge to list of locations, returning a list of edge-added locations
    """
    if edge is None:
        return locations
    return [tuple([i + j for i, j in zip(edge, l)]) for l in locations]


def _slice_shape(sl, data_shape):
    """Return the length selected by a slice and validate it."""
    if len(sl) != len(data_shape):
        raise ValueError("global_slices has incorrect length")
    shape = []
    for s, n in zip(sl, data_shape):
        if not isinstance(s, slice):
            raise TypeError("global_slices must contain slices")
        step = 1 if s.step is None else int(s.step)
        if step == 0:
            raise ValueError("global_slices step cannot be zero")
        if s.start is None:
            if step < 0:
                raise ValueError("reversed global_slices require a start")
            start = 0
        else:
            start = int(s.start)
        if start < 0:
            raise ValueError("global_slices must use non-negative indices")
        if s.stop is None:
            if step < 0:
                raise ValueError("reversed global_slices require a stop")
            stop = start + step * n
        else:
            stop = int(s.stop)
        length = len(range(start, stop, step))
        if length != n:
            raise ValueError("chunk data shape does not match global_slices")
        shape.append(length)
    return tuple(shape)


def _slice_bounds(s, n):
    """Return the global (minimum, maximum) index selected by a slice."""
    step = 1 if s.step is None else int(s.step)
    start = 0 if s.start is None else int(s.start)
    first = start
    last = start + step * (n - 1)
    return (first, last) if first <= last else (last, first)


def _is_slices(obj):
    """True when obj looks like a tuple of slice objects."""
    return (isinstance(obj, (tuple, list)) and len(obj) > 0 and
            all(isinstance(s, slice) for s in obj))


def _is_origin(obj):
    """True when obj looks like a tuple of integer starting indices."""
    if not isinstance(obj, (tuple, list, np.ndarray)):
        return False
    if len(obj) == 0:
        return False
    return all(isinstance(v, (int, np.integer)) for v in obj)


class _ChunkSpec:
    """Normalized description of a single chunk."""

    def __init__(self, data, slices=None, origin=None, valid=None,
                 chunk_id=None):
        self.data = np.asarray(data)
        self.valid = valid
        self.chunk_id = chunk_id
        if slices is not None:
            self.slices = tuple(slices)
            _slice_shape(self.slices, self.data.shape)
        elif origin is not None:
            if len(origin) != self.data.ndim:
                raise ValueError("origin has incorrect length")
            self.slices = tuple(slice(int(o), int(o) + n)
                                for o, n in zip(origin, self.data.shape))
        else:
            raise ValueError("each chunk requires global slices or an origin")
        self.shape = self.data.shape
        steps = []
        for s in self.slices:
            step = 1 if s.step is None else int(s.step)
            steps.append(step)
        self.steps = tuple(steps)
        self.starts = tuple(0 if s.start is None else int(s.start)
                            for s in self.slices)

    def global_coord(self, local):
        """Convert a local index to a global index."""
        return tuple(int(st + step * i)
                     for st, step, i in zip(self.starts, self.steps, local))


def _from_mapping(chunk):
    """Extract chunk fields from a mapping."""
    data = chunk.get('data', chunk.get('array', chunk.get('chunk')))
    slices = chunk.get('global_slices', chunk.get('slices'))
    if slices is None:
        slices = chunk.get('chunk_slices')
    origin = chunk.get('origin', chunk.get('start'))
    if origin is None:
        origin = chunk.get('offset', chunk.get('global_coord'))
    valid = chunk.get('valid', chunk.get('mask'))
    chunk_id = chunk.get('chunk_id', chunk.get('id'))
    if chunk_id is None:
        chunk_id = chunk.get('block')
    return data, slices, origin, valid, chunk_id


def _from_object(chunk):
    """Extract chunk fields from an object with attributes."""
    data = getattr(chunk, 'data', None)
    slices = getattr(chunk, 'global_slices', None)
    if slices is None:
        slices = getattr(chunk, 'slices', getattr(chunk, 'chunk_slices',
                                                   None))
    origin = getattr(chunk, 'origin', getattr(chunk, 'start', None))
    if origin is None:
        origin = getattr(chunk, 'offset', getattr(chunk, 'global_coord',
                                                  None))
    valid = getattr(chunk, 'valid', getattr(chunk, 'mask', None))
    chunk_id = getattr(chunk, 'chunk_id', getattr(chunk, 'id', None))
    if chunk_id is None:
        chunk_id = getattr(chunk, 'block', None)
    return data, slices, origin, valid, chunk_id


def _chunk_spec(chunk, index, default_slices, default_origin, default_valid,
                default_id):
    """
    Normalize one chunk supplied in any of the supported forms.

    Supported forms are ``(data, global_slices)``, ``(data, origin)``, a
    mapping, and an object with matching attributes.  When an item is supplied
    separately through the ``global_slices`` or ``origins`` argument, a bare
    array is also accepted.
    """
    if isinstance(chunk, _ChunkSpec):
        return chunk

    data = slices = origin = valid = chunk_id = None

    if isinstance(chunk, dict):
        data, slices, origin, valid, chunk_id = _from_mapping(chunk)
    elif isinstance(chunk, (tuple, list)):
        # Locate the one non-boolean array and any slice/origin descriptors.
        # A boolean array matching the data array is a validity mask.
        arrays = []
        for item in chunk:
            if _is_slices(item):
                if slices is not None:
                    raise ValueError("multiple global_slices in chunk %s" %
                                     (index,))
                slices = item
            elif _is_origin(item):
                if origin is not None:
                    raise ValueError("multiple origins in chunk %s" % (index,))
                origin = tuple(int(v) for v in item)
            elif isinstance(item, np.ndarray):
                arrays.append(item)
            elif hasattr(item, 'shape'):
                arrays.append(np.asarray(item))
            elif isinstance(item, (int, np.integer)) and chunk_id is None:
                chunk_id = item
            else:
                raise ValueError("unrecognized item in chunk %s" % (index,))

        numeric = [a for a in arrays if a.dtype != bool]
        if numeric:
            data = numeric[0]
        elif arrays:
            data = arrays[0]
        for a in arrays:
            if a is data:
                continue
            if a.dtype == bool and data is not None and \
                    a.shape == np.shape(data):
                valid = a
            else:
                raise ValueError("unrecognized array in chunk %s" % (index,))
    elif not isinstance(chunk, np.ndarray) and hasattr(chunk, 'data'):
        data, slices, origin, valid, chunk_id = _from_object(chunk)
        if data is None and hasattr(chunk, 'shape'):
            data = chunk
    else:
        data = chunk

    if data is None:
        raise ValueError("could not find chunk data in chunk %s" % (index,))
    data = np.asarray(data)

    if slices is None and default_slices is not None:
        slices = default_slices
    if origin is None and slices is None and default_origin is not None:
        origin = default_origin
    if valid is None:
        valid = default_valid
    if chunk_id is None:
        chunk_id = index if default_id is None else default_id

    if slices is not None:
        if len(slices) != data.ndim:
            raise ValueError("global_slices has incorrect length")
        return _ChunkSpec(data, slices=slices, valid=valid, chunk_id=chunk_id)
    if origin is not None:
        if len(origin) != data.ndim:
            raise ValueError("origin has incorrect length")
        return _ChunkSpec(data, origin=origin, valid=valid, chunk_id=chunk_id)
    raise ValueError("chunk %s requires global slices or an origin" % (index,))


class _UnionFind:
    """Small union-find structure used to merge chunk-local regions."""

    def __init__(self):
        self.parent = []
        self.rank = []

    def add(self):
        idx = len(self.parent)
        self.parent.append(idx)
        self.rank.append(0)
        return idx

    def find(self, idx):
        parent = self.parent
        root = idx
        while parent[root] != root:
            root = parent[root]
        while parent[idx] != idx:
            nxt = parent[idx]
            parent[idx] = root
            idx = nxt
        return root

    def union(self, a, b):
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1


class ChunkPicker:
    """
    Accumulate peak regions from independent chunks of a spectrum.

    Chunks are added one at a time and may arrive in any order.  Only region
    statistics (area, extreme point, and raw value) and boundary points are
    retained; the chunk arrays themselves are not stored.  Call
    :py:meth:`finish` after all chunks have been added to merge regions which
    touch across chunk boundaries and obtain the peak table.

    Parameters
    ----------
    pthres : float, optional
        Strict positive threshold.  None disables positive regions.
    nthres : float, optional
        Strict negative threshold.  None disables negative regions.
    shape : tuple of ints, optional
        Shape of the full spectrum.
    axis_names : list, optional
        Axis names used to name the location columns in the returned table.

    Examples
    --------
    >>> picker = ng.peakpick.ChunkPicker(pthres=1.0, shape=(100, 100))
    >>> picker.add_chunk(chunk0, global_slices=slices0)
    >>> picker.add_chunk(chunk1, global_slices=slices1)
    >>> peaks = picker.finish()

    """

    def __init__(self, pthres=None, nthres=None, shape=None,
                 axis_names=['A', 'Z', 'Y', 'X']):
        self.pthres = pthres
        self.nthres = nthres
        self.shape = None if shape is None else tuple(int(i) for i in shape)
        self.axis_names = axis_names
        self.ndim = None if shape is None else len(self.shape)
        self._uf = _UnionFind()
        self._regions = []          # node -> region statistics
        self._edges = {1: {}, -1: {}}  # (polarity, global coord) -> node
        self._chunks = []
        self._extents = []
        self._count = 0
        self._finished = False

    def add_chunk(self, data, global_slices=None, origin=None, valid=None,
                  chunk_id=None):
        """
        Add a single non-overlapping chunk.

        Parameters
        ----------
        data : ndarray
            Chunk data values.
        global_slices : tuple of slices, optional
            Slices which select this chunk from the complete spectrum.
        origin : tuple of ints, optional
            Global starting index of the chunk.  Used when global_slices is
            not provided.
        valid : ndarray of bool, optional
            True at points which were read successfully.  False points are
            treated as missing.
        chunk_id : hashable, optional
            Identifier for the chunk, used in the CHUNK column.

        """
        if self._finished:
            raise RuntimeError("cannot add chunks after finish()")
        if chunk_id is None:
            chunk_id = self._count
        spec = _ChunkSpec(data, slices=global_slices, origin=origin,
                          valid=valid, chunk_id=chunk_id)
        if self.shape is None:
            extent = []
            for i, s in enumerate(spec.slices):
                low, high = _slice_bounds(s, spec.shape[i])
                extent.append(high + 1)
            self.shape = tuple(extent)
            self.ndim = len(self.shape)
        if len(spec.shape) != len(self.shape):
            raise ValueError("chunk data has incorrect number of dimensions")
        extent = []
        for i, s in enumerate(spec.slices):
            low, high = _slice_bounds(s, spec.shape[i])
            extent.append((low, high))
        for other in self._extents:
            if all(a[0] <= b[1] and b[0] <= a[1]
                   for a, b in zip(extent, other)):
                raise ValueError("chunks must not overlap")
        self._extents.append(extent)
        self._chunks.append(spec.chunk_id)
        self._process(spec)
        self._count += 1

    def _process(self, spec):
        """Extract region statistics and boundary points from one chunk."""
        data = spec.data
        if spec.valid is None:
            raw_valid = np.ones(data.shape, dtype=bool)
        else:
            raw_valid = np.asarray(spec.valid, dtype=bool)
            if raw_valid.shape != data.shape:
                raise ValueError("valid mask shape does not match chunk data")

        # Masked arrays carry their own unread/missing points.
        if np.ma.isMaskedArray(data):
            valid = raw_valid & ~np.ma.getmaskarray(data)
            data = np.asarray(data.filled(0))
        else:
            valid = raw_valid

        # Non-finite points cannot be read reliably.
        if np.issubdtype(data.dtype, np.inexact):
            valid = valid & np.isfinite(data)
        if np.iscomplexobj(data):
            # Chunk tables use real-valued columns.  Pick on the real part,
            # matching the numeric casting done by the table helpers.
            data = np.real(data)

        structure = ndimage.generate_binary_structure(data.ndim, 1)

        tasks = []
        if self.pthres is not None:
            tasks.append((1, data > self.pthres))
        if self.nthres is not None:
            tasks.append((-1, data < self.nthres))

        for polarity, above in tasks:
            mask = above & valid
            labels, num = ndimage.label(mask, structure)
            if num == 0:
                continue
            counts = np.bincount(labels.ravel(), minlength=num + 1)
            find_max = polarity == 1
            locations = peak_positions(data, labels, num, find_max=find_max)

            nodes = [self._uf.add() for _ in range(num)]
            for lab, local in enumerate(locations, start=1):
                node = nodes[lab - 1]
                gcoord = spec.global_coord(local)
                self._regions.append({
                    'node': node,
                    'polarity': polarity,
                    'area': int(counts[lab]),
                    'location': gcoord,
                    'value': data[local],
                    'chunk': spec.chunk_id,
                })

            # Retain only points on the chunk boundary.  These are the only
            # points which can connect to another chunk.  Scan each boundary
            # plane once rather than once per labeled region.
            for pt, lab in self._boundary_points(labels):
                key = spec.global_coord(pt)
                node = nodes[lab - 1]
                old = self._edges[polarity].get(key)
                if old is None:
                    self._edges[polarity][key] = node
                elif old != node:
                    self._uf.union(old, node)

    @staticmethod
    def _boundary_points(labels):
        """Yield local coordinates and labels on all chunk boundaries."""
        shape = labels.shape
        ndim = labels.ndim
        for axis in range(ndim):
            if shape[axis] == 0:
                continue
            sides = [0]
            if shape[axis] > 1:
                sides.append(shape[axis] - 1)
            for side in sides:
                sl = [slice(None)] * ndim
                sl[axis] = side
                plane = labels[tuple(sl)]
                for idx in np.argwhere(plane):
                    lab = int(plane[tuple(idx)])
                    if lab == 0:
                        continue
                    pt = [int(v) for v in idx]
                    pt.insert(axis, side)
                    yield tuple(pt), lab

    def finish(self):
        """
        Merge cross-chunk regions and return a peak table.

        Returns
        -------
        peaks : recarray
            One row per connected region with axis location columns, AREA,
            VALUE, POLARITY, CHUNK, and cID columns.

        """
        if self._finished:
            raise RuntimeError("finish() has already been called")
        self._merge_edges()
        self._finished = True
        return self._table()

    def _merge_edges(self):
        """Union regions whose retained boundary points are adjacent."""
        for polarity, edges in self._edges.items():
            # Four-neighbor connections only.  Diagonal contacts at chunk
            # corners are intentionally not joined.
            for coord, node in edges.items():
                for axis in range(len(coord)):
                    ncoord = list(coord)
                    ncoord[axis] += 1
                    other = edges.get(tuple(ncoord))
                    if other is not None and other != node:
                        self._uf.union(node, other)
    def _table(self):
        """Aggregate nodes by union-find root and build the table."""
        groups = {}
        for region in self._regions:
            root = self._uf.find(region['node'])
            group = groups.get(root)
            if group is None:
                groups[root] = {
                    'area': region['area'],
                    'polarity': region['polarity'],
                    'location': region['location'],
                    'value': region['value'],
                    'chunk': region['chunk'],
                }
                continue

            group['area'] += region['area']
            # Select the final extreme point.  Equal values choose the
            # lexicographically first global coordinate.
            better = False
            if region['polarity'] == 1:
                if region['value'] > group['value']:
                    better = True
                elif region['value'] == group['value'] and \
                        region['location'] < group['location']:
                    better = True
            else:
                if region['value'] < group['value']:
                    better = True
                elif region['value'] == group['value'] and \
                        region['location'] < group['location']:
                    better = True
            if better:
                group['location'] = region['location']
                group['value'] = region['value']
                group['chunk'] = region['chunk']

        rows = sorted(groups.values(), key=lambda g: g['location'])
        ndim = 0 if self.shape is None else len(self.shape)
        if ndim == 0 and rows:
            ndim = len(rows[0]['location'])
        anames = list(self.axis_names[-ndim:]) if ndim else []

        locations = [g['location'] for g in rows]
        if ndim == 0:
            dt = [('AREA', 'i8'), ('VALUE', 'f8'), ('POLARITY', 'i1'),
                  ('CHUNK', object), ('VOL', 'f8'), ('cID', 'i8')]
            return np.zeros(0, dtype=dt).view(np.recarray)

        # Use the same location column layout as pack_table and then append
        # the chunk-specific statistics.
        if not rows:
            dt = [(f"{a}_AXIS", float) for a in anames]
            dt += [('AREA', 'i8'), ('VALUE', 'f8'), ('POLARITY', 'i1'),
                   ('CHUNK', object), ('VOL', 'f8'), ('cID', 'i8')]
            return np.zeros(0, dtype=dt).view(np.recarray)

        rec = pack_table(locations, axis_names=self.axis_names)
        rec = table.append_column(rec, [g['area'] for g in rows], 'AREA', 'i8')
        rec = table.append_column(rec, [g['value'] for g in rows], 'VALUE',
                                  'f8')
        rec = table.append_column(rec, [g['polarity'] for g in rows],
                                  'POLARITY', 'i1')
        cid = [g['chunk'] for g in rows]
        if all(isinstance(c, (int, np.integer)) for c in cid):
            rec = table.append_column(rec, cid, 'CHUNK', 'i8')
        else:
            rec = table.append_column(rec, cid, 'CHUNK', object)
        # VOL is the amplitude column name used by pack_table.  Keep it as an
        # alias so existing table consumers can read chunked results.
        rec = table.append_column(rec, [g['value'] for g in rows], 'VOL', 'f8')
        rec = table.append_column(rec, list(range(1, len(rows) + 1)), 'cID',
                                  'i8')
        return rec


def _iter_chunks(chunks, global_slices, origins, chunk_valid, chunk_ids):
    """Yield normalized chunk specs from a chunk iterable."""
    if isinstance(global_slices, tuple) and _is_slices(global_slices):
        global_slices = [global_slices]
    if origins is not None and isinstance(origins, (tuple, list)) and \
            len(origins) > 0 and isinstance(origins[0], (int, np.integer)):
        origins = [origins]
    if isinstance(chunk_valid, np.ndarray):
        chunk_valid = [chunk_valid]
    if chunk_ids is not None and not isinstance(chunk_ids, (tuple, list)):
        chunk_ids = [chunk_ids]

    for i, chunk in enumerate(chunks):
        sl = None if global_slices is None else global_slices[i]
        org = None if origins is None else origins[i]
        val = None if chunk_valid is None else chunk_valid[i]
        cid = None if chunk_ids is None else chunk_ids[i]
        yield _chunk_spec(chunk, i, sl, org, val, cid)


def pick_chunks(chunks, pthres=None, nthres=None, shape=None,
                global_slices=None, origins=None, chunk_valid=None,
                chunk_ids=None, edge=None, axis_names=['A', 'Z', 'Y', 'X'],
                table=True, diag=False, algorithm='connected', cluster=True,
                est_params=False):
    """
    Pick peaks from non-overlapping chunks of a multidimensional spectrum.

    Each chunk is processed independently using strict positive and negative
    thresholds and four-neighbor connectivity.  Only region statistics and
    chunk boundary points are retained, so the complete spectrum does not
    need to reside in memory.  Regions which continue across chunk boundaries
    are merged after all chunks have been supplied.  Missing chunks and
    unreadable points are treated as disconnected.

    Parameters
    ----------
    chunks : iterable
        Iterable of chunks.  See :py:func:`nmrglue.peakpick.pick` for the
        accepted forms.  Chunks may be supplied in any order.
    pthres : float, optional
        Strict positive threshold (points must be greater than this value).
    nthres : float, optional
        Strict negative threshold (points must be less than this value).
    shape : tuple of ints, optional
        Shape of the full spectrum.  Inferred from the chunk coordinates if
        not supplied.
    global_slices : sequence of tuple of slices, optional
        Global slices for chunks supplied as bare arrays.
    origins : sequence of tuple of ints, optional
        Global starting indices for chunks supplied as bare arrays.
    chunk_valid : sequence of ndarray of bool, optional
        Read masks for chunks supplied as bare arrays.  True indicates a
        readable point.
    chunk_ids : sequence, optional
        Chunk identifiers reported in the CHUNK column.
    edge : tuple of ints, optional
        Added to all reported locations, as in :py:func:`pick`.
    axis_names : list, optional
        Axis names used to name location columns.
    table : bool, optional
        True (the default) returns a record array.  False returns a list of
        dictionaries with the same information.
    diag : bool, optional
        Must be False.  Chunk merge connectivity is always four-neighbor.
    algorithm : str, optional
        Must be 'connected'.
    cluster : bool, optional
        Accepted for compatibility; each final region is already a cluster.
    est_params : bool, optional
        Not supported for chunked picking.  Must be False.

    Returns
    -------
    peaks : recarray or list of dict
        One row per final connected region.  Location columns use the same
        names as :py:func:`pick`.  The additional columns are AREA (number of
        points in the region), VALUE (raw data value at the extreme point),
        POLARITY (+1 or -1), CHUNK (chunk containing the final extreme point),
        VOL (alias of VALUE), and cID (one-based region number after sorting
        by location).  Complex spectra are picked using their real component.

    """
    if diag:
        raise ValueError("chunked peak picking uses four-neighbor "
                         "connectivity; diag must be False")
    if algorithm != 'connected':
        raise ValueError("chunked peak picking requires algorithm='connected'")
    if est_params:
        raise ValueError("parameter estimation is not available for chunks")

    picker = ChunkPicker(pthres=pthres, nthres=nthres, shape=shape,
                         axis_names=axis_names)
    for spec in _iter_chunks(chunks, global_slices, origins, chunk_valid,
                             chunk_ids):
        picker.add_chunk(spec.data, global_slices=spec.slices,
                         valid=spec.valid, chunk_id=spec.chunk_id)
    rec = picker.finish()

    if edge is not None:
        ndim = len(picker.shape) if picker.shape is not None else 0
        if len(edge) != ndim:
            raise ValueError("edge has incorrect length")
        anames = list(axis_names[-ndim:]) if ndim else []
        for i, a in enumerate(anames):
            rec[f"{a}_AXIS"] = rec[f"{a}_AXIS"] + edge[i]

    if table:
        return rec
    return [dict(zip(rec.dtype.names, row)) for row in rec]


def clusters(data, locations, pthres, nthres, d_struc=None, l_struc=None,
             ndil=0):
    """
    Perform cluster analysis of peak locations.

    Parameters
    ----------
    data : ndarray
        Array of data which has been peak picked.
    locations : list
        List of peak locations.
    pthres : float
        Positive peak threshold. None for no positive peaks.
    nthres : float
        Negative peak threshold. None for no negative peaks.
    d_struc : ndarray, optional
        Structure of binary dilation to apply on segments before clustering.
        None uses a square structure with connectivity of one.
    l_struc : ndarray, optional
        Structure to use for determining segment connectivity in clustering.
        None uses square structure with connectivity of one.
    dnil : int, optional
        Number of dilation to apply on segments before determining clusters.

    Returns
    -------
    cluster_ids : list
        List of cluster number corresponding to peak locations.

    """
    # make a binary array of regions above/below the noise thresholds
    if pthres is None:  # negative peaks only
        input = data < nthres
    elif nthres is None:  # positive peaks only
        input = data > pthres
    else:               # both positive and negative
        input = np.bitwise_or(data < nthres, data > pthres)

    # apply dialations to these segments
    if ndil != 0:
        input = ndimage.binary_dilation(input, d_struc, iterations=ndil)

    # label this array, these are the clusters.
    labeled_array, num_features = ndimage.label(input, l_struc)

    return [labeled_array[i] for i in locations]


def pack_table(locations, cluster_ids=None, scales=None, amps=None,
               axis_names=["A", "Z", "Y", "X"]):
    """
    Create a table from peak information.

    Parameters
    ----------
    locations : list
        List of peak locations.
    cluster_ids : list, optional
        List of cluster numbers. None will not include cluster number in the
        table.
    scales : list, optional
        List of peak scales (linewidths). None will not include peak scales in
        the table.
    amps : list, optional
        List of peak amplitudes. None will not include peak amplitudes in the
        table.
    axis_names : list, optional
        List of axis names, the last n will be used for column name prefixes
        where n is the number of dimensions.

    Returns
    -------
    table : recarray
        nmrglue table with column representing peak parameters. Peak locations
        are given column names like 'X_AXIS', 'Y_AXIS', etc. Cluster_ids are
        given a column name of 'cID'. Peak scales (linewidths) are given
        column names like 'X_LW','Y_LW'.  Peak amplitudes are given a column
        name of 'VOL'.

    """
    ndim = len(locations[0])
    anames = axis_names[-ndim:]

    dt = [(f"{a}_AXIS", float) for a in anames]
    rec = np.rec.array(locations, dtype=dt)

    if cluster_ids is not None:
        rec = table.append_column(rec, cluster_ids, 'cID', 'int')
    if scales is not None:
        names = [f"{a}_LW" for a in anames]
        for n, c in zip(names, np.array(scales).T):
            rec = table.append_column(rec, c, n, 'float')
    if amps is not None:
        rec = table.append_column(rec, amps, 'VOL', 'float')

    return rec


def guess_params_slice(data, location, seg_slice, ls_classes):
    """
    Guess the parameter of a peak in a segment.

    Parameters
    ----------
    data : ndarray
        NMR data.
    location : tuple
        Peak locations.
    seg_slice : list of slices
        List slices which slice data to give the desired segment.
    lineshapes : list
        List of lineshape classes.

    Returns
    -------
    location : list
        Peak locations.
    scale : list
        Peak scales (linewidths).
    amp : list
        Peak amplitudes.

    """
    # find the rectangular region around the segment
    region = data[seg_slice]
    edge = [s.start for s in seg_slice]
    rlocation = [l - s.start for l, s in zip(location, seg_slice)]

    # amptide is estimated by the sum of all points in region
    amp = np.sum(region)

    scale = []    # list of linewidths
    nlocation = []    # list of peak centers

    # loop over the axes
    for axis, ls in enumerate(ls_classes):
        # create the 1D lineshape
        r = extract_1d(region, rlocation, axis)
        # estimate the linewidth
        loc, sc = ls.guessp(r)
        scale.append(float(sc))
        nlocation.append(float(loc))

    return tuple([l + e for l, e in zip(nlocation, edge)]), tuple(scale), amp


def extract_1d(data, location, axis):
    """
    Extract a 1D slice from data along axis at location
    """
    s = [slice(v, v + 1) for v in location]
    s[axis] = slice(None, None)
    return np.atleast_1d(np.squeeze(data[tuple(s)]))


# algorithm specific peak picking routines
def find_all_thres(data, thres, msep, find_segs=False):
    """
    Peak pick a spectrum using a threshhold-minimum distance algorithm.

    Find peaks (local maxima) in a arbitrary dimensional NMR spectra above a
    set threshold with a minimal distance between peaks.  When the spectrum is
    small and multiple copies can fit into RAM use the _fast version of this
    function. Segments are found by finding the first point in each direction
    along each dimension which is below the threshold.

    Parameters
    ----------
    data : ndarray
        NMR data.
    thres : float
        Threshold value for minimum peak height
    msep : tuple
        Tuple of minimum peak separations along each axis.
    find_segs : bool, optional
        True  to find segments and return a list of slices which select that
        segment.  False performs no segmentation discovery.

    Returns
    -------
    locations : list
        List of peak locations
    seg_slices : list, optional
        List of slices which extract a region around each peak. Only returned
        when find_segs is True.

    """
    locations = []  # create an empty list of peak locations
    wsize = tuple([2 * i + 1 for i in msep])  # window size is 2*separation+1

    # loop over the windows
    for idx, s in ndwindow_index(data.shape, wsize):
        max = data[s].max()
        if max == data[idx] and max > thres:
            locations.append(idx)
    if find_segs:
        seg_slices = find_pseg_slice(data, locations, thres)
        return locations, seg_slices
    else:
        return locations


def find_all_nthres(data, thres, msep, find_segs=False):
    """
    Peak pick a spectrum using a threshhold-minimum distance algorithm.

    Identical to find_all_thres except local minima are found below the
    given threshold.  See :py:func:`find_all_thres` for a description of the
    algorithm and documentation.

    """
    locations = []  # create an empty list of peak locations
    wsize = tuple([2 * i + 1 for i in msep])  # window size is 2*separation+1

    # loop over the windows
    for idx, s in ndwindow_index(data.shape, wsize):
        min = data[s].min()
        if min == data[idx] and min < thres:
            locations.append(idx)
    if find_segs:
        seg_slices = find_pseg_slice(data, locations, thres)
        return locations, seg_slices
    else:
        return locations


def find_all_thres_fast(data, thres, msep, find_segs=False):
    """
    Fast version of find_all_thres. See :py:func:`find_all_thres`.
    """
    wsize = tuple([2 * i + 1 for i in msep])  # window size is 2*separation+1

    # find local maxima mask
    mx = ndimage.maximum_filter(data, size=wsize, mode='constant') == data

    # find positive threshold mask
    pthres = np.ma.greater(data, thres)

    # peaks are bitwise and of maximum mask and threshold mask
    locations = np.transpose(np.nonzero(np.bitwise_and(pthres, mx)))
    locations = [tuple(i) for i in locations]

    if find_segs:
        seg_slices = [find_pseg_slice(data, l, thres) for l in locations]
        return locations, seg_slices
    else:
        return locations


def find_all_nthres_fast(data, thres, msep, find_segs=False):
    """
    Fast version of find_all_nthres_fast. See :py:func:`find_all_thres`.
    """
    wsize = tuple([2 * i + 1 for i in msep])  # window size is 2*separation+1

    # find local maxima mask
    mn = ndimage.minimum_filter(data, size=wsize, mode='constant') == data

    # find positive threshold mask
    nthres = np.ma.less(data, thres)

    # peaks are bitwise and of maximum mask and threshold mask
    locations = np.transpose(np.nonzero(np.bitwise_and(nthres, mn)))
    locations = [tuple(i) for i in locations]

    if find_segs:
        seg_slices = [find_pseg_slice(data, l, thres) for l in locations]
        return locations, seg_slices
    else:
        return locations


def find_pseg_slice(data, location, thres):
    """
    Find slices which define a segment in data above thres.
    """
    shape = data.shape
    seg_slice = []
    for dim, v in enumerate(location):
        # find start value
        al = list(location)
        start = v
        while(valid_pt(al, shape) and data[tuple(al)] > thres):
            start = start - 1
            al[dim] = start
        # find stop value
        al = list(location)
        stop = v
        while(valid_pt(al, shape) and data[tuple(al)] > thres):
            stop = stop + 1
            al[dim] = stop
        seg_slice.append(slice(start + 1, stop))
    return tuple(seg_slice)


def find_nseg_slice(data, location, thres):
    """
    Find slices which define a segment in data below thres.
    """
    shape = data.shape
    seg_slice = []
    for dim, v in enumerate(location):
        # find start value
        al = list(location)
        start = v
        while(valid_pt(al, shape) and data[tuple(al)] < thres):
            start = start - 1
            al[dim] = start
        # find stop value
        al = list(location)
        stop = v
        while(valid_pt(al, shape) and data[tuple(al)] < thres):
            stop = stop + 1
            al[dim] = stop
        seg_slice.append(slice(start + 1, stop))
    return tuple(seg_slice)
