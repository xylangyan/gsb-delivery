"""Prefix-bounded trials for one-shot (non-rewindable) sources.

These tests cover Coalesce(peek=...) for sources which yield items
one at a time and cannot be rewound.  All sources here count reads so
tests can prove that no item is read twice and that no item beyond the
declared peek budget is pulled during selection.
"""

from itertools import chain

import pytest

from glom import glom, Coalesce, CoalesceError, PeekError, MatchError


class Source:
    """A one-shot, per-item-readable source which records read count."""
    def __init__(self, items):
        self.items = list(items)
        self.reads = 0
        self.exhausted_at = None

    def __iter__(self):
        return self

    def __next__(self):
        if not self.items:
            self.exhausted_at = self.reads
            raise StopIteration
        self.reads += 1
        return self.items.pop(0)


def _new_version(items):
    """New layout: one note line, one confirmation, then materials."""
    note = next(items)
    confirm = next(items)
    if confirm.get('kind') != 'confirm':
        raise MatchError('second item is not a confirmation')
    return items


def _old_version(items):
    """Old layout: first item is already material."""
    first = next(items)
    return chain([first], items)


def _material(n):
    return {'kind': 'material', 'id': n}


def _note(n):
    return {'kind': 'note', 'id': n}


def _confirm(n):
    return {'kind': 'confirm', 'id': n}


def test_second_item_refutes_new_old_accepts():
    # First item looks like the new version's note, but the second
    # item refutes the new version.  Old version must still see item 1.
    src = Source([_note(1), _material(2), _material(3)])
    out = glom(src, Coalesce(_new_version, _old_version, peek=2))

    assert list(out) == [_note(1), _material(2), _material(3)]
    assert src.reads == 3


def test_new_version_confirms_header_withheld_and_read_once():
    src = Source([_note(1), _confirm(2), _material(3), _material(4)])
    out = glom(src, Coalesce(_new_version, _old_version, peek=2))

    assert src.reads == 2  # selection reads only the declared prefix
    assert list(out) == [_material(3), _material(4)]
    assert src.reads == 4  # each material read exactly once


def test_prefix_bounded_failure_is_locatable_and_resumable():
    # Both candidates need item 3 to decide, but the budget is 2.
    def needs_three(items):
        next(items); next(items); third = next(items)
        if third.get('kind') != 'material':
            raise MatchError('third item is not material')
        return chain([third], items)

    src = Source([_note(1), _note(2), _material(3)])
    with pytest.raises(PeekError) as exc_info:
        glom(src, Coalesce(needs_three, needs_three, peek=2))

    err = exc_info.value
    assert err.consumed == 2
    assert err.position == 2
    assert err.budget == 2
    assert err.buffered == [_note(1), _note(2)]
    assert err.undecided == [0, 1]
    assert err.path == []
    assert src.reads == 2  # no reads past the budget to gather evidence

    # The consumed prefix is available, in original order, with the
    # untouched tail behind it.  The prefix itself can be replayed
    # again without touching the source; the tail is live (one-shot).
    resumed = err.resume()
    assert next(resumed) == _note(1)
    assert next(resumed) == _note(2)
    assert src.reads == 2
    assert list(resumed) == [_material(3)]
    assert src.reads == 3


def test_no_read_past_budget_during_selection():
    src = Source([_note(1), _confirm(2), _material(3), _material(4), _material(5)])
    out = glom(src, Coalesce(_new_version, _old_version, peek=2))
    assert src.reads == 2
    assert list(out) == [_material(3), _material(4), _material(5)]
    assert src.reads == 5


def test_interleaved_trials_do_not_share_selection_state():
    old_src = Source([_note(1), _material(2), _material(3)])
    new_src = Source([_note(1), _confirm(2), _material(3), _material(4)])

    old_out = glom(old_src, Coalesce(_new_version, _old_version, peek=2))
    new_out = glom(new_src, Coalesce(_new_version, _old_version, peek=2))

    # Read one item from each, interleaved.
    first_old = next(old_out)
    first_new = next(new_out)
    rest_old = list(old_out)
    rest_new = list(new_out)

    assert [first_old] + rest_old == [_note(1), _material(2), _material(3)]
    assert [first_new] + rest_new == [_material(3), _material(4)]
    assert old_src.reads == 3
    assert new_src.reads == 4


def test_later_accept_does_not_override_earlier_undecided():
    # The first candidate cannot decide within one item; the second
    # would accept.  Picking the second would silently pick a version
    # based on a prefix the first candidate never rejected.
    src = Source([_note(1), _material(2)])
    with pytest.raises(PeekError) as exc_info:
        glom(src, Coalesce(_new_version, _old_version, peek=1))
    assert exc_info.value.undecided == [0]
    assert exc_info.value.accepted == [1]
    assert src.reads == 1


def test_peek_zero_never_reads():
    src = Source([_note(1)])
    with pytest.raises(PeekError) as exc_info:
        glom(src, Coalesce(_new_version, peek=0))
    assert exc_info.value.consumed == 0
    assert src.reads == 0


def test_invalid_peek_arguments():
    with pytest.raises(TypeError):
        Coalesce('a', peek='two')
    with pytest.raises(TypeError):
        Coalesce('a', peek=True)
    with pytest.raises(ValueError):
        Coalesce('a', peek=-1)
    with pytest.raises(TypeError):
        Coalesce('a', peek=1, prefix=2)


def test_regular_list_coalesce_unchanged():
    # Plain re-iterable targets keep their existing behavior, with or
    # without peek.
    target = {'a': {'b': 'c'}}
    assert glom(target, Coalesce('xxx', 'yyy', 'a.b')) == 'c'
    assert glom(target, Coalesce('xxx', 'yyy', 'a.b', peek=2)) == 'c'

    with pytest.raises(CoalesceError):
        glom({}, Coalesce('xxx', 'yyy'))
    with pytest.raises(CoalesceError):
        glom({}, Coalesce('xxx', 'yyy', peek=2))


def test_counted_source_helper():
    from glom import CountedSource

    src = CountedSource(['a', 'b'], name='src')
    assert next(src) == 'a'
    assert src.reads == 1
    assert src.remaining == 1
    assert not src.exhausted
    assert next(src) == 'b'
    assert src.reads == 2
    assert src.exhausted
    with pytest.raises(StopIteration):
        next(src)
    assert src.reads == 2
    assert repr(src) == "CountedSource(name='src', reads=2, remaining=0)"


def test_material_source_contract():
    # The "local source, one item per read, read-counting" contract in
    # the request: a material export from the old version starts at
    # item 1, and the new version's first two items are never emitted.
    from glom import CountedSource

    old_src = CountedSource([_note(1), _material(2), _material(3)])
    old_out = glom(old_src, Coalesce(_new_version, _old_version, peek=2))
    assert next(old_out) == _note(1)  # material export starts at item 1
    assert old_src.reads == 2

    new_src = CountedSource([_note(1), _confirm(2), _material(3), _material(4)])
    new_out = glom(new_src, Coalesce(_new_version, _old_version, peek=2))
    assert new_src.reads == 2
    assert list(new_out) == [_material(3), _material(4)]
    assert new_src.reads == 4
