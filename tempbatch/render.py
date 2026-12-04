"""ASCII manifest rendering, parsing and Pint re-read verification.

Layout (single-space separated, one record per line, strict fixed order)::

    F <fid> <unit> <places>      # one line per adopted format definition
    C <cid> <fid>                # one column reference per column
    R <row> <token...>           # one record per row, tokens in column order

Missing readings render as ``NA``.  The byte cost of a submission is the
length of this complete text encoded as ASCII, newlines included.  The
helper functions expose each line's exact byte contribution so the solver
can price shared format definitions without re-rendering whole manifests.
"""

from dataclasses import dataclass, field

import pint

from .model import FormatSpec
from .rounding import is_missing

_FORMAT_PREFIX = "F "
_COLUMN_PREFIX = "C "
_RECORD_PREFIX = "R "
_NEWLINE = 1


def format_line(spec):
    return f"{_FORMAT_PREFIX}{spec.fid} {spec.unit} {spec.places}\n"


def column_line(cid, spec):
    return f"{_COLUMN_PREFIX}{cid} {spec.fid}\n"


def token_cost(token):
    # One byte for the separating/trailing space accounting: a record line
    # is "R <row> " + " ".join(tokens) + "\n", i.e. prefix + sum(len+1).
    return len(token.encode("ascii")) + _NEWLINE


def render_manifest(batch, assignment, choices=None):
    """Render the complete manifest for a column -> FormatSpec assignment."""
    lines = []
    adopted = {}
    for cid in batch.columns:
        spec = assignment[cid]
        adopted.setdefault(spec.fid, spec)
    for fid in sorted(adopted):
        lines.append(format_line(adopted[fid]).rstrip("\n"))
    for cid, column in batch.columns.items():
        lines.append(column_line(cid, assignment[cid]).rstrip("\n"))
    for row in batch.rows:
        tokens = []
        for cid in batch.columns:
            column = batch.columns[cid]
            if row not in column.readings:
                tokens.append("NA")
            elif choices is not None:
                tokens.append(choices[cid].texts[row])
            else:
                tokens.append(assignment[cid].render_cell(column.readings[row]))
        lines.append(_RECORD_PREFIX + row + " " + " ".join(tokens))
    return "\n".join(lines) + "\n"


@dataclass
class ParsedManifest:
    formats: dict
    columns: dict
    rows: list
    records: dict = field(default_factory=dict)


def parse_manifest(text):
    """Parse a manifest back into formats, column references and records."""
    formats = {}
    columns = {}
    rows = []
    records = {}
    for line in text.splitlines():
        if not line:
            continue
        kind, _, rest = line.partition(" ")
        if kind == "F":
            fid, unit, places = rest.split()
            is_delta = unit.startswith("delta_")
            maker = FormatSpec.delta if is_delta else FormatSpec.absolute
            formats[fid] = maker(fid, unit, int(places))
        elif kind == "C":
            cid, fid = rest.split()
            columns[cid] = fid
        elif kind == "R":
            parts = rest.split()
            row = parts[0]
            rows.append(row)
            cids = list(columns)
            records[row] = dict(zip(cids, parts[1:]))
    return ParsedManifest(formats, columns, rows, records)


@dataclass
class VerifyReport:
    ok: bool
    cell_errors: list
    voucher_errors: list
    reread: dict


def verify(batch, text, ureg=None):
    """Re-read a manifest with Pint exactly as the receiving side does.

    Absolute tokens are parsed as Pint absolute temperatures; delta tokens
    as real ``delta_*`` quantities.  Each voucher difference is computed by
    subtracting the two re-read absolute quantities (Pint yields a delta
    unit natively) and compared with the signed re-read delta column.
    """
    ureg = ureg or pint.UnitRegistry()
    parsed = parse_manifest(text)
    reread = {}
    cell_errors = []
    for cid, fid in parsed.columns.items():
        spec = parsed.formats[fid]
        column = batch.columns[cid]
        ref_unit = "delta_degC" if spec.is_delta else "degC"
        reread[cid] = {}
        for row, token_row in parsed.records.items():
            token = token_row[cid]
            if is_missing(token):
                reread[cid][row] = None
                continue
            quantity = ureg.Quantity(f"{token} {spec.unit}")
            magnitude = float(quantity.to(ref_unit).magnitude)
            reread[cid][row] = magnitude
            true_ref = column.readings.get(row)
            if true_ref is not None and abs(magnitude - float(true_ref)) > float(column.tol):
                cell_errors.append(
                    f"{cid}/{row}: re-read {magnitude:.6g} vs origin "
                    f"{float(true_ref):.6g} {ref_unit}, tolerance {column.tol}"
                )

    voucher_errors = []
    for voucher in batch.vouchers:
        row = voucher.row
        picked = [reread[cid].get(row) for cid in
                  (voucher.minuend, voucher.subtrahend, voucher.delta)]
        if any(value is None for value in picked):
            continue
        minuend, subtrahend, delta = picked
        difference = minuend - subtrahend
        if abs(difference - delta) > float(voucher.tol):
            voucher_errors.append(
                f"{voucher.vid}: |({voucher.minuend}-{voucher.subtrahend}) "
                f"- {voucher.delta}| = {abs(difference - delta):.6g} "
                f"delta_degC > {voucher.tol}"
            )
        delta_true = batch.columns[voucher.delta].readings[row]
        if delta_true != 0 and (difference > 0) != (delta_true > 0):
            voucher_errors.append(
                f"{voucher.vid}: sign mismatch, difference {difference:.6g} "
                f"but signed delta origin {float(delta_true):.6g}"
            )

    return VerifyReport(
        not cell_errors and not voucher_errors,
        cell_errors,
        voucher_errors,
        reread,
    )
