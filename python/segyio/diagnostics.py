"""Re-openable diagnostics for SEG-Y geometry and trace identity.

The functions in this module take evidence from the file itself: the trace
header words, the sample values, and the label -> physical-trace mapping a
particular interpretation produces. Nothing here writes to the source file,
and geometry interpretation never reorders or copies traces.

A snapshot is a JSON-serializable description of one opening of a volume. It
can be written to disk and later compared with another snapshot, either from
the same file re-opened after a change, or from the same file opened with a
different geometry interpretation.
"""

import argparse
import contextlib
import hashlib
import json
import os
import sys

import numpy as np

import segyio
from . import TraceField

FORMAT = "segyio-diagnostic-v1"
DIFF_FORMAT = "segyio-diagnostic-diff-v1"

_HEADER_FIELDS = (
    "INLINE_3D",
    "CROSSLINE_3D",
    "offset",
    "CDP",
    "CDP_X",
    "CDP_Y",
    "SourceGroupScalar",
    "CoordinateUnits",
    "TRACE_SAMPLE_COUNT",
    "TRACE_SAMPLE_INTERVAL",
    "DelayRecordingTime",
)


def _field(name):
    return int(getattr(TraceField, name))


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _jsonable(value):
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, np.ndarray):
        return [_jsonable(x) for x in value.tolist()]
    if isinstance(value, (list, tuple)):
        return [_jsonable(x) for x in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return value


def _digest(data):
    return hashlib.sha256(bytes(data)).hexdigest()


def _file_digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _identity(source, digest_file):
    descriptor = getattr(source, "_datasource_descriptor", None)
    filename = getattr(descriptor, "filename", None)
    if filename is None and isinstance(source, (str, bytes, os.PathLike)):
        filename = os.fspath(source)

    if filename is None:
        return {"kind": "handle"}

    stat = os.stat(filename)
    identity = {
        "kind": "file",
        "path": os.path.abspath(os.fspath(filename)),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }
    if digest_file:
        identity["sha256"] = _file_digest(filename)
    return identity


def _trace_evidence(f, index, samples):
    evidence = {"trace": index}

    try:
        header = f.header[index]
    except Exception as exc:  # broken header is evidence in itself
        evidence["header_error"] = "{}: {}".format(type(exc).__name__, exc)
        return evidence

    for name in _HEADER_FIELDS:
        evidence[name] = _as_int(header[_field(name)])

    scalar = evidence.get("SourceGroupScalar", 0) or 0
    for raw_name in ("CDP_X", "CDP_Y"):
        raw = evidence.get(raw_name)
        if raw is None:
            continue
        if scalar > 0:
            evidence[raw_name + "_scaled"] = float(raw * scalar)
        elif scalar < 0:
            evidence[raw_name + "_scaled"] = float(raw / abs(scalar))
        else:
            evidence[raw_name + "_scaled"] = float(raw)

    if not samples:
        return evidence

    try:
        trace = f.trace[index]
        contiguous = np.ascontiguousarray(trace)
        evidence["sample_count"] = int(contiguous.size)
        evidence["samples_sha256"] = _digest(contiguous.tobytes())
        if contiguous.size:
            evidence["first_sample"] = float(contiguous[0])
            evidence["last_sample"] = float(contiguous[-1])
            evidence["sample_min"] = float(np.nanmin(contiguous))
            evidence["sample_max"] = float(np.nanmax(contiguous))
    except Exception as exc:
        evidence["trace_error"] = "{}: {}".format(type(exc).__name__, exc)

    return evidence


def _sorting_value(sorting):
    if sorting is None:
        return None
    try:
        return int(sorting)
    except (TypeError, ValueError):
        return None


def _label_map(ilines, xlines, offsets, sorting):
    """Physical trace index for every (iline, xline, offset) label."""
    ilines = [int(x) for x in ilines]
    xlines = [int(x) for x in xlines]
    offsets = [int(x) for x in offsets]

    sorting = _sorting_value(sorting)
    ni, nx, no = len(ilines), len(xlines), len(offsets)
    mapping = {}
    expected = {}

    for xi, xline in enumerate(xlines):
        for ii, iline in enumerate(ilines):
            for oi, offset in enumerate(offsets):
                if sorting == int(segyio.TraceSortingFormat.INLINE_SORTING):
                    index = ii * (nx * no) + xi * no + oi
                elif sorting == int(segyio.TraceSortingFormat.CROSSLINE_SORTING):
                    index = xi * (ni * no) + ii * no + oi
                else:
                    raise ValueError("unknown sorting {}".format(sorting))

                key = (iline, xline, offset)
                mapping[key] = index
                expected[index] = key

    return mapping, expected


def _geometry(f, evidence):
    """Describe the label table currently held by an open handle.

    ``evidence`` is the list of per-trace records; it supplies the real header
    values each label is checked against. This function never raises for an
    unusable geometry - the failure is recorded instead, because raw traces and
    their headers remain readable evidence.
    """
    ilines = f.ilines
    xlines = f.xlines
    offsets = f.offsets
    sorting = _sorting_value(f.sorting)

    if ilines is None or xlines is None or offsets is None:
        return {
            "available": False,
            "reason": "no geometry could be inferred or supplied",
            "sorting": sorting,
            "tracecount": int(f.tracecount),
        }

    ilines = [int(x) for x in ilines]
    xlines = [int(x) for x in xlines]
    offsets = [int(x) for x in offsets]

    result = {
        "available": True,
        "sorting": sorting,
        "ilines": ilines,
        "xlines": xlines,
        "offsets": offsets,
        "tracecount": int(f.tracecount),
    }

    if sorting not in (
        int(segyio.TraceSortingFormat.INLINE_SORTING),
        int(segyio.TraceSortingFormat.CROSSLINE_SORTING),
    ):
        result.update(available=False, reason="unknown sorting")
        return result

    try:
        mapping, expected = _label_map(ilines, xlines, offsets, sorting)
    except ValueError as exc:
        result.update(available=False, reason=str(exc))
        return result

    result["dimension_tracecount"] = len(mapping)
    result["dimensions_match"] = len(mapping) == int(f.tracecount)
    result["label_map"] = ["{}, {}, {} -> {}".format(*key, index)
                           for key, index in mapping.items()]
    result["map"] = {
        "{}, {}, {}".format(*key): index for key, index in mapping.items()
    }

    projected = []
    mismatches = []
    for index in range(min(int(f.tracecount), len(expected))):
        key = expected.get(index)
        actual = None
        if index < len(evidence):
            actual = (
                evidence[index].get("INLINE_3D"),
                evidence[index].get("CROSSLINE_3D"),
                evidence[index].get("offset"),
            )
        matches = actual is not None and key == actual
        projected.append({
            "trace": index,
            "label": list(key),
            "actual": list(actual) if actual is not None else None,
            "match": matches,
        })
        if actual is not None and not matches:
            mismatches.append(index)

    result["projection"] = projected
    result["mismatch_traces"] = mismatches
    result["mismatch_count"] = len(mismatches)
    return result


@contextlib.contextmanager
def _open_source(source, strict):
    if isinstance(source, segyio.SegyFile):
        yield source
        return

    with segyio.open(source, "r", strict=strict) as f:
        yield f


def snapshot(source, interpretation=None, samples=True, file_digest=True,
             strict=False):
    """Take a read-only, JSON-serializable snapshot of a SEG-Y volume.

    Parameters
    ----------
    source : path-like or segyio.SegyFile
        Volume to inspect. A path is opened read-only; the supplied file is
        never modified.
    interpretation : dict, optional
        Geometry to apply before describing the volume, with keys ``ilines``,
        ``xlines``, ``offsets`` and ``sorting``. This is the same information
        accepted by :meth:`segyio.SegyFile.interpret`, and only changes the
        label table in this opening - no samples are moved or rewritten.
    samples : bool
        Read every trace and record a sample digest. Disable for very large
        volumes that only need header evidence.
    file_digest : bool
        Hash the file contents so a later snapshot can prove whether the file
        itself changed.
    strict : bool
        Use strict geometry inference when opening a path. Defaults to False;
        an unusable geometry is then reported rather than raised.

    Returns
    -------
    report : dict
        JSON-serializable report. It contains the file identity, the binary
        header, per-trace header and sample evidence, and the geometry label
        table with its label -> trace projection.
    """
    with _open_source(source, strict) as f:
        report = {
            "format": FORMAT,
            "source": _identity(f if isinstance(source, segyio.SegyFile) else source,
                                file_digest),
            "tracecount": int(f.tracecount),
            "sample_count": int(len(f.samples)),
            "format_code": int(f.format),
            "format_name": str(f.format),
            "endian": getattr(f, "endian", None),
            "encoding": f.encoding,
            "ext_text_headers_count": int(f.ext_text_headers_count),
            "traceheader_count": int(f.traceheader_count),
        }

        try:
            report["binary_header"] = {
                str(int(key)): _as_int(value) for key, value in f.bin.items()
            }
        except Exception as exc:
            report["binary_header_error"] = "{}: {}".format(type(exc).__name__, exc)

        try:
            report["text_sha256"] = _digest(f.text[0])
        except Exception as exc:
            report["text_error"] = "{}: {}".format(type(exc).__name__, exc)

        # Geometry labels and strides before an explicit interpretation, when
        # the handle can still tell us. The label -> trace projection is
        # completed later, once the per-trace evidence is available.
        inferred = None
        if f.ilines is not None:
            inferred = _geometry(f, [])
            for key in ("projection", "mismatch_traces", "mismatch_count"):
                inferred.pop(key, None)

        applied = None
        if interpretation is not None:
            try:
                f.interpret(
                    interpretation["ilines"],
                    interpretation["xlines"],
                    interpretation.get("offsets"),
                    interpretation.get("sorting"),
                )
                applied = {"ok": True}
            except Exception as exc:
                applied = {
                    "ok": False,
                    "error": "{}: {}".format(type(exc).__name__, exc),
                }

        evidence = [_trace_evidence(f, i, samples) for i in range(int(f.tracecount))]
        report["traces"] = evidence
        report["geometry_inferred"] = inferred
        report["geometry"] = _geometry(f, evidence)
        report["interpretation_applied"] = applied
        report["readable"] = {
            "traces": len(evidence),
            "with_trace_errors": sum(1 for x in evidence if "trace_error" in x),
            "with_header_errors": sum(1 for x in evidence if "header_error" in x),
        }

        return _jsonable(report)


def _trace_diffs(baseline, current):
    headers = []
    samples = []
    errors = []

    b = {x["trace"]: x for x in baseline.get("traces", [])}
    c = {x["trace"]: x for x in current.get("traces", [])}

    for index in sorted(set(b) | set(c)):
        left, right = b.get(index), c.get(index)

        for name in _HEADER_FIELDS:
            lv = None if left is None else left.get(name)
            rv = None if right is None else right.get(name)
            if lv != rv:
                headers.append({
                    "trace": index,
                    "field": name,
                    "left": lv,
                    "right": rv,
                })

        left_digest = None if left is None else left.get("samples_sha256")
        right_digest = None if right is None else right.get("samples_sha256")
        # A snapshot taken with --no-samples carries no sample evidence; do
        # not turn that absence into a claim that the samples changed.
        def has_samples(report):
            traces = report.get("traces") or []
            return bool(traces) and all(
                "sample_count" in trace for trace in traces)

        comparable = has_samples(baseline) and has_samples(current)
        if comparable and left_digest != right_digest:
            samples.append({
                "trace": index,
                "left": left_digest,
                "right": right_digest,
                "left_first": None if left is None else left.get("first_sample"),
                "right_first": None if right is None else right.get("first_sample"),
            })

        left_error = None if left is None else (
            left.get("trace_error") or left.get("header_error"))
        right_error = None if right is None else (
            right.get("trace_error") or right.get("header_error"))
        if left_error != right_error:
            errors.append({
                "trace": index,
                "left": left_error,
                "right": right_error,
            })

    return headers, samples, errors


def _geometry_diff(baseline, current):
    left = baseline.get("geometry") or {}
    right = current.get("geometry") or {}

    result = {}
    available = {
        "left": bool(left.get("available")),
        "right": bool(right.get("available")),
    }
    if available["left"] != available["right"]:
        result["available"] = available

    for key in ("sorting", "ilines", "xlines", "offsets"):
        if left.get(key) != right.get(key):
            result[key] = {"left": left.get(key), "right": right.get(key)}

    left_map = left.get("map") or {}
    right_map = right.get("map") or {}

    added = [k for k in right_map if k not in left_map]
    removed = [k for k in left_map if k not in right_map]
    moved = [
        {"label": k, "left": left_map[k], "right": right_map[k]}
        for k in left_map
        if k in right_map and left_map[k] != right_map[k]
    ]

    if added:
        result["added_labels"] = added
    if removed:
        result["removed_labels"] = removed
    if moved:
        result["moved_labels"] = moved

    left_missing = _mismatch_traces(baseline)
    right_missing = _mismatch_traces(current)
    if left_missing != right_missing:
        result["mismatch_traces"] = {
            "left": left_missing,
            "right": right_missing,
        }

    return result


def _mismatch_traces(report):
    geometry = report.get("geometry") or {}
    if not geometry.get("available"):
        return None
    return geometry.get("mismatch_traces") or []


def compare(baseline, current):
    """Compare two snapshots and classify the differences.

    Differences that are visible in the file (file identity, header values or
    sample digests) are reported under ``file_changes``. Differences that only
    exist in the label table of this opening - a reinterpretation, or a cached
    view kept from an earlier opening - are reported under
    ``runtime_changes``. Sample changes never move samples between physical
    traces; they are always attached to the trace index they were read from.
    """
    for report in (baseline, current):
        if report.get("format") != FORMAT:
            raise ValueError("not a {} report".format(FORMAT))

    left_identity = baseline.get("source") or {}
    right_identity = current.get("source") or {}

    # A copied volume at another path is still the same content. Path, size and
    # modification time describe where and when it was read; the content hash
    # decides whether the bytes themselves changed. If either side was taken
    # without hashing, fall back to size, then to the header/sample evidence.
    content_changes = {}
    left_sha = left_identity.get("sha256")
    right_sha = right_identity.get("sha256")
    if left_sha is not None and right_sha is not None:
        if left_sha != right_sha:
            content_changes["sha256"] = {
                "left": left_sha,
                "right": right_sha,
            }
    elif left_identity.get("size") != right_identity.get("size"):
        content_changes["size"] = {
            "left": left_identity.get("size"),
            "right": right_identity.get("size"),
        }

    left_path = left_identity.get("path")
    right_path = right_identity.get("path")
    source_move = None
    if left_path != right_path:
        source_move = {"left": left_path, "right": right_path}

    if left_identity.get("mtime_ns") != right_identity.get("mtime_ns"):
        content_changes["mtime_ns"] = {
            "left": left_identity.get("mtime_ns"),
            "right": right_identity.get("mtime_ns"),
        }

    header_diffs, sample_diffs, error_diffs = _trace_diffs(baseline, current)
    geometry_diff = _geometry_diff(baseline, current)

    content_changed = any((content_changes.get("sha256"),
                           content_changes.get("size")))

    # File facts: anything that survives closing and re-opening the volume.
    # A path change alone, or a timestamp touched by copying, is not a change
    # of the file contents.
    file_changes = {
        "content": content_changes,
        "source_move": source_move,
        "headers": header_diffs,
        "samples": sample_diffs,
        "unreadable": error_diffs,
    }
    file_changed = any((content_changed, header_diffs, sample_diffs, error_diffs))

    # The label table difference is only runtime-only if no file fact
    # explains it. Header edits change which label a physical trace carries;
    # a sample rewrite does not touch labels at all, and must never be
    # reported as a session-only difference.
    geometry_explained_by_file = bool(
        header_diffs or error_diffs or content_changes.get("sha256"))

    runtime_changes = {
        "geometry": geometry_diff,
    }
    runtime_changed = bool(geometry_diff) and not geometry_explained_by_file
    if geometry_explained_by_file:
        runtime_changes["geometry_explained_by_file"] = True

    summary = {
        "file_identical": not content_changed,
        "same_path": source_move is None,
        "file_changed": file_changed,
        "runtime_only_changes": runtime_changed,
        "sample_write_is_file_change": bool(sample_diffs),
        "header_changes": len(header_diffs),
        "sample_changes": len(sample_diffs),
        "labels_moved": len(geometry_diff.get("moved_labels") or []),
        "labels_added": len(geometry_diff.get("added_labels") or []),
        "labels_removed": len(geometry_diff.get("removed_labels") or []),
    }

    return _jsonable({
        "format": DIFF_FORMAT,
        "file_changes": file_changes,
        "runtime_changes": runtime_changes,
        "summary": summary,
    })


def recheck(path, report, samples=True, file_digest=True):
    """Re-open ``path`` and compare it with a previously saved snapshot."""
    current = snapshot(path, samples=samples, file_digest=file_digest)
    return compare(report, current)


def write_json(report, path):
    """Write a snapshot or diff as UTF-8 JSON that can be read back later."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, sort_keys=True)
        f.write("\n")


def read_json(path):
    """Read a snapshot or diff written by :func:`write_json`."""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _summary(report, diff):
    lines = []
    if diff is None:
        lines.append("file: {}".format(report.get("source", {}).get("path")))
        lines.append("traces: {}, samples: {}".format(
            report.get("tracecount"), report.get("sample_count")))
        geom = report.get("geometry") or {}
        if geom.get("available"):
            lines.append("geometry: sorting={}, ilines={}, xlines={}, offsets={}".format(
                geom.get("sorting"), len(geom.get("ilines")),
                len(geom.get("xlines")), len(geom.get("offsets"))))
            lines.append("interpretation mismatches: {} of {} traces".format(
                geom.get("mismatch_count"), report.get("tracecount")))
        else:
            lines.append("geometry: unavailable ({})".format(geom.get("reason")))
        lines.append("readable traces: {}/{}".format(
            report.get("readable", {}).get("traces"),
            report.get("tracecount")))
        applied = report.get("interpretation_applied")
        if applied is not None:
            lines.append("interpretation applied: {}".format(applied))
        return "\n".join(lines)

    summary = diff["summary"]
    lines.append("file identical: {}".format(summary["file_identical"]))
    if not summary.get("same_path", True):
        lines.append("source path differs: {}".format(
            diff["file_changes"].get("source_move")))
    lines.append("file changed: {}".format(summary["file_changed"]))
    lines.append("runtime-only changes: {}".format(summary["runtime_only_changes"]))
    lines.append("header changes: {}, sample changes: {}".format(
        summary["header_changes"], summary["sample_changes"]))
    lines.append("labels added/removed/moved: {}/{}/{}".format(
        summary["labels_added"], summary["labels_removed"],
        summary["labels_moved"]))
    moved = diff["runtime_changes"]["geometry"].get("moved_labels") or []
    if moved:
        lines.append("first label moves: {}".format(
            ", ".join("{}: {} -> {}".format(x["label"], x["left"], x["right"])
                      for x in moved[:4])))
    return "\n".join(lines)


def _parse_labels(text):
    return [int(x) for x in text.split(",") if x.strip() != ""]


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m segyio.diagnostics",
        description="Read-only geometry and trace-identity diagnostics.",
    )
    parser.add_argument("file", help="SEG-Y volume to inspect")
    parser.add_argument("--json", metavar="PATH",
                        help="write the snapshot or diff as JSON")
    parser.add_argument("--baseline", metavar="PATH",
                        help="compare against a snapshot written earlier")
    parser.add_argument("--ilines", help="comma-separated label table")
    parser.add_argument("--xlines", help="comma-separated label table")
    parser.add_argument("--offsets", help="comma-separated label table")
    parser.add_argument("--sorting", help="'iline', 'crossline', 1 or 2")
    parser.add_argument("--no-samples", action="store_true",
                        help="skip per-trace sample evidence")
    parser.add_argument("--no-file-digest", action="store_true",
                        help="skip hashing the file contents")
    parser.add_argument("--quiet", action="store_true",
                        help="only write JSON, print nothing")

    args = parser.parse_args(argv)

    interpretation = None
    if any((args.ilines, args.xlines, args.offsets, args.sorting)):
        if not (args.ilines and args.xlines):
            parser.error("--ilines and --xlines are required together")
        offsets = _parse_labels(args.offsets) if args.offsets else None
        if offsets is None and args.sorting is None:
            parser.error("--offsets is required when the file is pre-stack")
        interpretation = {
            "ilines": _parse_labels(args.ilines),
            "xlines": _parse_labels(args.xlines),
            "offsets": offsets,
            "sorting": args.sorting if args.sorting is not None else 2,
        }

    report = snapshot(
        args.file,
        interpretation=interpretation,
        samples=not args.no_samples,
        file_digest=not args.no_file_digest,
    )

    diff = None
    if args.baseline is not None:
        baseline = read_json(args.baseline)
        diff = compare(baseline, report)

    if args.json is not None:
        write_json(diff if diff is not None else report, args.json)

    if not args.quiet:
        print(_summary(report, diff))

    return 0


if __name__ == "__main__":
    sys.exit(main())
