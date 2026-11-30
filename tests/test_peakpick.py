import nmrglue as ng
import numpy as np
import pytest

from nmrglue.analysis import peakpick


_ONE_D_PEAKS = {
    "shape": (1024,),
    "positions": [100, 200, 300, 400, 500],
    "lws": [10, 20, 10, 20, 10],
    "amps": [100, 200, 300, 300, 150],
    "vparams": [0.2, 0.4, 0.2, 0.5, 1.0],
}

_TWO_D_PEAKS = {
    "shape": (512, 128),
    "positions": [(100, 100), (200, 53), (300, 110), (400, 75)],
    "lws": [(10, 5), (20, 5), (10, 5), (20, 5)],
    "amps": [100, 200, 300, 300],
    "vparams": [(0.2, 0.2), (0.4, 0.4), (0.2, 0.2), (0.5, 0.4)],
}


_THREE_D_PEAKS = {
    "shape": (256, 64, 64),
    "positions": [(150, 24, 22), (200, 10, 50), (210, 50, 10), (77, 30, 15)],
    "lws": [(5, 5, 5), (3, 8, 5), (7, 5, 5), (7, 6, 5)],
    "amps": [100, 200, 300, 300],
    "vparams": [(0.2, 0.2, 0.3), (0.5, 0.4, 0.4), (0.1, 0.2, 0.2), (0.3, 0.5, 0.4)],
}


def _generate_1d_data(shape, positions, lws, amps, vparams):
    """
    Generates a test 1d dataset with multiple peaks

    Parameters
    ----------
    shape : Iterable[int]
        shape of the numpy array to be created
    positions : Iterable[int]
        a list of the positions of the peaks
    lws : Iterable[float|int]
        a list of linewidths for each peak
    amps : Iterable[float|int]
        a list of amplitudes for each peak
    vparams : Iterable[float|int]
        a list of list containing the eta parameter
        for the pseudo voigt lineshape

    Returns
    -------
    numpy.ndarray
        simulated one-d dataset

    """
    data = ng.linesh.sim_NDregion(
        shape=shape,
        lineshapes=["pv"],
        params=[[(pos, lws, vp)] for pos, lws, vp in zip(positions, lws, vparams)],
        amps=amps,
    )
    return data


def _generate_2d_data(dataset):
    """
    Generates a test 2d dataset with multiple peaks

    Parameters
    ----------
    shape : Iterable[Iterable[int, int]]
        shape of the numpy array to be created
    positions : Iterable[Iterable[int, int]]
        a list of list of two positions for each peak
    lws : Iterable[Iterable[float, float]]
        a list of list of two linewidths for each peak
    amps : Iterable[Iterable[float, float]]
        a list of list of two amplitudes for each peak
    vparams : Iterable[Iterable[float, float]]
        a list of list containing 2 values for the
        eta parameter for the pseud-voigt lineshape

    Returns
    -------
    numpy.ndarray
        simulated two-d dataset

    """
    params = []
    for i in range(len(dataset["positions"])):
        d = [[], []]
        for j in range(2):
            d[j] = (
                dataset["positions"][i][j],
                dataset["lws"][i][j],
                dataset["vparams"][i][j],
            )

        params.append(d)

    data = ng.linesh.sim_NDregion(
        shape=(512, 128), lineshapes=["pv", "pv"], params=params, amps=dataset["amps"]
    )

    return data


def _generate_3d_data(dataset):
    """
    Generates a test 3d dataset with multiple peaks

    Parameters
    ----------
    shape : Iterable[Iterable[int, int, int]]
        shape of the numpy array to be created
    positions : Iterable[Iterable[int, int, int]]
        a list of list of three positions for each peak
    lws : Iterable[Iterable[float, float, float]]
        a list of list of three linewidths for each peak
    amps : Iterable[Iterable[float, float, float]]
        a list of list of three amplitudes for each peak
    vparams : Iterable[Iterable[float, float, float]]
        a list of list containing three values for the
        eta parameter for the pseud-voigt lineshape

    Returns
    -------
    numpy.ndarray
        simulated three-d dataset

    """
    params = []
    for i in range(len(dataset["positions"])):
        d = [[], [], []]
        for j in range(3):
            d[j] = (
                dataset["positions"][i][j],
                dataset["lws"][i][j],
                dataset["vparams"][i][j],
            )

        params.append(d)

    data = ng.linesh.sim_NDregion(
        shape=(256, 64, 64),
        lineshapes=["pv", "pv", "pv"],
        params=params,
        amps=dataset["amps"],
    )

    return data


def _test_1d(dataset, algorithm, msep=None, rtol=1):
    """test 1d peak picking"""

    data = _generate_1d_data(**dataset)
    peaks = ng.peakpick.pick(data, pthres=50, algorithm=algorithm, msep=msep)
    assert np.allclose(peaks.X_AXIS, dataset["positions"], rtol=1)


def _test_2d(dataset, algorithm, msep=None, rtol=1):
    """test 2d peak picking"""

    data = _generate_2d_data(dataset)
    peaks = ng.peakpick.pick(data, pthres=50, algorithm=algorithm, msep=msep)
    assert np.allclose(peaks.X_AXIS, [i[1] for i in dataset["positions"]], rtol=1)
    assert np.allclose(peaks.Y_AXIS, [i[0] for i in dataset["positions"]], rtol=1)


def _test_3d(dataset, algorithm, msep=None, rtol=1):
    """test 3d peak picking"""

    data = _generate_3d_data(dataset)
    peaks = ng.peakpick.pick(data, pthres=50, algorithm=algorithm, msep=msep)

    assert np.allclose(
        sorted(peaks.X_AXIS), sorted([i[2] for i in dataset["positions"]]), rtol=rtol
    )
    assert np.allclose(
        sorted(peaks.Y_AXIS), sorted([i[1] for i in dataset["positions"]]), rtol=rtol
    )
    assert np.allclose(
        sorted(peaks.Z_AXIS), sorted([i[0] for i in dataset["positions"]]), rtol=rtol
    )


@pytest.mark.fast
def test_1d_connected():
    _test_1d(dataset=_ONE_D_PEAKS, algorithm="connected")


@pytest.mark.fast
def test_1d_downward():
    _test_1d(dataset=_ONE_D_PEAKS, algorithm="downward")


@pytest.mark.fast
def test_1d_thres():
    _test_1d(dataset=_ONE_D_PEAKS, algorithm="thres", msep=(5,))


@pytest.mark.fast
def test_1d_thres_fast():
    _test_1d(dataset=_ONE_D_PEAKS, algorithm="thres-fast", msep=(5,))


@pytest.mark.fast
def test_2d_connected():
    _test_2d(dataset=_TWO_D_PEAKS, algorithm="connected")


@pytest.mark.fast
def test_2d_downward():
    _test_2d(dataset=_TWO_D_PEAKS, algorithm="downward")


@pytest.mark.fast
def test_2d_thres():
    _test_2d(dataset=_TWO_D_PEAKS, algorithm="thres", msep=(5, 5))


@pytest.mark.fast
def test_2d_thres_fast():
    _test_2d(dataset=_TWO_D_PEAKS, algorithm="thres-fast", msep=(5, 5))


@pytest.mark.fast
def test_3d_connected():
    _test_3d(dataset=_THREE_D_PEAKS, algorithm="connected")


@pytest.mark.fast
def test_3d_downward():
    _test_3d(dataset=_THREE_D_PEAKS, algorithm="downward")


@pytest.mark.fast
def test_3d_thres():
    _test_3d(dataset=_THREE_D_PEAKS, algorithm="thres", msep=(2, 2, 2))


@pytest.mark.fast
def test_3d_thres_fast():
    _test_3d(dataset=_THREE_D_PEAKS, algorithm="thres-fast", msep=(2, 2, 2))


def _reference_regions(data, pthres, nthres):
    """Whole-spectrum 4-connected reference used by the chunked tests."""
    import scipy.ndimage as ndimage

    structure = ndimage.generate_binary_structure(data.ndim, 1)
    regions = []
    for polarity, mask in ((1, data > pthres), (-1, data < nthres)):
        labels, num = ndimage.label(mask, structure)
        for lab in range(1, num + 1):
            pts = np.argwhere(labels == lab)
            vals = data[labels == lab]
            if polarity == 1:
                best = int(np.argmax(vals))
            else:
                best = int(np.argmin(vals))
            regions.append(
                (polarity, tuple(int(v) for v in pts[best]),
                 len(pts), float(vals[best])))
    return sorted(regions, key=lambda r: r[1])


def _snake_spectrum():
    """
    Small spectrum containing all cases exercised by the chunk tests.

    A positive region begins in the upper left chunk, crosses into the right
    chunk, and returns to the lower left chunk.  The two left-chunk pieces
    are not connected locally.  A second positive point touches another at a
    chunk corner, and a negative point is immediately adjacent to a positive
    point.
    """
    data = np.zeros((8, 6), dtype=float)

    # Positive snake: upper-left -> right -> lower-left.
    data[0, 0:3] = 5
    data[1, 0:3] = 5
    data[0, 2] = 9             # global maximum of the snake
    data[1, 3] = 5
    data[2, 3:6] = 5
    data[3, 5] = 5
    data[4, 5] = 5
    data[5, 5] = 5
    data[6, 3:6] = 5
    data[6, 0:3] = 5
    data[5, 0:2] = 5

    # Two positive points touching only at the four-chunk corner.
    data[3, 2] = 6
    data[4, 3] = 7

    # A negative point directly below a positive point.
    data[2, 0] = -8

    return data


def _quadrants(data):
    """Yield four non-overlapping chunks with global slices."""
    ny, nx = data.shape
    ys = ((0, ny // 2), (ny // 2, ny))
    xs = ((0, nx // 2), (nx // 2, nx))
    out = []
    for y0, y1 in ys:
        for x0, x1 in xs:
            out.append((data[y0:y1, x0:x1],
                        (slice(y0, y1), slice(x0, x1))))
    return out


def _chunk_tuples(peaks):
    return [(int(r.POLARITY), (int(r.Y_AXIS), int(r.X_AXIS)),
             int(r.AREA), float(r.VALUE)) for r in peaks]


@ pytest.mark.fast
def test_connected_ties_use_first_point():
    data = np.zeros((3, 3), dtype=float)
    data[0, 0:2] = 5
    data[1, 0] = 5
    peaks = ng.peakpick.pick(data, pthres=1, est_params=False, cluster=False)
    assert len(peaks) == 1
    assert (peaks.Y_AXIS[0], peaks.X_AXIS[0]) == (0, 0)


@ pytest.mark.fast
def test_chunked_snake_matches_whole_spectrum():
    data = _snake_spectrum()
    peaks = peakpick.pick_chunks(
        _quadrants(data), pthres=1, nthres=-1, shape=data.shape)
    assert _chunk_tuples(peaks) == _reference_regions(data, 1, -1)

    # The positive snake is a single region despite its two left pieces
    # being locally disconnected.  Its global maximum is in the upper left.
    positives = peaks[peaks.POLARITY == 1]
    snake = [p for p in positives
             if p.AREA == 21 and (p.Y_AXIS, p.X_AXIS) == (0, 2)]
    assert len(snake) == 1
    assert snake[0].VALUE == 9


@ pytest.mark.fast
def test_chunk_order_and_orientation_do_not_matter():
    data = _snake_spectrum()
    reference = _chunk_tuples(peakpick.pick_chunks(
        _quadrants(data), pthres=1, nthres=-1, shape=data.shape))

    chunks = _quadrants(data)
    shuffled = [chunks[i] for i in (2, 0, 3, 1)]
    assert _chunk_tuples(peakpick.pick_chunks(
        shuffled, pthres=1, nthres=-1, shape=data.shape)) == reference

    # Same chunks read from the opposite corner (flipped in both axes).
    flipped = []
    for arr, sl in chunks:
        flipped.append((arr[::-1, ::-1],
                        (slice(sl[0].start, sl[0].stop, -1),
                         slice(sl[1].start, sl[1].stop, -1))))
    flipped = [(np.ascontiguousarray(a),
                (slice(s[0].stop - 1, s[0].start - 1, -1),
                 slice(s[1].stop - 1, s[1].start - 1, -1)))
               for a, s in flipped]
    assert _chunk_tuples(peakpick.pick_chunks(
        flipped, pthres=1, nthres=-1, shape=data.shape)) == reference


@ pytest.mark.fast
def test_chunk_corner_contacts_are_separate():
    data = np.zeros((4, 4), dtype=float)
    data[1, 1] = 5
    data[2, 2] = 6
    chunks = [(data[:2, :2], (slice(0, 2), slice(0, 2))),
              (data[2:, 2:], (slice(2, 4), slice(2, 4)))]
    peaks = peakpick.pick_chunks(chunks, pthres=1, shape=data.shape)
    assert len(peaks) == 2
    assert _chunk_tuples(peaks) == _reference_regions(
        data, 1, -np.inf)


@ pytest.mark.fast
def test_chunk_missing_and_unread_points_break_connections():
    data = np.ones((4, 4), dtype=float)
    # Split the spectrum at row 2 but at all four columns, so the unread
    # column is interior rather than an outer edge.
    chunks = [(data[0:2, 0:2], (slice(0, 2), slice(0, 2))),
              (data[0:2, 2:4], (slice(0, 2), slice(2, 4))),
              (data[2:4, 0:2], (slice(2, 4), slice(0, 2)))]
    arr, sl = chunks[1]
    valid = np.ones(arr.shape, dtype=bool)
    valid[:, 0] = False
    chunks[1] = (arr, sl, valid)
    peaks = peakpick.pick_chunks(chunks, pthres=0.5, shape=data.shape)
    # The upper-left chunk is separated from the upper-right chunk by the
    # unread column, and the lower-right chunk is missing entirely.
    assert len(peaks) >= 2


@ pytest.mark.fast
def test_pick_chunks_entry_point_and_table_compatibility():
    data = _snake_spectrum()
    chunks = _quadrants(data)
    a = peakpick.pick(chunks=chunks, pthres=1, nthres=-1, shape=data.shape)
    b = peakpick.pick_chunks(chunks, pthres=1, nthres=-1, shape=data.shape)
    assert a.dtype.names == b.dtype.names
    assert _chunk_tuples(a) == _chunk_tuples(b)
    for name in ("Y_AXIS", "X_AXIS", "AREA", "VALUE", "POLARITY", "CHUNK",
                 "cID"):
        assert name in a.dtype.names


@ pytest.mark.fast
def test_chunk_picker_incremental_and_bare_arrays():
    data = _snake_spectrum()
    picker = peakpick.ChunkPicker(pthres=1, nthres=-1, shape=data.shape)
    for arr, sl in _quadrants(data):
        picker.add_chunk(arr, global_slices=sl)
    a = picker.finish()

    chunks = [arr for arr, _ in _quadrants(data)]
    slices = [sl for _, sl in _quadrants(data)]
    b = peakpick.pick_chunks(chunks, pthres=1, nthres=-1, shape=data.shape,
                             global_slices=slices)
    assert _chunk_tuples(a) == _chunk_tuples(b)


@ pytest.mark.fast
def test_chunked_thresholds_are_strict():
    data = np.array([[1., 1., 0.], [0., 0., 0.], [0., -1., -1.]])
    slack = [(data, (slice(0, 3), slice(0, 3)))]
    assert len(peakpick.pick_chunks(
        slack, pthres=1, nthres=-1, shape=data.shape)) == 0
    peaks = peakpick.pick_chunks(
        slack, pthres=0.5, nthres=-0.5, shape=data.shape)
    assert _chunk_tuples(peaks) == _reference_regions(data, 0.5, -0.5)


@ pytest.mark.fast
def test_chunked_three_dimensional():
    data = np.zeros((4, 4, 4), dtype=float)
    data[0, 0, 0] = 9
    data[0, 1, 0] = 5
    data[3, 3, 3] = -9
    chunks = [(data[:2], (slice(0, 2), slice(0, 4), slice(0, 4))),
              (data[2:], (slice(2, 4), slice(0, 4), slice(0, 4)))]
    peaks = peakpick.pick_chunks(chunks, pthres=1, nthres=-1,
                                 shape=data.shape)
    assert len(peaks) == 2
    assert peaks.dtype.names[:3] == ('Z_AXIS', 'Y_AXIS', 'X_AXIS')
    assert peaks.AREA.tolist() == [2, 1]


@ pytest.mark.fast
def test_chunked_table_false_and_aliases():
    data = _snake_spectrum()
    peaks = peakpick.pick_chunks(
        _quadrants(data), pthres=1, nthres=-1, shape=data.shape, table=False)
    assert isinstance(peaks, list)
    assert peaks[0]['AREA'] >= 1
    assert 'VOL' in peaks[0]

    # origin-based chunks
    arr, sl = _quadrants(data)[0]
    peakpick.pick_chunks(
        [(arr, (0, 0))], pthres=1, nthres=-1,
        shape=(4, 3))
