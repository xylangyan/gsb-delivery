# tdigest
### Efficient percentile estimation of streaming or distributed data
[![PyPI version](https://badge.fury.io/py/tdigest.svg)](https://badge.fury.io/py/tdigest)
[![Build Status](https://travis-ci.org/CamDavidsonPilon/tdigest.svg?branch=master)](https://travis-ci.org/CamDavidsonPilon/tdigest)


This is a Python implementation of Ted Dunning's [t-digest](https://github.com/tdunning/t-digest) data structure. The t-digest data structure is designed around computing accurate estimates from either streaming data, or distributed data. These estimates are percentiles, quantiles, trimmed means, etc. Two t-digests can be added, making the data structure ideal for map-reduce settings, and can be serialized into much less than 10kB (instead of storing the entire list of data).

See a blog post about it here: [Percentile and Quantile Estimation of Big Data: The t-Digest](http://dataorigami.net/blogs/napkin-folding/19055451-percentile-and-quantile-estimation-of-big-data-the-t-digest)


### Installation
*tdigest* is compatible with both Python 2 and Python 3. 

```
pip install tdigest
```

### Usage

#### Update the digest sequentially

```
from tdigest import TDigest
from numpy.random import random

digest = TDigest()
for x in range(5000):
    digest.update(random())

print(digest.percentile(15))  # about 0.15, as 0.15 is the 15th percentile of the Uniform(0,1) distribution
```

#### Update the digest in batches

```
another_digest = TDigest()
another_digest.batch_update(random(5000))
print(another_digest.percentile(15))
```

#### Sum two digests to create a new digest

```
sum_digest = digest + another_digest 
sum_digest.percentile(30)  # about 0.3
```

#### To dict or serializing a digest with JSON

You can use the to_dict() method to turn a TDigest object into a standard Python dictionary.
```
digest = TDigest()
digest.update(1)
digest.update(2)
digest.update(3)
print(digest.to_dict())
```
Or you can get only a list of Centroids with `centroids_to_list()`.
```
digest.centroids_to_list()
```

Similarly, you can restore a Python dict of digest values with `update_from_dict()`. Centroids are merged with any existing ones in the digest.
For example, make a fresh digest and restore values from a python dictionary.
```
digest = TDigest()
digest.update_from_dict({'K': 25, 'delta': 0.01, 'centroids': [{'c': 1.0, 'm': 1.0}, {'c': 1.0, 'm': 2.0}, {'c': 1.0, 'm': 3.0}]})
```

K and delta values are optional, or you can provide only a list of centroids with `update_centroids_from_list()`.
```
digest = TDigest()
digest.update_centroids([{'c': 1.0, 'm': 1.0}, {'c': 1.0, 'm': 2.0}, {'c': 1.0, 'm': 3.0}])
```

If you want to serialize with other tools like JSON, you can first convert to_dict().
```
json.dumps(digest.to_dict())
```

Alternatively, make a custom encoder function to provide as default to the standard json module.
```
def encoder(digest_obj):
    return digest_obj.to_dict()
```
Then pass the encoder function as the default parameter.
```
json.dumps(digest, default=encoder)
```


### API 

`TDigest.`

 - `update(x, w=1)`: update the tdigest with value `x` and weight `w`.
 - `batch_update(x, w=1)`: update the tdigest with values in array `x` and weight `w`.
 - `compress()`: perform a compression on the underlying data structure that will shrink the memory footprint of it, without hurting accuracy. Good to perform after adding many values. 
 - `percentile(p)`: return the `p`th percentile. Example: `p=50` is the median.
 - `cdf(x)`: return the CDF the value `x` is at. 
 - `trimmed_mean(p1, p2)`: return the mean of data set without the values below and above the `p1` and `p2` percentile respectively. 
 - `to_dict()`: return a Python dictionary of the TDigest and internal Centroid values.
 - `update_from_dict(dict_values)`: update from serialized dictionary values into the TDigest object.
 - `centroids_to_list()`: return a Python list of the TDigest object's internal Centroid values.
 - `update_centroids_from_list(list_values)`: update Centroids from a python list.

### Reconciling old integer-valued reports

After the raw observations age out, the warehouse only keeps each collection
group's `TDigest.to_dict()` dictionary and a per-centroid ledger recorded when
the digest was built. The `tdigest.reconcile` channel answers, with exact
integer arithmetic, whether several old reports (counts of observations in
inclusive integer ranges over subsets of groups) could have come from the same
batch of observations.

The ledger is a list aligned positionally with the dictionary's `centroids`;
each row holds the exact observation `count`, integer `sum`, and the actually
measured `minimum` and `maximum`. The channel first verifies that ledger counts
match the centroid weights and total weight, and that the ledger mean (cast to
double) matches the dictionary mean; afterwards the ledger integers are the
source of truth.

```python
from tdigest.reconcile import reconcile, range_extrema

digests = {"east": {"n": 4.0, "delta": 0.01, "K": 25,
                    "centroids": [{"m": 5.0, "c": 4.0}]}}
ledgers = {"east": [{"count": 4, "sum": 20, "minimum": 0, "maximum": 10}]}

# Each report names the groups it covers, an inclusive [lo, hi] range and a count.
result = reconcile(digests, ledgers, [
    {"groups": ("east",), "lo": 0, "hi": 4, "count": 1},
])
result.compatible        # True
result.witness           # {"east": {0: {0: 1, 5: 2, 10: 1}}}

# Submitting two reports that no single batch can satisfy is reported as
# incompatible, while each report may still be feasible on its own.
joint = reconcile(digests, ledgers, [
    {"groups": ("east",), "lo": 0, "hi": 4, "count": 1},
    {"groups": ("east",), "lo": 0, "hi": 6, "count": 2},
])
joint.compatible                       # False
joint.standalone                       # [True, True]
joint.incompatible_reports             # []

# On a compatible submission, an extra range can be queried for its minimum and
# maximum possible count, each with a witness attaining the bound.
query = range_extrema(
    digests, ledgers,
    [{"groups": ("east",), "lo": 0, "hi": 4, "count": 1}],
    lo=0, hi=6)
query.minimum, query.maximum           # (3, 3)
query.min_witness                      # {"east": {0: {0: 1, 5: 2, 10: 1}}}
```

Witnesses always use `{sampled_value: multiplicity}` dictionaries: observations
are never expanded and the integer range between minimum and maximum is never
walked one value at a time, so billion-observation groups with values up to
10^12 stay cheap. A group shared by several reports always uses the same batch
of observations, and a report covering only some groups ignores the other
groups' observations. If the archives themselves do not line up, an
`ArchiveError` pinpoints the group, centroid position and ledger field. The
solver is exact; only the NP-hard worst case (extremely wide value ranges
combined with near-linearly-dependent constraints and huge counts) is bounded
by a deterministic budget that raises `ReconciliationLimitError` rather than
returning an approximation. The original dictionary still loads via
`TDigest.from_dict` for approximate quantile dashboards.

`tdigest.reconcile.`

 - `reconcile(digests, ledgers, reports)`: return a `ReconciliationResult` with
   a joint witness when all reports can hold simultaneously.
 - `range_extrema(digests, ledgers, reports, lo, hi, groups=None)`: on a
   compatible submission, return a `RangeQueryResult` with the minimum and
   maximum count in `[lo, hi]` and one witness per bound.
 - `ArchiveError`: raised when a dictionary and its ledger contradict each
   other; carries `group`, `centroid` (or `None`) and `field`.


 



