#!python
# -*- coding: utf-8 -*-
"""Command line entry for offline CBOR catalog backfill.

Reads a JSON job description and writes either all new catalog files or a
rejection report.  Nothing is written unless every signed reference and every
reservation constraint holds.

Job format::

    {
      "catalogs":      [{"file_id": "...", "data": "<hex>"}],
      "appends":       [{"file_id": "...", "path": [0], "values": [...]}],
      "signed_ranges": [{"file_id": "...", "offset": 54, "length": 1}],
      "reservations":  [{"reservation_id": "R", "max_trim": 1,
                          "occurrences": [{"file_id": "...",
                                           "offset": 24, "length": 4}]}]
    }

Values are ordinary JSON values; to append an exact CBOR byte value use
``{"raw_cbor_hex": "..."}`` in place of a plain value.
"""

from __future__ import absolute_import

import argparse
import json
import os
import sys

from .backfill import (
    Append,
    BackfillError,
    Catalog,
    RawCBOR,
    Reservation,
    ReservationOccurrence,
    SignedRange,
    backfill,
)


def _value(item):
    if isinstance(item, dict) and "raw_cbor_hex" in item and len(item) == 1:
        return RawCBOR(bytes.fromhex(item["raw_cbor_hex"]))
    return item


def _load_job(path):
    with open(path, "rb") as fp:
        job = json.load(fp)
    catalogs = [Catalog(item["file_id"], bytes.fromhex(item["data"]))
                for item in job.get("catalogs", ())]
    appends = []
    for item in job.get("appends", ()):
        if "values" in item:
            values = [_value(v) for v in item["values"]]
            appends.append(Append(item["file_id"], item["path"],
                                  values=values))
        else:
            appends.append(Append(item["file_id"], item["path"],
                                  value=_value(item["value"])))
    ranges = [SignedRange(item["file_id"], item["offset"], item["length"])
              for item in job.get("signed_ranges", ())]
    reservations = []
    for item in job.get("reservations", ()):
        occurrences = [ReservationOccurrence(o["file_id"], o["offset"],
                                             o["length"])
                       for o in item.get("occurrences", ())]
        reservations.append(Reservation(item["reservation_id"],
                                        item["max_trim"], occurrences))
    return catalogs, appends, ranges, reservations


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Apply an offline CBOR catalog backfill batch.")
    parser.add_argument("job", help="JSON job description")
    parser.add_argument("-o", "--output-dir",
                        help="directory for published catalogs")
    parser.add_argument("--allow-overwrite", action="store_true",
                        help="replace catalog files already in the output dir")
    args = parser.parse_args(argv)

    catalogs, appends, ranges, reservations = _load_job(args.job)
    try:
        result = backfill(catalogs, appends, ranges, reservations)
    except BackfillError as exc:
        sys.stderr.write("backfill input error: {0}\n".format(exc))
        return 2

    report = result.as_dict()
    if not result.published:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True))
        sys.stdout.write("\n")
        return 1

    if args.output_dir:
        if not os.path.isdir(args.output_dir):
            sys.stderr.write("output directory does not exist\n")
            return 2
        for file_id, data in sorted(result.files.items(),
                                    key=lambda kv: str(kv[0])):
            name = "{0}.cbor".format(file_id)
            path = os.path.join(args.output_dir, name)
            if os.path.exists(path) and not args.allow_overwrite:
                sys.stderr.write(
                    "refusing to overwrite {0}; pass --allow-overwrite\n".format(
                        path))
                return 2
            with open(path, "wb") as fp:
                fp.write(data)
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
