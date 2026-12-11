# -*- coding: utf-8 -*-
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from note_swap import LockSet  # noqa: E402

CANONICAL_SOURCE = (
    b"id,note,area,note\n"
    b"r1,deviceA,zone1,manualB\n"
    b'r2,"",zone2,manual2\n'
    b"r3,device3,zone3,\n"
    b"r4,device4,zone4\n"
    b"r5,dev5,zone5,?\n"
    b'r6,"?",zone6,man6\n'
    b'r7,dev7,zone7,"line1\nline2"\n'
    b"r8,dev8,zone8, ?\n"
)

CANONICAL_EXPECTED_SWAPPED = (
    b"id,note,area,note\n"
    b"r1,manualB,zone1,deviceA\n"
    b'r2,manual2,zone2,""\n'
    b"r3,,zone3,device3\n"
    b"r4,?,zone4,device4\n"
    b"r5,?,zone5,dev5\n"
    b'r6,man6,zone6,"?"\n'
    b'r7,"line1\nline2",zone7,dev7\n'
    b"r8, ?,zone8,dev8\n"
)

CANONICAL_LOCKS = [{"row": 8, "role": "manual", "reason": "approved space spelling"}]


@pytest.fixture
def canonical_file(tmp_path):
    path = tmp_path / "inspection.csv"
    path.write_bytes(CANONICAL_SOURCE)
    locks_path = tmp_path / "locks.json"
    locks_path.write_text(json.dumps({"locks": CANONICAL_LOCKS}, ensure_ascii=False), encoding="utf-8")
    return {"source": str(path), "locks": str(locks_path), "tmp": tmp_path}


def run_cli(argv):
    from note_swap.cli import main

    return main(argv)


def locks_from_rules(rules):
    return LockSet.from_data({"locks": rules})
