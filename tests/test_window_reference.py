# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.

"""Differential tests for the investigation window against a brute-force model."""

import random
from fractions import Fraction

from ddsketch.window import InvestigationWindow


def _reference(state, capacity):
    negative = {}
    positive = {}
    zero = Fraction(0)
    for positive_buckets, negative_buckets, zero_value in state.values():
        for key, value in positive_buckets.items():
            positive[key] = positive.get(key, Fraction(0)) + value
        for key, value in negative_buckets.items():
            negative[key] = negative.get(key, Fraction(0)) + value
        zero += zero_value

    def fold(buckets):
        buckets = {key: value for key, value in buckets.items() if value}
        if not buckets:
            return {}
        low = min(buckets)
        high = max(buckets)
        if high - low + 1 <= capacity:
            return dict(buckets)
        bound = high - capacity + 1
        folded = sum(value for key, value in buckets.items() if key <= bound)
        result = {bound: folded}
        for key, value in buckets.items():
            if key > bound:
                result[key] = value
        return result

    return fold(negative), zero, fold(positive)


def _expected(state, capacity, numerator, denominator):
    negative, zero, positive = _reference(state, capacity)
    sequence = []
    for key in sorted(negative, reverse=True):
        sequence.append((("negative", key), negative[key]))
    total = sum((value for _, value in sequence), Fraction(0))
    if zero:
        sequence.append((("zero", 0), zero))
        total += zero
    for key in sorted(positive):
        sequence.append((("positive", key), positive[key]))
        total += positive[key]
    if not sequence:
        return None
    share = Fraction(numerator, denominator) * total
    if share <= 0:
        return sequence[0][0]
    running = Fraction(0)
    for key, value in sequence:
        running += value
        if running >= share:
            return key
    return sequence[-1][0]


def test_random_differential(tmp_path):
    rng = random.Random(20261127)
    path = str(tmp_path / "random.bin")
    window = InvestigationWindow.create(path)
    state = {}
    versions = {}

    for step in range(300):
        site = "site-%d" % rng.randrange(12)
        action = rng.random()
        if action < 0.15 and site in state:
            window.remove(site)
            del state[site]
            versions.pop(site, None)
            continue

        positive = {}
        negative = {}
        for _ in range(rng.randrange(0, 4)):
            positive[rng.randrange(-3, 9)] = Fraction(rng.randrange(0, 8), 4)
        for _ in range(rng.randrange(0, 4)):
            negative[rng.randrange(-3, 9)] = Fraction(rng.randrange(0, 8), 4)
        zero = Fraction(rng.randrange(0, 4), 2)
        coefficient = Fraction(rng.randrange(1, 5), 2)

        version = versions.get(site, 0) + 1
        state[site] = (
            {key: value * coefficient for key, value in positive.items()},
            {key: value * coefficient for key, value in negative.items()},
            zero * coefficient,
        )
        versions[site] = version
        window.submit(
            site=site,
            version=version,
            positive=positive,
            negative=negative,
            zero=zero,
            coefficient=coefficient,
        )

        for _ in range(5):
            numerator = rng.randrange(0, 11)
            denominator = 10
            got = window.query(numerator, denominator)
            got_key = None if got is None else (got.side, got.key)
            assert got_key == _expected(state, 3, numerator, denominator), step

    window.close()
    cold = InvestigationWindow.open(path)
    for numerator in range(0, 11):
        got = cold.query(numerator, 10)
        got_key = None if got is None else (got.side, got.key)
        assert got_key == _expected(state, 3, numerator, 10)
    cold.close()
