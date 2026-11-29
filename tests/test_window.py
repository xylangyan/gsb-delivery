# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.

"""Tests for the cold-archive DDSketch investigation window."""

import pytest

from ddsketch.archive import to_fraction
from ddsketch.window import InvestigationWindow
from ddsketch.window import SiteSubmission
from ddsketch.window import VersionConflictError


M = 9007199254740992


def _submit(window, site, version, positive=None, negative=None, zero=0, coeff=1):
    return window.submit(
        SiteSubmission(
            site=site,
            version=version,
            positive=positive,
            negative=negative,
            zero=zero,
            coefficient=coeff,
        )
    )


def _short_window(path):
    return InvestigationWindow.create(path)


def _populate(window):
    _submit(window, "甲", 1, positive={0: "0.40"}, negative={2: M}, zero="0.10")
    _submit(window, "乙", 1, negative={1: "0.20"})
    _submit(window, "丙", 1, negative={21: "0.50"}, coeff=2)
    return window


def _check_pre_correction(window):
    T = M + to_fraction("1.70")
    for numerator in ["9007199254740992", "9007199254740992.01",
                      "9007199254740992.20", "9007199254740992.21",
                      "9007199254740992.31"]:
        result = window.query(to_fraction(numerator), T)
        assert result.side == "negative"
        assert result.bucket == 19, (numerator, result)


def _check_post_correction(window):
    expected = [
        ("9007199254740992", "negative", 2),
        ("9007199254740992.01", "negative", 1),
        ("9007199254740992.20", "negative", 1),
        ("9007199254740992.21", "zero", 0),
        ("9007199254740992.31", "positive", 0),
    ]
    T = M + to_fraction("1.70")
    for numerator, side, bucket in expected:
        result = window.query(to_fraction(numerator), T)
        assert (result.side, result.bucket) == (side, bucket), (numerator, result)
    last = window.query(T, T)
    assert (last.side, last.bucket) == ("positive", 1)


def test_worked_example(tmp_path):
    path = str(tmp_path / "window.bin")
    window = _populate(_short_window(path))
    _check_pre_correction(window)

    _submit(window, "丙", 2, positive={1: "0.50"}, coeff=2)
    _check_post_correction(window)

    stale = _submit(window, "丙", 1, negative={21: "0.50"}, coeff=2)
    assert not stale.changed
    assert stale.reason == "stale-version"
    _check_post_correction(window)
    window.close()

    reopened = InvestigationWindow.open(path)
    _check_post_correction(reopened)
    reopened.close()


def test_duplicate_and_conflict(tmp_path):
    window = _populate(_short_window(str(tmp_path / "w.bin")))
    duplicate = _submit(window, "乙", 1, negative={1: "0.20"})
    assert not duplicate.changed
    assert duplicate.reason == "duplicate"
    with pytest.raises(VersionConflictError):
        _submit(window, "乙", 1, negative={1: "0.30"})
    # A conflicting submission must not change the window.
    assert window.query(M, M + to_fraction("1.70")).bucket == 19


def test_ratio_invariance(tmp_path):
    window = _short_window(str(tmp_path / "w.bin"))
    _submit(window, "a", 1, positive={0: 1}, negative={2: 3}, zero=1)
    _submit(window, "b", 1, positive={1: 2}, negative={0: 1}, zero=2)
    baseline = [window.query(k, 10).signed_key for k in range(11)]

    other = _short_window(str(tmp_path / "other.bin"))
    _submit(other, "a", 1, positive={0: 1}, negative={2: 3}, zero=1, coeff=3)
    _submit(other, "b", 1, positive={1: 2}, negative={0: 1}, zero=2, coeff=3)
    scaled = [other.query(k, 10).signed_key for k in range(11)]
    assert baseline == scaled


def test_zero_and_empty(tmp_path):
    window = _short_window(str(tmp_path / "w.bin"))
    assert window.query(0, 1) is None
    _submit(window, "a", 1, zero="0.5")
    result = window.query(0, 1)
    assert (result.side, result.bucket, result.value) == ("zero", 0, 0.0)


def test_remove_restores_visible_buckets(tmp_path):
    window = _short_window(str(tmp_path / "w.bin"))
    _submit(window, "a", 1, positive={1: 1})
    _submit(window, "high", 1, positive={10: 1})
    assert set(window.buckets("positive")) == {8, 10}
    window.remove("high")
    assert set(window.buckets("positive")) == {1}


def test_folded_boundary_bucket(tmp_path):
    window = _short_window(str(tmp_path / "w.bin"))
    _submit(window, "a", 1, negative={2: M}, zero="0.1", positive={0: "0.4"})
    _submit(window, "b", 1, negative={1: "0.2"})
    _submit(window, "c", 1, negative={21: "1"})
    result = window.query(M, M + to_fraction("1.7"))
    assert result.bucket == 19
    assert result.mass == M + to_fraction("0.2")


def test_cold_open_submission(tmp_path):
    path = str(tmp_path / "w.bin")
    window = _populate(_short_window(path))
    window.close()

    cold = InvestigationWindow.open(path)
    # A stale copy of version 1 is still recognized from the directory alone.
    stale = _submit(cold, "丙", 1, negative={21: "0.50"}, coeff=2)
    assert not stale.changed
    duplicate = _submit(cold, "乙", 1, negative={1: "0.20"})
    assert not duplicate.changed
    with pytest.raises(VersionConflictError):
        _submit(cold, "乙", 1, negative={1: "0.30"})
    cold.close()

    cold = InvestigationWindow.open(path)
    _submit(cold, "丙", 2, positive={1: "0.50"}, coeff=2)
    _check_post_correction(cold)
    cold.close()

    cold = InvestigationWindow.open(path)
    assert cold.remove("丙").changed
    cold.close()

    cold = InvestigationWindow.open(path)
    assert set(cold.buckets("negative")) == {1, 2}
    assert cold.remove("乙").changed
    cold.close()

    cold = InvestigationWindow.open(path)
    T = M + to_fraction("1.70")
    # Without sites 乙 and 丙 the negative side folds down to its top bucket.
    result = cold.query(M, T)
    assert (result.side, result.bucket) == ("negative", 2)
    assert result.mass == M
    assert "丙" not in cold.site_versions()
    cold.close()


def test_fold_returns_after_removal(tmp_path):
    window = _short_window(str(tmp_path / "w.bin"))
    _submit(window, "a", 1, negative={2: M}, zero="0.1", positive={0: "0.4"})
    _submit(window, "b", 1, negative={1: "0.2"})
    _submit(window, "c", 1, negative={21: "1"})
    assert set(window.buckets("negative")) == {19, 21}
    window.remove("c")
    assert set(window.buckets("negative")) == {1, 2}


def test_path_constructor(tmp_path):
    path = str(tmp_path / "ctor.bin")
    window = InvestigationWindow(path)
    window.submit(site="a", positive={1: 1})
    assert window.query(1, 1).bucket == 1
    window.close()

    reopened = InvestigationWindow(path)
    assert reopened.site_versions() == {"a": 1}
    reopened.close()

    ephemeral = InvestigationWindow()
    ephemeral.submit(site="a", zero=1)
    assert ephemeral.query(0, 1).side == "zero"
    ephemeral.close()


def test_fold_boundary_moves(tmp_path):
    # Boundary moves must honour the exact same caps, including when the key
    # span crosses more buckets than the capacity.
    window = _short_window(str(tmp_path / "fold.bin"))
    window.submit(site="a", positive={0: 1, 5: 1})
    assert set(window.buckets("positive")) == {3, 5}
    window.submit(site="b", positive={3: 1})
    assert set(window.buckets("positive")) == {3, 5}
    window.remove("a")
    assert set(window.buckets("positive")) == {3}


def test_block_io_bounds(tmp_path):
    path = str(tmp_path / "w.bin")
    window = InvestigationWindow.create(path)
    for i in range(200):
        _submit(window, "s%d" % i, 1, positive={i: 1})
    window.archive.reset_counters()
    _submit(window, "s0", 2, positive={0: 1, 500: 1})
    assert window.archive.block_writes < 100

    window.archive.reset_counters()
    window.query(1, 2)
    assert window.archive.block_reads < 100

    window.close()
    cold = InvestigationWindow.open(path)
    cold.archive.reset_counters()
    cold.query(1, 2)
    assert cold.archive.block_reads < 100
    cold.close()
