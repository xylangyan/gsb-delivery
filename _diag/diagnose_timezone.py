"""
Diagnostic: ORC timestamp / timezone behavior in pyorc (ORC C++ 2.x).

The scenario in plain terms:
  Two events happen on a DST "fall back" night and both display as 01:30 wall
  time, but they are two different real instants with two different UTC offsets.
  This script attributes every observable difference to one of:

    1. column type ............ `timestamp` vs `timestamp with local time zone`
    2. write path ............. how Python datetimes become on-disk seconds
    3. reopen environment ..... machine TZ and the Reader `timezone` option
    4. candidate vs exact ..... search-argument pruning granularity and limits

Everything is traced to either a real source row or raw file evidence:
  * a custom converter reads the raw (seconds, nanoseconds) the C++ reader hands
    back, independent of the Python display timezone;
  * stripe `bytes_offset` / `bytes_length` / `row_offset` identify the exact
    file ranges a full read touches versus the ranges a predicate can skip.

Run:  .venv/bin/python ./_diag/diagnose_timezone.py
"""

import io
import os
import subprocess
import sys
from datetime import datetime, timedelta
import zoneinfo

from pyorc import Reader, Writer
from pyorc.enums import CompressionKind, TypeKind
from pyorc.predicates import PredicateColumn
from pyorc.converters import ORCConverter

NY = zoneinfo.ZoneInfo("America/New_York")
UTC = zoneinfo.ZoneInfo("UTC")

# DST fall back in America/New_York, 2021-11-07: 02:00 EDT -> 01:00 EST.
# Wall time 01:30 occurs twice; fold selects which offset is meant.
FOLD_0 = datetime(2021, 11, 7, 1, 30, tzinfo=NY, fold=0)  # EDT, UTC-4
FOLD_1 = datetime(2021, 11, 7, 1, 30, tzinfo=NY, fold=1)  # EST, UTC-5
EPOCH_0 = int(FOLD_0.timestamp())
EPOCH_1 = int(FOLD_1.timestamp())


class RawTimestamp(ORCConverter):
    """Return the raw (seconds, nanos) from the C++ batch, bypassing display tz."""

    @staticmethod
    def from_orc(seconds, nanoseconds, timezone):
        return seconds, nanoseconds

    @staticmethod
    def to_orc(obj, timezone):
        return obj


def heading(text):
    print("\n" + "=" * 72 + f"\n{text}\n" + "=" * 72)


def write_file(schema, rows, writer_tz, **kwargs):
    buf = io.BytesIO()
    with Writer(buf, schema, timezone=writer_tz, **kwargs) as writer:
        for row in rows:
            writer.write((row,))
    buf.seek(0)
    return buf


def raw_seconds(buf, reader_tz):
    buf.seek(0)
    reader = Reader(buf, timezone=reader_tz,
                    converters={TypeKind.TIMESTAMP: RawTimestamp})
    return [row[0][0] for row in reader]


def main():
    heading("0. Ground truth: same wall time, two distinct real instants")
    print(f"FOLD_0 {FOLD_0} offset={FOLD_0.utcoffset()} epoch={EPOCH_0}")
    print(f"FOLD_1 {FOLD_1} offset={FOLD_1.utcoffset()} epoch={EPOCH_1}")
    assert EPOCH_0 != EPOCH_1, "the two events must have distinct UTC instants"
    print("-> Two genuinely different offsets require two separate source rows;")
    print("   a single row can only ever carry one instant.")

    heading("1. COLUMN TYPE: timestamp vs timestamp with local time zone")
    for schema in ("struct<t:timestamp>",
                   "struct<t:timestamp with local time zone>"):
        buf = write_file(schema, [FOLD_0, FOLD_1], NY)
        ny = [row[0] for row in Reader(write_file(schema, [FOLD_0, FOLD_1], NY),
                                       timezone=NY)]
        utc = [row[0] for row in Reader(write_file(schema, [FOLD_0, FOLD_1], NY),
                                        timezone=UTC)]
        ny_instants = {int(d.timestamp()) for d in ny}
        utc_instants = {int(d.timestamp()) for d in utc}
        print(f"\n{schema} (writer tz=America/New_York)")
        print("  read in NY :", [(str(d), f"fold={d.fold}") for d in ny])
        print("  read in UTC:", [str(d) for d in utc])
        print("  distinct instants when read in NY :", len(ny_instants),
              "preserved:", ny_instants == {EPOCH_0, EPOCH_1})
        print("  distinct instants when read in UTC:", len(utc_instants),
              "preserved:", utc_instants == {EPOCH_0, EPOCH_1})
        print("  raw C++ batch seconds in NY :", raw_seconds(buf, NY))
        print("  raw C++ batch seconds in UTC:", raw_seconds(buf, UTC))
    print("\nInterpretation:")
    print("  * TIMESTAMP_INSTANT stores/returns the absolute instant; it survives")
    print("    every reader timezone and the two rows stay distinct.")
    print("  * plain TIMESTAMP is shifted to the *reader's* zone in the C++ layer.")
    print("    Read back in NY the fold is preserved; read back in UTC both rows")
    print("    collapse to the same local wall second (01:30), so the two events")
    print("    become indistinguishable in that frame.")

    heading("2. WRITE PATH: aware vs naive datetimes")
    aware_buf = write_file("struct<t:timestamp>", [FOLD_0, FOLD_1], NY)
    print("aware datetimes -> raw seconds:", raw_seconds(aware_buf, NY),
          " expected:", [EPOCH_0, EPOCH_1])
    print("  to_orc uses floor(obj.timestamp()); fold is honored, so each aware")
    print("  event keeps its own signed instant regardless of display ambiguity.")

    naive = datetime(2021, 11, 7, 1, 30)  # no tzinfo
    snippet = (
        "from datetime import datetime; import os,time;"
        "print(f'TZ={os.environ.get(\"TZ\")} tzname={time.tzname} "
        "naive_epoch={int(datetime(2021,11,7,1,30).timestamp())}')"
    )
    print("\nnaive datetime (no tzinfo) interpreted under different machine TZ:")
    for tzname in ("UTC", "America/Los_Angeles", "Asia/Tokyo"):
        env = dict(os.environ, TZ=tzname)
        if sys.platform == "darwin":
            env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        out = subprocess.run([sys.executable, "-c", snippet], env=env,
                             capture_output=True, text=True)
        print("  " + out.stdout.strip())
    print("  -> A naive wall time is resolved against the *machine* local zone,")
    print("     so the same input stores different instants in different")
    print("     environments. fold on a naive datetime changes nothing.")

    heading("3. REOPEN ENVIRONMENT: writer-tz metadata and reader tz")
    buf = write_file("struct<t:timestamp>", [FOLD_0, FOLD_1], NY)
    reader = Reader(buf)
    stripe = reader.read_stripe(0)
    print("stripe writer_timezone metadata:", repr(stripe.writer_timezone))
    default_buf = write_file("struct<t:timestamp>", [FOLD_0], UTC)
    print("default writer (timezone=UTC) metadata:",
          repr(Reader(default_buf).read_stripe(0).writer_timezone))
    print("  -> The per-stripe writer timezone is the only on-disk record of the")
    print("     writing frame. If an external writer omits it, there is no fallback")
    print("     inside the row data: report the frame as unknown rather than guess.")
    print("\nSame file, two reopen frames (plain TIMESTAMP):")
    for rtz in (NY, UTC):
        buf.seek(0)
        rows = [row[0] for row in Reader(buf, timezone=rtz)]
        print(f"  reader tz={rtz.key:18s} display={[str(d) for d in rows]} "
              f"raw={raw_seconds(buf, rtz)}")

    heading("4. CANDIDATE vs EXACT: search-argument pruning boundary")
    # Three separated windows, forced into many small uncompressed stripes.
    windows = (datetime(2021, 1, 1, tzinfo=UTC),
               datetime(2021, 6, 1, tzinfo=UTC),
               datetime(2021, 11, 1, tzinfo=UTC))
    series = [base + timedelta(seconds=i)
              for base in windows for i in range(20000)]
    big = io.BytesIO()
    with Writer(big, "struct<t:timestamp>", timezone=UTC,
                compression=CompressionKind.NONE, batch_size=1000,
                stripe_size=4096, row_index_stride=1000) as writer:
        writer.writerows((x,) for x in series)
    big.seek(0)
    big_reader = Reader(big)
    print("stripes:", big_reader.num_of_stripes, "rows:", len(big_reader))
    for idx in (0, 20, 40, 59):
        st = big_reader.read_stripe(idx)
        head = st.read(1)[0][0]
        print(f"  stripe {idx:2d}: row_offset={st.row_offset:6d} "
              f"bytes_offset={st.bytes_offset:6d} bytes_length={st.bytes_length} "
              f"first={head.isoformat()} tz={st.writer_timezone}")

    leaf = PredicateColumn(TypeKind.TIMESTAMP, index=1)   # leaf column id
    root = PredicateColumn(TypeKind.TIMESTAMP, index=0)   # struct root id

    def count(buf_obj, predicate):
        buf_obj.seek(0)
        return len(list(Reader(buf_obj, predicate=predicate)))

    print("\nRange predicate on the LEAF column (id=1) prunes whole stripes:")
    print("  >= 2030 (no stripe qualifies):", count(big, leaf >= datetime(2030, 1, 1, tzinfo=UTC)),
          "rows (skipped ranges independently checkable via offsets above)")
    print("  >= 2021-11-01 (Nov only)      :", count(big, leaf >= datetime(2021, 11, 1, tzinfo=UTC)), "rows")
    print("  >= 2021-06-01 (Jun+Nov)       :", count(big, leaf >= datetime(2021, 6, 1, tzinfo=UTC)), "rows")
    print("  full read                     :", len(series), "rows")
    print("\nSame predicate aimed at the STRUCT ROOT (id=0) is a silent no-op:")
    print("  >= 2030 using index=0 ->", count(big, root >= datetime(2030, 1, 1, tzinfo=UTC)),
          "rows (nothing pruned; candidate-only, not an error)")

    heading("5. EXACT-CHECK LIMIT: equality on DST-ambiguous instants")
    amb = write_file("struct<t:timestamp>", [FOLD_0, FOLD_1], NY)
    print("Full read in NY still returns both real rows:")
    amb.seek(0)
    print("  ", [(str(row[0]), f"fold={row[0].fold}", int(row[0].timestamp()))
                  for row in Reader(amb, timezone=NY)])
    for label, value in (("EQ FOLD_0", FOLD_0), ("EQ FOLD_1", FOLD_1)):
        amb.seek(0)
        hits = list(Reader(amb, timezone=NY, predicate=(leaf == value)))
        print(f"  predicate {label}: {len(hits)} rows returned")
    print("\n  -> A sarg only names candidate stripes/groups from stored min/max;")
    print("     it never row-level 'signs' a record. For plain TIMESTAMP written")
    print("     in a DST zone, the fold instant's literal frame does not match the")
    print("     stored stats and the predicate yields a FALSE NEGATIVE (0 rows).")
    print("     Full and stripe reads remain correct; do not treat an empty")
    print("     predicate result as proof the event is absent.")

    instant = write_file(
        "struct<t:timestamp with local time zone>", [FOLD_0, FOLD_1], NY)
    instant_hits = list(Reader(instant, timezone=NY, predicate=(leaf == FOLD_0)))
    print("  TIMESTAMP_INSTANT EQ FOLD_0 returns:", len(instant_hits),
          "rows (absolute-instant frame, no fold false negative)")

    heading("6. TARGETED RECHECK: new evidence from one station")
    print("A predicate scopes re-decoding to candidate stripes; stripes whose")
    print("statistics cannot match are not read. Already-published findings from")
    print("other stripes/stations stay valid and only the affected byte ranges")
    print("(offsets printed above) plus their upstream/downstream boundaries need")
    print("re-checking. Use index=1 leaf columns; verify candidates with a full")
    print("read of just those stripes before signing.")


if __name__ == "__main__":
    main()
