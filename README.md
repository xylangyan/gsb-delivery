# Jenkspy: Fast Fisher-Jenks breaks for Python

Compute "natural breaks" (*Fisher-Jenks algorithm*) on list / tuple / array / numpy.ndarray of integers/floats.

The algorithm implemented by this library is also sometimes referred to as *Fisher-Jenks algorithm*, *Jenks Optimisation Method* or *Fisher exact optimization method*. This is a deterministic method to calculate the optimal class boundaries.

Intended compatibility: CPython 3.8+

Wheels are provided via PyPI for Windows / MacOS / Linux users - Also available on conda-forge channel for Anaconda users.

[![](https://github.com/mthh/jenkspy/actions/workflows/wheel.yml/badge.svg)](https://github.com/mthh/jenkspy/actions/workflows/wheel.yml)
[![](https://img.shields.io/pypi/v/jenkspy.svg?color=007ec6)](https://pypi.python.org/pypi/jenkspy)
[![](https://anaconda.org/conda-forge/jenkspy/badges/version.svg)](https://anaconda.org/conda-forge/jenkspy)
[![](https://img.shields.io/pypi/dm/jenkspy.svg)](https://pypi.python.org/pypi/jenkspy)

## Usage

Two ways of using `jenkspy` are available:

- by using the `jenks_breaks` function which takes as input
a [`list`](https://docs.python.org/3/library/stdtypes.html#list)
/ [`tuple`](https://docs.python.org/3/library/stdtypes.html#tuple)
/ [`array.array`](https://docs.python.org/3/library/array.html#array.array)
/ [`numpy.ndarray`](https://numpy.org/doc/stable/reference/generated/numpy.ndarray.html) of integers or floats and returns a list of values that correspond to the limits of the classes (starting with the minimum value of the series - the lower bound of the first class - and ending with its maximum value - the upper bound of the last class).

```python
>>> import jenkspy
>>> import json

>>> with open('tests/test.json', 'r') as f:
...     # Read some data from a JSON file
...     data = json.loads(f.read())
...
>>> jenkspy.jenks_breaks(data, n_classes=5) # Asking for 5 classes
[0.0028109620325267315, 2.0935479691252112, 4.205495140049607, 6.178148351609707, 8.09175917180255, 9.997982932254672]
# ^                      ^                    ^                 ^                  ^                 ^
# Lower bound            Upper bound          Upper bound       Upper bound        Upper bound       Upper bound
# 1st class              1st class            2nd class         3rd class          4th class         5th class
# (Minimum value)                                                                                    (Maximum value)
```

- by using the `JenksNaturalBreaks` class that is inspired by `scikit-learn` classes.

The `.fit` and `.group` behavior is slightly different from `jenks_breaks`,
by accepting value outside the range of the minimum and maximum value of `breaks_`,
retaining the input size. It means that fit and group will use only the `inner_breaks_`.
All value below the min bound will be included in the first group and all value higher than the max bound will be included in the last group.

```python
>>> from jenkspy import JenksNaturalBreaks

>>> x = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]

>>> jnb = JenksNaturalBreaks(4) # Asking for 4 clusters

>>> jnb.fit(x) # Create the clusters according to values in 'x'
>>> print(jnb.labels_) # Labels for fitted data
... print(jnb.groups_) # Content of each group
... print(jnb.breaks_) # Break values (including min and max)
... print(jnb.inner_breaks_) # Inner breaks (ie breaks_[1:-1])
[0 0 0 1 1 1 2 2 2 3 3 3]
[array([0, 1, 2]), array([3, 4, 5]), array([6, 7, 8]), array([ 9, 10, 11])]
[0.0, 2.0, 5.0, 8.0, 11.0]
[2.0, 5.0, 8.0]

>>> print(jnb.predict(15)) # Predict the group of a value
3

>>> print(jnb.predict([2.5, 3.5, 6.5])) # Predict the group of several values
[1 1 2]

>>> print(jnb.group([2.5, 3.5, 6.5])) # Group the elements into there groups
[array([], dtype=float64), array([2.5, 3.5]), array([6.5]), array([], dtype=float64)]
```

## Sealed-break inspection ledger (验货台盘点)

Training day seals the breaks with `JenksNaturalBreaks.fit`; later batches are
audited against that signature **without refitting**. The `jenkspy.audit` module
(additionally exported from the package root and available via
`jenkspy.inspection`, `jenkspy.inventory`, `jenkspy.ledger`, `jenkspy.handoff`)
provides a station ledger for interval inventory checks: per-bin counts,
within-group sums of squared deviations around each interval's own actual
means, each bin's first original sample number, and the explained ratio

```
ratio = (window_total_ss - sum_of_bin_within_ss) / window_total_ss
```

Empty windows return `ratio=None` with `ratio_status="empty_window"` and
constant windows return `ratio=None` with `ratio_status="constant_window"`
(never `NaN`). Sums of squares use stable parallel-Welford summaries, so a large
common offset cannot cancel a nonzero group spread to zero.

```python
from jenkspy import JenksNaturalBreaks, InspectionDesk, CountedBatch

# Training day: sealed breaks (inner break is exactly 2; == 2 stays in bin 0)
jnb = JenksNaturalBreaks(n_classes=2)
jnb.fit([0, 2, 10, 12])
seal = jnb.seal()                       # BreakSeal with a SHA-256 signature

desk = InspectionDesk()
batch = CountedBatch([0, 4, 8, 12])     # optional counter of indexed reads
desk.register_station("station-1", batch, seal=seal)   # whole batch once

report = desk.audit("station-1", 1, 4)  # 1-based inclusive original numbers
report.counts            # (1, 3)
report.total_ss          # 80.0
report.within_ss         # 32.0
report.ratio             # 0.6  -> report.ratio_fraction == (3, 5)
report.first_original_numbers  # (1, 2)
report.seal.signature    # break signature traceable from the result
report.audited_original_numbers  # (1, 2, 3, 4)

# Sporadic correction by original number + increasing per-point revision;
# resending the same (original_no, revision, value) is idempotent.
desk.correct("station-1", 3, 2, revision=1)   # [0, 4, 2, 12]
desk.correct("station-1", 3, 2, revision=1)   # duplicate, no state change

fixed = desk.audit("station-1", 1, 4)
fixed.counts             # (2, 2)
fixed.total_ss           # 83.0
fixed.within_ss          # 34.0
fixed.ratio_fraction     # (49, 83)

# Monthly delivery: reverse-query any window at a station-global submission seq
# (registration is seq 1, each accepted correction increments the station seq).
desk.audit("station-1", 1, 4, as_of_seq=1).ratio_fraction  # (3, 5)
desk.audit("station-1", 1, 4, as_of_seq=2).ratio_fraction  # (49, 83)

# Frozen handoff excerpt, distinguishable from live current results.
excerpt = desk.save_handoff("station-1", 1, 4, label="monthly handoff")
excerpt.verify()                 # fingerprint check
excerpt.to_json()                # JSON-safe, round-trippable via HandoffExcerpt.from_json
```

Repeated interval queries and point corrections are served by a persistent
segment tree of mergeable stable moments (`O(n_classes * log n)` per query or
update); the whole batch is read once at registration and historical points
share persistent tree nodes instead of copying a batch per revision. Every
report/receipt carries an `access_scale` block and `desk.access_report()`
records the actually visited sample/tree scale for first registration, single
point resend and historical reverse queries. Each `station_id` has independent
1-based original numbering and its own global sequence, so adjacent stations
never share corrections. The standalone `jenkspy.audit_window(seal_or_jnb,
values, start, end)` gives the brute-force reference calculation for one
interval; `acceptance_gsb1109_59979.py` replays the full acceptance story and
prints the access-scale record (`32/32` checks).

## Installation

- **From pypi**

```shell
pip install jenkspy
```

- **From source**

```shell
git clone http://github.com/mthh/jenkspy
cd jenkspy/
pip install .
```

- **For anaconda users**

```shell
conda install -c conda-forge jenkspy
```

## Requirements

- [Numpy](https://numpy.org)

-  Only for building from source: C compiler, Python C headers, setuptools and Cython.


## Motivation:

-  Making a painless installing C extension so it could be used more easily
   as a dependency in an other package (and so learning how to build wheels
   using *appveyor* / *travis* at first - now it uses *GitHub Actions*).
-  Getting the break values! (and fast!). No fancy functionality provided,
   but contributions/forks/etc are welcome.
-  Other python implementations are currently existing but not as fast or not available on PyPi.
