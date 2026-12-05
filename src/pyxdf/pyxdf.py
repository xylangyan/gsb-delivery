# Authors: Christian Kothe & the Intheon pyxdf team
#          Chadwick Boulay
#          Tristan Stenner
#          Clemens Brunner
#
# License: BSD (2-clause)

"""Defines the function load_xdf, which imports XDF files.

This function is closely following the load_xdf reference implementation.
"""

import functools
import gzip
import io
import itertools
import logging
import struct
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from xml.etree.ElementTree import ParseError, fromstring

import numpy as np

__all__ = ["load_xdf"]

logger = logging.getLogger(__name__)


class StreamData:
    """Temporary per-stream data."""

    def __init__(self, xml):
        """Init a new StreamData object from a stream header."""
        fmts = {
            "double64": np.float64,
            "float32": np.float32,
            "string": object,
            "int32": np.int32,
            "int16": np.int16,
            "int8": np.int8,
            "int64": np.int64,
        }
        # number of channels
        self.nchns = int(xml["info"]["channel_count"][0])
        # nominal sampling rate in Hz
        self.srate = float(xml["info"]["nominal_srate"][0])
        # format string (int8, int16, int32, float32, double64, string)
        self.fmt = xml["info"]["channel_format"][0]
        # list of time-stamp chunks (each an ndarray, in seconds)
        self.time_stamps = []
        # list of time-series chunks (each an ndarray or list of lists)
        self.time_series = []
        # list of clock offset measurement times (in seconds)
        self.clock_times = []
        # list of clock offset measurement values (in seconds)
        self.clock_values = []
        # last observed time stamp, for delta decompression
        self.last_timestamp = 0.0
        # nominal sampling interval, in seconds, for delta decompression
        self.tdiff = 1.0 / self.srate if self.srate > 0 else 0.0
        self.effective_srate = 0.0
        # list of segments corresponding to detected time-stamp breaks
        # (each a tuple of start_idx, end_idx)
        self.segments = []
        # list of segments corresponding to detected clock resets (each
        # a tuple of start_idx, end_idx)
        self.clock_segments = []
        # pre-calc some parsing parameters for efficiency
        if self.fmt != "string":
            self.dtype = np.dtype(fmts[self.fmt])
            # little-endian view of the dtype, precomputed once because it is used
            # once per sample in _read_chunk3 (XDF sample data is little-endian)
            self.dtype_le = self.dtype.newbyteorder("<")
            # number of bytes to read from stream to handle one sample
            self.samplebytes = self.nchns * self.dtype.itemsize
            # layout of a sample with and without its time stamp, used in _read_chunk3
            # to parse whole chunks at once
            self.dtype_ts = np.dtype(
                [("flag", "u1"), ("ts", "<f8"), ("vals", self.dtype_le, (self.nchns,))]
            )
            self.dtype_nots = np.dtype(
                [("flag", "u1"), ("vals", self.dtype_le, (self.nchns,))]
            )


def verbose(func):
    """Apply the ``verbose`` argument of ``func`` to the logger for that call only.

    Without this, passing ``verbose`` leaves the level set on the module logger for
    the rest of the process, overriding whatever the application configured and
    breaking the documented meaning of ``verbose=None`` for every later call.
    """

    @functools.wraps(func)
    def wrapper(*args, verbose=None, **kwargs):
        if verbose is None:
            return func(*args, verbose=verbose, **kwargs)
        level = logger.level
        logger.setLevel(logging.DEBUG if verbose else logging.WARNING)
        try:
            return func(*args, verbose=verbose, **kwargs)
        finally:
            logger.setLevel(level)

    return wrapper


@verbose
def load_xdf(
    filename,
    select_streams=None,
    *,
    on_chunk=None,
    synchronize_clocks=True,
    handle_clock_resets=True,
    dejitter_timestamps=True,
    jitter_break_threshold_seconds=1,
    jitter_break_threshold_samples=500,
    clock_reset_threshold_seconds=5,
    clock_reset_threshold_stds=5,
    clock_reset_threshold_offset_seconds=1,
    clock_reset_threshold_offset_stds=10,
    winsor_threshold=0.0001,
    verbose=None,
):
    """Import an XDF file.

    This is an importer for multi-stream XDF (Extensible Data Format) recordings. All
    information covered by the XDF 1.0 specification is imported, plus any additional
    meta-data associated with streams or with the container file itself.

    See https://github.com/sccn/xdf/ for more information on XDF.

    The function supports several additional features, such as robust time
    synchronization, support for breaks in the data, as well as some other defects.

    Args:
        filename : Name of the file to import (*.xdf or *.xdfz).

        select_streams : int | list[int] | list[dict] | None
          One or more stream IDs to load. Accepted values are:
          - int or list[int]: load only specified stream IDs, e.g. select_streams=5
            loads only the stream with stream ID 5, whereas select_streams=[2, 4] loads
            only streams with stream IDs 2 and 4.
          - list[dict]: load only streams matching a query, e.g.
            select_streams=[{'type': 'EEG'}] loads all streams of type 'EEG'. Entries
            within a dict must all match a stream, e.g.
            select_streams=[{'type': 'EEG', 'name': 'TestAMP'}] matches streams with
            both type 'EEG' *and* name 'TestAMP'. If
            select_streams=[{'type': 'EEG'}, {'name': 'TestAMP'}], streams matching
            either the type *or* the name will be loaded.
          - None: load all streams (default).

        verbose : Passing True will set logging level to DEBUG, False will set it to
          WARNING, and None will use root logger level. The previous level is restored
          before this function returns, so the setting does not affect later calls or
          the rest of the application. (default: None)

        synchronize_clocks : Whether to enable clock synchronization based on
          ClockOffset chunks. (default: true)

        dejitter_timestamps : Whether to perform jitter removal for regularly sampled
          streams. (default: true)

        on_chunk : Function that is called for each chunk of data as it is being
          retrieved from the file; the function is allowed to modify the data (for
          example, sub-sample it). The four input arguments are (1) the matrix of
          [#channels x #samples] values (either numeric or 2D array of strings), (2) the
          vector of unprocessed local time stamps (one per sample), (3) the info struct
          for the stream (same as the .info field in the final output, but without the
          .effective_srate sub-field), and (4) the scalar stream number (1-based
          integers). The three return values are (1) the (optionally modified) data, (2)
          the (optionally modified) time stamps, and (3) the (optionally modified)
          header. (default: [])

        Parameters for advanced failure recovery in clock synchronization:

        handle_clock_resets : Whether the importer should check for potential resets of
          the clock of a stream (e.g. computer restart during recording, or hot-swap).
          Only useful if the recording system supports recording under such
          circumstances. (default: true)

        clock_reset_threshold_stds : A clock reset must be accompanied by a ClockOffset
          chunk being delayed by at least this many standard deviations from the
          distribution. (default: 5)

        clock_reset_threshold_seconds : A clock reset must be accompanied by a
          ClockOffset chunk being delayed by at least this many seconds. (default: 5)

        clock_reset_threshold_offset_stds : A clock reset must be accompanied by a
          ClockOffset difference that lies at least this many standard deviations from
          the distribution. (default: 10)

        clock_reset_threshold_offset_seconds : A clock reset must be accompanied by a
          ClockOffset difference that is at least this many seconds away from the
          median. (default: 1)

        winsor_threshold : A threshold above which the clock offsets will be treated
          robustly (i.e., like outliers), in seconds. (default: 0.0001)

        Parameters for jitter removal in the presence of data breaks:

        jitter_break_threshold_seconds : An interruption in a regularly-sampled stream
          of at least this many seconds will be considered as a potential break (if also
          the jitter_break_threshold_samples is crossed) and multiple segments will be
          returned. (default: 1)

        jitter_break_threshold_samples : An interruption in a regularly-sampled stream
          of at least this many samples will be considered as a potential break (if also
          the jitter_break_threshold_samples is crossed) and multiple segments will be
          returned. (default: 500)

    Returns:
        streams : list[dict] (one dict for each stream)
          Dicts have the following content:
          - 'time_series': Contains the time series as a [#Channels x #Samples] array of
            the type declared in ['info']['channel_format'].
          - 'time_stamps': Contains the time stamps for each sample (synced across
            streams).
          - 'info': Contains the meta-data of the stream (all values are strings).
          - 'name': Name of the stream.
          - 'type': Content type of the stream ('EEG', 'Events', ...).
          - 'channel_format': Value format ('int8', 'int16', 'int32', 'int64',
            'float32', 'double64', 'string').
          - 'nominal_srate': Nominal sampling rate of the stream (as declared by the
            device); zero for streams with irregular sampling rate.
          - 'effective_srate': Effective (measured) sampling rate of the stream if
            regular (otherwise omitted).
          - 'desc': Dict with any domain-specific meta-data.

        fileheader : Dict with file header contents in the 'info' field.

    Examples:
        >>> streams, fileheader = load_xdf('myrecording.xdf')
    """
    logger.info(f"Importing XDF file {filename}...")

    # if select_streams is an int or a list of int, load only streams associated with
    # the corresponding stream IDs
    # if select_streams is a list of dicts, use this to query and load streams
    # associated with these properties; matching happens when each stream header is
    # read, so that the file is only traversed once
    query = None
    if select_streams is None:
        pass
    elif isinstance(select_streams, int):
        select_streams = {select_streams}
    elif all(isinstance(elem, dict) for elem in select_streams):
        query = select_streams
        select_streams = set()  # filled with matching stream IDs while reading
    elif all(isinstance(elem, int) for elem in select_streams):
        select_streams = set(select_streams)
    else:
        raise ValueError(
            "Argument 'select_streams' must be an int, a list of ints, or a list of "
            "dicts."
        )

    # dict of returned streams, in order of appearance, indexed by stream id
    streams = {}
    # dict of per-stream temporary data (StreamData), indexed by stream id
    temp = {}
    # XML content of the file header chunk
    fileheader = None

    with open_xdf(filename) as f:
        # for each chunk
        while True:
            # noinspection PyBroadException
            try:
                # read [NumLengthBytes], [Length]
                chunklen = _read_varlen_int(f)
            except EOFError:
                break
            except Exception:
                logger.exception("Error reading chunk length")
                # if there's more data available (i.e. a read() succeeds), find the next
                # boundary chunk
                if f.read(1):
                    logger.warning(
                        "got zero-length chunk, scanning forward to next boundary "
                        "chunk."
                    )
                    # move the stream position one byte back
                    f.seek(-1, 1)
                    if _scan_forward(f):
                        continue
                logger.info("  reached end of file.")
                break

            # read [Tag]
            tag = struct.unpack("<H", f.read(2))[0]
            # only query the position and format the message when it is logged,
            # because this runs once per chunk
            log_str = " Read tag: %d at %d bytes, length=%d"
            StreamId = None
            if tag in [2, 3, 4, 6]:
                _streamid = f.read(4)
                try:
                    StreamId = struct.unpack("<I", _streamid)[0]
                except struct.error:
                    # we scan forward to next (hopefully) valid block in a bid to load
                    # as much of the file as possible If the StreamId could not be
                    # parsed correctly, it will be None. We therefore also need to
                    # continue, because otherwise we might end up in one the
                    # tag-specific branches which expect a valid StreamId
                    log_str += (
                        ", StreamId is corrupt, scanning forward to next boundary "
                        "chunk."
                    )
                    pos = f.tell() - len(_streamid)
                    logger.error(log_str, tag, pos, chunklen)
                    _scan_forward(f)
                    continue
                else:
                    # to be executed if no exception was raised
                    if logger.isEnabledFor(logging.DEBUG):
                        pos = f.tell() - len(_streamid)
                        log_str += ", StreamId=%d"
                        logger.debug(log_str, tag, pos, chunklen, StreamId)

            if (
                StreamId is not None
                and select_streams is not None
                and StreamId not in select_streams
                and not (tag == 2 and query is not None)  # header decides selection
            ):
                f.read(chunklen - 2 - 4)  # skip remaining chunk contents
                continue

            # read the chunk's [Content]...
            if tag == 1:
                # read [FileHeader] chunk
                xml_string = f.read(chunklen - 2)
                fileheader = _xml2dict(fromstring(xml_string))
            elif tag == 2:
                # read [StreamHeader] chunk...
                # read [Content]
                xml_string = f.read(chunklen - 6)
                decoded_string = xml_string.decode("utf-8", "replace")
                xml = fromstring(decoded_string)
                if query is not None:
                    info = _streaminfo(StreamId, _parse_streamheader(xml))
                    if not match_streaminfos([info], query):
                        continue
                    select_streams.add(StreamId)
                hdr = _xml2dict(xml)
                streams[StreamId] = hdr
                logger.debug("  found stream " + hdr["info"]["name"][0])
                # initialize per-stream temp data
                temp[StreamId] = StreamData(hdr)
            elif tag == 3:
                # read [Samples] chunk...
                # noinspection PyBroadException
                try:
                    nsamples, stamps, values = _read_chunk3(f, temp[StreamId], chunklen)
                    logger.debug("  reading [%d,%d]", temp[StreamId].nchns, nsamples)
                    # optionally send through the on_chunk function
                    if on_chunk is not None:
                        values, stamps, streams[StreamId] = on_chunk(
                            values, stamps, streams[StreamId], StreamId
                        )
                    # append to the time series...
                    temp[StreamId].time_series.append(values)
                    temp[StreamId].time_stamps.append(stamps)
                except Exception as e:  # noqa: BLE001 (tolerate any corruption in the chunk)
                    # an error occurred (perhaps a chopped-off file): emit a warning and
                    # scan forward to the next recognized chunk
                    logger.error(
                        f"found likely XDF file corruption ({e}), scanning forward to "
                        "next boundary chunk."
                    )
                    _scan_forward(f)
            elif tag == 6:
                # read [StreamFooter] chunk
                xml_string = f.read(chunklen - 6)
                try:
                    streams[StreamId]["footer"] = _xml2dict(fromstring(xml_string))
                except ParseError as e:
                    logger.error(
                        f"found likely XDF file corruption ({e}), ignoring corrupted "
                        "XML element in footer."
                    )
            elif tag == 4:
                # read [ClockOffset] chunk
                temp[StreamId].clock_times.append(struct.unpack("<d", f.read(8))[0])
                temp[StreamId].clock_values.append(struct.unpack("<d", f.read(8))[0])
            else:
                # skip other chunk types (Boundary, ...)
                f.read(chunklen - 2)

    if query is not None and not streams:
        raise ValueError("No matching streams found.")

    # Concatenate the signal across chunks
    for stream in temp.values():
        if stream.time_stamps:
            # stream with non-empty list of chunks
            stream.time_stamps = np.concatenate(stream.time_stamps)
            if stream.fmt == "string":
                stream.time_series = list(itertools.chain(*stream.time_series))
            else:
                stream.time_series = np.concatenate(stream.time_series)
        else:
            # stream without any chunks
            stream.time_stamps = np.zeros((0,))
            if stream.fmt == "string":
                stream.time_series = []
            else:
                stream.time_series = np.zeros((0, stream.nchns))

    # perform (fault-tolerant) clock synchronization if requested
    if synchronize_clocks:
        logger.info("  performing clock synchronization...")
        temp = _clock_sync(
            temp,
            handle_clock_resets,
            clock_reset_threshold_stds,
            clock_reset_threshold_seconds,
            clock_reset_threshold_offset_stds,
            clock_reset_threshold_offset_seconds,
            winsor_threshold,
        )

    # perform jitter removal if requested
    if dejitter_timestamps:
        logger.info("  performing jitter removal...")
        temp = _jitter_removal(
            temp,
            jitter_break_threshold_seconds,
            jitter_break_threshold_samples,
            stream_headers=streams,
        )
    else:
        for stream in temp.values():
            # initialize effective_srate in case jitter_removal was not selected
            if stream.srate != 0 and len(stream.time_stamps) > 1:
                duration = stream.time_stamps[-1] - stream.time_stamps[0]
                stream.effective_srate = (len(stream.time_stamps) - 1) / duration
            # initialize segment list in case jitter_removal was not selected
            if len(stream.time_stamps) > 0:
                stream.segments.append((0, len(stream.time_stamps) - 1))  # inclusive

    for k, stream in streams.items():
        tmp = temp[k]
        if "stream_id" in stream["info"]:  # this is non-standard
            logger.warning(
                "Found existing 'stream_id' key with value {} in StreamHeader XML. "
                "Using the 'stream_id' value {} from the beginning of the StreamHeader "
                "chunk instead.".format(stream["info"]["stream_id"], k)
            )
        if synchronize_clocks and tmp.segments != tmp.clock_segments:
            logger.warning(f"Stream {k}: Segments and clock-segments differ")
        stream["info"]["stream_id"] = k
        stream["info"]["effective_srate"] = tmp.effective_srate
        stream["info"]["segments"] = tmp.segments
        stream["info"]["clock_segments"] = tmp.clock_segments
        stream["time_series"] = tmp.time_series
        stream["time_stamps"] = tmp.time_stamps
        stream["clock_times"] = tmp.clock_times
        stream["clock_values"] = tmp.clock_values

    streams = [s for s in streams.values()]
    return streams, fileheader


def open_xdf(file):
    """Open XDF file for reading.
    :type file: str | pathlib.Path | io.RawIOBase
        File name or already opened file
    """

    if isinstance(file, (io.RawIOBase, io.BufferedIOBase)):
        if isinstance(file, io.TextIOBase):
            raise TypeError("file has to be opened in binary mode")
        f = file
    else:
        filename = Path(file)  # ensure convert to pathlib object
        # check absolute path after following symlinks
        if not filename.resolve().exists():
            raise FileNotFoundError(f"file {filename} does not exist.")

        if filename.suffix == ".xdfz" or filename.suffixes == [".xdf", ".gz"]:
            f = gzip.open(str(filename), "rb")  # noqa: SIM115 (returned open for caller)
        else:
            f = open(str(filename), "rb")  # noqa: SIM115 (returned open for caller)
    if f.read(4) != b"XDF:":  # magic bytes
        raise OSError(f"Invalid XDF file {file}")
    return f


def _read_chunk3(f, s, chunklen):
    # read [NumSampleBytes], [NumSamples]
    nsamples = _read_varlen_int(f)
    if s.fmt == "string":
        # allocate space
        stamps = np.zeros((nsamples,))
        # read a sample comprised of strings
        values = [[None] * s.nchns for _ in range(nsamples)]
        # for each sample...
        for k in range(nsamples):
            # read or deduce time stamp
            if f.read(1) != b"\x00":
                stamps[k] = struct.unpack("<d", f.read(8))[0]
            else:
                stamps[k] = s.last_timestamp + s.tdiff
            s.last_timestamp = stamps[k]
            # read the values
            for ch in range(s.nchns):
                raw = f.read(_read_varlen_int(f))
                values[k][ch] = raw.decode(errors="replace")
    else:
        # number of bytes left in the chunk after [Tag] (2 bytes), [StreamId] (4
        # bytes), [NumSampleBytes] (1 byte), and [NumSamples] (as many bytes as
        # _read_varlen_int just read into _read_varlen_int_buf)
        nbytes = chunklen - 7 - _read_varlen_int_buf[0]
        # each sample has a 1-byte flag, an optional 8-byte time stamp, and its values
        if nsamples * (1 + s.samplebytes) <= nbytes <= nsamples * (9 + s.samplebytes):
            buf = f.read(nbytes)
            samples = None
            if len(buf) == nbytes:
                samples = _parse_numeric_samples(buf, nsamples, s)
            if samples is None:
                # the chunk length does not match the time stamp flags (or the file
                # ends early), so go back and read the samples without relying on it
                f.seek(-len(buf), io.SEEK_CUR)
                samples = _read_numeric_samples(f, nsamples, s)
            stamps, values = samples
        else:
            # the chunk length does not match the number of samples, so read the
            # samples without relying on it
            stamps, values = _read_numeric_samples(f, nsamples, s)
        if nsamples:
            s.last_timestamp = stamps[-1]
    return nsamples, stamps, values


def _parse_numeric_samples(buf, nsamples, s):
    """Parse the numeric samples of a chunk from its bytes.

    Returns None if the time stamp flags do not match the number of bytes.
    """
    if len(buf) == nsamples * (9 + s.samplebytes):
        # every sample has a time stamp
        rec = np.frombuffer(buf, dtype=s.dtype_ts, count=nsamples)
        if not rec["flag"].all():
            return None
        stamps = rec["ts"].astype(np.float64)
        values = rec["vals"]
    elif len(buf) == nsamples * (1 + s.samplebytes):
        # no sample has a time stamp, so deduce them (summing sequentially like the
        # per-sample code path)
        rec = np.frombuffer(buf, dtype=s.dtype_nots, count=nsamples)
        if rec["flag"].any():
            return None
        stamps = np.full(nsamples, s.tdiff)
        stamps[0] += s.last_timestamp
        np.cumsum(stamps, out=stamps)
        values = rec["vals"]
    else:
        # only some samples have a time stamp, so walk through the samples in memory
        stamps = []
        parts = []
        last_timestamp = s.last_timestamp
        pos = 0
        try:
            for _ in range(nsamples):
                if buf[pos]:
                    last_timestamp = _unpack_timestamp(buf, pos + 1)[0]
                    pos += 9
                else:
                    last_timestamp += s.tdiff
                    pos += 1
                stamps.append(last_timestamp)
                parts.append(buf[pos : pos + s.samplebytes])
                pos += s.samplebytes
        except (IndexError, struct.error):  # ran past the end of the chunk
            return None
        if pos != len(buf):
            return None
        stamps = np.array(stamps)
        values = np.frombuffer(b"".join(parts), dtype=s.dtype_le)
        values = values.reshape(nsamples, s.nchns)
    # copy into a writable array of the native dtype
    return stamps, values.astype(s.dtype)


def _read_numeric_samples(f, nsamples, s):
    """Read the numeric samples of a chunk one by one."""
    stamps = np.zeros((nsamples,))
    values = np.zeros((nsamples, s.nchns), dtype=s.dtype)
    # read buffer
    raw = bytearray(s.samplebytes)
    last_timestamp = s.last_timestamp
    # for each sample...
    for k in range(nsamples):
        # read or deduce time stamp
        if f.read(1) != b"\x00":
            last_timestamp = struct.unpack("<d", f.read(8))[0]
        else:
            last_timestamp += s.tdiff
        stamps[k] = last_timestamp
        # read the values
        if f.readinto(raw) < len(raw):
            raise EOFError("unexpected end of file in samples chunk")
        # no fromfile(), see https://github.com/numpy/numpy/issues/13319
        values[k, :] = np.frombuffer(raw, dtype=s.dtype_le, count=s.nchns)
    return stamps, values


_read_varlen_int_buf = bytearray(1)
_unpack_timestamp = struct.Struct("<d").unpack_from


def _read_varlen_int(f):
    """Read a variable-length integer."""
    if not f.readinto(_read_varlen_int_buf):
        raise EOFError()
    nbytes = _read_varlen_int_buf[0]
    if nbytes == 1:
        return ord(f.read(1))
    elif nbytes == 4:
        return struct.unpack("<I", f.read(4))[0]
    elif nbytes == 8:
        return struct.unpack("<Q", f.read(8))[0]
    else:
        raise RuntimeError("invalid variable-length integer encountered.")


def _xml2dict(t):
    """Convert an attribute-less etree.Element into a dict."""
    dd = defaultdict(list)
    for dc in map(_xml2dict, list(t)):
        for k, v in dc.items():
            dd[k].append(v)
    return {t.tag: dd or t.text}


def _scan_forward(f):
    """Scan forward through file object until after the next boundary chunk."""
    blocklen = 2**20
    signature = bytes(
        [
            0x43,
            0xA5,
            0x46,
            0xDC,
            0xCB,
            0xF5,
            0x41,
            0x0F,
            0xB3,
            0x0E,
            0xD5,
            0x46,
            0x73,
            0x83,
            0xCB,
            0xE4,
        ]
    )
    while True:
        curpos = f.tell()
        block = f.read(blocklen)
        matchpos = block.find(signature)
        if matchpos != -1:
            f.seek(curpos + matchpos + len(signature))
            logger.debug("  scan forward found a boundary chunk.")
            return True
        if len(block) < blocklen:
            logger.debug("  scan forward reached end of file with no match.")
            return False


def _find_segment_indices(b_breaks):
    """Convert boundary breaks array to segment indices.

    Args:
        b_breaks : 1D bool array representing breaks between values.

    Returns:
        segments : list[tuple] (one tuple per segment)
          - tuple: inclusive start and end indices.

        start_idx : array
          - segment start indices

        end_idx : array
          - segment end indices
    """
    break_inds = np.where(b_breaks)[0]
    # Start: +1 to compensate for lost sample in np.diff
    start_idx = np.hstack(([0], break_inds + 1))
    # End: inclusive range (+1 will be required for slicing)
    end_idx = np.hstack((break_inds, len(b_breaks)))
    segments = list(zip(start_idx.tolist(), end_idx.tolist()))
    return segments, start_idx, end_idx


def _segment_clock_diff(diff, thresh_stds, thresh_secs):
    median = np.median(diff)
    diffs_shift = diff - median
    diffs_shift_abs = np.abs(diffs_shift)
    # Median absolute deviation
    mad = np.median(diffs_shift_abs) + np.finfo(float).eps
    # MAD-standardised distribution
    diffs_std = diffs_shift / mad
    cond1 = np.abs(diffs_std) > thresh_stds
    cond2 = diffs_shift_abs > thresh_secs
    b_break = cond1 & cond2
    return b_break


def _detect_clock_resets(
    stream,
    time_thresh_stds,
    time_thresh_secs,
    value_thresh_stds,
    value_thresh_secs,
):
    # First detect potential breaks in the synchronization data; this is
    # only necessary when the importer should be able to deal with
    # recordings where the computer that served a stream was restarted or
    # hot-swapped during an ongoing recording, or the clock was reset
    # otherwise.

    if len(stream.clock_times) <= 1:
        raise ValueError("Two or more clock offsets are required for reset detection")

    time_diff = np.diff(stream.clock_times)
    value_diff = np.diff(stream.clock_values)

    # Always segment at negative time intervals
    decreasing = time_diff < 0

    # Segment at time glitches
    time_glitch = _segment_clock_diff(
        time_diff,
        time_thresh_stds,
        time_thresh_secs,
    )

    # Segment at value glitches
    value_glitch = _segment_clock_diff(
        value_diff,
        value_thresh_stds,
        value_thresh_secs,
    )
    resets_at = decreasing | time_glitch & value_glitch

    # Determine segments: [start,end] index ranges between resets (inclusive)
    segments = _find_segment_indices(resets_at)[0]
    return segments


def _clock_sync(
    streams,
    handle_clock_resets=True,
    reset_threshold_stds=5,
    reset_threshold_seconds=5,
    reset_threshold_offset_stds=10,
    reset_threshold_offset_seconds=1,
    winsor_threshold=0.0001,
):
    for stream_id, stream in streams.items():
        if len(stream.time_stamps) > 0:
            clock_times = stream.clock_times
            clock_values = stream.clock_values
            if not clock_times:
                continue

            # Detect clock resets (e.g., computer restarts during recording) if
            # requested, this is only for cases where "everything goes wrong" during
            # recording note that this is a fancy feature that is not needed for normal
            # XDF compliance.
            if handle_clock_resets and len(clock_times) > 1:
                logger.debug(f" Handling clock resets stream: {stream_id}")
                ranges = _detect_clock_resets(
                    stream,
                    reset_threshold_stds,
                    reset_threshold_seconds,
                    reset_threshold_offset_stds,
                    reset_threshold_offset_seconds,
                )
            # Otherwise we just assume that there are no clock resets
            else:
                ranges = [(0, len(clock_times) - 1)]
            logger.debug(f"  Clock reset ranges: {ranges}")

            # Calculate clock offset mappings for each data range
            coef = []
            for range_i in ranges:
                if range_i[0] != range_i[1]:
                    start, stop = range_i[0], range_i[1] + 1
                    X = np.column_stack(
                        [
                            np.ones(stop - start),
                            np.array(clock_times[start:stop]) / winsor_threshold,
                        ]
                    )
                    y = np.array(clock_values[start:stop]) / winsor_threshold
                    try:
                        # noinspection PyTypeChecker
                        _coefs = _robust_fit(X, y)
                        _coefs[0] *= winsor_threshold
                    except np.linalg.LinAlgError:
                        logger.warning(
                            f"Stream {stream_id}: "
                            f"Clock offsets {range_i} cannot be used for synchronization"
                        )
                        _coefs = [0, 0]
                    coef.append(_coefs)
                else:
                    # Intercept for single sample segments
                    coef.append((clock_values[range_i[0]], 0))

            # Apply the correction to all time-stamps
            if len(ranges) == 1:
                stream.time_stamps += coef[0][0] + (coef[0][1] * stream.time_stamps)
                stream.clock_segments.append(
                    (0, len(stream.time_stamps) - 1)  # inclusive
                )
            else:
                # Assumes time-stamps are monotonically increasing
                ts_start = 0
                for coef_i, range_i in zip(coef, ranges):
                    stop = range_i[1] + 1
                    if stop < len(clock_times):
                        # Break at the first time-stamp that is closer to the next
                        # clock-time than the end of the current clock segment
                        current_end_t = clock_times[range_i[1]]
                        next_start_t = clock_times[stop]
                        cond = np.less(
                            np.abs(stream.time_stamps[ts_start:] - current_end_t),
                            np.abs(stream.time_stamps[ts_start:] - next_start_t),
                        )
                        if all(cond):
                            ts_stop = ts_start + len(cond)
                        else:
                            ts_stop = ts_start + np.argmin(cond).item()
                    else:
                        # Include all time-stamps from the last break until the end
                        ts_stop = len(stream.time_stamps)

                    if ts_start == ts_stop:
                        logger.warning(
                            f"Stream {stream_id}: "
                            f"No samples in clock offsets {range_i}, skipping..."
                        )
                    else:
                        stream.clock_segments.append((ts_start, ts_stop - 1))
                        ts_slice = slice(ts_start, ts_stop)
                        ts_start = ts_stop
                        stream.time_stamps[ts_slice] += (
                            coef_i[0] + coef_i[1] * stream.time_stamps[ts_slice]
                        )
    return streams


def _detect_breaks(stream, threshold_seconds=1.0, threshold_samples=500):
    """Detect breaks in the time_stamps of a stream.

    Returns:
        b_breaks : 1D bool array representing breaks between values.
    """
    diffs = np.diff(stream.time_stamps)

    b_breaks = np.abs(diffs) > np.max(
        (threshold_seconds, threshold_samples * stream.tdiff)
    )
    return b_breaks


def _stream_can_drop_samples(stream_meta):
    """Return True if stream metadata indicates samples can be dropped."""
    if not stream_meta:
        return False

    info = stream_meta.get("info", {})
    desc = info.get("desc")
    if not isinstance(desc, list) or len(desc) == 0 or not isinstance(desc[0], dict):
        return False

    synchronization = desc[0].get("synchronization")
    if (
        not isinstance(synchronization, list)
        or len(synchronization) == 0
        or not isinstance(synchronization[0], dict)
    ):
        return False

    can_drop_samples = synchronization[0].get("can_drop_samples")
    if not isinstance(can_drop_samples, list) or len(can_drop_samples) == 0:
        return False

    return str(can_drop_samples[0]).lower() == "true"


def _jitter_removal(
    streams,
    threshold_seconds=1,
    threshold_samples=500,
    stream_headers=None,
):
    for stream_id, stream in streams.items():
        stream.effective_srate = 0  # will be recalculated if possible
        nsamples = len(stream.time_stamps)
        if nsamples > 0:
            if stream.srate == 0:
                # Initialise default segment for irregular sampling rate streams
                stream.segments.append((0, nsamples - 1))  # inclusive
                continue

            # Streams that can drop samples (e.g., video/HMD) should not undergo linear
            # dejittering because it compresses dropped-frame intervals and can shift
            # the segment start substantially earlier.
            if _stream_can_drop_samples(
                None if stream_headers is None else stream_headers.get(stream_id)
            ):
                stream.segments.append((0, nsamples - 1))  # inclusive
                if nsamples > 1:
                    duration = stream.time_stamps[-1] - stream.time_stamps[0]
                    if duration > 0:
                        stream.effective_srate = (nsamples - 1) / duration
                continue

            # Find boundary breaks
            b_breaks = _detect_breaks(stream, threshold_seconds, threshold_samples)
            # Find segment indices
            segments, start_idx, stop_idx = _find_segment_indices(b_breaks)
            logger.debug(f" Stream {stream_id}: segments={len(segments)}")
            stream.segments.extend(segments)

            # Process each segment separately
            for start_i, stop_i in segments:
                # Calculate time stamps assuming constant intervals within each segment
                # (stop_i + 1 because we want inclusive closing range)
                n = stop_i - start_i + 1
                if n > 1:
                    # Closed-form least-squares line fit on centered sample indices
                    # (n * (n**2 - 1) / 12 is the sum of their squares)
                    y = stream.time_stamps[start_i : stop_i + 1]
                    idx = np.arange(n) - (n - 1) / 2
                    y_mean = np.mean(y)
                    slope = np.dot(idx, y - y_mean) / (n * (n**2 - 1) / 12)
                    y[:] = y_mean + slope * idx

            # Recalculate effective_srate if possible
            counts = (stop_idx + 1) - start_idx
            if np.any(counts > 1):
                # Calculate segment durations
                durations = stream.time_stamps[stop_idx] - stream.time_stamps[start_idx]
                # Calculate effective srate as weighted mean
                stream.effective_srate = np.sum(counts - 1) / np.sum(durations)

            srate, effective_srate = stream.srate, stream.effective_srate
            if np.abs(srate - effective_srate) / srate > 0.1:
                msg = (
                    "Stream %d: Calculated effective sampling rate %.4f Hz is different "
                    "from specified rate %.4f Hz."
                )
                logger.warning(msg, stream_id, effective_srate, srate)
    return streams


# noinspection PyTypeChecker
def _robust_fit(A, y, rho=1, iters=1000):
    """Perform a robust linear regression using the Huber loss function.

    solves the following problem via ADMM for x:
        minimize 1/2*sum(huber(A*x - y))

    Args:
        A : design matrix
        y : target variable
        rho : augmented Lagrangian variable (default: 1)
        iters : number of iterations to perform (default: 1000)

    Returns:
        x : solution for x

    Based on the ADMM Matlab codes also found at:
    http://www.stanford.edu/~boyd/papers/distr_opt_stat_learning_admm.html
    """
    A = np.copy(A)  # don't mutate input.
    offset = np.min(A[:, 1])
    A[:, 1] -= offset
    L = np.linalg.cholesky(np.dot(A.T, A))
    # the x-update solves (A'A) x = A'(y + z - u), so precompute (A'A)^-1 A'
    P = np.linalg.solve(L.T, np.linalg.solve(L, A.T))
    # the z-update is the Huber proximal operator, which makes the u-update
    # u = d - z = clip(d, -thresh, thresh) / (1 + rho), so z - u = d - 2u
    thresh = 1 + 1 / rho
    u = np.zeros_like(y)
    z_minus_u = np.zeros_like(y)
    x = np.zeros(A.shape[1])
    for k in range(iters):
        x = np.dot(P, y + z_minus_u)
        d = np.dot(A, x) - y + u
        u = np.clip(d, -thresh, thresh) / (1 + rho)
        z_minus_u = d - 2 * u
    x[0] -= x[1] * offset
    return x


def match_streaminfos(stream_infos, parameters, *, case_sensitive=True):
    """Find stream IDs matching specified criteria.

    Parameters
    ----------
    stream_infos : list of dicts
        List of dicts containing information on each stream. This information can be
        obtained using the function resolve_streams.
    parameters : list of dicts
        List of dicts containing key/values that should be present in streams.
        Examples:
          - [{"name": "Keyboard"}] matches all streams with a "name" field equal to
            "Keyboard".
          - [{"name": "Keyboard"}, {"type": "EEG"}] matches all streams with a "name"
            field equal to "Keyboard" and all streams with a "type" field equal to
            "EEG".
    case_sensitive : bool
        Whether or not matching of values corresponding to keys from `parameters` and
        the stream info should be done case sensitive. Defaults to `True`.

    Returns
    -------
    list of int
        A list of unique stream IDs matching the specified criteria.
    """
    matches = []
    match = False
    for request in parameters:
        for info in stream_infos:
            for key in request:
                if case_sensitive:
                    match = info[key] == request[key]
                else:
                    match = info[key].lower() == request[key].lower()
                if not match:
                    break
            if match:
                matches.append(info["stream_id"])

    return list(set(matches))  # unique values only


_STREAMINFO_CANDIDATE_FIELDS = (
    "name",
    "type",
    "source_id",
    "created_at",
    "uid",
    "session_id",
    "hostname",
    "channel_count",
    "channel_format",
    "nominal_srate",
)


class StreamQueryPlan(list):
    """A reusable ``select_streams`` query and the evidence behind it.

    The object is a list of query dictionaries for :func:`load_xdf` and also
    exposes the plan report as attributes (``plan.matches``) and string keys
    (``plan["matches"]``). If the request is impossible, the list is empty,
    ``feasible`` is ``False``, and ``query``/``select_streams`` are ``None``.
    """

    def __init__(self, entries, report):
        super().__init__(entries)
        self._report = dict(report)
        self._report["query"] = self if self._report["feasible"] else None
        self._report["select_streams"] = self._report["query"]

    @property
    def query(self):
        return self._report["query"]

    @property
    def select_streams(self):
        return self._report["select_streams"]

    def __getattr__(self, name):
        try:
            return self._report[name]
        except KeyError:
            raise AttributeError(name) from None

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return self._report[key]
            except KeyError:
                raise KeyError(key) from None
        return super().__getitem__(key)

    def get(self, key, default=None):
        return self._report.get(key, default)

    def keys(self):
        return self._report.keys()

    def items(self):
        return self._report.items()

    def to_select_streams(self):
        return self._report["query"]


class StreamQueryConflict(dict):
    """Two real headers that every allowed field cannot distinguish."""

    def __init__(self, *, fields, values, approved, forbidden):
        super().__init__(
            fields=tuple(fields),
            values=dict(values),
            approved=approved,
            forbidden=forbidden,
            first=approved,
            second=forbidden,
            reason="identical_allowed_fields",
        )

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def preview_select_streams(
    volumes,
    approved=None,
    forbidden=None,
    *,
    fields=None,
    case_sensitive=True,
    unreviewed="allow",
):
    """Preview a reusable ``select_streams`` query using stream headers only.

    Only StreamHeader chunks are read. Samples, footers, and clock offsets are
    skipped, so sample values never take part in stream selection.

    Args:
        volumes : path, file object, mapping, tuple, or sequence of them
          XDF/XDFZ files or opened binary files, in tie-breaking order. A volume
          may be a ``(filename, approved, forbidden)`` tuple or a mapping with
          those keys (or a plain filename when the tables are passed separately).
        approved, forbidden : mapping or sequence of mappings, optional
          One table per volume, mapping stream IDs to ``True`` (signed as
          approved), ``False`` (signed as forbidden), or ``None`` (unsigned).
          A collection of IDs means those IDs are signed. Stream IDs only locate
          headers inside their own volume; they are never query fields.
        fields : str or sequence of str, optional
          Candidate StreamHeader fields, defaulting to the public fields
          understood by ``match_streaminfos``: name, type, source_id,
          created_at, uid, session_id, hostname, channel_count,
          channel_format, and nominal_srate.
        case_sensitive : bool
          Compare values exactly like the native query does.
        unreviewed : bool or {"allow", "deny"}
          Whether streams in neither table may be selected. ``"deny"`` also
          forbidden them.

    Returns:
        StreamQueryPlan
          A list of non-empty dictionaries suitable for
          ``load_xdf(..., select_streams=...)``. It also carries ``feasible``,
          ``matches`` (volume index -> stream ID -> matching query indices),
          ``approved_matches`` (each approved stream and the exact conditions
          it matches), ``conflicts`` (evidence for approved and forbidden
          headers identical on every allowed field), ``volumes``, ``values``,
          ``fields``, and ``entry_count``. On conflict, ``query`` is ``None``.

    Raises:
        ValueError
          For unsupported fields or tables, duplicate IDs in one volume, or an
          approved stream that no allowed field can select.
    """
    allow_unreviewed = _parse_unreviewed(unreviewed)
    specs = _normalize_volumes(volumes, approved, forbidden)
    candidate_fields = _normalize_fields(fields)

    parsed = []
    for index, (filename, approved_table, forbidden_table) in enumerate(specs):
        infos = _read_stream_header_infos(filename)
        by_id = {}
        for info in infos:
            stream_id = info["stream_id"]
            if stream_id in by_id:
                raise ValueError(
                    f"Stream ID {stream_id} appears more than once in volume "
                    f"{filename!r}; stream IDs are only unique within a volume."
                )
            by_id[stream_id] = info
        for name, table in (
            ("approved", approved_table),
            ("forbidden", forbidden_table),
        ):
            missing = [stream_id for stream_id in table if stream_id not in by_id]
            if missing:
                raise ValueError(
                    f"{name.title()} stream ID(s) {missing} are not present in "
                    f"volume {filename!r}."
                )
        volume = {"index": index, "name": filename, "streams": []}
        for stream_id, info in by_id.items():
            declaration = _stream_declaration(
                stream_id,
                approved_table.get(stream_id),
                forbidden_table.get(stream_id),
            )
            volume["streams"].append(
                {
                    "stream_id": stream_id,
                    "declaration": declaration,
                    "info": info,
                    "volume": index,
                    "volume_name": filename,
                }
            )
        parsed.append(volume)

    values = _available_values(parsed, candidate_fields, case_sensitive)
    all_streams = [stream for volume in parsed for stream in volume["streams"]]
    approved_streams = [s for s in all_streams if s["declaration"] == "approved"]
    forbidden_streams = [
        s
        for s in all_streams
        if s["declaration"] == "forbidden"
        or (not allow_unreviewed and s["declaration"] == "unreviewed")
    ]
    if not approved_streams:
        raise ValueError("No approved streams were found in the supplied volumes.")

    conflicts = _find_conflicts(
        approved_streams, forbidden_streams, candidate_fields, case_sensitive
    )
    if conflicts:
        return _make_plan(
            parsed,
            [],
            conflicts,
            candidate_fields,
            values,
            case_sensitive,
        )

    query = _solve_query(
        all_streams,
        approved_streams,
        forbidden_streams,
        candidate_fields,
        values,
        case_sensitive,
    )
    if query is None:
        raise ValueError(
            "The approved streams cannot be selected without also selecting a "
            "forbidden stream using the allowed fields."
        )
    return _make_plan(
        parsed,
        query,
        [],
        candidate_fields,
        values,
        case_sensitive,
    )


def _parse_unreviewed(unreviewed):
    if isinstance(unreviewed, str):
        value = unreviewed.lower()
        if value in {"allow", "allowed", "include"}:
            return True
        if value in {"deny", "denied", "exclude"}:
            return False
        raise ValueError("unreviewed must be a bool or 'allow'/'deny'.")
    if isinstance(unreviewed, bool):
        return unreviewed
    raise ValueError("unreviewed must be a bool or 'allow'/'deny'.")


def _normalize_fields(fields):
    if fields is None:
        return list(_STREAMINFO_CANDIDATE_FIELDS)
    if isinstance(fields, str):
        fields = [fields]
    else:
        fields = list(fields)
    if not fields:
        raise ValueError("At least one candidate field is required.")
    if len(set(fields)) != len(fields):
        raise ValueError("Candidate fields must be unique.")
    unsupported = [f for f in fields if f not in _STREAMINFO_CANDIDATE_FIELDS]
    if unsupported:
        raise ValueError(
            f"Unsupported candidate field(s) {unsupported}; supported fields are "
            f"{list(_STREAMINFO_CANDIDATE_FIELDS)}."
        )
    return fields


def _normalize_volumes(volumes, approved, forbidden):
    if isinstance(volumes, (str, bytes, Path)) or hasattr(volumes, "read"):
        volumes = [volumes]
    else:
        volumes = list(volumes)
    approved_tables = _normalize_table_argument(approved, len(volumes))
    forbidden_tables = _normalize_table_argument(forbidden, len(volumes))

    specs = []
    for index, volume in enumerate(volumes):
        if isinstance(volume, Mapping):
            if "filename" in volume:
                filename = volume["filename"]
            elif "path" in volume:
                filename = volume["path"]
            else:
                raise ValueError("A volume mapping needs a 'filename' or 'path'.")
            specs.append(
                (
                    filename,
                    _coerce_table(volume.get("approved", approved_tables[index])),
                    _coerce_table(volume.get("forbidden", forbidden_tables[index])),
                )
            )
        elif isinstance(volume, tuple) and len(volume) == 3:
            specs.append(
                (volume[0], _coerce_table(volume[1]), _coerce_table(volume[2]))
            )
        else:
            specs.append((volume, approved_tables[index], forbidden_tables[index]))
    return specs


def _normalize_table_argument(tables, count):
    if tables is None:
        return [{} for _ in range(count)]
    if isinstance(tables, Mapping):
        tables = [tables] * count
    else:
        tables = list(tables)
        if not tables:
            return [{} for _ in range(count)]
        if len(tables) == 1 and count > 1:
            tables = tables * count
    if len(tables) != count:
        raise ValueError(f"Expected one table per volume ({count}), got {len(tables)}.")
    return [_coerce_table(table) for table in tables]


def _coerce_table(table):
    if table is None:
        return {}
    if isinstance(table, Mapping):
        coerced = {}
        for key, value in table.items():
            if value is not None and not isinstance(value, bool):
                raise ValueError("Table values must be True, False or None.")
            coerced[int(key)] = value
        return coerced
    values = list(table)
    if not values:
        return {}
    if all(isinstance(v, Mapping) and "stream_id" in v for v in values):
        coerced = {}
        for value in values:
            declaration = value.get("declaration", value.get("approved", True))
            if declaration not in {True, False, None}:
                raise ValueError("Table entries must carry True, False or None.")
            coerced[int(value["stream_id"])] = declaration
        return coerced
    return {int(stream_id): True for stream_id in values}


def _stream_declaration(stream_id, approved, forbidden):
    if approved is True and forbidden is True:
        raise ValueError(f"Stream {stream_id} is both approved and forbidden.")
    if forbidden is True or approved is False:
        return "forbidden"
    if approved is True or forbidden is False:
        return "approved"
    return "unreviewed"


def _available_values(volumes, fields, case_sensitive):
    values = {}
    for field in fields:
        grouped = {}
        for volume in volumes:
            for stream in volume["streams"]:
                value = stream["info"].get(field)
                key = _normalized(value, case_sensitive)
                if key not in grouped:
                    grouped[key] = {"value": value, "count": 0, "sources": []}
                grouped[key]["count"] += 1
                grouped[key]["sources"].append(
                    {"volume": volume["index"], "stream_id": stream["stream_id"]}
                )
        values[field] = list(grouped.values())
    return values


def _normalized(value, case_sensitive):
    if isinstance(value, str) and not case_sensitive:
        return value.lower()
    return value


def _find_conflicts(approved_streams, forbidden_streams, fields, case_sensitive):
    conflicts = []
    for approved in approved_streams:
        for forbidden in forbidden_streams:
            same = all(
                _normalized(approved["info"].get(field), case_sensitive)
                == _normalized(forbidden["info"].get(field), case_sensitive)
                for field in fields
            )
            if same:
                conflicts.append(
                    StreamQueryConflict(
                        fields=fields,
                        values={field: approved["info"].get(field) for field in fields},
                        approved=_header_evidence(approved),
                        forbidden=_header_evidence(forbidden),
                    )
                )
    return conflicts


def _header_evidence(stream):
    return {
        "volume": stream["volume"],
        "volume_name": stream["volume_name"],
        "stream_id": stream["stream_id"],
        "header": dict(stream["info"]),
    }


def _solve_query(
    streams,
    approved_streams,
    forbidden_streams,
    fields,
    values,
    case_sensitive,
):
    forbidden_ids = {id(stream) for stream in forbidden_streams}
    for size in range(1, len(fields) + 1):
        best_query = None
        best_key = None
        for field_indices in itertools.combinations(range(len(fields)), size):
            selected_fields = tuple(fields[i] for i in field_indices)
            if any(
                _signature_equal(a, f, selected_fields, case_sensitive)
                for a in approved_streams
                for f in forbidden_streams
            ):
                continue
            candidates = _candidate_entries(
                streams,
                approved_streams,
                forbidden_ids,
                selected_fields,
                field_indices,
                values,
                case_sensitive,
            )
            covered_indices = _minimum_cover(candidates, len(approved_streams))
            if covered_indices is None:
                continue
            ordered = sorted(covered_indices, key=lambda i: candidates[i]["rank"])
            key = tuple(candidates[i]["rank"] for i in ordered)
            if best_key is None or key < best_key:
                best_key = key
                best_query = [dict(candidates[i]["entry"]) for i in ordered]
        if best_query is not None:
            return best_query
    return None


def _signature_equal(first, second, fields, case_sensitive):
    return all(
        _normalized(first["info"].get(field), case_sensitive)
        == _normalized(second["info"].get(field), case_sensitive)
        for field in fields
    )


def _candidate_entries(
    streams,
    approved_streams,
    forbidden_ids,
    fields,
    field_indices,
    values,
    case_sensitive,
):
    candidates = []
    for subset_size in range(1, len(fields) + 1):
        for subset in itertools.combinations(range(len(fields)), subset_size):
            groups = {}
            for stream in streams:
                signature = tuple(
                    _normalized(stream["info"].get(field), case_sensitive)
                    for field in (fields[i] for i in subset)
                )
                group = groups.setdefault(
                    signature, {"approved": [], "forbidden": False, "first": None}
                )
                if id(stream) in forbidden_ids:
                    group["forbidden"] = True
                elif stream["declaration"] == "approved":
                    group["approved"].append(stream)
                    if group["first"] is None:
                        group["first"] = stream
                else:
                    # A rejected query is only rejected if it selects a forbidden
                    # header. Unreviewed headers have no say in the choice.
                    continue
            for group in groups.values():
                if group["forbidden"] or not group["approved"]:
                    continue
                first = group["first"]
                entry = {}
                for i in subset:
                    entry[fields[i]] = first["info"].get(fields[i])
                if any(value is None for value in entry.values()):
                    continue
                mask = 0
                for approved in group["approved"]:
                    mask |= 1 << _stream_index(approved_streams, approved)
                candidate_index = len(candidates)
                candidates.append(
                    {
                        "entry": entry,
                        "mask": mask,
                        "rank": (
                            len(subset),
                            tuple(field_indices[i] for i in subset),
                            tuple(
                                _value_rank(
                                    values, fields[i], entry[fields[i]], case_sensitive
                                )
                                for i in subset
                            ),
                            candidate_index,
                        ),
                    }
                )
    return candidates


def _value_rank(values, field, value, case_sensitive):
    key = _normalized(value, case_sensitive)
    for index, record in enumerate(values[field]):
        if _normalized(record["value"], case_sensitive) == key:
            return index
    return len(values[field])


def _stream_index(streams, stream):
    for index, candidate in enumerate(streams):
        if candidate is stream:
            return index
    raise ValueError("stream is not part of this plan")


def _minimum_cover(candidates, count):
    if count == 0:
        return []
    full = (1 << count) - 1
    options = [[] for _ in range(count)]
    for index, candidate in enumerate(candidates):
        mask = candidate["mask"]
        while mask:
            bit = (mask & -mask).bit_length() - 1
            options[bit].append(index)
            mask &= mask - 1
    if any(not items for items in options):
        return None

    best = None
    best_depth = count + 1
    best_key = None

    def search(uncovered, selected, depth):
        nonlocal best, best_depth, best_key
        if not uncovered:
            key = tuple(sorted(candidates[i]["rank"] for i in selected))
            if depth < best_depth or (
                depth == best_depth and (best_key is None or key < best_key)
            ):
                best = list(selected)
                best_depth = depth
                best_key = key
            return
        if depth > best_depth:
            return
        pivot = min(
            (bit for bit in range(count) if uncovered & (1 << bit)),
            key=lambda bit: len(
                [i for i in options[bit] if candidates[i]["mask"] & uncovered]
            ),
        )
        candidates_for_pivot = [
            i for i in options[pivot] if candidates[i]["mask"] & uncovered
        ]
        if not candidates_for_pivot:
            return
        max_add = max(
            (candidates[i]["mask"] & uncovered).bit_count()
            for i in candidates_for_pivot
        )
        if max_add == 0:
            return
        needed = (uncovered.bit_count() + max_add - 1) // max_add
        if depth + needed > best_depth:
            return
        candidates_for_pivot.sort(
            key=lambda i: (
                -(candidates[i]["mask"] & uncovered).bit_count(),
                candidates[i]["rank"],
            )
        )
        for candidate_index in candidates_for_pivot:
            search(
                uncovered & ~candidates[candidate_index]["mask"],
                selected + [candidate_index],
                depth + 1,
            )

    search(full, [], 0)
    if best is None:
        return None
    return best


def _make_plan(
    volumes,
    query,
    conflicts,
    candidate_fields,
    values,
    case_sensitive,
):
    matches = []
    approved_matches = []
    selected = []
    for volume in volumes:
        volume_matches = {}
        for stream in volume["streams"]:
            hit = [
                index
                for index, entry in enumerate(query)
                if _entry_matches(stream["info"], entry, case_sensitive)
            ]
            volume_matches[stream["stream_id"]] = hit
            if hit:
                selected.append(
                    {
                        "volume": volume["index"],
                        "volume_name": volume["name"],
                        "stream_id": stream["stream_id"],
                        "declaration": stream["declaration"],
                        "conditions": [dict(query[index]) for index in hit],
                    }
                )
            if stream["declaration"] == "approved":
                approved_matches.append(
                    {
                        "volume": volume["index"],
                        "volume_name": volume["name"],
                        "stream_id": stream["stream_id"],
                        "matches": hit,
                        "conditions": [dict(query[index]) for index in hit],
                        "header": dict(stream["info"]),
                    }
                )
        matches.append(volume_matches)

    used_fields = []
    for entry in query:
        for field in entry:
            if field not in used_fields:
                used_fields.append(field)
    feasible = bool(query) and not conflicts
    return StreamQueryPlan(
        query,
        {
            "feasible": feasible,
            "matches": matches,
            "approved_matches": approved_matches,
            "selected": selected,
            "conflicts": conflicts,
            "fields": used_fields,
            "candidate_fields": list(candidate_fields),
            "entry_count": len(query),
            "values": values,
            "volumes": volumes,
        },
    )


def _entry_matches(info, entry, case_sensitive):
    for key, value in entry.items():
        actual = info.get(key)
        if case_sensitive:
            if actual != value:
                return False
        elif isinstance(actual, str) and isinstance(value, str):
            if actual.lower() != value.lower():
                return False
        elif actual != value:
            return False
    return True


def _read_stream_header_infos(fname):
    infos = []
    with open_xdf(fname) as f:
        while True:
            try:
                chunklen = _read_varlen_int(f)
            except EOFError:
                break
            except Exception:
                logger.exception("Error reading chunk length")
                if f.read(1):
                    logger.warning(
                        "got zero-length chunk, scanning forward to next boundary "
                        "chunk."
                    )
                    f.seek(-1, 1)
                    if _scan_forward(f):
                        continue
                break
            tag = struct.unpack("<H", f.read(2))[0]
            if tag in (2, 3, 4, 6):
                stream_id = struct.unpack("<I", f.read(4))[0]
                if tag == 2:
                    xml_string = f.read(chunklen - 6)
                    try:
                        xml = fromstring(xml_string.decode("utf-8", "replace"))
                        infos.append(_streaminfo(stream_id, _parse_streamheader(xml)))
                    except (KeyError, TypeError, ValueError) as exc:
                        raise ValueError(
                            f"Invalid StreamHeader for stream {stream_id} in {fname!r}."
                        ) from exc
                else:
                    f.read(chunklen - 6)
            else:
                f.read(chunklen - 2)
    return infos


def plan_select_streams(*args, **kwargs):
    """Alias for :func:`preview_select_streams`."""
    return preview_select_streams(*args, **kwargs)


def build_select_streams(*args, **kwargs):
    """Return only the reusable query from :func:`preview_select_streams`."""
    return preview_select_streams(*args, **kwargs).select_streams


def resolve_stream_headers(fname):
    """Read only StreamHeader chunks and return their public fields as parsed.

    Unlike :func:`resolve_streams`, this stops at the header level: it skips
    samples, footers and clock offsets, and it reads optional fields such as
    ``created_at`` or ``hostname`` when they are present.

    Args:
        fname : str | pathlib.Path | io.RawIOBase
          XDF file or an opened binary file.

    Returns:
        list[dict]
          One dictionary per StreamHeader, with ``stream_id``, name, type,
          source_id, uid, created_at, session_id, hostname, channel_count,
          channel_format and nominal_srate when present.
    """
    return _read_stream_header_infos(fname)


def resolve_streams(fname):
    """Resolve streams in given XDF file.

    Parameters
    ----------
    fname : str
        Name of the XDF file.

    Returns
    -------
    stream_infos : list of dicts
        List of dicts containing information on each stream.
    """
    return parse_chunks(parse_xdf(fname))


def parse_xdf(fname):
    """Parse and return chunks contained in an XDF file.

    Parameters
    ----------
    fname : str
        Name of the XDF file.

    Returns
    -------
    chunks : list
        List of all chunks contained in the XDF file.
    """
    with open_xdf(fname) as f:
        chunks = list(_read_chunks(f))
    return chunks


def parse_chunks(chunks):
    """Parse chunks and extract information on individual streams."""
    streams = []
    for chunk in chunks:
        if chunk["tag"] == 2:  # stream header chunk
            streams.append(_streaminfo(chunk["stream_id"], chunk))
    return streams


def _streaminfo(stream_id, header):
    """Create stream info (as used by match_streaminfos) from parsed header fields."""
    return {
        "stream_id": stream_id,
        "name": header.get("name"),  # optional
        "type": header.get("type"),  # optional
        "source_id": header.get("source_id"),  # optional
        "created_at": header.get("created_at"),  # optional
        "uid": header.get("uid"),  # optional
        "session_id": header.get("session_id"),  # optional
        "hostname": header.get("hostname"),  # optional
        "channel_count": int(header["channel_count"]),
        "channel_format": header["channel_format"],
        "nominal_srate": float(header["nominal_srate"]),
    }


def _read_chunks(f):
    """Read and yield XDF chunks.

    Parameters
    ----------
    f : file handle
        File handle of XDF file.

    Yields
    ------
    chunk : dict
        XDF chunk.
    """
    while True:
        chunk = {}
        try:
            chunk["nbytes"] = _read_varlen_int(f)
        except EOFError:
            return
        chunk["tag"] = struct.unpack("<H", f.read(2))[0]
        if chunk["tag"] in [2, 3, 4, 6]:
            chunk["stream_id"] = struct.unpack("<I", f.read(4))[0]
            if chunk["tag"] == 2:  # parse StreamHeader chunk
                # if you edit, check for consistency with parsing in load_xdf
                msg = f.read(chunk["nbytes"] - 6).decode("utf-8", "replace")
                xml = fromstring(msg)
                chunk = {**chunk, **_parse_streamheader(xml)}
            else:  # skip remaining chunk contents
                f.seek(chunk["nbytes"] - 6, 1)
        else:
            f.seek(chunk["nbytes"] - 2, 1)  # skip remaining chunk contents
        yield chunk


def _parse_streamheader(xml):
    """Parse stream header XML."""
    return {el.tag: el.text for el in xml if el.tag != "desc"}
