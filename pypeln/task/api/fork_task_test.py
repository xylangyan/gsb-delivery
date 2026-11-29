import asyncio
import time
import typing as tp

import pytest

import pypeln as pl

FILES = ["file-0", "file-1", "file-2"]
MAXSIZE = 1


def proofread(file: str) -> tp.List[str]:
    # file-0 splits into three proofread copies, file-1 comes up empty,
    # file-2 produces a single copy
    if file == "file-0":
        return ["file-0/page-0", "file-0/page-1", "file-0/page-2"]
    elif file == "file-1":
        return []
    else:
        return [f"{file}/page-0"]


def failing_proofread(file: str) -> tp.List[str]:
    # proofreading of file-0 ultimately fails so nothing is delivered for it
    if file == "file-0":
        return []
    return proofread(file)


def catalog_entry(copy: str, element_index: tuple, seen: set) -> tp.Iterable[str]:
    # one catalog entry per file, written once the original number of its
    # first page is confirmed
    file_no = element_index[0]

    if file_no not in seen:
        seen.add(file_no)
        yield f"catalog-of-{file_no}"


def make_pipeline(proofread_fn=proofread, maxsize=MAXSIZE):
    source = pl.task.from_iterable(FILES, maxsize=maxsize)
    copies = pl.task.flat_map(proofread_fn, source, workers=1, maxsize=maxsize)

    proof_branch, catalog_branch = pl.task.fork(copies, branches=2, maxsize=maxsize)

    catalog = pl.task.flat_map(
        catalog_entry,
        catalog_branch,
        workers=1,
        maxsize=maxsize,
        on_start=lambda: dict(seen=set()),
    )

    proof_out = pl.task.ordered(proof_branch, stream=True)
    catalog_out = pl.task.ordered(catalog, stream=True)

    return proof_out, catalog_out


def consume_interleaved(stage_a, stage_b):
    results_a, results_b = [], []
    active = [(iter(stage_a), results_a), (iter(stage_b), results_b)]

    while active:
        for iterator, results in active[:]:
            try:
                results.append(next(iterator))
            except StopIteration:
                active.remove((iterator, results))

    return results_a, results_b


EXPECTED_PROOFS = [
    "file-0/page-0",
    "file-0/page-1",
    "file-0/page-2",
    pl.task.Missing(index=(1,)),
    "file-2/page-0",
]
EXPECTED_CATALOG = [
    "catalog-of-0",
    pl.task.Missing(index=(1,)),
    "catalog-of-2",
]


def test_fork_interleaved_consumers_finish_in_order():
    proof_out, catalog_out = make_pipeline()

    proofs, catalog = consume_interleaved(proof_out, catalog_out)

    assert proofs == EXPECTED_PROOFS
    assert catalog == EXPECTED_CATALOG


@pl.task.utils.run_test_async
async def test_fork_interleaved_async_consumers_finish_in_order():
    proof_out, catalog_out = make_pipeline()
    proofs, catalog = [], []

    async def consume(stage, results):
        async for elem in stage:
            results.append(elem)

    await asyncio.gather(
        consume(proof_out, proofs), consume(catalog_out, catalog)
    )

    assert proofs == EXPECTED_PROOFS
    assert catalog == EXPECTED_CATALOG


def test_fork_cancelled_branch_releases_only_its_own_data():
    proof_out, catalog_out = make_pipeline()

    catalog_iter = iter(catalog_out)

    # the catalog caller cancels before finishing file-0
    assert next(catalog_iter) == "catalog-of-0"
    catalog_iter.close()

    # the proofreading caller keeps receiving everything, including the
    # remaining two copies of file-0
    assert list(proof_out) == EXPECTED_PROOFS


@pl.task.utils.run_test_async
async def test_fork_cancelled_branch_releases_only_its_own_data_async():
    proof_out, catalog_out = make_pipeline()

    catalog_iter = catalog_out.__aiter__()
    assert await catalog_iter.__anext__() == "catalog-of-0"
    await catalog_iter.aclose()

    proofs = [elem async for elem in proof_out]

    assert proofs == EXPECTED_PROOFS


def test_fork_failed_file_keeps_its_position():
    proof_out, catalog_out = make_pipeline(proofread_fn=failing_proofread)

    proofs, catalog = consume_interleaved(proof_out, catalog_out)

    # file-0 is flagged as not fully delivered and file-2 does not take its place
    assert proofs == [
        pl.task.Missing(index=(0,)),
        pl.task.Missing(index=(1,)),
        "file-2/page-0",
    ]
    assert catalog == [
        pl.task.Missing(index=(0,)),
        pl.task.Missing(index=(1,)),
        "catalog-of-2",
    ]


def test_fork_rejoin_reads_from_handoff_point():
    async def slow_identity(x):
        await asyncio.sleep(0.05)
        return x

    source = pl.task.from_iterable(range(8))
    mapped = pl.task.map(slow_identity, source, workers=1)
    branch_a, branch_b = pl.task.fork(mapped, branches=2, maxsize=0)

    iter_a = iter(branch_a)
    assert next(iter_a) == 0
    iter_a.close()

    iter_b = iter(branch_b)
    assert [next(iter_b) for _ in range(3)] == [0, 1, 2]

    # the slow branch rejoins at the handoff point, the pipeline is not
    # rewound and the other caller does not receive anything again
    iter_a_rejoined = iter(branch_a)
    rest_a = list(iter_a_rejoined)
    rest_b = list(iter_b)

    assert rest_b == [3, 4, 5, 6, 7]
    assert 3 <= rest_a[0] <= 4
    assert rest_a == list(range(rest_a[0], 8))


def test_fork_branches_keep_their_own_limits():
    branch_a, branch_b = pl.task.fork([0, 1, 2], branches=2, maxsize=[1, 2])

    assert branch_a.maxsize == 1
    assert branch_b.maxsize == 2

    results_a, results_b = consume_interleaved(branch_a, branch_b)

    assert results_a == [0, 1, 2]
    assert results_b == [0, 1, 2]


def test_fork_partial():
    branch_a, branch_b = [0, 1, 2] | pl.task.fork(branches=2, maxsize=1)

    results_a, results_b = consume_interleaved(branch_a, branch_b)

    assert results_a == [0, 1, 2]
    assert results_b == [0, 1, 2]


def test_fork_invalid_arguments():
    with pytest.raises(ValueError):
        pl.task.fork([0, 1, 2], branches=0)

    with pytest.raises(ValueError):
        pl.task.fork([0, 1, 2], branches=2, maxsize=[1, 2, 3])


def test_fork_exception_reaches_all_branches():
    async def gen():
        yield 0
        raise ValueError("boom")

    source = pl.task.from_iterable(gen())
    mapped = pl.task.map(lambda x: x, source, workers=1)
    branch_a, branch_b = pl.task.fork(mapped, branches=2, maxsize=1)

    with pytest.raises(ValueError, match="boom"):
        list(branch_a)

    with pytest.raises(ValueError, match="boom"):
        list(branch_b)
