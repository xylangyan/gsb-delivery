"""Tests for the errata reindex ledger.

The small-material tests compare the compressed ledger against an independent
brute-force oracle that fully expands the batch, calls the registered tiktoken
``encode_ordinary``, and maps every token span back to byte provenance.  The
billion-scale tests verify that repeat segments are skipped arithmetically.
"""

from __future__ import annotations

import base64
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest
import tiktoken

from tiktoken.reindex_ledger import (
    Batch,
    Deletion,
    Errata,
    Insertion,
    ReindexLedger,
    Segment,
    uniform_tile_lengths,
)

ROOT = Path(__file__).resolve().parent.parent
PAT = r"[A-Za-z]+|[ \t\r\n\v\f]+|[^A-Za-z \t\r\n\v\f]+"
AA_RANK = 256


def aa_ranks() -> dict[bytes, int]:
    ranks = {bytes([value]): value for value in range(256)}
    ranks[b"aa"] = AA_RANK
    return ranks


def aa_encoding() -> tiktoken.Encoding:
    return tiktoken.Encoding(
        name="test-aa", pat_str=PAT, mergeable_ranks=aa_ranks(), special_tokens={}
    )


def make_encoding(ranks: dict[bytes, int], pat: str = PAT) -> tiktoken.Encoding:
    return tiktoken.Encoding(name="test-custom", pat_str=pat, mergeable_ranks=ranks, special_tokens={})


# ---------------------------------------------------------------------------
# Independent brute-force oracle
# ---------------------------------------------------------------------------

def expand_segments(segments: list[Segment]) -> bytes:
    return b"".join(seg.slice_bytes(0, seg.length) for seg in segments)


def oracle_ledger(segments, deletions, insertions, enc):
    """Return authoritative old/new token records and the retention map."""
    original = expand_segments(segments)
    total = len(original)

    deleted = bytearray(total)
    for start, end in deletions:
        for pos in range(start, end):
            deleted[pos] = 1

    insert_at: dict[int, list[tuple[int, bytes]]] = {}
    for ins_id, (position, data) in enumerate(insertions):
        insert_at.setdefault(position, []).append((ins_id, data))

    new_bytes = bytearray()
    provenance: list[tuple] = []  # ("O", orig_pos) | ("I", ins_id, offset)
    pos = 0
    while pos <= total:
        for ins_id, data in insert_at.get(pos, ()):
            for offset, value in enumerate(data):
                new_bytes.append(value)
                provenance.append(("I", ins_id, offset))
        if pos == total:
            break
        if not deleted[pos]:
            new_bytes.append(original[pos])
            provenance.append(("O", pos))
        pos += 1

    old_ids = enc.encode_ordinary(original.decode("ascii"))
    new_ids = enc.encode_ordinary(bytes(new_bytes).decode("ascii"))

    def records(ids):
        token_bytes = enc.decode_tokens_bytes(ids)
        result = []
        cursor = 0
        for rank, tb in zip(ids, token_bytes):
            result.append((rank, cursor, cursor + len(tb), tb))
            cursor += len(tb)
        return result

    old_recs = records(old_ids)
    new_recs = records(new_ids)

    def pure_orig_interval(ts, te):
        entries = provenance[ts:te]
        if entries and all(entry[0] == "O" for entry in entries):
            coords = [entry[1] for entry in entries]
            if coords == list(range(coords[0], coords[-1] + 1)):
                return coords[0], coords[-1] + 1
        return None

    new_index_by_span: dict[tuple[int, int], int] = {}
    new_pure: dict[int, tuple[int, int]] = {}
    for j, (rank, ts, te, _tb) in enumerate(new_recs):
        interval = pure_orig_interval(ts, te)
        if interval is not None:
            new_pure[j] = interval
            new_index_by_span.setdefault(interval, j)

    expected_old_to_new: dict[int, int | None] = {}
    expected_cause: dict[int, str] = {}
    deletion_ranges = list(deletions)
    for k, (rank, start, end, _tb) in enumerate(old_recs):
        match_j = None
        for j, (new_rank, _nts, _nte, _ntb) in enumerate(new_recs):
            if new_rank == rank and new_pure.get(j) == (start, end):
                match_j = j
                break
        expected_old_to_new[k] = match_j
        if match_j is None:
            if any(not (end <= d0 or start >= d1) for d0, d1 in deletion_ranges):
                expected_cause[k] = "deletion"
            else:
                expected_cause[k] = "realignment"

    return {
        "original": original,
        "new_bytes": bytes(new_bytes),
        "old_ids": old_ids,
        "new_ids": new_ids,
        "old_recs": old_recs,
        "new_recs": new_recs,
        "provenance": provenance,
        "expected_old_to_new": expected_old_to_new,
        "expected_cause": expected_cause,
    }


def ledger_from_parts(segments, deletions, insertions, enc):
    batch = Batch(segments)
    errata = Errata(
        [Deletion(d0, d1) for d0, d1 in deletions],
        [Insertion(p, data) for p, data in insertions],
    )
    return ReindexLedger(batch, errata, enc)


# ---------------------------------------------------------------------------
# Worked sample from the task statement
# ---------------------------------------------------------------------------

def test_sample_delete_only_loses_all_six_aa_before_b():
    enc = aa_encoding()
    segments = [Segment.repeat(ord("a"), 12), Segment.raw(b"b")]
    ledger = ledger_from_parts(segments, [(0, 1)], [], enc)

    assert ledger.old_plan.total_tokens == 7
    assert [ledger.old_token(k).rank for k in range(7)] == [AA_RANK] * 6 + [ord("b")]
    # 11 a's after the leftmost deletion -> five aa plus one leftover a, then b.
    assert [ledger.new_token(j).rank for j in range(7)] == [AA_RANK] * 5 + [ord("a"), ord("b")]
    assert ledger.retained_count() == 1

    for k in range(6):
        status = ledger.old_status(k)
        assert status["retained"] is False
        assert status["new_index"] is None
        assert status["cause"] == "deletion" if k == 0 else "realignment"
    assert ledger.old_status(6)["retained"] is True
    assert ledger.old_status(6)["new_index"] == 6

    new5 = ledger.new_location(5)
    assert new5["token_ascii"] == "a"
    assert new5["sources"] == [{"type": "orig", "start": 11, "end": 12}]
    assert ledger.new_location(6)["token_ascii"] == "b"


def test_sample_simultaneous_edits_restores_old_3_4_5():
    enc = aa_encoding()
    segments = [Segment.repeat(ord("a"), 12), Segment.raw(b"b")]
    ledger = ledger_from_parts(segments, [(0, 1)], [(6, b"a")], enc)

    assert ledger.retained_count() == 4
    for k in (3, 4, 5):
        status = ledger.old_status(k)
        assert status["retained"] is True
        assert status["new_index"] == k
        assert status["original_span"] == [2 * k, 2 * k + 2]
    assert ledger.old_status(6)["retained"] is True
    assert ledger.old_status(6)["new_index"] == 6

    assert ledger.old_status(0)["cause"] == "deletion"
    for k in (1, 2):
        assert ledger.old_status(k)["retained"] is False
        assert ledger.old_status(k)["cause"] == "realignment"

    groups = {(g.old_start, g.old_end): g for g in ledger.mapping_groups_list()}
    merged_retained = groups[(3, 7)]
    assert merged_retained.kind == "retained"
    assert (merged_retained.new_start, merged_retained.new_end) == (3, 7)
    assert merged_retained.count == 4

    mixed = ledger.mixed_provenance()
    assert len(mixed) == 1
    assert mixed[0].index == 2
    assert mixed[0].token_bytes == b"aa"
    assert [ref.to_dict() for ref in mixed[0].sources] == [
        {"type": "orig", "start": 5, "end": 6},
        {"type": "insert", "insertion": 0, "offset": [0, 1]},
    ]
    assert ledger.new_location(2)["retained_old"] is None

    # The ledger's token ranks must match the registered engine on the expanded
    # original and edited byte streams.
    oracle = oracle_ledger(segments, [(0, 1)], [(6, b"a")], enc)
    assert [ledger.old_token(k).rank for k in range(7)] == oracle["old_ids"]
    assert [ledger.new_token(j).rank for j in range(7)] == oracle["new_ids"]


def test_repeated_pairs_throughout_body_keep_mapping():
    enc = aa_encoding()
    body = b"aa aa " + b"a" * 24 + b"b" + b" aa" * 20
    segments = [Segment.raw(body)]
    ledger = ledger_from_parts(segments, [(0, 1)], [(6, b"a")], enc)
    oracle = oracle_ledger(segments, [(0, 1)], [(6, b"a")], enc)

    assert ledger.old_plan.total_tokens == len(oracle["old_ids"])
    assert ledger.new_plan.total_tokens == len(oracle["new_ids"])
    for k, expected_j in oracle["expected_old_to_new"].items():
        status = ledger.old_status(k)
        assert status["retained"] == (expected_j is not None)
        assert status["new_index"] == expected_j
        if expected_j is None:
            assert status["cause"] == oracle["expected_cause"][k]
    for j in range(ledger.new_plan.total_tokens):
        location = ledger.new_location(j)
        assert location["rank"] == oracle["new_ids"][j]


# ---------------------------------------------------------------------------
# Space boundary / merge-rank scenario
# ---------------------------------------------------------------------------

def test_space_deletion_parity_propagates_through_whole_run():
    ranks = aa_ranks()
    enc = make_encoding(ranks)
    original = b"a" * 101 + b" " + b"a" * 100  # space at [101, 102)
    segments = [Segment.raw(original)]
    ledger = ledger_from_parts(segments, [(101, 102)], [], enc)
    oracle = oracle_ledger(segments, [(101, 102)], [], enc)

    assert ledger.old_plan.total_tokens == 102
    assert ledger.new_plan.total_tokens == 101
    assert [ledger.new_token(j).rank for j in range(101)] == oracle["new_ids"]
    assert ledger.retained_count() == 50

    groups = ledger.mapping_groups_list()
    by_range = {(g.old_start, g.old_end): g for g in groups}
    assert by_range[(0, 50)].kind == "retained"
    assert (by_range[(0, 50)].new_start, by_range[(0, 50)].new_end) == (0, 50)
    assert by_range[(50, 51)].cause == "realignment"
    assert by_range[(51, 52)].cause == "deletion"
    tail = by_range[(52, 102)]
    assert tail.kind == "lost" and tail.cause == "realignment" and tail.count == 50

    for k, expected_j in oracle["expected_old_to_new"].items():
        assert ledger.old_status(k)["new_index"] == expected_j


def test_space_deletion_both_even_runs_resyncs():
    enc = aa_encoding()
    original = b"a" * 100 + b" " + b"a" * 100
    segments = [Segment.raw(original)]
    ledger = ledger_from_parts(segments, [(100, 101)], [], enc)
    assert ledger.retained_count() == 100
    statuses = [ledger.old_status(k) for k in range(ledger.old_plan.total_tokens)]
    aa_old = [k for k, status in enumerate(statuses)
              if ledger.old_token(k).token_bytes == b"aa"]
    retained_aa = [k for k in aa_old if statuses[k]["retained"]]
    assert len(retained_aa) == 100
    space_token = next(k for k in range(ledger.old_plan.total_tokens)
                       if ledger.old_token(k).token_bytes == b" ")
    assert ledger.old_status(space_token)["cause"] == "deletion"


def test_space_insertion_splits_run_chunks():
    enc = aa_encoding()
    original = b"a" * 200
    segments = [Segment.repeat(ord("a"), 200)]
    ledger = ledger_from_parts(segments, [], [(100, b" ")], enc)
    oracle = oracle_ledger(segments, [], [(100, b" ")], enc)

    assert [ledger.new_token(j).rank for j in range(ledger.new_plan.total_tokens)] == oracle["new_ids"]
    # The inserted space is its own whitespace token with insert provenance.
    space_locations = [ledger.new_location(j) for j in range(ledger.new_plan.total_tokens)
                       if ledger.new_token(j).token_bytes == b" "]
    assert len(space_locations) == 1
    assert space_locations[0]["sources"] == [
        {"type": "insert", "insertion": 0, "offset": [0, 1]}
    ]
    for k, expected_j in oracle["expected_old_to_new"].items():
        assert ledger.old_status(k)["new_index"] == expected_j


# ---------------------------------------------------------------------------
# Compressed uniform planner vs the engine
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(24))
def test_uniform_tile_planner_matches_engine(seed):
    rng = random.Random(seed)
    byte = rng.choice([97, 105, 111, 32])
    ranks = {bytes([value]): value for value in range(256)}
    extra_lengths = list(range(2, 7))
    rng.shuffle(extra_lengths)
    extra_tokens = []
    next_id = 256
    for length in extra_lengths:
        if rng.random() < 0.75:
            token = bytes([byte]) * length
            ranks[token] = next_id
            extra_tokens.append(token)
            next_id += 1
    priorities = list(range(256, 256 + len(extra_tokens)))
    rng.shuffle(priorities)
    for token, rank in zip(extra_tokens, priorities):
        ranks[token] = rank
    enc = make_encoding(ranks)

    for count in (1, 2, 3, 5, 7, 13, 99, 100, 4096, 4097, 5000, 20000, 50000, 120000):
        tiles = uniform_tile_lengths(byte, count, ranks)
        planned = [length for length, tile_count in tiles for _ in range(tile_count)]
        piece = bytes([byte]) * count
        expected = [len(tb) for tb in enc.decode_tokens_bytes(
            enc._core_bpe.encode_single_piece(piece)
        )]
        assert planned == expected, (seed, byte, count, tiles, expected[:20], planned[:20])


# ---------------------------------------------------------------------------
# Randomized end-to-end differential against the expansion oracle
# ---------------------------------------------------------------------------

def _random_rank_table(rng: random.Random) -> dict[bytes, int]:
    ranks = {bytes([value]): value for value in range(256)}
    alphabet = b"ab .,!"
    extra = []
    for _ in range(rng.randint(0, 14)):
        length = rng.randint(2, 4)
        token = bytes(rng.choice(alphabet) for _ in range(length))
        if token not in ranks:
            extra.append(token)
    priorities = list(range(256, 256 + len(extra)))
    rng.shuffle(priorities)
    for token, rank in zip(extra, priorities):
        ranks[token] = rank
    return ranks


def _random_case(rng: random.Random):
    segments = []
    for _ in range(rng.randint(1, 8)):
        if rng.random() < 0.5:
            byte = rng.choice([97, 98, 32, 46])
            count = rng.randint(1, 40)
            segments.append(Segment.repeat(byte, count))
        else:
            length = rng.randint(1, 24)
            data = bytes(rng.choice(b"ab .,!") for _ in range(length))
            segments.append(Segment.raw(data))
    total = sum(seg.length for seg in segments)

    deletions = []
    for _ in range(rng.randint(0, 3)):
        start = rng.randrange(total)
        end = min(total, start + rng.randint(1, 6))
        if all(end <= d0 or start >= d1 for d0, d1 in deletions):
            deletions.append((start, end))
    deletions.sort()

    insertions = []
    used_positions = set()
    for _ in range(rng.randint(0, 3)):
        for _try in range(10):
            position = rng.randrange(total + 1)
            if position not in used_positions:
                used_positions.add(position)
                break
        data = bytes(rng.choice(b"a b.") for _ in range(rng.randint(1, 4)))
        insertions.append((position, data))
    insertions.sort(key=lambda item: item[0])
    return segments, deletions, insertions


def test_randomized_ledger_matches_expansion_oracle():
    rng = random.Random(GSB_TEST_SEED)
    for trial in range(400):
        segments, deletions, insertions = _random_case(rng)
        ranks = _random_rank_table(rng)
        enc = make_encoding(ranks)
        ledger = ledger_from_parts(segments, deletions, insertions, enc)
        oracle = oracle_ledger(segments, deletions, insertions, enc)

        assert ledger.old_plan.total_tokens == len(oracle["old_ids"]), trial
        assert ledger.new_plan.total_tokens == len(oracle["new_ids"]), trial
        assert [ledger.old_token(k).rank for k in range(ledger.old_plan.total_tokens)] == oracle["old_ids"]
        assert [ledger.new_token(j).rank for j in range(ledger.new_plan.total_tokens)] == oracle["new_ids"]

        retained = 0
        for k, expected_j in oracle["expected_old_to_new"].items():
            status = ledger.old_status(k)
            assert status["retained"] == (expected_j is not None), (trial, k, status)
            assert status["new_index"] == expected_j, (trial, k)
            if expected_j is None:
                assert status["cause"] == oracle["expected_cause"][k], (trial, k)
            else:
                retained += 1
                assert status["rank"] == oracle["old_ids"][k]
        assert ledger.retained_count() == retained

        for j in range(ledger.new_plan.total_tokens):
            location = ledger.new_location(j)
            assert location["rank"] == oracle["new_ids"][j]
            expected_old = None
            for k, mapped_j in oracle["expected_old_to_new"].items():
                if mapped_j == j:
                    expected_old = k
            assert location["retained_old"] == expected_old


GSB_TEST_SEED = int(os.environ.get("GSB_TEST_SEED", "60156"))


# ---------------------------------------------------------------------------
# Billion-byte skip path
# ---------------------------------------------------------------------------

def test_giant_repeat_builds_compact_plan_and_queries_arithmetically():
    enc = aa_encoding()
    count = 10_000_000
    segments = [Segment.repeat(ord("a"), count), Segment.raw(b"b")]
    ledger = ledger_from_parts(segments, [(0, 1)], [(6, b"a")], enc)

    assert len(ledger.old_plan.groups) <= 4
    assert len(ledger.new_plan.groups) <= 6
    assert ledger.old_plan.total_tokens == count // 2 + 1
    assert ledger.retained_count() == (count // 2 - 3) + 1

    start = time.perf_counter()
    for k in (3, 1_000_000, count // 4, count // 2 - 1):
        status = ledger.old_status(k)
        assert status["retained"] is True
        assert status["new_index"] == k
        assert status["original_span"] == [2 * k, 2 * k + 2]
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0

    middle = count // 4
    location = ledger.new_location(middle)
    assert location["sources"] == [{"type": "orig", "start": 2 * middle, "end": 2 * middle + 2}]
    assert ledger.mixed_provenance() and ledger.mixed_provenance()[0].index == 2


@pytest.mark.skipif(os.environ.get("REINDEX_RUN_BILLION") != "1",
                    reason="set REINDEX_RUN_BILLION=1 to exercise 1e9 bytes")
def test_one_billion_repeat_skip():
    enc = aa_encoding()
    count = 1_000_000_000
    segments = [Segment.repeat(ord("a"), count), Segment.raw(b"b")]
    start = time.perf_counter()
    ledger = ledger_from_parts(segments, [(0, 1)], [(6, b"a")], enc)
    elapsed = time.perf_counter() - start
    assert elapsed < 10.0
    assert ledger.old_plan.total_tokens == 500_000_001
    assert ledger.retained_count() == 499_999_998
    status = ledger.old_status(400_000_000)
    assert status["retained"] and status["new_index"] == 400_000_000
    assert ledger.new_location(500_000_000)["token_ascii"] == "b"


def test_empty_errata_is_identity_mapping():
    enc = aa_encoding()
    segments = [Segment.raw(b"hello aa world"), Segment.repeat(ord("a"), 8)]
    ledger = ledger_from_parts(segments, [], [], enc)
    oracle = oracle_ledger(segments, [], [], enc)

    assert ledger.retained_count() == ledger.old_plan.total_tokens
    groups = ledger.mapping_groups_list()
    assert len(groups) == 1
    group = groups[0]
    assert group.kind == "retained"
    assert (group.old_start, group.old_end) == (0, ledger.old_plan.total_tokens)
    assert (group.new_start, group.new_end) == (0, ledger.new_plan.total_tokens)
    for k, expected_j in oracle["expected_old_to_new"].items():
        assert expected_j == k
        assert ledger.old_status(k)["new_index"] == k


def test_multiple_insertions_and_insertion_inside_deletion_gap():
    enc = aa_encoding()
    segments = [Segment.repeat(ord("a"), 10)]
    deletions = [(0, 2)]
    insertions = [(0, b"x"), (0, b"y"), (5, b"aa")]
    ledger = ledger_from_parts(segments, deletions, insertions, enc)
    oracle = oracle_ledger(segments, deletions, insertions, enc)

    assert ledger.new_plan.total_tokens == len(oracle["new_ids"])
    assert [ledger.new_token(j).rank for j in range(ledger.new_plan.total_tokens)] == oracle["new_ids"]
    assert ledger.new_location(0)["sources"] == [
        {"type": "insert", "insertion": 0, "offset": [0, 1]}
    ]
    assert ledger.new_location(1)["sources"] == [
        {"type": "insert", "insertion": 1, "offset": [0, 1]}
    ]
    mixed = ledger.mixed_provenance()
    mixed_sources = [tuple(ref.to_dict() for ref in rec.sources) for rec in mixed]
    expected_junction = (
        {"type": "orig", "start": 4, "end": 5},
        {"type": "insert", "insertion": 2, "offset": [0, 1]},
    )
    assert expected_junction in mixed_sources
    assert any(
        source[0]["type"] == "insert" and source[1]["type"] == "orig"
        for source in mixed_sources
    )
    for k, expected_j in oracle["expected_old_to_new"].items():
        assert ledger.old_status(k)["new_index"] == expected_j
    assert ledger.retained_count() == sum(j is not None for j in oracle["expected_old_to_new"].values())


def test_issued_old_indices_are_cross_checked():
    enc = aa_encoding()
    segments = [Segment.repeat(ord("a"), 12), Segment.raw(b"b")]
    batch = Batch(segments)
    errata = Errata([Deletion(0, 1)], [Insertion(6, b"a")])
    issued = enc.encode_ordinary((b"a" * 12 + b"b").decode("ascii"))
    ledger = ReindexLedger(batch, errata, enc, issued_old_ids=issued)
    assert ledger.issued_old_ids == issued
    with pytest.raises(ValueError, match="issued old token indices"):
        ReindexLedger(batch, errata, enc, issued_old_ids=[AA_RANK] * 6 + [ord("a")])


# ---------------------------------------------------------------------------
# Manifest / CLI
# ---------------------------------------------------------------------------

def test_manifest_json_roundtrip_and_cli_sample(tmp_path):
    manifest = {
        "encoding": {
            "name": "test-aa",
            "pat_str": PAT,
            "ranks": {base64.b64encode(bytes([b])).decode(): b for b in range(256)}
            | {base64.b64encode(b"aa").decode(): AA_RANK},
        },
        "batch": {"segments": [
            {"type": "repeat", "byte": "a", "count": 12},
            {"type": "raw", "text": "b"},
        ]},
        "errata": {
            "deletions": [{"start": 0, "end": 1}],
            "insertions": [{"position": 6, "text": "a"}],
        },
        "queries": {"old": [3, 4, 5], "new": [2]},
        "include_groups": True,
        "include_mixed": True,
    }
    task_path = tmp_path / "task.json"
    task_path.write_text(json.dumps(manifest), encoding="utf-8")

    ledger = ReindexLedger.from_json_file(str(task_path))
    assert ledger.retained_count() == 4
    report = ledger.report(queries=manifest["queries"])
    assert report["counts"]["retained"] == 4
    assert len(report["mapping_groups"]) >= 3
    assert report["queries"]["old"][0]["new_index"] == 3
    assert report["queries"]["new"][0]["sources"][0]["type"] == "orig"

    result = subprocess.run(
        [sys.executable, "-m", "reindex_ledger", str(task_path), "--count-retained"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    cli_report = json.loads(result.stdout)
    assert cli_report["counts"]["retained"] == 4
    assert cli_report["retained_count"] == 4


def test_cli_builtin_sample():
    result = subprocess.run(
        [sys.executable, "-m", "reindex_ledger", "--sample", "--groups", "--mixed"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["counts"]["old_tokens"] == 7
    assert report["counts"]["retained"] == 4
    assert report["counts"]["mixed_tokens"] == 1
    retained_ranges = [g for g in report["mapping_groups"] if g["kind"] == "retained"]
    assert (3, 7, 3) in {(g["old_start"], g["old_end"], g["new_start"]) for g in retained_ranges}
