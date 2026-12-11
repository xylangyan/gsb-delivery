# -*- coding: utf-8 -*-
"""Peak-memory guard for hundreds-of-MiB rearrangements.

Runs only when ``RUN_SLOW=1`` (the default suite stays fast).  It generates a
large source volume, runs the real CLI pipeline in a fresh interpreter and
asserts the child peak resident set stays under 128 MiB.
"""

import os
import resource
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_SLOW") != "1", reason="set RUN_SLOW=1 to run the large-file memory test"
)

LIMIT_BYTES = 128 * 1024 * 1024


def build_large_source(path, target_mb: int):
    target = target_mb * 1024 * 1024
    header = b"id,note,seq,zone,note\n"
    with open(path, "wb") as handle:
        handle.write(header)
    written = len(header)
    row_index = 0
    with open(path, "ab", buffering=1 << 20) as handle:
        while written < target:
            row_index += 1
            device_note = ("device-note-%010d-" % row_index) + ("x" * 120)
            manual_note = ("manual-note-%010d-" % row_index) + ("y" * 120)
            row = (
                f"row-{row_index:010d},{device_note},{row_index},zone-{row_index % 256},"
                f"{manual_note}\n"
            ).encode("ascii")
            handle.write(row)
            written += len(row)


def test_peak_memory_under_128mib(tmp_path):
    target_mb = int(os.environ.get("NS_MEMORY_MB", "160"))
    source = tmp_path / "huge.csv"
    archive = tmp_path / "arch"
    build_large_source(str(source), target_mb)
    size_mb = source.stat().st_size / (1024 * 1024)

    runner = (
        "import resource, sys;"
        "from note_swap import process_batch;"
        f"report = process_batch({str(source)!r}, {str(archive)!r}, marker='?', block_size=65536);"
        "assert report.status == 'ready', report.blockers;"
        "ru = resource.getrusage(resource.RUSAGE_SELF);"
        "rss = ru.ru_maxrss if sys.platform == 'darwin' else ru.ru_maxrss * 1024;"
        "print('MAXRSS_BYTES=%d' % rss);"
        "print('ROWS=%d' % report.port_checks['data_rows'])"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT
    completed = subprocess.run(
        [sys.executable, "-c", runner],
        capture_output=True,
        text=True,
        env=env,
        timeout=600,
    )
    sys.stdout.write(completed.stdout)
    sys.stderr.write(completed.stderr)
    assert completed.returncode == 0
    maxrss = None
    for line in completed.stdout.splitlines():
        if line.startswith("MAXRSS_BYTES="):
            maxrss = int(line.split("=", 1)[1])
    assert maxrss is not None
    assert maxrss < LIMIT_BYTES, f"peak RSS {maxrss / 1024 / 1024:.1f} MiB exceeds 128 MiB on {size_mb:.0f} MiB source"
    assert (archive / "swapped.csv").is_file()
