#!/usr/bin/env python
"""Reproduce the GSB1109-PERSONAL-60050 member-combined-volume scenario.

Builds one local combined volume with the three original python-snappy
generators in registry order:

    A  HadoopStreamCompressor / hadoop stream format
    B  plain snappy.compress (raw)
    C  StreamCompressor / Snappy framing format

Reserved retention bytes are placed outside every approved half-open member
interval, and two extra sources share a compressed prefix and decompressed
body (D=hadoop(X), E=raw(X); F/G are byte-identical raw twins).  The script
drives the required interleaving (open C + probe + pause, fully read B,
resume C), exercises a two-read hadoop resume and prints the warehouse
receipts: member format, finished body and frame/raw-slice input-output
intervals.  It exits non-zero if any check fails.

Run:  .venv/bin/python verify_member_volume.py
"""
from __future__ import print_function

import hashlib
import io
import os
import sys
import tempfile

import snappy
from snappy import snappy_formats as formats
from snappy.members import MemberCursor, MemberReader

RETENTION = b"\xa5RETENTION-RESERVED-NOT-APPROVED\x5a" * 12

BODY_A = b"A-hadoop-body-" * 40 + bytes(range(64))
BODY_B = (b"raw-B-" + bytes(range(256))) * 4
BODY_C = b"framed-C-body-" * 30
BODY_X = b"shared-source-X-" * 25
BODY_Y = b"twin-raw-Y-" * 60 + bytes(range(128)) * 2

SPECS = [
    ("A", "hadoop", BODY_A, "HadoopStreamCompressor"),
    ("B", "raw", BODY_B, "snappy.compress (raw)"),
    ("C", "framing", BODY_C, "StreamCompressor (framing)"),
    ("D", "hadoop", BODY_X, "HadoopStreamCompressor"),
    ("E", "raw", BODY_X, "snappy.compress (raw)"),
    ("F", "raw", BODY_Y, "snappy.compress (raw)"),
    ("G", "raw", BODY_Y, "snappy.compress (raw)"),
]

EXPECTED = {"A": "hadoop", "B": "raw", "C": "framed",
             "D": "hadoop", "E": "raw", "F": "raw", "G": "raw"}


def compress_with(kind, data):
    stream = io.BytesIO()
    formats.get_compress_function(kind)(io.BytesIO(data), stream)
    return stream.getvalue()


def build_volume():
    parts = [RETENTION]
    offset = len(RETENTION)
    registry = []
    for member_id, kind, body, generator in SPECS:
        blob = compress_with(kind, body)
        start = offset
        parts.append(blob)
        offset += len(blob)
        end = offset
        registry.append({"id": member_id, "kind": kind, "generator": generator,
                         "body": body, "blob": blob,
                         "start": start, "end": end})
        parts.append(RETENTION)
        offset += len(RETENTION)
    return b"".join(parts), registry


def preview(body, limit=48):
    shown = body[:limit]
    return shown.decode("utf-8", "replace").replace("\n", "\\n")


def print_receipt(receipt):
    print("  receipt id=%-1s format=%-7s interval=[%d,%d) compressed=%d bytes"
          % (receipt.member_id, receipt.format, receipt.start, receipt.end,
             receipt.end - receipt.start))
    digest = hashlib.sha256(receipt.body).hexdigest()[:16]
    print("    body: %d bytes  sha256:%s  preview=%r"
          % (receipt.output_length, digest, preview(receipt.body)))
    for frame in receipt.frames:
        out = frame.output_range
        out_text = "[%d,%d)" % out if out else "-"
        payload = frame.payload_range
        payload_text = " payload=%s" % ([payload[0], payload[1]]
                                       if payload else "")
        print("    frame %-14s input=[%d,%d) output=%s%s detail=%s"
              % (frame.kind, frame.input_start, frame.input_end, out_text,
                 payload_text, frame.detail))


def main():
    failures = []

    def check(condition, message):
        print(("  PASS " if condition else "  FAIL ") + message)
        if not condition:
            failures.append(message)

    volume, registry = build_volume()
    by_id = {item["id"]: item for item in registry}

    print("=" * 78)
    print("Combined volume: %d bytes, %d approved members, %d retention gaps"
          % (len(volume), len(registry), len(registry) + 1))
    print("=" * 78)
    for item in registry:
        print("  %s  %-8s generator=%-28s interval=[%d,%d) blob=%d"
              % (item["id"], item["kind"], item["generator"],
                 item["start"], item["end"], len(item["blob"])))

    with tempfile.TemporaryDirectory() as tmpdir:
        volume_path = os.path.join(tmpdir, "combined.snappy")
        with open(volume_path, "wb") as handle:
            handle.write(volume)

        print("\n-- Narrative interleaving: open C + probe, pause; read B; "
              "resume C --")
        c_item, b_item = by_id["C"], by_id["B"]
        reader_c = snappy.open_member(
            volume_path, c_item["start"], c_item["end"], member_id="C")
        fmt_c = reader_c.detect_format()
        print("  C probe -> format=%s cursor_pos=%d (after 10-byte header)"
              % (fmt_c, reader_c.cursor.tell()))
        check(fmt_c == "framed", "C classified as framed via auto path")
        check(reader_c.cursor.tell() == 10, "C paused at post-header position")
        check(reader_c.cursor.read_log == [(c_item["start"], 10)],
              "C probe consumed exactly the real 10-byte header")

        receipt_b = snappy.read_member(
            volume_path, b_item["start"], b_item["end"], member_id="B")
        print("  B opened, probed and fully read -> %s, body %d bytes"
              % (receipt_b.format, receipt_b.output_length))
        check(receipt_b.format == "raw", "B classified as raw via auto path")
        check(receipt_b.body == BODY_B, "B body matches original raw input")

        body_c = reader_c.read_all()
        receipt_c = reader_c.receipt()
        print("  C resumed from detected position -> %s, body %d bytes"
              % (receipt_c.format, receipt_c.output_length))
        check(body_c == BODY_C, "C resumed body matches original framed input")
        check(receipt_c.format == "framed", "C receipt format framed")
        check(receipt_c.frames[0].input_range ==
              (c_item["start"], c_item["start"] + 10),
              "C receipt reconciles the recognized first ten header bytes")
        check(receipt_c.frame_input_union == (c_item["start"], c_item["end"]),
              "C frame intervals union equals approved member interval")
        check(all(c_item["start"] <= off and off + length <= c_item["end"]
                  for off, length in reader_c.cursor.read_log),
              "C physical reads stay inside [C.start, C.end)")

        print("\n-- Hadoop A: probe may jump to member end; two-read resume "
              "at own head --")
        a_item = by_id["A"]
        cursor_a = MemberCursor(volume_path, a_item["start"], a_item["end"],
                                member_id="A")
        seeks = []
        original_seek = cursor_a.seek

        def traced_seek(offset, whence=os.SEEK_SET):
            result = original_seek(offset, whence)
            seeks.append((offset, whence, result))
            return result

        cursor_a.seek = traced_seek
        reader_a = MemberReader(cursor=cursor_a)
        fmt_a = reader_a.detect_format()
        end_seeks = [entry for entry in seeks if entry[1] == os.SEEK_END]
        print("  A probe -> format=%s; SEEK_END observations=%s; "
              "post-probe tell=%d"
              % (fmt_a, end_seeks, cursor_a.tell()))
        check(fmt_a == "hadoop", "A classified as hadoop via auto path")
        check(bool(end_seeks) and end_seeks[0][2] == a_item["end"] - a_item["start"],
              "hadoop probe seek-to-EOF lands on the member end")
        check(cursor_a.tell() == 0, "hadoop decode restarts at own member head")
        first_part = reader_a.read(50)
        rest = reader_a.read_all()
        check(first_part + rest == BODY_A and len(first_part) == 50,
              "A decoded across two read calls with correct body")
        receipt_a = reader_a.receipt()
        check(receipt_a.frames[0].input_range ==
              (a_item["start"], a_item["end"]),
              "A receipt registers the real hadoop block interval")

        print("\n-- Shared prefix / same body sources keep true identity --")
        receipt_d = snappy.read_member(
            volume_path, by_id["D"]["start"], by_id["D"]["end"], member_id="D")
        receipt_e = snappy.read_member(
            volume_path, by_id["E"]["start"], by_id["E"]["end"], member_id="E")
        receipt_f = snappy.read_member(
            volume_path, by_id["F"]["start"], by_id["F"]["end"], member_id="F")
        receipt_g = snappy.read_member(
            volume_path, by_id["G"]["start"], by_id["G"]["end"], member_id="G")
        check(by_id["D"]["blob"][8:] == by_id["E"]["blob"],
              "D(hadoop) payload and E(raw) share the identical compressed prefix")
        check(receipt_d.body == receipt_e.body == BODY_X,
              "D and E deliver the same decompressed body")
        check(receipt_d.frame_for_output(10).input_range ==
              (by_id["D"]["start"], by_id["D"]["end"]),
              "output offset 10 traces back to D's own hadoop interval")
        check(receipt_e.frame_for_output(10).input_range ==
              (by_id["E"]["start"], by_id["E"]["end"]),
              "output offset 10 traces back to E's own raw interval")
        check(receipt_f.frames[0].input_range !=
              receipt_g.frames[0].input_range and
              receipt_f.body == receipt_g.body == BODY_Y,
              "byte-identical F/G twins are receipted at their own intervals")

        print("\n-- Every member re-opened through the ordinary standalone auto "
              "path --")
        for item in registry:
            standalone = snappy.extract_member(
                volume_path, item["start"], item["end"])
            probe = io.BytesIO(standalone)
            decompress = formats.get_decompress_function("auto", probe)
            probe.seek(0)
            output = io.BytesIO()
            decompress(probe, output)
            detected, _ = formats.detect_auto_format(io.BytesIO(standalone))
            ok = output.getvalue() == item["body"] and \
                detected == EXPECTED[item["id"]]
            check(ok, "member %s standalone auto -> %s and body matches"
                  % (item["id"], detected))

        print("\n-- Warehouse receipts (format / body / registered intervals) --")
        for receipt in (receipt_a, receipt_b, receipt_c,
                       receipt_d, receipt_e, receipt_f, receipt_g):
            print_receipt(receipt)

        print("\n-- Read-audit: no cursor touched an unapproved neighbour --")
        ledger = snappy.build_ledger(volume_path, registry)
        ledger.read_all()
        violations = ledger.audit_reads()
        check(violations == [], "ledger audit found no out-of-interval reads")
        ledger.close()

    print("\n" + "=" * 78)
    if failures:
        print("VERIFICATION FAILED: %d check(s): %s"
              % (len(failures), failures))
        return 1
    print("ALL SCENARIO CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
