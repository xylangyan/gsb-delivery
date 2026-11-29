import sys
import typing as tp
import unittest

import hypothesis as hp
from hypothesis import strategies as st

import pypeln as pl

MAX_EXAMPLES = 10
T = tp.TypeVar("T")


@hp.given(nums=st.lists(st.integers()))
@hp.settings(max_examples=MAX_EXAMPLES)
def test_map_square_workers_sorted(nums: tp.List[int]):
    nums_py = map(lambda x: x**2, nums)
    nums_py = list(nums_py)

    nums_pl = pl.task.map(lambda x: x**2, nums, workers=2)
    nums_pl = pl.task.ordered(nums_pl)
    nums_pl = list(nums_pl)

    assert nums_pl == nums_py


@hp.given(nums=st.lists(st.integers()))
@hp.settings(max_examples=MAX_EXAMPLES)
@pl.task.utils.run_test_async
async def test_map_square_workers_sorted_2(nums: tp.List[int]):
    nums_py = map(lambda x: x**2, nums)
    nums_py = list(nums_py)

    nums_pl = pl.task.map(lambda x: x**2, nums, workers=2)
    nums_pl = pl.task.ordered(nums_pl)
    nums_pl = await nums_pl

    assert nums_pl == nums_py


def test_ordered_stream_yields_missing_placeholders():
    def f(x):
        if x == 1:
            return []
        return [x, x + 10]

    stage = pl.task.flat_map(f, [0, 1, 2], workers=1)
    stage = pl.task.ordered(stage, stream=True)

    assert list(stage) == [0, 10, pl.task.Missing(index=(1,)), 2, 12]


@pl.task.utils.run_test_async
async def test_ordered_stream_yields_missing_placeholders_async():
    def f(x):
        if x == 1:
            return []
        return [x, x + 10]

    stage = pl.task.flat_map(f, [0, 1, 2], workers=1)
    stage = pl.task.ordered(stage, stream=True)

    assert await stage == [0, 10, pl.task.Missing(index=(1,)), 2, 12]


def test_ordered_default_mode_has_no_placeholders():
    def f(x):
        if x == 1:
            return []
        return [x, x + 10]

    stage = pl.task.flat_map(f, [0, 1, 2], workers=1)
    stage = pl.task.ordered(stage)

    assert list(stage) == [0, 10, 2, 12]
